"""Fixtures for shared storage used by WSFC scenarios."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING

from ocp_resources.datavolume import DataVolume
from ocp_resources.kubevirt import KubeVirt
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.storage_class import StorageClass
from ocp_resources.virtual_machine_cluster_preference import VirtualMachineClusterPreference
from pytest import fixture
from pytest_testconfig import config as py_config

from tests.storage.wsfc.constants import (
    MANAGEMENT_NETWORK,
    MASQUERADE_INTERFACE,
    PERSISTENT_RESERVATION_CONFIGURATION,
    SHARED_LUNS,
    TRIDENT_CSI_PROVISIONER,
    TRIDENT_ISCSI_STORAGE_CLASS,
    WINDOWS_CPU_CORES,
    WINDOWS_CPU_SOCKETS,
    WINDOWS_MEMORY,
    WINDOWS_ROOT_DISK_BUS,
    WINDOWS_VMS,
)
from tests.storage.wsfc.utils import WindowsVmWithSharedLuns, verify_iscsi_worker_prerequisites
from utilities.constants.cluster import WORKER_NODE_LABEL_KEY
from utilities.constants.components import VIRT_HANDLER
from utilities.constants.images import OS_FLAVOR_WINDOWS
from utilities.constants.timeouts import TIMEOUT_30MIN
from utilities.constants.virt import ES_NONE
from utilities.hco import ResourceEditorValidateHCOReconcile
from utilities.infra import get_daemonset_by_name, get_node_selector_dict, get_nodes_with_label, unique_name
from utilities.storage import data_volume_template_with_source_ref_dict
from utilities.virt import (
    VirtualMachineForTests,
    assert_vm_not_error_status,
    get_or_create_golden_image_data_source,
    get_windows_os_dict,
    wait_for_running_vm,
    wait_for_windows_vm,
)

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.data_source import DataSource
    from ocp_resources.hyperconverged import HyperConverged
    from ocp_resources.namespace import Namespace
    from ocp_resources.node import Node
    from ocp_resources.pod import Pod


@fixture(scope="module")
def shared_iscsi_workers(schedulable_nodes: list[Node]) -> list[Node]:
    """Select one schedulable worker per Windows VM."""
    workers = get_nodes_with_label(nodes=schedulable_nodes, label=WORKER_NODE_LABEL_KEY)[: len(WINDOWS_VMS)]
    assert len(workers) == len(WINDOWS_VMS), f"The shared LUN test requires {len(WINDOWS_VMS)} schedulable workers"
    return workers


@fixture(scope="module")
def workers_with_iscsi_prerequisites(shared_iscsi_workers: list[Node], workers_utility_pods: list[Pod]) -> list[Node]:
    """Validate iSCSI and multipath configuration on the selected workers."""
    for worker in shared_iscsi_workers:
        verify_iscsi_worker_prerequisites(worker=worker, utility_pods=workers_utility_pods)
    return shared_iscsi_workers


@fixture(scope="module")
def enabled_scsi_persistent_reservations(
    admin_client: DynamicClient,
    hco_namespace: Namespace,
    hyperconverged_resource_scope_module: HyperConverged,
    workers_with_iscsi_prerequisites: list[Node],
) -> Iterator[None]:
    """Enable SCSI persistent reservations for the test module and restore the HCO afterward."""
    hco = hyperconverged_resource_scope_module
    storage = hco.instance.to_dict()["spec"].get("storage", {})
    if storage.get(PERSISTENT_RESERVATION_CONFIGURATION, {}).get("enabled") is True:
        yield
        return

    patch = {"spec": {"storage": {PERSISTENT_RESERVATION_CONFIGURATION: {"enabled": True}}}}
    editor = ResourceEditorValidateHCOReconcile(
        admin_client=admin_client,
        hco_namespace=hco_namespace.name,
        patches={hco: patch},
        list_resource_reconcile=[KubeVirt],
        wait_for_reconcile_post_update=True,
    )
    virt_handler = get_daemonset_by_name(
        admin_client=admin_client, daemonset_name=VIRT_HANDLER, namespace_name=hco_namespace.name
    )
    # The editor waits during update, so register cleanup before that wait can fail.
    try:
        editor.update(backup_resources=True)
        virt_handler.wait_for_rollout()
        yield
    finally:
        editor.restore()
        virt_handler.wait_for_rollout()


@fixture(scope="module")
def trident_iscsi_storage_class(admin_client: DynamicClient) -> StorageClass:
    """Find the Trident StorageClass used for disposable shared LUNs."""
    storage_class = StorageClass(name=TRIDENT_ISCSI_STORAGE_CLASS, client=admin_client)
    storage_class_info = storage_class.instance
    assert storage_class_info.provisioner == TRIDENT_CSI_PROVISIONER, (
        f"StorageClass {storage_class.name} must use the Trident CSI provisioner"
    )
    assert storage_class_info.reclaimPolicy == StorageClass.ReclaimPolicy.DELETE, (
        f"StorageClass {storage_class.name} must use reclaimPolicy Delete for disposable LUNs, "
        f"got {storage_class_info.reclaimPolicy}"
    )
    return storage_class


@fixture(scope="class")
def shared_iscsi_luns(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    trident_iscsi_storage_class: StorageClass,
) -> Iterator[dict[str, str]]:
    """Provision the shared LUNs and yield their PVC names and requested sizes."""
    with ExitStack() as stack:
        lun_sizes = {}
        for name, size in SHARED_LUNS.items():
            claim_name = unique_name(name=name)
            claim = PersistentVolumeClaim(
                name=claim_name,
                namespace=namespace.name,
                client=unprivileged_client,
                storage_class=trident_iscsi_storage_class.name,
                accessmodes=PersistentVolumeClaim.AccessMode.RWX,
                volume_mode=PersistentVolumeClaim.VolumeMode.BLOCK,
                size=size,
            )
            stack.enter_context(cm=claim)
            lun_sizes[claim_name] = size
        yield lun_sizes


@fixture(scope="class")
def windows_boot_storage_class() -> str:
    """Select the configured boot StorageClass separately from the shared iSCSI LUNs."""
    storage_class = py_config["default_storage_class"]
    assert storage_class != TRIDENT_ISCSI_STORAGE_CLASS, (
        f"Use the suite's boot StorageClass as the default; {TRIDENT_ISCSI_STORAGE_CLASS} is for the shared LUNs"
    )
    return storage_class


@fixture(scope="class")
def windows_data_sources(
    admin_client: DynamicClient, golden_images_namespace: Namespace, windows_boot_storage_class: str
) -> Iterator[dict[str, DataSource]]:
    """Reuse or import one golden image per Windows Server version."""
    with ExitStack() as stack:
        sources = {}
        for version in dict.fromkeys(version for version, _ in WINDOWS_VMS.values()):
            os_dict = get_windows_os_dict(windows_version=f"win-{version}")
            assert os_dict, f"Windows Server {version} must be configured in the suite's Windows OS matrix"
            sources[version] = stack.enter_context(
                cm=contextmanager(func=get_or_create_golden_image_data_source)(
                    admin_client=admin_client,
                    golden_images_namespace=golden_images_namespace,
                    os_dict=os_dict,
                )
            )
        yield sources


@fixture(scope="class")
def created_shared_iscsi_vms(
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    workers_with_iscsi_prerequisites: list[Node],
    shared_iscsi_luns: dict[str, str],
    windows_data_sources: dict[str, DataSource],
    windows_boot_storage_class: str,
    enabled_scsi_persistent_reservations: None,
) -> Iterator[list[VirtualMachineForTests]]:
    """Create the three Windows VMs with both LUNs attached and own their cleanup."""
    with ExitStack() as stack:
        vms = []
        claim_names = list(shared_iscsi_luns)
        for (name, (version, preference)), worker in zip(
            WINDOWS_VMS.items(), workers_with_iscsi_prerequisites, strict=True
        ):
            vm = stack.enter_context(
                cm=WindowsVmWithSharedLuns(
                    name=name,
                    namespace=namespace.name,
                    client=unprivileged_client,
                    shared_lun_names=claim_names,
                    data_volume_template=data_volume_template_with_source_ref_dict(
                        data_source=windows_data_sources[version], storage_class=windows_boot_storage_class
                    ),
                    disk_type=WINDOWS_ROOT_DISK_BUS,
                    interfaces=[MANAGEMENT_NETWORK],
                    interfaces_types={MANAGEMENT_NETWORK: MASQUERADE_INTERFACE},
                    node_selector=get_node_selector_dict(node_selector=worker.hostname),
                    os_flavor=OS_FLAVOR_WINDOWS,
                    cpu_cores=WINDOWS_CPU_CORES,
                    cpu_sockets=WINDOWS_CPU_SOCKETS,
                    memory_guest=WINDOWS_MEMORY,
                    eviction_strategy=ES_NONE,
                    vm_preference=VirtualMachineClusterPreference(client=unprivileged_client, name=preference),
                )
            )
            vms.append(vm)
        yield vms


@fixture(scope="class")
def started_shared_iscsi_vms(created_shared_iscsi_vms: list[VirtualMachineForTests]) -> list[VirtualMachineForTests]:
    """Check the newly created VMs and request startup for all of them."""
    for vm in created_shared_iscsi_vms:
        assert_vm_not_error_status(vm=vm)
        vm.start()
    return created_shared_iscsi_vms


@fixture(scope="class")
def shared_iscsi_vms_with_ready_boot_disks(
    started_shared_iscsi_vms: list[VirtualMachineForTests],
) -> list[VirtualMachineForTests]:
    """Wait for each Windows VM's boot DataVolume."""
    for vm in started_shared_iscsi_vms:
        boot_disk = vm.instance.spec.dataVolumeTemplates[0]
        DataVolume(client=vm.client, namespace=vm.namespace, name=boot_disk.metadata.name).wait_for_dv_success(
            timeout=TIMEOUT_30MIN
        )
    return started_shared_iscsi_vms


@fixture(scope="class")
def running_shared_iscsi_vms(
    shared_iscsi_vms_with_ready_boot_disks: list[VirtualMachineForTests],
) -> list[VirtualMachineForTests]:
    """Wait for the Windows VMIs to be running with interfaces ready."""
    for vm in shared_iscsi_vms_with_ready_boot_disks:
        wait_for_running_vm(vm=vm, check_ssh_connectivity=False)
    return shared_iscsi_vms_with_ready_boot_disks


@fixture(scope="class")
def ready_windows_guests(running_shared_iscsi_vms: list[VirtualMachineForTests]) -> list[VirtualMachineForTests]:
    """Wait for each guest to accept SSH and report the expected Windows Server version."""
    versions_by_preference = {preference: version for version, preference in WINDOWS_VMS.values()}
    for vm in running_shared_iscsi_vms:
        wait_for_windows_vm(vm=vm, version=versions_by_preference[vm.vm_preference.name])
    return running_shared_iscsi_vms
