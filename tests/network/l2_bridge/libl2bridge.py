import contextlib
import logging
import re
import time
from ipaddress import IPv4Address, IPv4Interface, IPv6Interface
from typing import Any, Final

from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.client import ResourceField
from ocp_resources.resource import Resource, ResourceEditor
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from libs.net.ip import random_ipv4_address
from libs.net.vmspec import (
    VMInterfaceStatusNotFoundError,
    lookup_iface_status,
    lookup_iface_status_ip,
    wait_for_missing_iface_status,
)
from libs.vm.affinity import new_node_affinity_with_values
from libs.vm.factory import base_vmspec, fedora_vm
from libs.vm.spec import Affinity, CloudInitNoCloud, Devices, Interface, Metadata, Multus, Network
from libs.vm.vm import BaseVirtualMachine, add_volume_disk, cloudinitdisk_storage
from tests.network.libs import cloudinit
from tests.network.libs.cloudinit import primary_iface_cloud_init
from tests.network.libs.connectivity import ARP_ISOLATION_SYSCTL_CMD
from tests.network.utils import update_cloud_init_extra_user_data
from utilities import console
from utilities.constants.cluster import NODE_TYPE_WORKER_LABEL
from utilities.constants.components import KUBEMACPOOL_MAC_CONTROLLER_MANAGER
from utilities.constants.networking import LINUX_BRIDGE, SRIOV
from utilities.constants.timeouts import TIMEOUT_1MIN, TIMEOUT_2MIN, TIMEOUT_5SEC
from utilities.infra import get_pod_by_name_prefix
from utilities.network import compose_cloud_init_data_dict, network_device
from utilities.virt import VirtualMachineForTests, fedora_vm_body

LOGGER = logging.getLogger(__name__)


class InterfaceIpMismatchError(Exception):
    """Raised when a VM interface does not hold the expected IPv4 address."""


LINUX_BRIDGE_IFACE_NAME_1: Final[str] = "linux-bridge-1"
LINUX_BRIDGE_IFACE_NAME_2: Final[str] = "linux-bridge-2"


NETWORK_MANAGER_UNMANAGE_RUNCMD = [
    'sudo echo -e "[main]\nno-auto-default=*\nignore-carrier=*" > /etc/NetworkManager/conf.d/no-nm-ownership.conf',
    "sudo systemctl restart NetworkManager",
]
IPV4_ADDRESS_SUBNET_PREFIX_LENGTH = 24
DHCP_INTERFACE_NAME = "eth3"
L2_BRIDGE_SUITE_GUEST_ETHS: Final[tuple[str, ...]] = ("eth1", "eth2", DHCP_INTERFACE_NAME, "eth4")
VMA_MPLS_LOOPBACK_IP = str(random_ipv4_address(net_seed=5, host_address=1, subnet_length=32))
VMA_MPLS_ROUTE_TAG: Final[int] = 100
VMB_MPLS_LOOPBACK_IP = str(random_ipv4_address(net_seed=6, host_address=1, subnet_length=32))
VMB_MPLS_ROUTE_TAG: Final[int] = 200


def mpls_l2_bridge_runcmd(
    mpls_local_ip: str,
    mpls_local_tag: int,
    mpls_dest_ip: str,
    mpls_dest_tag: int,
    mpls_route_next_hop: str,
) -> list[str]:
    return [
        "modprobe mpls_router",
        "sysctl -w net.mpls.platform_labels=1000",
        "sysctl -w net.mpls.conf.eth4.input=1",
        *ARP_ISOLATION_SYSCTL_CMD,
        f"ip addr add {mpls_local_ip} dev lo",
        f"ip -f mpls route add {mpls_local_tag} dev lo",
        "nmcli connection up eth4",
        f"ip route add {mpls_dest_ip} encap mpls {mpls_dest_tag} via inet {mpls_route_next_hop}",
        "nmcli connection up eth2",
        "ip route add 224.0.0.0/4 dev eth2",
    ]


def _lookup_vmi_interface(vmi, interface_name):
    for interface in vmi.instance.spec.domain.devices.interfaces:
        if interface["name"] == interface_name:
            return interface

    return None


