"""
Tests for virtual machines connected to a primary user-defined network (UDN).

Preconditions:
    - UDN namespace (with UDN label).
    - Primary UDN resource with an IP range defined.
"""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING

import pytest
from ocp_resources.utils.constants import TIMEOUT_1MINUTE

from libs.net.traffic_generator import IPERF_SERVER_PORT, PodTcpClient, TcpServer, is_tcp_connection
from libs.net.vmspec import lookup_iface_status_ip, lookup_primary_network
from tests.network.libs.connectivity import poll_tcp_connectivity
from tests.network.user_defined_network.libudn import ALLOWED_POD_CONTAINER_NAME, lookup_default_pod_ip
from utilities.constants.networking import PUBLIC_DNS_SERVER_IP
from utilities.constants.pytest import QUARANTINED
from utilities.constants.timeouts import TIMEOUT_1MIN
from utilities.virt import migrate_vm_and_verify

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.service import Service
    from ocp_resources.user_defined_network import Layer2UserDefinedNetwork

    from libs.net.traffic_generator import VMTcpClient
    from libs.vm.vm import BaseVirtualMachine


@pytest.mark.ipv4
@pytest.mark.single_nic
class TestPrimaryUdnClusterIpService:
    """
    Tests for reaching a VM on a primary user-defined network (UDN) through a ClusterIP service.

    Preconditions:
        - Running server VM attached to the primary UDN network.
        - Running client VM attached to the same primary UDN network.
    """

    def test_tcp_connectivity_via_cluster_ip_service_on_primary_udn(
        self,
        vma_udn: BaseVirtualMachine,
        vmb_udn: BaseVirtualMachine,
        clusterip_service_for_vmb_udn: Service,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-11462

        Test that a VM's primary UDN interface is reachable through a ClusterIP service.

        No STP exists for this scenario.

        Preconditions:
            - Running server VM attached to the primary UDN network.
            - ClusterIP service targeting the server VM primary UDN interface.
            - Running client VM attached to the same primary UDN network.

        Steps:
            1. Start a TCP server on the server VM.
            2. Establish a TCP connection from the client VM to the ClusterIP service address.

        Expected:
            - The TCP connection to the server VM through the ClusterIP service succeeds.
        """
        server_ip = str(
            lookup_iface_status_ip(vm=vmb_udn, iface_name=lookup_primary_network(vm=vmb_udn).name, ip_family=4)
        )
        poll_tcp_connectivity(
            client_vm=vma_udn,
            server_vm=vmb_udn,
            server_ip=server_ip,
            client_target_ip=clusterip_service_for_vmb_udn.instance.spec.clusterIP,
        )


@pytest.mark.ipv4
@pytest.mark.s390x
@pytest.mark.single_nic
class TestPrimaryUdn:
    """
    Tests for a VM connected to a primary user-defined network (UDN).

    Preconditions:
        - Running under-test VM attached to the primary UDN network.
    """

    def test_ip_address_in_running_vm_matches_udn_subnet(self, namespaced_layer2_user_defined_network, vma_udn):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-11624
        """
        ip = str(lookup_iface_status_ip(vm=vma_udn, iface_name=lookup_primary_network(vm=vma_udn).name, ip_family=4))
        (subnet,) = namespaced_layer2_user_defined_network.subnets
        assert ipaddress.ip_address(ip) in ipaddress.ip_network(subnet), (
            f"The VM's primary network IP address ({ip}) is not in the UDN defined subnet ({subnet})"
        )

    def test_ip_address_is_preserved_after_live_migration(
        self, admin_client: DynamicClient, vma_udn: BaseVirtualMachine
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-11674
        """
        ip_before_migration = str(
            lookup_iface_status_ip(vm=vma_udn, iface_name=lookup_primary_network(vm=vma_udn).name, ip_family=4)
        )
        assert ip_before_migration
        migrate_vm_and_verify(vm=vma_udn, client=admin_client)
        ip_after_migration = str(
            lookup_iface_status_ip(vm=vma_udn, iface_name=lookup_primary_network(vm=vma_udn).name, ip_family=4)
        )
        assert ip_before_migration == ip_after_migration, (
            f"The IP address {ip_before_migration} was not preserved during live migration. "
            f"IP after migration: {ip_after_migration}."
        )

    def test_vm_egress_connectivity(self, vmb_udn):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-11434
        """
        assert str(lookup_iface_status_ip(vm=vmb_udn, iface_name=lookup_primary_network(vm=vmb_udn).name, ip_family=4))
        vmb_udn.console(commands=[f"ping -c 3 {PUBLIC_DNS_SERVER_IP}"], timeout=TIMEOUT_1MINUTE)

    def test_basic_connectivity_between_udn_vms(self, vma_udn, vmb_udn):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-11418
        """
        target_vm_ip = str(
            lookup_iface_status_ip(vm=vmb_udn, iface_name=lookup_primary_network(vm=vmb_udn).name, ip_family=4)
        )
        vma_udn.console(commands=[f"ping -c 3 {target_vm_ip}"], timeout=TIMEOUT_1MIN)

    @pytest.mark.gating
    def test_connectivity_is_preserved_during_client_live_migration(
        self, admin_client: DynamicClient, server: TcpServer, client: VMTcpClient
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-11427
        """
        migrate_vm_and_verify(vm=client.vm, client=admin_client)
        assert is_tcp_connection(server=server, client=client)

    @pytest.mark.xfail(
        reason=f"{QUARANTINED}: Failed migration of vm in UDN: CNV-72782",
        run=False,
    )
    def test_connectivity_is_preserved_during_server_live_migration(
        self, admin_client: DynamicClient, server: TcpServer, client: VMTcpClient
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-12177
        """
        migrate_vm_and_verify(vm=server.vm, client=admin_client)
        assert is_tcp_connection(server=server, client=client)

    @pytest.mark.manual
    def test_udn_egress_after_migration(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-12202

        Test that egress traffic from a VM on a primary UDN keeps flowing across a live migration.

        Parametrize:
            - ip_family:
                - ipv4 [Markers: ipv4]

        Preconditions:
            - Running under-test VM with its primary interface attached to a primary UDN
            - Ping from the under-test VM to a reachable egress destination outside the
              cluster, for the parametrized IP family, getting replies

        Steps:
            1. Live-migrate the under-test VM and wait for the migration to complete
            2. Check that the ping still gets replies

        Expected:
            - The egress traffic is not broken by the live migration
        """

    test_udn_egress_after_migration.__test__ = False

    def test_vm_to_pod_connectivity_on_udn(self, vma_udn, allowed_udn_pod):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-11432

        Test that a VM reaches a pod on the same primary UDN network (east-west connectivity).

        No STP exists for this scenario.

        Preconditions:
            - Running under-test VM attached to the primary UDN network.
            - Running reference pod attached to the same primary UDN network.

        Steps:
            1. Get the reference pod IP address, allocated from the UDN subnet.
            2. Execute a ping command from the under-test VM to the reference pod IP address
               over the primary UDN interface.

        Expected:
            - Ping succeeds with 0% packet loss.
        """
        pod_ip = lookup_default_pod_ip(pod=allowed_udn_pod)
        vma_udn.console(commands=[f"ping -c 3 {pod_ip}"], timeout=TIMEOUT_1MIN)

    @pytest.mark.usefixtures("udn_network_policy")
    def test_network_policy_enforcement_on_primary_udn_interface(self, vma_udn, vmb_udn, allowed_udn_pod):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-11435

        [NEGATIVE] Test that a network policy is enforced on the VM primary UDN interface: traffic
        from an allowed source is permitted while traffic from a denied source is blocked.

        No STP exists for this scenario.

        Preconditions:
            - Running under-test VM attached to the primary UDN network.
            - Running denied VM attached to the same primary UDN network.
            - Running allowed pod attached to the same primary UDN network.
            - Network policy applied to the under-test VM primary UDN interface, allowing ingress
              only from the allowed pod.

        Steps:
            1. Initiate a TCP connection from the denied VM to the under-test VM
               primary UDN interface IP address.
            2. Initiate a TCP connection from the allowed pod to the under-test VM
               primary UDN interface IP address.

        Expected:
            - The TCP connection from the denied VM is blocked.
            - The TCP connection from the allowed pod is established.

        The blocked source is polled to absorb the asynchronous enforcement of the network policy.
        Once the deny rule is in effect the allow rule is too, so the allowed pod is checked once.
        """
        udn_vm_ip = str(
            lookup_iface_status_ip(vm=vma_udn, iface_name=lookup_primary_network(vm=vma_udn).name, ip_family=4)
        )
        poll_tcp_connectivity(client_vm=vmb_udn, server_vm=vma_udn, server_ip=udn_vm_ip, expect_connectivity=False)
        with TcpServer(vm=vma_udn, port=IPERF_SERVER_PORT, bind_ip=udn_vm_ip) as server:
            with PodTcpClient(
                pod=allowed_udn_pod,
                server_ip=udn_vm_ip,
                server_port=IPERF_SERVER_PORT,
                container=ALLOWED_POD_CONTAINER_NAME,
            ) as client:
                assert is_tcp_connection(server=server, client=client), (
                    f"Allowed pod {allowed_udn_pod.name} failed to reach {udn_vm_ip}:{IPERF_SERVER_PORT}"
                )

    @pytest.mark.order("last")
    @pytest.mark.usefixtures("vma_udn")
    def test_udn_cannot_be_deleted_while_vm_connected(
        self, namespaced_layer2_user_defined_network: Layer2UserDefinedNetwork
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-11451

        [NEGATIVE] Test that a primary UDN cannot be removed while a VM is connected to it.

        This test runs last since it issues a DELETE against the primary UDN shared by the other
        tests. If deletion protection is broken (a bug), running it earlier would remove that
        network and break the tests sharing it.

        No STP exists for this scenario.

        Preconditions:
            - Running under-test VM attached to the primary UDN network.

        Steps:
            1. Attempt to delete the primary UDN resource.

        Expected:
            - The primary UDN resource still exists (deletion is blocked while the VM is connected).
        """
        assert not namespaced_layer2_user_defined_network.delete(wait=True, timeout=20), (
            "UDN was deleted despite having a connected VM."
        )

    @pytest.mark.manual
    def test_tcp_connection_survives_udn_delete_attempt(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-45524 # <skip-jira-utils-check>
        Polarion: CNV-16557

        Test that a delete attempt on a primary UDN in use does not disrupt an active TCP
        connection between its VMs.

        The active connection and the delete attempt are produced by earlier tests in this class.
        This test only verifies that the connection survives them.

        Markers:
            - order("last")

        Preconditions:
            - Running client VM and running server VM, each with its primary interface
              attached to the primary UDN
            - Active TCP connection between the VMs over the primary UDN, established
              before the delete attempt
            - Delete attempt on the primary UDN issued while the VMs are connected
              (expected state: the UDN remains, marked for deletion, and the VMs stay connected)

        Steps:
            1. Check that the TCP connection is persistent.

        Expected:
            - The TCP connection established before the delete attempt is not broken.
        """

    test_tcp_connection_survives_udn_delete_attempt.__test__ = False
