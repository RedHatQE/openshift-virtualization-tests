"""
OVS-DPDK jumbo frame connectivity tests.

Preconditions:
    - Cluster hardware MTU supports jumbo frames
    - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device
    - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device

Markers:
    - ovs_dpdk
    - special_infra
    - hugepages
    - jumbo_frame
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from libs.net.ip import TCP_HEADER_SIZE, TCP_TIMESTAMPS_MSS_REDUCTION, ip_header_size
from libs.net.traffic_generator import client_server_active_connection, is_tcp_connection
from libs.net.vmspec import lookup_iface_status_ip
from tests.network.libs.connectivity import guest_negotiated_tcp_mss
from tests.network.ovs_dpdk.libovsdpdk import OVS_DPDK_INTERFACE_NAME

if TYPE_CHECKING:
    from libs.vm.vm import BaseVirtualMachine

pytestmark = [
    pytest.mark.ovs_dpdk,
    pytest.mark.special_infra,
    pytest.mark.hugepages,
    pytest.mark.jumbo_frame,
]


@pytest.mark.parametrize(
    "ip_family",
    [
        pytest.param(4, marks=pytest.mark.ipv4, id="ipv4"),
        pytest.param(6, marks=pytest.mark.ipv6, id="ipv6"),
    ],
)
def test_connectivity_no_fragmentation(
    ip_family: int,
    cluster_hardware_mtu: int,
    under_test_ref_running_vms: tuple[BaseVirtualMachine, BaseVirtualMachine],
):
    """
    Test that jumbo-frame traffic from the under-test VM to the reference VM succeeds without
    fragmentation.

    Jumbo TCP on the OVS-DPDK interface uses maximum segment size from cluster hardware MTU,
    and the maximum segment size used on the connection is that same jumbo size.
    The supported guest image consistently sends TCP with do-not-fragment set, so a successful
    jumbo TCP session between the under-test VM and the reference VM over the OVS-DPDK network
    is sufficient to confirm jumbo connectivity without a separate fragmentation test.

    STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-network/ovs-dpdk-tp-stp.md

    Parametrize:
        - ip_family:
            - ipv4 [Markers: ipv4]
            - ipv6 [Markers: ipv6]

    Preconditions:
        - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device

    Steps:
        1. Establish TCP connection from the under-test VM to the reference VM on the
           OVS-DPDK network device with jumbo maximum segment size

    Expected:
        - Negotiated maximum segment size is not reduced below the jumbo value
        - TCP connection between the VMs is successful
    """
    client_vm, server_vm = under_test_ref_running_vms
    ref_ip = lookup_iface_status_ip(vm=server_vm, iface_name=OVS_DPDK_INTERFACE_NAME, ip_family=ip_family)
    jumbo_mss = cluster_hardware_mtu - ip_header_size(ip=ref_ip) - TCP_HEADER_SIZE
    minimum_negotiated_mss = jumbo_mss - TCP_TIMESTAMPS_MSS_REDUCTION
    with client_server_active_connection(
        client_vm=client_vm,
        server_vm=server_vm,
        spec_logical_network=OVS_DPDK_INTERFACE_NAME,
        ip_family=ip_family,
        maximum_segment_size=jumbo_mss,
    ) as (tcp_client, tcp_server):
        negotiated_mss = guest_negotiated_tcp_mss(tcp_client=tcp_client)
        assert negotiated_mss >= minimum_negotiated_mss, (
            f"Negotiated TCP MSS {negotiated_mss} on {client_vm.name} is below minimum jumbo MSS "
            f"{minimum_negotiated_mss} to {server_vm.name} for IPv{ip_family}\n"
            f"iperf3 client log:\n{tcp_client.read_client_log()}"
        )
        assert is_tcp_connection(server=tcp_server, client=tcp_client), (
            f"Jumbo TCP connectivity from {client_vm.name} to {server_vm.name} failed for IPv{ip_family}\n"
            f"iperf3 client log:\n{tcp_client.read_client_log()}"
        )
