"""
SCSI persistent reservation commands from a guest, on a LUN backed by a multipath device.

Jira: https://redhat.atlassian.net/browse/CNV-103848  # <skip-jira-utils-check>
"""

import pytest


class TestGuestReservationCommands:
    """
    Tests for a guest registering, reserving and releasing a persistent reservation with
    `sg_persist`. Each test starts from the state the one before it leaves.

    Markers:
        - incremental

    Preconditions:
        - On a worker node: device-mapper-multipath enabled, and a 1 GiB LIO file-backed LUN
          exported through two tcm_loop loopback targets, so that multipath shows one device (dm-0)
          with two active paths
        - PV in Block mode, ReadWriteOnce, 1Gi, in the local storage class, on /dev/dm-0 of that
          node, and a PVC bound to it
        - Running Fedora VM on that node, with the PVC attached as a SCSI LUN with reservation
          enabled (/dev/sda in the guest)
    """

    @pytest.mark.manual
    def test_lun_has_no_reservation_key(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11761

        Test that the LUN starts with no registered reservation key.

        Preconditions:
            - The Fedora VM with the SCSI LUN

        Steps:
            1. In the guest, list the registered keys: `sg_persist -i -k /dev/sda`

        Expected:
            - No reservation key is registered (PR generation 0x0)
        """

    test_lun_has_no_reservation_key.__test__ = False

    @pytest.mark.manual
    def test_guest_registers_reservation_key(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11761

        Test that the guest registers a reservation key on the LUN.

        Preconditions:
            - The Fedora VM with the SCSI LUN, with no key registered

        Steps:
            1. Register key 0x12345678: `sg_persist -o -G --param-sark=12345678 /dev/sda`
            2. List the registered keys: `sg_persist -i -k /dev/sda`

        Expected:
            - Key 0x12345678 is the one registered key (PR generation 0x1)
        """

    test_guest_registers_reservation_key.__test__ = False

    @pytest.mark.manual
    def test_guest_reserves_lun(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11761

        Test that the guest reserves the LUN with its registered key.

        Preconditions:
            - The Fedora VM with the SCSI LUN, with key 0x12345678 registered

        Steps:
            1. Reserve the LUN, type 5: `sg_persist -o -R --prout-type 5 --param-rk=12345678 /dev/sda`
            2. Read the reservation: `sg_persist -i -r /dev/sda`

        Expected:
            - Key 0x12345678 holds a Write Exclusive, registrants only reservation with LU_SCOPE
        """

    test_guest_reserves_lun.__test__ = False

    @pytest.mark.manual
    def test_guest_releases_reservation(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11761

        Test that the guest releases its reservation of the LUN.

        Preconditions:
            - The Fedora VM with the SCSI LUN, reserved with key 0x12345678

        Steps:
            1. Release the reservation: `sg_persist -o -L --prout-type 5 --param-rk=12345678 /dev/sda`

        Expected:
            - The release succeeds
        """

    test_guest_releases_reservation.__test__ = False
