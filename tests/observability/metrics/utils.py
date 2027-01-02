import logging
import math
import re
import shlex
import urllib
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime

import bitmath
import pytest
from _pytest.subtests import Subtests
from kubernetes.dynamic import DynamicClient
from ocp_resources.datavolume import DataVolume
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.resource import Resource
from ocp_resources.virtual_machine_cluster_instancetype import VirtualMachineClusterInstancetype
from ocp_resources.virtual_machine_cluster_preference import VirtualMachineClusterPreference
from ocp_resources.virtual_machine_instance_migration import VirtualMachineInstanceMigration
from ocp_utilities.monitoring import Prometheus
from pyhelper_utils.shell import run_ssh_commands
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from tests.observability.metrics.constants import (
    BINDING_NAME,
    BINDING_TYPE,
    GO_VERSION_STR,
    KUBE_VERSION_STR,
    KUBEVIRT_VMI_FILESYSTEM_BYTES,
    KUBEVIRT_VMI_FILESYSTEM_BYTES_WITH_MOUNT_POINT,
    KUBEVIRT_VMI_MIGRATION_END_TIME_SECONDS,
    KUBEVIRT_VMI_MIGRATION_START_TIME_SECONDS,
    METRICS_WITH_CNV_97013_BUG,
    MIGRATION_METRICS,
)
from utilities.artifactory import (
    cleanup_artifactory_secret_and_config_map,
    get_artifactory_config_map,
    get_artifactory_secret,
    get_test_artifact_server_url,
)
from utilities.constants import Images
from utilities.constants.cluster import NODE_STR
from utilities.constants.components import (
    VIRT_CONTROLLER,
    VIRT_HANDLER,
)
from utilities.constants.images import OS_FLAVOR_WINDOWS
from utilities.constants.instance_types import WINDOWS_11_PREFERENCE
from utilities.constants.storage import (
    CAPACITY,
    REGISTRY_STR,
    USED,
)
from utilities.constants.timeouts import (
    TIMEOUT_1MIN,
    TIMEOUT_2MIN,
    TIMEOUT_3MIN,
    TIMEOUT_4MIN,
    TIMEOUT_5MIN,
    TIMEOUT_5SEC,
    TIMEOUT_10SEC,
    TIMEOUT_15SEC,
    TIMEOUT_20SEC,
    TIMEOUT_30SEC,
    TIMEOUT_40MIN,
)
from utilities.jira import is_jira_open
from utilities.monitoring import get_metrics_value, validate_metrics_value
from utilities.storage import construct_datavolume_source_dict
from utilities.virt import VirtualMachineForTests, running_vm

LOGGER = logging.getLogger(__name__)
SINGLE_VM = 1
COUNT_THREE = 3


def get_vm_metrics(prometheus: Prometheus, query: str, vm_name: str, timeout: int = TIMEOUT_5MIN) -> list[dict] | None:
    """
    Performs Prometheus query, waits for the expected vm related metrics to show up in results,
    returns the query results

    Args:
        prometheus(Prometheus Object): Prometheus object.
        query(str): Prometheus query string (for strings with special characters they need to be parsed by the
        caller)
        vm_name(str): name of the vm to look for in prometheus query results
        timeout(int): Timeout value in seconds

    Returns:
        list: List of query results if appropriate vm name is found in the results.

    Raise:
        TimeoutExpiredError: if a given vm name does not show up in prometheus query results

    """
    sampler = TimeoutSampler(
        wait_timeout=timeout,
        sleep=5,
        func=prometheus.query_sampler,
        query=query,
    )
    sample = None
    try:
        for sample in sampler:
            if sample and vm_name in [name.get("metric").get("name") for name in sample]:
                return sample
    except TimeoutExpiredError:
        LOGGER.error(f'vm {vm_name} not found via prometheus query: "{query}" result: {sample}')
        raise
    return None


def assert_vm_metric_labels(
    prometheus: Prometheus, query: str, vm: VirtualMachineForTests, admin_client: DynamicClient
) -> None:
    """Validates that Prometheus metric results contain correct node and namespace labels for the VM.

    Args:
        prometheus: Prometheus client instance.
        query: Prometheus query string.
        vm: VM to validate metric labels for.
        admin_client: Admin client for privileged operations.
    """
    results = get_vm_metrics(prometheus=prometheus, query=query, vm_name=vm.name)
    assert results, f"query: {query} has no result for vm: {vm.name}"

    vmi_node = vm.vmi.get_node(privileged_client=admin_client)
    vm_results = [result["metric"] for result in results if result["metric"].get("name") == vm.name]
    expected_labels = {
        "namespace": vm.namespace,
        "node": vmi_node.name,
    }
    label_mismatches = [
        metric
        for metric in vm_results
        for label, expected_value in expected_labels.items()
        if metric.get(label) != expected_value
    ]
    assert not label_mismatches, (
        f"Metric label validation failed for vm {vm.name}. Expected: {expected_labels}, mismatched: {label_mismatches}"
    )


