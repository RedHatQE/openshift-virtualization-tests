"""
Network tests migrated from Polarion.

Jira: https://redhat.atlassian.net/browse/CNV-100210  # <skip-jira-utils-check>
"""

import pytest


@pytest.mark.manual
def test_migration_recovery_preserves_connectivity():
    """
    Test that a recovery migration after a failed migration preserves OVN localnet connectivity. [TS-CNV-100210-004]

    Priority: P2 — Polarion sets no importance
    Jira: https://redhat.atlassian.net/browse/CNV-24261  # <skip-jira-utils-check>
    Source: Polarion CNV-16814 lists no preconditions, steps or expected result; the Preconditions, Steps
        and Expected below are proposed from the case's description. The Preconditions are corrected in
        team review (triage finding, for the team to confirm) to say how the first migration is made to
        fail, the way bug CNV-89394 was verified.

    Markers:
        - polarion("CNV-16814")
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
