import logging
from contextlib import contextmanager

import pytest
from ocp_resources.network_attachment_definition import OVNOverlayNetworkAttachmentDefinition

from utilities.constants.networking import FLAT_OVERLAY_STR
from utilities.virt import VirtualMachineForTests, fedora_vm_body

LOGGER = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.ipv4,
]

MAC_ADDRESS = "macAddress"


@contextmanager
def create_dry_run_vm(name, namespace, networks, unprivileged_client, macs=None):
    vm = VirtualMachineForTests(
        namespace=namespace.name,
        name=name,
        networks=networks,
        interfaces=sorted(networks.keys()),
        client=unprivileged_client,
        body=fedora_vm_body(name=name),
        macs=macs,
        dry_run="All",
    )
    try:
        yield vm
    finally:
        if vm.exists:
            vm.clean_up()


@pytest.fixture()
def overlay_network_nad(admin_client, namespace):
    nad_name = "dry-run-overlay-nad"
    with OVNOverlayNetworkAttachmentDefinition(
        name=nad_name,
        namespace=namespace.name,
        network_name=nad_name,
        topology=FLAT_OVERLAY_STR,
        client=admin_client,
    ) as dry_run_nad:
        yield dry_run_nad


@pytest.fixture()
def dry_run_vma(unprivileged_client, namespace, overlay_network_nad):
    with create_dry_run_vm(
        name="dry-run-vma",
        namespace=namespace,
        networks={overlay_network_nad.name: overlay_network_nad.name},
        unprivileged_client=unprivileged_client,
    ) as vm:
        yield vm.create()


@pytest.fixture()
def dry_run_vma_mac_address(dry_run_vma):
    vm_mac_address = dry_run_vma.spec.template.spec.domain.devices.interfaces[1][MAC_ADDRESS]
    # dry-run VM's have only "spec" or "metadata" attributes
    LOGGER.info(f"Allocated MAC address {vm_mac_address} for {dry_run_vma.metadata.name}")
    return vm_mac_address


@pytest.fixture()
def vm_with_mac_address(
    unprivileged_client,
    namespace,
    overlay_network_nad,
    dry_run_vma_mac_address,
):
    """Create a VM with a MAC address retrieved from a VM created in dry-run mode."""
    networks = {overlay_network_nad.name: overlay_network_nad.name}
    name = "vm-with-mac"
    with VirtualMachineForTests(
        namespace=namespace.name,
        name=name,
        networks=networks,
        interfaces=sorted(networks.keys()),
        client=unprivileged_client,
        body=fedora_vm_body(name=name),
        macs={overlay_network_nad.name: dry_run_vma_mac_address},
    ) as vm:
        yield vm


@pytest.mark.s390x
def test_dry_run_mac_not_saved(
    dry_run_vma_mac_address,
    vm_with_mac_address,
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-12135 # <skip-jira-utils-check>
    Polarion: CNV-7872

    Assure that the MAC address given to a VM created in dry-run mode is still available in the MAC-pool.
    """
    vm_interfaces = vm_with_mac_address.get_interfaces()
    secondary_net_mac = vm_interfaces[1][MAC_ADDRESS]
    assert dry_run_vma_mac_address == secondary_net_mac, (
        f"{vm_with_mac_address.name} MAC address is {secondary_net_mac}"
        f" and not {dry_run_vma_mac_address}, as it should be."
    )
