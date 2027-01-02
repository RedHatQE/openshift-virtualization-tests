"""CBT full backup restore.

OpenShift Virtualization has no restore API for changed-block-tracking backups.
Push helpers read the backup image from its PVC after the source VM is deleted.
Pull helpers copy the export while the source VM is still serving it. The caller then
deletes that backup and the source VM. Both write a boot disk and start a VM on it.
Each fixture owns one of those resources and its cleanup.

The backup is the only source for the VM name and the volume. Pull deletes the backup
after the copy so the export releases the source VM. The caller deletes that VM, and
waits until its instance is gone, before the restored VM starts so the name can be reused.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from json import JSONDecodeError, loads
from logging import getLogger
from pathlib import Path
from shlex import quote
from typing import TYPE_CHECKING

from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic.exceptions import NotFoundError
from kubernetes.utils.quantity import parse_quantity
from ocp_resources.config_map import ConfigMap
from ocp_resources.datavolume import DataVolume
from ocp_resources.exceptions import ExecOnPodError
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.pod import Pod
from ocp_resources.virtual_machine_backup_tracker import VirtualMachineBackupTracker
from ocp_resources.virtual_machine_cluster_instancetype import VirtualMachineClusterInstancetype
from ocp_resources.virtual_machine_cluster_preference import VirtualMachineClusterPreference
from timeout_sampler import TimeoutExpiredError

from tests.storage.cbt.constants import (
    CBT_BACKUP_DIR,
    CBT_BACKUP_PVC_VOLUME_NAME,
    CBT_BACKUP_TYPE_FULL,
    CBT_BACKUP_TYPE_INCREMENTAL,
    CBT_BOOT_DISK_TEST_DATA_FILE,
    CBT_ENABLED_LABEL,
    CBT_FILESYSTEM_RESTORE_HEADROOM_PERCENT,
    CBT_FILESYSTEM_RESTORE_MIN_HEADROOM_GIB,
    CBT_PULL_CA_CERT_PATH,
    CBT_PULL_CA_MOUNT_PATH,
    CBT_PULL_CA_VOLUME_NAME,
    CBT_PULL_COLLECT_CHUNK_BYTES,
    CBT_PULL_DOWNLOAD_BATCH_SIZE,
    CBT_PULL_FULL_BACKUP_MIN_BYTES,
    CBT_PULL_TOKEN_MOUNT_PATH,
    CBT_PULL_TOKEN_PATH,
    CBT_PULL_TOKEN_VOLUME_NAME,
    CBT_PULL_UNALLOCATED_EXTENT_TOKENS,
    CBT_RESTORE_WORK_MOUNT_PATH,
    CBT_RESTORE_WORK_VOLUME_NAME,
    CBT_TARGET_DEVICE_PATH,
    CBT_TARGET_MOUNT_PATH,
    CBT_TARGET_VOLUME_NAME,
    CBT_TEST_DATA,
)
from tests.storage.cbt.utils import BYTES_PER_GIB, incremental_test_data, incremental_test_data_file
from utilities.constants.images import OS_FLAVOR_RHEL
from utilities.constants.instance_types import RHEL9_PREFERENCE, U1_SMALL
from utilities.constants.networking import POD_CONTAINER_SPEC
from utilities.constants.timeouts import TIMEOUT_2MIN, TIMEOUT_5MIN, TIMEOUT_5SEC, TIMEOUT_30MIN
from utilities.storage import run_command_on_vm_and_check_output
from utilities.virt import VirtualMachineForTests, running_vm

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import Any

    from kubernetes.dynamic import DynamicClient
    from ocp_resources.virtual_machine_backup import VirtualMachineBackup

LOGGER = getLogger(name=__name__)


class CbtRestoreError(Exception):
    """A CBT restore failed.

    Raised when a backup assumption is not met, a required backup field is missing,
    the qcow2 cannot be selected, a qemu-img command fails or its virtual size cannot be read,
    a pull export cannot be copied, or a restore PVC bind, restore pod start, or cleanup wait times out.
    """


# restricted-v2 checks the container security context. Leave runAsUser, fsGroup, and
# hostUsers unset here so it assigns the namespace UID and fsGroup.
CBT_RUNNER_POD_SECURITY_CONTEXT: dict[str, Any] = {
    "seccompProfile": {"type": "RuntimeDefault"},
    "runAsNonRoot": True,
}


@dataclass(frozen=True)
class RestoredDiskStorageClassProperties:
    """Storage class, volume mode, access mode, and size of the source VM boot disk.

    The restored disk uses the storage class, volume mode, and access mode from that disk's PVC.
    ``size_bytes`` is the PVC storage request. The pull target claim uses it, so a Filesystem
    claim keeps the room CDI added for the filesystem. The pull copy size comes from the export
    map, not from this request. Push restore sizes its target from the qcow2 virtual size.
    """

    storage_class: str
    volume_mode: str
    access_mode: str
    size_bytes: int


@dataclass(frozen=True)
class PushFullBackupImage:
    """Full push backup image selected for restore.

    Attributes:
        vm_name: VM name recorded by the backup.
        volume_name: Single full volume recorded by the backup.
        qcow2_file: Path of that volume's qcow2 on the backup mount.
        virtual_size_bytes: Guest-visible size of the qcow2.
        incremental_qcow2_files: Incremental qcow2 paths, oldest first. Empty for a full backup.
    """

    vm_name: str
    volume_name: str
    qcow2_file: str
    virtual_size_bytes: int
    incremental_qcow2_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class PullFullBackupExport:
    """Full pull export selected for restore.

    Attributes:
        backup_name: Backup whose export is ready.
        vm_name: VM name recorded by the backup.
        volume_name: Single full volume recorded by the backup.
        endpoint_cert: CA certificate for the export server.
        map_endpoint: URL that returns allocated disk extents.
        data_endpoint: URL that returns extent bytes.
    """

    backup_name: str
    vm_name: str
    volume_name: str
    endpoint_cert: str
    map_endpoint: str
    data_endpoint: str


def assert_restored_rhel_vm_data(
    vm: VirtualMachineForTests,
    incremental_indexes: list[int] | None = None,
) -> None:
    """Assert a restored RHEL VM still has the Linux guest files from its backup.

    The restored VM is always RHEL, so this helper reads the Linux guest paths.
    It does not cover a Windows guest. The boot-disk file is always checked. Pass
    ``incremental_indexes`` when the restore includes incremental guest files.

    Args:
        vm: Running restored RHEL VM.
        incremental_indexes: 1-based incremental files written before those backups.

    Raises:
        AssertionError: When a guest file is missing or has different content.
    """
    run_command_on_vm_and_check_output(
        vm=vm,
        command=f"cat {CBT_BOOT_DISK_TEST_DATA_FILE}",
        expected_result=CBT_TEST_DATA,
    )
    for incremental_index in incremental_indexes or []:
        run_command_on_vm_and_check_output(
            vm=vm,
            command=f"cat {incremental_test_data_file(index=incremental_index, vm=vm)}",
            expected_result=incremental_test_data(index=incremental_index),
        )


def read_push_full_backup_image(
    backups: list[VirtualMachineBackup],
    backup_pvc_name: str,
    namespace: str,
    client: DynamicClient,
) -> PushFullBackupImage:
    """Select the full push backup image and read its qcow2 virtual size.

    Args:
        backups: Completed push backups. A full-backup restore contains exactly one backup.
        backup_pvc_name: PVC that holds the qcow2 backup.
        namespace: Namespace of the backup and its tracker.
        client: Client used to read the backup tracker and start the inspect pod.

    Returns:
        PushFullBackupImage: VM name, volume name, qcow2 path, and virtual size.

    Side effects:
        Starts a pod that mounts the backup PVC, then deletes that pod.

    Raises:
        CbtRestoreError: When the backup count, type, or volume list is not one full volume; the backup
            or tracker has no source VM; the backup does not contain one matching qcow2; or qemu-img info
            fails or does not return a virtual size. The original error is chained.
    """
    backup = _single_full_backup(backups=backups)
    vm_name = _backed_up_vm_name(backup=backup, namespace=namespace, client=client)
    volume_name = _full_backup_volume_name(backup=backup)
    qcow2_file, virtual_size_bytes = _inspect_backup_qcow2(
        vm_name=vm_name,
        volume_name=volume_name,
        backup_pvc_name=backup_pvc_name,
        backup=backup,
        namespace=namespace,
        client=client,
    )
    return PushFullBackupImage(
        vm_name=vm_name,
        volume_name=volume_name,
        qcow2_file=qcow2_file,
        virtual_size_bytes=virtual_size_bytes,
    )


def read_push_backup_chain(
    backups: list[VirtualMachineBackup],
    backup_pvc_name: str,
    namespace: str,
    client: DynamicClient,
) -> PushFullBackupImage:
    """Select a push chain. A single backup uses the original full-image reader.

    A longer chain is listed in one inspect pod. Incremental files are later rebased onto the
    full qcow2 so the original convert can run.

    Args:
        backups: Completed push backups, full backup first.
        backup_pvc_name: PVC that holds the qcow2 files.
        namespace: Namespace of the backup and its tracker.
        client: Client used to read the backup tracker and start the inspect pod.

    Returns:
        PushFullBackupImage: Full image, plus any incremental qcow2 paths.

    Side effects:
        Starts one inspect pod that mounts the backup PVC, then deletes that pod.

    Raises:
        CbtRestoreError: When the chain is empty, the full image cannot be read, an incremental backup
            is not the same volume, or a qcow2 cannot be selected. The original error is chained.
    """
    if not backups:
        raise CbtRestoreError("Push restore expects at least one backup")
    if len(backups) == 1:
        return read_push_full_backup_image(
            backups=backups,
            backup_pvc_name=backup_pvc_name,
            namespace=namespace,
            client=client,
        )
    vm_name = _backed_up_vm_name(backup=backups[0], namespace=namespace, client=client)
    volume_name = _full_backup_volume_name(backup=backups[0])
    for backup in backups[1:]:
        _require_same_incremental_volume(backup=backup, volume_name=volume_name)
    qcow2_file, incremental_qcow2_files, virtual_size_bytes = _inspect_push_backup_chain(
        vm_name=vm_name,
        volume_name=volume_name,
        backups=backups,
        backup_pvc_name=backup_pvc_name,
        namespace=namespace,
        client=client,
    )
    return PushFullBackupImage(
        vm_name=vm_name,
        volume_name=volume_name,
        qcow2_file=qcow2_file,
        virtual_size_bytes=virtual_size_bytes,
        incremental_qcow2_files=incremental_qcow2_files,
    )


def read_pull_backup_status(backup: VirtualMachineBackup) -> dict[str, Any]:
    """Return the backup status captured while its export is still being served.

    Args:
        backup: Pull-mode backup whose export is ready.

    Returns:
        dict[str, Any]: VirtualMachineBackup status.

    Raises:
        CbtRestoreError: When the backup has no status. The missing-field error is chained.
        NotFoundError: When the backup no longer exists.
    """
    try:
        status = backup.instance.to_dict()["status"]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup.name} has no status") from missing_field
    if not isinstance(status, dict):
        raise CbtRestoreError(f"Backup {backup.name} status is not an object")
    return status


def read_pull_full_backup_export(
    backup: VirtualMachineBackup,
    backup_status: dict[str, Any],
    source_vm: VirtualMachineForTests,
    namespace: str,
    client: DynamicClient,
) -> PullFullBackupExport:
    """Read the certificate and endpoints for one full pull export.

    The export is served by the running source VM. ``backup_status`` is the status captured
    at ExportReady, before that VM is deleted. The disk size stays on the boot-disk claim.

    Args:
        backup: Pull-mode full backup whose export is ready.
        backup_status: Status captured while the export is ready.
        source_vm: Running source VM. Its name must be the VM recorded by the backup.
        namespace: Namespace of the backup and its tracker.
        client: Client used to read the backup tracker.

    Returns:
        PullFullBackupExport: Export identity and endpoints.

    Raises:
        CbtRestoreError: When the backup is not one full volume, the source VM does not match
            the backup, or the export endpoint is missing. A lookup error is chained when one was raised.
    """
    vm_name = _backed_up_vm_name(backup=backup, namespace=namespace, client=client)
    if source_vm.name != vm_name:
        raise CbtRestoreError(f"Pull backup {backup.name} is for VM {vm_name}, not {source_vm.name}")
    volume_name = _full_volume_from_status(backup_name=backup.name, backup_status=backup_status)
    endpoint_cert, map_endpoint, data_endpoint = _pull_volume_export(
        backup_name=backup.name,
        backup_status=backup_status,
        volume_name=volume_name,
    )
    return PullFullBackupExport(
        backup_name=backup.name,
        vm_name=vm_name,
        volume_name=volume_name,
        endpoint_cert=endpoint_cert,
        map_endpoint=map_endpoint,
        data_endpoint=data_endpoint,
    )


def delete_cbt_vm(
    vm: VirtualMachineForTests,
    preserve_setup_error: bool = False,
    allow_stop_timeout: bool = False,
) -> None:
    """Delete a VM and require that it and its instance are gone.

    ``clean_up`` stops the VM before deleting it. A stop timeout skips that deletion and
    leaves the VM holding its PVC, so this helper deletes the VM directly. Pull restore
    uses it for the source VM because the export server can keep virt-launcher up.

    Args:
        vm: VM to delete.
        preserve_setup_error: When True, log a cleanup failure and return so an earlier setup error stays raised.
        allow_stop_timeout: When True, a stop timeout is logged and ignored after the direct delete
            removes the VM and its instance. Restored-VM teardown leaves this False and still raises.

    Raises:
        CbtRestoreError: When the VM or its instance is still present after deletion and preserve_setup_error is False.
        ApiException: When the API rejects deletion and preserve_setup_error is False.
        TimeoutExpiredError: When stopping the VM times out and allow_stop_timeout is False.
            The direct delete is still attempted first. preserve_setup_error logs this instead of raising.
    """
    stop_timeout: TimeoutExpiredError | None = None
    try:
        try:
            vm.clean_up(wait=True)
        except TimeoutExpiredError as stop_error:
            stop_timeout = stop_error
            vm.delete(wait=True)
        require_vm_deleted(vm=vm)
    except (CbtRestoreError, ApiException, TimeoutExpiredError) as cleanup_error:
        if not preserve_setup_error:
            if stop_timeout is None:
                raise
            raise cleanup_error from stop_timeout
        LOGGER.error(f"VM {vm.name} cleanup failed: {cleanup_error}")
        return
    if stop_timeout is None:
        return
    if allow_stop_timeout:
        LOGGER.info(f"VM {vm.name} stop timed out; it was deleted directly: {stop_timeout}")
        return
    if preserve_setup_error:
        LOGGER.error(f"VM {vm.name} stop timed out during cleanup: {stop_timeout}")
        return
    raise stop_timeout


def delete_restore_target_pvc(pvc: PersistentVolumeClaim, preserve_setup_error: bool = False) -> None:
    """Delete a restore target PVC and wait until it is gone.

    Args:
        pvc: Restore target PVC to delete.
        preserve_setup_error: When True, log a cleanup failure and return so an earlier setup error stays raised.

    Raises:
        CbtRestoreError: When the PVC delete times out and preserve_setup_error is False.
        ApiException: When the API rejects deletion and preserve_setup_error is False.
    """
    try:
        if not pvc.clean_up(wait=True):
            raise CbtRestoreError(f"Timed out deleting restore PVC {pvc.namespace}/{pvc.name}")
    except (CbtRestoreError, ApiException) as cleanup_error:
        if not preserve_setup_error:
            raise
        LOGGER.error(f"Restore PVC {pvc.name} cleanup failed: {cleanup_error}")


def require_vm_deleted(vm: VirtualMachineForTests) -> None:
    """Raise when a VM or its instance is still present after cleanup.

    VirtualMachineForTests.clean_up unconditionally returns True and does not
    report a deletion timeout, so VM existence must be checked separately.
    The instance is checked too. A restored VM reuses the source name, and
    running_vm finds the instance by that name.

    Args:
        vm: VM whose deletion was just attempted.

    Raises:
        CbtRestoreError: When the VM or its instance still exists.
    """
    if vm.exists:
        raise CbtRestoreError(f"Timed out deleting VM {vm.namespace}/{vm.name}")
    if not vm.vmi.wait_deleted(timeout=TIMEOUT_5MIN):
        raise CbtRestoreError(f"Timed out deleting VMI {vm.namespace}/{vm.name}")


def _single_full_backup(backups: list[VirtualMachineBackup]) -> VirtualMachineBackup:
    """Return the one backup a full restore can apply."""
    if len(backups) != 1:
        backup_names = [backup.name for backup in backups]
        raise CbtRestoreError(f"Push full restore expects one backup, got {len(backups)}: {backup_names}")
    return backups[0]


def _backed_up_vm_name(backup: VirtualMachineBackup, namespace: str, client: DynamicClient) -> str:
    """Return the VM name recorded on the backup or its tracker.

    Raises:
        CbtRestoreError: When the backup or its tracker has no source VM. The original lookup error is chained.
    """
    try:
        source = backup.instance.to_dict()["spec"]["source"]
        source_name = str(source["name"])
        source_kind = source["kind"]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup.name} has no source VM ({missing_field})") from missing_field
    if source_kind != VirtualMachineBackupTracker.kind:
        return source_name
    tracker = VirtualMachineBackupTracker(name=source_name, namespace=namespace, client=client)
    try:
        return str(tracker.instance.to_dict()["spec"]["source"]["name"])
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup tracker {source_name} has no source VM ({missing_field})") from missing_field


def _full_backup_volume_name(backup: VirtualMachineBackup) -> str:
    """Return the single volume recorded on a full backup.

    The backup type is ``includedVolumes[].type``. A full restore requires that volume to be Full.

    Raises:
        CbtRestoreError: When the backup is not full, does not record exactly one volume, or a volume
            entry is missing a field. The original lookup error is chained.
    """
    try:
        backup_status = backup.instance.to_dict()["status"]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup.name} is missing {missing_field}") from missing_field
    return _full_volume_from_status(backup_name=backup.name, backup_status=backup_status)


def _full_volume_from_status(backup_name: str, backup_status: dict[str, Any]) -> str:
    """Return the single full volume recorded in a backup status."""
    try:
        included_volumes = backup_status["includedVolumes"]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup_name} is missing {missing_field}") from missing_field
    try:
        volume_names = [str(volume["volumeName"]) for volume in included_volumes]
        volume_types = [str(volume["type"]) for volume in included_volumes]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup_name} volume is missing {missing_field}") from missing_field
    if len(volume_names) != 1:
        raise CbtRestoreError(f"Backup {backup_name} full restore expects one volume, got {volume_names}")
    volume_type = volume_types[0]
    if volume_type != CBT_BACKUP_TYPE_FULL:
        raise CbtRestoreError(
            f"Backup {backup_name} volume {volume_names[0]} type is {volume_type!r}, expected {CBT_BACKUP_TYPE_FULL!r}"
        )
    return volume_names[0]


def read_source_vm_boot_disk_claim(vm: VirtualMachineForTests) -> RestoredDiskStorageClassProperties:
    """Return the storage class, volume mode, access mode, and size of the source VM boot disk.

    The claim values come from that disk's PVC. The PVC must name its storage class, volume mode,
    access mode, and storage request. The pull copy measures the exported disk from its map.

    Args:
        vm: Source VM whose boot disk claim is still present.

    Returns:
        RestoredDiskStorageClassProperties: Storage class, volume mode, access mode, and PVC request.

    Raises:
        CbtRestoreError: When the boot disk PVC has no storage class, volume mode, access mode, or storage
            request, or the storage request cannot be read. A lookup error is chained when one was raised.
    """
    pvc_name = vm.data_volume_template["metadata"]["name"]
    pvc = DataVolume(name=pvc_name, namespace=vm.namespace, client=vm.client).pvc
    try:
        spec = pvc.instance.to_dict()["spec"]
        storage_class = spec["storageClassName"]
        volume_mode = spec["volumeMode"]
        access_modes = spec["accessModes"]
        size = spec["resources"]["requests"]["storage"]
    except KeyError as missing_field:
        raise CbtRestoreError(
            f"Source VM boot disk PVC {vm.namespace}/{pvc_name} has no {missing_field}"
        ) from missing_field
    if not storage_class or not volume_mode or not access_modes:
        raise CbtRestoreError(
            f"Source VM boot disk PVC {vm.namespace}/{pvc_name} has no storage class, volume mode, or access mode"
        )
    try:
        size_bytes = int(parse_quantity(quantity=size))
    except (TypeError, ValueError) as error:
        raise CbtRestoreError(f"Source VM boot disk PVC {vm.namespace}/{pvc_name} has size {size!r}") from error
    return RestoredDiskStorageClassProperties(
        storage_class=storage_class,
        volume_mode=volume_mode,
        access_mode=access_modes[0],
        size_bytes=size_bytes,
    )


def _target_file(volume_mode: str) -> str:
    """Return the in-pod path of the disk being restored."""
    if volume_mode == PersistentVolumeClaim.VolumeMode.BLOCK:
        return CBT_TARGET_DEVICE_PATH
    return f"{CBT_TARGET_MOUNT_PATH}/disk.img"


def _target_pod_volumes(
    pvc_name: str,
    volume_mode: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return volume mounts, devices, and volumes for the restore target PVC."""
    volumes = [{"name": CBT_TARGET_VOLUME_NAME, "persistentVolumeClaim": {"claimName": pvc_name}}]
    if volume_mode == PersistentVolumeClaim.VolumeMode.BLOCK:
        return [], [{"name": CBT_TARGET_VOLUME_NAME, "devicePath": CBT_TARGET_DEVICE_PATH}], volumes
    return [{"name": CBT_TARGET_VOLUME_NAME, "mountPath": CBT_TARGET_MOUNT_PATH}], [], volumes