def is_swap_enabled(vm: VirtualMachineForTests, swap_name: str = r"\/dev\/zram0") -> bool:
    out = run_ssh_commands(host=vm.ssh_exec, commands=shlex.split("swapon --raw"))
    LOGGER.info(f"Swap: {out}")
    if not out:
        return False
    return bool(re.findall(f"{swap_name}", "".join(out)))


def enable_swap_fedora_vm(vm: VirtualMachineForTests) -> None:
    """
    Enable swap on on fedora vms

    Args:
       vm (VirtualMachineForTests): a VirtualMachineForTests, on which swap is to be enabled

    Raise:
        Asserts if swap memory is not enabled on a given vm
    """
    if not is_swap_enabled(vm=vm):
        swap_name = "myswap"
        for command in [
            f"dd if=/dev/zero of=/{swap_name} bs=1M count=1000",
            f"chmod 600 /{swap_name}",
            f"mkswap /{swap_name}",
            f"swapon /{swap_name}",
        ]:
            vm.ssh_exec.executor(sudo=True).run_cmd(cmd=shlex.split(command))

        assert is_swap_enabled(vm=vm, swap_name=swap_name), f"Failed to enable swap memory {swap_name} on {vm.name}"
    vm.ssh_exec.executor(sudo=True).run_cmd(cmd=shlex.split("sysctl vm.swappiness=100"))


def get_vm_cpu_info_from_prometheus(prometheus: Prometheus, vm_name: str) -> int | None:
    query = urllib.parse.quote_plus(
        f'kubevirt_vmi_node_cpu_affinity{{kubernetes_vmi_label_kubevirt_io_domain="{vm_name}"}}'
    )
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_1MIN,
        sleep=2,
        func=prometheus.query_sampler,
        query=query,
    )
    sample = None
    try:
        for sample in samples:
            if sample:
                return int(sample[0]["value"][1])
    except TimeoutExpiredError:
        LOGGER.error(f"Failed to get data from query '{query}' in time. Current data: {sample}")
        raise
    return None


def validate_vmi_node_cpu_affinity_with_prometheus(
    prometheus: Prometheus, vm: VirtualMachineForTests, admin_client: DynamicClient
) -> None:
    vm_cpu = vm.vmi.instance.spec.domain.cpu
    cpu_count_from_vm = (vm_cpu.threads or 1) * (vm_cpu.cores or 1) * (vm_cpu.sockets or 1)
    LOGGER.info(f"Cpu count from vm {vm.name}: {cpu_count_from_vm}")
    cpu_info_from_prometheus = get_vm_cpu_info_from_prometheus(prometheus=prometheus, vm_name=vm.name)
    LOGGER.info(f"CPU information from prometheus: {cpu_info_from_prometheus}")
    vmi_node = vm.vmi.get_node(privileged_client=admin_client)
    cpu_count_from_vm_node = int(vmi_node.instance.status.capacity.cpu)
    LOGGER.info(f"Cpu count from node {vmi_node.name}: {cpu_count_from_vm_node}")

    if cpu_count_from_vm > 1:
        cpu_count_from_vm_node = cpu_count_from_vm_node * cpu_count_from_vm

    assert cpu_count_from_vm_node == cpu_info_from_prometheus, (
        f"Actual CPU count {cpu_count_from_vm_node} not matching with "
        f"expected CPU count {cpu_info_from_prometheus} for VM CPU {cpu_count_from_vm}"
    )


def get_resource_object(
    admin_client: DynamicClient, related_objects: list, resource_kind, resource_name: str
) -> Resource | None:
    for related_obj in related_objects:
        if resource_kind.__name__ == related_obj["kind"]:
            namespace = related_obj.get("namespace")
            if namespace:
                return resource_kind(
                    client=admin_client,
                    name=resource_name,
                    namespace=namespace,
                )
            return resource_kind(
                client=admin_client,
                name=resource_name,
            )

    return None


def assert_virtctl_version_equal_metric_output(
    virtctl_server_version: dict[str, str], metric_output: list[dict[str, dict[str, str]]]
) -> None:
    mismatch_result = []
    metric_result = None
    for virt_handler_pod_metrics in metric_output:
        metric_result = virt_handler_pod_metrics.get("metric")
        if metric_result:
            if (
                metric_result[KUBE_VERSION_STR] != virtctl_server_version[KUBE_VERSION_STR]
                or metric_result[GO_VERSION_STR] != virtctl_server_version[GO_VERSION_STR]
            ):
                mismatch_result.append(metric_result)
    assert not mismatch_result, (
        f"Data mismatch, expected version results:{virtctl_server_version}\nactual results {metric_result}"
    )


