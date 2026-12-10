import pytest

pytestmark = [
    pytest.mark.ipv4,
]


def test_kmp_random_custom_range_hco(
    custom_range_hco_mac_pool,
    custom_mac_range_vm,
):
    """
    Jira: https://redhat.atlassian.net/browse/KNIP-1246 # <skip-jira-utils-check>
    Polarion: CNV-12568
    """
    for iface in custom_mac_range_vm.get_interfaces():
        assert custom_range_hco_mac_pool.mac_is_within_range(mac=iface.macAddress), (
            f"Testing interface {iface.name} failed"
        )
