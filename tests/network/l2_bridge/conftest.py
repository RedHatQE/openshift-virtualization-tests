import shlex
from collections.abc import Generator

import pytest
from kubernetes.dynamic import DynamicClient
from pyhelper_utils.shell import run_ssh_commands

from libs.net import nodenetworkconfigurationpolicy as libnncp
from libs.net.ip import random_ipv4_address
from libs.net.netattachdef import CNIPluginBridgeConfig, NetConfig, NetworkAttachmentDefinition
from tests.network.l2_bridge.libl2bridge import DHCP_INTERFACE_NAME, bridge_attached_vm
from tests.network.libs.dhcpd import (
    DHCP_IP_RANGE_END,
    DHCP_IP_RANGE_START,
    DHCP_IP_SUBNET,
    DHCP_SERVER_CONF_FILE,
    DHCP_SERVICE_RESTART,
    UNIQUE_CLIENT_ID,
    verify_dhcpd_activated,
)
from utilities.constants.networking import LINUX_BRIDGE
from utilities.data_utils import name_prefix
from utilities.exceptions import ResourceValueError
from utilities.infra import get_node_selector_dict
from utilities.network import (
    get_vmi_mac_address_by_iface_name,
    network_device,
    network_nad,
)
from utilities.virt import VirtualMachineForTests, start_vm_and_wait_for_ssh_connectivity

#: Test setup example (third octet is random)
#       .........                                                                                    ..........
#       |       |---eth1:172.16.0.1                                                172.16.0.2:eth1---|        |
#       | VM-A  |---eth2:172.16.2.1    : multicast(ICMP), custom eth type test:    172.16.2.2:eth2---|  VM-B  |
#       |       |---eth3:172.16.3.1    : DHCP test :                               172.16.3.2:eth3---|        |
#       |.......|---eth4:172.16.4.1    : mpls test :                               172.16.4.2:eth4---|........|


VMA_MPLS_LOOPBACK_IP = str(random_ipv4_address(net_seed=5, host_address=1, subnet_length=32))
VMA_MPLS_ROUTE_TAG = 100
VMB_MPLS_LOOPBACK_IP = str(random_ipv4_address(net_seed=6, host_address=1, subnet_length=32))
VMB_MPLS_ROUTE_TAG = 200


@pytest.fixture(scope="class")
def l2_bridge_device_name(index_number):
    yield f"br{next(index_number)}test"


@pytest.fixture(scope="class")
def l2_bridge_device_worker_1(
    nmstate_dependent_placeholder,
    admin_client,
    hosts_common_available_ports,
    worker_node1,
    l2_bridge_device_name,
):
    with network_device(
        interface_type=LINUX_BRIDGE,
        nncp_name=f"l2-bridge-{name_prefix(worker_node1.name)}",
        interface_name=l2_bridge_device_name,
        node_selector=get_node_selector_dict(node_selector=worker_node1.hostname),
        ports=[hosts_common_available_ports[-1]],
        client=admin_client,
    ) as br:
        yield br


@pytest.fixture(scope="class")
def l2_bridge_device_worker_2(
    nmstate_dependent_placeholder,
    admin_client,
    hosts_common_available_ports,
    worker_node2,
    l2_bridge_device_name,
):
    with network_device(
        interface_type=LINUX_BRIDGE,
        nncp_name=f"l2-bridge-{name_prefix(worker_node2.name)}",
        interface_name=l2_bridge_device_name,
        node_selector=get_node_selector_dict(node_selector=worker_node2.hostname),
        ports=[hosts_common_available_ports[-1]],
        client=admin_client,
    ) as br:
        yield br


@pytest.fixture(scope="class")
def dhcp_nad(
    admin_client,
    namespace,
    l2_bridge_device_worker_1,
    l2_bridge_device_worker_2,
    cluster_vlan_ids,
    l2_bridge_device_name,
):
    vlan_tag = next(cluster_vlan_ids)
    with network_nad(
        namespace=namespace,
        nad_type=LINUX_BRIDGE,
        nad_name=f"{l2_bridge_device_name}-dhcp-broadcast-nad-vlan-{vlan_tag}",
        interface_name=l2_bridge_device_name,
        vlan=vlan_tag,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="class")
def custom_eth_type_llpd_nad(
    admin_client,
    namespace,
    l2_bridge_device_worker_1,
    l2_bridge_device_worker_2,
    l2_bridge_device_name,
):
    with network_nad(
        namespace=namespace,
        nad_type=LINUX_BRIDGE,
        nad_name=f"{l2_bridge_device_name}-custom-eth-type-icmp-nad",
        interface_name=l2_bridge_device_name,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="class")
def mpls_nad(
    admin_client,
    namespace,
    l2_bridge_device_worker_1,
    l2_bridge_device_worker_2,
    l2_bridge_device_name,
):
    with network_nad(
        namespace=namespace,
        nad_type=LINUX_BRIDGE,
        nad_name=f"{l2_bridge_device_name}-mpls-nad",
        interface_name=l2_bridge_device_name,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="class")
