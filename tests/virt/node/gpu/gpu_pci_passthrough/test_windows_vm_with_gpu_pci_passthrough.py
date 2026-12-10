"""
GPU PCI Passthrough with Windows VM
"""

import logging

import pytest

from tests.os_params import WINDOWS_11, WINDOWS_11_TEMPLATE_LABELS, WINDOWS_2019, WINDOWS_2019_TEMPLATE_LABELS
from tests.virt.node.gpu.constants import GPU_DEVICE_NAME_STR
from tests.virt.node.gpu.utils import (
    restart_and_check_gpu_exists,
)
from tests.virt.utils import verify_gpu_device_exists_in_vm
from utilities.constants import Images
from utilities.guest_support import validate_pause_unpause_windows_vm

pytestmark = [
    pytest.mark.post_upgrade,
    pytest.mark.special_infra,
    pytest.mark.high_resource_vm,
    pytest.mark.gpu,
    pytest.mark.usefixtures("fail_if_device_unbound_to_vfiopci_driver", "hco_cr_with_permitted_hostdevices"),
]


LOGGER = logging.getLogger(__name__)
TESTS_CLASS_NAME = "TestPCIPassthroughWinHostDevicesSpec"


@pytest.mark.jira("CNV-102834", run=False)
@pytest.mark.parametrize(
    "golden_image_data_source_for_test_scope_class, gpu_vma",
    [
        pytest.param(
            {"os_dict": WINDOWS_11},
            {
                "vm_name": "win11-passthrough-vm",
                "template_labels": WINDOWS_11_TEMPLATE_LABELS,
                "host_device": GPU_DEVICE_NAME_STR,
                "cloned_dv_size": Images.Windows.DEFAULT_DV_SIZE,
            },
            id="test_win11_pci_passthrough",
        ),
        pytest.param(
            {"os_dict": WINDOWS_2019},
            {
                "vm_name": "win19-passthrough-vm",
                "template_labels": WINDOWS_2019_TEMPLATE_LABELS,
                "host_device": GPU_DEVICE_NAME_STR,
                "cloned_dv_size": Images.Windows.DEFAULT_DV_SIZE,
            },
            id="test_win19_pci_passthrough",
        ),
    ],
    indirect=True,
)
@pytest.mark.windows
class TestPCIPassthroughWinHostDevicesSpec:
    """
    Test PCI Passthrough with Windows VM using HostDevices Spec.
    """

    @pytest.mark.dependency(name=f"{TESTS_CLASS_NAME}::test_access_hostdevices_win_vm")
    def test_access_hostdevices_win_vm(self, supported_gpu_device, gpu_vma):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-4762 # <skip-jira-utils-check>
        Jira: https://redhat.atlassian.net/browse/CNV-4776 # <skip-jira-utils-check>
        Polarion: CNV-5646

        Test Device is accessible in Windows VM with hostdevices spec.
        """
        verify_gpu_device_exists_in_vm(vm=gpu_vma, supported_gpu_device=supported_gpu_device)

    @pytest.mark.dependency(depends=[f"{TESTS_CLASS_NAME}::test_access_hostdevices_win_vm"])
    def test_pause_unpause_hostdevices_win_vm(self, gpu_vma):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-4762 # <skip-jira-utils-check>
        Jira: https://redhat.atlassian.net/browse/CNV-4776 # <skip-jira-utils-check>
        Polarion: CNV-5647

        Test Windows VM with Device using hostdevices spec, can be paused and unpaused successfully.
        """
        validate_pause_unpause_windows_vm(vm=gpu_vma)

    @pytest.mark.dependency(depends=[f"{TESTS_CLASS_NAME}::test_access_hostdevices_win_vm"])
    def test_restart_hostdevices_win_vm(self, gpu_vma, supported_gpu_device):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-4762 # <skip-jira-utils-check>
        Jira: https://redhat.atlassian.net/browse/CNV-4776 # <skip-jira-utils-check>
        Polarion: CNV-5648

        Test Windows VM with Device using hostdevices spec, can be restarted successfully.
        """
        restart_and_check_gpu_exists(vm=gpu_vma, supported_gpu_device=supported_gpu_device)

    @pytest.mark.dependency(name=f"{TESTS_CLASS_NAME}::test_access_gpus_win_vm")
    def test_access_gpus_win_vm(self, gpu_vma, updated_vm_gpus_spec, supported_gpu_device):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-4762 # <skip-jira-utils-check>
        Jira: https://redhat.atlassian.net/browse/CNV-4776 # <skip-jira-utils-check>
        Polarion: CNV-5742

        Test Device is accessible in Windows VM with gpus spec.
        """
        restart_and_check_gpu_exists(vm=gpu_vma, supported_gpu_device=supported_gpu_device)

    @pytest.mark.dependency(depends=[f"{TESTS_CLASS_NAME}::test_access_gpus_win_vm"])
    def test_pause_unpause_gpus_win_vm(self, gpu_vma):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-4762 # <skip-jira-utils-check>
        Jira: https://redhat.atlassian.net/browse/CNV-4776 # <skip-jira-utils-check>
        Polarion: CNV-5743

        Test Windows VM with Device using gpus spec, can be paused and unpaused successfully.
        """
        validate_pause_unpause_windows_vm(vm=gpu_vma)

    @pytest.mark.dependency(depends=[f"{TESTS_CLASS_NAME}::test_access_gpus_win_vm"])
    def test_restart_gpus_win_vm(self, gpu_vma, supported_gpu_device):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-4776 # <skip-jira-utils-check>
        Jira: https://redhat.atlassian.net/browse/CNV-4762 # <skip-jira-utils-check>
        Polarion: CNV-5744

        Test Windows VM with Device using gpus spec, can be restarted successfully.
        """
        restart_and_check_gpu_exists(vm=gpu_vma, supported_gpu_device=supported_gpu_device)
