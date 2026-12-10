import logging
from collections import OrderedDict

import pytest
from ocp_resources.resource import ResourceEditor
from timeout_sampler import TimeoutSampler

from libs.net.ip import random_ipv4_address
from libs.net.vmspec import lookup_iface_status_ip
from tests.network.nmstate.libnmstate import NMSTATE_HANDLER
from tests.network.utils import (
    assert_nncp_successfully_configured,
    assert_ssh_alive,
    run_ssh_in_background,
)
from utilities.constants.networking import LINUX_BRIDGE
from utilities.constants.timeouts import TIMEOUT_1MIN, TIMEOUT_5SEC
from utilities.data_utils import name_prefix
from utilities.infra import get_node_selector_dict, get_pod_by_name_prefix
from utilities.network import (
    assert_ping_successful,
    compose_cloud_init_data_dict,
    is_destination_pingable_from_vm,
    network_device,
    network_nad,
)
from utilities.virt import VirtualMachineForTests, fedora_vm_body

LOGGER = logging.getLogger(__name__)
BRIDGE_NAME = "br-nmstate"


def restart_nmstate_handler(admin_client, nmstate_ds, nmstate_namespace):
    LOGGER.info("Delete NMstate PODs")
    for pod in get_pod_by_name_prefix(
        client=admin_client,
        pod_prefix=NMSTATE_HANDLER,
        namespace=nmstate_namespace.name,
        get_all=True,
    ):
        pod.delete(wait=True)
    nmstate_ds.wait_until_deployed()


@pytest.fixture(scope="class")
def nmstate_linux_bridge_device_worker_1(
    nmstate_dependent_placeholder, admin_client, hosts_common_available_ports, worker_node1
):
    with network_device(
        interface_type=LINUX_BRIDGE,
        nncp_name=f"restart-nmstate-{name_prefix(worker_node1.name)}",
        interface_name=BRIDGE_NAME,
        node_selector=get_node_selector_dict(node_selector=worker_node1.hostname),
        ports=[hosts_common_available_ports[-1]],
        client=admin_client,
    ) as br_dev:
        yield br_dev


@pytest.fixture(scope="class")
def nmstate_linux_bridge_device_worker_2(
    nmstate_dependent_placeholder, admin_client, hosts_common_available_ports, worker_node2
):
    with network_device(
        interface_type=LINUX_BRIDGE,
        nncp_name=f"restart-nmstate-{name_prefix(worker_node2.name)}",
        interface_name=BRIDGE_NAME,
        node_selector=get_node_selector_dict(node_selector=worker_node2.hostname),
        ports=[hosts_common_available_ports[-1]],
        client=admin_client,
    ) as br_dev:
        yield br_dev


@pytest.fixture(scope="class")
def nmstate_linux_nad(
    admin_client,
    namespace,
    nmstate_linux_bridge_device_worker_1,
    nmstate_linux_bridge_device_worker_2,
):
    with network_nad(
        namespace=namespace,
        nad_type=nmstate_linux_bridge_device_worker_1.bridge_type,
        nad_name="nmstate-br1test-nad",
        interface_name=nmstate_linux_bridge_device_worker_1.bridge_name,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="class")
def nmstate_linux_bridge_attached_vma(
    worker_node1,
    namespace,
    unprivileged_client,
    nmstate_linux_nad,
):
    name = "vma"
    networks = OrderedDict()
    networks[nmstate_linux_nad.name] = nmstate_linux_nad.name
    network_data_data = {
        "ethernets": {
            "eth1": {"addresses": [str(random_ipv4_address(net_seed=0, host_address=1))]},
        }
    }

    cloud_init_data = compose_cloud_init_data_dict(
        network_data=network_data_data,
    )

    with VirtualMachineForTests(
        namespace=namespace.name,
        name=name,
        body=fedora_vm_body(name=name),
        networks=networks,
        interfaces=networks.keys(),
        node_selector=get_node_selector_dict(node_selector=worker_node1.hostname),
        cloud_init_data=cloud_init_data,
        client=unprivileged_client,
    ) as vm:
        vm.start(wait=True)
        yield vm