def wait_for_interface_hot_plug_completion(vmi, interface_name):
    try:
        for interface in TimeoutSampler(
            wait_timeout=TIMEOUT_1MIN,
            sleep=TIMEOUT_5SEC,
            func=_lookup_vmi_interface,
            vmi=vmi,
            interface_name=interface_name,
        ):
            if interface is not None:
                return interface

    except TimeoutExpiredError:
        vmi_spec = vmi.instance.spec
        LOGGER.error(
            f"Hot-plugged interface {interface_name} not updated in VMI {vmi.name} spec.\n"
            f"VMI networks: {vmi_spec.networks}\n"
            f"VMI interface: {vmi_spec.domain.devices.interfaces}"
        )
        raise


def create_vm_with_secondary_interface_on_setup(
    namespace,
    client,
    bridge_nad,
    vm_name,
    ipv4_address_suffix,
):
    networks = {bridge_nad.name: bridge_nad.name}
    cloud_init_data = compose_cloud_init_data_dict(
        network_data={
            "ethernets": {
                "eth1": {"addresses": [str(random_ipv4_address(net_seed=0, host_address=ipv4_address_suffix))]}
            }
        }
    )
    cloud_init_data["userData"] = {}
    update_cloud_init_extra_user_data(
        cloud_init_data=cloud_init_data["userData"],
        cloud_init_extra_user_data={"runcmd": NETWORK_MANAGER_UNMANAGE_RUNCMD},
    )

    with VirtualMachineForTests(
        namespace=namespace.name,
        name=vm_name,
        body=fedora_vm_body(name=vm_name),
        networks=networks,
        interfaces=networks.keys(),
        cloud_init_data=cloud_init_data,
        client=client,
    ) as vm:
        vm.start(wait=True)
        vm.wait_for_agent_connected()
        yield vm


def hot_plug_interface(
    vm,
    hot_plugged_interface_name,
    net_attach_def_name,
    sriov=False,
):
    interface_type = SRIOV if sriov else "bridge"
    interfaces = vm.get_interfaces()
    interfaces.append({interface_type: {}, "name": hot_plugged_interface_name})
    networks = vm.instance.spec.template.spec.networks
    networks.append({
        "multus": {"networkName": net_attach_def_name},
        "name": hot_plugged_interface_name,
    })

    update_hot_plug_config_in_vm(vm=vm, interfaces=interfaces, networks=networks)

    return lookup_iface_status(
        vm=vm,
        iface_name=hot_plugged_interface_name,
        predicate=lambda interface: "guest-agent" in interface["infoSource"],
        timeout=TIMEOUT_2MIN,
    )


def hot_unplug_interface(vm, hot_plugged_interface_name):
    interfaces = vm.get_interfaces()
    unplugged_interface = next(interface for interface in interfaces if interface["name"] == hot_plugged_interface_name)
    unplugged_interface.update({"state": "absent"})

    update_hot_plug_config_in_vm(vm=vm, interfaces=interfaces)

    wait_for_missing_iface_status(vm=vm, iface_name=hot_plugged_interface_name)


def update_hot_plug_config_in_vm(vm, interfaces, networks=None):
    spec_dict = {
        "domain": {
            "devices": {
                "interfaces": interfaces,
            }
        },
    }

    if networks:
        spec_dict.update({"networks": networks})

    ResourceEditor(
        patches={
            vm: {
                "spec": {
                    "template": {
                        "spec": spec_dict,
                    }
                }
            }
        }
    ).update()


def create_bridge_interface_for_hot_plug(
    bridge_name,
    bridge_port,
    client,
    mtu=None,
):
    with network_device(
        interface_type=LINUX_BRIDGE,
        nncp_name=f"{bridge_name}-nncp",
        interface_name=bridge_name,
        ports=[bridge_port],
        ipv4_enable=True,
        ipv4_dhcp=True,
        node_selector_labels=NODE_TYPE_WORKER_LABEL,
        mtu=mtu,
        client=client,
    ) as br:
        yield br


def set_secondary_static_ip_address(
    vm: VirtualMachineForTests, ipv4_address: str, vmi_interface: ResourceField
) -> None:
    console_command = (
        f"sudo ip addr add {ipv4_address}/{IPV4_ADDRESS_SUBNET_PREFIX_LENGTH} dev {vmi_interface.interfaceName}"
    )
    LOGGER.info(f"Sending command to {vm.name} console: '{console_command}'")
    with console.Console(vm=vm) as vm_console:
        vm_console.sendline(console_command)

    # Verify the IP address was set successfully.
    # The function fails on timeout if the interface or its address are not found,
    # so there's no need to check its return code.
    expected_ipv4_address = IPv4Address(address=ipv4_address)
    hot_plugged_interface_ip = lookup_iface_status_ip(vm=vm, iface_name=vmi_interface.name, ip_family=4)
    if hot_plugged_interface_ip != expected_ipv4_address:
        raise InterfaceIpMismatchError(
            f"Expected IPv4 address {expected_ipv4_address} was not found on "
            f"{vmi_interface.interfaceName} in VM {vm.name} (interface's "
            f"actual IP is {hot_plugged_interface_ip})."
        )
    LOGGER.info(f"{vm.name}/{vmi_interface.name} set with IP address {hot_plugged_interface_ip}")