def validate_metric_value_within_range(
    prometheus: Prometheus, metric_name: str, expected_value: float, timeout: int = TIMEOUT_4MIN
) -> None:
    samples = TimeoutSampler(
        wait_timeout=timeout,
        sleep=TIMEOUT_15SEC,
        func=get_metrics_value,
        prometheus=prometheus,
        metrics_name=metric_name,
    )
    sample: int | float = 0
    try:
        for sample in samples:
            if sample:
                sample = abs(float(sample))
                if sample * 0.95 <= abs(expected_value) <= sample * 1.05:
                    return
    except TimeoutExpiredError:
        LOGGER.info(
            f"Metric value of: {metric_name} is: {sample}, expected value:{expected_value},\n "
            f"The value should be between: {sample * 0.95}-{sample * 1.05}"
        )
        raise


def network_packets_received(
    vm: VirtualMachineForTests, interface_name: str, windows_wsl: bool = False
) -> dict[str, str]:
    ip_link_show_content = run_ssh_commands(
        host=vm.ssh_exec, commands=shlex.split(f"{'wsl' if windows_wsl else ''} ip -s link show")
    )[0]

    pattern = re.compile(
        rf".*?{re.escape(interface_name)}:.*?"  # Match the line with the interface name
        r"RX:.*?\n\s+(?P<rx_bytes>\d+)\s+(?P<rx_packets>\d+)\s+(?P<rx_errs>\d+)\s+(?P<rx_drop>\d+)\s+\d+\s+\d+.*?"
        r"TX:.*?\n\s+(?P<tx_bytes>\d+)\s+(?P<tx_packets>\d+)\s+(?P<tx_errs>\d+)\s+(?P<tx_drop>\d+)",
        re.DOTALL | re.IGNORECASE,
    )
    match = pattern.search(string=ip_link_show_content)

    if match:
        result = match.groupdict()
        LOGGER.info(f"Successfully parsed network stats: {result}")
        return result
    raise ValueError(f"No match found for interface '{interface_name}' in ip link show output : {ip_link_show_content}")


def compare_network_traffic_bytes_and_metrics(
    prometheus: Prometheus, vm: VirtualMachineForTests, network_packet_received: dict[str, str]
) -> bool:
    rx_tx_indicator = False
    metric_result = (
        prometheus
        .query(query=f"kubevirt_vmi_network_traffic_bytes_total{{name='{vm.name}'}}")
        .get("data")
        .get("result")
    )
    for entry in metric_result:
        entry_value = entry.get("value")[1]
        if int(entry_value) >= int(network_packet_received[f"{entry.get('metric').get('type')}_bytes"]):
            rx_tx_indicator = True
        else:
            break
    return bool(rx_tx_indicator)


def validate_network_traffic_metrics_value(
    prometheus: Prometheus, vm: VirtualMachineForTests, network_packet_received: dict[str, str]
) -> None:
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_4MIN,
        sleep=TIMEOUT_10SEC,
        func=compare_network_traffic_bytes_and_metrics,
        prometheus=prometheus,
        vm=vm,
        network_packet_received=network_packet_received,
    )
    try:
        for sample in samples:
            if sample:
                return
    except TimeoutExpiredError:
        LOGGER.error("Metric value and domistat value not correlate.")
        raise


def metric_result_output_dict_by_mountpoint(
    prometheus: Prometheus, capacity_or_used: str, vm_name: str
) -> dict[str, str]:
    return {
        entry["metric"]["mount_point"]: entry["value"][1]
        for entry in prometheus
        .query(query=KUBEVIRT_VMI_FILESYSTEM_BYTES.format(capacity_or_used=capacity_or_used, vm_name=vm_name))
        .get("data")
        .get("result")
    }


