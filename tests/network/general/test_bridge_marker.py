from contextlib import contextmanager

import pytest
from timeout_sampler import TimeoutExpiredError

from utilities.constants.networking import LINUX_BRIDGE
from utilities.constants.timeouts import TIMEOUT_2MIN, TIMEOUT_30SEC
from utilities.infra import get_node_selector_dict
from utilities.network import network_device, network_nad
from utilities.virt import VirtualMachineForTests, fedora_vm_body

# todo: revisit the hardcoded value and consolidate it with default timeout
# (perhaps by exposing it via test configuration parameter)
_VM_RUNNING_TIMEOUT = TIMEOUT_2MIN  # seems to be enough
_VM_NOT_RUNNING_TIMEOUT = TIMEOUT_30SEC
BRIDGEMARKER1 = "bridgemarker1"
BRIDGEMARKER2 = "bridgemarker2"
BRIDGEMARKER3 = "bridgemarker3"

pytestmark = pytest.mark.single_nic


@contextmanager
def create_bridge_attached_vm_for_bridge_marker(unprivileged_client, namespace, bridge_marker_bridge_network):
    networks = {bridge_marker_bridge_network.name: bridge_marker_bridge_network.name}
    name = _get_name(suffix="bridge-vm")
    with VirtualMachineForTests(
        namespace=namespace.name,
        name=name,
        networks=networks,
        interfaces=sorted(networks.keys()),
        body=fedora_vm_body(name=name),
        client=unprivileged_client,
    ) as vm:
        yield vm


def _get_name(suffix):
    return f"brm-{suffix}"


@pytest.fixture()
def bridge_marker_bridge_network(admin_client, namespace):
    with network_nad(
        nad_type=LINUX_BRIDGE,
        nad_name=BRIDGEMARKER1,
        interface_name=BRIDGEMARKER1,
        namespace=namespace,
        client=admin_client,
    ) as attachdef:
        yield attachdef


@pytest.fixture()
def bridge_networks(admin_client, namespace):
    with network_nad(
        nad_type=LINUX_BRIDGE,
        nad_name=BRIDGEMARKER2,
        interface_name=BRIDGEMARKER2,
        namespace=namespace,
        client=admin_client,
    ) as bridgemarker2_nad:
        with network_nad(
            nad_type=LINUX_BRIDGE,
            nad_name=BRIDGEMARKER3,
            interface_name=BRIDGEMARKER3,
            namespace=namespace,
            client=admin_client,
        ) as bridgemarker3_nad:
            yield bridgemarker2_nad, bridgemarker3_nad


@pytest.fixture()
def bridge_attached_vmi_for_bridge_marker_no_device(unprivileged_client, namespace, bridge_marker_bridge_network):
    with create_bridge_attached_vm_for_bridge_marker(
        unprivileged_client=unprivileged_client,
        namespace=namespace,
        bridge_marker_bridge_network=bridge_marker_bridge_network,
    ) as vm:
        vm.start()
        yield vm.vmi


@pytest.fixture()
def bridge_attached_vmi_for_bridge_marker_device_exists(unprivileged_client, namespace, bridge_marker_bridge_network):
    with create_bridge_attached_vm_for_bridge_marker(
        unprivileged_client=unprivileged_client,
        namespace=namespace,
        bridge_marker_bridge_network=bridge_marker_bridge_network,
    ) as vm:
        vm.start(wait=True)
        vm.wait_for_agent_connected()
        yield vm.vmi


@pytest.fixture()
def multi_bridge_attached_vmi(namespace, bridge_networks, unprivileged_client):
    networks = {b.name: b.name for b in bridge_networks}
    name = _get_name(suffix="multi-bridge-vm")
    with VirtualMachineForTests(
        namespace=namespace.name,
        name=name,
        networks=networks,
        interfaces=sorted(networks.keys()),
        client=unprivileged_client,
        body=fedora_vm_body(name=name),
    ) as vm:
        vm.start()
        yield vm.vmi


@pytest.fixture()
def bridge_device_on_all_nodes(nmstate_dependent_placeholder, admin_client):
    with network_device(
        interface_type=LINUX_BRIDGE,
        nncp_name="bridge-marker1",
        interface_name=BRIDGEMARKER1,
        client=admin_client,
    ) as dev:
        yield dev


@pytest.fixture()
def non_homogenous_bridges(nmstate_dependent_placeholder, admin_client, worker_node1, worker_node2):
    with network_device(
        interface_type=LINUX_BRIDGE,
        nncp_name="bridge-marker2",
        interface_name=BRIDGEMARKER2,
        node_selector=get_node_selector_dict(node_selector=worker_node1.hostname),
        client=admin_client,
    ) as bridgemarker2_ncp:
        with network_device(
            interface_type=LINUX_BRIDGE,
            nncp_name="bridge-marker3",
            interface_name=BRIDGEMARKER3,
            node_selector=get_node_selector_dict(node_selector=worker_node2.hostname),
            client=admin_client,
        ) as bridgemarker3_ncp:
            yield bridgemarker2_ncp, bridgemarker3_ncp


@pytest.mark.sno
@pytest.mark.s390x
def test_bridge_marker_no_device(bridge_marker_bridge_network, bridge_attached_vmi_for_bridge_marker_no_device):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-701 # <skip-jira-utils-check>
    Polarion: CNV-2234

    Check that VMI fails to start when bridge device is missing.
    """
    with pytest.raises(TimeoutExpiredError):
        bridge_attached_vmi_for_bridge_marker_no_device.wait_until_running(timeout=_VM_NOT_RUNNING_TIMEOUT, logs=False)

    # validate the exact reason for VMI startup failure is missing bridge
    bridge_attached_vmi_for_bridge_marker_no_device.wait_for_condition(
        condition="PodScheduled",
        status="False",
        reason="Unschedulable",
        message=f"Insufficient {bridge_marker_bridge_network.resource_name}",
        timeout=2,
    )


# note: the order of fixtures is important because we should first create the
# device before attaching a VMI to it
@pytest.mark.sno
@pytest.mark.s390x
def test_bridge_marker_device_exists(bridge_device_on_all_nodes, bridge_attached_vmi_for_bridge_marker_device_exists):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-701 # <skip-jira-utils-check>
    Polarion: CNV-2235

    Check that VMI successfully starts when bridge device is present.
    """
    bridge_attached_vmi_for_bridge_marker_device_exists.wait_until_running(timeout=_VM_RUNNING_TIMEOUT)


@pytest.mark.s390x
def test_bridge_marker_devices_exist_on_different_nodes(
    bridge_networks,
    non_homogenous_bridges,
    multi_bridge_attached_vmi,
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-701 # <skip-jira-utils-check>
    Polarion: CNV-2309

    Check that VMI fails to start when attached to two bridges located on different nodes.
    """
    with pytest.raises(TimeoutExpiredError):
        multi_bridge_attached_vmi.wait_until_running(timeout=_VM_NOT_RUNNING_TIMEOUT, logs=False)

    # validate the exact reason for VMI startup failure is missing bridge
    for bridge in bridge_networks:
        multi_bridge_attached_vmi.wait_for_condition(
            condition="PodScheduled",
            status="False",
            reason="Unschedulable",
            message=f"Insufficient {bridge.resource_name}",
            timeout=2,
        )
