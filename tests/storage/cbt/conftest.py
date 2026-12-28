"""CBT backup fixtures."""

import secrets
from contextlib import ExitStack
from logging import getLogger
from typing import TYPE_CHECKING, Any

import pytest
from ocp_resources.kubevirt import KubeVirt
from ocp_resources.secret import Secret
from pytest_testconfig import config as py_config

from tests.storage.cbt.constants import (
    CBT_BACKUP_TYPE_FULL,
    CBT_CONCURRENT_VM_COUNT,
    CBT_ENABLED_LABEL,
)
from tests.storage.cbt.restore import (
    delete_cbt_vm,
    deployed_restore_target_pvc,
    read_pull_backup_status,
    read_pull_full_backup_export,
    read_push_backup_chain,
    read_source_vm_boot_disk_claim,
    require_vm_deleted,
    running_restored_vm,
    write_restored_pull_volume,
    write_restored_push_volume,
)
from tests.storage.cbt.utils import (
    cbt_backup_pvc,
    cbt_backup_tracker,
    cbt_backup_wait_timeout,
    cbt_enabled_vm,
    cbt_push_backup,
    cbt_source_ref,
    concurrent_backup_type,
    delete_cbt_pull_backup_and_wait_for_export,
    delete_cbt_pull_backups_and_wait_for_exports,
    deploy_cbt_pull_backup,
    incremental_test_data,
    incremental_test_data_file,
    live_migrate_cbt_vm,
    wait_for_pull_backup_export_deleted,
    wait_for_pull_backup_export_ready,
    wait_for_push_backup_complete,
    write_cbt_guest_file,
    write_incremental_data_for_concurrent_vms,
)
from utilities.hco import ResourceEditorValidateHCOReconcile, hco_feature_gates_patch

if TYPE_CHECKING:
    from collections.abc import Generator

    from kubernetes.dynamic import DynamicClient
    from ocp_resources.namespace import Namespace
    from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
    from ocp_resources.virtual_machine_backup import VirtualMachineBackup

    from tests.storage.cbt.restore import PullFullBackupExport, PushFullBackupImage, RestoredDiskStorageClassProperties
    from utilities.virt import VirtualMachineForTests

LOGGER = getLogger(name=__name__)


@pytest.fixture(scope="module")
def cbt_hco_configured(
    admin_client,
    hco_namespace,
    hyperconverged_resource_scope_module,
):
    """
    Enable incremental backup and CBT VM label selectors in HyperConverged CR.

    Yields while both settings remain configured.
    """
    spec_patch = hco_feature_gates_patch(
        hco_resource=hyperconverged_resource_scope_module,
        enable=["incrementalBackup"],
    )
    spec_patch["spec"]["virtualization"] = {
        "changedBlockTrackingLabelSelectors": {
            "virtualMachineLabelSelector": {"matchLabels": CBT_ENABLED_LABEL},
        }
    }
    with ResourceEditorValidateHCOReconcile(
        patches={
            hyperconverged_resource_scope_module: spec_patch,
        },
        list_resource_reconcile=[KubeVirt],
        wait_for_reconcile_post_update=True,
        admin_client=admin_client,
        hco_namespace=hco_namespace.name,
    ):
        yield


@pytest.fixture()
def vm_with_cbt_label(
    request,
    unprivileged_client,
    namespace,
    cbt_hco_configured,
    unique_suffix,
):
    """
    VM with CBT enabled, started, and test data written.

    request.param (dict):
        name: VM name prefix.
        data_disk_count: Optional int (default 0). Number of blank data disks (named
            "cbt-datadisk-<index>-<unique_suffix>") to attach before first start (avoiding a
            restart). On Linux VMs, test data is also written to those disks in addition to
            the boot disk. Must be 0 when windows is True.
        storage_class_fixture: Optional fixture name that provides the VM disk storage class.
            Defaults to storage_class_name_scope_module.
        windows: Optional bool (default False). Create a Windows Server 2022 VM with persistent
            vTPM and EFI.
        data_source_fixture: Optional fixture name for the boot-disk DataSource. Defaults to
            rhel9_data_source_scope_session, or windows_validation_os_images_data_source_scope_session
            when windows is True.

    Returns:
        VirtualMachine: Running VM with CBT enabled and test data written
    """
    windows = request.param.get("windows", False)
    storage_class = request.getfixturevalue(
        argname=request.param.get("storage_class_fixture", "storage_class_name_scope_module")
    )
    default_data_source_fixture = (
        "windows_validation_os_images_data_source_scope_session" if windows else "rhel9_data_source_scope_session"
    )
    data_source = request.getfixturevalue(argname=request.param.get("data_source_fixture", default_data_source_fixture))
    with cbt_enabled_vm(
        name=f"{request.param['name']}-{unique_suffix}",
        namespace=namespace.name,
        client=unprivileged_client,
        data_source=data_source,
        storage_class=storage_class,
        unique_suffix=unique_suffix,
        data_disk_count=request.param.get("data_disk_count", 0),
        windows=windows,
    ) as vm:
        yield vm