def compare_kubevirt_vmi_info_metric_with_vm_info(
    prometheus: Prometheus, query: str, expected_value: str, values_to_compare: dict
) -> None:
    """
    This function waiting of Prometheus query output to match expected value
    Args:
        prometheus (Prometheus): Prometheus object
        query (str): Prometheus query string
        expected_value (str): expected_value for the query
        values_to_compare (dict): entries with values from the vm to compare with prometheus

    """
    sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_1MIN,
        sleep=TIMEOUT_20SEC,
        func=prometheus.query_sampler,
        query=query,
    )
    missing_entries = None
    metric_value_field = None
    values_mismatch = None
    expected_entries = values_to_compare.keys()
    try:
        for sample in sampler:
            if sample and sample[0].get("metric"):
                query_result = sample[0]
                metric_fields = query_result["metric"]
                metric_value_field = query_result.get("value")[1]
                missing_entries = [entry for entry in expected_entries if entry not in metric_fields]
                if not missing_entries:
                    values_mismatch = {
                        field_name: (
                            f"Value from vm: {vm_command_value}, value from prometheus query: "
                            f"{metric_fields.get(field_name)}"
                        )
                        for field_name, vm_command_value in values_to_compare.items()
                        if metric_fields.get(field_name) != vm_command_value
                    }
                    if metric_value_field == expected_value and not values_mismatch:
                        return
                missing_entries = None
    except TimeoutExpiredError:
        LOGGER.error(
            f"timeout exception waiting Prometheus query to match expected value: {expected_value}\n"
            f"query: {query}, results: {metric_value_field}\n"
            f"missing entries: {missing_entries}, expected entries: {expected_entries}\n"
            f"The following values has a mismatch between metric and vm values: {values_mismatch}\n"
        )
        raise


def timestamp_to_seconds(timestamp: str) -> int:
    # Parse the timestamp with UTC timezone and convert to seconds
    dt = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")
    dt = dt.replace(tzinfo=UTC)  # Ensure it is treated as UTC
    return int(dt.timestamp())


def wait_for_non_empty_metrics_value(prometheus: Prometheus, metric_name: str) -> None:
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_3MIN,
        sleep=TIMEOUT_5SEC,
        func=get_metrics_value,
        prometheus=prometheus,
        metrics_name=metric_name,
    )
    sample = None
    try:
        for sample in samples:
            if sample:
                return
    except TimeoutExpiredError:
        LOGGER.info(f"Metric value of: {metric_name} is: {sample}, expected value: non empty value.")
        raise


def disk_file_system_info(vm: VirtualMachineForTests, admin_client: DynamicClient) -> dict[str, dict[str, str]]:
    lines = re.findall(
        r"fs\.(\d+)\.(mountpoint|total-bytes|used-bytes)\s*:\s*(.*)\s*",
        vm.vmi.execute_virsh_command(command="guestinfo --filesystem", privileged_client=admin_client),
        re.MULTILINE,
    )
    mount_points_and_values_dict: dict[str, dict[str, str]] = {}
    for fs_id, label, value in lines:
        mount_points_and_values_dict.setdefault(fs_id, {})[label] = value
    file_system_info = {
        info["mountpoint"]: {USED: info["used-bytes"], CAPACITY: info["total-bytes"]}
        for info in mount_points_and_values_dict.values()
        if "used-bytes" in info and "total-bytes" in info
    }
    assert file_system_info, "No mountpoints found with value."
    return file_system_info


def compare_metric_file_system_values_with_vm_file_system_values(
    prometheus: Prometheus,
    vm_for_test: VirtualMachineForTests,
    mount_point: str,
    capacity_or_used: str,
    admin_client: DynamicClient,
) -> None:
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_2MIN,
        sleep=TIMEOUT_15SEC,
        func=disk_file_system_info,
        vm=vm_for_test,
        admin_client=admin_client,
    )
    sample = None
    metric_value = None
    try:
        for sample in samples:
            if sample:
                metric_value = float(
                    get_metrics_value(
                        prometheus=prometheus,
                        metrics_name=KUBEVIRT_VMI_FILESYSTEM_BYTES_WITH_MOUNT_POINT.format(
                            capacity_or_used=capacity_or_used,
                            vm_name=vm_for_test.name,
                            mountpoint=f"{mount_point}\\" if mount_point.endswith("\\") else mount_point,
                        ),
                    )
                )
                virsh_raw = sample[mount_point].get(capacity_or_used)
                virsh_bytes = float(virsh_raw if virsh_raw.isdigit() else bitmath.parse_string_unsafe(virsh_raw).bytes)
                if math.isclose(metric_value, virsh_bytes, rel_tol=0.05):
                    return
    except TimeoutExpiredError:
        LOGGER.info(
            f"Value for mount point: {mount_point} from virsh command: {sample}\n "
            f"Result from metric for the mountpoint: {mount_point}: {metric_value}"
        )
        raise


def expected_metric_labels_and_values(
    expected_labels_and_values: dict[str, str], values_from_prometheus: dict[str, str]
) -> None:
    mismatch = {
        label: {
            (
                f"{label} metric result: {values_from_prometheus.get(label)}, "
                f"expected_label_results: {expected_label_results}"
            )
        }
        for label, expected_label_results in expected_labels_and_values.items()
        if values_from_prometheus.get(label) != expected_label_results
    }
    assert not mismatch, f"There is a missmatch in expected values and metric result: {mismatch}"


