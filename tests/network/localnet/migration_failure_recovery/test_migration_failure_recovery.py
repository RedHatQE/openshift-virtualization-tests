"""
OVN localnet connectivity after a live migration that recovers from a failed one.

Jira: https://redhat.atlassian.net/browse/CNV-99180 # <skip-jira-utils-check>
"""

import pytest


@pytest.mark.manual
def test_migration_recovery_preserves_connectivity():
    """
    Jira: https://redhat.atlassian.net/browse/CNV-24261 # <skip-jira-utils-check>
    Polarion: CNV-16814

    Test that a recovery migration after a failed migration preserves OVN localnet connectivity.

    Connectivity is verified over IPv4 only: the bug is a layer-2 issue (a stale logical switch port),
    so the IP family of the traffic does not affect what is exercised.

    Markers:
        - ipv4

    Preconditions:
        - Under-test VM on an OVN localnet secondary network, pinned to a target node, after a live
          migration to that node was forced to fail: the target virt-launcher pod was deleted once the
          migration reached TargetReady, and that migration ended as Failed
        - Connectivity reference VM on the same OVN localnet secondary network
        - Verified connectivity between the VMs over the localnet secondary network

    Steps:
        1. Migrate the under-test VM to the same target node as the failed migration and wait for the
           migration to complete successfully
        2. Ping the under-test VM from the reference VM over the localnet network (IPv4)

    Expected:
        - The under-test VM is reachable from the reference VM after the recovery migration
    """


test_migration_recovery_preserves_connectivity.__test__ = False
