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

    Test that Backup before upgrade.

    Preconditions:
        - The storage and virtual machine resources named by the source steps are available and ready

    Steps:
        1. Create namespace; oc new-project <test-oadp>
        2. Create a VM in namespace
        3. Write a file on VM
        4. Create backup to NS

    Expected:
        - Namespace created successfully
        - VM created successfully and running
        - Backup completed
    """


test_backup_before_upgrade.__test__ = False
