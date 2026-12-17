from collections.abc import Generator
from typing import TYPE_CHECKING

import pytest
from ocp_resources.datavolume import DataVolume
from ocp_resources.namespace import Namespace
from ocp_resources.virtual_machine_cluster_instancetype import VirtualMachineClusterInstancetype
from ocp_resources.virtual_machine_cluster_preference import VirtualMachineClusterPreference
from ocp_resources.virtual_machine_template import VirtualMachineTemplate
from ocp_resources.virtual_machine_template_request import VirtualMachineTemplateRequest
from pytest_testconfig import config as py_config

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.data_source import DataSource

from tests.data_protection.oadp.utils import (
    FILE_PATH_FOR_WINDOWS_BACKUP,
)
from utilities.artifactory import (
    cleanup_artifactory_secret_and_config_map,
    get_artifactory_config_map,
    get_artifactory_secret,
    get_test_artifact_server_url,
)
from utilities.constants import Images
from utilities.constants.images import OS_FLAVOR_RHEL, OS_FLAVOR_WIN_CONTAINER_DISK
from utilities.constants.instance_types import RHEL10_PREFERENCE, U1_LARGE, U1_SMALL
from utilities.constants.oadp import (
    BACKUP_STORAGE_LOCATION,
    FILE_NAME_FOR_BACKUP,
    SKIP_BACKUP_HOOKS_ANNOTATION,
    TEXT_TO_TEST,
)
from utilities.constants.os_matrix import CONTAINER_DISK_IMAGE_PATH_STR
from utilities.constants.timeouts import TIMEOUT_8MIN, TIMEOUT_15MIN
from utilities.infra import create_ns
from utilities.oadp import (
    VeleroBackup,
    VeleroRestore,
    create_rhel_vm,
    is_storage_class_support_volume_mode,
)
from utilities.storage import (
    check_upload_virtctl_result,
    construct_datavolume_source_dict,
    create_dv,
    create_vm_from_dv,
    data_volume_template_with_source_ref_dict,
    get_downloaded_artifact,
    virtctl_upload_dv,
    write_file,
    write_file_windows_vm,
)
from utilities.virt import VirtualMachineForTests, running_vm


@pytest.fixture()
def imported_dv_in_progress_second_namespace(
    rhel9_http_image_url,
    namespace_for_backup2,
    storage_class_for_snapshot,
):
    with create_dv(
        dv_name="imported-dv",
        namespace=namespace_for_backup2.name,
        source="http",
        url=rhel9_http_image_url,
        size=Images.Rhel.DEFAULT_DV_SIZE,
        storage_class=storage_class_for_snapshot,
        client=namespace_for_backup2.client,
        use_artifactory=True,
    ) as dv:
        yield dv


@pytest.fixture()
def imported_dv_second_namespace(imported_dv_in_progress_second_namespace):
    imported_dv_in_progress_second_namespace.wait_for_dv_success()
    yield imported_dv_in_progress_second_namespace


@pytest.fixture()
def namespace_for_backup(admin_client):
    yield from create_ns(admin_client=admin_client, name="velero-test-ns")


@pytest.fixture()
def velero_backup_single_namespace(request, admin_client, imported_dv_in_progress_second_namespace):
    with VeleroBackup(
        client=admin_client,
        included_namespaces=[
            imported_dv_in_progress_second_namespace.namespace,
        ],
        name="backup-ns",
        wait_complete=request.param.get("wait_complete"),
    ) as backup:
        yield backup


@pytest.fixture()
def namespace_for_backup2(admin_client):
    yield from create_ns(admin_client=admin_client, name="velero-test-ns2")


@pytest.fixture()
def velero_backup_multiple_namespaces(admin_client, imported_dv_second_namespace, rhel_vm_with_data_volume_template):
    with VeleroBackup(
        client=admin_client,
        included_namespaces=[
            imported_dv_second_namespace.namespace,
            rhel_vm_with_data_volume_template.namespace,
        ],
        name="backup-multiple-ns",
    ) as backup:
        yield backup


@pytest.fixture()
def velero_restore_multiple_namespaces(admin_client, velero_backup_multiple_namespaces):
    # Delete NS in order to restore it
    for ns in velero_backup_multiple_namespaces.included_namespaces:
        Namespace(name=ns, client=admin_client).delete(wait=True)
    with VeleroRestore(
        client=admin_client,
        included_namespaces=velero_backup_multiple_namespaces.included_namespaces,
        name="restore-multiple-ns",
        backup_name=velero_backup_multiple_namespaces.name,
    ) as restore:
        yield restore