def _inspect_backup_qcow2(
    vm_name: str,
    volume_name: str,
    backup_pvc_name: str,
    backup: VirtualMachineBackup,
    namespace: str,
    client: DynamicClient,
) -> tuple[str, int]:
    """Return the full-backup qcow2 path and its virtual size in bytes.

    Raises:
        CbtRestoreError: When the backup has no checkpoint name. The original lookup error is chained.
    """
    try:
        checkpoint_name = str(backup.instance.to_dict()["status"]["checkpointName"])
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup.name} is missing {missing_field}") from missing_field
    backup_mounts, backup_volumes = _backup_pod_volumes(backup_pvc_name=backup_pvc_name)
    LOGGER.info(f"Reading backup qcow2 for volume {volume_name} of VM {vm_name}")
    with _restore_pod(
        pod_name=f"cbt-info-{vm_name}",
        namespace=namespace,
        client=client,
        volume_mounts=backup_mounts,
        volume_devices=[],
        volumes=backup_volumes,
    ) as inspect_pod:
        qcow2_file = _select_volume_qcow2(
            qcow2_files=_list_qcow2_files(pod=inspect_pod),
            vm_name=vm_name,
            backup_name=backup.name,
            checkpoint_name=checkpoint_name,
            volume_name=volume_name,
        )
        return qcow2_file, _qcow2_virtual_size_bytes(
            pod=inspect_pod,
            qcow2_file=qcow2_file,
            backup_pvc_name=backup_pvc_name,
        )


