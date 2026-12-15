from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import bitmath
import pytest
from ocp_resources.data_source import DataSource
from ocp_resources.deployment import Deployment
from ocp_resources.pod import Pod
from ocp_resources.resource import ResourceEditor
from ocp_resources.storage_class import StorageClass
from ocp_resources.virtual_machine_cluster_instancetype import VirtualMachineClusterInstancetype
from ocp_resources.virtual_machine_cluster_preference import VirtualMachineClusterPreference
from ocp_resources.virtual_machine_instance_migration import VirtualMachineInstanceMigration
from packaging.version import Version
from pytest_testconfig import py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from libs.net.vmspec import IP_ADDRESS, lookup_iface_status, lookup_primary_network, update_nad_references
from libs.vm.factory import base_vmspec, fedora_vm
from libs.vm.spec import Devices, Interface, Multus, Network
from tests.observability.metrics.constants import (
    BINDING_NAME,
    BINDING_TYPE,
    GUEST_LOAD_TIME_PERIODS,
    KUBEVIRT_CONSOLE_ACTIVE_CONNECTIONS_BY_VMI,
    KUBEVIRT_VM_CREATED_BY_POD_TOTAL,
    KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_COUNT_SUCCEEDED,
    KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_SUM_SUCCEEDED,
    KUBEVIRT_VMI_STATUS_ADDRESSES,
    KUBEVIRT_VMI_SYNC_TOTAL,
    KUBEVIRT_VNC_ACTIVE_CONNECTIONS_BY_VMI,
    SUM_KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_BUCKET_SUCCEEDED,
)
from tests.observability.metrics.utils import (
    SINGLE_VM,
    binding_name_and_type_from_vm_or_vmi,
    create_windows11_wsl2_vm,
    disk_file_system_info,
    enable_swap_fedora_vm,
    get_vm_comparison_info_dict,
    get_vmi_guest_os_kernel_release_info_metric_from_vm,
    metric_result_output_dict_by_mountpoint,
    network_packets_received,
    validate_vmi_sync_total_reported_and_positive,
    vnic_info_from_vm_or_vmi,
)
from tests.utils import create_vms, start_stress_on_vm
from utilities import console
from utilities.constants import Images
from utilities.constants.components import (
    SSP_OPERATOR,
    VIRT_TEMPLATE_VALIDATOR,
)
from utilities.constants.images import OS_FLAVOR_FEDORA
from utilities.constants.instance_types import U1_SMALL
from utilities.constants.networking import IPV4_STR
from utilities.constants.timeouts import (
    TIMEOUT_2MIN,
    TIMEOUT_3MIN,
    TIMEOUT_4MIN,
    TIMEOUT_5MIN,
    TIMEOUT_15SEC,
)
from utilities.constants.virt import (
    MIGRATION_POLICY_VM_LABEL,
    ONE_CPU_CORE,
    ONE_CPU_THREAD,
    STRESS_CPU_MEM_IO_COMMAND,
    TWO_CPU_CORES,
    TWO_CPU_SOCKETS,
    TWO_CPU_THREADS,
)
from utilities.hco import ResourceEditorValidateHCOReconcile, enabled_aaq_in_hco
from utilities.infra import (
    create_ns,
    get_linux_guest_agent_version,
    get_pod_by_name_prefix,
    unique_name,
)
from utilities.monitoring import get_metrics_value, validate_metrics_value
from utilities.network import assert_ping_successful, get_ip_from_vm_or_virt_handler_pod, ping
from utilities.ssp import verify_ssp_pod_is_running
from utilities.storage import (
    data_volume_template_with_source_ref_dict,
    is_snapshot_supported_by_sc,
    vm_snapshot,
)
from utilities.virt import (
    VirtualMachineForTests,
    fedora_vm_body,
    get_data_volume_template_dict_with_default_storage_class,
    get_or_create_golden_image_data_source,
    running_vm,
    vm_instance_from_template,
    windows_vm_from_golden_image,
)
from utilities.vnc_utils import VNCConnection

