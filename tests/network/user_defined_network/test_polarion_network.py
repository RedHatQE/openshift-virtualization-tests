"""
Network tests migrated from Polarion.

Jira: https://redhat.atlassian.net/browse/CNV-100210  # <skip-jira-utils-check>
"""

import pytest


class TestPrimaryUdnEgressAfterMigration:
    """
    Tests for egress traffic of a VM on a primary user-defined network (UDN) after live migration.

    Preconditions:
        - Namespace with the `k8s.ovn.org/primary-user-defined-network` label (empty value)
        - Namespace-scoped primary UDN in that namespace: Layer2 topology, persistent IPAM lifecycle, an
          IPv4 and an IPv6 subnet (e.g. 203.203.0.0/16 and 2010:100:200::0/60)
        - Running under-test VM with its primary interface attached to the primary UDN
    """

    __test__ = False

    @pytest.mark.manual
    def test_udn_ipv4_egress_after_migration(self):
        """
        Test that IPv4 egress from a VM on a primary UDN keeps working after live migration. [TS-CNV-100210-001]

        Priority: P2 — Polarion sets no importance
        Jira: https://redhat.atlassian.net/browse/CNV-45524  # <skip-jira-utils-check>
        Source: Polarion CNV-12202; Preconditions, Steps and Expected corrected in team review (triage
            finding, for the team to confirm). Since OpenShift 4.21 a primary UDN has one network-wide
            gateway, so the guest's IPv4 gateway MAC address is the same before and after a live migration
            and is not compared. Whether traffic leaves through the node the VM now runs on has to be
            observed outside the guest, and this test does not assert it.

        Markers:
            - polarion("CNV-12202")
            - ipv4

        Preconditions:
            - Running under-test VM with its primary interface attached to the primary UDN
            - Ping from the under-test VM to a reachable IPv4 egress destination outside the cluster
              (e.g. 8.8.8.8) started
            - IPv4 default gateway of the guest checked before the migration (the `ip route` entry prefixed
              with `default via`)
            - Under-test VM live-migrated, and the migration completed

        Steps:
            1. Check the IPv4 default route of the guest again
            2. Check the ping to the IPv4 egress destination, started before the migration

        Expected:
            - The guest has exactly one IPv4 default gateway, and the ping still gets replies
        """

    @pytest.mark.manual
    def test_udn_ipv6_egress_after_migration(self):
        """
        Test that IPv6 egress from a VM on a primary UDN keeps working after live migration. [TS-CNV-100210-002]

        Priority: P2 — Polarion sets no importance
        Jira: https://redhat.atlassian.net/browse/CNV-45524  # <skip-jira-utils-check>
        Source: Polarion CNV-12203; Preconditions, Steps and Expected corrected in team review (triage
            finding, for the team to confirm). Since OpenShift 4.21 a primary UDN has one network-wide
            gateway, so the guest's IPv6 default gateway (a link-local address) is the same before and
            after a live migration and is not compared. The case also expects routing to be via the new
            node, and this test does not assert it.

        Markers:
            - polarion("CNV-12203")
            - ipv6

        Preconditions:
            - Dual-stack cluster with a reachable IPv6 egress destination outside it
            - Running under-test VM with its primary interface attached to the primary UDN
            - Ping from the under-test VM to the IPv6 egress destination outside the cluster started
            - IPv6 default gateway of the guest checked before the migration (the entry prefixed with
              `default via` in the guest's IPv6 routes)
            - Under-test VM live-migrated, and the migration completed

        Steps:
            1. Check the IPv6 default route of the guest again
            2. Check the ping to the IPv6 egress destination, started before the migration

        Expected:
            - The guest has exactly one IPv6 default gateway, and the ping still gets replies
        """


@pytest.mark.manual
def test_udn_delete_attempt_keeps_tcp_connection():
    """
    Test that a delete attempt on a primary UDN in use does not affect traffic between its VMs. [TS-CNV-100210-003]

    Priority: P2 — Polarion sets no importance
    Jira: https://redhat.atlassian.net/browse/CNV-45524  # <skip-jira-utils-check>
    Source: Polarion CNV-16557; Preconditions and Expected corrected in team review (triage finding, for
        the team to confirm). The delete request is accepted, not rejected, and the UDN stays, marked for
        deletion, while VMs use it. The case's manifest writes layer2.ipamLifecycle, and the API field is
        layer2.ipam.lifecycle. Two points are open for the team. The setup steps of the case's parent
        test plan are not in the export. The case's description asks that this test depend on the
        existing test that a primary UDN cannot be deleted while a VM is connected (Polarion CNV-11451),
        and this stub is written as an independent test.

    Markers:
        - polarion("CNV-16557")
        - ipv4

    Preconditions:
        - Setup steps of the Polarion case's parent test plan applied (not in the export, see Source)
        - Namespace-scoped primary UDN with Layer2 topology, the subnet 192.168.88.0/24 and a persistent
          IPAM lifecycle
        - Running server VM and running client VM, each with its primary interface attached to the
          primary UDN
        - Persistent TCP connection between the VMs over the primary UDN: iperf3 server on the server VM
          (`iperf3 -s`), iperf3 client on the client VM (`iperf3 -c` to the server VM's UDN IP address,
          with `-t 0`)
        - The TCP connection verified live and active: both sides report traffic
        - Delete of the UDN requested: the request is accepted and the UDN stays, marked for deletion,
          while the VMs use it

    Steps:
        1. Check that the TCP connection is persistent

    Expected:
        - The iperf3 client and the iperf3 server both keep reporting transferred data on the TCP
          connection established before the delete attempt
    """


test_udn_delete_attempt_keeps_tcp_connection.__test__ = False
