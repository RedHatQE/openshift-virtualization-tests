import ipaddress
import json
import logging
from typing import TYPE_CHECKING, Final

from libs.vm.vm import BaseVirtualMachine
from utilities.virt import vm_console_run_commands

if TYPE_CHECKING:
    from utilities.virt import VirtualMachineForTests

LOGGER = logging.getLogger(__name__)


class ConsoleOutputParseError(Exception):
    """Raised when the output of a VM console command cannot be parsed."""


class GuestInterfaceIpNotFoundError(Exception):
    """Raised when no matching IPv4 address is found on a VM guest interface."""


def read_guest_interface_ipv4(
    vm: VirtualMachineForTests | BaseVirtualMachine,
    interface_name: str,
) -> ipaddress.IPv4Interface:
    """Retrieve the IPv4 address and prefix length of an interface from the VM guest OS.

    Args:
        vm: The virtual machine to query.
        interface_name: The name of the network interface (e.g., "eth0").

    Returns:
        IPv4 address with prefix length (e.g., 192.168.1.5/24).

    Raises:
        ConsoleOutputParseError: If the console output cannot be parsed.
        GuestInterfaceIpNotFoundError: If no IPv4 address is found.
    """
    cmd: Final[str] = f"ip -j -4 addr show {interface_name}"

    output = vm_console_run_commands(vm=vm, commands=[cmd], timeout=30)
    LOGGER.info(f"Command {cmd} output: {output[cmd]}")

    try:
        iface_info = json.loads(output[cmd][1])
    except (IndexError, json.JSONDecodeError) as err:
        raise ConsoleOutputParseError(
            f"Failed to parse console output from VM {vm.name} for '{cmd}': {output[cmd]}"
        ) from err

    if iface_info and "addr_info" in iface_info[0]:
        for addr in iface_info[0]["addr_info"]:
            if addr.get("family") == "inet":
                return ipaddress.IPv4Interface(address=f"{addr['local']}/{addr['prefixlen']}")

    raise GuestInterfaceIpNotFoundError(f"No IPv4 address found on {interface_name} in VM {vm.name}")