def dot1q_nad(
    admin_client,
    namespace,
    l2_bridge_device_worker_1,
    l2_bridge_device_worker_2,
    l2_bridge_device_name,
):
    with network_nad(
        namespace=namespace,
        nad_type=LINUX_BRIDGE,
        nad_name=f"{l2_bridge_device_name}-dot1q-nad",
        interface_name=l2_bridge_device_name,
        client=admin_client,
    ) as nad:
        yield nad


@pytest.fixture(scope="class")
def l2_bridge_all_nads(dhcp_nad, custom_eth_type_llpd_nad, mpls_nad, dot1q_nad):
    return [custom_eth_type_llpd_nad.name, mpls_nad.name, dhcp_nad.name, dot1q_nad.name]


@pytest.fixture(scope="class")
def l2_bridge_running_vm_a(
    namespace, worker_node1, l2_bridge_all_nads, dhcp_nad, unprivileged_client, l2_bridge_running_vm_b
):
    dhcpd_data = DHCP_SERVER_CONF_FILE.format(
        DHCP_IP_SUBNET=DHCP_IP_SUBNET,
        DHCP_IP_RANGE_START=DHCP_IP_RANGE_START,
        DHCP_IP_RANGE_END=DHCP_IP_RANGE_END,
        CLIENT_MAC_ADDRESS=get_vmi_mac_address_by_iface_name(vmi=l2_bridge_running_vm_b.vmi, iface_name=dhcp_nad.name),
        UNIQUE_CLIENT_ID=UNIQUE_CLIENT_ID,
    )
    cloud_init_extra_user_data = {
        "runcmd": [
            dhcpd_data,
            "sysctl net.ipv4.icmp_echo_ignore_broadcasts=0",  # Enable multicast support
        ]
    }

    interface_ip_addresses = [
        random_ipv4_address(net_seed=0, host_address=1).ip,
        random_ipv4_address(net_seed=2, host_address=1).ip,
        random_ipv4_address(net_seed=3, host_address=1).ip,
        random_ipv4_address(net_seed=4, host_address=1).ip,
    ]
    with bridge_attached_vm(
        name="vm-fedora-1",
        namespace=namespace.name,
        interfaces=l2_bridge_all_nads,
        ip_addresses=interface_ip_addresses,
        cloud_init_extra_user_data=cloud_init_extra_user_data,
        mpls_local_tag=VMA_MPLS_ROUTE_TAG,
        mpls_local_ip=VMA_MPLS_LOOPBACK_IP,
        mpls_dest_ip=VMB_MPLS_LOOPBACK_IP,
        mpls_dest_tag=VMB_MPLS_ROUTE_TAG,
        mpls_route_next_hop=random_ipv4_address(net_seed=4, host_address=2).ip,
        client=unprivileged_client,
        node_selector=get_node_selector_dict(node_selector=worker_node1.hostname),
        dhcp_interface_config={"addresses": [f"{interface_ip_addresses[2]}/24"]},
    ) as vm:
        # Guest interfaces are numbered by spec interface order: eth1..eth4 follow l2_bridge_all_nads,
        # matching the cloud-init network data keys built by bridge_attached_vm.
        start_vm_and_wait_for_ssh_connectivity(
            vm=vm,
            ip_addresses_by_spec_net_name={
                l2_bridge_all_nads[0]: [str(interface_ip_addresses[0])],
                l2_bridge_all_nads[1]: [str(interface_ip_addresses[1])],
                dhcp_nad.name: [str(interface_ip_addresses[2])],
                l2_bridge_all_nads[3]: [str(interface_ip_addresses[3])],
            },
        )
        yield vm


@pytest.fixture(scope="class")
def l2_bridge_running_vm_b(namespace, worker_node2, l2_bridge_all_nads, unprivileged_client):
    interface_ip_addresses = [
        random_ipv4_address(net_seed=0, host_address=2).ip,
        random_ipv4_address(net_seed=2, host_address=2).ip,
        random_ipv4_address(net_seed=3, host_address=2).ip,
        random_ipv4_address(net_seed=4, host_address=2).ip,
    ]
    with bridge_attached_vm(
        name="vm-fedora-2",
        namespace=namespace.name,
        interfaces=l2_bridge_all_nads,
        ip_addresses=interface_ip_addresses,
        mpls_local_tag=VMB_MPLS_ROUTE_TAG,
        mpls_local_ip=VMB_MPLS_LOOPBACK_IP,
        mpls_dest_ip=VMA_MPLS_LOOPBACK_IP,
        mpls_dest_tag=VMA_MPLS_ROUTE_TAG,
        mpls_route_next_hop=random_ipv4_address(net_seed=4, host_address=1).ip,
        client=unprivileged_client,
        node_selector=get_node_selector_dict(node_selector=worker_node2.hostname),
        dhcp_interface_config={"dhcp4": False},
    ) as vm:
        # Guest interfaces are numbered by spec interface order: eth1..eth4 follow l2_bridge_all_nads,
        # matching the cloud-init network data keys built by bridge_attached_vm. The eth3 (DHCP)
        # interface is configured without addresses, so no address is expected on it.
        start_vm_and_wait_for_ssh_connectivity(
            vm=vm,
            ip_addresses_by_spec_net_name={
                l2_bridge_all_nads[0]: [str(interface_ip_addresses[0])],
                l2_bridge_all_nads[1]: [str(interface_ip_addresses[1])],
                l2_bridge_all_nads[2]: [],
                l2_bridge_all_nads[3]: [str(interface_ip_addresses[3])],
            },
        )
        yield vm


