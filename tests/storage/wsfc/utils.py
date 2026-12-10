"""Inspect shared SCSI LUNs on the workers and in Windows guests."""

from __future__ import annotations

from json import loads
from re import search
from typing import TYPE_CHECKING

from kubernetes.dynamic.exceptions import NotFoundError, ResourceNotFoundError
from ocp_resources.node import Node
from paramiko import SSHException
from timeout_sampler import TimeoutSampler

from tests.storage.wsfc.constants import (
    BLOCK_DEVICE_NUMBER_COMMAND,
    BLOCK_DEVICE_NUMBER_SEPARATOR,
    HEALTHY_ISCSI_PATH,
    ISCSID_STATUS_COMMAND,
    LIBVIRT_USER_DISK_ALIAS_PREFIX,
    MULTIPATH_CONFIG_COMMAND,
    MULTIPATH_DEFAULTS_PATTERN,
    MULTIPATH_FIELD_SEPARATOR,
    MULTIPATH_FIND_DISABLED_PATTERN,
    MULTIPATH_PATHS_COMMAND,
    MULTIPATH_RESERVATION_KEY_FILE_PATTERN,
    MULTIPATH_UUID_COMMAND,
    MULTIPATH_UUID_PREFIX,
    MULTIPATHD_STATUS_COMMAND,
    SYSTEMD_ACTIVE_STATE,
    VIRT_LAUNCHER_COMPUTE_CONTAINER,
    WINDOWS_INVENTORY_SCRIPT,
)
from utilities.constants.timeouts import TIMEOUT_1MIN, TIMEOUT_5SEC, TIMEOUT_25MIN
from utilities.exceptions import UtilityPodNotFoundError
from utilities.infra import ExecCommandOnPod
from utilities.windows import run_powershell_commands

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.pod import Pod

    from utilities.virt import VirtualMachineForTests


def verify_iscsi_worker_prerequisites(worker: Node, utility_pods: list[Pod]) -> None:
    """Check iSCSI and multipath prerequisites on the worker before provisioning a LUN.

    Args:
        worker: Node where the VM will use the shared LUNs.
        utility_pods: Pods used to inspect the worker's services and configuration.

    Returns:
        None when the worker meets all prerequisites.
    """
    executor = ExecCommandOnPod(utility_pods=utility_pods, node=worker)
    assert executor.exec(command=MULTIPATHD_STATUS_COMMAND, ignore_rc=True) == SYSTEMD_ACTIVE_STATE, (
        f"{worker.name}: multipathd.service must be running on the Trident iSCSI worker"
    )
    # RHCOS can start iscsid on demand through its systemd socket.
    assert SYSTEMD_ACTIVE_STATE in executor.exec(command=ISCSID_STATUS_COMMAND, ignore_rc=True).splitlines(), (
        f"{worker.name}: iscsid.service or iscsid.socket must be active on the Trident iSCSI worker"
    )

    config = executor.exec(command=MULTIPATH_CONFIG_COMMAND)
    defaults_match = search(pattern=MULTIPATH_DEFAULTS_PATTERN, string=config)
    assert defaults_match, f"{worker.name}: multipathd show config did not report a defaults section"
    defaults = defaults_match.group(1)
    assert search(pattern=MULTIPATH_FIND_DISABLED_PATTERN, string=defaults), (
        f"{worker.name}: set find_multipaths no in the multipath defaults for Trident iSCSI"
    )
    assert search(pattern=MULTIPATH_RESERVATION_KEY_FILE_PATTERN, string=defaults), (
        f"{worker.name}: set reservation_key file in the multipath defaults for SCSI Persistent Reservations"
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
        LookupError: A VM resource or a field needed to locate the LUN is missing.
    """
    context = f"VM {vm.name}, LUN {lun_name}"
    try:
        vmi = vm.vmi
        node_name = (vmi.instance.get("status") or {}).get("nodeName")
    except (NotFoundError, ResourceNotFoundError) as error:
        raise LookupError(f"{context}: VMI not found") from error
    if not node_name:
        raise LookupError(f"{context}: VMI does not report a node name")

    try:
        pod = vmi.get_virt_launcher_pod(privileged_client=admin_client)
        xml = vmi.get_xml_dict(privileged_client=admin_client)
    except ResourceNotFoundError as error:
        raise LookupError(f"{context}: virt-launcher pod not found") from error
    except NotFoundError as error:
        raise LookupError(f"{context}: VMI or virt-launcher pod disappeared during libvirt lookup") from error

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

    # The device number links the launcher device to the same block device on the worker.
    try:
        device = pod.execute(
            command=[*BLOCK_DEVICE_NUMBER_COMMAND, source], container=VIRT_LAUNCHER_COMPUTE_CONTAINER
        ).strip()
        major, minor = (int(part, base=16) for part in device.split(BLOCK_DEVICE_NUMBER_SEPARATOR))
    except (NotFoundError, ResourceNotFoundError) as error:
        raise LookupError(f"{context}: virt-launcher pod {pod.name} disappeared while reading {source}") from error
    except ValueError as error:
        raise LookupError(f"{context}: could not read a device number for {source}") from error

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
        LookupError: A resource or value needed to identify the device is missing.
    """
    context = f"VM {vm.name}, LUN {lun_name}"
    node_name, major, minor = _get_vm_lun_device(vm=vm, lun_name=lun_name, admin_client=admin_client)
    try:
        worker = Node(client=admin_client, name=node_name)
        executor = ExecCommandOnPod(utility_pods=utility_pods, node=worker)
        uuid = executor.exec(command=MULTIPATH_UUID_COMMAND.format(major=major, minor=minor))
        if not uuid:
            raise LookupError(f"{context}: device {major}:{minor} has an empty device-mapper UUID on {node_name}")
        assert uuid.startswith(MULTIPATH_UUID_PREFIX), (
            f"{context} on {node_name}: device {major}:{minor} is not a multipath map: {uuid!r}"
        )
        paths = executor.exec(command=MULTIPATH_PATHS_COMMAND)
    except (NotFoundError, ResourceNotFoundError, UtilityPodNotFoundError) as error:
        raise LookupError(f"{context}: could not access the utility pod on {node_name}") from error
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


def windows_lun_ids(vm: VirtualMachineForTests, expected_version: str, lun_sizes: dict[str, int]) -> dict[str, str]:
    """Verify the Windows version and match the guest's shared disks by size.

    Args:
        vm: Windows VM with the shared LUNs attached.
        expected_version: Server release expected in the guest OS caption.
        lun_sizes: Expected capacity in bytes for each shared LUN name.

    Returns:
        Windows disk unique ID for each shared LUN name.
    """
    assert len(set(lun_sizes.values())) == len(lun_sizes), (
        f"{vm.name}: shared LUN sizes must be distinct for disk matching, got {lun_sizes}"
    )
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_25MIN,
        sleep=TIMEOUT_5SEC,
        func=run_powershell_commands,
        exceptions_dict={SSHException: [], OSError: [], EOFError: []},
        ssh_exec=vm.ssh_exec,
        script=WINDOWS_INVENTORY_SCRIPT,
        timeout=TIMEOUT_1MIN,
    )
    inventory = loads(s=next(iter(samples)))
    assert expected_version in inventory["OS"], (
        f"{vm.name}: expected Windows Server {expected_version}, got {inventory['OS']!r}"
    )
    disks = inventory["Disks"]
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
