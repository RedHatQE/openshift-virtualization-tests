"""
OADP backup of VMs before an upgrade.

Jira: https://redhat.atlassian.net/browse/CNV-103846  # <skip-jira-utils-check>
"""

import pytest


@pytest.mark.manual
def test_backup_before_upgrade():
    """
    Jira: https://redhat.atlassian.net/browse/CNV-27515  # <skip-jira-utils-check>
    Polarion: CNV-10830

    Test that an OADP backup of a namespace holding a running VM completes before the cluster
    upgrade.

    Preconditions:
        - OADP installed, with a backup storage location
        - Namespace for the test
        - Running VM in that namespace, with a file written in its guest

    Steps:
        1. Create a backup of the namespace

    Expected:
        - The backup completes
    """


test_backup_before_upgrade.__test__ = False