if TYPE_CHECKING:
    from collections.abc import Generator

    from kubernetes.dynamic import DynamicClient
    from ocp_resources.namespace import Namespace

LOGGER = logging.getLogger(__name__)
MINIMUM_QEMU_GUEST_AGENT_VERSION_FOR_GUEST_LOAD_METRICS = "9.6"
_NAD_SWAP_SECONDARY_IFACE = "secondary"


@pytest.fixture(scope="module")
def unique_namespace(admin_client, unprivileged_client):
    """
    Creates a namespace to be used by key metrics test cases.

    Yields:
        Namespace object to be used by the tests
    """
    namespace_name = unique_name(name="key-metrics")
    yield from create_ns(admin_client=admin_client, unprivileged_client=unprivileged_client, name=namespace_name)


@pytest.fixture(scope="module")
def vm_list(unique_namespace, unprivileged_client):
    """
    Creates n vms, waits for them all to go to running state and cleans them up at the end

    Args:
        unique_namespace (Namespace): Creates namespaces to be used by the test
        unprivileged_client (DynamicClient): Client used to create the VMs

    Yields:
        list: list of VirtualMachineForTests created
    """
    vms_list = create_vms(name_prefix="key-metric-vm", namespace_name=unique_namespace.name, client=unprivileged_client)
    for vm in vms_list:
        running_vm(vm=vm)
        enable_swap_fedora_vm(vm=vm)
    yield vms_list
    for vm in vms_list:
        vm.clean_up()


@pytest.fixture()
def virt_pod_info_from_prometheus(request, prometheus):
    """Get Virt Pod information from the recording rules (query) in the form of query_response dictionary.
    Extract Virt Pod name and it's values from the query_response dictionary and
    store it in the pod_details dictionary.

    Returns:
        set: It contains Pod names from the prometheus query result.
    """
    query_response = prometheus.query_sampler(
        query=request.param,
    )
    return {result["metric"]["pod"] for result in query_response}


@pytest.fixture()
def virt_pod_names_by_label(admin_client, request, hco_namespace):
    """Get pod names by a given label (request.param) in the list."""
    return [
        pod.name
        for pod in Pod.get(
            client=admin_client,
            namespace=hco_namespace.name,
            label_selector=request.param,
        )
    ]


@pytest.fixture(scope="module")
def single_metrics_namespace(admin_client, unprivileged_client):
    namespace_name = unique_name(name="test-metrics")
    yield from create_ns(admin_client=admin_client, unprivileged_client=unprivileged_client, name=namespace_name)


@pytest.fixture(scope="module")
def single_metric_vm(single_metrics_namespace, unprivileged_client):
    vm = create_vms(
        name_prefix="test-single-vm",
        namespace_name=single_metrics_namespace.name,
        client=unprivileged_client,
        vm_count=SINGLE_VM,
    )[0]
    running_vm(vm=vm)
    yield vm
    vm.clean_up()


@pytest.fixture()
def virt_up_metrics_values(request, prometheus):
    """Get value(int) from the 'up' recording rules(metrics)."""
    query_response = prometheus.query_sampler(
        query=request.param,
    )
    return int(query_response[0]["value"][1])


@pytest.fixture()
def connected_vm_console_successfully(vm_for_test, prometheus):
    with console.Console(vm=vm_for_test) as vmc:
        vmc.sendline("ls")
        yield
    validate_metrics_value(
        prometheus=prometheus,
        metric_name=KUBEVIRT_CONSOLE_ACTIVE_CONNECTIONS_BY_VMI.format(vm_name=vm_for_test.name),
        expected_value="0",
    )


@pytest.fixture()
def connected_vnc_console(prometheus, vm_for_test):
    with VNCConnection(vm=vm_for_test):
        LOGGER.info(f"Checking vnc on {vm_for_test.name}")
        yield
    validate_metrics_value(
        prometheus=prometheus,
        metric_name=KUBEVIRT_VNC_ACTIVE_CONNECTIONS_BY_VMI.format(vm_name=vm_for_test.name),
        expected_value="0",
    )


