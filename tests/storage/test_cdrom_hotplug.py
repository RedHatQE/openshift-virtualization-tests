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

    Test that a VM boots from a hotplugged CD-ROM disk, and from another one after the first is
    swapped out.

    Preconditions:
        - Running VM with an empty CD-ROM drive
        - Two CD-ROM DataVolumes with different bootable ISO images: the first and the second
          boot ISO

    Steps:
        1. Hotplug the first boot ISO to the CD-ROM drive by updating the VM spec
        2. Make the CD-ROM disk bootable
        3. Reboot the VM
        4. Swap the first boot ISO out of the CD-ROM drive
        5. Hotplug the second boot ISO to the CD-ROM drive by updating the VM spec
        6. Reboot the VM

    Expected:
        - (step 3) The VM boots from the first boot ISO
        - (step 6) The VM boots from the second boot ISO
    """


test_boot_from_hotplugged_cdrom_and_swap_cdrom.__test__ = False