def _inspect_push_backup_chain(
    vm_name: str,
    volume_name: str,
    backups: list[VirtualMachineBackup],
    backup_pvc_name: str,
    namespace: str,
    client: DynamicClient,
) -> tuple[str, tuple[str, ...], int]:
    """Return the full qcow2, the incremental qcow2 paths, and the full image virtual size.

    Raises:
        CbtRestoreError: When a backup has no checkpoint name, or a qcow2 cannot be selected.
            The original lookup error is chained.
    """
    backup_mounts, backup_volumes = _backup_pod_volumes(backup_pvc_name=backup_pvc_name)
    LOGGER.info(f"Reading backup qcow2 chain for volume {volume_name} of VM {vm_name}")
    with _restore_pod(
        pod_name=f"cbt-info-{vm_name}",
        namespace=namespace,
        client=client,
        volume_mounts=backup_mounts,
        volume_devices=[],
        volumes=backup_volumes,
    ) as inspect_pod:
        listed_qcow2_files = _list_qcow2_files(pod=inspect_pod)
        selected_qcow2_files = tuple(
            _select_volume_qcow2(
                qcow2_files=listed_qcow2_files,
                vm_name=vm_name,
                backup_name=backup.name,
                checkpoint_name=_checkpoint_name(backup=backup),
                volume_name=volume_name,
            )
            for backup in backups
        )
        virtual_size_bytes = _qcow2_virtual_size_bytes(
            pod=inspect_pod,
            qcow2_file=selected_qcow2_files[0],
            backup_pvc_name=backup_pvc_name,
        )
    return selected_qcow2_files[0], selected_qcow2_files[1:], virtual_size_bytes


