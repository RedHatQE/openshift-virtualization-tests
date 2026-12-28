"""
OVS-DPDK jumbo frame connectivity tests.

Preconditions:
    - OvsDpdkResourcePolicy exposes an OVS bridge with MTU 9000
    - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device
    - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device

Markers:
    - ovs_dpdk
    - special_infra
    - hugepages
    - jumbo_frame
"""

import pytest

__test__ = False


@pytest.mark.manual
def test_connectivity_no_fragmentation():
    """
    Test that jumbo-frame traffic from the under-test VM to the reference VM succeeds without
    fragmentation.

    Jumbo TCP on the OVS-DPDK interface uses maximum segment size from the policy MTU, and the
    maximum segment size used on the connection is that same jumbo size.
    The supported guest image consistently sends TCP with do-not-fragment set, so a successful
    jumbo TCP session between the under-test VM and the reference VM over the OVS-DPDK network
    is sufficient to confirm jumbo connectivity without a separate fragmentation test.

    STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-network/ovs-dpdk-tp-stp.md

    Parametrize:
        - ip_family:
            - ipv4 [Markers: ipv4]
            - ipv6 [Markers: ipv6]

    Preconditions:
        - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device

    Steps:
        1. Establish TCP connection from the under-test VM to the reference VM on the
           OVS-DPDK network device with jumbo maximum segment size

    Expected:
        - Negotiated maximum segment size is not reduced below the jumbo value
        - TCP connection between the VMs is successful
    """
