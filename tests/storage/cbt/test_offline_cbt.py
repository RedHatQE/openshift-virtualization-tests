"""
Offline CBT backup and restore tests.

STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md
Jira: https://redhat.atlassian.net/browse/CNV-96511

Preconditions:
    - IncrementalBackup.OfflineIncrementalBackup feature gates enabled
    - CBT label selectors configured and namespace opted in to CBT
    - Backup tracker for each source VM in checkpoint-based tests
    - Target PVC for Push or scratch PVC for Pull

Use separate requests and backup histories for Push and Pull.
For Push, keep the images on the target PVC after the backup completes.
For Pull, save the disk data over trusted HTTPS and record any needed backup status.
Delete the Pull request after retrieval to complete the backup.
"""

import pytest


class TestOfflineBackupRecovery:
    """
    Restore and checkpoint continuity for Linux and Windows VMs.

    Parametrize:
        - backup_mode: [Push, Pull]
    """

    __test__ = False

    @pytest.mark.manual
    def test_bootable_linux_recovery_with_changed_data_between_checkpoints(self):
        """
        Test that each offline backup point restores a Linux VM with matching data. [TS-CNV-96511-003]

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
            6. Read the saved backup type for the disk with test data at each point
            7. Restore the disks for each point from the full backup and all increments up to that point
            8. Start each restored VM and read its test data checksum

        Expected:
            - The disk with test data reports Full for the baseline and Incremental for both later points.
              Each restored VM boots with the checksum recorded for its backup point
        """

    @pytest.mark.manual
    def test_linux_recovery_rejects_chain_with_missing_increment(self):
        """
        [NEGATIVE] Test that a Linux restore fails when an increment is missing. [TS-CNV-96511-003]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Preconditions:
            - Full offline backup and two successive increments saved for a Linux VM

        Steps:
            1. Leave out the first increment
            2. Try to restore the second incremental point

        Expected:
            - Restore validation rejects the chain with the missing increment
        """

    @pytest.mark.manual
    def test_windows_offline_recovery_integrity(self):
        """
        Test that an offline Windows restore preserves guest data, vTPM, and EFI. [TS-CNV-96511-004]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Markers:
            - tier3
            - windows
            - high_resource_vm
            - special_infra

        Preconditions:
            - Running Windows Server 2022 source VM with CBT, persistent vTPM, and EFI
            - Test data on persistent guest storage
            - No prior backup history

        Steps:
            1. Record the test data checksum
            2. Stop the source VM and take a full backup
            3. Start the source VM and save an online backup
            4. Write new test data and record its checksum
            5. Stop the source VM and take an increment from the online checkpoint
            6. Start the source VM, write new test data, and record its checksum
            7. Stop the source VM and take an increment from the checkpoint in step 5
            8. Read the saved backup type for the disk with test data at each offline point
            9. Restore the disks for each offline point using its full backup and required increments
            10. Start each restored VM and check its checksum, persistent vTPM, and EFI

        Expected:
            - The disk with test data reports Full for the offline baseline and Incremental for both offline increments.
              Each restored VM boots with the matching source checksum and retains persistent vTPM and EFI
        """

    @pytest.mark.manual
    def test_windows_recovery_rejects_incomplete_backups(self):
        """
        [NEGATIVE] Test that a Windows restore fails when backup data is missing. [TS-CNV-96511-004]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Markers:
            - tier3
            - windows
            - high_resource_vm
            - special_infra

        Parametrize:
            - missing_data: [required_increment, unavailable_disk]

        Preconditions:
            - Stopped Windows Server 2022 source VM with CBT enabled, persistent vTPM, and EFI
            - Full offline backup and two increments saved for the missing-increment case
            - One eligible disk unavailable for the missing-disk case

        Steps:
            1. Prepare the incomplete backup for the selected case:
               - Missing increment: Leave out the first increment from the second backup point
               - Unavailable disk: Take an offline backup with one eligible disk unavailable
            2. Try to restore the incomplete point using the available data and disk status

        Expected:
            - Restore validation rejects the backup point when a required increment or disk is missing
        """

    @pytest.mark.manual
    def test_online_checkpoints_support_offline_increments_across_backup_modes(self):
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
    def test_offline_recovery_integrity_on_supported_non_default_storage(self):
        """
        Test that offline backups can be restored on a supported non-default CSI backend. [TS-CNV-96511-022]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Markers:
            - tier3
            - special_infra

        Preconditions:
            - Running Linux source VM with CBT enabled
            - Supported non-default CSI backend such as Trident for the source and restored disks
            - Test data on persistent guest storage

        Steps:
            1. Record the test data checksum
            2. Stop the source VM and take a full backup
            3. Start the source VM, write new test data, and record its checksum
            4. Stop the source VM and take an incremental backup
            5. Repeat steps 3 and 4 for a second increment
            6. Read the saved backup type for the disk with test data at each point
            7. Restore the VM disks for each backup point onto the same CSI backend
            8. Start each restored VM and read its test data checksum

        Expected:
            - The disk with test data reports Full for the baseline and Incremental for both later points.
              Each restored VM boots on the non-default backend with the checksum for its backup point
        """

    @pytest.mark.manual
    def test_recovery_on_non_default_storage_rejects_chain_with_missing_increment(self):
        """
        [NEGATIVE] Test that a restore on non-default storage fails when an increment is missing. [TS-CNV-96511-022]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Markers:
            - tier3
            - special_infra

        Preconditions:
            - Linux source VM on a supported non-default CSI backend such as Trident
            - Full offline backup and two successive increments saved

        Steps:
            1. Leave out the first increment
            2. Try to restore the second incremental point onto the same CSI backend

        Expected:
            - Restore validation rejects the chain with the missing increment
        """


