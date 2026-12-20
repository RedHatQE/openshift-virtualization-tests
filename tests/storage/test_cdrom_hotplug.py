"""
Booting from a hotplugged CD-ROM disk and swapping it.

Jira: https://redhat.atlassian.net/browse/CNV-103847  # <skip-jira-utils-check>
"""

import pytest


class TestCdromHotplug:
    """
    Tests for booting a VM from a CD-ROM disk hotplugged to it, and from another after a swap.
    The second test starts from the state the first leaves.

    Markers:
        - incremental

    Preconditions:
        - Running VM with an empty CD-ROM drive
        - Two CD-ROM DataVolumes with different bootable ISO images: the first and the second
          boot ISO
    """

    @pytest.mark.manual
    def test_vm_boots_from_hotplugged_cdrom(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-7383  # <skip-jira-utils-check>
        Polarion: CNV-12359

        Test that a VM boots from a CD-ROM disk hotplugged to it.

        Preconditions:
            - The running VM with an empty CD-ROM drive
            - The first boot ISO DataVolume

        Steps:
            1. Hotplug the first boot ISO to the CD-ROM drive by updating the VM spec
            2. Make the CD-ROM disk the boot disk
            3. Reboot the VM

        Expected:
            - The VM boots from the first boot ISO
        """

    test_vm_boots_from_hotplugged_cdrom.__test__ = False

    @pytest.mark.manual
    def test_vm_boots_from_swapped_cdrom(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-7383  # <skip-jira-utils-check>
        Polarion: CNV-12359

        Test that a VM boots from another CD-ROM disk after the hotplugged one is swapped out.

        Preconditions:
            - The VM booted from the first boot ISO, hotplugged to its CD-ROM drive
            - The second boot ISO DataVolume

        Steps:
            1. Swap the first boot ISO out of the CD-ROM drive
            2. Hotplug the second boot ISO to the CD-ROM drive by updating the VM spec
            3. Reboot the VM

        Expected:
            - The VM boots from the second boot ISO
        """

    test_vm_boots_from_swapped_cdrom.__test__ = False
