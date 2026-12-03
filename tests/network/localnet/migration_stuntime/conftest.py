import logging
from collections.abc import Generator
from ipaddress import IPv4Interface, IPv6Interface

import pytest
from kubernetes.dynamic import DynamicClient
from ocp_resources.namespace import Namespace

from libs.net.vmspec import lookup_iface_status_ip
from libs.vm.affinity import new_pod_affinity
from libs.vm.spec import Interface, Multus, Network
from libs.vm.vm import BaseVirtualMachine
from tests.network.libs import cloudinit
from tests.network.libs import cluster_user_defined_network as libcudn
from tests.network.libs.localnet import (
    GUEST_1ST_IFACE_NAME,
    LOCALNET_OVS_BRIDGE_INTERFACE,
    ip_addresses_from_pool,
    libnncp,
    localnet_cloudinit,
    localnet_vm,
)
from tests.network.libs.stuntime import CLIENT_VM_LABEL, SERVER_VM_LABEL, ContinuousPing

LOGGER = logging.getLogger(__name__)


@pytest.fixture(scope="class")
def ip_family(request: pytest.FixtureRequest) -> int:
    """IP family for stuntime measurement, activated by per-test parametrize."""
    return request.param


@pytest.fixture(scope="class")
def localnet_stuntime_server_vm(
    unprivileged_client: DynamicClient,
    ip_family: int,
    nncp_localnet_on_secondary_node_nic: libnncp.NodeNetworkConfigurationPolicy,
    cudn_localnet_ovs_bridge: libcudn.ClusterUserDefinedNetwork,
    namespace_localnet_1: Namespace,
    ipv4_localnet_address_pool: Generator[IPv4Interface],
    ipv6_localnet_address_pool: Generator[IPv6Interface],
    modern_cpu_for_migration: str | None,
) -> Generator[BaseVirtualMachine]:
    with localnet_vm(
        namespace=namespace_localnet_1.name,
        name="localnet-stuntime-server",
        client=unprivileged_client,
        networks=[
            Network(name=LOCALNET_OVS_BRIDGE_INTERFACE, multus=Multus(networkName=cudn_localnet_ovs_bridge.name))
        ],
        interfaces=[Interface(name=LOCALNET_OVS_BRIDGE_INTERFACE, bridge={})],
        cloud_init=localnet_cloudinit(
            network_data=cloudinit.NetworkData(
                ethernets={
                    GUEST_1ST_IFACE_NAME: cloudinit.EthernetDevice(
                        addresses=[
                            str(addr)
                            for addr in ip_addresses_from_pool(
                                ipv4_pool=ipv4_localnet_address_pool,
                                ipv6_pool=ipv6_localnet_address_pool,
                            )
                        ]
                    )
                }
            )
        ),
        vm_labels=dict([SERVER_VM_LABEL]),
        cpu_model=modern_cpu_for_migration,
    ) as server_vm:
        server_vm.start(wait=True)
        server_vm.wait_for_agent_connected()
        yield server_vm


@pytest.fixture(scope="class")
def localnet_stuntime_client_vm(
    unprivileged_client: DynamicClient,
    cudn_localnet_ovs_bridge: libcudn.ClusterUserDefinedNetwork,
    namespace_localnet_1: Namespace,
    ipv4_localnet_address_pool: Generator[IPv4Interface],
    ipv6_localnet_address_pool: Generator[IPv6Interface],
    localnet_stuntime_server_vm: BaseVirtualMachine,
    modern_cpu_for_migration: str | None,
) -> Generator[BaseVirtualMachine]:
    with localnet_vm(
        namespace=namespace_localnet_1.name,
        name="localnet-stuntime-client",
        client=unprivileged_client,
        networks=[
            Network(name=LOCALNET_OVS_BRIDGE_INTERFACE, multus=Multus(networkName=cudn_localnet_ovs_bridge.name))
        ],
        interfaces=[Interface(name=LOCALNET_OVS_BRIDGE_INTERFACE, bridge={})],
        cloud_init=localnet_cloudinit(
            network_data=cloudinit.NetworkData(
                ethernets={
                    GUEST_1ST_IFACE_NAME: cloudinit.EthernetDevice(
                        addresses=[
                            str(addr)
                            for addr in ip_addresses_from_pool(
                                ipv4_pool=ipv4_localnet_address_pool,
                                ipv6_pool=ipv6_localnet_address_pool,
                            )
                        ]
                    )
                }
            )
        ),
        affinity=new_pod_affinity(label=SERVER_VM_LABEL),
        vm_labels=dict([CLIENT_VM_LABEL]),
        cpu_model=modern_cpu_for_migration,
    ) as client_vm:
        client_vm.start(wait=True)
        client_vm.wait_for_agent_connected()
        yield client_vm


@pytest.fixture()
def active_ping(
    ip_family: int,
    localnet_stuntime_server_vm: BaseVirtualMachine,
    localnet_stuntime_client_vm: BaseVirtualMachine,
) -> Generator[ContinuousPing]:
    """Continuous ping session from client to server for stuntime measurement."""
    server_ip = str(
        lookup_iface_status_ip(
            vm=localnet_stuntime_server_vm,
            iface_name=LOCALNET_OVS_BRIDGE_INTERFACE,
            ip_family=ip_family,
        )
    )

    with ContinuousPing(source_vm=localnet_stuntime_client_vm, destination_ip=server_ip) as ping:
        yield ping
