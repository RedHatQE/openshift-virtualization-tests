"""Storage settings and commands for the shared iSCSI LUN test."""

SHARED_LUNS = {"scsi-lun1": "50Gi", "scsi-lun2": "70Gi"}
TRIDENT_ISCSI_STORAGE_CLASS = "trident-csi-iscsi"
TRIDENT_CSI_PROVISIONER = "csi.trident.netapp.io"
PERSISTENT_RESERVATION_CONFIGURATION = "persistentReservationConfiguration"
WINDOWS_SERVER_2019 = "2019"
WINDOWS_SERVER_2025 = "2025"
WINDOWS_2K19_PREFERENCE = "windows.2k19"
WINDOWS_2K25_PREFERENCE = "windows.2k25"
WINDOWS_VMS = {
    "vm-wsc1": (WINDOWS_SERVER_2025, WINDOWS_2K25_PREFERENCE),
    "vm-wsc2": (WINDOWS_SERVER_2019, WINDOWS_2K19_PREFERENCE),
    "vm-wsc3": (WINDOWS_SERVER_2019, WINDOWS_2K19_PREFERENCE),
}
WINDOWS_MEMORY = "16Gi"
WINDOWS_CPU_CORES = 2
# The Windows Server preference validates CPU topology and requires an explicit socket count.
WINDOWS_CPU_SOCKETS = 1
WINDOWS_ROOT_DISK_BUS = "sata"
MANAGEMENT_NETWORK = "default"
MASQUERADE_INTERFACE = "masquerade"
SHARED_DISK_CACHE = "none"
SHARED_DISK_ERROR_POLICY = "report"

ISCSID_STATUS_COMMAND = "systemctl is-active iscsid.service iscsid.socket"
MULTIPATHD_STATUS_COMMAND = "systemctl is-active multipathd.service"
SYSTEMD_ACTIVE_STATE = "active"
MULTIPATH_CONFIG_COMMAND = "multipathd show config"
MULTIPATH_DEFAULTS_PATTERN = r"(?m)^defaults[ \t]*\{([^}]*)\}"
MULTIPATH_FIND_DISABLED_PATTERN = r'(?m)^[ \t]+find_multipaths[ \t]+"?(?:no|off)"?[ \t]*$'
MULTIPATH_RESERVATION_KEY_FILE_PATTERN = r'(?m)^[ \t]+reservation_key[ \t]+"?file"?[ \t]*$'

VIRT_LAUNCHER_COMPUTE_CONTAINER = "compute"
LIBVIRT_USER_DISK_ALIAS_PREFIX = "ua-"
MULTIPATH_UUID_PREFIX = "mpath-"
BLOCK_DEVICE_NUMBER_SEPARATOR = ":"
MULTIPATH_FIELD_SEPARATOR = "|"
HEALTHY_ISCSI_PATH = ("scsi:iscsi", "active", "running", "ready")
BLOCK_DEVICE_NUMBER_COMMAND = ("stat", "-L", "-c", "%t:%T")
MULTIPATH_UUID_COMMAND = "cat /sys/dev/block/{major}:{minor}/dm/uuid"
# WWID, path device, protocol, device-mapper state, device state, checker state.
_MULTIPATH_PATH_FORMAT = MULTIPATH_FIELD_SEPARATOR.join(("%w", "%d", "%P", "%t", "%o", "%T"))
MULTIPATH_PATHS_COMMAND = f'multipathd show paths raw format "{_MULTIPATH_PATH_FORMAT}"'

WINDOWS_LUN_INVENTORY_SCRIPT = (
    "$disks = @(Get-Disk | Where-Object { -not $_.IsBoot -and -not $_.IsSystem } | Select-Object Size,UniqueId);"
    " ConvertTo-Json -InputObject $disks -Compress"
)
