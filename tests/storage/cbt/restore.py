"""CBT push-mode full backup restore.

OpenShift Virtualization has no restore API for changed-block-tracking backups.
These helpers read the backup image, create the target PVC, write the boot disk,
and start the VM. Each fixture owns one of those resources and its cleanup.

The backup is the only source for the VM name, the volume, and the disk bytes.
The caller deletes the source VM before restore so that name can be reused.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from json import JSONDecodeError, loads
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING

from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic.exceptions import NotFoundError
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
    CBT_BOOT_DISK_TEST_DATA_FILE,
    CBT_ENABLED_LABEL,
    CBT_FILESYSTEM_RESTORE_HEADROOM_PERCENT,
    CBT_FILESYSTEM_RESTORE_MIN_HEADROOM_GIB,
    CBT_TARGET_DEVICE_PATH,
    CBT_TARGET_MOUNT_PATH,
    CBT_TARGET_VOLUME_NAME,
    CBT_TEST_DATA,
)
from tests.storage.cbt.utils import BYTES_PER_GIB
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
    """A CBT push restore failed.

    Raised when a backup assumption is not met, a required backup field is missing,
    the qcow2 cannot be selected, a qemu-img command fails or its virtual size cannot be read,
    or a restore PVC bind, restore pod start, or cleanup wait times out.
    """


# restricted-v2 checks the container security context. Leave runAsUser, fsGroup, and
# hostUsers unset here so it assigns the namespace UID and fsGroup.
CBT_RUNNER_POD_SECURITY_CONTEXT: dict[str, Any] = {
    "seccompProfile": {"type": "RuntimeDefault"},
    "runAsNonRoot": True,
}


@dataclass(frozen=True)
class RestoredDiskStorageClassProperties:
    """Storage class, volume mode, and access mode of the source VM boot disk.

    The restored disk uses these values from that disk's PVC.
    """

    storage_class: str
    volume_mode: str
    access_mode: str


@dataclass(frozen=True)
class PushFullBackupImage:
    """Full push backup image selected for restore.

    Attributes:
        vm_name: VM name recorded by the backup.
        volume_name: Single full volume recorded by the backup.
        qcow2_file: Path of that volume's qcow2 on the backup mount.
        virtual_size_bytes: Guest-visible size of the qcow2.
    """

    vm_name: str
    volume_name: str
    qcow2_file: str
    virtual_size_bytes: int


def assert_restored_rhel_vm_data(vm: VirtualMachineForTests) -> None:
    """Assert a restored RHEL VM still has the Linux boot-disk test file.

    The restored VM is always RHEL, so this helper reads the Linux guest path.
    It does not cover a Windows guest.

    Args:
        vm: Running restored RHEL VM.

    Raises:
        AssertionError: When the guest file is missing or has different content.
    """
    run_command_on_vm_and_check_output(
        vm=vm,
        command=f"cat {CBT_BOOT_DISK_TEST_DATA_FILE}",
        expected_result=CBT_TEST_DATA,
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


def start_restored_vm(vm: VirtualMachineForTests) -> None:
    """Start a restored VM and wait until SSH is ready.

    Push restore assumes a RHEL source VM matching the Linux path of ``cbt_enabled_vm``.

    Args:
        vm: Restored VM to start.

    Side effects:
        Starts the VM and waits for SSH.
    """
    LOGGER.info(f"Starting restored VM {vm.name}")
    running_vm(vm=vm, ssh_timeout=TIMEOUT_5MIN)


def delete_restored_vm(vm: VirtualMachineForTests, preserve_setup_error: bool = False) -> None:
    """Delete a restored VM and require that it is gone.

    ``clean_up`` stops the VM before deleting it. A stop timeout skips that deletion and
    leaves the VM holding the restore PVC, so this helper deletes the VM directly.

    Args:
        vm: Restored VM to delete.
        preserve_setup_error: When True, log a cleanup failure and return so an earlier setup error stays raised.

    Raises:
        CbtRestoreError: When the VM is still present after deletion and preserve_setup_error is False.
        ApiException: When the API rejects deletion and preserve_setup_error is False.
        TimeoutExpiredError: When stopping the VM times out and preserve_setup_error is False.
            The VM delete is still attempted before this is raised.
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
        LOGGER.error(f"Restored VM {vm.name} cleanup failed: {cleanup_error}")
        return
    if stop_timeout is None:
        return
    if preserve_setup_error:
        LOGGER.error(f"Restored VM {vm.name} stop timed out during cleanup: {stop_timeout}")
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
    """Raise when a VM is still present after cleanup.

    VirtualMachineForTests.clean_up unconditionally returns True and does not
    report a deletion timeout, so VM existence must be checked separately.

    Args:
        vm: VM whose deletion was just attempted.

    Raises:
        CbtRestoreError: When the VM still exists.
    """
    if vm.exists:
        raise CbtRestoreError(f"Timed out deleting VM {vm.namespace}/{vm.name}")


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
        included_volumes = backup.instance.to_dict()["status"]["includedVolumes"]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup.name} is missing {missing_field}") from missing_field
    try:
        volume_names = [str(volume["volumeName"]) for volume in included_volumes]
        volume_types = [str(volume["type"]) for volume in included_volumes]
    except KeyError as missing_field:
        raise CbtRestoreError(f"Backup {backup.name} volume is missing {missing_field}") from missing_field
    if len(volume_names) != 1:
        raise CbtRestoreError(f"Backup {backup.name} full restore expects one volume, got {volume_names}")
    volume_type = volume_types[0]
    if volume_type != CBT_BACKUP_TYPE_FULL:
        raise CbtRestoreError(
            f"Backup {backup.name} volume {volume_names[0]} type is {volume_type!r}, expected {CBT_BACKUP_TYPE_FULL!r}"
        )
    return volume_names[0]