@pytest.fixture()
def backup_tracker_for_vm(
    unprivileged_client,
    namespace,
    vm_with_cbt_label,
):
    """
    VirtualMachineBackupTracker for the VM.

    Returns:
        VirtualMachineBackupTracker: Backup tracker for the VM
    """
    with cbt_backup_tracker(
        namespace=namespace.name,
        client=unprivileged_client,
        vm=vm_with_cbt_label,
    ) as tracker:
        yield tracker


@pytest.fixture()
def backup_tracker_source(backup_tracker_for_vm):
    """
    VirtualMachineBackup.spec.source reference for the VM backup tracker.

    Returns:
        dict: Backup tracker source reference
    """
    return cbt_source_ref(resource=backup_tracker_for_vm)


@pytest.fixture()
def push_backup_pvc(
    unprivileged_client,
    namespace,
    vm_with_cbt_label,
    unique_suffix,
):
    """
    RWO PVC for storing push-mode backup output on the cluster default storage class.

    Returns:
        PersistentVolumeClaim: PVC for push-mode backup storage
    """
    with cbt_backup_pvc(
        name=f"cbt-backup-{unique_suffix}",
        namespace=namespace.name,
        client=unprivileged_client,
        vm=vm_with_cbt_label,
        storage_class=py_config["default_storage_class"],
    ) as pvc:
        yield pvc


@pytest.fixture()
def pull_backup_staging_pvc(
    unprivileged_client,
    namespace,
    vm_with_cbt_label,
    unique_suffix,
):
    """
    RWO staging PVC for pull-mode backup export on the cluster default storage class.

    Returns:
        PersistentVolumeClaim: Staging PVC for the pull-mode export
    """
    with cbt_backup_pvc(
        name=f"cbt-staging-{unique_suffix}",
        namespace=namespace.name,
        client=unprivileged_client,
        vm=vm_with_cbt_label,
        storage_class=py_config["default_storage_class"],
    ) as pvc:
        yield pvc


@pytest.fixture()
def pull_mode_token_secret(
    unprivileged_client,
    namespace,
    unique_suffix,
):
    """
    User-provided export token secret for pull-mode backup authentication.

    Returns:
        Secret: Pull-mode token secret
    """
    with Secret(
        name=f"cbt-pull-token-{unique_suffix}",
        namespace=namespace.name,
        client=unprivileged_client,
        string_data={"token": secrets.token_urlsafe(nbytes=16)},
    ) as secret:
        yield secret


@pytest.fixture()
def completed_push_backup_chain(
    request,
    unprivileged_client,
    namespace,
    push_backup_pvc,
    vm_with_cbt_label,
    backup_tracker_source,
    unique_suffix,
):
    """
    Sequential push-mode backup chain: a full backup followed by incremental backups.

    request.param (dict):
        incremental_count: Number of incremental backups to perform after the full backup.
            Use 0 for a full-backup-only chain.

    Side effects:
        Writes new test data to the VM before each incremental backup.

    Returns:
        list[VirtualMachineBackup]: Every backup in the chain, in order (full backup first,
            followed by each incremental backup).
    """
    incremental_count = request.param["incremental_count"]
    backup_wait_timeout = cbt_backup_wait_timeout(vm=vm_with_cbt_label)
    with ExitStack() as stack:
        backups = []
        full_backup = stack.enter_context(
            cm=cbt_push_backup(
                name=f"full-push-{unique_suffix}",
                namespace=namespace.name,
                client=unprivileged_client,
                pvc_name=push_backup_pvc.name,
                source=backup_tracker_source,
                force_full_backup=True,
            )
        )
        wait_for_push_backup_complete(backup=full_backup, wait_timeout=backup_wait_timeout)
        backups.append(full_backup)
        for incremental_index in range(1, incremental_count + 1):
            write_cbt_guest_file(
                vm=vm_with_cbt_label,
                filename=incremental_test_data_file(index=incremental_index, vm=vm_with_cbt_label),
                content=incremental_test_data(index=incremental_index),
            )
            incremental_backup = stack.enter_context(
                cm=cbt_push_backup(
                    name=f"incr{incremental_index}-push-{unique_suffix}",
                    namespace=namespace.name,
                    client=unprivileged_client,
                    pvc_name=push_backup_pvc.name,
                    source=backup_tracker_source,
                    force_full_backup=False,
                )
            )
            wait_for_push_backup_complete(backup=incremental_backup, wait_timeout=backup_wait_timeout)
            backups.append(incremental_backup)
        yield backups


@pytest.fixture()
def push_backups_for_restore(request: pytest.FixtureRequest) -> list[VirtualMachineBackup]:
    """Push backups read by the restore fixtures.

    The default chain is ``completed_push_backup_chain``. Parametrize this fixture with another
    fixture name when the backups come from a different setup, such as a chain taken after live
    migration.

    Returns:
        list[VirtualMachineBackup]: Full backup first, then each incremental backup.
    """
    source_fixture = getattr(request, "param", "completed_push_backup_chain")
    return request.getfixturevalue(argname=source_fixture)


