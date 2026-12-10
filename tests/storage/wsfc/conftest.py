"""Fixtures for shared storage used by WSFC scenarios."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from logging import getLogger
from typing import TYPE_CHECKING, Any

from ocp_resources.datavolume import DataVolume
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.storage_class import StorageClass
from ocp_resources.virtual_machine_cluster_preference import VirtualMachineClusterPreference
from pytest import fixture
from pytest_testconfig import config as py_config

from tests.storage.wsfc.constants import (
    MANAGEMENT_NETWORK,
    SHARED_DISK_CACHE,
    SHARED_DISK_ERROR_POLICY,
    SHARED_LUNS,
    TRIDENT_CSI_PROVISIONER,
    TRIDENT_ISCSI_STORAGE_CLASS,
    WINDOWS_CPU_CORES,
    WINDOWS_MEMORY,
    WINDOWS_ROOT_DISK_BUS,
    WINDOWS_SERVER_2019,
    WINDOWS_SERVER_2025,
    WINDOWS_VMS,
)
from tests.storage.wsfc.utils import verify_iscsi_worker_prerequisites
from utilities.constants.cluster import WORKER_NODE_LABEL_KEY
from utilities.constants.images import OS_FLAVOR_WINDOWS
from utilities.constants.storage import HOTPLUG_DISK_SCSI_BUS
from utilities.constants.timeouts import TIMEOUT_30MIN
from utilities.constants.virt import DV_DISK, ES_NONE
from utilities.infra import get_node_selector_dict, get_nodes_with_label, unique_name
from utilities.storage import data_volume_template_with_source_ref_dict
from utilities.virt import (
    VirtualMachineForTests,
    assert_vm_not_error_status,
    get_or_create_golden_image_data_source,
    get_windows_os_dict,
    wait_for_running_vm,
)

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.data_source import DataSource
    from ocp_resources.namespace import Namespace
    from ocp_resources.node import Node
    from ocp_resources.pod import Pod


LOGGER = getLogger(name=__name__)


@fixture
def shared_iscsi_workers(schedulable_nodes: list[Node], workers_utility_pods: list[Pod]) -> list[Node]:
    """Select one worker per Windows VM and check the iSCSI prerequisites."""
    workers = get_nodes_with_label(nodes=schedulable_nodes, label=WORKER_NODE_LABEL_KEY)[: len(WINDOWS_VMS)]
    assert len(workers) == len(WINDOWS_VMS), f"The shared LUN test requires {len(WINDOWS_VMS)} schedulable workers"
    for worker in workers:
        verify_iscsi_worker_prerequisites(worker=worker, utility_pods=workers_utility_pods)
    return workers


@fixture
def shared_iscsi_luns(
    admin_client: DynamicClient,
    unprivileged_client: DynamicClient,
    namespace: Namespace,
    hco_spec: dict[str, Any],
) -> Iterator[list[PersistentVolumeClaim]]:
    """Provision both disposable shared LUNs through Trident iSCSI."""
    assert hco_spec.get("storage", {}).get("persistentReservationConfiguration", {}).get("enabled") is True, (
        "Enable SCSI persistent reservations on the HyperConverged resource before running this test"
    )
    storage_class = StorageClass(name=TRIDENT_ISCSI_STORAGE_CLASS, client=admin_client)
    assert storage_class.exists, f"Create StorageClass {storage_class.name} before running the WSFC test"
    storage_class_info = storage_class.instance
    assert storage_class_info.provisioner == TRIDENT_CSI_PROVISIONER, (
        f"StorageClass {storage_class.name} must use the Trident CSI provisioner"
    )
    assert storage_class_info.reclaimPolicy == StorageClass.ReclaimPolicy.DELETE, (
        f"StorageClass {storage_class.name} must use reclaimPolicy Delete for disposable LUNs, "
        f"got {storage_class_info.reclaimPolicy}"
    )
    with ExitStack() as stack:
        claims = []
        for name, size in SHARED_LUNS.items():
            claim = PersistentVolumeClaim(
                name=unique_name(name=name),
                namespace=namespace.name,
                client=unprivileged_client,
                storage_class=storage_class.name,
                accessmodes=PersistentVolumeClaim.AccessMode.RWX,
                volume_mode=PersistentVolumeClaim.VolumeMode.BLOCK,
                size=size,
            )
            LOGGER.info(f"Creating shared iSCSI PVC {claim.name} ({size}) in {namespace.name}")
            claims.append(stack.enter_context(cm=claim))
            LOGGER.info(f"Created shared iSCSI PVC {claim.name}")
        yield claims


@fixture
def windows_data_sources(
    admin_client: DynamicClient, golden_images_namespace: Namespace
) -> Iterator[dict[str, DataSource]]:
    """Reuse or import one golden image per Windows Server version."""
    assert py_config["default_storage_class"] != TRIDENT_ISCSI_STORAGE_CLASS, (
        f"Use the suite's boot StorageClass as the default; {TRIDENT_ISCSI_STORAGE_CLASS} is for the shared LUNs"
    )
    with ExitStack() as stack:
        sources = {}
        for version in (WINDOWS_SERVER_2025, WINDOWS_SERVER_2019):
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


@fixture
def created_shared_iscsi_vms(
    admin_client: DynamicClient,
    namespace: Namespace,
    shared_iscsi_workers: list[Node],
    shared_iscsi_luns: list[PersistentVolumeClaim],
    windows_data_sources: dict[str, DataSource],
) -> Iterator[list[VirtualMachineForTests]]:
    """Create the three Windows VMs with both LUNs attached and own their cleanup."""
    with ExitStack() as stack:
        vms = []
        for (name, (version, preference)), worker in zip(WINDOWS_VMS.items(), shared_iscsi_workers, strict=True):
            root = data_volume_template_with_source_ref_dict(
                data_source=windows_data_sources[version], storage_class=py_config["default_storage_class"]
            )
            disks = [{"name": DV_DISK, "disk": {"bus": WINDOWS_ROOT_DISK_BUS}, "bootOrder": 1}]
            volumes = [{"name": DV_DISK, "dataVolume": {"name": root["metadata"]["name"]}}]
            for claim in shared_iscsi_luns:
                disks.append({
                    "name": claim.name,
                    "lun": {"bus": HOTPLUG_DISK_SCSI_BUS, "reservation": True},
                    "shareable": True,
                    "cache": SHARED_DISK_CACHE,
                    "errorPolicy": SHARED_DISK_ERROR_POLICY,
                })
                volumes.append({"name": claim.name, "persistentVolumeClaim": {"claimName": claim.name}})
            body = {
                "spec": {
                    "dataVolumeTemplates": [root],
                    "template": {
                        "spec": {
                            "domain": {"devices": {"disks": disks}},
                            "networks": [{"name": MANAGEMENT_NETWORK, "pod": {}}],
                            "volumes": volumes,
                        }
                    },
                },
            }
            LOGGER.info(f"Creating Windows Server {version} VM with prefix {name} on {worker.hostname}")
            vm = stack.enter_context(
                cm=VirtualMachineForTests(
                    name=name,
                    namespace=namespace.name,
                    client=admin_client,
                    body=body,
                    interfaces=[MANAGEMENT_NETWORK],
                    interfaces_types={MANAGEMENT_NETWORK: "masquerade"},
                    node_selector=get_node_selector_dict(node_selector=worker.hostname),
                    os_flavor=OS_FLAVOR_WINDOWS,
                    cpu_cores=WINDOWS_CPU_CORES,
                    cpu_sockets=1,
                    memory_guest=WINDOWS_MEMORY,
                    eviction_strategy=ES_NONE,
                    vm_preference=VirtualMachineClusterPreference(client=admin_client, name=preference),
                )
            )
            LOGGER.info(f"Created Windows VM {vm.name}")
            vms.append(vm)
        yield vms


@fixture
def started_shared_iscsi_vms(created_shared_iscsi_vms: list[VirtualMachineForTests]) -> list[VirtualMachineForTests]:
    """Request startup for the Windows VMs."""
    for vm in created_shared_iscsi_vms:
        LOGGER.info(f"Starting Windows VM {vm.name}")
        vm.start()
    return created_shared_iscsi_vms


@fixture
def shared_iscsi_vms_with_ready_boot_disks(
    started_shared_iscsi_vms: list[VirtualMachineForTests],
) -> list[VirtualMachineForTests]:
    """Wait for each Windows VM's boot DataVolume."""
    for vm in started_shared_iscsi_vms:
        assert_vm_not_error_status(vm=vm)
        boot_disk = vm.instance.spec.dataVolumeTemplates[0]
        LOGGER.info(f"Waiting for boot DataVolume {boot_disk.metadata.name} for VM {vm.name}")
        DataVolume(client=vm.client, namespace=vm.namespace, name=boot_disk.metadata.name).wait_for_dv_success(
            timeout=TIMEOUT_30MIN
        )
    return started_shared_iscsi_vms


@fixture
def running_shared_iscsi_vms(
    shared_iscsi_vms_with_ready_boot_disks: list[VirtualMachineForTests],
) -> list[VirtualMachineForTests]:
    """Wait for the Windows VMIs to be running with interfaces ready."""
    for vm in shared_iscsi_vms_with_ready_boot_disks:
        LOGGER.info(f"Waiting for Windows VM {vm.name} to be running with interfaces ready")
        wait_for_running_vm(vm=vm, check_ssh_connectivity=False)
        LOGGER.info(f"Windows VM {vm.name} is running with interfaces ready")
    return shared_iscsi_vms_with_ready_boot_disks
