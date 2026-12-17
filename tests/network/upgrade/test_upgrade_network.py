import logging
import os

import pytest

from libs.net.ip import filter_link_local_addresses
from libs.net.vmspec import lookup_iface_status, lookup_iface_status_ip
from tests.network.upgrade.libupgrade import KMP_DISABLED_LABEL
from tests.network.upgrade.utils import assert_label_in_namespace
from tests.upgrade_params import (
    IUO_UPGRADE_TEST_DEPENDENCY_NODE_ID,
    IUO_UPGRADE_TEST_ORDERING_NODE_ID,
)
from utilities.constants.networking import KMP_VM_ASSIGNMENT_LABEL
from utilities.constants.pytest import DEPENDENCY_SCOPE_SESSION
from utilities.network import (
    assert_ping_successful,
    get_vmi_mac_address_by_iface_name,
)

LOGGER = logging.getLogger(__name__)
DEPENDENCIES_NODE_ID_PREFIX = f"{os.path.abspath(__file__)}::TestUpgradeNetwork"

pytestmark = [
    pytest.mark.upgrade,
    pytest.mark.ocp_upgrade,
    pytest.mark.cnv_upgrade,
    pytest.mark.eus_upgrade,
]


@pytest.mark.usefixtures("running_vm_with_bridge")
class TestUpgradeNetwork:
    """Pre-upgrade tests"""

    @pytest.mark.sno
    @pytest.mark.order(before=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(
        name=f"{DEPENDENCIES_NODE_ID_PREFIX}::test_vm_have_2_interfaces_before_upgrade",
        scope=DEPENDENCY_SCOPE_SESSION,
    )
    def test_vm_have_2_interfaces_before_upgrade(self, running_vm_with_bridge):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1082 # <skip-jira-utils-check>
        Polarion: CNV-2988
        """
        assert len(running_vm_with_bridge.vmi.interfaces) == 2

    @pytest.mark.order(before=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(name=f"{DEPENDENCIES_NODE_ID_PREFIX}::test_linux_bridge_before_upgrade")
    def test_linux_bridge_before_upgrade(
        self,
        subtests,
        running_vm_upgrade_a,
        running_vm_upgrade_b,
        upgrade_bridge_marker_nad,
        bridge_on_one_node,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1082 # <skip-jira-utils-check>
        Polarion: CNV-2750
        """
        iface = lookup_iface_status(vm=running_vm_upgrade_b, iface_name=upgrade_bridge_marker_nad.name)
        for ip in filter_link_local_addresses(ip_addresses=iface.ipAddresses):
            with subtests.test(msg=f"IPv{ip.version}"):
                assert_ping_successful(src_vm=running_vm_upgrade_a, dst_ip=ip)

    @pytest.mark.sno
    @pytest.mark.order(before=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(name=f"{DEPENDENCIES_NODE_ID_PREFIX}::test_kubemacpool_disabled_ns_before_upgrade")
    def test_kubemacpool_disabled_ns_before_upgrade(
        self,
        namespace_with_disabled_kmp,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1082 # <skip-jira-utils-check>
        Polarion: CNV-5944
        """
        assert_label_in_namespace(
            labeled_namespace=namespace_with_disabled_kmp,
            label_key=KMP_VM_ASSIGNMENT_LABEL,
            expected_label_value=KMP_DISABLED_LABEL,
        )

    @pytest.mark.order(before=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(name=f"{DEPENDENCIES_NODE_ID_PREFIX}::test_kubemacpool_before_upgrade")
    def test_kubemacpool_before_upgrade(
        self,
        running_vm_upgrade_a,
        running_vm_upgrade_b,
        mac_pool,
        upgrade_bridge_marker_nad,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1082 # <skip-jira-utils-check>
        Polarion: CNV-2745
        """
        for vm in (running_vm_upgrade_a, running_vm_upgrade_b):
            assert mac_pool.mac_is_within_range(
                mac=get_vmi_mac_address_by_iface_name(vmi=vm.vmi, iface_name=upgrade_bridge_marker_nad.name)
            )

    @pytest.mark.sno
    @pytest.mark.ipv4
    @pytest.mark.order(before=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(name=f"{DEPENDENCIES_NODE_ID_PREFIX}::test_vm_connectivity_with_macspoofing_before_upgrade")
    def test_vm_connectivity_with_macspoofing_before_upgrade(
        self,
        vma_upgrade_mac_spoof,
        vmb_upgrade_mac_spoof,
        running_vma_upgrade_mac_spoof,
        running_vmb_upgrade_mac_spoof,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-4623 # <skip-jira-utils-check>
        Polarion: CNV-7343

        Added test to verify ping works when macspoof is set.
        Adding field should not break existing tests. However this test will not work if nftables are missing.
        """
        assert_ping_successful(
            src_vm=vma_upgrade_mac_spoof,
            dst_ip=lookup_iface_status_ip(
                vm=vmb_upgrade_mac_spoof,
                iface_name=vmb_upgrade_mac_spoof.interfaces[0],
                ip_family=4,
            ),
        )

    """ Post-upgrade tests """

    @pytest.mark.order(after=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(
        depends=[
            IUO_UPGRADE_TEST_DEPENDENCY_NODE_ID,
            f"{DEPENDENCIES_NODE_ID_PREFIX}::test_vm_have_2_interfaces_before_upgrade",
        ],
        scope=DEPENDENCY_SCOPE_SESSION,
    )
    def test_vm_have_2_interfaces_after_upgrade(self, running_vm_with_bridge):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1082 # <skip-jira-utils-check>
        Polarion: CNV-2989
        """
        assert len(running_vm_with_bridge.vmi.interfaces) == 2

    @pytest.mark.order(after=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(
        depends=[
            IUO_UPGRADE_TEST_DEPENDENCY_NODE_ID,
            f"{DEPENDENCIES_NODE_ID_PREFIX}::test_linux_bridge_before_upgrade",
        ],
        scope=DEPENDENCY_SCOPE_SESSION,
    )
    def test_linux_bridge_after_upgrade(
        self,
        subtests,
        running_vm_upgrade_a,
        running_vm_upgrade_b,
        upgrade_bridge_marker_nad,
        bridge_on_one_node,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1082 # <skip-jira-utils-check>
        Polarion: CNV-2748
        """
        iface = lookup_iface_status(vm=running_vm_upgrade_b, iface_name=upgrade_bridge_marker_nad.name)
        for ip in filter_link_local_addresses(ip_addresses=iface.ipAddresses):
            with subtests.test(msg=f"IPv{ip.version}"):
                assert_ping_successful(src_vm=running_vm_upgrade_a, dst_ip=ip)

    @pytest.mark.order(after=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(
        depends=[
            IUO_UPGRADE_TEST_DEPENDENCY_NODE_ID,
            f"{DEPENDENCIES_NODE_ID_PREFIX}::test_kubemacpool_before_upgrade",
        ],
        scope=DEPENDENCY_SCOPE_SESSION,
    )
    def test_kubemacpool_after_upgrade(
        self,
        running_vm_upgrade_a,
        running_vm_upgrade_b,
        mac_pool,
        upgrade_bridge_marker_nad,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1082 # <skip-jira-utils-check>
        Polarion: CNV-2746
        """
        for vm in (running_vm_upgrade_a, running_vm_upgrade_b):
            assert mac_pool.mac_is_within_range(
                mac=get_vmi_mac_address_by_iface_name(vmi=vm.vmi, iface_name=upgrade_bridge_marker_nad.name)
            )

    @pytest.mark.sno
    @pytest.mark.order(after=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(
        depends=[
            IUO_UPGRADE_TEST_DEPENDENCY_NODE_ID,
            f"{DEPENDENCIES_NODE_ID_PREFIX}::test_kubemacpool_disabled_ns_before_upgrade",
        ],
        scope=DEPENDENCY_SCOPE_SESSION,
    )
    def test_kubemacpool_disabled_ns_after_upgrade(
        self,
        namespace_with_disabled_kmp,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/KNIP-1082 # <skip-jira-utils-check>
        Polarion: CNV-5945
        """
        assert_label_in_namespace(
            labeled_namespace=namespace_with_disabled_kmp,
            label_key=KMP_VM_ASSIGNMENT_LABEL,
            expected_label_value=KMP_DISABLED_LABEL,
        )

    @pytest.mark.sno
    @pytest.mark.ipv4
    @pytest.mark.order(after=IUO_UPGRADE_TEST_ORDERING_NODE_ID)
    @pytest.mark.dependency(
        depends=[
            IUO_UPGRADE_TEST_DEPENDENCY_NODE_ID,
            f"{DEPENDENCIES_NODE_ID_PREFIX}::test_vm_connectivity_with_macspoofing_before_upgrade",
        ],
        scope=DEPENDENCY_SCOPE_SESSION,
    )
    def test_vm_connectivity_with_macspoofing_after_upgrade(
        self,
        vma_upgrade_mac_spoof,
        vmb_upgrade_mac_spoof,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-4623 # <skip-jira-utils-check>
        Polarion: CNV-7402

        Added test to verify ping works when macspoof is set.
        After upgrade, adding macspoofing in NAD should not make ping test to failed.
        This test is expected to fail if nftables are missing after upgrade.
        """
        assert_ping_successful(
            src_vm=vma_upgrade_mac_spoof,
            dst_ip=lookup_iface_status_ip(
                vm=vmb_upgrade_mac_spoof,
                iface_name=vmb_upgrade_mac_spoof.interfaces[0],
                ip_family=4,
            ),
        )
