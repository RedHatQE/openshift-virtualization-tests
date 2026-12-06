from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pytest_testconfig import config as py_config

from tests.virt.cluster.longevity_tests.constants import (
    LINUX_DV_PARAMS,
    LINUX_OS_PREFIX,
    LINUX_VM_PARAMS,
    WINDOWS_DV_PARAMS,
    WINDOWS_OS_PREFIX,
    WINDOWS_VM_PARAMS,
    WSL2_DV_PARAMS,
    WSL2_VM_PARAMS,
)
from tests.virt.cluster.longevity_tests.utils import run_migration_loop

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

    from utilities.virt import VirtualMachineForTests

pytestmark = pytest.mark.longevity


@pytest.mark.s390x
@pytest.mark.parametrize(
    "multi_dv, multi_vms",
    [
        pytest.param(
            {"dv_params": LINUX_DV_PARAMS},
            {"vm_params": LINUX_VM_PARAMS},
        )
    ],
    indirect=True,
)
def test_migration_storm_linux_vms(
    admin_client: DynamicClient, linux_vms_with_pids: dict[str, dict[str, VirtualMachineForTests]]
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-16058 # <skip-jira-utils-check>
    Polarion: CNV-8310
    """
    run_migration_loop(
        client=admin_client,
        iterations=int(py_config["linux_iterations"]),
        vms_with_pids=linux_vms_with_pids,
        os_type=LINUX_OS_PREFIX,
    )


@pytest.mark.parametrize(
    "multi_dv, multi_vms",
    [
        pytest.param(
            {"dv_params": WINDOWS_DV_PARAMS},
            {"vm_params": WINDOWS_VM_PARAMS},
        )
    ],
    indirect=True,
)
@pytest.mark.special_infra
@pytest.mark.windows
@pytest.mark.high_resource_vm
def test_migration_storm_windows_vms(
    admin_client: DynamicClient, windows_vms_with_pids: dict[str, dict[str, VirtualMachineForTests]]
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-16058 # <skip-jira-utils-check>
    Polarion: CNV-8311
    """
    run_migration_loop(
        client=admin_client,
        iterations=int(py_config["windows_iterations"]),
        vms_with_pids=windows_vms_with_pids,
        os_type=WINDOWS_OS_PREFIX,
    )


@pytest.mark.special_infra
@pytest.mark.windows
@pytest.mark.high_resource_vm
@pytest.mark.parametrize(
    "multi_dv, multi_vms",
    [
        pytest.param(
            {"dv_params": [WSL2_DV_PARAMS]},
            {"vm_params": [WSL2_VM_PARAMS]},
        )
    ],
    indirect=True,
)
def test_migration_storm_wsl2_vms(
    admin_client: DynamicClient, wsl2_vms_with_pids: dict[str, dict[str, VirtualMachineForTests]]
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-25129 # <skip-jira-utils-check>
    Polarion: CNV-9692
    """
    run_migration_loop(
        client=admin_client,
        iterations=int(py_config["windows_iterations"]),
        vms_with_pids=wsl2_vms_with_pids,
        os_type=WINDOWS_OS_PREFIX,
        wsl2_guest=True,
    )