@pytest.fixture(scope="class")
def nmstate_linux_bridge_attached_vmb(
    worker_node2,
    namespace,
    unprivileged_client,
    nmstate_linux_nad,
):
    name = "vmb"
    networks = OrderedDict()
    networks[nmstate_linux_nad.name] = nmstate_linux_nad.name
    network_data_data = {
        "ethernets": {
            "eth1": {"addresses": [str(random_ipv4_address(net_seed=0, host_address=2))]},
        }
    }

    cloud_init_data = compose_cloud_init_data_dict(
        network_data=network_data_data,
    )

    with VirtualMachineForTests(
        namespace=namespace.name,
        name=name,
        body=fedora_vm_body(name=name),
        networks=networks,
        interfaces=networks.keys(),
        node_selector=get_node_selector_dict(node_selector=worker_node2.hostname),
        cloud_init_data=cloud_init_data,
        client=unprivileged_client,
    ) as vm:
        vm.start(wait=True)
        yield vm


@pytest.fixture(scope="class")
def nmstate_linux_bridge_attached_running_vma(nmstate_linux_bridge_attached_vma):
    nmstate_linux_bridge_attached_vma.wait_for_agent_connected()
    return nmstate_linux_bridge_attached_vma


@pytest.fixture(scope="class")
def nmstate_linux_bridge_attached_running_vmb(nmstate_linux_bridge_attached_vmb):
    nmstate_linux_bridge_attached_vmb.wait_for_agent_connected()
    return nmstate_linux_bridge_attached_vmb


@pytest.fixture(scope="class")
def vma_src_ip(nmstate_linux_nad, nmstate_linux_bridge_attached_running_vma):
    return str(
        lookup_iface_status_ip(
            vm=nmstate_linux_bridge_attached_running_vma, iface_name=nmstate_linux_nad.name, ip_family=4
        )
    )


@pytest.fixture(scope="class")
def vmb_dst_ip(nmstate_linux_nad, nmstate_linux_bridge_attached_running_vmb):
    return lookup_iface_status_ip(
        vm=nmstate_linux_bridge_attached_running_vmb,
        iface_name=nmstate_linux_nad.name,
        ip_family=4,
    )


@pytest.fixture(scope="class")
def vmb_pinged(vmb_dst_ip, nmstate_linux_bridge_attached_running_vma):
    assert_ping_successful(
        src_vm=nmstate_linux_bridge_attached_running_vma,
        dst_ip=vmb_dst_ip,
    )


@pytest.fixture(scope="class")
def ssh_in_vm_background(
    nmstate_linux_nad,
    nmstate_linux_bridge_attached_running_vma,
    nmstate_linux_bridge_attached_running_vmb,
):
    run_ssh_in_background(
        nad=nmstate_linux_nad,
        src_vm=nmstate_linux_bridge_attached_running_vma,
        dst_vm=nmstate_linux_bridge_attached_running_vmb,
        dst_vm_user=nmstate_linux_bridge_attached_running_vmb.username,
        dst_vm_password=nmstate_linux_bridge_attached_running_vmb.password,
    )


@pytest.fixture(scope="class")
def restarted_nmstate_handler(admin_client, nmstate_ds, nmstate_namespace):
    restart_nmstate_handler(
        admin_client=admin_client,
        nmstate_ds=nmstate_ds,
        nmstate_namespace=nmstate_namespace,
    )


@pytest.fixture()
def nncp_ready(nmstate_linux_bridge_device_worker_1, nmstate_linux_bridge_device_worker_2):
    yield
    for nncp in (
        nmstate_linux_bridge_device_worker_1,
        nmstate_linux_bridge_device_worker_2,
    ):
        assert_nncp_successfully_configured(nncp=nncp)


