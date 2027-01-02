"""CBT feature-local constants."""

CBT_TEST_DATA: str = "cbt-backup-test-data-content"
# On the root filesystem. /tmp may be tmpfs and would be empty after the restored VM boots.
CBT_BOOT_DISK_TEST_DATA_FILE: str = "/var/tmp/cbt-test-data.txt"
CBT_WINDOWS_BOOT_DISK_TEST_DATA_FILE: str = "C:/cbt-test-data.txt"
CBT_INCREMENTAL_TEST_DATA_FILE: str = "/var/tmp/cbt-incremental-{index}-test-data.txt"
CBT_WINDOWS_INCREMENTAL_TEST_DATA_FILE: str = "C:/cbt-incremental-{index}-test-data.txt"
CBT_WINDOWS_VERSION: str = "2022"
CBT_WINDOWS_PERSISTENT_DEVICE_PARAMS: dict[str, bool] = {"persistent": True}
CBT_ENABLED_LABEL: dict[str, str] = {"changedBlockTracking": "true"}
CBT_BACKUP_TYPE_FULL: str = "Full"
CBT_BACKUP_TYPE_INCREMENTAL: str = "Incremental"
CBT_BACKUP_CONDITION_FAILED: str = "Failed"
CBT_DATA_DISK_SIZE: str = "1Gi"
CBT_DATA_DISK_TEST_DATA: str = "cbt-data-disk-test-data-content"
CBT_MULTI_DISK_DATA_DISK_COUNT: int = 2
CBT_BACKUP_CHAIN_INCREMENTAL_COUNT: int = 3
# Filesystem restore PVC headroom. ext4 reserves 5% for root and the restore pod is non-root.
CBT_FILESYSTEM_RESTORE_HEADROOM_PERCENT: int = 6
CBT_FILESYSTEM_RESTORE_MIN_HEADROOM_GIB: int = 1
CBT_BACKUP_DIR: str = "/backup"
CBT_TARGET_VOLUME_NAME: str = "target-disk"
CBT_TARGET_MOUNT_PATH: str = "/target"
CBT_TARGET_DEVICE_PATH: str = "/dev/target-disk"
CBT_BACKUP_PVC_VOLUME_NAME: str = "backup-src"
CBT_RESTORE_WORK_VOLUME_NAME: str = "restore-work"
CBT_RESTORE_WORK_MOUNT_PATH: str = "/work"
CBT_PULL_CA_VOLUME_NAME: str = "pull-ca"
CBT_PULL_CA_MOUNT_PATH: str = "/pull-ca"
CBT_PULL_CA_CERT_PATH: str = "/pull-ca/ca.crt"
CBT_PULL_TOKEN_VOLUME_NAME: str = "pull-token"
CBT_PULL_TOKEN_MOUNT_PATH: str = "/pull-token"
CBT_PULL_TOKEN_PATH: str = "/pull-token/token"
# Data reads are capped so one request stays bounded. Map requests omit the length.
CBT_PULL_COLLECT_CHUNK_BYTES: int = 256 * 1024 * 1024
CBT_PULL_DOWNLOAD_BATCH_SIZE: int = 32
# A full pull map smaller than this did not return the boot disk.
CBT_PULL_FULL_BACKUP_MIN_BYTES: int = 100 * 1024 * 1024
CBT_PULL_UNALLOCATED_EXTENT_TOKENS: frozenset[str] = frozenset({"hole", "zero"})
CBT_CONCURRENT_VM_COUNT: int = 5
CBT_CONCURRENT_INCREMENTAL_COUNT: int = 3