def write_restored_push_volume(
    vm_name: str,
    volume_name: str,
    volume_mode: str,
    target_pvc: PersistentVolumeClaim,
    backup_pvc_name: str,
    qcow2_file: str,
    namespace: str,
    client: DynamicClient,
    incremental_qcow2_files: tuple[str, ...] = (),
) -> None:
    """Write the push qcow2 onto the target PVC with the original convert and compare.

    A full backup converts ``qcow2_file`` directly. Incremental files have no backing file, so
    each one is copied and rebased onto the previous image. The full qcow2 stays on the backup
    mount. The restore pod consumes the target PVC, so the Bound wait runs after that pod exists.
    A WaitForFirstConsumer storage class does not bind until then.

    Args:
        vm_name: VM name recorded by the backup.
        volume_name: Volume recorded on the full backup.
        volume_mode: Volume mode of the source VM boot disk.
        target_pvc: Empty claim that receives the raw disk.
        backup_pvc_name: PVC that holds the qcow2 backup.
        qcow2_file: Path of the full volume qcow2 on the backup mount.
        namespace: Namespace for the restore pod.
        client: Client used to start the restore pod.
        incremental_qcow2_files: Incremental qcow2 paths, oldest first. Empty for a full backup.

    Raises:
        CbtRestoreError: When the target PVC is not Bound before the wait timeout, or qemu-img
            rebase, convert, or compare fails. The original error is chained.
    """
    target_file = _target_file(volume_mode=volume_mode)
    target_mounts, target_devices, target_volumes = _target_pod_volumes(
        pvc_name=target_pvc.name,
        volume_mode=volume_mode,
    )
    backup_mounts, backup_volumes = _backup_pod_volumes(backup_pvc_name=backup_pvc_name)
    volume_mounts = [*target_mounts, *backup_mounts]
    volumes = [*target_volumes, *backup_volumes]
    if incremental_qcow2_files:
        volume_mounts.append({"name": CBT_RESTORE_WORK_VOLUME_NAME, "mountPath": CBT_RESTORE_WORK_MOUNT_PATH})
        volumes.append({"name": CBT_RESTORE_WORK_VOLUME_NAME, "emptyDir": {}})
    LOGGER.info(f"Restoring push volume {volume_name} for VM {vm_name}")
    with _restore_pod(
        pod_name=f"cbt-rstr-{vm_name}",
        namespace=namespace,
        client=client,
        volume_mounts=volume_mounts,
        volume_devices=target_devices,
        volumes=volumes,
    ) as restore_pod:
        _require_target_pvc_bound(target_pvc=target_pvc)
        source_qcow2 = qcow2_file
        if incremental_qcow2_files:
            source_qcow2 = _rebase_push_qcow2_chain(
                pod=restore_pod,
                qcow2_file=qcow2_file,
                incremental_qcow2_files=incremental_qcow2_files,
            )
        LOGGER.info(f"Converting {source_qcow2} onto {target_file}")
        _execute_on_restore_pod(
            pod=restore_pod,
            command=["qemu-img", "convert", "-f", "qcow2", "-O", "raw", source_qcow2, target_file],
            timeout=TIMEOUT_30MIN,
            failure=(
                f"qemu-img convert of {source_qcow2} onto {target_file} failed on PVC "
                f"{target_pvc.namespace}/{target_pvc.name}"
            ),
        )
        LOGGER.info(f"Comparing {source_qcow2} with {target_file}")
        _execute_on_restore_pod(
            pod=restore_pod,
            command=["qemu-img", "compare", "-f", "qcow2", "-F", "raw", source_qcow2, target_file],
            timeout=TIMEOUT_30MIN,
            failure=(
                f"qemu-img compare of {source_qcow2} with {target_file} failed on PVC "
                f"{target_pvc.namespace}/{target_pvc.name}"
            ),
        )


def _rebase_push_qcow2_chain(
    pod: Pod,
    qcow2_file: str,
    incremental_qcow2_files: tuple[str, ...],
) -> str:
    """Copy each incremental qcow2 and point it at the previous image.

    The backup mount is read-only, so only the incremental files are copied. The full qcow2
    stays on that mount. ``qemu-img rebase -u`` sets the backing path without rewriting the
    image. The original push convert then reads the newest image.

    Returns:
        str: Path of the newest rebased image.

    Raises:
        CbtRestoreError: When a copy or rebase fails. The original command error is chained.
    """
    base_image = qcow2_file
    for file_index, incremental_qcow2_file in enumerate(incremental_qcow2_files):
        work_file = f"{CBT_RESTORE_WORK_MOUNT_PATH}/{file_index}-{Path(incremental_qcow2_file).name}"
        _execute_on_restore_pod(
            pod=pod,
            command=["cp", "--sparse=always", incremental_qcow2_file, work_file],
            timeout=TIMEOUT_30MIN,
            failure=f"Could not copy {incremental_qcow2_file} to {work_file}",
        )
        LOGGER.info(f"Rebasing {work_file} onto {base_image}")
        _execute_on_restore_pod(
            pod=pod,
            command=["qemu-img", "rebase", "-u", "-b", base_image, "-F", "qcow2", "-f", "qcow2", work_file],
            timeout=TIMEOUT_30MIN,
            failure=f"qemu-img rebase of {work_file} onto {base_image} failed",
        )
        base_image = work_file
    return base_image


def _require_same_incremental_volume(backup: VirtualMachineBackup, volume_name: str) -> None:
    """Raise unless the backup records the full volume as one Incremental volume."""
    try:
        included_volumes = backup.instance.to_dict()["status"]["includedVolumes"]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup.name} is missing {missing_field}") from missing_field
    try:
        volume_names = [str(volume["volumeName"]) for volume in included_volumes]
        volume_types = [str(volume["type"]) for volume in included_volumes]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup.name} volume is missing {missing_field}") from missing_field
    if volume_names != [volume_name] or volume_types != [CBT_BACKUP_TYPE_INCREMENTAL]:
        raise CbtRestoreError(
            f"Backup {backup.name} volumes {volume_names} types {volume_types} "
            f"do not match incremental volume {volume_name}"
        )


def _checkpoint_name(backup: VirtualMachineBackup) -> str:
    """Return the checkpoint name recorded on a backup.

    Raises:
        CbtRestoreError: When the backup has no checkpoint name. The original lookup error is chained.
    """
    try:
        return str(backup.instance.to_dict()["status"]["checkpointName"])
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup.name} is missing {missing_field}") from missing_field