@pytest.fixture()
def generated_network_traffic(vm_for_test):
    assert_ping_successful(
        src_vm=vm_for_test,
        dst_ip=vm_for_test.vmi.interfaces[0]["ipAddress"],
        count=20,
    )


@pytest.fixture()
def generated_network_traffic_windows_vm(windows_vm_for_test):
    ping(
        src_vm=windows_vm_for_test,
        dst_ip=get_ip_from_vm_or_virt_handler_pod(family=IPV4_STR, vm=windows_vm_for_test),
        windows=True,
        quiet_output=False,
    )


@pytest.fixture(scope="class")
def linux_vm_for_test_interface_name(vm_for_test):
    return vm_for_test.vmi.interfaces[0].podInterfaceName


@pytest.fixture(scope="class")
def windows_vm_for_test_interface_name(windows_vm_for_test):
    return windows_vm_for_test.vmi.interfaces[0].podInterfaceName


@pytest.fixture()
def network_packet_received_windows_vm(windows_vm_for_test, windows_vm_for_test_interface_name):
    return network_packets_received(
        vm=windows_vm_for_test, interface_name=windows_vm_for_test_interface_name, windows_wsl=True
    )


@pytest.fixture()
def network_packet_received_linux_vm(vm_for_test, linux_vm_for_test_interface_name):
    return network_packets_received(vm=vm_for_test, interface_name=linux_vm_for_test_interface_name)


@pytest.fixture(scope="class")
def vm_with_cpu_spec(namespace, unprivileged_client, is_s390x_cluster):
    name = "vm-resource-test"
    with VirtualMachineForTests(
        name=name,
        namespace=namespace.name,
        cpu_cores=TWO_CPU_CORES,
        cpu_sockets=TWO_CPU_SOCKETS,
        cpu_threads=ONE_CPU_THREAD if is_s390x_cluster else TWO_CPU_THREADS,
        body=fedora_vm_body(name=name),
        client=unprivileged_client,
    ) as vm:
        running_vm(vm=vm)
        yield vm


@pytest.fixture()
def vm_with_panic_device(namespace: Namespace, unprivileged_client: DynamicClient) -> Generator[VirtualMachineForTests]:
    """Creates and starts a Linux virtual machine configured with an ISA panic device.

    Yields:
        VirtualMachineForTests: the running virtual machine.
    """
    name = "vm-with-panic-device"
    body = fedora_vm_body(name=name)
    body["spec"]["template"]["spec"]["domain"]["devices"]["panicDevices"] = [{"model": "isa"}]
    with VirtualMachineForTests(
        name=name,
        namespace=namespace.name,
        body=body,
        client=unprivileged_client,
    ) as vm:
        running_vm(vm=vm, wait_for_interfaces=False, check_ssh_connectivity=False)
        yield vm


@pytest.fixture(scope="class")
def windows_golden_image_data_source(
    admin_client: DynamicClient, golden_images_namespace: Namespace
) -> Generator[DataSource]:
    """Retrieves or creates the golden image DataSource for the latest Windows OS.

    Yields:
        DataSource: the Windows golden image DataSource.
    """
    yield from get_or_create_golden_image_data_source(
        admin_client=admin_client,
        golden_images_namespace=golden_images_namespace,
        os_dict=py_config["latest_windows_os_dict"],
    )


@pytest.fixture()
def windows_vm_without_panic_device(
    unprivileged_client: DynamicClient, namespace: Namespace, windows_golden_image_data_source: DataSource
) -> Generator[VirtualMachineForTests]:
    """Creates and starts a Windows virtual machine with an explicitly empty panic device list.

    Yields:
        VirtualMachineForTests: the running virtual machine.
    """
    with vm_instance_from_template(
        request={
            "vm_name": "vm-without-panic-device-windows",
            "template_labels": py_config["latest_windows_os_dict"]["template_labels"],
            "vm_dict": {"spec": {"template": {"spec": {"domain": {"devices": {"panicDevices": []}}}}}},
            "ssh": False,
            "guest_agent": False,
        },
        unprivileged_client=unprivileged_client,
        namespace=namespace,
        data_volume_template=get_data_volume_template_dict_with_default_storage_class(
            data_source=windows_golden_image_data_source
        ),
    ) as vm:
        assert not vm.instance.spec.template.spec.domain.devices.panicDevices, (
            f"VM {vm.name} unexpectedly has panic devices configured"
        )
        yield vm


