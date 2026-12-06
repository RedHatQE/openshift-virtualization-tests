import logging
from datetime import UTC, datetime
from urllib.parse import urlparse

import bitmath
import pytest
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.virtual_machine import VirtualMachine
from ocp_resources.virtual_machine_instance_migration import (
    VirtualMachineInstanceMigration,
)
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from tests.observability.metrics.constants import (
    KUBEVIRT_CONSOLE_ACTIVE_CONNECTIONS_BY_VMI,
    KUBEVIRT_VM_CREATED_BY_POD_TOTAL,
    KUBEVIRT_VM_DISK_ALLOCATED_SIZE_BYTES,
    KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_COUNT_SUCCEEDED,
    KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_SUM_SUCCEEDED,
    KUBEVIRT_VMI_SYNC_TOTAL,
    KUBEVIRT_VNC_ACTIVE_CONNECTIONS_BY_VMI,
    SUM_KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_BUCKET_SUCCEEDED,
)
from tests.observability.metrics.utils import (
    compare_metric_file_system_values_with_vm_file_system_values,
    get_pvc_size_bytes,
    timestamp_to_seconds,
    validate_metric_value_cleared,
    validate_metric_value_greater_than_initial_value,
    validate_vmi_sync_total_after_migration,
    validate_vmi_sync_total_reported_and_positive,
    validate_vnic_info,
)
from utilities.constants.pytest import QUARANTINED
from utilities.constants.storage import (
    CAPACITY,
    USED,
)
from utilities.constants.timeouts import (
    TIMEOUT_2MIN,
    TIMEOUT_3MIN,
    TIMEOUT_30SEC,
)
from utilities.constants.virt import MIGRATION_POLICY_VM_LABEL
from utilities.infra import get_node_selector_dict
from utilities.monitoring import get_metrics_value, validate_metrics_value
from utilities.virt import VirtualMachineForTests, fedora_vm_body, running_vm

LOGGER = logging.getLogger(__name__)


def get_last_transition_time(vm):
    for condition in vm.instance.get("status", {}).get("conditions"):
        if condition.get("type") == vm.Condition.READY:
            last_transition_time = condition.get("lastTransitionTime")
            return int((datetime.strptime(last_transition_time, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)).timestamp())


def check_vm_last_transition_metric_value(prometheus, metric, vm):
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_2MIN,
        sleep=TIMEOUT_30SEC,
        func=get_metrics_value,
        prometheus=prometheus,
        metrics_name=f"{metric}{{name='{vm.name}'}}",
    )
    sample, last_transition_time = None, None
    try:
        for sample in samples:
            if sample:
                last_transition_time = get_last_transition_time(vm=vm)
                if int(sample) == last_transition_time:
                    break
    except TimeoutExpiredError:
        LOGGER.error(f"Metric value: {sample} does not match vm's last transition timestamp: {last_transition_time}")
        raise


@pytest.fixture()
def stopped_vm_metric_1(vm_metric_1):
    vm_metric_1.stop(wait=True)


@pytest.fixture()
def vm_in_error_state(namespace, unprivileged_client):
    vm_name = "vm-in-error-state"
    with VirtualMachineForTests(
        name=vm_name,
        namespace=namespace.name,
        body=fedora_vm_body(name=vm_name),
        node_selector=get_node_selector_dict(node_selector="non-existent-node"),
        client=unprivileged_client,
    ) as vm:
        vm.start()
        vm.wait_for_specific_status(status=VirtualMachine.Status.ERROR_UNSCHEDULABLE)
        yield vm


@pytest.fixture()
def pvc_for_vm_in_starting_state(unprivileged_client, namespace):
    with PersistentVolumeClaim(
        name="vm-in-starting-state-pvc",
        namespace=namespace.name,
        accessmodes=PersistentVolumeClaim.AccessMode.RWX,
        size="1Gi",
        pvlabel="non-existent-pv",
        client=unprivileged_client,
    ) as pvc:
        yield pvc


@pytest.fixture()
def vm_in_starting_state(namespace, unprivileged_client, pvc_for_vm_in_starting_state):
    vm_name = "vm-in-starting-state"
    with VirtualMachineForTests(
        name=vm_name,
        namespace=namespace.name,
        body=fedora_vm_body(name=vm_name),
        pvc=pvc_for_vm_in_starting_state,
        client=unprivileged_client,
    ) as vm:
        vm.start()
        vm.wait_for_specific_status(status=VirtualMachine.Status.WAITING_FOR_VOLUME_BINDING)
        yield vm