@pytest.fixture()
def source_vm_boot_disk_claim(
    vm_with_cbt_label: VirtualMachineForTests,
    push_backups_for_restore: list[VirtualMachineBackup],
) -> RestoredDiskStorageClassProperties:
    """Storage class, volume mode, and access mode of the source VM boot disk.

    Read while the source VM still exists. The restored disk uses these values.
    """
    LOGGER.info(
        f"Reading boot disk claim for VM {vm_with_cbt_label.name} after backup {push_backups_for_restore[0].name}"
    )
    return read_source_vm_boot_disk_claim(vm=vm_with_cbt_label)


@pytest.fixture()
def deleted_cbt_source_vm(
    vm_with_cbt_label: VirtualMachineForTests,
    push_backups_for_restore: list[VirtualMachineBackup],
    source_vm_boot_disk_claim: RestoredDiskStorageClassProperties,
) -> Generator[VirtualMachineForTests]:
    """Source VM removed after the push backup, so the restored VM can reuse its name.

    The boot disk claim is read before this fixture deletes the VM.

    Yields:
        VirtualMachineForTests: The deleted source VM.

    Raises:
        CbtRestoreError: When the source VM or its instance is still present after deletion.
    """
    LOGGER.info(
        f"Deleting source VM {vm_with_cbt_label.name} after push backup {push_backups_for_restore[0].name}; "
        f"boot disk volume mode is {source_vm_boot_disk_claim.volume_mode}"
    )
    vm_with_cbt_label.clean_up(wait=True)
    require_vm_deleted(vm=vm_with_cbt_label)
    yield vm_with_cbt_label


@pytest.fixture()
def push_full_backup_image(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    deleted_cbt_source_vm: VirtualMachineForTests,
    push_backups_for_restore: list[VirtualMachineBackup],
    push_backup_pvc: PersistentVolumeClaim,
) -> PushFullBackupImage:
    """Push backup image selected for restore.

    The source VM is already deleted. A full backup uses the original push image reader.
    An incremental chain keeps that full image and adds each newer qcow2.

    Returns:
        PushFullBackupImage: VM name, volume, full qcow2, and any incremental qcow2 paths.
    """
    LOGGER.info(f"Reading push backup image for deleted source VM {deleted_cbt_source_vm.name}")
    return read_push_backup_chain(
        backups=push_backups_for_restore,
        backup_pvc_name=push_backup_pvc.name,
        namespace=namespace.name,
        client=unprivileged_client,
    )


@pytest.fixture()
def restore_target_pvc(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    push_full_backup_image: PushFullBackupImage,
    source_vm_boot_disk_claim: RestoredDiskStorageClassProperties,
) -> Generator[PersistentVolumeClaim]:
    """Empty PVC sized for the push backup image.

    The restored disk uses the source boot disk's storage class, volume mode, and access mode.
    Binding is left to the restore pod.

    Yields:
        PersistentVolumeClaim: Restore target PVC.

    Raises:
        CbtRestoreError: When the PVC delete times out after the PVC was created.
        ApiException: When PVC deletion is rejected after the PVC was created.
    """
    with deployed_restore_target_pvc(
        vm_name=push_full_backup_image.vm_name,
        virtual_size_bytes=push_full_backup_image.virtual_size_bytes,
        boot_disk=source_vm_boot_disk_claim,
        namespace=namespace.name,
        client=unprivileged_client,
    ) as target_pvc:
        yield target_pvc


@pytest.fixture()
def restored_push_disk(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    push_full_backup_image: PushFullBackupImage,
    restore_target_pvc: PersistentVolumeClaim,
    push_backup_pvc: PersistentVolumeClaim,
    source_vm_boot_disk_claim: RestoredDiskStorageClassProperties,
) -> PersistentVolumeClaim:
    """Boot disk written from the push backup onto the restore target PVC.

    The target PVC is created and deleted by ``restore_target_pvc``.

    Returns:
        PersistentVolumeClaim: Target PVC after the backup image has been converted onto it.
    """
    LOGGER.info(f"Writing restored disk for VM {push_full_backup_image.vm_name} onto PVC {restore_target_pvc.name}")
    write_restored_push_volume(
        vm_name=push_full_backup_image.vm_name,
        volume_name=push_full_backup_image.volume_name,
        volume_mode=source_vm_boot_disk_claim.volume_mode,
        target_pvc=restore_target_pvc,
        backup_pvc_name=push_backup_pvc.name,
        qcow2_file=push_full_backup_image.qcow2_file,
        incremental_qcow2_files=push_full_backup_image.incremental_qcow2_files,
        namespace=namespace.name,
        client=unprivileged_client,
    )
    return restore_target_pvc


@pytest.fixture()
def restored_vm_from_push_chain(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    push_full_backup_image: PushFullBackupImage,
    restored_push_disk: PersistentVolumeClaim,
) -> Generator[VirtualMachineForTests]:
    """Running VM restored from the completed push-mode backup chain.

    Push restore assumes a RHEL source VM matching the Linux path of ``cbt_enabled_vm``:
    ``U1_SMALL``, the RHEL 9 preference, and the RHEL OS flavor.

    Yields:
        VirtualMachineForTests: Restored RHEL VM.

    Raises:
        CbtRestoreError: When the restored VM is still present after a successful start.
        ApiException: When deletion is rejected after a successful start.
        TimeoutExpiredError: When stopping the VM times out after a successful start.
    """
    LOGGER.info(f"Creating restored VM {push_full_backup_image.vm_name} from PVC {restored_push_disk.name}")
    with running_restored_vm(
        vm_name=push_full_backup_image.vm_name,
        target_pvc=restored_push_disk,
        namespace=namespace.name,
        client=unprivileged_client,
    ) as restored_vm:
        yield restored_vm