def write_restored_pull_volume(
    pull_export: PullFullBackupExport,
    boot_disk: RestoredDiskStorageClassProperties,
    target_pvc: PersistentVolumeClaim,
    token_secret_name: str,
    namespace: str,
    client: DynamicClient,
) -> None:
    """Copy one full pull export onto the target PVC.

    The restore pod consumes the target PVC, so the Bound wait runs after that pod exists.
    A WaitForFirstConsumer storage class does not bind until then. The export token is mounted
    from its secret and expanded in the pod. It is not embedded in the command text passed to the API.

    Args:
        pull_export: Certificate and endpoints captured at ExportReady.
        boot_disk: Source boot disk. Its volume mode selects the target path. Its PVC request sizes
            the target claim. The copy size is the end of the export map.
        target_pvc: Empty claim that receives the raw disk.
        token_secret_name: Secret holding the pull export token.
        namespace: Namespace for the restore pod and CA config map.
        client: Client used to create the CA config map and the restore pod.

    Side effects:
        Creates and deletes a CA config map and a restore pod.

    Raises:
        CbtRestoreError: When the target PVC is not Bound before the wait timeout, the export is
            larger than the target claim, or the export cannot be copied. The original timeout or
            exec error is chained.
    """
    target_file = _target_file(volume_mode=boot_disk.volume_mode)
    target_mounts, target_devices, target_volumes = _target_pod_volumes(
        pvc_name=target_pvc.name,
        volume_mode=boot_disk.volume_mode,
    )
    ca_config_map_name = f"cbt-ca-{pull_export.vm_name}"
    credential_mounts, credential_volumes = _pull_credential_volumes(
        ca_config_map_name=ca_config_map_name,
        token_secret_name=token_secret_name,
    )
    LOGGER.info(
        f"Restoring pull volume {pull_export.volume_name} for VM {pull_export.vm_name}; "
        f"PVC request {boot_disk.size_bytes} bytes"
    )
    with ConfigMap(
        name=ca_config_map_name,
        namespace=namespace,
        client=client,
        data={"ca.crt": pull_export.endpoint_cert},
    ):
        with _restore_pod(
            pod_name=f"cbt-rstr-{pull_export.vm_name}",
            namespace=namespace,
            client=client,
            volume_mounts=[*target_mounts, *credential_mounts],
            volume_devices=target_devices,
            volumes=[*target_volumes, *credential_volumes],
            container_name="cbt-pull-restore",
            pod_role="pull",
        ) as restore_pod:
            _require_target_pvc_bound(target_pvc=target_pvc)
            chunks, export_size_bytes = _pull_download_chunks(
                pod=restore_pod,
                pull_export=pull_export,
                target_capacity_bytes=_restore_target_capacity_bytes(
                    size_bytes=boot_disk.size_bytes,
                    volume_mode=boot_disk.volume_mode,
                ),
            )
            if boot_disk.volume_mode != PersistentVolumeClaim.VolumeMode.BLOCK:
                _execute_on_restore_pod(
                    pod=restore_pod,
                    command=["truncate", "-s", str(export_size_bytes), target_file],
                    timeout=TIMEOUT_2MIN,
                    failure=f"Could not prepare restore target {target_file} for VM {pull_export.vm_name}",
                )
            _write_pull_chunks(
                pod=restore_pod,
                pull_export=pull_export,
                target_file=target_file,
                chunks=chunks,
            )


def _require_target_pvc_bound(target_pvc: PersistentVolumeClaim) -> None:
    """Wait until the restore pod has bound the target PVC.

    Raises:
        CbtRestoreError: When the PVC is not Bound before the wait timeout. The original timeout is chained.
    """
    try:
        target_pvc.wait_for_status(status=PersistentVolumeClaim.Status.BOUND, timeout=TIMEOUT_5MIN)
    except TimeoutExpiredError as wait_error:
        raise CbtRestoreError(f"Restore PVC {target_pvc.namespace}/{target_pvc.name} is not Bound") from wait_error