class TestOfflineBackupLifecycle:
    """VM operations, disk eligibility, and checkpoint handling during offline backup."""

    __test__ = False

    @pytest.mark.manual
    def test_linux_startup_waits_for_offline_backup_completion(self):
        """
        Test that Linux startup waits for offline backup completion. [TS-CNV-96511-006]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped Linux source VM that has run with CBT enabled

        Steps:
            1. Request an offline backup
            2. Try to start the VM during Push writes or while the Pull request is active
            3. For Pull, download the backup data and try to start the VM again
            4. Wait for Push to complete or delete the Pull request
            5. Start the VM again

        Expected:
            - Startup is blocked during Push writes and while the Pull request exists, even after download.
              The VM starts once Push completes or the Pull request is deleted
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
        [NEGATIVE] Test that offline backup reports an eligible disk it cannot read. [TS-CNV-96511-014]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped CBT-enabled source VM
            - One eligible disk unavailable to the backup

        Steps:
            1. Request an offline backup
            2. Read the reported disk list and collect any available backup data
            3. Try to restore the VM using that list and data

        Expected:
            - The backup reports the unavailable disk and restore validation rejects the incomplete backup
        """

    @pytest.mark.manual
    def test_rollback_aborts_offline_backups_and_releases_vm_operations(self):
        """
        [NEGATIVE] Test that rollback aborts the offline backup and lets VM operations resume. [TS-CNV-96511-016]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped source VM that has run with CBT enabled
            - Cluster with a supported rollback path

        Steps:
            1. Request an offline backup
            2. Start rollback while the backup is active
            3. Start the source VM after rollback completes
            4. Submit a new backup request

        Expected:
            - Rollback aborts the active backup. The VM starts and a new backup request is accepted
        """

    @pytest.mark.manual
    def test_expired_offline_pulls_preserve_history_and_release_startup(self):
        """
        [NEGATIVE] Test that expired offline pulls preserve history and release startup. [TS-CNV-96511-019]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Preconditions:
            - Stopped CBT-enabled source VM
            - Recorded checkpoint from a completed backup

        Steps:
            1. Request an incremental Pull backup
            2. Wait for it to expire without downloading the data
            3. Read the current checkpoint
            4. Try to start the source VM

        Expected:
            - The backup expires with a failure, the prior checkpoint stays current, and the VM starts
        """

    @pytest.mark.manual
    def test_offline_checkpoints_survive_restart_migration_and_shutdown(self):
        """
        Test that offline checkpoints survive restart, migration and shutdown. [TS-CNV-96511-020]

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
    def test_offline_backup_fails_after_adding_writable_disk_to_stopped(self):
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
    def test_offline_backup_fails_after_switching_untracked_disk_from_read(self):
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
    def test_windows_startup_waits_for_offline_backup_completion(self):
        """
        Test that Windows startup waits for offline backup completion. [TS-CNV-96511-029]

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-storage/cbt/cbt-offline-support.md

        Markers:
            - tier3
            - windows
            - high_resource_vm
            - special_infra

        Parametrize:
            - backup_mode: [Push, Pull]

        Preconditions:
            - Stopped Windows Server 2022 source VM that has run with CBT enabled

        Steps:
            1. Request an offline backup
            2. Try to start the VM during Push writes or while the Pull request is active
            3. For Pull, download the backup data and try to start the VM again
            4. Wait for Push to complete or delete the Pull request
            5. Start the VM again

        Expected:
            - Startup is blocked during Push writes and while the Pull request exists, even after download.
              The VM starts once Push completes or the Pull request is deleted
        """


class TestOfflineBackupSecurityAndScale:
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