@pytest.fixture()
def ready_pull_full_backup(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    pull_backup_staging_pvc: PersistentVolumeClaim,
    pull_mode_token_secret: Secret,
    vm_with_cbt_label: VirtualMachineForTests,
    backup_tracker_source: dict[str, str],
    unique_suffix: str,
) -> Generator[VirtualMachineBackup]:
    """Pull-mode full backup left at ExportReady so the test can copy it.

    Yields:
        VirtualMachineBackup: The full backup, still exporting.

    Side effects:
        Deletes the backup and waits for its export to disappear on exit.
    """
    backup_wait_timeout = cbt_backup_wait_timeout(vm=vm_with_cbt_label)
    backup = deploy_cbt_pull_backup(
        name=f"full-pull-{unique_suffix}",
        namespace=namespace.name,
        client=unprivileged_client,
        token_secret_name=pull_mode_token_secret.name,
        pvc_name=pull_backup_staging_pvc.name,
        source=backup_tracker_source,
        force_full_backup=True,
    )
    try:
        wait_for_pull_backup_export_ready(backup=backup, wait_timeout=backup_wait_timeout)
        yield backup
    finally:
        delete_cbt_pull_backup_and_wait_for_export(backup=backup)


@pytest.fixture()
def pull_full_backup_status(ready_pull_full_backup: VirtualMachineBackup) -> dict[str, Any]:
    """Backup status captured while the pull export is ready and the source VM is still running.

    Deleting the source VM can change the live backup status. The test asserts this copy.

    Returns:
        dict[str, Any]: VirtualMachineBackup status at ExportReady.

    Raises:
        CbtRestoreError: When the backup has no status.
        NotFoundError: When the backup no longer exists.
    """
    LOGGER.info(f"Recording pull backup status for {ready_pull_full_backup.name}")
    return read_pull_backup_status(backup=ready_pull_full_backup)


@pytest.fixture()
def pull_full_backup_export(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    vm_with_cbt_label: VirtualMachineForTests,
    ready_pull_full_backup: VirtualMachineBackup,
    pull_full_backup_status: dict[str, Any],
) -> PullFullBackupExport:
    """Certificate and endpoints of the ready pull-mode full backup.

    Read while the source VM is still serving the export.

    Returns:
        PullFullBackupExport: Export identity and endpoints.

    Raises:
        CbtRestoreError: When the backup is not one full volume or has no export endpoint.
    """
    LOGGER.info(f"Reading pull export for backup {ready_pull_full_backup.name} on VM {vm_with_cbt_label.name}")
    return read_pull_full_backup_export(
        backup=ready_pull_full_backup,
        backup_status=pull_full_backup_status,
        source_vm=vm_with_cbt_label,
        namespace=namespace.name,
        client=unprivileged_client,
    )


@pytest.fixture()
def pull_source_vm_boot_disk_claim(
    vm_with_cbt_label: VirtualMachineForTests,
    ready_pull_full_backup: VirtualMachineBackup,
) -> RestoredDiskStorageClassProperties:
    """Storage class, volume mode, access mode, and PVC request of the source boot disk.

    Read while the source VM still exists. The target claim uses the PVC request. The copy size
    comes from the export map.
    """
    LOGGER.info(
        f"Reading boot disk claim for VM {vm_with_cbt_label.name} after pull backup {ready_pull_full_backup.name}"
    )
    return read_source_vm_boot_disk_claim(vm=vm_with_cbt_label)


@pytest.fixture()
def pull_restore_target_pvc(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    pull_full_backup_export: PullFullBackupExport,
    pull_source_vm_boot_disk_claim: RestoredDiskStorageClassProperties,
) -> Generator[PersistentVolumeClaim]:
    """Empty PVC sized for the pull backup image.

    The restored disk uses the source boot disk's storage class, volume mode, access mode, and requested size.
    Binding is left to the restore pod.

    Yields:
        PersistentVolumeClaim: Restore target PVC.

    Raises:
        CbtRestoreError: When the PVC delete times out after the PVC was created.
        ApiException: When PVC deletion is rejected after the PVC was created.
    """
    with deployed_restore_target_pvc(
        vm_name=pull_full_backup_export.vm_name,
        virtual_size_bytes=pull_source_vm_boot_disk_claim.size_bytes,
        boot_disk=pull_source_vm_boot_disk_claim,
        namespace=namespace.name,
        client=unprivileged_client,
    ) as target_pvc:
        yield target_pvc