def _pull_credential_volumes(
    ca_config_map_name: str,
    token_secret_name: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return the mounts and volumes for the pull export CA and token."""
    return (
        [
            {"name": CBT_PULL_CA_VOLUME_NAME, "mountPath": CBT_PULL_CA_MOUNT_PATH, "readOnly": True},
            {"name": CBT_PULL_TOKEN_VOLUME_NAME, "mountPath": CBT_PULL_TOKEN_MOUNT_PATH, "readOnly": True},
        ],
        [
            {"name": CBT_PULL_CA_VOLUME_NAME, "configMap": {"name": ca_config_map_name}},
            {"name": CBT_PULL_TOKEN_VOLUME_NAME, "secret": {"secretName": token_secret_name}},
        ],
    )


def _backup_pod_volumes(backup_pvc_name: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return the mount and volume for the backup PVC."""
    return (
        [{"name": CBT_BACKUP_PVC_VOLUME_NAME, "mountPath": CBT_BACKUP_DIR, "readOnly": True}],
        [{"name": CBT_BACKUP_PVC_VOLUME_NAME, "persistentVolumeClaim": {"claimName": backup_pvc_name}}],
    )


def restore_target_pvc_handle(
    vm_name: str,
    virtual_size_bytes: int,
    storage_class: str,
    volume_mode: str,
    access_mode: str,
    namespace: str,
    client: DynamicClient,
) -> PersistentVolumeClaim:
    """Return an undeployed PVC sized for the backup image.

    The caller deploys the claim so its cleanup is already in place if creation fails
    after the PVC is posted. A WaitForFirstConsumer storage class binds when the restore
    pod mounts the claim.

    Args:
        vm_name: VM name recorded by the backup. Used in the claim name.
        virtual_size_bytes: Guest-visible size of the backup image.
        storage_class: Storage class of the source VM boot disk.
        volume_mode: Volume mode of the source VM boot disk.
        access_mode: Access mode of the source VM boot disk.
        namespace: Namespace for the claim.
        client: Client used to create the claim.

    Returns:
        PersistentVolumeClaim: Claim handle. The claim does not exist yet.
    """
    return PersistentVolumeClaim(
        name=f"cbt-rst-{vm_name}",
        namespace=namespace,
        client=client,
        accessmodes=access_mode,
        size=_target_pvc_size(virtual_size_bytes=virtual_size_bytes, volume_mode=volume_mode),
        storage_class=storage_class,
        volume_mode=volume_mode,
    )


def restored_vm_handle(
    vm_name: str,
    target_pvc: PersistentVolumeClaim,
    namespace: str,
    client: DynamicClient,
) -> VirtualMachineForTests:
    """Return a halted VM that boots the restored disk under the backup's VM name.

    The caller deploys the VM so its cleanup is already in place if creation fails
    after the VM is posted. A VirtualMachineBackup does not store instancetype, preference,
    or OS. Push restore assumes a RHEL source VM matching the Linux path of ``cbt_enabled_vm``:
    ``U1_SMALL``, the RHEL 9 preference, and the RHEL OS flavor.

    Args:
        vm_name: VM name recorded by the backup.
        target_pvc: Claim that holds the restored raw disk.
        namespace: Namespace for the restored VM.
        client: Client used to create the VM.

    Returns:
        VirtualMachineForTests: VM handle. The VM does not exist yet.
    """
    return VirtualMachineForTests(
        name=vm_name,
        namespace=namespace,
        client=client,
        vm_instance_type=VirtualMachineClusterInstancetype(client=client, name=U1_SMALL),
        vm_preference=VirtualMachineClusterPreference(client=client, name=RHEL9_PREFERENCE),
        pvc=target_pvc,
        os_flavor=OS_FLAVOR_RHEL,
        label=CBT_ENABLED_LABEL,
        generate_unique_name=False,
    )


@contextmanager
def deployed_restore_target_pvc(
    vm_name: str,
    virtual_size_bytes: int,
    boot_disk: RestoredDiskStorageClassProperties,
    namespace: str,
    client: DynamicClient,
) -> Generator[PersistentVolumeClaim]:
    """Deploy the restore target PVC and delete it on exit.

    Args:
        vm_name: VM name recorded by the backup. Used in the claim name.
        virtual_size_bytes: Guest-visible size of the backup image. Push restore passes the qcow2
            virtual size. Pull restore passes the source PVC request.
        boot_disk: Source boot disk. Its storage class, volume mode, and access mode are copied
            onto the claim.
        namespace: Namespace for the claim.
        client: Client used to create the claim.

    Yields:
        PersistentVolumeClaim: Deployed restore target PVC.

    Raises:
        CbtRestoreError: When the PVC delete times out after the PVC was created.
        ApiException: When PVC deletion is rejected after the PVC was created.
    """
    target_pvc = restore_target_pvc_handle(
        vm_name=vm_name,
        virtual_size_bytes=virtual_size_bytes,
        storage_class=boot_disk.storage_class,
        volume_mode=boot_disk.volume_mode,
        access_mode=boot_disk.access_mode,
        namespace=namespace,
        client=client,
    )
    setup_failed = True
    try:
        LOGGER.info(f"Creating restore target PVC {target_pvc.name} for VM {vm_name}")
        target_pvc.deploy()
        setup_failed = False
        yield target_pvc
    finally:
        delete_restore_target_pvc(pvc=target_pvc, preserve_setup_error=setup_failed)


@contextmanager
def running_restored_vm(
    vm_name: str,
    target_pvc: PersistentVolumeClaim,
    namespace: str,
    client: DynamicClient,
) -> Generator[VirtualMachineForTests]:
    """Deploy a restored VM, start it, and delete it on exit.

    Restore assumes a RHEL source VM matching the Linux path of ``cbt_enabled_vm``.

    Args:
        vm_name: VM name recorded by the backup. The source VM is already deleted.
        target_pvc: PVC that holds the restored boot disk.
        namespace: Namespace for the restored VM.
        client: Client used to create the restored VM.

    Yields:
        VirtualMachineForTests: Running restored VM.

    Raises:
        CbtRestoreError: When the restored VM is still present after a successful start.
        ApiException: When deletion is rejected after a successful start.
        TimeoutExpiredError: When stopping the VM times out after a successful start.
    """
    restored_vm = restored_vm_handle(
        vm_name=vm_name,
        target_pvc=target_pvc,
        namespace=namespace,
        client=client,
    )
    setup_failed = True
    try:
        restored_vm.deploy()
        LOGGER.info(f"Starting restored VM {restored_vm.name}")
        running_vm(vm=restored_vm, ssh_timeout=TIMEOUT_5MIN)
        setup_failed = False
        yield restored_vm
    finally:
        delete_cbt_vm(vm=restored_vm, preserve_setup_error=setup_failed)


def _files_for_backup(
    qcow2_files: list[str],
    vm_name: str,
    backup_name: str,
    checkpoint_name: str,
) -> list[str]:
    """Return qcow2 paths whose directory components identify one backup.

    A directory component must equal the backup name or the checkpoint name.
    Paths that also have the VM name as a directory component are preferred.
    """
    matched = [
        path for path in qcow2_files if backup_name in Path(path).parts[:-1] or checkpoint_name in Path(path).parts[:-1]
    ]
    vm_matched = [path for path in matched if vm_name in Path(path).parts[:-1]]
    if vm_matched:
        return vm_matched
    return matched


def _select_volume_qcow2(
    qcow2_files: list[str],
    vm_name: str,
    backup_name: str,
    checkpoint_name: str,
    volume_name: str,
) -> str:
    """Return the one qcow2 for this volume in the full backup.

    KubeVirt writes ``<vm>/<checkpoint>/<backup>-<volume>.qcow2``. A file whose
    stem is exactly ``<backup>-<volume>`` or the volume name is accepted when it
    is the only match for that backup.

    Raises:
        CbtRestoreError: When the backup does not contain exactly one matching qcow2.
    """
    matched = _files_for_backup(
        qcow2_files=qcow2_files,
        vm_name=vm_name,
        backup_name=backup_name,
        checkpoint_name=checkpoint_name,
    )
    exact_stems = {volume_name, f"{backup_name}-{volume_name}"}
    exact_names = [path for path in matched if Path(path).stem in exact_stems]
    if len(exact_names) == 1:
        return exact_names[0]
    listing = "\n".join(qcow2_files) if qcow2_files else "<none>"
    raise CbtRestoreError(
        f"Could not find one qcow2 for volume {volume_name} in backup {backup_name} "
        f"(checkpoint {checkpoint_name}). Files:\n{listing}"
    )


def _execute_on_restore_pod(pod: Pod, command: list[str], timeout: int, failure: str) -> str:
    """Run a command on a restore pod and return its output.

    Raises:
        CbtRestoreError: When the command fails or times out. The original command error is chained.
    """
    try:
        return pod.execute(command=command, timeout=timeout)
    except ExecOnPodError as exec_error:
        raise CbtRestoreError(f"{failure}: {exec_error}") from exec_error


def _qcow2_virtual_size_bytes(pod: Pod, qcow2_file: str, backup_pvc_name: str) -> int:
    """Return the guest-visible size of a qcow2 file.

    Raises:
        CbtRestoreError: When qemu-img info fails or does not return a virtual-size.
            The original command or parse error is chained.
    """
    output = _execute_on_restore_pod(
        pod=pod,
        command=["qemu-img", "info", "--output=json", "--force-share", qcow2_file],
        timeout=TIMEOUT_2MIN,
        failure=f"qemu-img info failed for {qcow2_file} on backup PVC {pod.namespace}/{backup_pvc_name}",
    )
    try:
        return int(loads(output)["virtual-size"])
    except (JSONDecodeError, KeyError, TypeError, ValueError) as parse_error:
        raise CbtRestoreError(
            f"Could not read virtual-size from qemu-img info for {qcow2_file}: {output}"
        ) from parse_error


def _target_pvc_size(virtual_size_bytes: int, volume_mode: str) -> str:
    """Return the target PVC capacity for the backup image.

    A Filesystem PVC adds ``CBT_FILESYSTEM_RESTORE_HEADROOM_PERCENT`` percent, at least
    ``CBT_FILESYSTEM_RESTORE_MIN_HEADROOM_GIB`` Gi, so the raw disk.img fits for a non-root
    writer. ext4 reserves 5% for root.
    A block device is used as the disk itself, so it is only rounded up to the image size.
    """
    source_gib = (virtual_size_bytes + BYTES_PER_GIB - 1) // BYTES_PER_GIB
    headroom_gib = 0
    if volume_mode == PersistentVolumeClaim.VolumeMode.FILE:
        proportional_headroom_gib = (source_gib * CBT_FILESYSTEM_RESTORE_HEADROOM_PERCENT + 99) // 100
        headroom_gib = max(CBT_FILESYSTEM_RESTORE_MIN_HEADROOM_GIB, proportional_headroom_gib)
    return f"{source_gib + headroom_gib}Gi"


def _restore_target_capacity_bytes(size_bytes: int, volume_mode: str) -> int:
    """Return the target claim size in bytes.

    The claim is sized from the source PVC request. The exported disk must fit in it.
    """
    return int(parse_quantity(quantity=_target_pvc_size(virtual_size_bytes=size_bytes, volume_mode=volume_mode)))


def _find_backup_files_command(name: str | None = None) -> list[str]:
    """Return a find command for regular files under the backup mount.

    ``lost+found`` is pruned. On an ext4 backup PVC it is mode 0700 and owned by root.
    The restore pod mounts that PVC read-only as non-root, so entering the directory
    makes find exit 1. ``Pod.execute`` then fails the restore even when the qcow2 file
    was found. ``-print`` stays on the right side of ``-o`` so the pruned directory
    itself is not listed.

    Args:
        name: File name pattern, such as ``*.qcow2``. Omit it to list every regular file.

    Returns:
        list[str]: Arguments for ``find``.
    """
    command = [
        "find",
        CBT_BACKUP_DIR,
        "-path",
        f"{CBT_BACKUP_DIR}/lost+found",
        "-prune",
        "-o",
    ]
    if name is not None:
        command.extend(["-name", name])
    command.extend(["-type", "f", "-print"])
    return command


def _list_qcow2_files(pod: Pod) -> list[str]:
    """Return every qcow2 file under the backup mount.

    Raises:
        CbtRestoreError: When listing the backup mount fails, or it contains no qcow2 files.
            A command error is chained.
    """
    output = _execute_on_restore_pod(
        pod=pod,
        command=_find_backup_files_command(name="*.qcow2"),
        timeout=TIMEOUT_2MIN,
        failure=f"Could not list qcow2 files under {CBT_BACKUP_DIR}",
    )
    qcow2_files = [line.strip() for line in output.splitlines() if line.strip()]
    if qcow2_files:
        return qcow2_files
    listing = _execute_on_restore_pod(
        pod=pod,
        command=_find_backup_files_command(),
        timeout=TIMEOUT_2MIN,
        failure=f"Could not list files under {CBT_BACKUP_DIR}",
    )
    raise CbtRestoreError(f"No qcow2 files under {CBT_BACKUP_DIR}. Files:\n{listing}")


@contextmanager
def _restore_pod(
    pod_name: str,
    namespace: str,
    client: DynamicClient,
    volume_mounts: list[dict[str, Any]],
    volumes: list[dict[str, Any]],
    volume_devices: list[dict[str, Any]],
    container_name: str = "cbt-push-restore",
    pod_role: str = "push",
) -> Generator[Pod]:
    """Start the pod that writes the restored disk.

    Push restore mounts the backup PVC. Pull restore mounts the export CA and token.

    Yields:
        Pod: Running restore pod.

    Raises:
        CbtRestoreError: When the pod is not Running before the wait timeout. The original timeout is chained.
            A pod that is gone before its status can be read is reported in that error.
    """
    container_spec: dict[str, Any] = {
        **POD_CONTAINER_SPEC,
        "name": container_name,
        "volumeMounts": volume_mounts,
    }
    if volume_devices:
        container_spec["volumeDevices"] = volume_devices
    with Pod(
        name=pod_name,
        namespace=namespace,
        client=client,
        containers=[container_spec],
        volumes=volumes,
        security_context=CBT_RUNNER_POD_SECURITY_CONTEXT,
    ) as restore_pod:
        LOGGER.info(f"Starting CBT {pod_role} restore pod {pod_name} in {namespace}")
        try:
            restore_pod.wait_for_status(
                status=Pod.Status.RUNNING,
                timeout=TIMEOUT_5MIN,
                sleep=TIMEOUT_5SEC,
            )
        except TimeoutExpiredError as wait_error:
            try:
                status = restore_pod.instance.to_dict().get("status", {})
            except NotFoundError:
                status = "<pod not found>"
            raise CbtRestoreError(
                f"CBT {pod_role} restore pod {restore_pod.name} did not start: {wait_error}. status={status}"
            ) from wait_error
        yield restore_pod


def _pull_volume_export(
    backup_name: str,
    backup_status: dict[str, Any],
    volume_name: str,
) -> tuple[str, str, str]:
    """Return the CA certificate, map URL, and data URL for one pull volume.

    An in-cluster restore uses ``status.links.internal`` when the backup publishes it.
    A backup that publishes only ``status.links.external`` has no in-cluster endpoint.
    A backup with no links uses ``status.endpointCert`` and that volume's endpoints on ``includedVolumes``.

    Raises:
        CbtRestoreError: When the backup has no usable in-cluster export endpoint for the volume.
    """
    internal = _published_link(backup_name=backup_name, backup_status=backup_status, link_name="internal")
    if internal is not None:
        try:
            cert = internal["cert"]
            volumes = internal["volumes"]
        except KeyError as missing_field:
            raise CbtRestoreError(
                f"Backup {backup_name} in-cluster pull endpoint is missing {missing_field}"
            ) from missing_field
        return _volume_endpoints(
            backup_name=backup_name,
            volumes=volumes,
            volume_name=volume_name,
            cert=cert,
            endpoint_kind="in-cluster pull endpoint",
        )
    if _published_link(backup_name=backup_name, backup_status=backup_status, link_name="external") is not None:
        raise CbtRestoreError(f"Backup {backup_name} has no in-cluster pull endpoint")
    try:
        cert = backup_status["endpointCert"]
        volumes = backup_status["includedVolumes"]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup_name} has no pull export endpoint ({missing_field})") from missing_field
    return _volume_endpoints(
        backup_name=backup_name,
        volumes=volumes,
        volume_name=volume_name,
        cert=cert,
        endpoint_kind="pull export",
    )


