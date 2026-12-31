import pytest
from ocp_resources.network_addons_config import NetworkAddonsConfig
from ocp_resources.network_attachment_definition import OVNOverlayNetworkAttachmentDefinition
from ocp_resources.resource import ResourceEditor

from libs.vm.oper import run_vm
from tests.network.kubemacpool import utils as kmp_utils
from utilities.constants.networking import FLAT_OVERLAY_STR, KMP_VM_ASSIGNMENT_LABEL
from utilities.hco import ResourceEditorValidateHCOReconcile
from utilities.infra import create_ns, get_node_selector_dict
from utilities.virt import VirtualMachineForTests, fedora_vm_body


@pytest.fixture(scope="module")
def kubemacpool_net_prefix(index_number):
    yield f"kmp-{next(index_number)}"


@pytest.fixture(scope="module")
def manual_mac_nad(
    admin_client,
    namespace,
    kubemacpool_net_prefix,
):
    nad_name = f"{kubemacpool_net_prefix}-manual-mac-nad"
    with OVNOverlayNetworkAttachmentDefinition(
        name=nad_name,
        namespace=namespace.name,
        network_name=nad_name,
        topology=FLAT_OVERLAY_STR,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="module")
def automatic_mac_nad(
    admin_client,
    namespace,
    kubemacpool_net_prefix,
):
    nad_name = f"{kubemacpool_net_prefix}-automatic-mac-nad"
    with OVNOverlayNetworkAttachmentDefinition(
        name=nad_name,
        namespace=namespace.name,
        network_name=nad_name,
        topology=FLAT_OVERLAY_STR,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="module")
def manual_mac_out_of_pool_nad(
    admin_client,
    namespace,
    kubemacpool_net_prefix,
):
    nad_name = f"{kubemacpool_net_prefix}-manual-out-pool-mac-nad"
    with OVNOverlayNetworkAttachmentDefinition(
        name=nad_name,
        namespace=namespace.name,
        network_name=nad_name,
        topology=FLAT_OVERLAY_STR,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="module")
def automatic_mac_tuning_net_nad(
    admin_client,
    namespace,
    kubemacpool_net_prefix,
):
    nad_name = f"{kubemacpool_net_prefix}-automatic-mac-tun-net-nad"
    with OVNOverlayNetworkAttachmentDefinition(
        name=nad_name,
        namespace=namespace.name,
        network_name=nad_name,
        topology=FLAT_OVERLAY_STR,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="class")
def disabled_ns_nad(
    admin_client,
    kubemacpool_net_prefix,
    disabled_ns,
):
    nad_name = f"{kubemacpool_net_prefix}-{disabled_ns.name}-nad"
    with OVNOverlayNetworkAttachmentDefinition(
        name=nad_name,
        namespace=disabled_ns.name,
        network_name=nad_name,
        topology=FLAT_OVERLAY_STR,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="class")
def enabled_ns_nad(
    admin_client,
    kubemacpool_net_prefix,
    kmp_enabled_ns,
):
    nad_name = f"{kubemacpool_net_prefix}-{kmp_enabled_ns.name}-nad"
    with OVNOverlayNetworkAttachmentDefinition(
        name=nad_name,
        namespace=kmp_enabled_ns.name,
        network_name=nad_name,
        topology=FLAT_OVERLAY_STR,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="class")
def no_label_ns_nad(
    admin_client,
    kubemacpool_net_prefix,
    no_label_ns,
):
    nad_name = f"{kubemacpool_net_prefix}-{no_label_ns.name}-nad"
    with OVNOverlayNetworkAttachmentDefinition(
        name=nad_name,
        namespace=no_label_ns.name,
        network_name=nad_name,
        topology=FLAT_OVERLAY_STR,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="module")
def all_nads(
    manual_mac_nad,
    automatic_mac_nad,
    manual_mac_out_of_pool_nad,
    automatic_mac_tuning_net_nad,
):
    return [
        manual_mac_nad.name,
        automatic_mac_nad.name,
        manual_mac_out_of_pool_nad.name,
        automatic_mac_tuning_net_nad.name,
    ]


@pytest.fixture(scope="class")
def vm_a(
    namespace,
    all_nads,
    worker_node1,
    mac_pool,
    unprivileged_client,
):
    requested_network_config = kmp_utils.vm_network_config(
        mac_pool=mac_pool, all_nads=all_nads, end_ip_octet=1, mac_uid="1"
    )
    yield from kmp_utils.create_vm(
        name="vm-fedora-a",
        iface_config=requested_network_config,
        namespace=namespace,
        node_selector=get_node_selector_dict(node_selector=worker_node1.hostname),
        client=unprivileged_client,
        mac_pool=mac_pool,
    )