def hot_plug_interface_and_set_address(
    vm,
    hot_plugged_interface_name,
    net_attach_def_name,
    ipv4_address,
    sriov=False,
):
    iface = hot_plug_interface(
        vm=vm,
        hot_plugged_interface_name=hot_plugged_interface_name,
        net_attach_def_name=net_attach_def_name,
        sriov=sriov,
    )

    set_secondary_static_ip_address(
        vm=vm,
        ipv4_address=ipv4_address,
        vmi_interface=iface,
    )

    return iface


@contextlib.contextmanager
def create_vm_for_hot_plug(
    namespace_name,
    vm_name,
    client,
):
    cloud_init_data = {"userData": {}}
    update_cloud_init_extra_user_data(
        cloud_init_data=cloud_init_data["userData"],
        cloud_init_extra_user_data={"runcmd": NETWORK_MANAGER_UNMANAGE_RUNCMD},
    )

    with VirtualMachineForTests(
        namespace=namespace_name,
        name=vm_name,
        body=fedora_vm_body(name=vm_name),
        client=client,
        cloud_init_data=cloud_init_data,
    ) as vm:
        vm.start(wait=True)
        vm.wait_for_agent_connected()
        yield vm


def check_mac_released(
    kubemacpool_controller_log,
    interface_mac_address,
):
    if re.search(
        rf"(?=.*released [a ]*mac)(?=.*{interface_mac_address})",
        kubemacpool_controller_log,
        re.MULTILINE,
    ):
        return True


def search_hot_plugged_interface_in_vmi(vm, interface_name):
    try:
        return wait_for_interface_hot_plug_completion(vmi=vm.vmi, interface_name=interface_name)
    except TimeoutExpiredError:
        raise VMInterfaceStatusNotFoundError(vm_name=vm.name, interface_name=interface_name)


def get_kubemacpool_controller_log(
    client,
    namespace_name,
    log_start_time,
):
    kmp_controller_pod = get_pod_by_name_prefix(
        client=client,
        pod_prefix=KUBEMACPOOL_MAC_CONTROLLER_MANAGER,
        namespace=namespace_name,
    )

    # Instead of getting the entire log of the kubemacpool-mac-controller-manager pod, get only the relevant part,
    # with an extra buffer of 10 seconds (to make sure no valid data was missed).
    required_log_duration = round(time.time() - log_start_time + 10)
    return kmp_controller_pod.log(container="manager", since_seconds=required_log_duration)


def get_primary_and_hot_plugged_mac_addresses(vm, hot_plugged_interface):
    primary_interface = vm.instance.spec.template.spec.domain.devices.interfaces[0]
    hot_plugged_interface_mac = search_hot_plugged_interface_in_vmi(
        vm=vm,
        interface_name=hot_plugged_interface,
    ).macAddress
    return [
        {primary_interface.name: primary_interface.macAddress},
        {hot_plugged_interface: hot_plugged_interface_mac},
    ]


def worker_hostname_affinity(hostname: str) -> Affinity:
    return new_node_affinity_with_values(
        key=f"{Resource.ApiGroup.KUBERNETES_IO}/hostname",
        values=[hostname],
        in_values=True,
    )