def validate_metric_value_with_round_down(
    prometheus: Prometheus, metric_name: str, expected_value: float, timeout: int = TIMEOUT_4MIN
) -> None:
    samples = TimeoutSampler(
        wait_timeout=timeout,
        sleep=TIMEOUT_15SEC,
        func=get_metrics_value,
        prometheus=prometheus,
        metrics_name=metric_name,
    )
    sample: int | float = 0
    try:
        for sample in samples:
            sample = round(float(sample))
            if sample and sample == abs(expected_value):
                return
    except TimeoutExpiredError:
        LOGGER.info(f"Metric int value of: {metric_name} is: {sample}, expected value:{expected_value}")
        raise


def binding_name_and_type_from_vm_or_vmi(vm_interface: dict[str, str]) -> dict[str, str]:
    binding_name_and_type = None
    for binding_name in ["masquerade", "bridge", "sriov"]:
        if vm_interface.get(binding_name):
            binding_name_and_type = {BINDING_NAME: binding_name, BINDING_TYPE: "core"}
    assert binding_name_and_type, f"vm interface {vm_interface} has not valid binding name."
    return binding_name_and_type


def validate_vnic_info(prometheus: Prometheus, vnic_info_to_compare: dict[str, str], metric_name: str) -> None:
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_30SEC,
        func=prometheus.query,
        query=metric_name,
    )
    mismatch_vnic_info = None
    try:
        for sample in samples:
            if sample and (result := sample.get("data", {}).get("result")):
                vnic_info_metric_result = result[0].get("metric")
                mismatch_vnic_info = {}
                for info, expected_value in vnic_info_to_compare.items():
                    actual_value = vnic_info_metric_result.get(info)
                    if actual_value != expected_value:
                        mismatch_vnic_info[info] = {f"Expected: {expected_value}", f"Actual: {actual_value}"}
                if not mismatch_vnic_info:
                    return
    except TimeoutExpiredError:
        LOGGER.error(f"There is a mismatch between expected and actual results:\n {mismatch_vnic_info}")
        raise


def get_metric_labels_non_empty_value(prometheus: Prometheus, metric_name: str) -> dict[str, str]:
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_30SEC,
        func=prometheus.query_sampler,
        query=metric_name,
    )
    sample = None
    try:
        for sample in samples:
            if sample and sample[0].get("metric"):
                return sample[0]["metric"]
    except TimeoutExpiredError:
        LOGGER.info(f"Metric value of: {metric_name} is: {sample}, expected value: non empty value.")
        raise
    # Unreachable at runtime (TimeoutSampler raises on timeout); mypy cannot know that, so it needs
    # an explicit raise to see that every path returns a value.
    raise TimeoutExpiredError(value=f"Metric {metric_name} did not report a non-empty value")


def get_metric_uid(prometheus: Prometheus, metric_name: str) -> str:
    """Poll `metric_name` until it reports a non-empty `uid` label, then return it.

    Does not delegate to `get_metric_labels_non_empty_value`: that helper only checks that
    the metric dict is non-empty, not that it specifically has a `uid` label, so indexing
    its result with `["uid"]` could raise KeyError on a transient sample missing that label
    instead of retrying.

    Blocks up to 5 minutes. Raises TimeoutExpiredError if no sample with a non-empty
    `uid` label is seen in that time.
    """
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_30SEC,
        func=prometheus.query_sampler,
        query=metric_name,
    )
    sample = None
    try:
        for sample in samples:
            for entry in sample or []:
                metric = entry.get("metric")
                if metric and metric.get("uid"):
                    return metric["uid"]
    except TimeoutExpiredError:
        LOGGER.error(f"Metric {metric_name} did not report a non-empty uid, last result: {sample}")
        raise
    # Unreachable at runtime (TimeoutSampler raises on timeout); mypy cannot know that, so it needs
    # an explicit raise to see that every path returns a value.
    raise TimeoutExpiredError(value=f"Metric {metric_name} did not report a non-empty uid")


def wait_for_metric_label_value(prometheus: Prometheus, metric_name: str, label: str, expected_value: str) -> None:
    """Poll `metric_name` until some returned series has `label` equal to `expected_value`.

    Unlike asserting on a single query, this tolerates more than one series matching
    `metric_name` transiently (e.g. an old and a new series briefly coexisting after a
    delete/recreate) by scanning every series in each sample rather than only the first.
    Blocks up to 5 minutes. Raises TimeoutExpiredError if no sample ever matches.
    """
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_30SEC,
        func=prometheus.query_sampler,
        query=metric_name,
    )
    sample = None
    try:
        for sample in samples:
            for entry in sample or []:
                metric = entry.get("metric")
                if metric and metric.get(label) == expected_value:
                    return
    except TimeoutExpiredError:
        LOGGER.error(f"Metric {metric_name} label {label} never equaled {expected_value}, last result: {sample}")
        raise


