"""
Offline CBT backup tests.

STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md
Jira: https://redhat.atlassian.net/browse/CNV-96511

Preconditions:
    - IncrementalBackup and OfflineIncrementalBackup feature gates enabled
    - CBT label selectors configured and namespace opted in to CBT
    - Backup tracker for each source VM in checkpoint-based tests
    - Target PVC for Push or scratch PVC for Pull

"""

import pytest


class TestOfflineBackupIntegrity:
    """
    Offline backup integrity and checkpoint continuity for Linux and Windows VMs.

    Parametrize:
        - backup_mode: [Push, Pull]

    Preconditions:
        - Each point's backup output is saved: Push from the target PVC, or Pull retrieved before the request is deleted
        - The source VM is kept for subsequent incremental backups
    """

    __test__ = False

    @pytest.mark.manual
    def test_linux_offline_backup_point_integrity(self):
        """
        Test the integrity of each Linux offline backup point. [TS-CNV-96511-003]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Preconditions:
            - Running Linux source VM with CBT enabled
            - Test data on persistent guest storage

        Steps:
            1. Record the test data checksum
            2. Stop the source VM and take a full backup
            3. Start the source VM, write new test data, and record its checksum
            4. Stop the source VM and take an incremental backup
            5. Repeat steps 3 and 4 for a second increment
            6. Verify the boot disk and any separate test-data disks report Full at baseline
               and Incremental at later points
            7. Verify each point has the full image and every increment its checkpoint lineage requires for each disk
            8. Restore each point to new disks using only its backup data, then boot a validation VM

        Expected:
            - Each point's disks report the expected backup types with a complete chain, and each validation VM boots
              with its recorded guest data checksum
        """

    @pytest.mark.manual
    def test_windows_offline_backup_point_integrity(self):
        """
        Test that Windows offline backups preserve guest data and persistent vTPM/EFI settings. [TS-CNV-96511-004]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Markers:
            - tier3
            - windows

        Preconditions:
            - Running Windows Server 2022 source VM with CBT, persistent vTPM, and EFI
            - Test data on persistent guest storage
            - No prior backup history

        Steps:
            1. Record the test data checksum and persistent vTPM and EFI settings
            2. Stop the source VM and take a full backup
            3. Start the source VM, take and save an online backup, write new test data, and record its checksum
            4. Stop the source VM and take an incremental backup from the online checkpoint
            5. Start the source VM, write new test data, and record its checksum
            6. Stop the source VM and take an incremental backup from the checkpoint created by the backup in step 4
            7. Verify the boot disk and any separate test-data disks report Full at baseline and Incremental at both
               increments
            8. Verify each offline point has the full image and every increment its checkpoint lineage requires,
               including the online backup where its lineage requires it
            9. Restore each offline point to new disks using only its backup data, then boot a validation VM and
               compare its guest data checksum and persistent vTPM and EFI settings to those recorded for that point

        Expected:
            - Each point's disks report the expected backup types and checkpoint lineage with a complete chain, and
              each validation VM boots with its recorded guest data and original persistent vTPM/EFI settings
        """

    @pytest.mark.manual
    def test_offline_increment_uses_online_checkpoint(self):
        """
        Test that online checkpoints support offline increments across backup modes. [TS-CNV-96511-005]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Preconditions:
            - Running Linux source VM with CBT enabled
            - Online backup completed in the selected mode

        Steps:
            1. Record the online checkpoint
            2. Write new test data to the source VM
            3. Stop the source VM and take an incremental backup
            4. Read the backup data
            5. Start the source VM after the backup completes

        Expected:
            - The backup uses the online checkpoint and contains only the new test data.
              The source VM starts after the backup completes
        """

    @pytest.mark.manual
    def test_offline_backup_integrity_on_non_default_csi(self):
        """
        Test offline backup integrity on a supported non-default CSI backend. [TS-CNV-96511-022]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Markers:
            - tier3
            - special_infra

        Preconditions:
            - Running Linux source VM with CBT enabled
            - Source and validation VM disks on the same supported non-default CSI backend, such as Trident
            - Test data on persistent guest storage

        Steps:
            1. Record the test data checksum
            2. Stop the source VM and take a full backup
            3. Start the source VM, write new test data, and record its checksum
            4. Stop the source VM and take an incremental backup
            5. Repeat steps 3 and 4 for a second increment
            6. Verify the boot disk and any separate test-data disks report Full at baseline
               and Incremental at later points
            7. Verify each point has the full image and every increment its checkpoint lineage requires for each disk
            8. Restore each point to new disks on the same CSI backend using only its backup data
            9. Boot a validation VM from each point's restored disks

        Expected:
            - Each point's disks report the expected backup types with a complete chain, and each validation VM boots
              with its recorded guest data checksum
        """