@pytest.fixture()
def restored_pull_disk(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    pull_full_backup_export: PullFullBackupExport,
    pull_restore_target_pvc: PersistentVolumeClaim,
    pull_source_vm_boot_disk_claim: RestoredDiskStorageClassProperties,
    pull_mode_token_secret: Secret,
) -> PersistentVolumeClaim:
    """Boot disk written from the pull backup onto the restore target PVC.

    The source VM is still serving the export. The target PVC is created and deleted by
    ``pull_restore_target_pvc``.

    Returns:
        PersistentVolumeClaim: Target PVC after the backup image has been copied onto it.
    """
    LOGGER.info(
        f"Writing restored disk for VM {pull_full_backup_export.vm_name} onto PVC {pull_restore_target_pvc.name}"
    )
    write_restored_pull_volume(
        pull_export=pull_full_backup_export,
        boot_disk=pull_source_vm_boot_disk_claim,
        target_pvc=pull_restore_target_pvc,
        token_secret_name=pull_mode_token_secret.name,
        namespace=namespace.name,
        client=unprivileged_client,
    )
    return pull_restore_target_pvc


@pytest.fixture()
def deleted_pull_source_vm(
    vm_with_cbt_label: VirtualMachineForTests,
    ready_pull_full_backup: VirtualMachineBackup,
    pull_source_vm_boot_disk_claim: RestoredDiskStorageClassProperties,
    restored_pull_disk: PersistentVolumeClaim,
) -> Generator[VirtualMachineForTests]:
    """Source VM removed after the pull backup has been copied, so the restored VM can reuse its name.

    The export is served by the source VM, so the disk is copied first. This fixture then deletes
    the backup and waits for the export to disappear before deleting the VM. The export server can
    keep virt-launcher up, and the restored VM looks up the instance by name. A stop timeout still
    deletes the VM. The restore continues once that VM and its instance are gone.

    Yields:
        VirtualMachineForTests: The deleted source VM.

    Raises:
        CbtRestoreError: When the source VM or its instance is still present after deletion.
        ApiException: When the API rejects deletion.
        RuntimeError: When the export is still present after the backup is deleted.
    """
    LOGGER.info(
        f"Deleting pull backup {ready_pull_full_backup.name} after copying it onto PVC {restored_pull_disk.name}"
    )
    delete_cbt_pull_backup_and_wait_for_export(backup=ready_pull_full_backup)
    LOGGER.info(
        f"Deleting source VM {vm_with_cbt_label.name}; "
        f"boot disk volume mode is {pull_source_vm_boot_disk_claim.volume_mode}"
    )
    delete_cbt_vm(vm=vm_with_cbt_label, allow_stop_timeout=True)
    yield vm_with_cbt_label


@pytest.fixture()
def restored_vm_from_pull_backup(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    pull_full_backup_export: PullFullBackupExport,
    restored_pull_disk: PersistentVolumeClaim,
    deleted_pull_source_vm: VirtualMachineForTests,
) -> Generator[VirtualMachineForTests]:
    """Running VM restored from the ready pull-mode full backup.

    Pull restore assumes a RHEL source VM matching the Linux path of ``cbt_enabled_vm``:
    ``U1_SMALL``, the RHEL 9 preference, and the RHEL OS flavor.

    Yields:
        VirtualMachineForTests: Restored RHEL VM.

    Raises:
        CbtRestoreError: When the restored VM is still present after a successful start.
        ApiException: When deletion is rejected after a successful start.
        TimeoutExpiredError: When stopping the VM times out after a successful start.
    """
    LOGGER.info(
        f"Creating restored VM {pull_full_backup_export.vm_name} from PVC {restored_pull_disk.name} "
        f"after deleting source VM {deleted_pull_source_vm.name}"
    )
    with running_restored_vm(
        vm_name=pull_full_backup_export.vm_name,
        target_pvc=restored_pull_disk,
        namespace=namespace.name,
        client=unprivileged_client,
    ) as restored_vm:
        yield restored_vm


@pytest.fixture()
def ready_pull_backup_chain(
    request,
    unprivileged_client,
    namespace,
    pull_backup_staging_pvc,
    pull_mode_token_secret,
    vm_with_cbt_label,
    backup_tracker_source,
    unique_suffix,
):
    """
    Sequential pull-mode backup chain: a full backup followed by incremental backups.

    Each backup's export must be deleted before the next backup can reuse the staging PVC, so
    name and status are copied immediately after export becomes ready. Only the last backup in
    the chain still exists when this fixture yields.

    request.param (dict):
        incremental_count: Number of incremental backups to perform after the full backup.
            Use 0 for a full-backup-only chain.

    Side effects:
        Writes new test data to the VM before each incremental backup.

    Returns:
        list[tuple[str, Any]]: (backup name, backup status) for every backup in the chain, in
            order (full backup first, followed by each incremental backup).
    """
    incremental_count = request.param["incremental_count"]
    backup_wait_timeout = cbt_backup_wait_timeout(vm=vm_with_cbt_label)
    completed_backups = []
    current_backup = deploy_cbt_pull_backup(
        name=f"full-pull-{unique_suffix}",
        namespace=namespace.name,
        client=unprivileged_client,
        token_secret_name=pull_mode_token_secret.name,
        pvc_name=pull_backup_staging_pvc.name,
        source=backup_tracker_source,
        force_full_backup=True,
    )
    try:
        wait_for_pull_backup_export_ready(backup=current_backup, wait_timeout=backup_wait_timeout)
        completed_backups.append((current_backup.name, current_backup.instance.to_dict()["status"]))
        for incremental_index in range(1, incremental_count + 1):
            delete_cbt_pull_backup_and_wait_for_export(backup=current_backup)
            write_cbt_guest_file(
                vm=vm_with_cbt_label,
                filename=incremental_test_data_file(index=incremental_index, vm=vm_with_cbt_label),
                content=incremental_test_data(index=incremental_index),
            )
            current_backup = deploy_cbt_pull_backup(
                name=f"incr{incremental_index}-pull-{unique_suffix}",
                namespace=namespace.name,
                client=unprivileged_client,
                token_secret_name=pull_mode_token_secret.name,
                pvc_name=pull_backup_staging_pvc.name,
                source=backup_tracker_source,
                force_full_backup=False,
            )
            wait_for_pull_backup_export_ready(backup=current_backup, wait_timeout=backup_wait_timeout)
            completed_backups.append((current_backup.name, current_backup.instance.to_dict()["status"]))
        yield completed_backups
    finally:
        final_backup_name = current_backup.name
        current_backup.clean_up()
        wait_for_pull_backup_export_deleted(
            name=final_backup_name,
            namespace=namespace.name,
            client=unprivileged_client,
        )