def wait_for_fresh_metric_uid(prometheus: Prometheus, metric_name: str, since: float) -> str:
    """Poll `metric_name` until a sample scraped at or after `since` (Unix epoch seconds) is
    seen, then return its `uid` label.

    A Prometheus query's evaluation time is not the scrape time of the sample it returns: an
    instant query can still return a sample scraped before `since` (e.g. right after an
    operation like a live migration completes, before the next scrape has happened). This
    guards against reading such a stale sample by checking each result's own sample
    timestamp. Blocks up to 5 minutes. Raises TimeoutExpiredError if no fresh sample with a
    non-empty `uid` label is seen in that time.
    """
    # An instant query's value[0] is the query evaluation time, not the returned sample's
    # scrape time, so it is always >= `since` and useless for freshness. Wrapping with
    # timestamp() makes the sample's own timestamp the query's value instead.
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_30SEC,
        func=prometheus.query_sampler,
        query=f"timestamp({metric_name})",
    )
    sample = None
    try:
        for sample in samples:
            for entry in sample or []:
                metric = entry.get("metric")
                value = entry.get("value")
                if metric and metric.get("uid") and value and float(value[1]) >= since:
                    return metric["uid"]
    except TimeoutExpiredError:
        LOGGER.error(f"Metric {metric_name} did not report a fresh sample since {since}, last result: {sample}")
        raise
    # Unreachable at runtime (TimeoutSampler raises on timeout); mypy cannot know that, so it needs
    # an explicit raise to see that every path returns a value.
    raise TimeoutExpiredError(value=f"Metric {metric_name} did not report a fresh sample since {since}")


@contextmanager
def create_windows11_wsl2_vm(
    dv_name: str,
    namespace: str,
    client: DynamicClient,
    vm_name: str,
    storage_class: str,
) -> Generator:
    """
    Create a Windows 11 WSL2 VM with a DataVolume template

    Args:
        dv_name (str): The name of the DataVolume
        namespace (str): The namespace of the VM
        client (DynamicClient): Client to use to create the VM.
        vm_name (str): The name of the VM
        storage_class (str): The storage class to use for the DataVolume
    """
    artifactory_secret = get_artifactory_secret(namespace=namespace, client=client)
    artifactory_config_map = get_artifactory_config_map(namespace=namespace, client=client)
    dv = DataVolume(
        client=client,
        name=dv_name,
        namespace=namespace,
        api_name="storage",
        source_dict=construct_datavolume_source_dict(
            source=REGISTRY_STR,
            url=f"{get_test_artifact_server_url(schema=REGISTRY_STR)}/docker-local/windows-qe/win_11:virtio",
            secret_name=artifactory_secret.name,
            cert_configmap_name=artifactory_config_map.name,
        ),
        size=Images.Windows.CONTAINER_DISK_DV_SIZE,
        storage_class=storage_class,
    )
    dv.to_dict()

    with VirtualMachineForTests(
        os_flavor=OS_FLAVOR_WINDOWS,
        name=vm_name,
        namespace=namespace,
        client=client,
        vm_instance_type=VirtualMachineClusterInstancetype(client=client, name="u1.large"),
        vm_preference=VirtualMachineClusterPreference(client=client, name=WINDOWS_11_PREFERENCE),
        data_volume_template={"metadata": dv.res["metadata"], "spec": dv.res["spec"]},
    ) as vm:
        try:
            running_vm(vm=vm, dv_wait_timeout=TIMEOUT_40MIN)
            yield vm
        finally:
            cleanup_artifactory_secret_and_config_map(
                artifactory_secret=artifactory_secret, artifactory_config_map=artifactory_config_map
            )


def get_vm_comparison_info_dict(vm: VirtualMachineForTests) -> dict[str, str]:
    return {
        "name": vm.name,
        "namespace": vm.namespace,
        "status": vm.printable_status.lower(),
    }


