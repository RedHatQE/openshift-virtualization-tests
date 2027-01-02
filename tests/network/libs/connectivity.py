"""Shared connectivity helpers for network tests."""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Final

from timeout_sampler import TimeoutExpiredError, retry

from libs.net.ip import ICMP_HEADER_SIZE, ip_header_size
from libs.net.traffic_generator import IPERF_SERVER_PORT, TcpServer, VMTcpClient
from libs.vm.vm import BaseVirtualMachine
from tests.network.libs.guest import vm_console_shell_output
from utilities.constants.timeouts import TIMEOUT_2MIN

LOGGER = logging.getLogger(__name__)

CONSOLE_PING_PROBE_COUNT: Final[int] = 10

ARP_ISOLATION_SYSCTL_CMD: Final[list[str]] = [
    # Only answer ARP for the IP assigned to the receiving interface —
    # prevents eth1 from responding to ARP for eth2's IP when queried from the same VLAN.
    "sysctl -w net.ipv4.conf.all.arp_ignore=1",
    # Use the sender IP belonging to the outgoing interface in ARP requests,
    # preventing the peer from caching a wrong MAC for the wrong IP.
    "sysctl -w net.ipv4.conf.all.arp_announce=2",
]


def build_ping_command(dst_ip: str, count: int, timeout: int) -> str:
    """
    Build a ping command string that handles both IPv4 and IPv6 addresses.

    Args:
        dst_ip: Destination IP address to ping.
        count: Number of packets to send.
        timeout: Timeout in seconds.

    Returns:
        str: Ping command string ready to execute.
    """
    ip = ipaddress.ip_address(address=dst_ip)
    ping_ipv6_flag = " -6" if ip.version == 6 else ""
    return f"ping{ping_ipv6_flag} {dst_ip} -c {count} -w {timeout}"


@retry(wait_timeout=60, sleep=5, exceptions_dict={})
def poll_tcp_connectivity(
    client_vm: BaseVirtualMachine,
    server_vm: BaseVirtualMachine,
    server_ip: str,
    client_bind_dev: str | None = None,
    server_bind_dev: str | None = None,
    client_target_ip: str | None = None,
    expect_connectivity: bool = True,
) -> bool:
    """Poll TCP connectivity (or its absence) between two VMs, retrying until the expected state is reached.

    Args:
        client_vm: VM initiating the TCP connection.
        server_vm: VM running the iperf3 server.
        server_ip: IP address the server binds to.
        client_bind_dev: Guest network device name to force the client out (e.g. "eth1").
            Bypasses ECMP routing when both secondary interfaces share the same subnet.
        server_bind_dev: Guest network device name to force the server responses out (e.g. "eth1").
            Bypasses ECMP routing on the server VM when it has multiple secondary interfaces.
        client_target_ip: IP address the client connects to. Set this to reach the server through
            an intermediary address (e.g. a ClusterIP service VIP) while the server still binds to
            its own IP.
        expect_connectivity: When True polls until connectivity exists; when False polls until the
            client cannot connect while the iperf server is listening.

    Returns:
        True when the observed reachability matches expect_connectivity.
    """
    reachable = False
    with TcpServer(vm=server_vm, port=IPERF_SERVER_PORT, bind_ip=server_ip, bind_dev=server_bind_dev):
        try:
            with VMTcpClient(
                vm=client_vm,
                server_ip=server_ip if client_target_ip is None else client_target_ip,
                server_port=IPERF_SERVER_PORT,
                bind_dev=client_bind_dev,
            ):
                reachable = True
        except TimeoutExpiredError:
            pass
    return reachable if expect_connectivity else not reachable


@retry(wait_timeout=TIMEOUT_2MIN, sleep=CONSOLE_PING_PROBE_COUNT, exceptions_dict={})
def wait_for_console_ping_successful(
    src_vm: BaseVirtualMachine,
    dst_ip: str,
    interface: str | None = None,
    count: int = CONSOLE_PING_PROBE_COUNT,
) -> bool:
    packet_loss = console_ping_packet_loss(
        src_vm=src_vm,
        dst_ip=dst_ip,
        count=count,
        interface=interface,
        return_code_validation=False,
    )
    return packet_loss == 0


def assert_console_ping_successful(
    src_vm: BaseVirtualMachine,
    dst_ip: str,
    packet_size: int | None = None,
    count: int | None = None,
    interface: str | None = None,
) -> None:
    packet_loss = console_ping_packet_loss(
        src_vm=src_vm,
        dst_ip=dst_ip,
        packet_size=packet_size,
        count=count,
        interface=interface,
        return_code_validation=False,
    )
    assert packet_loss == 0, f"Expected 0% packet loss pinging {dst_ip}, got {packet_loss}"


def console_ping_packet_loss(
    src_vm: BaseVirtualMachine,
    dst_ip: str,
    packet_size: int | None = None,
    count: int | None = None,
    interface: str | None = None,
    return_code_validation: bool = True,
) -> float | None:
    ping_cmd = build_console_ping_command(
        dst_ip=dst_ip,
        count=count or 3,
        packet_size=packet_size,
        interface=interface,
    )
    output_text = vm_console_shell_output(
        vm=src_vm,
        command=ping_cmd,
        return_code_validation=return_code_validation,
    )
    match = re.search(r"(\d*\.?\d+)%", output_text)
    if match:
        LOGGER.info(f"ping returned {match.string.strip()}")
        return float(match.group(1))
    return None


def build_console_ping_command(
    dst_ip: str,
    count: int = 3,
    packet_size: int | None = None,
    interface: str | None = None,
) -> str:
    destination = ipaddress.ip_address(address=dst_ip)
    effective_packet_size = packet_size
    if effective_packet_size and effective_packet_size > 1500:
        effective_packet_size = effective_packet_size - ip_header_size(destination) - ICMP_HEADER_SIZE
    ping_ipv6 = "-6" if destination.version == 6 else ""
    packet_size_part = f"-s {effective_packet_size} -M do" if effective_packet_size else ""
    interface_part = f"-I {interface}" if interface else ""
    return (f"ping -q {ping_ipv6} -c {count} {dst_ip} {packet_size_part} {interface_part}").strip()