def _published_link(backup_name: str, backup_status: dict[str, Any], link_name: str) -> dict[str, Any] | None:
    """Return one export link object when the backup publishes it."""
    if "links" not in backup_status or not isinstance(backup_status["links"], dict):
        return None
    links = backup_status["links"]
    if link_name not in links or links[link_name] is None:
        return None
    link = links[link_name]
    if not isinstance(link, dict):
        raise CbtRestoreError(f"Backup {backup_name} {link_name} pull endpoint is not an object")
    if not link:
        return None
    return link


def _volume_endpoints(
    backup_name: str,
    volumes: Any,
    volume_name: str,
    cert: Any,
    endpoint_kind: str,
) -> tuple[str, str, str]:
    """Return the map and data URLs for one volume."""
    if not cert:
        raise CbtRestoreError(f"Backup {backup_name} {endpoint_kind} has no CA certificate")
    if not isinstance(volumes, list):
        raise CbtRestoreError(f"Backup {backup_name} {endpoint_kind} volumes are not a list")
    for volume in volumes:
        if not isinstance(volume, dict):
            raise CbtRestoreError(f"Backup {backup_name} {endpoint_kind} volume is not an object")
        try:
            linked_volume_name = volume["volumeName"]
        except KeyError as missing_field:
            raise CbtRestoreError(
                f"Backup {backup_name} {endpoint_kind} volume is missing {missing_field}"
            ) from missing_field
        if linked_volume_name != volume_name:
            continue
        try:
            map_endpoint = volume["mapEndpoint"]
            data_endpoint = volume["dataEndpoint"]
        except KeyError as missing_field:
            raise CbtRestoreError(
                f"Backup {backup_name} {endpoint_kind} for volume {volume_name} is missing {missing_field}"
            ) from missing_field
        if not map_endpoint or not data_endpoint:
            raise CbtRestoreError(f"Backup {backup_name} volume {volume_name} has no {endpoint_kind} endpoint")
        return str(cert), str(map_endpoint), str(data_endpoint)
    raise CbtRestoreError(f"Backup {backup_name} has no {endpoint_kind} endpoint for volume {volume_name}")


def _pull_download_chunks(
    pod: Pod,
    pull_export: PullFullBackupExport,
    target_capacity_bytes: int,
) -> tuple[list[tuple[int, int]], int]:
    """Return data-byte ranges to copy from a full pull export, and the exported disk size.

    Map requests omit the length. The export server then reads through the end of the disk and
    pages with ``next_offset``. The exported size is the end of the furthest extent, including
    holes. Unallocated extents are skipped. The target is already zeros.

    Raises:
        CbtRestoreError: When the map does not advance, the export is empty or larger than the
            target claim, or a full backup returns too little data.
    """
    data_extents: list[tuple[int, int]] = []
    scan_offset = 0
    export_size_bytes = 0
    while True:
        map_text = _read_pull_export(
            pod=pod,
            endpoint=pull_export.map_endpoint,
            offset=scan_offset,
            length=None,
        )
        map_payload = _pull_map_payload(map_text=map_text, backup_name=pull_export.backup_name, scan_offset=scan_offset)
        page_extents, furthest_extent_end = _data_extents_from_map(
            map_payload=map_payload,
            backup_name=pull_export.backup_name,
        )
        data_extents.extend(page_extents)
        if furthest_extent_end is not None and furthest_extent_end > export_size_bytes:
            export_size_bytes = furthest_extent_end
        next_offset = _next_map_offset(
            map_payload=map_payload,
            backup_name=pull_export.backup_name,
            scan_offset=scan_offset,
            extent_end=furthest_extent_end,
        )
        if next_offset is None:
            break
        scan_offset = next_offset
    if export_size_bytes <= 0:
        raise CbtRestoreError(f"Pull backup {pull_export.backup_name} map did not reach the end of the export")
    if export_size_bytes > target_capacity_bytes:
        raise CbtRestoreError(
            f"Pull backup {pull_export.backup_name} export is {export_size_bytes} bytes, "
            f"larger than the {target_capacity_bytes}-byte target claim"
        )
    total_bytes = sum(length for _, length in data_extents)
    LOGGER.info(
        f"Pull map for backup {pull_export.backup_name}: {len(data_extents)} data extents, "
        f"{total_bytes} data bytes, export size {export_size_bytes} bytes"
    )
    if total_bytes < CBT_PULL_FULL_BACKUP_MIN_BYTES:
        raise CbtRestoreError(
            f"Pull full backup {pull_export.backup_name} map has {total_bytes} data bytes, "
            f"expected at least {CBT_PULL_FULL_BACKUP_MIN_BYTES}"
        )
    return (
        _chunk_extents(
            extents=_merge_contiguous_extents(extents=data_extents),
            chunk_bytes=CBT_PULL_COLLECT_CHUNK_BYTES,
        ),
        export_size_bytes,
    )


def _pull_map_payload(map_text: str, backup_name: str, scan_offset: int) -> dict[str, Any]:
    """Return one map page parsed as an object."""
    try:
        map_payload = loads(map_text)
    except JSONDecodeError as error:
        preview = map_text if len(map_text) <= 500 else map_text[:500]
        raise CbtRestoreError(
            f"Pull map for backup {backup_name} at offset {scan_offset} is not JSON: {preview}"
        ) from error
    if not isinstance(map_payload, dict):
        raise CbtRestoreError(f"Pull map for backup {backup_name} at offset {scan_offset} is not an object")
    return map_payload