@pytest.fixture()
def rhel_vm_with_data_volume_template(
    request,
    admin_client,
    namespace_for_backup,
    snapshot_storage_class_name_scope_module,
):
    volume_mode = request.param.get("volume_mode")
    if not is_storage_class_support_volume_mode(
        admin_client=admin_client,
        storage_class_name=snapshot_storage_class_name_scope_module,
        requested_volume_mode=volume_mode,
    ):
        pytest.skip(
            f"Storage class: {snapshot_storage_class_name_scope_module} don't support volume mode: {volume_mode}"
        )
    with create_rhel_vm(
        storage_class=snapshot_storage_class_name_scope_module,
        namespace=namespace_for_backup.name,
        dv_name=request.param.get("dv_name"),
        vm_name=request.param.get("vm_name"),
        wait_running=True,
        volume_mode=volume_mode,
        rhel_image=request.param.get("rhel_image"),
        client=admin_client,
    ) as vm:
        write_file(
            vm=vm,
            filename=FILE_NAME_FOR_BACKUP,
            content=TEXT_TO_TEST,
            stop_vm=False,
        )
        yield vm


@pytest.fixture()
def windows_vm_with_data_volume_template(
    admin_client,
    namespace_for_backup,
    snapshot_storage_class_name_scope_module,
):
    """Windows 2022 VM with InstanceType and Preference in the backup namespace for OADP backup testing."""
    artifactory_secret = None
    artifactory_config_map = None

    try:
        artifactory_secret = get_artifactory_secret(namespace=namespace_for_backup.name, client=admin_client)
        artifactory_config_map = get_artifactory_config_map(namespace=namespace_for_backup.name, client=admin_client)

        dv = DataVolume(
            name="oadp-windows-dv",
            namespace=namespace_for_backup.name,
            storage_class=snapshot_storage_class_name_scope_module,
            source_dict=construct_datavolume_source_dict(
                source="registry",
                url=(
                    f"{get_test_artifact_server_url(schema='registry')}/"
                    f"{py_config['latest_windows_os_dict'][CONTAINER_DISK_IMAGE_PATH_STR]}"
                ),
                secret_name=artifactory_secret.name,
                cert_configmap_name=artifactory_config_map.name,
            ),
            size=Images.Windows.CONTAINER_DISK_DV_SIZE,
            client=admin_client,
            api_name="storage",
        )
        dv.to_dict()

        with VirtualMachineForTests(
            name="oadp-windows-vm",
            namespace=namespace_for_backup.name,
            client=admin_client,
            vm_instance_type=VirtualMachineClusterInstancetype(client=admin_client, name=U1_LARGE),
            vm_preference=VirtualMachineClusterPreference(client=admin_client, name="windows.2k22"),
            data_volume_template=dv.res,
            os_flavor=OS_FLAVOR_WIN_CONTAINER_DISK,
        ) as vm:
            running_vm(vm=vm)
            write_file_windows_vm(vm=vm, file_path=FILE_PATH_FOR_WINDOWS_BACKUP, content=TEXT_TO_TEST)
            yield vm
    finally:
        cleanup_artifactory_secret_and_config_map(
            artifactory_secret=artifactory_secret, artifactory_config_map=artifactory_config_map
        )


@pytest.fixture()
def velero_backup_first_namespace_without_datamover(
    admin_client,
    namespace_for_backup,
    windows_vm_with_data_volume_template,
):
    with VeleroBackup(
        client=admin_client,
        included_namespaces=[
            namespace_for_backup.name,
        ],
        name="backup-windows-dvt-ns",
    ) as backup:
        yield backup


@pytest.fixture()
def velero_restore_first_namespace_without_datamover(
    admin_client,
    velero_backup_first_namespace_without_datamover,
):
    Namespace(name=velero_backup_first_namespace_without_datamover.included_namespaces[0], client=admin_client).delete(
        wait=True
    )
    with VeleroRestore(
        client=admin_client,
        included_namespaces=velero_backup_first_namespace_without_datamover.included_namespaces,
        name="restore-windows-dvt-ns",
        backup_name=velero_backup_first_namespace_without_datamover.name,
        timeout=TIMEOUT_8MIN,
    ) as restore:
        yield restore


@pytest.fixture()
def velero_backup_first_namespace_using_datamover(admin_client, namespace_for_backup):
    with VeleroBackup(
        client=admin_client,
        included_namespaces=[
            namespace_for_backup.name,
        ],
        name="datamover-backup-ns",
        snapshot_move_data=True,
        storage_location=BACKUP_STORAGE_LOCATION,
    ) as backup:
        yield backup