@pytest.fixture(scope="class")
def eth3_connection_profile(l2_bridge_running_vm_b: VirtualMachineForTests) -> None:
    """
    Ensure an eth3 NetworkManager connection profile exists on VM-B.

    The current Fedora guest image cloud-init renders a `dhcp4: false` interface
    as a NetworkManager keyfile with no IP configuration, which NetworkManager
    never activates (the device GENERAL.CON-UUID stays empty), so the profile
    must be added explicitly.
    """
    rc, out, _ = l2_bridge_running_vm_b.ssh_exec.run_command(
        command=shlex.split(f"nmcli -g connection.uuid connection show {DHCP_INTERFACE_NAME}"),
    )
    if rc or not out.strip():
        run_ssh_commands(
            host=l2_bridge_running_vm_b.ssh_exec,
            commands=[
                shlex.split(
                    f"sudo nmcli connection add type ethernet ifname {DHCP_INTERFACE_NAME} "
                    f"con-name {DHCP_INTERFACE_NAME} ipv4.method disabled ipv6.method disabled"
                ),
            ],
        )


@pytest.fixture(scope="class")
def eth3_nmcli_connection_uuid(l2_bridge_running_vm_b: VirtualMachineForTests, eth3_connection_profile: None) -> str:
    _, out, _ = l2_bridge_running_vm_b.ssh_exec.run_command(
        command=shlex.split(f"nmcli -g connection.uuid connection show {DHCP_INTERFACE_NAME}"),
    )
    if not out.strip():
        raise ResourceValueError(
            f"{l2_bridge_running_vm_b.name}: no NetworkManager connection profile exists for {DHCP_INTERFACE_NAME}"
        )
    return out.strip()


@pytest.fixture(scope="class")
def configured_l2_bridge_vm_a(l2_bridge_running_vm_a):
    run_ssh_commands(
        host=l2_bridge_running_vm_a.ssh_exec,
        commands=[
            shlex.split(
                "sudo bash -c "
                + shlex.quote(f"cat > /etc/sysconfig/dhcpd <<'EOF'\nDHCPDARGS=\"{DHCP_INTERFACE_NAME}\"\nEOF")
            ),
            shlex.split(DHCP_SERVICE_RESTART),
        ],
    )
    verify_dhcpd_activated(vm=l2_bridge_running_vm_a)
    return l2_bridge_running_vm_a


@pytest.fixture()
def started_vmb_dhcp_client(l2_bridge_running_vm_b, eth3_nmcli_connection_uuid):
    nmcli_cmd = "sudo nmcli connection"
    # Use a unique DHCP client identifier to ensure only our test server responds

    # Start dhcp client with unique client identifier
    run_ssh_commands(
        host=l2_bridge_running_vm_b.ssh_exec,
        commands=[
            shlex.split(f"{nmcli_cmd} modify '{eth3_nmcli_connection_uuid}' ipv4.method auto"),
            shlex.split(f"{nmcli_cmd} modify '{eth3_nmcli_connection_uuid}' ipv4.dhcp-client-id '{UNIQUE_CLIENT_ID}'"),
            shlex.split(f"{nmcli_cmd} up '{eth3_nmcli_connection_uuid}'"),
            shlex.split("sudo systemctl restart qemu-guest-agent.service"),
        ],
    )


@pytest.fixture(scope="class")
def bridge_nad(
    admin_client: DynamicClient,
    namespace,
    bridge_nncp: libnncp.NodeNetworkConfigurationPolicy,
) -> Generator[NetworkAttachmentDefinition]:
    config = NetConfig(
        name="test-bridge-network",
        plugins=[CNIPluginBridgeConfig(bridge=bridge_nncp.desired_state_spec.interfaces[0].name)],  # type: ignore
    )
    with NetworkAttachmentDefinition(
        name="test-bridge-network",
        namespace=namespace.name,
        config=config,
        client=admin_client,
    ) as nad:
        yield nad