def get_vmi_guest_os_kernel_release_info_metric_from_vm(
    vm: VirtualMachineForTests, admin_client: DynamicClient, windows: bool = False
) -> dict[str, str]:
    guest_os_kernel_release = run_ssh_commands(
        host=vm.ssh_exec, commands=shlex.split("ver" if windows else "uname -r")
    )[0].strip()
    if windows:
        guest_os_kernel_release = re.search(r"\[Version\s(\d+\.\d+\.(\d+))", guest_os_kernel_release)
        assert guest_os_kernel_release, "OS kernel release version not found."
        guest_os_kernel_release = guest_os_kernel_release.group(2)
    virt_launcher_pod = vm.vmi.get_virt_launcher_pod(privileged_client=admin_client)
    return {
        "guest_os_kernel_release": guest_os_kernel_release,
        "namespace": vm.namespace,
        NODE_STR: virt_launcher_pod.node.name,
        "vmi_pod": virt_launcher_pod.name,
    }


def get_pvc_size_bytes(vm: VirtualMachineForTests) -> str:
    vm_dv_templates = vm.instance.spec.dataVolumeTemplates
    assert vm_dv_templates, "VM has no DataVolume templates"
    return str(
        int(
            bitmath.parse_string_unsafe(
                PersistentVolumeClaim(
                    name=vm_dv_templates[0].metadata.name,
                    namespace=vm.namespace,
                    client=vm.client,
                ).instance.spec.resources.requests.storage
            ).Byte.bytes
        )
    )


def validate_metric_value_greater_than_initial_value(
    prometheus: Prometheus,
    metric_name: str,
    initial_value: float,
    timeout: int = TIMEOUT_4MIN,
) -> None:
    samples = TimeoutSampler(
        wait_timeout=timeout,
        sleep=TIMEOUT_15SEC,
        func=get_metrics_value,
        prometheus=prometheus,
        metrics_name=metric_name,
    )
    sample = None
    try:
        for sample in samples:
            if sample:
                if float(sample) > initial_value:
                    return
    except TimeoutExpiredError:
        LOGGER.error(f"{sample} should be greater than {initial_value}")
        raise


def vnic_info_from_vm_or_vmi(vm_or_vmi: str, vm: VirtualMachineForTests) -> dict[str, str]:
    vm_spec = vm.vmi.instance.spec if vm_or_vmi == "vmi" else vm.instance.spec.template.spec
    vm_interface = vm_spec.domain.devices.interfaces[0]
    binding_name_and_type = binding_name_and_type_from_vm_or_vmi(vm_interface=vm_interface)
    return {
        "vnic_name": vm_spec.networks[0].name,
        BINDING_NAME: binding_name_and_type[BINDING_NAME],
        BINDING_TYPE: binding_name_and_type[BINDING_TYPE],
        "model": vm_interface.model,
    }


def validate_values_from_kube_application_aware_resourcequota_metric(
    prometheus,
    aaq_resource_hard_limit_and_used,
):
    expected_hard_limit, expected_used = aaq_resource_hard_limit_and_used

    def _get_metric_values():
        result = {}
        for item in prometheus.query_sampler(query="kube_application_aware_resourcequota"):
            if "value" in item:
                metric = item["metric"]
                resource = metric["resource"]
                metric_type = metric["type"]
                value = item["value"][1]
                value = int(value) if metric["unit"] == "bytes" else float(value)
                result.setdefault(resource, {})[metric_type] = value
        return result

    for metric_sample in TimeoutSampler(
        sleep=2,
        func=_get_metric_values,
        wait_timeout=TIMEOUT_1MIN,
    ):
        all_match = True

        for resource, expected_hard_value in expected_hard_limit.items():
            expected_used_value = expected_used.get(resource)
            actual_resource_metrics = metric_sample.get(resource, {})
            actual_hard_value = actual_resource_metrics.get("hard")
            actual_used_value = actual_resource_metrics.get("used")
            if actual_hard_value != expected_hard_value or actual_used_value != expected_used_value:
                all_match = False
                break

        if all_match:
            return metric_sample

    raise TimeoutError("Timed out waiting for Prometheus metrics to match expected values.")


def validate_vmi_sync_total_reported_and_positive(
    prometheus: Prometheus,
    metric_query: str,
) -> list[dict[str, str]]:
    """Polls until kubevirt_vmi_sync_total has positive values from both virt-controller and virt-handler.

    Args:
        prometheus: Prometheus client instance.
        metric_query: PromQL query for kubevirt_vmi_sync_total.

    Returns:
        List of Prometheus result dicts from the first passing sample.

    Raises:
        TimeoutExpiredError: If the metric does not stabilize within TIMEOUT_4MIN.
    """
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_4MIN,
        sleep=TIMEOUT_15SEC,
        func=prometheus.query_sampler,
        query=metric_query,
    )
    sample = None
    try:
        for sample in samples:
            if not sample or len(sample) < 2:
                continue
            pods = {result["metric"]["pod"] for result in sample}
            has_controller = any(pod.startswith(VIRT_CONTROLLER) for pod in pods)
            has_handler = any(pod.startswith(VIRT_HANDLER) for pod in pods)
            all_positive = all(float(result["value"][1]) > 0 for result in sample)
            if has_controller and has_handler and all_positive:
                return sample
    except TimeoutExpiredError:
        LOGGER.error(f"Expected entries from both virt-controller and virt-handler, got: {sample}")
        raise
    return []