@pytest.fixture()
def windows_vm_with_panic_device_metrics_test(
    unprivileged_client: DynamicClient, namespace: Namespace, windows_golden_image_data_source: DataSource
) -> Generator[VirtualMachineForTests]:
    """Creates and starts a Windows virtual machine configured with a hyperv panic device.

    Yields:
        VirtualMachineForTests: the running virtual machine.
    """
    yield from windows_vm_from_golden_image(
        unprivileged_client=unprivileged_client,
        namespace=namespace,
        data_volume_template=get_data_volume_template_dict_with_default_storage_class(
            data_source=windows_golden_image_data_source
        ),
        vm_name="vm-with-panic-device-windows",
        template_labels=py_config["latest_windows_os_dict"]["template_labels"],
        vm_dict={"spec": {"template": {"spec": {"domain": {"devices": {"panicDevices": [{"model": "hyperv"}]}}}}}},
        ssh=False,
        guest_agent=False,
    )


@pytest.fixture(scope="class")
def modified_vm_cpu_requests(vm_with_cpu_spec):
    vm_cpu_spec = vm_with_cpu_spec.instance.to_dict()["spec"]["template"]["spec"]["domain"]["cpu"]
    for cpu_param in vm_cpu_spec:
        vm_cpu_spec[cpu_param] += 1
    with ResourceEditor(patches={vm_with_cpu_spec: {"spec": {"template": {"spec": {"domain": {"cpu": vm_cpu_spec}}}}}}):
        yield vm_cpu_spec


@pytest.fixture()
def kubevirt_vmi_status_addresses_ip_labels_values(prometheus, vm_for_test):
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_4MIN,
        sleep=TIMEOUT_15SEC,
        func=prometheus.query_sampler,
        query=KUBEVIRT_VMI_STATUS_ADDRESSES.format(vm_name=vm_for_test.name),
    )
    sample = None
    try:
        for sample in samples:
            if sample:
                # Validate that the relevant labels exists
                metric_result = sample[0].get("metric")
                if all(metric_result.get(label) for label in ["instance", "address"]):
                    return metric_result
    except TimeoutExpiredError:
        LOGGER.info(f"Metric missing instance/address values: {sample}")
        raise


@pytest.fixture()
def vm_virt_controller_ip_address(admin_client, hco_namespace, kubevirt_vmi_status_addresses_ip_labels_values):
    virt_controller_pod_name = kubevirt_vmi_status_addresses_ip_labels_values.get("pod")
    assert virt_controller_pod_name, "virt-controller not found"
    virt_controller_pod_ip = get_pod_by_name_prefix(
        client=admin_client,
        pod_prefix=virt_controller_pod_name,
        namespace=hco_namespace.name,
    ).ip
    assert virt_controller_pod_ip, f"virt-controller: {virt_controller_pod_name} ip not found."
    return virt_controller_pod_ip


@pytest.fixture()
def vm_for_test_snapshot(vm_for_test):
    with vm_snapshot(vm=vm_for_test, name=f"{vm_for_test.name}-snapshot") as snapshot:
        yield snapshot


@pytest.fixture()
def vm_for_test_primary_iface_ip_address(vm_for_test: VirtualMachineForTests) -> str:
    # The kubevirt_vmi_status_addresses metric address is published from the pod
    # network cache before the guest agent reports the interface, so wait for the
    # guest-agent-reported interface status before reading its IP.
    return lookup_iface_status(vm=vm_for_test, iface_name=lookup_primary_network(vm=vm_for_test).name)[IP_ADDRESS]


