from ipaddress import ip_interface

import pytest
from netaddr import IPNetwork
from timeout_sampler import TimeoutSampler

from libs.net.vmspec import lookup_iface_status_ip
from tests.network.l2_bridge.libl2bridge import VMB_MPLS_LOOPBACK_IP
from tests.network.libs.connectivity import assert_console_ping_successful, wait_for_console_ping_successful
from tests.network.libs.dhcpd import DHCP_IP_RANGE_START
from tests.network.libs.guest import vm_console_shell_output
from utilities.constants.timeouts import TIMEOUT_2MIN

CUSTOM_ETH_PROTOCOL = "0x88B6"  # rfc5342 Local Experimental Ethertype. Used to test custom eth type


@pytest.mark.ipv4
@pytest.mark.s390x
class TestL2Bridge:
    """
    Test L2 connectivity via Linux bridge CNI plugin.
    The main goal is to make sure that different kinds of L2 traffic can pass
    transparently via Linux Bridge.
    """

    def test_mpls_connectivity_l2_bridge(
        self,
        configured_l2_bridge_vm_a,
        l2_bridge_running_vm_a,
        l2_bridge_running_vm_b,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-1548 # <skip-jira-utils-check>
        Polarion: CNV-2285

        Test VM to VM connectivity via mpls
        """
        wait_for_console_ping_successful(
            src_vm=l2_bridge_running_vm_a,
            dst_ip=str(ip_interface(VMB_MPLS_LOOPBACK_IP).ip),
        )

    @pytest.mark.vlan
    def test_dhcp_broadcast(
        self,
        dhcp_nad,
        l2_bridge_running_vm_b,
        configured_l2_bridge_vm_a,
        started_vmb_dhcp_client,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-1548 # <skip-jira-utils-check>
        Polarion: CNV-2282

        Test broadcast traffic via L2 bridge. VM_A has dhcp server installed. VM_B dhcp client.
        """
        current_ip = TimeoutSampler(
            wait_timeout=TIMEOUT_2MIN,
            sleep=2,
            func=lookup_iface_status_ip,
            vm=l2_bridge_running_vm_b,
            iface_name=dhcp_nad.name,
            ip_family=4,
        )
        for address in current_ip:
            if str(address) in IPNetwork(f"{DHCP_IP_RANGE_START}/24"):
                return True

    def test_custom_eth_type(
        self,
        configured_l2_bridge_vm_a,
        l2_bridge_running_vm_b,
        custom_eth_type_llpd_nad,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-1548 # <skip-jira-utils-check>
        Polarion: CNV-2284

        Test custom type field in ethernet header.
        """
        num_of_packets = 10
        dst_ip = lookup_iface_status_ip(
            vm=l2_bridge_running_vm_b, iface_name=custom_eth_type_llpd_nad.name, ip_family=4
        )
        out = vm_console_shell_output(
            vm=configured_l2_bridge_vm_a,
            command=f"nping -e eth2 --ether-type {CUSTOM_ETH_PROTOCOL} {dst_ip} -c {num_of_packets}",
            return_code_validation=False,
        )
        assert f"Successful connections: {num_of_packets}" in out

    def test_icmp_multicast(
        self,
        configured_l2_bridge_vm_a,
        l2_bridge_running_vm_b,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-1548 # <skip-jira-utils-check>
        Polarion: CNV-2674

        Test multicast traffic(ICMP) via L2 bridge
        """
        assert_console_ping_successful(src_vm=l2_bridge_running_vm_b, dst_ip="224.0.0.1")