@pytest.fixture()
def completed_push_backup_after_live_migration(
    unprivileged_client,
    namespace,
    vm_with_cbt_label,
    push_backup_pvc,
    backup_tracker_source,
    unique_suffix,
    admin_client,
):
    """Full push-mode backup, live-migrate the VM, then one incremental push-mode backup.

    Returns:
        list[VirtualMachineBackup]: The full backup followed by the post-migration incremental backup.
    """
    backup_wait_timeout = cbt_backup_wait_timeout(vm=vm_with_cbt_label)
    with ExitStack() as stack:
        full_backup = stack.enter_context(
            cm=cbt_push_backup(
                name=f"full-push-{unique_suffix}",
                namespace=namespace.name,
                client=unprivileged_client,
                pvc_name=push_backup_pvc.name,
                source=backup_tracker_source,
                force_full_backup=True,
            )
        )
        wait_for_push_backup_complete(backup=full_backup, wait_timeout=backup_wait_timeout)
        live_migrate_cbt_vm(vm=vm_with_cbt_label, client=admin_client)
        write_cbt_guest_file(
            vm=vm_with_cbt_label,
            filename=incremental_test_data_file(index=1, vm=vm_with_cbt_label),
            content=incremental_test_data(index=1),
        )
        incremental_backup = stack.enter_context(
            cm=cbt_push_backup(
                name=f"incr1-push-{unique_suffix}",
                namespace=namespace.name,
                client=unprivileged_client,
                pvc_name=push_backup_pvc.name,
                source=backup_tracker_source,
                force_full_backup=False,
            )
        )
        wait_for_push_backup_complete(backup=incremental_backup, wait_timeout=backup_wait_timeout)
        yield [full_backup, incremental_backup]


@pytest.fixture()
def ready_pull_backup_after_live_migration(
    unprivileged_client,
    namespace,
    vm_with_cbt_label,
    pull_backup_staging_pvc,
    pull_mode_token_secret,
    backup_tracker_source,
    unique_suffix,
    admin_client,
):
    """Full pull-mode backup, live-migrate the VM, then one incremental pull-mode backup.

    The full backup's export is deleted before live migration. An active pull-mode
    export holds the VM, so migration cannot complete until the export is gone. Name
    and status of the full backup are copied immediately after export becomes ready.

    Returns:
        list[tuple[str, Any]]: (backup name, backup status) for the full backup and the
            post-migration incremental backup, in that order.
    """
    backup_wait_timeout = cbt_backup_wait_timeout(vm=vm_with_cbt_label)
    completed_backups = []
    current_backup = deploy_cbt_pull_backup(
        name=f"full-pull-{unique_suffix}",
        namespace=namespace.name,
        client=unprivileged_client,
        token_secret_name=pull_mode_token_secret.name,
        pvc_name=pull_backup_staging_pvc.name,
        source=backup_tracker_source,
        force_full_backup=True,
    )
    try:
        wait_for_pull_backup_export_ready(backup=current_backup, wait_timeout=backup_wait_timeout)
        completed_backups.append((current_backup.name, current_backup.instance.to_dict()["status"]))
        delete_cbt_pull_backup_and_wait_for_export(backup=current_backup)
        current_backup = None
        live_migrate_cbt_vm(vm=vm_with_cbt_label, client=admin_client)
        write_cbt_guest_file(
            vm=vm_with_cbt_label,
            filename=incremental_test_data_file(index=1, vm=vm_with_cbt_label),
            content=incremental_test_data(index=1),
        )
        current_backup = deploy_cbt_pull_backup(
            name=f"incr1-pull-{unique_suffix}",
            namespace=namespace.name,
            client=unprivileged_client,
            token_secret_name=pull_mode_token_secret.name,
            pvc_name=pull_backup_staging_pvc.name,
            source=backup_tracker_source,
            force_full_backup=False,
        )
        wait_for_pull_backup_export_ready(backup=current_backup, wait_timeout=backup_wait_timeout)
        completed_backups.append((current_backup.name, current_backup.instance.to_dict()["status"]))
        yield completed_backups
    finally:
        if current_backup is not None:
            final_backup_name = current_backup.name
            current_backup.clean_up()
            wait_for_pull_backup_export_deleted(
                name=final_backup_name,
                namespace=namespace.name,
                client=unprivileged_client,
            )


