"""
OVS-DPDK userspace application (testpmd) tests.

Preconditions:
    - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device
    - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
    - testpmd and the DPDK tools (e.g. dpdk-devbind) are installed in the Fedora guest image

    Module setup (implemented as a module-scoped fixture): on each VM, bring the
    OVS-DPDK network interface down, unbind it from the kernel driver, and bind it
    to the userspace (vfio-pci) driver. After the tests run, the module teardown
    binds the interface back to the kernel driver and brings it up, so tests that
    run later in the ovs_dpdk package are not affected.

Markers:
    - ovs_dpdk
    - special_infra
    - hugepages
"""

import pytest

__test__ = False


@pytest.mark.manual
def test_iface_detached_from_kernel_driver():
    """
    Test that the OVS-DPDK network interfaces of the testpmd VMs are detached from
    the kernel driver and bound to the userspace (vfio-pci) driver by the module
    setup, and are visible to DPDK.

    STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-network/ovs-dpdk-tp-stp.md

    Preconditions:
        - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device

    Steps:
        1. On each VM, run the DPDK device listing tool and locate the OVS-DPDK
           network interface

    Expected:
        - The OVS-DPDK network interfaces are bound to the userspace (vfio-pci)
          driver and are visible to DPDK
    """


@pytest.mark.manual
def test_testpmd_forwards_traffic():
    """
    Test that testpmd forwards traffic between the VMs over the OVS-DPDK network
    interfaces, with the reference VM as the traffic generator and the under-test VM
    as the receiver.

    STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-network/ovs-dpdk-tp-stp.md

    Preconditions:
        - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - The OVS-DPDK network interface on each VM is bound to the userspace
          (vfio-pci) driver by the module setup
        - 2MB hugepages are configured in each guest

    Steps:
        1. Start testpmd on the reference VM in tx-only forwarding mode on the bound
           network interface
        2. Start testpmd on the under-test VM in rx-only forwarding mode on the bound
           network interface
        3. Display the testpmd port statistics on both VMs

    Expected:
        - Packets transmitted by testpmd on the reference VM are received by testpmd
          on the under-test VM (non-zero RX packet counters)
    """
