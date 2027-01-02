"""
Windows Server failover clusters on shared iSCSI LUNs with SCSI persistent reservation.

Jira: https://redhat.atlassian.net/browse/CNV-103848  # <skip-jira-utils-check>

Preconditions:
    - persistentReservation feature gate enabled in the HyperConverged CR
    - Two 70 GiB iSCSI LUNs on the NetApp storage provider, mapped to every worker node, with a
      storage class and three PVs and PVCs on them
    - Windows Server failover cluster of three running Windows VMs that share two of the PVCs as
      SCSI disks with persistent reservation: a management VM running Active Directory and the
      domain controller, a first cluster member VM and a second cluster member VM
    - Each cluster VM has the virtio-win guest tools and Windows Server Failover Clustering
      installed, and reaches the other two over a network attachment with a static IP address
      and a router as the default gateway
    - The shared cluster disk is formatted as drive D:, and the first cluster member VM owns it
"""

import pytest


class TestClusterValidation:
    """
    Tests for Microsoft's failover cluster validation (`Test-Cluster`) on the cluster. It runs the
    Cluster configuration, Hyper-V configuration, Inventory, Network, Storage and System
    configuration categories; the Storage category validates the disks and file systems the
    cluster can use, the shared iSCSI disks among them.
    """

    @pytest.mark.manual
    def test_cluster_validation_passes(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16871
        Polarion: CNV-10759
        Polarion: CNV-16872

        Test that the cluster passes the failover cluster validation.

        Preconditions:
            - The Windows Server failover cluster

        Steps:
            1. Run `Test-Cluster` on the three cluster VMs, every category

        Expected:
            - Every test in the validation report passes
        """

    test_cluster_validation_passes.__test__ = False

    @pytest.mark.manual
    def test_cluster_validation_passes_with_path_failures(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16879
        Polarion: CNV-16880
        Polarion: CNV-11970

        Test that the cluster passes the failover cluster validation while paths to the shared
        iSCSI LUNs fail.

        Parametrize:
            - path_failures:
                - a single active path fails [Polarion: CNV-16879]
                - multiple active paths fail [Polarion: CNV-16880]
                - the multipath paths of the first cluster member VM's node fail over every 30
                  seconds, with the multipath failover script in the Polarion case's details
                  [Polarion: CNV-11970]

        Preconditions:
            - The Windows Server failover cluster

        Steps:
            1. Run `Test-Cluster` on the three cluster VMs, every category, while the paths fail

        Expected:
            - Every test in the validation report passes
        """

    test_cluster_validation_passes_with_path_failures.__test__ = False

    @pytest.mark.manual
    def test_cluster_validation_passes_after_live_migration(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11969

        Test that the cluster passes the failover cluster validation after a cluster member VM
        live-migrates.

        Parametrize:
            - migrated_vm: [first cluster member VM, second cluster member VM]

        Preconditions:
            - The Windows Server failover cluster
            - The cluster member VM live-migrated to another worker node

        Steps:
            1. Run `Test-Cluster` on the three cluster VMs, every category

        Expected:
            - Every test in the validation report passes
        """

    test_cluster_validation_passes_after_live_migration.__test__ = False


class TestSharedDiskOwnership:
    """
    Tests for which cluster member owns the shared cluster disk, and its failover to the other
    member.
    """

    @pytest.mark.manual
    def test_shared_disk_has_one_owner(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16873
        Polarion: CNV-16881
        Polarion: CNV-11984
        Polarion: CNV-15971

        Test that only one cluster member owns the shared cluster disk.

        Parametrize:
            - owner_migrated:
                - no [Polarion: CNV-16873, CNV-16881]
                - the first cluster member VM live-migrated to another worker node first
                  [Polarion: CNV-11984, CNV-15971]

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk

        Steps:
            1. Read the owner of the shared cluster disk in Failover Cluster Manager

        Expected:
            - The first cluster member VM is the only owner of the shared disk
        """

    test_shared_disk_has_one_owner.__test__ = False

    @pytest.mark.manual
    def test_owner_writes_to_shared_disk(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16873
        Polarion: CNV-16881
        Polarion: CNV-11984
        Polarion: CNV-15971
        Polarion: CNV-16877
        Polarion: CNV-12040

        Test that the cluster member owning the shared disk can write to it.

        Parametrize:
            - owner:
                - the first cluster member VM [Polarion: CNV-16873, CNV-16881]
                - the first cluster member VM, after it live-migrated to another worker node
                  [Polarion: CNV-11984, CNV-15971, CNV-12040]
                - the second cluster member VM, after the first was shut down [Polarion: CNV-16873]
                - the second cluster member VM, after the first live-migrated and was then shut down
                  [Polarion: CNV-11984]
                - the second cluster member VM, after the first was paused [Polarion: CNV-16881]
                - the second cluster member VM, after the first live-migrated and was then paused
                  [Polarion: CNV-15971]
                - the second cluster member VM, after the first one's worker node failed
                  [Polarion: CNV-16877]
                - the first cluster member VM, after the second one's worker node failed
                  [Polarion: CNV-16877]

        Preconditions:
            - The Windows Server failover cluster, with the shared disk owned as the parameter
              says

        Steps:
            1. From the owner, create a directory and a text file on drive D:

        Expected:
            - The directory and the text file are created on the shared disk
        """

    test_owner_writes_to_shared_disk.__test__ = False

    @pytest.mark.manual
    def test_non_owner_cannot_access_shared_disk(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16873
        Polarion: CNV-16881
        Polarion: CNV-11984
        Polarion: CNV-15971

        [NEGATIVE] Test that a cluster member that does not own the shared disk cannot access it.

        Parametrize:
            - owner_migrated:
                - no [Polarion: CNV-16873, CNV-16881]
                - the first cluster member VM live-migrated to another worker node first
                  [Polarion: CNV-11984, CNV-15971]

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk

        Steps:
            1. From the second cluster member VM, open the shared disk

        Expected:
            - The second cluster member VM cannot access the shared disk
        """

    test_non_owner_cannot_access_shared_disk.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_fails_over_to_second_member(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16873
        Polarion: CNV-16881
        Polarion: CNV-11984
        Polarion: CNV-15971
        Polarion: CNV-12039
        Polarion: CNV-12040
        Polarion: CNV-15264

        Test that the shared disk fails over to the second cluster member when the first one, its
        owner, goes down.

        Parametrize:
            - owner_down:
                - shut down [Polarion: CNV-16873]
                - shut down, after it live-migrated to another worker node
                  [Polarion: CNV-11984, CNV-12040, CNV-15264]
                - paused [Polarion: CNV-16881]
                - paused, after it live-migrated to another worker node [Polarion: CNV-15971]
                - restarted, after it live-migrated to another worker node [Polarion: CNV-12039]

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk

        Steps:
            1. Shut down, pause or restart the first cluster member VM, as the parameter says

        Expected:
            - The second cluster member VM owns the shared disk
        """

    test_shared_disk_fails_over_to_second_member.__test__ = False

    @pytest.mark.manual
    def test_former_owner_does_not_take_shared_disk_back(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16873
        Polarion: CNV-16881
        Polarion: CNV-11984
        Polarion: CNV-15971

        Test that the first cluster member does not own the shared disk again when it comes back.

        Parametrize:
            - comes_back:
                - started again after a shutdown [Polarion: CNV-16873]
                - started again after it live-migrated and was then shut down [Polarion: CNV-11984]
                - unpaused [Polarion: CNV-16881]
                - unpaused after it live-migrated and was then paused [Polarion: CNV-15971]

        Preconditions:
            - The Windows Server failover cluster, with the shared disk failed over to the second
              cluster member VM after the first was shut down or paused

        Steps:
            1. Start or unpause the first cluster member VM
            2. Read the owner of the shared cluster disk in Failover Cluster Manager

        Expected:
            - The second cluster member VM still owns the shared disk
        """

    test_former_owner_does_not_take_shared_disk_back.__test__ = False

    @pytest.mark.manual
    def test_former_owner_cannot_access_shared_disk(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16873
        Polarion: CNV-16881
        Polarion: CNV-11984
        Polarion: CNV-15971
        Polarion: CNV-16877

        [NEGATIVE] Test that the first cluster member cannot access the shared disk when it comes
        back after the disk failed over.

        Parametrize:
            - comes_back:
                - started again after a shutdown [Polarion: CNV-16873]
                - started again after it live-migrated and was then shut down [Polarion: CNV-11984]
                - unpaused [Polarion: CNV-16881]
                - unpaused after it live-migrated and was then paused [Polarion: CNV-15971]
                - its failed worker node is back [Polarion: CNV-16877]

        Preconditions:
            - The Windows Server failover cluster, with the shared disk failed over to the second
              cluster member VM

        Steps:
            1. Bring the first cluster member VM back, as the parameter says
            2. From the first cluster member VM, open the shared disk

        Expected:
            - The first cluster member VM cannot access the shared disk
        """

    test_former_owner_cannot_access_shared_disk.__test__ = False

    @pytest.mark.manual
    def test_reservation_fails_over_when_owner_node_fails(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16877

        Test that the iSCSI reservation fails over to the other cluster member when the worker
        node hosting its owner fails.

        Parametrize:
            - owner:
                - the first cluster member VM, during a large copy to the shared disk
                - the second cluster member VM, after the reservation failed over to it

        Preconditions:
            - The Windows Server failover cluster, with the shared disk owned as the parameter
              says

        Steps:
            1. Fail the worker node hosting the owner

        Expected:
            - The iSCSI reservation fails over to the other cluster member VM
        """

    test_reservation_fails_over_when_owner_node_fails.__test__ = False

    @pytest.mark.manual
    def test_owner_sees_reserved_shared_disk(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16874
        Polarion: CNV-16875
        Polarion: CNV-12039
        Polarion: CNV-12040

        Test that the cluster member owning the shared disk sees it as a reserved disk.

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk

        Steps:
            1. On the first cluster member VM, open the shared disk's menu in Disk Management

        Expected:
            - The shared disk is Reserved, with its menu actions available
        """

    test_owner_sees_reserved_shared_disk.__test__ = False

    @pytest.mark.manual
    def test_owner_sees_shared_disk_as_drive(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16874
        Polarion: CNV-16875
        Polarion: CNV-12039
        Polarion: CNV-12040

        Test that the cluster member owning the shared disk sees it as drive D:.

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk

        Steps:
            1. On the first cluster member VM, open This PC

        Expected:
            - The shared disk is listed as drive D:
        """

    test_owner_sees_shared_disk_as_drive.__test__ = False


class TestMultipathFailover:
    """
    Tests for the shared disk while the multipath paths of the owner's worker node fail.
    """

    @pytest.mark.manual
    def test_large_copy_continues_when_active_path_fails(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16875
        Polarion: CNV-12040

        Test that a large copy to the shared disk continues when the active multipath path of the
        owner's worker node fails over.

        Parametrize:
            - owner_migrated:
                - no [Polarion: CNV-16875]
                - the first cluster member VM live-migrated to another worker node first
                  [Polarion: CNV-12040]

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk
            - A large file copying to a new directory on drive D: from the first cluster member VM

        Steps:
            1. Fail over the active multipath path on the worker node hosting the first cluster
               member VM

        Expected:
            - The copy completes without interruption
        """

    test_large_copy_continues_when_active_path_fails.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_stays_with_owner_when_paths_restored(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-12040

        Test that the shared disk stays active on its owner when the multipath paths of its node
        are restored.

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk after it live-migrated to another worker node
            - The active multipath path on that worker node failed over

        Steps:
            1. Restore both multipath paths on that worker node

        Expected:
            - The shared disk is still active on the first cluster member VM
        """

    test_shared_disk_stays_with_owner_when_paths_restored.__test__ = False

    @pytest.mark.manual
    def test_large_copy_pauses_when_all_paths_fail(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16874

        Test that a large copy to the shared disk pauses when every multipath path of the owner's
        worker node fails over.

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk
            - A large file copying to a new directory on drive D: from the first cluster member VM

        Steps:
            1. Fail over both the active and the failover multipath paths on the worker node
               hosting the first cluster member VM

        Expected:
            - The copy pauses
        """

    test_large_copy_pauses_when_all_paths_fail.__test__ = False

    @pytest.mark.manual
    def test_owner_does_not_reboot_when_all_paths_fail(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16874

        Test that the cluster member owning the shared disk does not reboot when every multipath
        path of its worker node fails over during a large copy.

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk
            - A large file copying to a new directory on drive D: from the first cluster member VM

        Steps:
            1. Fail over both the active and the failover multipath paths on the worker node
               hosting the first cluster member VM

        Expected:
            - The first cluster member VM does not reboot
        """

    test_owner_does_not_reboot_when_all_paths_fail.__test__ = False

    @pytest.mark.manual
    def test_second_member_writes_when_all_owner_paths_fail(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16874

        Test that the second cluster member gets the shared disk when every multipath path of the
        owner's worker node fails over.

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk
            - Both multipath paths on the worker node hosting the first cluster member VM failed
              over

        Steps:
            1. From the second cluster member VM, write to the shared disk

        Expected:
            - The write succeeds
        """

    test_second_member_writes_when_all_owner_paths_fail.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_returns_to_owner_when_paths_restored(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16874

        Test that the shared disk goes back to its owner when the multipath paths of its node are
        restored.

        Preconditions:
            - The Windows Server failover cluster, with the second cluster member VM using the
              shared disk after both multipath paths of the first one's worker node failed over

        Steps:
            1. Restore both multipath paths on the worker node hosting the first cluster member VM

        Expected:
            - The shared disk is active only on the first cluster member VM
        """

    test_shared_disk_returns_to_owner_when_paths_restored.__test__ = False

    @pytest.mark.manual
    def test_owner_keeps_reservation_through_short_path_losses(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16878
        Polarion: CNV-15264

        Test that the owner keeps the reservation of the shared disk when every multipathd path
        to it is lost for a few seconds.

        Parametrize:
            - path_losses:
                - once [Polarion: CNV-16878]
                - every 20 seconds, repeatedly [Polarion: CNV-16878]
                - once, after the owner live-migrated to another worker node [Polarion: CNV-15264]
                - five times, every 20 seconds, after the owner live-migrated to another worker
                  node [Polarion: CNV-15264]

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk

        Steps:
            1. Disconnect every multipathd path to the shared disk for 3 to 5 seconds, then
               restore it, as the parameter says

        Expected:
            - The first cluster member VM keeps the reservation of the shared disk
        """

    test_owner_keeps_reservation_through_short_path_losses.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_writable_after_paths_restored(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16878

        Test that the shared disk can be written once its multipathd paths are back after a short
        loss.

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk
            - Every multipathd path to the shared disk was lost for 3 to 5 seconds and one was
              restored

        Steps:
            1. From the first cluster member VM, write to the shared disk

        Expected:
            - The write succeeds
        """

    test_shared_disk_writable_after_paths_restored.__test__ = False

    @pytest.mark.manual
    def test_benchmark_completes_during_multipath_failovers(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16876

        Test that a benchmark on a cluster VM completes while the multipath paths of its worker
        node fail over.

        Preconditions:
            - The Windows Server failover cluster, which passed the validation with multipath
              failovers
            - A benchmark result recorded on one of the cluster VMs
            - The multipath failover scripts from the Polarion case's details on that VM's worker
              node

        Steps:
            1. Run the same benchmark on the same VM while the failover scripts run on its node

        Expected:
            - The benchmark completes
        """

    test_benchmark_completes_during_multipath_failovers.__test__ = False


class TestLiveMigration:
    """
    Tests for live migration of the cluster member VMs.

    Preconditions:
        - Worker nodes with room for each cluster member VM to live-migrate to
    """

    @pytest.mark.manual
    def test_cluster_member_live_migrates(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11969
        Polarion: CNV-16882
        Polarion: CNV-11984
        Polarion: CNV-15971
        Polarion: CNV-12040
        Polarion: CNV-15264

        Test that a cluster member VM live-migrates to another worker node.

        Parametrize:
            - migrated_vm: [first cluster member VM, second cluster member VM]

        Preconditions:
            - The Windows Server failover cluster
            - Worker nodes with room for the VM

        Steps:
            1. Live-migrate the VM to another worker node

        Expected:
            - The migration succeeds
        """

    test_cluster_member_live_migrates.__test__ = False

    @pytest.mark.manual
    def test_live_migration_to_other_member_node_fails(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11969
        Polarion: CNV-15264

        [NEGATIVE] Test that a cluster member VM cannot live-migrate to the worker node hosting
        the other cluster member.

        Preconditions:
            - The Windows Server failover cluster
            - The worker node hosting the first cluster member VM is not available for the second
              one to be scheduled on

        Steps:
            1. Live-migrate the second cluster member VM to the worker node hosting the first

        Expected:
            - The migration fails with migrationTargetPodUnschedulable
        """

    test_live_migration_to_other_member_node_fails.__test__ = False

    @pytest.mark.manual
    def test_migrated_cluster_member_restarts(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11969

        Test that a cluster member VM restarts after it live-migrated.

        Parametrize:
            - migrated_vm: [first cluster member VM, second cluster member VM]

        Preconditions:
            - The Windows Server failover cluster, with the VM live-migrated to another worker
              node

        Steps:
            1. Stop the VM and start it again

        Expected:
            - The VM is running
        """

    test_migrated_cluster_member_restarts.__test__ = False

    @pytest.mark.manual
    def test_owner_keeps_reservation_across_live_migration(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16882
        Polarion: CNV-15971
        Polarion: CNV-15264

        Test that the cluster member owning the shared disk keeps its reservation when it
        live-migrates.

        Parametrize:
            - owner:
                - the first cluster member VM, migrating between two worker nodes back and forth
                  [Polarion: CNV-16882]
                - the second cluster member VM, after the first was paused [Polarion: CNV-15971]
                - the second cluster member VM, after the first was stopped [Polarion: CNV-15264]

        Preconditions:
            - The Windows Server failover cluster, with the shared disk owned as the parameter
              says

        Steps:
            1. Live-migrate the owner to another worker node

        Expected:
            - The owner still holds the reservation of the shared disk
        """

    test_owner_keeps_reservation_across_live_migration.__test__ = False

    @pytest.mark.manual
    def test_owner_writes_after_live_migration(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16882
        Polarion: CNV-12039

        Test that the cluster member owning the shared disk can still write to it after it
        live-migrates.

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk and a few files on it
            - The first cluster member VM live-migrated to another worker node

        Steps:
            1. From the first cluster member VM, write new files to the shared disk

        Expected:
            - The new files are written to the shared disk
        """

    test_owner_writes_after_live_migration.__test__ = False

    @pytest.mark.manual
    def test_large_copy_completes_during_live_migration(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-12039

        Test that a large copy to the shared disk completes while its owner live-migrates.

        Preconditions:
            - The Windows Server failover cluster, with the first cluster member VM owning the
              shared disk
            - A large file copying to a new directory on drive D: from the first cluster member VM

        Steps:
            1. Live-migrate the first cluster member VM to another worker node during the copy

        Expected:
            - The copy completes without interruption
        """

    test_large_copy_completes_during_live_migration.__test__ = False

    @pytest.mark.manual
    def test_new_owner_keeps_shared_disk_when_former_owner_migrates_back(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11984

        Test that the shared disk stays with its new owner when the former owner live-migrates
        back to its previous node.

        Preconditions:
            - The Windows Server failover cluster, with the shared disk failed over to the second
              cluster member VM after the first one live-migrated and was shut down
            - The first cluster member VM started again

        Steps:
            1. Live-migrate the first cluster member VM back to its previous worker node
            2. Read the owner of the shared cluster disk in Failover Cluster Manager

        Expected:
            - The second cluster member VM still owns the shared disk
        """

    test_new_owner_keeps_shared_disk_when_former_owner_migrates_back.__test__ = False

    @pytest.mark.manual
    def test_former_owner_cannot_access_shared_disk_after_migrating_back(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11984

        [NEGATIVE] Test that the former owner cannot access the shared disk after it live-migrates
        back to its previous node.

        Preconditions:
            - The Windows Server failover cluster, with the shared disk failed over to the second
              cluster member VM after the first one live-migrated and was shut down
            - The first cluster member VM started again and live-migrated back to its previous
              worker node

        Steps:
            1. From the first cluster member VM, open the shared disk

        Expected:
            - The first cluster member VM cannot access the shared disk
        """

    test_former_owner_cannot_access_shared_disk_after_migrating_back.__test__ = False
