"""Inspect shared SCSI LUNs on the workers and in Windows guests."""

from __future__ import annotations

from json import loads
from re import search
from typing import TYPE_CHECKING, Any

from ocp_resources.node import Node

from tests.storage.wsfc.constants import (
    BLOCK_DEVICE_NUMBER_COMMAND,
    BLOCK_DEVICE_NUMBER_SEPARATOR,
    HEALTHY_ISCSI_PATH,
    ISCSID_STATUS_COMMAND,
    LIBVIRT_USER_DISK_ALIAS_PREFIX,
    MANAGEMENT_NETWORK,
    MULTIPATH_CONFIG_COMMAND,
    MULTIPATH_DEFAULTS_PATTERN,
    MULTIPATH_FIELD_SEPARATOR,
    MULTIPATH_FIND_DISABLED_PATTERN,
    MULTIPATH_PATHS_COMMAND,
    MULTIPATH_RESERVATION_KEY_FILE_PATTERN,
    MULTIPATH_UUID_COMMAND,
    MULTIPATH_UUID_PREFIX,
    MULTIPATHD_STATUS_COMMAND,
    SHARED_DISK_CACHE,
    SHARED_DISK_ERROR_POLICY,
    SYSTEMD_ACTIVE_STATE,
    VIRT_LAUNCHER_COMPUTE_CONTAINER,
    WINDOWS_LUN_INVENTORY_SCRIPT,
)
from utilities.constants.storage import HOTPLUG_DISK_SCSI_BUS
from utilities.constants.virt import DV_DISK
from utilities.infra import ExecCommandOnPod
from utilities.virt import VirtualMachineForTests
from utilities.windows import run_powershell_commands

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.pod import Pod


