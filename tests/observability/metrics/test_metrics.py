import pytest

from tests.observability.metrics.constants import (
    KUBEVIRT_VM_INFO,
    KUBEVIRT_VMI_INFO,
)
from tests.observability.metrics.utils import (
    assert_vm_metric_labels,
    compare_kubevirt_vmi_info_metric_with_vm_info,
)
from utilities.constants.monitoring import KUBEVIRT_HCO_HYPERCONVERGED_CR_EXISTS
from utilities.monitoring import validate_metrics_value

pytestmark = [pytest.mark.post_upgrade, pytest.mark.sno]


class TestMetricsLinux:
    @pytest.mark.s390x
    def test_cnv_vmi_monitoring_metrics_linux_vm(
        self, admin_client, prometheus, single_metric_vm, cnv_vmi_monitoring_metrics_matrix__function__
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-36659 # <skip-jira-utils-check>
        Polarion: CNV-11906

        Tests validating ability to perform various prometheus api queries on various metrics against a given vm
        and validates appropriate label information (node, namespace) exists for those metrics.
        """
        assert_vm_metric_labels(
            prometheus=prometheus,
            query=cnv_vmi_monitoring_metrics_matrix__function__,
            vm=single_metric_vm,
            admin_client=admin_client,
        )


@pytest.mark.tier3
@pytest.mark.windows
class TestMetricsWindows:
    def test_cnv_vmi_monitoring_metrics_windows_vm(
        self,
        admin_client,
        prometheus,
        windows_vm_for_test,
        cnv_vmi_monitoring_metrics_matrix__function__,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-36659 # <skip-jira-utils-check>
        Polarion: CNV-11880
        """
        assert_vm_metric_labels(
            prometheus=prometheus,
            query=cnv_vmi_monitoring_metrics_matrix__function__,
            vm=windows_vm_for_test,
            admin_client=admin_client,
        )


@pytest.mark.s390x
@pytest.mark.conformance
def test_cnv_installation_with_hco_cr_metrics(
    prometheus,
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-5810 # <skip-jira-utils-check>
    Polarion: CNV-10438
    """
    validate_metrics_value(
        prometheus=prometheus,
        metric_name=KUBEVIRT_HCO_HYPERCONVERGED_CR_EXISTS,
        expected_value="1",
    )


class TestVMIMetricsLinuxVms:
    @pytest.mark.s390x
    def test_metric_kubevirt_vm_info(self, prometheus, single_metric_vm, linux_vm_info_to_compare):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-36659 # <skip-jira-utils-check>
        Polarion: CNV-11862
        """
        compare_kubevirt_vmi_info_metric_with_vm_info(
            prometheus=prometheus,
            query=KUBEVIRT_VM_INFO.format(vm_name=single_metric_vm.name),
            expected_value="1",
            values_to_compare=linux_vm_info_to_compare,
        )

    def test_kubevirt_vmi_info_has_panic_device_true_linux(self, prometheus, vm_with_panic_device):
        """
        Test that kubevirt_vmi_info reports has_panic_device="true" for a virtual machine
        configured with a panic device.

        Jira: https://redhat.atlassian.net/browse/CNV-95849  # <skip-jira-utils-check>

        Preconditions:
            - Running Linux virtual machine configured with a panic device

        Steps:
            1. Query kubevirt_vmi_info for the virtual machine

        Expected:
            - The has_panic_device label on kubevirt_vmi_info equals "true"
        """
        compare_kubevirt_vmi_info_metric_with_vm_info(
            prometheus=prometheus,
            query=KUBEVIRT_VMI_INFO.format(vm_name=vm_with_panic_device.name),
            expected_value="1",
            values_to_compare={"has_panic_device": "true"},
        )


@pytest.mark.tier3
@pytest.mark.windows
class TestVMIMetricsWindowsVms:
    def test_kubevirt_vmi_info_windows(self, prometheus, windows_vm_for_test, vmi_guest_os_kernel_release_info_windows):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-36659 # <skip-jira-utils-check>
        Polarion: CNV-11861
        """
        compare_kubevirt_vmi_info_metric_with_vm_info(
            prometheus=prometheus,
            query=KUBEVIRT_VMI_INFO.format(vm_name=windows_vm_for_test.name),
            expected_value="1",
            values_to_compare=vmi_guest_os_kernel_release_info_windows,
        )

    def test_metric_kubevirt_vm_info_windows(self, prometheus, windows_vm_for_test, windows_vm_info_to_compare):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-36659 # <skip-jira-utils-check>
        Polarion: CNV-11863
        """
        compare_kubevirt_vmi_info_metric_with_vm_info(
            prometheus=prometheus,
            query=KUBEVIRT_VM_INFO.format(vm_name=windows_vm_for_test.name),
            expected_value="1",
            values_to_compare=windows_vm_info_to_compare,
        )

    def test_kubevirt_vmi_info_has_panic_device_false_windows(self, prometheus, windows_vm_without_panic_device):
        """
        Test that kubevirt_vmi_info reports has_panic_device="false" for a Windows virtual machine
        that does not have a panic device configured.

        Jira: https://redhat.atlassian.net/browse/CNV-95849  # <skip-jira-utils-check>

        Preconditions:
            - Running Windows virtual machine without a panic device configured

        Steps:
            1. Query kubevirt_vmi_info for the virtual machine

        Expected:
            - The has_panic_device label on kubevirt_vmi_info equals "false"
        """
        compare_kubevirt_vmi_info_metric_with_vm_info(
            prometheus=prometheus,
            query=KUBEVIRT_VMI_INFO.format(vm_name=windows_vm_without_panic_device.name),
            expected_value="1",
            values_to_compare={"has_panic_device": "false"},
        )

    def test_kubevirt_vmi_info_has_panic_device_true_windows(
        self, prometheus, windows_vm_with_panic_device_metrics_test
    ):
        """
        Test that kubevirt_vmi_info reports has_panic_device="true" for a Windows virtual machine
        configured with a panic device.

        Jira: https://redhat.atlassian.net/browse/CNV-95849  # <skip-jira-utils-check>

        Preconditions:
            - Running Windows virtual machine configured with a panic device

        Steps:
            1. Query kubevirt_vmi_info for the virtual machine

        Expected:
            - The has_panic_device label on kubevirt_vmi_info equals "true"
        """
        compare_kubevirt_vmi_info_metric_with_vm_info(
            prometheus=prometheus,
            query=KUBEVIRT_VMI_INFO.format(vm_name=windows_vm_with_panic_device_metrics_test.name),
            expected_value="1",
            values_to_compare={"has_panic_device": "true"},
        )
