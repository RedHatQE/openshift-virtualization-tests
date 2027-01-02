from __future__ import annotations

import logging
import shlex
from typing import TYPE_CHECKING

import pytest
from ocp_resources.resource import ResourceEditor
from pytest_testconfig import config as py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from tests.utils import start_stress_on_vm
from tests.virt.constants import REMOVE_NEWLINE
from tests.virt.utils import build_node_affinity_dict
from utilities.constants import Images
from utilities.constants.timeouts import (
    TIMEOUT_5MIN,
    TIMEOUT_5SEC,
    TIMEOUT_20MIN,
)
from utilities.infra import ExecCommandOnPod
from utilities.registry import resolve_container_image
from utilities.virt import VirtualMachineForTests, migrate_vm_and_verify, running_vm

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

LOGGER = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.usefixtures("swap_is_available_on_nodes"),
    pytest.mark.swap,
]

MEMORY_SWAP_MAX_PATH = "/sys/fs/cgroup/memory.swap.max"
MEMORY_SWAP_CURRENT_PATH = "/sys/fs/cgroup/memory.swap.current"

SWAP_LABEL_KEY = "swap-label"
SWAP_LABEL_VALUE = "test"
SWAP_TEST_LABEL = {SWAP_LABEL_KEY: SWAP_LABEL_VALUE}


def wait_virt_launcher_pod_using_swap(vm, admin_client):
    sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_5SEC,
        func=vm.vmi.get_virt_launcher_pod(privileged_client=admin_client).execute,
        command=shlex.split(f"bash -c 'cat {MEMORY_SWAP_CURRENT_PATH} | {REMOVE_NEWLINE}'"),
        container="compute",
    )
    sample = []
    try:
        for sample in sampler:
            if sample and int(sample) > 0:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"virt-launcher pod does not use swap, current value: {sample}")
        raise


@pytest.fixture(scope="class")
def node_with_min_memory_labeled_for_swap_test(node_with_least_available_memory):
    with ResourceEditor(patches={node_with_least_available_memory: {"metadata": {"labels": SWAP_TEST_LABEL}}}):
        yield


@pytest.fixture(scope="class")
def node_with_max_memory_labeled_for_swap_test(node_with_most_available_memory):
    with ResourceEditor(patches={node_with_most_available_memory: {"metadata": {"labels": SWAP_TEST_LABEL}}}):
        yield


@pytest.fixture(scope="class")
def node_affinity_for_swap_label():
    return build_node_affinity_dict(key=SWAP_LABEL_KEY, values=[SWAP_LABEL_VALUE])


@pytest.fixture(scope="package")
def swap_is_available_on_nodes(workers, workers_utility_pods):
    nodes_without_swap = []
    for node in workers:
        pod_exec = ExecCommandOnPod(utility_pods=workers_utility_pods, node=node)
        if not pod_exec.exec(command="swapon -s"):
            nodes_without_swap.append(node.name)

    assert not nodes_without_swap, f"SWAP is not active on all worker nodes, Nodes without swap: {nodes_without_swap}"


@pytest.fixture(scope="class")
def calculated_vm_memory_size(available_memory_per_node, node_with_least_available_memory):
    # Due to memory overcommit, the pod created with less memory
    # Increasing memory to be able to overload the node
    return available_memory_per_node[node_with_least_available_memory].bytes * 1.8


@pytest.fixture(scope="class")
def vm_for_swap_usage_test(
    admin_client,
    unprivileged_client,
    cpu_for_migration,
    namespace,
    calculated_vm_memory_size,
    node_affinity_for_swap_label,
):
    with VirtualMachineForTests(
        name="vm-for-swap-usage-test",
        namespace=namespace.name,
        client=unprivileged_client,
        cpu_model=cpu_for_migration,
        memory_guest=calculated_vm_memory_size,
        image=resolve_container_image(
            image=Images.Fedora.FEDORA_CONTAINER_IMAGE,
            architecture=py_config["cpu_arch"],
            client=admin_client,
        ),
        vm_affinity=node_affinity_for_swap_label,
    ) as vm:
        running_vm(vm=vm)
        yield vm


@pytest.fixture(scope="class")
def swap_vm_stress_started(vm_for_swap_usage_test):
    start_stress_on_vm(
        vm=vm_for_swap_usage_test,
        stress_command="nohup stress-ng --vm 1 --vm-bytes 100% --vm-method zero-one -t 30m --vm-keep &> /dev/null &",
    )


@pytest.fixture()
def vm_with_different_qos(request, admin_client, unprivileged_client, namespace):
    with VirtualMachineForTests(
        name=request.param["name"],
        namespace=namespace.name,
        client=unprivileged_client,
        memory_requests=Images.Fedora.DEFAULT_MEMORY_SIZE,
        memory_limits=request.param.get("memory_limits"),
        image=resolve_container_image(
            image=Images.Fedora.FEDORA_CONTAINER_IMAGE,
            architecture=py_config["cpu_arch"],
            client=admin_client,
        ),
    ) as vm:
        running_vm(vm=vm, check_ssh_connectivity=False)
        yield vm


@pytest.mark.parametrize(
    "vm_with_different_qos",
    [
        pytest.param(
            {"name": "burstable-vm"},
            id="Burstable_QoS",
        ),
        pytest.param(
            {"name": "guaranteed-vm", "memory_limits": Images.Fedora.DEFAULT_MEMORY_SIZE},
            marks=[
                pytest.mark.jira("CNV-98658", run=False),
            ],
            id="Guaranteed_QoS",
        ),
    ],
    indirect=True,
)
def test_swap_status_on_pod(admin_client, vm_with_different_qos):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-22314 # <skip-jira-utils-check>
    Polarion: CNV-11530
    Polarion: CNV-11488
    """
    swap_max = vm_with_different_qos.vmi.get_virt_launcher_pod(privileged_client=admin_client).execute(
        command=shlex.split(f"bash -c 'cat {MEMORY_SWAP_MAX_PATH} | {REMOVE_NEWLINE}'")
    )
    assert swap_max not in ["0", "max"] if "burstable" in vm_with_different_qos.name else swap_max == "0", (
        f"Incorrect value in {MEMORY_SWAP_MAX_PATH}: {swap_max} for VM {vm_with_different_qos.name}"
    )


class TestVMCanUseSwap:
    @pytest.mark.dependency(name="test_virt_launcher_pod_use_swap")
    def test_virt_launcher_pod_use_swap(
        self,
        admin_client,
        hco_memory_overcommit_increased,
        node_with_min_memory_labeled_for_swap_test,
        vm_for_swap_usage_test,
        swap_vm_stress_started,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-22314 # <skip-jira-utils-check>
        Polarion: CNV-11258
        """
        wait_virt_launcher_pod_using_swap(vm=vm_for_swap_usage_test, admin_client=admin_client)

    @pytest.mark.dependency(depends=["test_virt_launcher_pod_use_swap"])
    @pytest.mark.usefixtures(
        "node_with_max_memory_labeled_for_swap_test",
        "migration_policy_with_allow_auto_converge",
    )
    def test_migrate_vm_using_swap(self, admin_client: DynamicClient, vm_for_swap_usage_test: VirtualMachineForTests):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-22314 # <skip-jira-utils-check>
        Polarion: CNV-11259
        """
        migrate_vm_and_verify(
            vm=vm_for_swap_usage_test, client=admin_client, check_ssh_connectivity=True, timeout=TIMEOUT_20MIN
        )
