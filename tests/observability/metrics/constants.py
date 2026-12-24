KUBEVIRT_SSP_TEMPLATE_VALIDATOR_REJECTED_INCREASE = "kubevirt_ssp_template_validator_rejected_increase"

KUBEVIRT_CONSOLE_ACTIVE_CONNECTIONS_BY_VMI = "kubevirt_console_active_connections{{vmi='{vm_name}'}}"
KUBEVIRT_VNC_ACTIVE_CONNECTIONS_BY_VMI = "kubevirt_vnc_active_connections{{vmi='{vm_name}'}}"

GO_VERSION_STR = "goversion"
KUBE_VERSION_STR = "kubeversion"
KUBEVIRT_VMI_FILESYSTEM_BYTES = (
    "kubevirt_vmi_filesystem_{capacity_or_used}_bytes{{kubernetes_vmi_label_kubevirt_io_domain='{vm_name}'}}"
)
KUBEVIRT_VMI_FILESYSTEM_BYTES_WITH_MOUNT_POINT = (
    "kubevirt_vmi_filesystem_{capacity_or_used}_bytes{{kubernetes_vmi_label_kubevirt_io_domain='{vm_name}', "
    "mount_point='{mountpoint}'}}"
)
KUBEVIRT_VMI_INFO = "kubevirt_vmi_info{{name='{vm_name}'}}"
KUBEVIRT_VM_INFO = "kubevirt_vm_info{{name='{vm_name}'}}"
KUBEVIRT_VMI_MEMORY_UNUSED_BYTES_JOIN_VM_INFO_BY_UID = (
    "kubevirt_vmi_memory_unused_bytes{{name='{vm_name}', namespace='{namespace}'}} "
    "* on(namespace,name) group_left(uid) "
    "kubevirt_vm_info{{name='{vm_name}', namespace='{namespace}'}}"
)
KUBEVIRT_VM_INFO_BY_UID = "kubevirt_vm_info{{uid='{uid}'}}"
KUBEVIRT_VMI_STATUS_ADDRESSES = "kubevirt_vmi_status_addresses{{name='{vm_name}'}}"
KUBEVIRT_VMI_MIGRATION_DATA_PROCESSED_BYTES = "kubevirt_vmi_migration_data_processed_bytes{{name='{vm_name}'}}"
KUBEVIRT_VMI_MIGRATION_DATA_REMAINING_BYTES = "kubevirt_vmi_migration_data_remaining_bytes{{name='{vm_name}'}}"
KUBEVIRT_VMI_MIGRATION_MEMORY_TRANSFER_RATE_BYTES = (
    "kubevirt_vmi_migration_memory_transfer_rate_bytes{{name='{vm_name}'}}"
)
KUBEVIRT_VMI_MIGRATION_DIRTY_MEMORY_RATE_BYTES = "kubevirt_vmi_migration_dirty_memory_rate_bytes{{name='{vm_name}'}}"
KUBEVIRT_VM_DISK_ALLOCATED_SIZE_BYTES = "kubevirt_vm_disk_allocated_size_bytes{{name='{vm_name}'}}"
KUBEVIRT_VMI_MIGRATION_DATA_TOTAL_BYTES = "kubevirt_vmi_migration_data_total_bytes{{name='{vm_name}'}}"
KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_SUM_SUCCEEDED = (
    "kubevirt_vmi_phase_transition_time_from_deletion_seconds_sum{phase='Succeeded'}"
)
SUM_KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_BUCKET_SUCCEEDED = (
    "sum(kubevirt_vmi_phase_transition_time_from_deletion_seconds_bucket{phase='Succeeded'})"
)
KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_COUNT_SUCCEEDED = (
    "kubevirt_vmi_phase_transition_time_from_deletion_seconds_count{phase='Succeeded'}"
)
KUBEVIRT_VM_CREATED_BY_POD_TOTAL = "sum(kubevirt_vm_created_by_pod_total{{namespace='{namespace}'}})"
BINDING_NAME = "binding_name"
BINDING_TYPE = "binding_type"
KUBEVIRT_VMI_GUEST_LOAD_METRIC = "kubevirt_vmi_guest_load"
GUEST_LOAD_TIME_PERIODS = [
    f"{KUBEVIRT_VMI_GUEST_LOAD_METRIC}_1m",
    f"{KUBEVIRT_VMI_GUEST_LOAD_METRIC}_5m",
    f"{KUBEVIRT_VMI_GUEST_LOAD_METRIC}_15m",
]

KUBEVIRT_VMI_NODE_CPU_AFFINITY = "kubevirt_vmi_node_cpu_affinity{{kubernetes_vmi_label_kubevirt_io_domain='{vm_name}'}}"
KUBEVIRT_VMI_SYNC_TOTAL = "kubevirt_vmi_sync_total{{name='{vm_name}'}}"
KUBEVIRT_VMI_MIGRATION_START_TIME_SECONDS = "kubevirt_vmi_migration_start_time_seconds{{name='{vm_name}'}}"
KUBEVIRT_VMI_MIGRATION_END_TIME_SECONDS = "kubevirt_vmi_migration_end_time_seconds{{name='{vm_name}'}}"
MIGRATION_METRICS = [
    KUBEVIRT_VMI_MIGRATION_DATA_PROCESSED_BYTES,
    KUBEVIRT_VMI_MIGRATION_DATA_REMAINING_BYTES,
    KUBEVIRT_VMI_MIGRATION_MEMORY_TRANSFER_RATE_BYTES,
    KUBEVIRT_VMI_MIGRATION_DIRTY_MEMORY_RATE_BYTES,
    KUBEVIRT_VMI_MIGRATION_DATA_TOTAL_BYTES,
    KUBEVIRT_VMI_MIGRATION_START_TIME_SECONDS,
    KUBEVIRT_VMI_MIGRATION_END_TIME_SECONDS,
]
METRICS_WITH_CNV_97013_BUG = [
    KUBEVIRT_VMI_MIGRATION_MEMORY_TRANSFER_RATE_BYTES,
    KUBEVIRT_VMI_MIGRATION_DIRTY_MEMORY_RATE_BYTES,
]