@pytest.fixture()
def disk_file_system_info_linux(admin_client, vm_for_test):
    return disk_file_system_info(vm=vm_for_test, admin_client=admin_client)


@pytest.fixture()
def disk_file_system_info_windows(admin_client, windows_vm_for_test):
    return disk_file_system_info(vm=windows_vm_for_test, admin_client=admin_client)


@pytest.fixture()
def file_system_metric_mountpoints_existence(request, prometheus, vm_for_test, disk_file_system_info_linux):
    capacity_or_used = request.param
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_2MIN,
        sleep=TIMEOUT_15SEC,
        func=metric_result_output_dict_by_mountpoint,
        prometheus=prometheus,
        capacity_or_used=capacity_or_used,
        vm_name=vm_for_test.name,
    )
    mount_points_with_value_zero = None
    try:
        for sample in samples:
            if sample:
                if [mount_point for mount_point in disk_file_system_info_linux if not sample.get(mount_point)]:
                    continue
                mount_points_with_value_zero = {
                    mount_point: float(sample[mount_point]) for mount_point in sample if int(sample[mount_point]) == 0
                }
                if not mount_points_with_value_zero:
                    return
    except TimeoutExpiredError:
        LOGGER.info(f"There is at least one mount point with value zero: {mount_points_with_value_zero}")
        raise


@pytest.fixture(scope="class")
def vm_for_test_with_resource_limits(namespace, unprivileged_client):
    vm_name = "vm-with-limits"
    with VirtualMachineForTests(
        name=vm_name,
        namespace=namespace.name,
        cpu_limits=ONE_CPU_CORE,
        memory_limits=Images.Fedora.DEFAULT_MEMORY_SIZE,
        body=fedora_vm_body(name=vm_name),
        client=unprivileged_client,
    ) as vm:
        running_vm(vm=vm)
        yield vm


@pytest.fixture()
def storage_class_labels_for_testing(admin_client):
    chosen_sc_name = py_config["default_storage_class"]
    return {
        "storageclass": chosen_sc_name,
        "smartclone": "true" if is_snapshot_supported_by_sc(sc_name=chosen_sc_name, client=admin_client) else "false",
        "virtdefault": "true"
        if StorageClass(client=admin_client, name=chosen_sc_name).instance.metadata.annotations[
            StorageClass.Annotations.IS_DEFAULT_VIRT_CLASS
        ]
        == "true"
        else "false",
    }


@pytest.fixture(scope="class")
def template_validator_finalizer(admin_client, hco_namespace):
    deployment = Deployment(name=VIRT_TEMPLATE_VALIDATOR, namespace=hco_namespace.name, client=admin_client)
    with ResourceEditorValidateHCOReconcile(
        admin_client=admin_client,
        patches={deployment: {"metadata": {"finalizers": ["ssp.kubernetes.io/temporary-finalizer"]}}},
    ):
        yield


@pytest.fixture(scope="class")
def deleted_ssp_operator_pod(admin_client, hco_namespace):
    get_pod_by_name_prefix(
        client=admin_client,
        pod_prefix=SSP_OPERATOR,
        namespace=hco_namespace.name,
    ).delete(wait=True)
    yield
    verify_ssp_pod_is_running(client=admin_client, hco_namespace=hco_namespace)


@pytest.fixture(scope="class")
def initiate_metric_value(request, prometheus):
    return get_metrics_value(prometheus=prometheus, metrics_name=request.param)


@pytest.fixture()
def vm_for_vm_disk_allocation_size_test(namespace, unprivileged_client, golden_images_namespace):
    with VirtualMachineForTests(
        client=unprivileged_client,
        name="disk-allocation-size-vm",
        namespace=namespace.name,
        data_volume_template=data_volume_template_with_source_ref_dict(
            data_source=DataSource(
                name=OS_FLAVOR_FEDORA,
                namespace=golden_images_namespace.name,
                client=unprivileged_client,
            ),
            storage_class=py_config["default_storage_class"],
        ),
        memory_guest=Images.Fedora.DEFAULT_MEMORY_SIZE,
    ) as vm:
        running_vm(vm=vm)
        yield vm