@pytest.fixture()
def velero_restore_first_namespace_with_datamover(
    admin_client,
    velero_backup_first_namespace_using_datamover,
):
    # Delete NS in order to restore it
    Namespace(name=velero_backup_first_namespace_using_datamover.included_namespaces[0], client=admin_client).delete(
        wait=True
    )
    with VeleroRestore(
        client=admin_client,
        included_namespaces=velero_backup_first_namespace_using_datamover.included_namespaces,
        name="datamover-restore-ns",
        backup_name=velero_backup_first_namespace_using_datamover.name,
        timeout=TIMEOUT_8MIN,
    ) as restore:
        yield restore


@pytest.fixture()
def rhel_vm_from_existing_dv(imported_dv_second_namespace):
    with create_vm_from_dv(
        dv=imported_dv_second_namespace,
        vm_name="rhel-vm-from-existing-dv",
        start=True,
        os_flavor=OS_FLAVOR_RHEL,
        memory_guest=Images.Rhel.DEFAULT_MEMORY_SIZE,
        client=imported_dv_second_namespace.client,
    ) as vm:
        running_vm(vm=vm, wait_for_interfaces=True)
        write_file(
            vm=vm,
            filename=FILE_NAME_FOR_BACKUP,
            content=TEXT_TO_TEST,
            stop_vm=False,
        )
        yield vm


@pytest.fixture(scope="module")
def oadp_tmp_directory(tmpdir_factory):
    return tmpdir_factory.mktemp("oadp_upload").join(Images.Rhel.RHEL9_3_IMG)


@pytest.fixture(scope="module")
def downloaded_rhel_image(oadp_tmp_directory):
    get_downloaded_artifact(
        remote_name=f"{Images.Rhel.DIR}/{Images.Rhel.RHEL9_3_IMG}",
        local_name=oadp_tmp_directory,
    )


@pytest.fixture()
def cloned_rhel_dv(imported_dv_second_namespace):
    with create_dv(
        source="pvc",
        dv_name="cloned-dv",
        namespace=imported_dv_second_namespace.namespace,
        size=imported_dv_second_namespace.size,
        source_pvc_name=imported_dv_second_namespace.name,
        source_pvc_namespace=imported_dv_second_namespace.namespace,
        storage_class=imported_dv_second_namespace.storage_class,
        client=imported_dv_second_namespace.client,
    ) as cdv:
        cdv.wait_for_dv_success()
        yield cdv


@pytest.fixture()
def uploaded_rhel_dv(
    namespace_for_backup2,
    storage_class_for_snapshot,
    oadp_tmp_directory,
    downloaded_rhel_image,
):
    dv_name = "uploaded-dv"
    with virtctl_upload_dv(
        client=namespace_for_backup2.client,
        namespace=namespace_for_backup2.name,
        name=dv_name,
        size=Images.Rhel.DEFAULT_DV_SIZE,
        image_path=oadp_tmp_directory,
        storage_class=storage_class_for_snapshot,
        insecure=True,
    ) as res:
        check_upload_virtctl_result(result=res)
        yield DataVolume(namespace=namespace_for_backup2.name, name=dv_name, client=namespace_for_backup2.client)


@pytest.fixture()
def velero_backup_second_namespace_using_datamover(admin_client, namespace_for_backup2):
    with VeleroBackup(
        client=admin_client,
        included_namespaces=[
            namespace_for_backup2.name,
        ],
        name="datamover-backup-ns2",
        snapshot_move_data=True,
        storage_location=BACKUP_STORAGE_LOCATION,
    ) as backup:
        yield backup


@pytest.fixture()
def velero_restore_second_namespace_with_datamover(
    admin_client,
    velero_backup_second_namespace_using_datamover,
):
    # Delete NS in order to restore it
    Namespace(name=velero_backup_second_namespace_using_datamover.included_namespaces[0], client=admin_client).delete(
        wait=True
    )
    with VeleroRestore(
        client=admin_client,
        included_namespaces=velero_backup_second_namespace_using_datamover.included_namespaces,
        name="datamover-restore-ns2",
        backup_name=velero_backup_second_namespace_using_datamover.name,
        timeout=TIMEOUT_15MIN,
    ) as restore:
        yield restore


@pytest.fixture()
def namespace_for_hooks_backup(admin_client, unprivileged_client):
    """Namespace for hooks opt-out tests, created with unprivileged RBAC."""
    yield from create_ns(admin_client=admin_client, unprivileged_client=unprivileged_client, name="velero-hooks-ns")