def _data_extents_from_map(
    map_payload: dict[str, Any],
    backup_name: str,
) -> tuple[list[tuple[int, int]], int | None]:
    """Return allocated extents from one map page and the end of its furthest extent.

    The furthest end includes holes. Once the map is complete, that end is the exported disk size.

    Returns:
        tuple[list[tuple[int, int]], int | None]: Allocated extents, and the furthest extent
            end. The end is None when the page lists no extents.
    """
    raw_extents = _present_value(mapping=map_payload, names=("extents", "regions"))
    if raw_extents is None:
        raise CbtRestoreError(f"Pull map for backup {backup_name} has no extents")
    if not isinstance(raw_extents, list):
        raise CbtRestoreError(f"Pull map for backup {backup_name} extents are not a list")
    data_extents: list[tuple[int, int]] = []
    furthest_end: int | None = None
    for raw_extent in raw_extents:
        if not isinstance(raw_extent, dict):
            raise CbtRestoreError(f"Pull map extent for backup {backup_name} is not an object")
        offset = _extent_int(raw_extent=raw_extent, names=("offset", "start", "Start"), backup_name=backup_name)
        length = _extent_int(raw_extent=raw_extent, names=("length", "Length"), backup_name=backup_name)
        if offset < 0 or length <= 0:
            raise CbtRestoreError(f"Pull map extent offset={offset} length={length} is outside the export")
        extent_end = offset + length
        if furthest_end is None or extent_end > furthest_end:
            furthest_end = extent_end
        description = _present_value(mapping=raw_extent, names=("description", "Description"))
        if not _extent_is_unallocated(description="" if description is None else str(description)):
            data_extents.append((offset, length))
    return data_extents, furthest_end


def _present_value(mapping: dict[str, Any], names: tuple[str, ...]) -> Any:
    """Return the first present value among ``names``."""
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return None


def _extent_int(raw_extent: dict[str, Any], names: tuple[str, ...], backup_name: str) -> int:
    """Return the first present extent integer among ``names``."""
    value = _present_value(mapping=raw_extent, names=names)
    if value is None:
        raise CbtRestoreError(f"Pull map extent for backup {backup_name} is missing {' or '.join(names)}")
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise CbtRestoreError(f"Pull map extent for backup {backup_name} has {' or '.join(names)}={value!r}") from error


def _next_map_offset(
    map_payload: dict[str, Any],
    backup_name: str,
    scan_offset: int,
    extent_end: int | None,
) -> int | None:
    """Return the offset of the next map page, or None when the map is complete.

    ``next_offset`` is absent or null when this page reached the end of the export.
    An extent that runs past ``next_offset`` still moves the next request to its end,
    so that tail is not fetched again.

    Args:
        map_payload: One parsed map page.
        backup_name: Backup name used in errors.
        scan_offset: Offset requested for this page.
        extent_end: End of the furthest extent on this page, including holes.
            None when the page lists no extents.
    """
    raw_next_offset = _present_value(mapping=map_payload, names=("next_offset", "nextOffset"))
    if raw_next_offset is None:
        return None
    try:
        next_offset = int(raw_next_offset)
    except (TypeError, ValueError) as error:
        raise CbtRestoreError(f"Pull map for backup {backup_name} has next_offset={raw_next_offset!r}") from error
    if next_offset <= scan_offset:
        raise CbtRestoreError(f"Pull map for backup {backup_name} did not advance from offset {scan_offset}")
    if extent_end is not None and extent_end > next_offset:
        return extent_end
    return next_offset


def _extent_is_unallocated(description: str) -> bool:
    """Return whether every token in a map description is a hole or zero."""
    tokens = [token.strip().lower() for token in description.split(",") if token.strip()]
    return bool(tokens) and all(token in CBT_PULL_UNALLOCATED_EXTENT_TOKENS for token in tokens)


def _merge_contiguous_extents(extents: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Join adjacent extents and reject overlaps."""
    if not extents:
        return []
    ordered = sorted(extents)
    merged: list[tuple[int, int]] = [ordered[0]]
    for offset, length in ordered[1:]:
        last_offset, last_length = merged[-1]
        last_end = last_offset + last_length
        if offset == last_end:
            merged[-1] = (last_offset, last_length + length)
            continue
        if offset < last_end:
            raise CbtRestoreError(f"Pull map extents overlap at offset {offset}")
        merged.append((offset, length))
    return merged


def _chunk_extents(extents: list[tuple[int, int]], chunk_bytes: int) -> list[tuple[int, int]]:
    """Split extents into reads no larger than ``chunk_bytes``."""
    chunks: list[tuple[int, int]] = []
    for offset, length in extents:
        remaining = length
        chunk_offset = offset
        while remaining > 0:
            chunk_length = min(chunk_bytes, remaining)
            chunks.append((chunk_offset, chunk_length))
            chunk_offset += chunk_length
            remaining -= chunk_length
    return chunks


def _read_pull_export(pod: Pod, endpoint: str, offset: int, length: int | None) -> str:
    """Return the body of one pull export request.

    ``length`` is omitted for a map request. The export server then reads through the end of the disk.
    """
    command = (
        "set -euo pipefail; "
        f"{_pull_token_assignment()}; {_curl_export_command(endpoint=endpoint, offset=offset, length=length)}"
    )
    if length is None:
        failure = f"Pull map request failed at offset {offset}"
    else:
        failure = f"Pull export request failed at offset {offset} length {length}"
    return _execute_on_restore_pod(
        pod=pod,
        command=["bash", "-c", command],
        timeout=TIMEOUT_2MIN,
        failure=failure,
    )


def _pull_token_assignment() -> str:
    """Return a shell assignment that reads the mounted export token."""
    return f"token=$(tr -d '[:space:]' < {quote(s=CBT_PULL_TOKEN_PATH)}); test -n \"$token\""


def _curl_export_command(endpoint: str, offset: int, length: int | None) -> str:
    """Return a curl command that sends the mounted token as a request header.

    The pod shell writes the token into curl's config on stdin. The value stays out of the URL
    and out of curl's arguments. An omitted ``length`` asks the export server to read through
    the end of the disk.
    """
    joiner = "&" if "?" in endpoint else "?"
    query = f"offset={offset}" if length is None else f"offset={offset}&length={length}"
    url = f"{endpoint}{joiner}{query}"
    return (
        'printf \'header = "x-kubevirt-export-token: %s"\\n\' "$token" | '
        f"curl -s -L --fail --show-error --cacert {quote(s=CBT_PULL_CA_CERT_PATH)} "
        f"-K - {quote(s=url)}"
    )


def _write_pull_chunks(
    pod: Pod,
    pull_export: PullFullBackupExport,
    target_file: str,
    chunks: list[tuple[int, int]],
) -> None:
    """Write pull data chunks onto the target, a batch at a time."""
    for batch_start in range(0, len(chunks), CBT_PULL_DOWNLOAD_BATCH_SIZE):
        next_batch_start = batch_start + CBT_PULL_DOWNLOAD_BATCH_SIZE
        batch = chunks[batch_start:next_batch_start]
        batch_end = batch_start + len(batch)
        LOGGER.info(
            f"Downloading pull chunks {batch_start + 1}-{batch_end} of {len(chunks)} for VM {pull_export.vm_name}"
        )
        _execute_on_restore_pod(
            pod=pod,
            command=[
                "bash",
                "-c",
                _pull_download_script(
                    pull_export=pull_export,
                    target_file=target_file,
                    chunks=batch,
                ),
            ],
            timeout=TIMEOUT_30MIN,
            failure=(
                f"Could not copy pull backup {pull_export.backup_name} onto {target_file} "
                f"at chunks {batch_start + 1}-{batch_end}"
            ),
        )


def _pull_download_script(
    pull_export: PullFullBackupExport,
    target_file: str,
    chunks: list[tuple[int, int]],
) -> str:
    """Return a shell script that writes each data chunk at its disk offset.

    The response is saved and its size is checked before it is written, so a short body fails here.
    The saved chunk stays off the target filesystem. That filesystem's headroom is for the disk image.
    """
    quoted_chunk = quote(s="/tmp/cbt-pull-chunk")
    quoted_target = quote(s=target_file)
    lines = [
        "set -euo pipefail",
        _pull_token_assignment(),
    ]
    for offset, length in chunks:
        curl_command = _curl_export_command(endpoint=pull_export.data_endpoint, offset=offset, length=length)
        lines.append(
            f"{curl_command} -o {quoted_chunk}\n"
            f"received=$(wc -c < {quoted_chunk})\n"
            f'if [ "$received" -ne {length} ]; then\n'
            f'  echo "pull chunk at offset {offset} has $received bytes, expected {length}" >&2\n'
            f"  exit 1\n"
            f"fi\n"
            f"dd if={quoted_chunk} of={quoted_target} bs=1M "
            f"oflag=seek_bytes seek={offset} conv=notrunc status=none\n"
            f"rm -f {quoted_chunk}"
        )
    lines.append("sync")
    return "\n".join(lines)