@pytest.fixture()
def vnic_info_from_vm_or_vmi_linux(request, running_metric_vm):
    return vnic_info_from_vm_or_vmi(vm_or_vmi=request.param, vm=running_metric_vm)


@pytest.fixture()
def vnic_info_from_vmi_windows(windows_vm_for_test):
    return vnic_info_from_vm_or_vmi(vm_or_vmi="vmi", vm=windows_vm_for_test)


@pytest.fixture()
def vmi_guest_os_kernel_release_info_windows(windows_vm_for_test, admin_client):
    return get_vmi_guest_os_kernel_release_info_metric_from_vm(
        vm=windows_vm_for_test, admin_client=admin_client, windows=True
    )


@pytest.fixture()
def linux_vm_info_to_compare(single_metric_vm):
    return get_vm_comparison_info_dict(vm=single_metric_vm)


@pytest.fixture()
def windows_vm_info_to_compare(windows_vm_for_test):
    return get_vm_comparison_info_dict(vm=windows_vm_for_test)


@pytest.fixture(scope="package")
def windows_vm_namespace(admin_client, unprivileged_client):
    yield from create_ns(
        admin_client=admin_client,
        unprivileged_client=unprivileged_client,
        name=unique_name(name="observability-win-vm"),
    )


@pytest.fixture(scope="package")
def windows_vm_for_test(windows_vm_namespace, unprivileged_client):
    with create_windows11_wsl2_vm(
        dv_name="dv-for-windows",
        namespace=windows_vm_namespace.name,
        client=unprivileged_client,
        vm_name="win-vm-for-test",
        storage_class=py_config["default_storage_class"],
    ) as vm:
        yield vm


@pytest.fixture(scope="class")
def vm_for_migration_metrics_test(namespace, unprivileged_client, cpu_for_migration):
    name = "vm-for-migration-metrics-test"
    with VirtualMachineForTests(
        name=name,
        namespace=namespace.name,
        body=fedora_vm_body(name=name),
        cpu_model=cpu_for_migration,
        additional_labels=MIGRATION_POLICY_VM_LABEL,
        client=unprivileged_client,
    ) as vm:
        running_vm(vm=vm, check_ssh_connectivity=False)
        yield vm


@pytest.fixture(scope="class")
def vm_migration_metrics_vmim_scope_class(admin_client, vm_for_migration_metrics_test):
    with VirtualMachineInstanceMigration(
        name="vm-migration-metrics-vmim",
        namespace=vm_for_migration_metrics_test.namespace,
        vmi_name=vm_for_migration_metrics_test.vmi.name,
        client=admin_client,
    ) as vmim:
        vmim.wait_for_status(status=vmim.Status.RUNNING, timeout=TIMEOUT_3MIN)
        yield vmim


@pytest.fixture()
def vm_migration_metrics_vmim_scope_function(admin_client, vm_for_migration_metrics_test):
    with VirtualMachineInstanceMigration(
        name="vm-migration-metrics-vmim",
        namespace=vm_for_migration_metrics_test.namespace,
        vmi_name=vm_for_migration_metrics_test.vmi.name,
        client=admin_client,
    ) as vmim:
        vmim.wait_for_status(status=vmim.Status.RUNNING, timeout=TIMEOUT_3MIN)
        yield vmim


@pytest.fixture(scope="class")
def migration_succeeded_scope_class(vm_migration_metrics_vmim_scope_class):
    vm_migration_metrics_vmim_scope_class.wait_for_status(
        status=vm_migration_metrics_vmim_scope_class.Status.SUCCEEDED, timeout=TIMEOUT_5MIN
    )


@pytest.fixture()
def initial_metric_value(request, prometheus):
    return int(get_metrics_value(prometheus=prometheus, metrics_name=request.param))


@pytest.fixture(scope="class")
def deleted_vmi(running_metric_vm):
    running_metric_vm.delete(wait=True)


@pytest.fixture()
def deleted_windows_vmi(windows_vm_for_test):
    windows_vm_for_test.delete(wait=True)