def validate_vmi_sync_total_after_migration(
    prometheus: Prometheus,
    metric_query: str,
    initial_values: dict[str, float],
) -> None:
    """Polls until virt-controller values increase and a new virt-handler pod reports a positive value.

    Args:
        prometheus: Prometheus client instance.
        metric_query: PromQL query for kubevirt_vmi_sync_total.
        initial_values: Pod-to-value mapping captured before migration.

    Raises:
        TimeoutExpiredError: If the expected post-migration pattern is not observed within TIMEOUT_4MIN.
    """
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_4MIN,
        sleep=TIMEOUT_15SEC,
        func=prometheus.query_sampler,
        query=metric_query,
    )
    current_values = None
    try:
        for sample in samples:
            if sample:
                current_values = {result["metric"]["pod"]: float(result["value"][1]) for result in sample}
                controller_same_and_increased = all(
                    pod in current_values and current_values[pod] > value
                    for pod, value in initial_values.items()
                    if pod.startswith(VIRT_CONTROLLER)
                )
                new_handler_with_value = any(
                    pod.startswith(VIRT_HANDLER) and pod not in initial_values and value > 0
                    for pod, value in current_values.items()
                )
                if controller_same_and_increased and new_handler_with_value:
                    return
    except TimeoutExpiredError:
        LOGGER.error(f"Post-migration validation failed. Initial: {initial_values}, current: {current_values}")
        raise


def validate_metric_value_cleared(
    prometheus: Prometheus,
    metric_name: str,
    timeout: int = TIMEOUT_4MIN,
) -> None:
    """Polls until the metric returns no samples or all values are zero.

    Args:
        prometheus: Prometheus client instance.
        metric_name: PromQL query for the metric to check.
        timeout: Maximum wait time in seconds.

    Raises:
        TimeoutExpiredError: If the metric still has non-zero values after timeout.
    """
    samples = TimeoutSampler(
        wait_timeout=timeout,
        sleep=TIMEOUT_15SEC,
        func=prometheus.query_sampler,
        query=metric_name,
    )
    sample = None
    try:
        for sample in samples:
            if not sample or all(result["value"][1] == "0" for result in sample):
                return
    except TimeoutExpiredError:
        LOGGER.error(f"Metric {metric_name} still has non-zero values: {sample}")
        raise


def validate_dual_stream_migration_metrics(
    subtests: Subtests, prometheus: Prometheus, vm: VirtualMachineForTests, vmim: VirtualMachineInstanceMigration
) -> None:
    """Polls until dual stream migration metrics are collected.
    Args:
        subtests: Sub-tests object.
        prometheus: Prometheus client instance.
        vm: Virtual Machine object.
        vmim: Virtual Machine Migration object.
    """
    for metric in MIGRATION_METRICS:
        with subtests.test(msg=metric):
            if metric in METRICS_WITH_CNV_97013_BUG and is_jira_open(jira_id="CNV-98667"):
                pytest.xfail(reason=f"CNV-98667: {metric} returns no data during migration")
            if metric == KUBEVIRT_VMI_MIGRATION_START_TIME_SECONDS:
                validate_metrics_value(
                    prometheus=prometheus,
                    metric_name=KUBEVIRT_VMI_MIGRATION_START_TIME_SECONDS.format(vm_name=vm.name),
                    expected_value=str(
                        timestamp_to_seconds(timestamp=vm.vmi.instance.status.migrationState.startTimestamp)
                    ),
                )
            elif metric == KUBEVIRT_VMI_MIGRATION_END_TIME_SECONDS:
                vmim.wait_for_status(
                    status=vmim.Status.SUCCEEDED,
                    timeout=TIMEOUT_5MIN,
                )
                validate_metrics_value(
                    prometheus=prometheus,
                    metric_name=KUBEVIRT_VMI_MIGRATION_END_TIME_SECONDS.format(vm_name=vm.name),
                    expected_value=str(
                        timestamp_to_seconds(timestamp=vm.vmi.instance.status.migrationState.endTimestamp)
                    ),
                )
            else:
                validate_metric_value_greater_than_initial_value(
                    prometheus=prometheus,
                    metric_name=metric.format(vm_name=vm.name),
                    initial_value=0,
                )