def read_source_vm_boot_disk_claim(vm: VirtualMachineForTests) -> RestoredDiskStorageClassProperties:
    """Return the storage class, volume mode, and access mode of the source VM boot disk.

    The values come from that disk's PVC. The PVC must name its storage class, volume mode, and access mode.

    Args:
        vm: Source VM whose boot disk claim is still present.

    Returns:
        RestoredDiskStorageClassProperties: Storage class, volume mode, and access mode of the boot disk.

    Raises:
        CbtRestoreError: When the boot disk PVC has no storage class, volume mode, or access mode.
            A lookup error is chained when one was raised.
    """
    pvc_name = vm.data_volume_template["metadata"]["name"]
    pvc = DataVolume(name=pvc_name, namespace=vm.namespace, client=vm.client).pvc
    try:
        spec = pvc.instance.to_dict()["spec"]
        storage_class = spec["storageClassName"]
        volume_mode = spec["volumeMode"]
        access_modes = spec["accessModes"]
    except KeyError as missing_field:
        raise CbtRestoreError(
            f"Source VM boot disk PVC {vm.namespace}/{pvc_name} has no {missing_field}"
        ) from missing_field
    if not storage_class or not volume_mode or not access_modes:
        raise CbtRestoreError(
            f"Source VM boot disk PVC {vm.namespace}/{pvc_name} has no storage class, volume mode, or access mode"
        )
    return RestoredDiskStorageClassProperties(
        storage_class=storage_class,
        volume_mode=volume_mode,
        access_mode=access_modes[0],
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
    with _push_restore_pod(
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


def write_restored_push_volume(
    vm_name: str,
    volume_name: str,
    volume_mode: str,
    target_pvc: PersistentVolumeClaim,
    backup_pvc_name: str,
    qcow2_file: str,
    namespace: str,
    client: DynamicClient,
) -> None:
    """Write the full push-mode qcow2 onto the target PVC and compare the result.

    The restore pod consumes the target PVC, so the Bound wait runs after that pod exists.
    A WaitForFirstConsumer storage class does not bind until then.

    Args:
        vm_name: VM name recorded by the backup.
        volume_name: Volume recorded on the full backup.
        volume_mode: Volume mode of the source VM boot disk.
        target_pvc: Empty claim that receives the raw disk.
        backup_pvc_name: PVC that holds the qcow2 backup.
        qcow2_file: Path of the volume qcow2 on the backup mount.
        namespace: Namespace for the restore pod.
        client: Client used to start the restore pod.

    Raises:
        CbtRestoreError: When the target PVC is not Bound before the wait timeout, or qemu-img
            convert or compare fails. The original error is chained.
    """
    target_file = _target_file(volume_mode=volume_mode)
    target_mounts, target_devices, target_volumes = _target_pod_volumes(
        pvc_name=target_pvc.name,
        volume_mode=volume_mode,
    )
    backup_mounts, backup_volumes = _backup_pod_volumes(backup_pvc_name=backup_pvc_name)
    LOGGER.info(f"Restoring push volume {volume_name} for VM {vm_name}")
    with _push_restore_pod(
        pod_name=f"cbt-rstr-{vm_name}",
        namespace=namespace,
        client=client,
        volume_mounts=[*target_mounts, *backup_mounts],
        volume_devices=target_devices,
        volumes=[*target_volumes, *backup_volumes],
    ) as restore_pod:
        try:
            target_pvc.wait_for_status(status=PersistentVolumeClaim.Status.BOUND, timeout=TIMEOUT_5MIN)
        except TimeoutExpiredError as wait_error:
            raise CbtRestoreError(f"Restore PVC {target_pvc.namespace}/{target_pvc.name} is not Bound") from wait_error
        LOGGER.info(f"Converting {qcow2_file} onto {target_file}")
        _execute_on_restore_pod(
            pod=restore_pod,
            command=["qemu-img", "convert", "-f", "qcow2", "-O", "raw", qcow2_file, target_file],
            timeout=TIMEOUT_30MIN,
            failure=(
                f"qemu-img convert of {qcow2_file} onto {target_file} failed on PVC "
                f"{target_pvc.namespace}/{target_pvc.name}"
            ),
        )
        LOGGER.info(f"Comparing {qcow2_file} with {target_file}")
        _execute_on_restore_pod(
            pod=restore_pod,
            command=["qemu-img", "compare", "-f", "qcow2", "-F", "raw", qcow2_file, target_file],
            timeout=TIMEOUT_30MIN,
            failure=(
                f"qemu-img compare of {qcow2_file} with {target_file} failed on PVC "
                f"{target_pvc.namespace}/{target_pvc.name}"
            ),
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
def _push_restore_pod(
    pod_name: str,
    namespace: str,
    client: DynamicClient,
    volume_mounts: list[dict[str, Any]],
    volumes: list[dict[str, Any]],
    volume_devices: list[dict[str, Any]],
) -> Generator[Pod]:
    """Start a pod that mounts the backup PVC and, when given, the restore target.

    Yields:
        Pod: Running restore pod.

    Raises:
        CbtRestoreError: When the pod is not Running before the wait timeout. The original timeout is chained.
            A pod that is gone before its status can be read is reported in that error.
    """
    container_spec: dict[str, Any] = {
        **POD_CONTAINER_SPEC,
        "name": "cbt-push-restore",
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
        LOGGER.info(f"Starting CBT push restore pod {pod_name} in {namespace}")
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
                f"CBT push restore pod {restore_pod.name} did not start: {wait_error}. status={status}"
            ) from wait_error
        yield restore_pod
