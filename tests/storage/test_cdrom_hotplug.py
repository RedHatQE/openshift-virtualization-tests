"""
Booting from a hotplugged CD-ROM disk and swapping it.

Jira: https://redhat.atlassian.net/browse/CNV-103847  # <skip-jira-utils-check>
"""

import pytest


@pytest.mark.manual
def test_boot_from_hotplugged_cdrom_and_swap_cdrom():
    """
    Jira: https://redhat.atlassian.net/browse/CNV-7383  # <skip-jira-utils-check>
    Polarion: CNV-12359

    Test that Should be able to boot from the hotplug cd-rom disk and swap it reboot from another cd-rom.

    Preconditions:
        - The storage and virtual machine resources named by the source steps are available and ready

    Steps:
        1. Create a VM with empty cd-rom
        2. Create 2 cd-rom volume with different iso image; dv1,; dv2
        3. Hotplug the CD-ROM volume dv1 by update the VM spec
        4. Make the CD-ROM disk is bootable
        5. Reboot the VM and verify the VM can boot from a hotplugged CD-ROM disk dv1
        6. Swap the dv1 from the disk
        7. Hotplug the CD-ROM volume dv2 by update the VM spec
        8. Reboot the VM and verify the VM can boot from a hotplugged CD-ROM disk dv2

    Expected:
        - Succeeded
        - Succeeded
        - Succeeded
        - Succeeded
        - Succeeded
        - Succeeded
        - Succeeded
        - Succeeded
    """


test_boot_from_hotplugged_cdrom_and_swap_cdrom.__test__ = False
