from __future__ import annotations

import ipaddress
from ipaddress import ip_interface
from typing import TYPE_CHECKING

import pytest

from libs.net.ip import filter_link_local_addresses, have_same_ip_families
from libs.net.traffic_generator import client_server_active_connection, is_tcp_connection
from libs.net.vmspec import lookup_iface_status
from tests.network.libs.localnet import (
    GUEST_1ST_IFACE_NAME,
    LINK_STATE_UP,
    LOCALNET_OVS_BRIDGE_INTERFACE,
)
from utilities.virt import migrate_vm_and_verify

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

    from libs.net.traffic_generator import TcpServer, VMTcpClient

pytestmark = pytest.mark.vlan


@pytest.mark.s390x
@pytest.mark.usefixtures("nncp_localnet_on_secondary_node_nic")
def test_connectivity_over_migration_between_ovs_bridge_localnet_vms(
    admin_client: DynamicClient,
    subtests: pytest.Subtests,
    ovs_bridge_localnet_active_connections: list[tuple[VMTcpClient, TcpServer]],
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-24261 # <skip-jira-utils-check>
    Polarion: CNV-11905
    """
    client, _ = ovs_bridge_localnet_active_connections[0]
    migrate_vm_and_verify(vm=client.vm, client=admin_client)
    for client, server in ovs_bridge_localnet_active_connections:
        with subtests.test(msg=f"IPv{ipaddress.ip_address(client.server_ip).version}"):
            assert is_tcp_connection(server=server, client=client)


@pytest.mark.usefixtures("nncp_localnet_on_secondary_node_nic")
def test_connectivity_after_interface_state_change_in_ovs_bridge_localnet_vms(
    subtests,
    ovs_bridge_localnet_running_vms_one_with_interface_down,
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-24261 # <skip-jira-utils-check>
    Polarion: CNV-12006
    """
    (vm1_with_initial_link_down, vm2) = ovs_bridge_localnet_running_vms_one_with_interface_down
    vm1_with_initial_link_down.set_interface_state(network_name=LOCALNET_OVS_BRIDGE_INTERFACE, state=LINK_STATE_UP)

    expected_ips = [
        ip_interface(addr).ip
        for addr in vm1_with_initial_link_down.cloud_init_network_data.ethernets[GUEST_1ST_IFACE_NAME].addresses
    ]
    iface = lookup_iface_status(
        vm=vm1_with_initial_link_down,
        iface_name=LOCALNET_OVS_BRIDGE_INTERFACE,
        predicate=lambda interface: (
            "guest-agent" in interface["infoSource"]
            and interface["linkState"] == LINK_STATE_UP
            and have_same_ip_families(
                actual_ips=filter_link_local_addresses(ip_addresses=interface.get("ipAddresses", [])),
                expected_ips=expected_ips,
            )
        ),
    )

    for dst_ip in filter_link_local_addresses(ip_addresses=iface.ipAddresses):
        with subtests.test(msg=f"IPv{dst_ip.version}"):
            with client_server_active_connection(
                client_vm=vm2,
                server_vm=vm1_with_initial_link_down,
                spec_logical_network=LOCALNET_OVS_BRIDGE_INTERFACE,
                port=8888,
                ip_family=dst_ip.version,
            ) as (client, server):
                assert is_tcp_connection(server=server, client=client)


@pytest.mark.manual
def test_migration_recovery_preserves_connectivity():
    """
    Jira: https://redhat.atlassian.net/browse/CNV-89394 # <skip-jira-utils-check>
    Polarion: CNV-16814

    Test that a recovery migration after a failed migration preserves OVN localnet connectivity.

    Connectivity is verified over IPv4 only: the bug is a layer-2 issue (a stale logical switch port),
    so the IP family of the traffic does not affect what is exercised.

    The bug reproduces only with OVN-Kubernetes Interconnect (per-node zones), which is
    the default topology on supported clusters, so it is assumed rather than asserted.

    Markers:
        - ipv4

    Preconditions:
        - Running under-test VM on an OVN localnet secondary network, pinned to a target node, after a live
          migration to that node was forced to fail
        - Running reference VM on the same OVN localnet secondary network
        - The connection between the VMs over the localnet secondary network is successful

    Steps:
        1. Migrate the under-test VM to the same target node as the failed migration and wait for the
           migration to complete successfully
        2. Ping the under-test VM from the reference VM over the localnet network

    Expected:
        - The under-test VM is reachable from the reference VM over the localnet network
    """


test_migration_recovery_preserves_connectivity.__test__ = False