@pytest.fixture(scope="class")
def vm_metric_1(namespace, unprivileged_client, cluster_common_node_cpu):
    vm_name = "vm-metrics-1"
    with VirtualMachineForTests(
        name=vm_name,
        namespace=namespace.name,
        body=fedora_vm_body(name=vm_name),
        client=unprivileged_client,
        additional_labels=MIGRATION_POLICY_VM_LABEL,
        cpu_model=cluster_common_node_cpu,
    ) as vm:
        running_vm(vm=vm, wait_for_interfaces=False, check_ssh_connectivity=False)
        yield vm


@pytest.fixture()
def vm_metric_1_vmim(admin_client, vm_metric_1):
    with VirtualMachineInstanceMigration(
        name="vm-metric-1-vmim",
        namespace=vm_metric_1.namespace,
        vmi_name=vm_metric_1.vmi.name,
        client=admin_client,
    ) as vmim:
        vmim.wait_for_status(status=vmim.Status.RUNNING, timeout=TIMEOUT_3MIN)
        yield


class TestVMStatusLastTransitionMetrics:
    @pytest.mark.s390x
    def test_vm_running_status_metrics(self, prometheus, vm_metric_1):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-15606 # <skip-jira-utils-check>
        Polarion: CNV-9661
        """
        check_vm_last_transition_metric_value(
            prometheus=prometheus,
            metric="kubevirt_vm_running_status_last_transition_timestamp_seconds",
            vm=vm_metric_1,
        )

    @pytest.mark.s390x
    def test_vm_error_status_metrics(self, prometheus, vm_in_error_state):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-15606 # <skip-jira-utils-check>
        Polarion: CNV-9662
        """
        check_vm_last_transition_metric_value(
            prometheus=prometheus,
            metric="kubevirt_vm_error_status_last_transition_timestamp_seconds",
            vm=vm_in_error_state,
        )

    @pytest.mark.s390x
    def test_vm_migrating_status_metrics(
        self, skip_if_no_common_cpu, prometheus, vm_metric_1, migration_policy_with_bandwidth, vm_metric_1_vmim
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-15606 # <skip-jira-utils-check>
        Polarion: CNV-9665
        """
        check_vm_last_transition_metric_value(
            prometheus=prometheus,
            metric="kubevirt_vm_migrating_status_last_transition_timestamp_seconds",
            vm=vm_metric_1,
        )

    @pytest.mark.s390x
    def test_vm_non_running_status_metrics(self, prometheus, vm_metric_1, stopped_vm_metric_1):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-15606 # <skip-jira-utils-check>
        Polarion: CNV-9664
        """
        check_vm_last_transition_metric_value(
            prometheus=prometheus,
            metric="kubevirt_vm_non_running_status_last_transition_timestamp_seconds",
            vm=vm_metric_1,
        )

    @pytest.mark.s390x
    @pytest.mark.xfail(
        reason=f"{QUARANTINED}: Storage Classes act differently when "
        f"attaching broken pvc and stuck in other state than expected; tracked in CNV-76518 ",
        run=False,
    )
    def test_vm_starting_status_metrics(self, prometheus, vm_in_starting_state):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-15606 # <skip-jira-utils-check>
        Polarion: CNV-9751
        """
        check_vm_last_transition_metric_value(
            prometheus=prometheus,
            metric="kubevirt_vm_starting_status_last_transition_timestamp_seconds",
            vm=vm_in_starting_state,
        )


@pytest.mark.parametrize(
    "vm_for_test",
    [pytest.param("console-vm-test")],
    indirect=True,
)
@pytest.mark.usefixtures("vm_for_test")
class TestVmConsolesAndVmCreateDateTimestampMetrics:
    @pytest.mark.s390x
    def test_kubevirt_console_active_connections(self, prometheus, vm_for_test, connected_vm_console_successfully):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-29829 # <skip-jira-utils-check>
        Polarion: CNV-11024
        """
        validate_metrics_value(
            prometheus=prometheus,
            metric_name=KUBEVIRT_CONSOLE_ACTIVE_CONNECTIONS_BY_VMI.format(vm_name=vm_for_test.name),
            expected_value="1",
        )

    @pytest.mark.s390x
    def test_kubevirt_vnc_active_connections(self, prometheus, vm_for_test, connected_vnc_console):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-29829 # <skip-jira-utils-check>
        Polarion: CNV-10842
        """
        validate_metrics_value(
            prometheus=prometheus,
            metric_name=KUBEVIRT_VNC_ACTIVE_CONNECTIONS_BY_VMI.format(vm_name=vm_for_test.name),
            expected_value="1",
        )

    @pytest.mark.s390x
    def test_metric_kubevirt_vm_create_date_timestamp_seconds(self, prometheus, vm_for_test):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-48213 # <skip-jira-utils-check>
        Polarion: CNV-11805
        """
        validate_metrics_value(
            prometheus=prometheus,
            metric_name=f"kubevirt_vm_create_date_timestamp_seconds{{name='{vm_for_test.name}'}}",
            expected_value=str(timestamp_to_seconds(timestamp=vm_for_test.instance.metadata.creationTimestamp)),
        )


@pytest.mark.parametrize("vm_for_test", [pytest.param("file-system-metrics")], indirect=True)
class TestVmiFileSystemMetricsLinux:
    @pytest.mark.parametrize(
        "file_system_metric_mountpoints_existence, capacity_or_used",
        [
            pytest.param(
                CAPACITY,
                CAPACITY,
                id="test_metric_kubevirt_vmi_filesystem_capacity_bytes",
            ),
            pytest.param(
                USED,
                USED,
                id="test_metric_kubevirt_vmi_filesystem_used_bytes",
            ),
        ],
        indirect=["file_system_metric_mountpoints_existence"],
    )
    @pytest.mark.s390x
    def test_metric_kubevirt_vmi_filesystem_capacity_used_bytes_linux(
        self,
        admin_client,
        prometheus,
        vm_for_test,
        file_system_metric_mountpoints_existence,
        disk_file_system_info_linux,
        capacity_or_used,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-28605 # <skip-jira-utils-check>
        Polarion: CNV-11406
        Polarion: CNV-11407
        """
        compare_metric_file_system_values_with_vm_file_system_values(
            prometheus=prometheus,
            vm_for_test=vm_for_test,
            mount_point=[*disk_file_system_info_linux][0],
            capacity_or_used=capacity_or_used,
            admin_client=admin_client,
        )


@pytest.mark.tier3
@pytest.mark.windows
class TestVmiFileSystemMetricsWindows:
    @pytest.mark.parametrize(
        "capacity_or_used",
        [
            pytest.param(
                CAPACITY,
                id="test_metric_kubevirt_vmi_filesystem_capacity_bytes",
            ),
            pytest.param(
                USED,
                id="test_metric_kubevirt_vmi_filesystem_used_bytes",
            ),
        ],
    )
    def test_metric_kubevirt_vmi_filesystem_capacity_used_bytes_windows(
        self,
        admin_client,
        prometheus,
        windows_vm_for_test,
        disk_file_system_info_windows,
        capacity_or_used,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-28605 # <skip-jira-utils-check>
        Polarion: CNV-11917
        Polarion: CNV-11918
        """
        compare_metric_file_system_values_with_vm_file_system_values(
            prometheus=prometheus,
            vm_for_test=windows_vm_for_test,
            mount_point=[*disk_file_system_info_windows][0],
            capacity_or_used=capacity_or_used,
            admin_client=admin_client,
        )


@pytest.mark.usefixtures("vm_with_cpu_spec")
class TestVmResourceRequests:
    @pytest.mark.s390x
    def test_metric_kubevirt_vm_resource_requests(
        self,
        prometheus,
        cnv_vm_resource_requests_units_matrix__function__,
        vm_with_cpu_spec,
        modified_vm_cpu_requests,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-46973 # <skip-jira-utils-check>
        Polarion: CNV-11521
        """
        validate_metrics_value(
            prometheus=prometheus,
            metric_name=f"kubevirt_vm_resource_requests{{'name'='{vm_with_cpu_spec.name}',"
            f"'unit'='{cnv_vm_resource_requests_units_matrix__function__}'}}",
            expected_value=str(modified_vm_cpu_requests[cnv_vm_resource_requests_units_matrix__function__]),
        )


class TestVmiStatusAddresses:
    @pytest.mark.parametrize("vm_for_test", ["vmi-status-addresses"], indirect=True)
    @pytest.mark.s390x
    @pytest.mark.ipv6
    def test_metric_kubevirt_vmi_status_addresses(
        self,
        prometheus,
        vm_for_test,
        kubevirt_vmi_status_addresses_ip_labels_values,
        vm_virt_controller_ip_address,
        vm_for_test_primary_iface_ip_address,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-46973 # <skip-jira-utils-check>
        Polarion: CNV-11534
        """
        instance_value = urlparse(f"//{kubevirt_vmi_status_addresses_ip_labels_values.get('instance')}").hostname

        address_value = kubevirt_vmi_status_addresses_ip_labels_values.get("address")
        assert instance_value == vm_virt_controller_ip_address, (
            f"Expected value: {vm_virt_controller_ip_address}, Actual: {instance_value}"
        )
        assert address_value == vm_for_test_primary_iface_ip_address, (
            f"Expected value: {vm_for_test_primary_iface_ip_address}, Actual: {address_value}"
        )


class TestVmSnapshotSucceededTimeStamp:
    @pytest.mark.parametrize("vm_for_test", ["vm-snapshot-test"], indirect=True)
    @pytest.mark.s390x
    def test_metric_kubevirt_vmsnapshot_succeeded_timestamp_seconds(
        self, prometheus, vm_for_test, vm_for_test_snapshot
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-46973 # <skip-jira-utils-check>
        Polarion: CNV-11536
        """
        validate_metrics_value(
            prometheus=prometheus,
            metric_name=f"kubevirt_vmsnapshot_succeeded_timestamp_seconds{{name='{vm_for_test.name}'}}",
            expected_value=str(timestamp_to_seconds(timestamp=vm_for_test_snapshot.instance.status.creationTime)),
        )


class TestVmResourceLimits:
    @pytest.mark.s390x
    def test_metric_kubevirt_vm_resource_limits(
        self, prometheus, cnv_vm_resources_limits_matrix__function__, vm_for_test_with_resource_limits
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-46973 # <skip-jira-utils-check>
        Polarion: CNV-11601
        """
        vm_for_test_with_resource_limits_instance = (
            vm_for_test_with_resource_limits.instance.spec.template.spec.domain.resources.limits
        )
        validate_metrics_value(
            prometheus=prometheus,
            metric_name=f"kubevirt_vm_resource_limits{{name='{vm_for_test_with_resource_limits.name}', "
            f"resource='{cnv_vm_resources_limits_matrix__function__}'}}",
            expected_value=vm_for_test_with_resource_limits_instance.cpu
            if cnv_vm_resources_limits_matrix__function__ == "cpu"
            else str(int(bitmath.parse_string_unsafe(vm_for_test_with_resource_limits_instance.memory).bytes)),
        )


class TestVmDiskAllocatedSizeLinux:
    @pytest.mark.s390x
    def test_metric_kubevirt_vm_disk_allocated_size_bytes(
        self,
        prometheus,
        vm_for_vm_disk_allocation_size_test,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-48213 # <skip-jira-utils-check>
        Polarion: CNV-11817
        """
        validate_metrics_value(
            prometheus=prometheus,
            metric_name=KUBEVIRT_VM_DISK_ALLOCATED_SIZE_BYTES.format(vm_name=vm_for_vm_disk_allocation_size_test.name),
            expected_value=get_pvc_size_bytes(vm=vm_for_vm_disk_allocation_size_test),
        )


@pytest.mark.tier3
@pytest.mark.windows
class TestVmDiskAllocatedSizeWindows:
    def test_metric_kubevirt_vm_disk_allocated_size_bytes_windows(self, prometheus, windows_vm_for_test):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-48213 # <skip-jira-utils-check>
        Polarion: CNV-11916
        """
        validate_metrics_value(
            prometheus=prometheus,
            metric_name=KUBEVIRT_VM_DISK_ALLOCATED_SIZE_BYTES.format(vm_name=windows_vm_for_test.name),
            expected_value=get_pvc_size_bytes(vm=windows_vm_for_test),
        )


class TestVmVnicInfo:
    @pytest.mark.parametrize(
        "vnic_info_from_vm_or_vmi_linux, query",
        [
            pytest.param(
                "vm",
                "kubevirt_vm_vnic_info{{name='{vm_name}'}}",
            ),
            pytest.param(
                "vmi",
                "kubevirt_vmi_vnic_info{{name='{vm_name}'}}",
            ),
        ],
        indirect=["vnic_info_from_vm_or_vmi_linux"],
    )
    @pytest.mark.ipv6
    @pytest.mark.s390x
    def test_metric_kubevirt_vm_vnic_info_linux(
        self, prometheus, running_metric_vm, vnic_info_from_vm_or_vmi_linux, query
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-48213 # <skip-jira-utils-check>
        Polarion: CNV-11812
        Polarion: CNV-11811
        """
        validate_vnic_info(
            prometheus=prometheus,
            vnic_info_to_compare=vnic_info_from_vm_or_vmi_linux,
            metric_name=query.format(vm_name=running_metric_vm.name),
        )

    @pytest.mark.tier3
    @pytest.mark.windows
    def test_metric_kubevirt_vmi_vnic_info_windows(self, prometheus, windows_vm_for_test, vnic_info_from_vmi_windows):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-48213 # <skip-jira-utils-check>
        Polarion: CNV-12224
        """
        validate_vnic_info(
            prometheus=prometheus,
            vnic_info_to_compare=vnic_info_from_vmi_windows,
            metric_name=f"kubevirt_vmi_vnic_info{{name='{windows_vm_for_test.name}'}}",
        )

    @pytest.mark.vlan
    @pytest.mark.parametrize(
        "query",
        [
            pytest.param(
                "kubevirt_vm_vnic_info{{name='{vm_name}', vnic_name='secondary'}}",
            ),
            pytest.param(
                "kubevirt_vmi_vnic_info{{name='{vm_name}', vnic_name='secondary'}}",
            ),
        ],
    )
    def test_metric_kubevirt_vm_vnic_info_after_nad_swap(
        self, prometheus, post_nad_swap_vm, expected_vnic_info_after_swap, query
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-1548 # <skip-jira-utils-check>
        Polarion: CNV-16018
        Polarion: CNV-16019

        Test that vnic_info metric updates the network label after a NAD swap.

        STP:
        https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-network/hotpluggable-nad-ref.md

        Preconditions:
            - Two Network Attachment Definitions (NAD-A, NAD-B) with different VLANs on the same Linux bridge
            - Running VM with a secondary bridge interface attached to NAD-A

        Steps:
            1. Swap the VM secondary network reference from NAD-A to NAD-B
            2. Wait for the live migration triggered by the swap to complete
            3. Query vnic_info metric for the secondary interface

        Expected:
            - vnic_info labels match the VM spec after NAD swap
        """
        validate_vnic_info(
            prometheus=prometheus,
            vnic_info_to_compare=expected_vnic_info_after_swap,
            metric_name=query.format(vm_name=post_nad_swap_vm.name),
        )


class TestVmiPhaseTransitionFromDeletion:
    def test_kubevirt_vmi_phase_transition_from_deletion_seconds_linux(
        self, prometheus, initial_vmi_deletion_metrics_values, running_metric_vm, deleted_vmi, subtests
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-61452 # <skip-jira-utils-check>
        Polarion: CNV-12990
        """
        metrics_to_check = [
            KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_SUM_SUCCEEDED,
            SUM_KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_BUCKET_SUCCEEDED,
            KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_COUNT_SUCCEEDED,
        ]

        for metric in metrics_to_check:
            with subtests.test(msg=metric):
                validate_metric_value_greater_than_initial_value(
                    prometheus=prometheus,
                    metric_name=metric,
                    initial_value=initial_vmi_deletion_metrics_values[metric],
                )

    @pytest.mark.parametrize(
        "initial_metric_value",
        [
            pytest.param(
                KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_SUM_SUCCEEDED,
                marks=(pytest.mark.tier3),
            )
        ],
        indirect=True,
    )
    @pytest.mark.windows
    def test_kubevirt_vmi_phase_transition_from_deletion_seconds_sum_windows(
        self, prometheus, initial_metric_value, windows_vm_for_test, deleted_windows_vmi
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-36659 # <skip-jira-utils-check>
        Polarion: CNV-12204
        """
        validate_metric_value_greater_than_initial_value(
            prometheus=prometheus,
            metric_name=KUBEVIRT_VMI_PHASE_TRANSITION_TIME_FROM_DELETION_SECONDS_SUM_SUCCEEDED,
            initial_value=initial_metric_value,
        )


class TestVmCreatedByPodTotal:
    @pytest.mark.parametrize(
        "vm_for_test",
        ["vm-created-by-pod-total-vm"],
        indirect=True,
    )
    def test_kubevirt_vm_created_by_pod_total(
        self,
        prometheus,
        vm_created_pod_total_initial_metric_value,
        vm_for_test,
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-61452 # <skip-jira-utils-check>
        Polarion: CNV-12361
        """
        validate_metrics_value(
            prometheus=prometheus,
            metric_name=KUBEVIRT_VM_CREATED_BY_POD_TOTAL.format(namespace=vm_for_test.namespace),
            expected_value=str(vm_created_pod_total_initial_metric_value + 1),
        )


@pytest.mark.incremental
class TestVmiSyncTotal:
    """
    Tests for kubevirt_vmi_sync_total metric.

    Jira: https://redhat.atlassian.net/browse/CNV-80580  # <skip-jira-utils-check>

    Preconditions:
        - Running VM
        - Prometheus access configured
    """

    @pytest.mark.usefixtures("initial_vmi_sync_total_values")
    def test_kubevirt_vmi_sync_total(self, prometheus, vm_for_migration_metrics_test):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-61452 # <skip-jira-utils-check>
        Polarion: CNV-16271

        Test that kubevirt_vmi_sync_total metric is reported by both
        virt-controller and virt-handler after a VM starts.

        Steps:
            1. Query Prometheus for kubevirt_vmi_sync_total with the VM's
               namespace and name

        Expected:
            - Two metric entries are returned — one from virt-controller
              and one from virt-handler — each with a value greater than 0
        """
        validate_vmi_sync_total_reported_and_positive(
            prometheus=prometheus,
            metric_query=KUBEVIRT_VMI_SYNC_TOTAL.format(vm_name=vm_for_migration_metrics_test.name),
        )

    @pytest.mark.usefixtures("migration_succeeded_scope_class")
    def test_kubevirt_vmi_sync_total_increases_after_migration(
        self, prometheus, initial_vmi_sync_total_values, vm_for_migration_metrics_test
    ):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-61452 # <skip-jira-utils-check>
        Polarion: CNV-16272

        Test that kubevirt_vmi_sync_total metric value increases after
        a VM live migration.

        Preconditions:
            - Running VM
            - Initial kubevirt_vmi_sync_total values recorded

        Steps:
            1. Live migrate the VM
            2. Query Prometheus for kubevirt_vmi_sync_total with the VM's
               namespace and name

        Expected:
            - Metric values from both virt-controller and virt-handler
              are greater than the values recorded before migration
        """
        validate_vmi_sync_total_after_migration(
            prometheus=prometheus,
            metric_query=KUBEVIRT_VMI_SYNC_TOTAL.format(vm_name=vm_for_migration_metrics_test.name),
            initial_values=initial_vmi_sync_total_values,
        )

    @pytest.mark.usefixtures("deleted_vmi_sync_total_vm")
    def test_kubevirt_vmi_sync_total_cleared_after_vm_deletion(self, prometheus, vm_for_migration_metrics_test):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-61452 # <skip-jira-utils-check>
        Polarion: CNV-16273

        Test that kubevirt_vmi_sync_total metric entry is removed
        after the VM is deleted.

        Preconditions:
            - VM with kubevirt_vmi_sync_total metric reported

        Steps:
            1. Delete the VM
            2. Query Prometheus for kubevirt_vmi_sync_total with the
               deleted VM's namespace and name

        Expected:
            - Metric value is None
        """
        validate_metric_value_cleared(
            prometheus=prometheus,
            metric_name=KUBEVIRT_VMI_SYNC_TOTAL.format(vm_name=vm_for_migration_metrics_test.name),
        )
