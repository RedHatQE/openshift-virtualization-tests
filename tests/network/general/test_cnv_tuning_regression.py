import pytest

from libs.net.ip import random_ipv4_address
from utilities.constants.networking import LINUX_BRIDGE
from utilities.infra import get_node_selector_dict
from utilities.network import compose_cloud_init_data_dict, network_device, network_nad
from utilities.virt import VirtualMachineForTests, fedora_vm_body


@pytest.fixture()
def linux_bridge_nad(admin_client, namespace):
    with network_nad(
        namespace=namespace,
        nad_type=LINUX_BRIDGE,
        nad_name="br1-nad",
        interface_name="br1bridge",
        tuning=True,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture()
def linux_bridge_device(nmstate_dependent_placeholder, admin_client, worker_node1, linux_bridge_nad):
    with network_device(
        interface_type=LINUX_BRIDGE,
        nncp_name="cnv-tuning-nncp",
        interface_name=linux_bridge_nad.bridge_name,
        node_selector=get_node_selector_dict(node_selector=worker_node1.hostname),
        client=admin_client,
    ) as dev:
        yield dev


@pytest.fixture()
def cnv_tuning_vm(unprivileged_client, worker_node1, linux_bridge_nad, linux_bridge_device):
    name = "tuning-vma"
    networks = {"net1": linux_bridge_nad.name}
    network_data_data = {"ethernets": {"eth1": {"addresses": [str(random_ipv4_address(net_seed=0, host_address=1))]}}}

    with VirtualMachineForTests(
        namespace=linux_bridge_nad.namespace,
        name=name,
        networks=networks,
        interfaces=sorted(networks.keys()),
        client=unprivileged_client,
        body=fedora_vm_body(name=name),
        node_selector=get_node_selector_dict(node_selector=worker_node1.hostname),
        cloud_init_data=compose_cloud_init_data_dict(
            network_data=network_data_data,
        ),
    ) as vm:
        yield vm


@pytest.mark.ipv4
@pytest.mark.single_nic
@pytest.mark.s390x
def test_vm_cnv_tuning_regression(cnv_tuning_vm):
    """
    Jira: https://redhat.atlassian.net/browse/KNIP-360 # <skip-jira-utils-check>
    Polarion: CNV-7287
    """
    cnv_tuning_vm.start(wait=True)
    cnv_tuning_vm.wait_for_agent_connected()