class WindowsVmWithSharedLuns(VirtualMachineForTests):
    """Build a Windows VM with shared SCSI LUNs and the standard VM configuration."""

    def __init__(self, shared_lun_names: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.shared_lun_names = shared_lun_names

    def to_dict(self) -> None:
        """Attach the shared LUNs after the wrapper builds the VM spec."""
        super().to_dict()
        template_spec = self.res["spec"]["template"]["spec"]
        template_spec.setdefault("networks", []).append({"name": MANAGEMENT_NETWORK, "pod": {}})
        disks = template_spec["domain"]["devices"]["disks"]
        volumes = template_spec["volumes"]
        root_disk = next(disk for disk in disks if disk["name"] == DV_DISK)
        root_disk["bootOrder"] = 1
        for name in self.shared_lun_names:
            disks.append({
                "name": name,
                "lun": {"bus": HOTPLUG_DISK_SCSI_BUS, "reservation": True},
                "shareable": True,
                "cache": SHARED_DISK_CACHE,
                "errorPolicy": SHARED_DISK_ERROR_POLICY,
            })
            volumes.append({"name": name, "persistentVolumeClaim": {"claimName": name}})


def verify_iscsi_worker_prerequisites(worker: Node, utility_pods: list[Pod]) -> None:
    """Require multipathd and either iscsid.service or iscsid.socket to be active.

    The effective multipath defaults must disable find_multipaths and use
    reservation_key file for SCSI persistent reservations.

    Args:
        worker: Node where the VM will use the shared LUNs.
        utility_pods: Pods used to inspect the worker's services and configuration.
    """
    executor = ExecCommandOnPod(utility_pods=utility_pods, node=worker)
    multipathd_state = executor.exec(command=MULTIPATHD_STATUS_COMMAND, ignore_rc=True)
    assert multipathd_state == SYSTEMD_ACTIVE_STATE, (
        f"{worker.name}: multipathd.service must be active, got {multipathd_state!r}"
    )
    # RHCOS can start iscsid on demand through its systemd socket.
    iscsid_states = executor.exec(command=ISCSID_STATUS_COMMAND, ignore_rc=True).splitlines()
    assert SYSTEMD_ACTIVE_STATE in iscsid_states, (
        f"{worker.name}: iscsid.service or iscsid.socket must be active, got {iscsid_states}"
    )

    config = executor.exec(command=MULTIPATH_CONFIG_COMMAND)
    defaults_match = search(pattern=MULTIPATH_DEFAULTS_PATTERN, string=config)
    assert defaults_match, f"{worker.name}: multipathd show config did not report a defaults section, got {config!r}"
    defaults = defaults_match.group(1)
    assert search(pattern=MULTIPATH_FIND_DISABLED_PATTERN, string=defaults), (
        f"{worker.name}: set find_multipaths no in the multipath defaults for Trident iSCSI, got {defaults!r}"
    )
    assert search(pattern=MULTIPATH_RESERVATION_KEY_FILE_PATTERN, string=defaults), (
        f"{worker.name}: set reservation_key file in the multipath defaults for SCSI Persistent Reservations, got {defaults!r}"
    )


def _get_vm_lun_device(vm: VirtualMachineForTests, lun_name: str, admin_client: DynamicClient) -> tuple[str, int, int]:
    """Locate a guest LUN's block device through the virt-launcher pod.

    Args:
        vm: VM with the shared LUN attached.
        lun_name: Disk and volume name in the VM spec.
        admin_client: Client used to access virt-launcher and libvirt.

    Returns:
        Worker name and the device's major and minor numbers.

    Raises:
        NotFoundError: A Kubernetes resource needed to look up the LUN is missing.
        ResourceNotFoundError: The wrapper could not find the virt-launcher pod.
        LookupError: The node name, block source, or device number is missing or invalid.
    """
    context = f"VM {vm.name}, LUN {lun_name}"
    vmi = vm.vmi
    node_name = (vmi.instance.get("status") or {}).get("nodeName")
    if not node_name:
        raise LookupError(f"{context}: VMI does not report a node name")

    pod = vmi.get_virt_launcher_pod(privileged_client=admin_client)
    xml = vmi.get_xml_dict(privileged_client=admin_client)

    devices = (xml.get("domain") or {}).get("devices") or {}
    disks = devices.get("disk") or []
    if isinstance(disks, dict):
        disks = [disks]
    alias = f"{LIBVIRT_USER_DISK_ALIAS_PREFIX}{lun_name}"
    sources = [
        (disk.get("source") or {}).get("@dev")
        for disk in disks
        if ((disk or {}).get("alias") or {}).get("@name") == alias
    ]
    if len(sources) != 1 or not sources[0]:
        raise LookupError(f"{context}: expected one libvirt block source for {alias}, got {sources}")
    source = sources[0]

    # stat %t:%T prints hexadecimal major:minor numbers. The worker's sysfs path uses decimal.
    device = pod.execute(
        command=[*BLOCK_DEVICE_NUMBER_COMMAND, source], container=VIRT_LAUNCHER_COMPUTE_CONTAINER
    ).strip()
    try:
        major, minor = (int(part, base=16) for part in device.split(BLOCK_DEVICE_NUMBER_SEPARATOR))
    except ValueError as error:
        raise LookupError(f"{context}: could not read a device number for {source}: {device!r}") from error

    return node_name, major, minor


def verify_vm_lun_multipath(
    vm: VirtualMachineForTests,
    lun_name: str,
    admin_client: DynamicClient,
    utility_pods: list[Pod],
) -> str:
    """Verify that the attached LUN has at least two healthy iSCSI paths.

    Args:
        vm: VM with the shared LUN attached.
        lun_name: Disk and volume name in the VM spec.
        admin_client: Client used to look up the VM's worker and launcher.
        utility_pods: Pods used to read the worker's device and multipath state.

    Returns:
        WWID of the attached multipath LUN.

    Raises:
        NotFoundError: A Kubernetes resource needed to inspect the LUN is missing.
        ResourceNotFoundError: The wrapper could not find the virt-launcher pod.
        UtilityPodNotFoundError: No utility pod is available on the worker.
        LookupError: A value needed to identify the device is missing or invalid.
    """
    context = f"VM {vm.name}, LUN {lun_name}"
    node_name, major, minor = _get_vm_lun_device(vm=vm, lun_name=lun_name, admin_client=admin_client)
    worker = Node(client=admin_client, name=node_name)
    executor = ExecCommandOnPod(utility_pods=utility_pods, node=worker)
    uuid = executor.exec(command=MULTIPATH_UUID_COMMAND.format(major=major, minor=minor))
    if not uuid:
        raise LookupError(f"{context}: device {major}:{minor} has an empty device-mapper UUID on {node_name}")
    assert uuid.startswith(MULTIPATH_UUID_PREFIX), (
        f"{context} on {node_name}: device {major}:{minor} is not a multipath map: {uuid!r}"
    )
    paths = executor.exec(command=MULTIPATH_PATHS_COMMAND)
    wwid = uuid.removeprefix(MULTIPATH_UUID_PREFIX)

    lun_paths = [
        line.split(MULTIPATH_FIELD_SEPARATOR)
        for line in paths.splitlines()
        if line.startswith(f"{wwid}{MULTIPATH_FIELD_SEPARATOR}")
    ]
    healthy_paths = {
        device
        for _, device, protocol, dm_state, device_state, checker_state in lun_paths
        if (protocol, dm_state, device_state, checker_state) == HEALTHY_ISCSI_PATH
    }
    assert len(healthy_paths) >= 2, (
        f"{vm.name} on {worker.name}: expected at least two healthy iSCSI paths for {wwid}, got {lun_paths}"
    )
    return wwid


def windows_lun_ids(vm: VirtualMachineForTests, lun_sizes: dict[str, int]) -> dict[str, str]:
    """Match the Windows guest's shared disks by size.

    Args:
        vm: Windows VM with the shared LUNs attached.
        lun_sizes: Expected capacity in bytes for each shared LUN name.

    Returns:
        Windows disk unique ID for each shared LUN name.
    """
    assert len(set(lun_sizes.values())) == len(lun_sizes), (
        f"{vm.name}: shared LUN sizes must be distinct for disk matching, got {lun_sizes}"
    )
    disks = loads(s=run_powershell_commands(ssh_exec=vm.ssh_exec, script=WINDOWS_LUN_INVENTORY_SCRIPT))
    identities = {}
    for name, size in lun_sizes.items():
        matching_disks = [disk for disk in disks if disk["Size"] == size]
        assert len(matching_disks) == 1, (
            f"{vm.name}: expected one non-boot disk for {name} ({size} bytes), got {disks!r}"
        )
        identity = (matching_disks[0]["UniqueId"] or "").strip().casefold()
        assert identity, f"{vm.name}: Windows reported no UniqueId for {name}"
        identities[name] = identity
    assert len(set(identities.values())) == len(lun_sizes), f"{vm.name}: shared LUN identities must be distinct"
    return identities