@pytest.fixture()
def rhel_vm_with_hooks_opt_out(
    unprivileged_client,
    rhel10_data_source_scope_session,
    snapshot_storage_class_name_scope_module,
    namespace_for_hooks_backup,
):
    """Running RHEL VM with kubevirt.io/skip-backup-hooks annotation set to 'true'.

    Creates a RHEL VM with the skip-backup-hooks annotation, waits for it to
    reach a running state, and verifies the annotation is present before yielding.

    Yields:
        VirtualMachineForTests: Running VM with backup hooks opt-out annotation.
    """
    with VirtualMachineForTests(
        name="vm-hooks-opt-out",
        namespace=namespace_for_hooks_backup.name,
        client=unprivileged_client,
        os_flavor=OS_FLAVOR_RHEL,
        vm_instance_type=VirtualMachineClusterInstancetype(client=unprivileged_client, name=U1_SMALL),
        vm_preference=VirtualMachineClusterPreference(client=unprivileged_client, name=RHEL10_PREFERENCE),
        data_volume_template=data_volume_template_with_source_ref_dict(
            data_source=rhel10_data_source_scope_session,
            storage_class=snapshot_storage_class_name_scope_module,
        ),
        annotations={SKIP_BACKUP_HOOKS_ANNOTATION: "true"},
    ) as vm:
        running_vm(vm=vm)
        assert vm.instance.metadata.annotations[SKIP_BACKUP_HOOKS_ANNOTATION] == "true", (
            f"VM {vm.name} missing {SKIP_BACKUP_HOOKS_ANNOTATION} annotation"
        )
        yield vm


@pytest.fixture()
def paused_rhel_vm_with_hooks_opt_out(rhel_vm_with_hooks_opt_out):
    """Paused RHEL VM with kubevirt.io/skip-backup-hooks annotation set to 'true'.

    Pauses the running VM from rhel_vm_with_hooks_opt_out and yields it
    in the paused state.

    Yields:
        VirtualMachineForTests: Paused VM with backup hooks opt-out annotation.
    """
    rhel_vm_with_hooks_opt_out.vmi.pause(wait=True)
    yield rhel_vm_with_hooks_opt_out


@pytest.fixture()
def rhel_virtual_machine_instancetype(
    admin_client: DynamicClient,
) -> Generator[VirtualMachineClusterInstancetype]:
    """Cluster-scoped VirtualMachineClusterInstancetype created for the VMT OADP test.

    Yields:
        VirtualMachineClusterInstancetype: Created cluster instance type.
    """
    with VirtualMachineClusterInstancetype(
        client=admin_client,
        name="rhel-vmt-instancetype",
        cpu={"guest": 1},
        memory={"guest": "2Gi"},
    ) as virtual_machine_instancetype:
        yield virtual_machine_instancetype


@pytest.fixture()
def rhel_virtual_machine_preference(
    admin_client: DynamicClient,
) -> Generator[VirtualMachineClusterPreference]:
    """Cluster-scoped VirtualMachineClusterPreference created for the VMT OADP test.

    Yields:
        VirtualMachineClusterPreference: Created cluster preference.
    """
    with VirtualMachineClusterPreference(
        client=admin_client,
        name="rhel-vmt-preference",
        cpu={"preferredCPUTopology": "sockets"},
    ) as virtual_machine_preference:
        yield virtual_machine_preference


@pytest.fixture()
def rhel_vm_for_template_capture(
    admin_client: DynamicClient,
    namespace_for_backup: Namespace,
    rhel_virtual_machine_instancetype: VirtualMachineClusterInstancetype,
    rhel_virtual_machine_preference: VirtualMachineClusterPreference,
    rhel10_data_source_scope_session: DataSource,
    snapshot_storage_class_name_scope_module: str,
) -> Generator[VirtualMachineForTests]:
    """Running RHEL VM used as the capture source for a VirtualMachineTemplateRequest.

    Uses the test-owned cluster IT/preference so Velero can include those cluster
    resources via includedClusterScopedResources (separately from the template).

    Yields:
        VirtualMachineForTests: Running VM with cluster instance type and preference.
    """
    with VirtualMachineForTests(
        name="rhel-vmt-source-vm",
        namespace=namespace_for_backup.name,
        client=admin_client,
        os_flavor=OS_FLAVOR_RHEL,
        vm_instance_type=rhel_virtual_machine_instancetype,
        vm_preference=rhel_virtual_machine_preference,
        data_volume_template=data_volume_template_with_source_ref_dict(
            data_source=rhel10_data_source_scope_session,
            storage_class=snapshot_storage_class_name_scope_module,
        ),
    ) as virtual_machine:
        running_vm(vm=virtual_machine)
        yield virtual_machine