@pytest.fixture(scope="module")
def enabled_aaq_in_hco_scope_module(admin_client, hco_namespace, hyperconverged_resource_scope_module):
    with enabled_aaq_in_hco(
        client=admin_client,
        hco_namespace=hco_namespace,
        hyperconverged_resource=hyperconverged_resource_scope_module,
    ):
        yield


@pytest.fixture()
def application_aware_resource_quota_creation_timestamp(application_aware_resource_quota):
    return application_aware_resource_quota.instance.metadata.creationTimestamp


@pytest.fixture()
def aaq_resource_hard_limit_and_used(application_aware_resource_quota):
    application_aware_resource_quota_instance = application_aware_resource_quota.instance
    resource_hard_limit = application_aware_resource_quota_instance.spec.hard
    resource_used = application_aware_resource_quota_instance.status.used
    formatted_hard_limit = {
        key: int(bitmath.parse_string_unsafe(value).to_Byte().value) if isinstance(value, str) else int(value)
        for key, value in resource_hard_limit.items()
    }
    formatted_used_value = {
        key: int(bitmath.parse_string_unsafe(value).to_Byte().value) if isinstance(value, str) else int(value)
        for key, value in resource_used.items()
    }
    return formatted_hard_limit, formatted_used_value


@pytest.fixture(scope="class")
def fedora_vm_with_stress_ng(namespace, unprivileged_client, golden_images_namespace):
    with VirtualMachineForTests(
        client=unprivileged_client,
        name="fedora-vm-test-with-stress-ng",
        namespace=namespace.name,
        vm_instance_type=VirtualMachineClusterInstancetype(client=unprivileged_client, name=U1_SMALL),
        vm_preference=VirtualMachineClusterPreference(client=unprivileged_client, name=OS_FLAVOR_FEDORA),
        data_volume_template=data_volume_template_with_source_ref_dict(
            data_source=DataSource(
                name=OS_FLAVOR_FEDORA,
                namespace=golden_images_namespace.name,
                client=unprivileged_client,
            ),
            storage_class=py_config["default_storage_class"],
        ),
    ) as vm:
        running_vm(vm=vm)
        yield vm


@pytest.fixture(scope="class")
def qemu_guest_agent_version_validated(fedora_vm_with_stress_ng):
    LOGGER.info(f"Checking qemu-guest-agent package on VM: {fedora_vm_with_stress_ng.name}")
    guest_agent_version_str = get_linux_guest_agent_version(ssh_exec=fedora_vm_with_stress_ng.ssh_exec)
    LOGGER.info(f"qemu-guest-agent version: {guest_agent_version_str}")
    guest_agent_version = Version(version=guest_agent_version_str)
    assert guest_agent_version >= Version(version=MINIMUM_QEMU_GUEST_AGENT_VERSION_FOR_GUEST_LOAD_METRICS), (
        f"qemu-guest-agent version {guest_agent_version} is less than required "
        f"{MINIMUM_QEMU_GUEST_AGENT_VERSION_FOR_GUEST_LOAD_METRICS}"
    )


@pytest.fixture(scope="class")
def initial_guest_load_metrics_values(prometheus, fedora_vm_with_stress_ng):
    """Capture initial values for all guest load metrics before stressing the VM."""

    return {
        metric: get_metrics_value(
            prometheus=prometheus,
            metrics_name=f"{metric}{{name='{fedora_vm_with_stress_ng.name}'}}",
        )
        for metric in GUEST_LOAD_TIME_PERIODS
    }


@pytest.fixture(scope="class")
def stressed_vm_cpu_fedora(fedora_vm_with_stress_ng):
    LOGGER.info(f"Starting CPU stress test on VM: {fedora_vm_with_stress_ng.name}")
    start_stress_on_vm(
        vm=fedora_vm_with_stress_ng,
        stress_command=STRESS_CPU_MEM_IO_COMMAND.format(workers="2", memory="50%", timeout="30m"),
    )