def linux_bridge_fedora_vm(
    namespace: str,
    name: str,
    client: DynamicClient,
    bridge_attachments: list[tuple[str, str]],
    guest_ethernets: dict[str, cloudinit.EthernetDevice],
    affinity: Affinity | None = None,
    labels: dict[str, str] | None = None,
    runcmd: list[str] | None = None,
) -> BaseVirtualMachine:
    """Create a Fedora BaseVM with masquerade primary and Linux bridge Multus interfaces.

    Args:
        namespace: Namespace to deploy the VM in.
        name: VM name.
        client: Kubernetes dynamic client.
        bridge_attachments: Pairs of (spec network name, Multus NAD name) for each bridge NIC.
        guest_ethernets: cloud-init v2 ethernets for networkData.
        affinity: Optional node or pod affinity rules for scheduling.
        labels: Optional labels to apply to the VM template metadata for pod scheduling.
        runcmd: Optional first-boot commands; when set, userData includes QE Fedora serial login.
    """
    spec = base_vmspec()
    spec.template.spec.domain.devices = Devices(
        interfaces=[
            Interface(name="default", masquerade={}),
            *[Interface(name=spec_iface_name, bridge={}) for spec_iface_name, _nad_name in bridge_attachments],
        ],
    )
    spec.template.spec.networks = [
        Network(name="default", pod={}),
        *[
            Network(name=spec_iface_name, multus=Multus(networkName=nad_name))
            for spec_iface_name, nad_name in bridge_attachments
        ],
    ]
    if affinity:
        spec.template.spec.affinity = affinity

    if labels:
        spec.template.metadata = spec.template.metadata or Metadata()
        spec.template.metadata.labels = spec.template.metadata.labels or {}
        spec.template.metadata.labels.update(labels)

    if runcmd:
        user_data = cloudinit.fedora_serial_console_user_data(runcmd=runcmd)
    else:
        user_data = cloudinit.format_cloud_config(userdata=cloudinit.UserData(users=[]))

    disk, volume = cloudinitdisk_storage(
        data=CloudInitNoCloud(
            networkData=cloudinit.asyaml(no_cloud=cloudinit.NetworkData(ethernets=guest_ethernets)),
            userData=user_data,
        )
    )
    spec.template.spec = add_volume_disk(vmi_spec=spec.template.spec, volume=volume, disk=disk)
    return fedora_vm(namespace=namespace, name=name, client=client, spec=spec)


def secondary_network_vm(
    namespace: str,
    name: str,
    client: DynamicClient,
    nad_name: str,
    secondary_iface_name: str,
    secondary_iface_addresses: list[IPv4Interface | IPv6Interface],
    affinity: Affinity | None = None,
    labels: dict[str, str] | None = None,
) -> BaseVirtualMachine:
    """Create a Fedora VM with a masquerade primary interface and a secondary Linux bridge interface.

    Args:
        namespace: Namespace to deploy the VM in.
        name: VM name.
        client: Kubernetes dynamic client.
        nad_name: NetworkAttachmentDefinition name for the secondary interface.
        secondary_iface_name: Name of the secondary network interface in the VM spec.
        secondary_iface_addresses: IP interface objects for the secondary interface, one per supported IP family.
        affinity: Optional node or pod affinity rules for scheduling.
        labels: Optional labels to apply to the VM template metadata for pod scheduling.
    """
    guest_ethernets = {}
    if primary := primary_iface_cloud_init():
        guest_ethernets["eth0"] = primary
    guest_ethernets["eth1"] = cloudinit.EthernetDevice(
        addresses=[str(addr) for addr in secondary_iface_addresses],
    )
    return linux_bridge_fedora_vm(
        namespace=namespace,
        name=name,
        client=client,
        bridge_attachments=[(secondary_iface_name, nad_name)],
        guest_ethernets=guest_ethernets,
        affinity=affinity,
        labels=labels,
    )


def l2_bridge_suite_ethernets(
    ip_addresses: list[str],
    dhcp_interface_config: dict[str, Any],
) -> dict[str, cloudinit.EthernetDevice]:
    ethernets = {}
    if primary := primary_iface_cloud_init():
        ethernets["eth0"] = primary
    ethernets["eth1"] = cloudinit.EthernetDevice(addresses=[f"{ip_addresses[0]}/24"])
    ethernets["eth2"] = cloudinit.EthernetDevice(addresses=[f"{ip_addresses[1]}/24"])
    ethernets["eth4"] = cloudinit.EthernetDevice(addresses=[f"{ip_addresses[3]}/24"])
    ethernets[DHCP_INTERFACE_NAME] = cloudinit.EthernetDevice(**dhcp_interface_config)
    return ethernets


@contextlib.contextmanager
def bridge_attached_vm(
    name: str,
    namespace: str,
    interfaces: list[str],
    guest_ethernets: dict[str, cloudinit.EthernetDevice],
    client: DynamicClient,
    runcmd: list[str],
    affinity: Affinity | None = None,
):
    bridge_attachments = [(interface_name, interface_name) for interface_name in interfaces]
    vm = linux_bridge_fedora_vm(
        namespace=namespace,
        name=name,
        client=client,
        bridge_attachments=bridge_attachments,
        guest_ethernets=guest_ethernets,
        affinity=affinity,
        runcmd=runcmd,
    )
    with vm:
        yield vm