@pytest.fixture(scope="class")
def vm_b(
    namespace,
    all_nads,
    worker_node2,
    mac_pool,
    unprivileged_client,
):
    requested_network_config = kmp_utils.vm_network_config(
        mac_pool=mac_pool, all_nads=all_nads, end_ip_octet=2, mac_uid="2"
    )
    yield from kmp_utils.create_vm(
        name="vm-fedora-b",
        iface_config=requested_network_config,
        namespace=namespace,
        node_selector=get_node_selector_dict(node_selector=worker_node2.hostname),
        client=unprivileged_client,
        mac_pool=mac_pool,
    )


@pytest.fixture(scope="class")
def running_vm_a(vm_a):
    return run_vm(
        vm=vm_a,
        ip_addresses_by_spec_net_name={
            iface_config.name: [str(iface_config.ip_address)] for iface_config in vm_a.iface_config.values()
        },
    )


@pytest.fixture(scope="class")
def running_vm_b(vm_b):
    return run_vm(
        vm=vm_b,
        ip_addresses_by_spec_net_name={
            iface_config.name: [str(iface_config.ip_address)] for iface_config in vm_b.iface_config.values()
        },
    )


@pytest.fixture()
def restarted_vmi_a(vm_a):
    vm_a.stop(wait=True)
    vm_a.start(wait=True)
    vm_a.wait_for_agent_connected()
    return vm_a


@pytest.fixture()
def restarted_vmi_b(vm_b):
    vm_b.stop(wait=True)
    vm_b.start(wait=True)
    vm_b.wait_for_agent_connected()
    return vm_b


@pytest.fixture(scope="class")
def disabled_ns_vm(admin_client, disabled_ns, disabled_ns_nad, mac_pool):
    networks = {disabled_ns_nad.name: disabled_ns_nad.name}
    name = f"{disabled_ns.name}-vm"
    with VirtualMachineForTests(
        namespace=disabled_ns.name,
        name=name,
        networks=networks,
        interfaces=networks.keys(),
        body=fedora_vm_body(name=name),
        client=admin_client,
    ) as vm:
        mac_pool.append_macs(vm=vm)
        vm.start(wait=True)
        vm.vmi.wait_until_running()
        yield vm
        mac_pool.remove_macs(vm=vm)


@pytest.fixture(scope="class")
def enabled_ns_vm(admin_client, kmp_enabled_ns, enabled_ns_nad, mac_pool):
    networks = {enabled_ns_nad.name: enabled_ns_nad.name}
    name = f"{kmp_enabled_ns.name}-vm"
    with VirtualMachineForTests(
        namespace=kmp_enabled_ns.name,
        name=name,
        networks=networks,
        interfaces=networks.keys(),
        body=fedora_vm_body(name=name),
        client=admin_client,
    ) as vm:
        mac_pool.append_macs(vm=vm)
        vm.start(wait=True)
        vm.vmi.wait_until_running()
        yield vm
        mac_pool.remove_macs(vm=vm)


@pytest.fixture(scope="class")
def no_label_ns_vm(admin_client, no_label_ns, no_label_ns_nad, mac_pool):
    networks = {no_label_ns_nad.name: no_label_ns_nad.name}
    name = f"{no_label_ns.name}-vm"
    with VirtualMachineForTests(
        namespace=no_label_ns.name,
        name=name,
        networks=networks,
        interfaces=networks.keys(),
        body=fedora_vm_body(name=name),
        client=admin_client,
    ) as vm:
        mac_pool.append_macs(vm=vm)
        vm.start(wait=True)
        vm.vmi.wait_until_running()
        yield vm
        mac_pool.remove_macs(vm=vm)


@pytest.fixture(scope="class")
def disabled_ns(admin_client, kmp_vm_label):
    kmp_vm_label[KMP_VM_ASSIGNMENT_LABEL] = "ignore"
    yield from create_ns(admin_client=admin_client, name="kmp-disabled", labels=kmp_vm_label)


@pytest.fixture(scope="class")
def no_label_ns(admin_client, kmp_vm_label):
    yield from create_ns(admin_client=admin_client, name="kmp-default")


@pytest.fixture()
def kmp_down(cnao_down, kmp_deployment):
    with ResourceEditor(patches={kmp_deployment: {"spec": {"replicas": 0}}}):
        kmp_deployment.wait_for_replicas(deployed=False)
        yield

    kmp_deployment.wait_for_replicas()


@pytest.fixture()
def cnao_down(admin_client, cnao_deployment):
    with ResourceEditorValidateHCOReconcile(
        patches={cnao_deployment: {"spec": {"replicas": 0}}},
        list_resource_reconcile=[NetworkAddonsConfig],
        admin_client=admin_client,
    ):
        cnao_deployment.wait_for_replicas(deployed=False)
        yield

    cnao_deployment.wait_for_replicas()