@pytest.fixture(scope="class")
def vm_created_pod_total_initial_metric_value(prometheus, namespace):
    return int(
        get_metrics_value(
            prometheus=prometheus, metrics_name=KUBEVIRT_VM_CREATED_BY_POD_TOTAL.format(namespace=namespace.name)
        )
    )


@pytest.fixture(scope="class")
def initial_vmi_deletion_metrics_values(prometheus):
    return {
        metric: int(get_metrics_value(prometheus=prometheus, metrics_name=metric))
        for metric in [
            KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_SUM_SUCCEEDED,
            SUM_KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_BUCKET_SUCCEEDED,
            KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_COUNT_SUCCEEDED,
        ]
    }


@pytest.fixture(scope="class")
def expected_cpu_affinity_metric_value(admin_client, vm_with_cpu_spec):
    """Calculate expected kubevirt_vmi_node_cpu_affinity metric value."""
    # Calculate VM CPU count
    vm_cpu = vm_with_cpu_spec.vmi.instance.spec.domain.cpu
    cpu_count_from_vm = (vm_cpu.threads or 1) * (vm_cpu.cores or 1) * (vm_cpu.sockets or 1)
    # Get node CPU capacity
    cpu_count_from_vm_node = int(
        vm_with_cpu_spec.vmi.get_node(privileged_client=admin_client).instance.status.capacity.cpu
    )

    # return multiplication for multi-CPU VMs
    return str(cpu_count_from_vm_node * cpu_count_from_vm)


@pytest.fixture(scope="class")
def initial_vmi_sync_total_values(prometheus, vm_for_migration_metrics_test):
    metric_query = KUBEVIRT_VMI_SYNC_TOTAL.format(vm_name=vm_for_migration_metrics_test.name)
    results = validate_vmi_sync_total_reported_and_positive(prometheus=prometheus, metric_query=metric_query)
    return {result["metric"]["pod"]: float(result["value"][1]) for result in results}


@pytest.fixture(scope="class")
def deleted_vmi_sync_total_vm(vm_for_migration_metrics_test):
    vm_for_migration_metrics_test.delete(wait=True)


@pytest.fixture(scope="class")
def vm_for_nad_swap_test(
    unprivileged_client,
    namespace,
    bridge_nad_a,
):
    vm_name = "vm-nad-swap-vnic-info"
    spec = base_vmspec()
    spec.template.spec.domain.devices = Devices(
        interfaces=[
            Interface(name="default", masquerade={}),
            Interface(name=_NAD_SWAP_SECONDARY_IFACE, bridge={}),
        ]
    )
    spec.template.spec.networks = [
        Network(name="default", pod={}),
        Network(name=_NAD_SWAP_SECONDARY_IFACE, multus=Multus(networkName=bridge_nad_a.name)),
    ]
    with fedora_vm(namespace=namespace.name, name=vm_name, client=unprivileged_client, spec=spec) as vm:
        vm.start(wait=True)
        yield vm


@pytest.fixture(scope="class")
def post_nad_swap_vm(
    vm_for_nad_swap_test,
    bridge_nad_b,
):
    update_nad_references(
        vm=vm_for_nad_swap_test,
        nad_name_by_net={_NAD_SWAP_SECONDARY_IFACE: bridge_nad_b.name},
    )
    yield vm_for_nad_swap_test


@pytest.fixture(scope="class")
def expected_vnic_info_after_swap(
    post_nad_swap_vm,
    bridge_nad_b,
):
    vm_interfaces = post_nad_swap_vm.instance.spec.template.spec.domain.devices.interfaces
    secondary_interface = next(iface for iface in vm_interfaces if iface["name"] == _NAD_SWAP_SECONDARY_IFACE)
    binding_info = binding_name_and_type_from_vm_or_vmi(vm_interface=secondary_interface)
    return {
        "vnic_name": _NAD_SWAP_SECONDARY_IFACE,
        BINDING_NAME: binding_info[BINDING_NAME],
        BINDING_TYPE: binding_info[BINDING_TYPE],
        "network": bridge_nad_b.name,
    }
