"""
Windows Server failover clusters on shared iSCSI LUNs with SCSI persistent reservation.

Jira: https://redhat.atlassian.net/browse/CNV-103848  # <skip-jira-utils-check>
"""

import pytest


class TestScsiPersistentReservation:
    """
    Tests for a Windows Server failover cluster whose VMs share iSCSI LUNs with SCSI persistent
    reservation. The first test builds and validates the cluster; the others use it.

    Markers:
        - incremental

    Preconditions:
        - persistentReservation feature gate enabled in the HyperConverged CR
        - Two 70 GiB iSCSI LUNs on the NetApp storage provider, mapped to every worker node
        - Storage class for the iSCSI LUNs
    """

    @pytest.mark.manual
    def test_windows_shared_cluster_setup(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16871

        Test that a Windows Server failover cluster built on the shared iSCSI LUNs passes the
        cluster validation.

        Preconditions:
            - persistentReservation feature gate enabled in the HyperConverged CR
            - Two 70 GiB iSCSI LUNs mapped to every worker node, with their storage class

        Steps:
            1. Create three PVs on the iSCSI LUNs and three PVCs bound to them
            2. Create and start three Windows VMs that all reference the same two PVCs: a
               management VM, a first cluster member VM and a second cluster member VM
            3. Add a network attachment to each VM, with a static IP address and a router as
               the default gateway
            4. Install the virtio-win guest tools in each VM from the CD-ROM
            5. Install Active Directory and the domain controller on the management VM
            6. Create and format the shared cluster disk in Disk Management
            7. Install Windows Server Failover Clustering on each VM and create the cluster
            8. Run the Windows Server failover cluster validation

        Expected:
            - (step 3) Each VM pings the other two over the network attachment
            - (step 8) Every test in the cluster validation report passed
        """

    test_windows_shared_cluster_setup.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16872

        Test that the cluster passes its storage and full validations with no background failures.

        Preconditions:
            - Validated Windows Server failover cluster from this class's setup test

        Steps:
            1. Run the cluster validation of the storage section only
            2. Run the cluster validation of all sections

        Expected:
            - Every test in both validation reports passed
        """

    test_failover_cluster_validation.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation_single_active_path(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16879

        Test that the cluster passes its validations while a single active path of the shared
        LUNs fails.

        Preconditions:
            - Validated Windows Server failover cluster from this class's setup test

        Steps:
            1. Run the cluster validation of the storage section only, with single active path
               failures
            2. Run the cluster validation of all sections, with single active path failures

        Expected:
            - Every test in both validation reports passed
        """

    test_failover_cluster_validation_single_active_path.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation_multiple_active_paths(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16880

        Test that the cluster passes its validations while multiple active paths of the shared
        LUNs fail.

        Preconditions:
            - Validated Windows Server failover cluster from this class's setup test

        Steps:
            1. Run the cluster validation of the storage section only, with multiple active path
               failures
            2. Run the cluster validation of all sections, with multiple active path failures

        Expected:
            - Every test in both validation reports passed
        """

    test_failover_cluster_validation_multiple_active_paths.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation_with_multipath_failovers(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11970

        Test that the cluster passes its validation while the multipath paths of its node fail
        over every 30 seconds.

        Preconditions:
            - Validated Windows Server failover cluster from this class's setup test
            - The multipath failover script in /tmp on the worker node hosting the first cluster
              member VM (copied there through `oc debug node/<node>`)

        Steps:
            1. Run the cluster validation while the script fails over the multipath paths of that
               node every 30 seconds

        Expected:
            - Every test in the validation report passed
        """

    test_failover_cluster_validation_with_multipath_failovers.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_failover_on_vm_stop(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16873

        Test that the shared cluster disk fails over to the second cluster member when its owner
        is shut down, and that only its owner can access it.

        Preconditions:
            - Validated Windows Server failover cluster from this class's setup test
            - The first cluster member VM owns the shared cluster disk

        Steps:
            1. From the first cluster member VM, create a directory and a text file on the shared
               disk
            2. From the second cluster member VM, try to access the shared disk
            3. Shut down the first cluster member VM
            4. From the second cluster member VM, create a second directory and text file on the
               shared disk
            5. Start the first cluster member VM and try to access the shared disk from it

        Expected:
            - (step 1) The write succeeds, and only the first cluster member VM owns the disk
            - (step 2) The second cluster member VM cannot access the shared disk
            - (step 3) The shared disk fails over to the second cluster member VM, which owns it
            - (step 4) The write succeeds
            - (step 5) The first cluster member VM does not own the shared disk and cannot
              access it
        """

    test_shared_disk_failover_on_vm_stop.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_failover_on_vm_pause(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16881

        Test that the shared cluster disk fails over to the second cluster member when its owner
        is paused, and that only its owner can access it.

        Preconditions:
            - Validated Windows Server failover cluster from this class's setup test
            - The first cluster member VM owns the shared cluster disk

        Steps:
            1. From the first cluster member VM, create a directory and a text file on the shared
               disk
            2. From the second cluster member VM, try to access the shared disk
            3. Pause the first cluster member VM
            4. From the second cluster member VM, create a second directory and text file on the
               shared disk
            5. Unpause the first cluster member VM and try to access the shared disk from it

        Expected:
            - (step 1) The write succeeds, and only the first cluster member VM owns the disk
            - (step 2) The second cluster member VM cannot access the shared disk
            - (step 3) The reservation key fails over and the second cluster member VM owns the
              shared disk
            - (step 4) The write succeeds
            - (step 5) The first cluster member VM does not own the shared disk and cannot
              access it
        """

    test_shared_disk_failover_on_vm_pause.__test__ = False

    @pytest.mark.manual
    def test_large_copy_failover_all_multipath_paths(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16874

        Test that a large copy to the shared disk pauses and the second cluster member takes the
        disk over when every multipath path of the owner's node fails over.

        Preconditions:
            - Windows Server failover cluster that passed the full validation after its VMs
              live-migrated, with the shared disk allocated to it
            - The first cluster member VM holds the reservation of the shared disk, shown as
              drive D:

        Steps:
            1. In Disk Management on the first cluster member VM, check the shared disk
            2. In This PC on the first cluster member VM, check drive D:
            3. Create a directory on drive D: and start copying a large file to it
            4. Fail over both the active and the failover multipath paths on the worker node
               hosting the first cluster member VM
            5. From the second cluster member VM, write to the shared disk
            6. Restore both multipath paths on that worker node

        Expected:
            - (step 1) The disk is reserved and its actions are available
            - (step 2) Drive D: is displayed
            - (step 4) The copy pauses, the first cluster member VM does not reboot, and the
              second cluster member VM gets access to the shared disk
            - (step 5) The write succeeds
            - (step 6) The shared disk is active on the first cluster member VM again, and no
              longer on the second
        """

    test_large_copy_failover_all_multipath_paths.__test__ = False

    @pytest.mark.manual
    def test_large_copy_failover_one_multipath_path(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16875

        Test that a large copy to the shared disk continues when the active multipath path of the
        owner's node fails over.

        Preconditions:
            - Windows Server failover cluster that passed the full validation after its VMs
              live-migrated, with the shared disk allocated to it
            - The first cluster member VM holds the reservation of the shared disk, shown as
              drive D:

        Steps:
            1. In Disk Management on the first cluster member VM, check the shared disk
            2. In This PC on the first cluster member VM, check drive D:
            3. Create a directory on drive D: and start copying a large file to it
            4. Fail over the active multipath path on the worker node hosting the first cluster
               member VM

        Expected:
            - (step 1) The disk is reserved and its actions are available
            - (step 2) Drive D: is displayed
            - (step 4) The active path fails over and the copy continues without interruption
        """

    test_large_copy_failover_one_multipath_path.__test__ = False

    @pytest.mark.manual
    def test_benchmark_with_multipath_failovers(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16876

        Test that a benchmark on a cluster VM completes while the multipath paths of its node
        fail over.

        Preconditions:
            - Windows Server failover cluster that passed the validation with multipath failovers
            - The multipath failover scripts on the worker node hosting the benchmark VM

        Steps:
            1. Run a benchmark on one of the cluster VMs and record its result
            2. Run the same benchmark on the same VM while the failover scripts run on its node,
               and record its result

        Expected:
            - The benchmark completes in both runs, and both results are recorded
        """

    test_benchmark_with_multipath_failovers.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_with_node_failovers(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16877

        Test that the iSCSI reservation fails over to the other cluster member each time the
        worker node hosting the owner fails.

        Preconditions:
            - Windows Server failover cluster that passed the full validation after its VMs
              live-migrated
            - The first cluster member VM holds the reservation of the shared disk

        Steps:
            1. Start a large copy to the shared disk, and fail the worker node hosting the first
               cluster member VM
            2. From the second cluster member VM, write to the shared disk
            3. When the failed node is back, check the first cluster member VM and its access to
               the shared disk
            4. Fail the worker node hosting the second cluster member VM
            5. From the first cluster member VM, write to the shared disk

        Expected:
            - (step 1) The iSCSI reservation fails over to the second cluster member VM
            - (step 2) The write succeeds
            - (step 3) The first cluster member VM is running and cannot access the shared disk
            - (step 4) The iSCSI reservation fails over to the first cluster member VM
            - (step 5) The write succeeds
        """

    test_failover_cluster_with_node_failovers.__test__ = False

    @pytest.mark.manual
    def test_flapping_multipathd_connectivity(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16878

        Test that the reservation owner keeps the shared disk through short losses of every
        multipath path.

        Preconditions:
            - Windows Server failover cluster that passed the large copy with live migration
              while every multipath path of the owner's node failed over
            - The first cluster member VM holds the reservation of the shared disk

        Steps:
            1. Disconnect every multipathd path to the shared disk for 3 to 5 seconds, then
               restore one of them
            2. Every 20 seconds, disconnect every multipathd path to the shared disk for 3 to 5
               seconds

        Expected:
            - The first cluster member VM keeps the reservation, and after a path is restored
              the shared disk is accessible and writes to it succeed
        """

    test_flapping_multipathd_connectivity.__test__ = False


class TestScsiPersistentReservationLiveMigration:
    """
    Tests for a Windows Server failover cluster whose VMs share iSCSI LUNs with SCSI persistent
    reservation, with live migration of its VMs. The first test builds and validates the
    cluster; the others use it.

    Markers:
        - incremental

    Preconditions:
        - persistentReservation feature gate enabled in the HyperConverged CR
        - Two 70 GiB iSCSI LUNs on the NetApp storage provider, mapped to every worker node
        - Storage class for the iSCSI LUNs
    """

    @pytest.mark.manual
    def test_windows_shared_cluster_setup(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-10759

        Test that a Windows Server failover cluster built on the shared iSCSI LUNs passes the
        cluster validation.

        Preconditions:
            - persistentReservation feature gate enabled in the HyperConverged CR
            - Two 70 GiB iSCSI LUNs mapped to every worker node, with their storage class

        Steps:
            1. Create three PVs on the iSCSI LUNs and three PVCs bound to them
            2. Create and start three Windows VMs that all reference the same two PVCs: a
               management VM, a first cluster member VM and a second cluster member VM
            3. Add a network attachment to each VM, with a static IP address and a router as
               the default gateway
            4. Install the virtio-win guest tools in each VM from the CD-ROM
            5. Install Active Directory and the domain controller on the management VM
            6. Create and format the shared cluster disk in Disk Management
            7. Install Windows Server Failover Clustering on each VM and create the cluster
            8. Run the Windows Server failover cluster validation

        Expected:
            - (step 3) Each VM pings the other two over the network attachment
            - (step 8) Every test in the cluster validation report passed
        """

    test_windows_shared_cluster_setup.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11969

        Test that the cluster passes its validations after its VMs live-migrate, and that a VM
        cannot migrate to the node hosting the other cluster member.

        Preconditions:
            - Validated Windows Server failover cluster from this class's setup test

        Steps:
            1. Live-migrate the first cluster member VM to an available node
            2. Run the cluster validation of the storage section, then of all sections
            3. Stop the first cluster member VM and start it again
            4. Live-migrate the second cluster member VM to the node hosting the first cluster
               member VM
            5. Live-migrate the second cluster member VM to an available node
            6. Run the cluster validation of all sections
            7. Stop the second cluster member VM and start it again
            8. Repeat steps 1 to 7 several times

        Expected:
            - (steps 1, 5) The migration succeeds
            - (steps 2, 6) Every test in each validation report passed
            - (steps 3, 7) The VM restarts
            - (step 4) The migration fails with migrationTargetPodUnschedulable
            - (step 8) The validation passes after each migration
        """

    test_failover_cluster_validation.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_failover_on_vm_stop(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11984

        Test that the shared cluster disk fails over to the second cluster member when its
        migrated owner is shut down, and stays with the new owner when the former owner
        migrates back.

        Preconditions:
            - Validated Windows Server failover cluster from this class's setup test
            - The first cluster member VM owns the shared cluster disk

        Steps:
            1. Live-migrate the first cluster member VM to another node
            2. From the first cluster member VM, create a directory and a text file on the shared
               disk
            3. From the second cluster member VM, try to access the shared disk
            4. Shut down the first cluster member VM
            5. From the second cluster member VM, create a second directory and text file on the
               shared disk
            6. Start the first cluster member VM and try to access the shared disk from it
            7. Live-migrate the first cluster member VM back to its previous node
            8. Check the shared disk's owner, and try to access the shared disk from the first
               cluster member VM
            9. Stop and start both cluster member VMs, and repeat steps 1 to 8 several times

        Expected:
            - (step 2) The write succeeds, and only the first cluster member VM owns the disk
            - (step 3) The second cluster member VM cannot access the shared disk
            - (step 4) The shared disk fails over to the second cluster member VM, which owns it
            - (step 5) The write succeeds
            - (step 6) The first cluster member VM does not own the shared disk and cannot
              access it
            - (step 8) The second cluster member VM still owns the shared disk, and the first
              cluster member VM cannot access it
            - (step 9) Every iteration gives the same results
        """

    test_shared_disk_failover_on_vm_stop.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_failover_on_vm_pause(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-15971

        Test that the shared cluster disk fails over to the second cluster member when its
        migrated owner is paused, and stays with the new owner after it live-migrates.

        Preconditions:
            - Validated Windows Server failover cluster from this class's setup test
            - The first cluster member VM owns the shared cluster disk

        Steps:
            1. Live-migrate the first cluster member VM to an available node
            2. From the first cluster member VM, create a directory and a text file on the shared
               disk
            3. From the second cluster member VM, try to access the shared disk
            4. Pause the first cluster member VM
            5. From the second cluster member VM, create a second directory and text file on the
               shared disk
            6. Unpause the first cluster member VM and try to access the shared disk from it
            7. Live-migrate the second cluster member VM to an available node
            8. Restart both cluster member VMs, and repeat steps 1 to 7 several times

        Expected:
            - (step 2) The write succeeds, and only the first cluster member VM owns the disk
            - (step 3) The second cluster member VM cannot access the shared disk
            - (step 4) The reservation key fails over and the second cluster member VM owns the
              shared disk
            - (step 5) The write succeeds
            - (step 6) The first cluster member VM does not own the shared disk and cannot
              access it
            - (step 7) The second cluster member VM still holds the reservation
            - (step 8) The reservation fails over on every pause and stays with its owner after
              every live migration
        """

    test_shared_disk_failover_on_vm_pause.__test__ = False

    @pytest.mark.manual
    def test_large_copy_during_live_migration(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-12039

        Test that a large copy to the shared disk completes while its owner live-migrates.

        Preconditions:
            - Windows Server failover cluster that passed the full validation after live
              migrations, with the shared disk allocated to it
            - The first cluster member VM holds the reservation of the shared disk, shown as
              drive D:

        Steps:
            1. In Disk Management on the first cluster member VM, check the shared disk
            2. In This PC on the first cluster member VM, check drive D:
            3. Create a directory on drive D: and start copying a large file to it
            4. During the copy, live-migrate the first cluster member VM to an available node
            5. From the first cluster member VM, access the shared disk
            6. Restart the first cluster member VM
            7. Repeat steps 1 to 6 several times

        Expected:
            - (step 1) The disk is reserved and its actions are available
            - (step 2) Drive D: is displayed
            - (step 4) The copy completes without interruption
            - (step 5) The first cluster member VM still has access to the shared disk
            - (step 6) The reservation fails over to the second cluster member VM
            - (step 7) Every iteration gives the same results
        """

    test_large_copy_during_live_migration.__test__ = False

    @pytest.mark.manual
    def test_large_copy_multipath_failover(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-12040

        Test that a large copy to the shared disk continues, and the migrated owner keeps the
        disk, when the active multipath path of its node fails over.

        Preconditions:
            - Windows Server failover cluster that passed the full validation after live
              migrations
            - The first cluster member VM holds the reservation of the shared disk, shown as
              drive D:

        Steps:
            1. Live-migrate the first cluster member VM to an available node
            2. In Disk Management on the first cluster member VM, check the shared disk
            3. In This PC on the first cluster member VM, check drive D:
            4. Create a directory on drive D: and start copying a large file to it
            5. Fail over the active multipath path on the worker node hosting the first cluster
               member VM
            6. From the first cluster member VM, write to the shared disk
            7. Restore both multipath paths on that worker node
            8. Stop the first cluster member VM
            9. Repeat steps 1 to 8 several times

        Expected:
            - (step 2) The disk is reserved and its actions are available
            - (step 3) Drive D: is displayed
            - (step 5) The copy continues, the first cluster member VM does not reboot and keeps
              access to the shared disk
            - (step 6) The write succeeds
            - (step 7) The shared disk is still active on the first cluster member VM
            - (step 8) The second cluster member VM holds the reservation
            - (step 9) In every iteration the copy runs without interruption and the reservation
              owner keeps the shared disk after the live migration
        """

    test_large_copy_multipath_failover.__test__ = False

    @pytest.mark.manual
    def test_flapping_multipathd_connectivity(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-15264

        Test that the reservation owner keeps the shared disk through short losses of every
        multipath path, and after live migrations.

        Preconditions:
            - Windows Server failover cluster that passed the large copy with live migration
              while every multipath path of the owner's node failed over
            - The first cluster member VM holds the reservation of the shared disk

        Steps:
            1. Live-migrate the first cluster member VM to an available node
            2. Disconnect every multipathd path to the shared disk for 3 to 5 seconds, then
               restore them
            3. Five times, every 20 seconds, disconnect every multipathd path for 3 to 5 seconds
            4. Stop and start the first cluster member VM
            5. Live-migrate the second cluster member VM to the node hosting the first cluster
               member VM
            6. Live-migrate the second cluster member VM to an available node
            7. Repeat steps 1 to 6 several times

        Expected:
            - (steps 2, 3) The first cluster member VM keeps the reservation
            - (step 4) The second cluster member VM holds the reservation
            - (step 5) The migration fails with migrationTargetPodUnschedulable
            - (step 6) The migration succeeds and the second cluster member VM still holds the
              reservation
            - (step 7) The reservation owner keeps the shared disk throughout every iteration
        """

    test_flapping_multipathd_connectivity.__test__ = False

    @pytest.mark.manual
    def test_vm_holding_disk_reservation(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16882

        Test that a cluster member keeps the reservation of the shared disk across live
        migrations between two nodes.

        Preconditions:
            - Windows Server failover cluster of two Windows cluster member VMs: the first on
              node A, holding the reservation of the shared disk, and the second on node B
            - A few files copied to the shared disk

        Steps:
            1. Live-migrate the first cluster member VM from node A to node B, then write new
               files to the shared disk from it
            2. Live-migrate it back to node A, then write new files to the shared disk from it
            3. Live-migrate it between node A and node B several more times, writing new files
               after each migration

        Expected:
            - Every migration succeeds, the first cluster member VM keeps the reservation, and
              every write to the shared disk succeeds
        """

    test_vm_holding_disk_reservation.__test__ = False


@pytest.mark.manual
def test_reservation_commands_from_guest_on_multipath_lun():
    """
    Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
    Polarion: CNV-11761

    Test that a guest can register, reserve and release a persistent reservation on a SCSI LUN
    backed by a multipath device on its node.

    Preconditions:
        - On the worker node: device-mapper-multipath enabled, and a 1 GiB LIO file-backed LUN
          exported through two tcm_loop loopback targets, so that multipath shows one device
          (dm-0) with two active paths
        - PV in Block mode, ReadWriteOnce, 1Gi, in the local storage class, on /dev/dm-0 of that
          node
        - PVC in Block mode, ReadWriteOnce, 1Gi, bound to that PV
        - Running Fedora VM on that node, with the PVC attached as a SCSI LUN with reservation
          enabled (/dev/sda in the guest)

    Steps:
        1. In the guest, list the registered keys: `sg_persist -i -k /dev/sda`
        2. Register key 0x12345678: `sg_persist -o -G --param-sark=12345678 /dev/sda`
        3. List the registered keys again
        4. Reserve with that key, type 5: `sg_persist -o -R --prout-type 5 --param-rk=12345678 /dev/sda`
        5. Read the reservation: `sg_persist -i -r /dev/sda`
        6. Release the reservation: `sg_persist -o -L --prout-type 5 --param-rk=12345678 /dev/sda`

    Expected:
        - (step 1) No reservation key is registered (PR generation 0x0)
        - (step 3) One key is registered, 0x12345678 (PR generation 0x1)
        - (step 5) Key 0x12345678 holds a Write Exclusive, registrants only reservation with
          LU_SCOPE
        - (step 6) The release succeeds
    """


test_reservation_commands_from_guest_on_multipath_lun.__test__ = False