@pytest.fixture()
def rhel_virtual_machine_template_request(
    admin_client: DynamicClient,
    namespace_for_backup: Namespace,
    rhel_vm_for_template_capture: VirtualMachineForTests,
) -> Generator[VirtualMachineTemplateRequest]:
    """VirtualMachineTemplateRequest that captures the source RHEL VM into a template.

    Yields:
        VirtualMachineTemplateRequest: Ready request that produced a VirtualMachineTemplate.
    """
    with VirtualMachineTemplateRequest(
        client=admin_client,
        name="rhel-virtual-machine-template-request",
        namespace=namespace_for_backup.name,
        template_name="rhel-virtual-machine-template",
        virtual_machine_ref={
            "name": rhel_vm_for_template_capture.name,
            "namespace": namespace_for_backup.name,
        },
    ) as template_request:
        template_request.wait_for_condition(
            condition=template_request.Condition.READY,
            status=template_request.Condition.Status.TRUE,
            timeout=TIMEOUT_8MIN,
        )
        yield template_request


@pytest.fixture()
def rhel_virtual_machine_template(
    rhel_virtual_machine_template_request: VirtualMachineTemplateRequest,
) -> Generator[VirtualMachineTemplate]:
    """VirtualMachineTemplate captured from the source RHEL VM.

    Yields:
        VirtualMachineTemplate: Template referenced by the ready VirtualMachineTemplateRequest.
    """
    template_ref = rhel_virtual_machine_template_request.instance.status.templateRef
    virtual_machine_template = VirtualMachineTemplate(
        client=rhel_virtual_machine_template_request.client,
        name=template_ref.name,
        namespace=rhel_virtual_machine_template_request.namespace,
    )
    yield virtual_machine_template


@pytest.fixture()
def deleted_rhel_vm_for_template_capture(
    rhel_vm_for_template_capture: VirtualMachineForTests,
    rhel_virtual_machine_template: VirtualMachineTemplate,
) -> Generator[VirtualMachineForTests]:
    """Capture-source VM removed after the template is ready.

    Yields:
        VirtualMachineForTests: Handle for the deleted capture-source VM.
    """
    rhel_vm_for_template_capture.delete(wait=True)
    yield rhel_vm_for_template_capture


@pytest.fixture()
def velero_backup_rhel_virtual_machine_template_with_datamover(
    admin_client: DynamicClient,
    namespace_for_backup: Namespace,
    rhel_virtual_machine_template: VirtualMachineTemplate,
    deleted_rhel_vm_for_template_capture: VirtualMachineForTests,
) -> Generator[VeleroBackup]:
    """Velero datamover backup of the VMT namespace and referenced cluster IT/preference.

    includedClusterScopedResources limits cluster objects to VirtualMachineClusterInstancetype
    and Preference (they live outside the included namespace).

    Yields:
        VeleroBackup: Completed datamover backup of the VMT namespace and cluster IT/preference.
    """
    with VeleroBackup(
        client=admin_client,
        included_namespaces=[namespace_for_backup.name],
        name="datamover-backup-vmt-ns",
        snapshot_move_data=True,
        storage_location=BACKUP_STORAGE_LOCATION,
        included_cluster_scoped_resources=[
            "VirtualMachineClusterPreference",
            "VirtualMachineClusterInstancetype",
        ],
        timeout=TIMEOUT_8MIN,
    ) as backup:
        yield backup


@pytest.fixture()
def velero_restore_rhel_virtual_machine_template(
    admin_client: DynamicClient,
    namespace_for_backup: Namespace,
    rhel_virtual_machine_instancetype: VirtualMachineClusterInstancetype,
    rhel_virtual_machine_preference: VirtualMachineClusterPreference,
    velero_backup_rhel_virtual_machine_template_with_datamover: VeleroBackup,
) -> Generator[VeleroRestore]:
    """Delete the backup namespace, cluster IT, and preference, then restore from the VMT datamover backup.

    Cluster IT/preference return from this same Velero restore (via includeClusterResources).
    The backup already limited those kinds.

    Yields:
        VeleroRestore: Completed restore of the VMT backup (namespace plus cluster IT/preference).
    """
    namespace_for_backup.delete(wait=True)
    rhel_virtual_machine_instancetype.delete(wait=True)
    rhel_virtual_machine_preference.delete(wait=True)
    with VeleroRestore(
        client=admin_client,
        included_namespaces=[namespace_for_backup.name],
        name="datamover-restore-vmt-ns",
        backup_name=velero_backup_rhel_virtual_machine_template_with_datamover.name,
        include_cluster_resources=True,
        timeout=TIMEOUT_15MIN,
    ) as restore:
        yield restore