@pytest.fixture()
def modified_nncp(
    hosts_common_available_ports,
    worker_node1,
    worker_node2,
    nmstate_linux_bridge_device_worker_1,
    nmstate_linux_bridge_device_worker_2,
):
    nncps = [nmstate_linux_bridge_device_worker_1, nmstate_linux_bridge_device_worker_2]
    for nncp, worker_node in zip(nncps, [worker_node1, worker_node2]):
        interfaces = nncp.desired_state["interfaces"]
        interfaces[0]["bridge"]["port"][0]["name"] = hosts_common_available_ports[
            -2
        ]  # NNCP was created with hosts_common_available_ports[-1]
        ResourceEditor(
            patches={
                nncp: {
                    "spec": {"desiredState": {"interfaces": interfaces}},
                },
            }
        ).update()
        nncp.wait_for_status_success()


@pytest.mark.s390x
class TestConnectivityAfterNmstateChanged:
    @pytest.mark.post_upgrade
    @pytest.mark.ipv4
    def test_nmstate_restart_and_check_connectivity(
        self,
        nncp_ready,
        admin_client,
        nmstate_ds,
        nmstate_linux_bridge_attached_vma,
        nmstate_linux_bridge_attached_vmb,
        nmstate_linux_bridge_attached_running_vma,
        nmstate_linux_bridge_attached_running_vmb,
        nmstate_namespace,
        vmb_dst_ip,
        vmb_pinged,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-8721 # <skip-jira-utils-check>
        Polarion: CNV-5780

        Running 5 nmstate restarts since we saw some failures after few restarts.
        """
        for idx in range(5):
            restart_nmstate_handler(
                admin_client=admin_client,
                nmstate_namespace=nmstate_namespace,
                nmstate_ds=nmstate_ds,
            )
            LOGGER.info(
                f"Check connectivity from {nmstate_linux_bridge_attached_running_vma.name} "
                f"to {nmstate_linux_bridge_attached_running_vmb.name} "
                f"IP {vmb_dst_ip}. NMstate restart number: {idx + 1}"
            )

            assert_ping_successful(
                src_vm=nmstate_linux_bridge_attached_running_vma,
                dst_ip=vmb_dst_ip,
                count="60",
            )

    @pytest.mark.ipv4
    def test_ssh_alive_after_restart_nmstate_handler(
        self,
        nncp_ready,
        vma_src_ip,
        nmstate_linux_bridge_attached_vma,
        nmstate_linux_bridge_attached_vmb,
        nmstate_linux_bridge_attached_running_vma,
        nmstate_linux_bridge_attached_running_vmb,
        ssh_in_vm_background,
        restarted_nmstate_handler,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-8721 # <skip-jira-utils-check>
        Polarion: CNV-7746
        """
        assert_ssh_alive(ssh_vm=nmstate_linux_bridge_attached_running_vmb, src_ip=vma_src_ip)

    @pytest.mark.gating
    @pytest.mark.ipv4
    # Not marked as `conformance`; requires NMState
    def test_connectivity_after_nncp_change(
        self,
        nmstate_linux_bridge_attached_vma,
        nmstate_linux_bridge_attached_vmb,
        nmstate_linux_bridge_attached_running_vma,
        nmstate_linux_bridge_attached_running_vmb,
        vmb_dst_ip,
        vmb_pinged,
        modified_nncp,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-1548 # <skip-jira-utils-check>
        Polarion: CNV-5839

        This test verifies that connectivity wasn't broken due to change of node network configuration.
        """
        # We expect some packets lost due to change of node network configuration.
        try:
            for sample in TimeoutSampler(
                wait_timeout=TIMEOUT_1MIN,
                sleep=TIMEOUT_5SEC,
                func=is_destination_pingable_from_vm,
                src_vm=nmstate_linux_bridge_attached_running_vma,
                dst_ip=vmb_dst_ip,
                count=10,
            ):
                if sample:
                    return
        except TimeoutError:
            LOGGER.error(f"Ping from {nmstate_linux_bridge_attached_running_vma.name} to {vmb_dst_ip} failed.")
            raise