class TestOfflineBackupLifecycle:
    """VM operations, disk eligibility, and checkpoint handling during offline backup."""

    __test__ = False

    @pytest.mark.manual
    def test_offline_backup_defers_linux_vm_start(self):
        """
        Test that Linux startup waits for offline backup completion. [TS-CNV-96511-006]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped Linux source VM that has run with CBT enabled

        Steps:
            1. Request an offline backup
            2. Wait for Push to begin writing or for the Pull export to become ready
            3. Request VM startup and read the VM state
            4. For Pull, download the backup data and read the VM state again
            5. Wait for Push to complete or delete the Pull request
            6. Wait for the VM to start

        Expected:
            - The VM stays stopped during Push writes or while the Pull request is active, including after download.
              The original start request takes effect after Push completes or the Pull request is deleted
        """

    @pytest.mark.manual
    def test_offline_backups_recover_from_interrupted_preparation(self):
        """
        Test that the original offline backup resumes after interrupted preparation. [TS-CNV-96511-007]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped CBT-enabled source VM with test data on disk

        Steps:
            1. Request an offline backup
            2. Restart the export pod during backup preparation
            3. Read the backup data from the original request
            4. For Pull, check the downloaded data before deleting the original request

        Expected:
            - The original request resumes and completes with the source VM's test data
        """

    @pytest.mark.manual
    def test_safe_retry_after_interrupted_offline_push_backups(self):
        """
        [NEGATIVE] Test that a failed or cancelled Push backup can be retried offline. [TS-CNV-96511-008]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - interruption: [write_failure, cancellation]

        Preconditions:
            - Stopped CBT-enabled source VM
            - Recorded checkpoint from a completed Push backup

        Steps:
            1. Request an offline incremental Push backup
            2. Fail the write or cancel the request while the backup is writing
            3. Read the current checkpoint after the request ends
            4. Restore normal writes in the write-failure case
            5. Start and stop the source VM
            6. Retry the offline incremental backup

        Expected:
            - The prior checkpoint stays current, the VM starts, and the retry completes from that checkpoint
        """

    @pytest.mark.manual
    def test_source_deletion_aborts_offline_backups_without_blocking_removal(self):
        """
        [NEGATIVE] Test that deleting the source VM aborts its offline backup. [TS-CNV-96511-009]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped source VM that has run with CBT enabled

        Steps:
            1. Request an offline backup
            2. Delete the source VM while the backup is active

        Expected:
            - The backup aborts and the source VM is deleted
        """

    @pytest.mark.manual
    def test_disks_with_usable_history_remain_incremental(self):
        """
        Test that disks with usable history remain incremental. [TS-CNV-96511-012]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped CBT-enabled source VM with two initialized writable disks
            - One disk with a usable checkpoint and new test data since that checkpoint
            - One disk with test data and no usable checkpoint

        Steps:
            1. Request an offline incremental backup
            2. Read each disk's reported backup type and data

        Expected:
            - The disk with a usable checkpoint reports Incremental and contains only its changes
              since that checkpoint. The other disk reports Full and contains all its data
        """

    @pytest.mark.manual
    def test_full_fallback_for_eligible_disks_without_usable_history(self):
        """
        Test that an offline increment copies disks without usable checkpoints in full. [TS-CNV-96511-013]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]
            - disk_history: [new_disk_without_checkpoint, unusable_checkpoint]

        Preconditions:
            - Stopped CBT-enabled source VM with a prior backup checkpoint
            - Writable, CBT-initialized disk with test data
            - Test disk is new with no checkpoint or has an unusable checkpoint

        Steps:
            1. Request an offline incremental backup
            2. Read the disk's reported backup type and data

        Expected:
            - The disk without a usable checkpoint reports Full and contains all its data
        """

    @pytest.mark.manual
    def test_offline_backups_identify_unavailable_eligible_disks(self):
        """
        [NEGATIVE] Test that offline backup reports an unavailable disk and omits its data. [TS-CNV-96511-014]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]
            - source_os:
                - Linux
                - Windows Server 2022 [Markers: tier3, windows]

        Preconditions:
            - Stopped CBT-enabled source VM with the selected guest OS
            - For the Windows variant, the source VM has persistent vTPM and EFI
            - An eligible disk containing test data

        Steps:
            1. Make the eligible disk unavailable while it is still configured on the source VM
            2. Request an offline backup
            3. Check the reported disk list and any backup data written to the Push target PVC or retrieved via Pull

        Expected:
            - The backup reports the unavailable disk and omits its data
        """

    @pytest.mark.manual
    def test_pull_expiry_preserves_checkpoint_and_allows_start(self):
        """
        [NEGATIVE] Test that expired offline pulls preserve history and release startup. [TS-CNV-96511-019]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Preconditions:
            - Stopped CBT-enabled source VM
            - Recorded checkpoint from a completed backup

        Steps:
            1. Request an incremental Pull backup
            2. Wait for the backup export to become ready
            3. Wait for the request to expire without downloading the data
            4. Read the current checkpoint
            5. Try to start the source VM

        Expected:
            - The backup expires with a failure, the prior checkpoint stays current, and the VM starts
        """

    @pytest.mark.manual
    def test_checkpoint_reused_after_live_migration(self):
        """
        Test that an offline checkpoint stays usable after VM start, live migration and shutdown. [TS-CNV-96511-020]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped CBT-enabled source VM with storage that supports live migration
            - Checkpoint from a completed offline backup in the selected mode

        Steps:
            1. Start the source VM
            2. Live migrate it to another node and wait for migration to finish
            3. Write new test data and stop the VM
            4. Take an incremental backup and read its data

        Expected:
            - The backup is incremental, uses the pre-migration checkpoint, and contains the new test data
        """

    @pytest.mark.manual
    def test_offline_backup_fails_with_disk_added_to_stopped_vm(self):
        """
        [NEGATIVE] Test that a disk added while stopped needs CBT initialization. [TS-CNV-96511-027]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped CBT-enabled source VM
            - Original disk with a recorded checkpoint and new test data since that checkpoint
            - New writable PVC-backed disk with test data, still uninitialized for CBT

        Steps:
            1. Attach the new disk to the stopped VM
            2. Request an incremental backup
            3. Read the current checkpoint after the backup fails
            4. Start and stop the VM with CBT enabled
            5. Retry the incremental backup
            6. Read each disk's reported backup type and data

        Expected:
            - The failed backup preserves the checkpoint. The retry backs up the new disk as Full with all
              its data and the original disk as Incremental with only changes since its checkpoint
        """

    @pytest.mark.manual
    def test_offline_backup_fails_with_disk_made_writable_on_stopped_vm(self):
        """
        [NEGATIVE] Test that a disk made writable while stopped needs CBT initialization. [TS-CNV-96511-028]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped CBT-enabled source VM
            - Original disk with a recorded checkpoint and new test data since that checkpoint
            - Read-only PVC-backed disk with test data, still uninitialized for CBT

        Steps:
            1. Make the read-only disk writable while the VM is stopped
            2. Request an incremental backup
            3. Read the current checkpoint after the backup fails
            4. Start and stop the VM with CBT enabled
            5. Retry the incremental backup
            6. Read each disk's reported backup type and data

        Expected:
            - The failed backup preserves the checkpoint. The retry backs up the newly writable disk as Full
              with all its data and the original disk as Incremental with only changes since its checkpoint
        """

    @pytest.mark.manual
    def test_offline_backup_defers_windows_vm_start(self):
        """
        Test that Windows startup waits for offline backup completion. [TS-CNV-96511-029]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Markers:
            - tier3
            - windows

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped Windows Server 2022 source VM that has run with CBT enabled

        Steps:
            1. Request an offline backup
            2. Wait for Push to begin writing or for the Pull export to become ready
            3. Request VM startup and read the VM state
            4. For Pull, download the backup data and read the VM state again
            5. Wait for Push to complete or delete the Pull request
            6. Wait for the VM to start

        Expected:
            - The VM stays stopped during Push writes or while the Pull request is active, including after download.
              The original start request takes effect after Push completes or the Pull request is deleted
        """


class TestConcurrentOfflineBackups:
    """Concurrent backups of stopped and running VMs."""

    __test__ = False

    @pytest.mark.manual
    def test_concurrent_backups_preserve_per_vm_data(self):
        """
        Test that concurrent backups preserve per-VM data. [TS-CNV-96511-018]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Markers:
            - tier3
            - windows
            - high_resource_vm
            - special_infra

        Parametrize:
            - backup_mode: [Push, Pull]
            - fleet_state: [all_stopped, three_stopped_two_running]

        Preconditions:
            - Three running Windows VMs and two running Linux VMs on ODF with CBT enabled
            - Different test data and a dedicated target or scratch PVC for each VM

        Steps:
            1. Stop all five VMs, or stop three and leave two running for the mixed run
            2. Submit all five backup requests together
            3. Read the backup data for each VM

        Expected:
            - All five backups complete and each contains the test data from its own source VM
        """