@pytest.fixture()
def concurrent_cbt_vms(
    unprivileged_client,
    namespace,
    cbt_hco_configured,
    rhel9_data_source_scope_session,
    unique_suffix,
    storage_class_name_scope_module,
):
    """Running CBT-enabled VMs with test data written to each boot disk.

    Returns:
        list[VirtualMachineForTests]: Running VMs, in index order. The first
            CBT_CONCURRENT_INCREMENTAL_COUNT VMs are the ones that take an incremental backup.
    """
    with ExitStack() as stack:
        vms = []
        for vm_index in range(1, CBT_CONCURRENT_VM_COUNT + 1):
            LOGGER.info(f"Creating concurrent CBT VM {vm_index} of {CBT_CONCURRENT_VM_COUNT}")
            vm = stack.enter_context(
                cm=cbt_enabled_vm(
                    name=f"cbt-conc-{vm_index}-{unique_suffix}",
                    namespace=namespace.name,
                    client=unprivileged_client,
                    data_source=rhel9_data_source_scope_session,
                    storage_class=storage_class_name_scope_module,
                    unique_suffix=unique_suffix,
                )
            )
            vms.append(vm)
        yield vms


@pytest.fixture()
def concurrent_cbt_backup_trackers(
    unprivileged_client,
    namespace,
    concurrent_cbt_vms,
):
    """Backup tracker for each concurrent CBT VM, in the same order as the VMs.

    Returns:
        list[VirtualMachineBackupTracker]: Tracker for each VM.
    """
    with ExitStack() as stack:
        trackers = []
        for vm in concurrent_cbt_vms:
            trackers.append(
                stack.enter_context(
                    cm=cbt_backup_tracker(
                        namespace=namespace.name,
                        client=unprivileged_client,
                        vm=vm,
                    )
                )
            )
        yield trackers


@pytest.fixture()
def concurrent_push_backup_pvcs(
    unprivileged_client,
    namespace,
    concurrent_cbt_vms,
    unique_suffix,
):
    """Push-mode backup PVC for each concurrent CBT VM, in the same order as the VMs.

    Returns:
        list[PersistentVolumeClaim]: Backup PVC for each VM.
    """
    with ExitStack() as stack:
        pvcs = []
        for vm_index, vm in enumerate(concurrent_cbt_vms, start=1):
            pvcs.append(
                stack.enter_context(
                    cm=cbt_backup_pvc(
                        name=f"cbt-backup-{vm_index}-{unique_suffix}",
                        namespace=namespace.name,
                        client=unprivileged_client,
                        vm=vm,
                        storage_class=py_config["default_storage_class"],
                    )
                )
            )
        yield pvcs


@pytest.fixture()
def concurrent_pull_staging_pvcs(
    unprivileged_client,
    namespace,
    concurrent_cbt_vms,
    unique_suffix,
):
    """Pull-mode staging PVC for each concurrent CBT VM, in the same order as the VMs.

    Returns:
        list[PersistentVolumeClaim]: Staging PVC for each VM.
    """
    with ExitStack() as stack:
        pvcs = []
        for vm_index, vm in enumerate(concurrent_cbt_vms, start=1):
            pvcs.append(
                stack.enter_context(
                    cm=cbt_backup_pvc(
                        name=f"cbt-staging-{vm_index}-{unique_suffix}",
                        namespace=namespace.name,
                        client=unprivileged_client,
                        vm=vm,
                        storage_class=py_config["default_storage_class"],
                    )
                )
            )
        yield pvcs


