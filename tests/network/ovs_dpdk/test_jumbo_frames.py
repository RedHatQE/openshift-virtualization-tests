"""
OVS-DPDK jumbo frame connectivity tests.

Preconditions:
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
def test_jumbo_frame_connectivity_no_fragmentation():
    """
    Test that jumbo-frame traffic from the under-test VM to the reference VM succeeds without
    fragmentation, for the parametrized IP family.

    STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-network/ovs-dpdk-tp-stp.md

    Parametrize:
        - ip_family:
            - ipv4 [Markers: ipv4]
            - ipv6 [Markers: ipv6]

    Preconditions:
        - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device

    Steps:
        1. Execute a ping command from the under-test VM to the reference VM at jumbo-frame
           payload size without fragmentation
        2. Establish TCP connection from the under-test VM to the reference VM at jumbo-frame size

    Expected:
        - Ping succeeds with 0% packet loss
        - TCP connection between the VMs is successful
    """