@pytest.fixture()
def completed_concurrent_push_backups(
    unprivileged_client,
    namespace,
    concurrent_cbt_vms,
    concurrent_cbt_backup_trackers,
    concurrent_push_backup_pvcs,
    unique_suffix,
):
    """Simultaneous push-mode backups across all concurrent VMs.

    VMs whose concurrent backup is incremental first get a completed full backup and new
    guest data. Every concurrent backup is created before any of them is waited on.

    Returns:
        list[VirtualMachineBackup]: Concurrent-wave backups, in the same order as the VMs.
    """
    with ExitStack() as stack:
        preparatory_backups = []
        for backup_index, vm in enumerate(concurrent_cbt_vms):
            if concurrent_backup_type(backup_index=backup_index) == CBT_BACKUP_TYPE_FULL:
                continue
            LOGGER.info(f"Starting preparatory full push backup for VM {vm.name}")
            preparatory_backups.append((
                vm,
                stack.enter_context(
                    cm=cbt_push_backup(
                        name=f"prep-full-push-{backup_index + 1}-{unique_suffix}",
                        namespace=namespace.name,
                        client=unprivileged_client,
                        pvc_name=concurrent_push_backup_pvcs[backup_index].name,
                        source=cbt_source_ref(resource=concurrent_cbt_backup_trackers[backup_index]),
                        force_full_backup=True,
                    )
                ),
            ))
        for vm, preparatory_backup in preparatory_backups:
            wait_for_push_backup_complete(
                backup=preparatory_backup,
                wait_timeout=cbt_backup_wait_timeout(vm=vm),
            )
        write_incremental_data_for_concurrent_vms(vms=concurrent_cbt_vms)
        concurrent_backups = []
        for backup_index, vm in enumerate(concurrent_cbt_vms):
            force_full_backup = concurrent_backup_type(backup_index=backup_index) == CBT_BACKUP_TYPE_FULL
            backup_name_prefix = "full" if force_full_backup else "incr"
            LOGGER.info(f"Starting concurrent push backup {backup_name_prefix} for VM {vm.name}")
            concurrent_backups.append((
                vm,
                stack.enter_context(
                    cm=cbt_push_backup(
                        name=f"{backup_name_prefix}-push-{backup_index + 1}-{unique_suffix}",
                        namespace=namespace.name,
                        client=unprivileged_client,
                        pvc_name=concurrent_push_backup_pvcs[backup_index].name,
                        source=cbt_source_ref(resource=concurrent_cbt_backup_trackers[backup_index]),
                        force_full_backup=force_full_backup,
                    )
                ),
            ))
        LOGGER.info(f"Waiting for {len(concurrent_backups)} simultaneous push-mode backups")
        for vm, concurrent_backup in concurrent_backups:
            wait_for_push_backup_complete(
                backup=concurrent_backup,
                wait_timeout=cbt_backup_wait_timeout(vm=vm),
            )
        yield [concurrent_backup for _, concurrent_backup in concurrent_backups]


@pytest.fixture()
def ready_concurrent_pull_backups(
    unprivileged_client,
    namespace,
    concurrent_cbt_vms,
    concurrent_cbt_backup_trackers,
    concurrent_pull_staging_pvcs,
    pull_mode_token_secret,
    unique_suffix,
):
    """Simultaneous pull-mode backups across all concurrent VMs.

    VMs whose concurrent backup is incremental first get a completed full backup. That export
    is deleted, then new guest data is written. Every concurrent backup is created before any
    of them is waited on. Name and status stay on the backup objects until this fixture exits.

    Returns:
        list[VirtualMachineBackup]: Concurrent-wave backups, in the same order as the VMs.
    """
    deployed_backups = []
    try:
        preparatory_backups = []
        for backup_index, vm in enumerate(concurrent_cbt_vms):
            if concurrent_backup_type(backup_index=backup_index) == CBT_BACKUP_TYPE_FULL:
                continue
            LOGGER.info(f"Starting preparatory full pull backup for VM {vm.name}")
            preparatory_backup = deploy_cbt_pull_backup(
                name=f"prep-full-pull-{backup_index + 1}-{unique_suffix}",
                namespace=namespace.name,
                client=unprivileged_client,
                token_secret_name=pull_mode_token_secret.name,
                pvc_name=concurrent_pull_staging_pvcs[backup_index].name,
                source=cbt_source_ref(resource=concurrent_cbt_backup_trackers[backup_index]),
                force_full_backup=True,
            )
            preparatory_backups.append((vm, preparatory_backup))
            deployed_backups.append(preparatory_backup)
        for vm, preparatory_backup in preparatory_backups:
            wait_for_pull_backup_export_ready(
                backup=preparatory_backup,
                wait_timeout=cbt_backup_wait_timeout(vm=vm),
            )
            delete_cbt_pull_backup_and_wait_for_export(backup=preparatory_backup)
            deployed_backups.remove(preparatory_backup)
        write_incremental_data_for_concurrent_vms(vms=concurrent_cbt_vms)
        concurrent_backups = []
        for backup_index, vm in enumerate(concurrent_cbt_vms):
            force_full_backup = concurrent_backup_type(backup_index=backup_index) == CBT_BACKUP_TYPE_FULL
            backup_name_prefix = "full" if force_full_backup else "incr"
            LOGGER.info(f"Starting concurrent pull backup {backup_name_prefix} for VM {vm.name}")
            concurrent_backup = deploy_cbt_pull_backup(
                name=f"{backup_name_prefix}-pull-{backup_index + 1}-{unique_suffix}",
                namespace=namespace.name,
                client=unprivileged_client,
                token_secret_name=pull_mode_token_secret.name,
                pvc_name=concurrent_pull_staging_pvcs[backup_index].name,
                source=cbt_source_ref(resource=concurrent_cbt_backup_trackers[backup_index]),
                force_full_backup=force_full_backup,
            )
            concurrent_backups.append((vm, concurrent_backup))
            deployed_backups.append(concurrent_backup)
        LOGGER.info(f"Waiting for {len(concurrent_backups)} simultaneous pull-mode backups")
        for vm, concurrent_backup in concurrent_backups:
            wait_for_pull_backup_export_ready(
                backup=concurrent_backup,
                wait_timeout=cbt_backup_wait_timeout(vm=vm),
            )
        yield [concurrent_backup for _, concurrent_backup in concurrent_backups]
    finally:
        delete_cbt_pull_backups_and_wait_for_exports(
            backups=deployed_backups,
            namespace=namespace.name,
            client=unprivileged_client,
        )
