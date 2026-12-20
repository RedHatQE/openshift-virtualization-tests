import time

import pytest

from tests.observability.metrics.constants import (
    KUBEVIRT_VM_INFO,
    KUBEVIRT_VM_INFO_BY_UID,
    KUBEVIRT_VMI_INFO,
    KUBEVIRT_VMI_MEMORY_UNUSED_BYTES_JOIN_VM_INFO_BY_UID,
)
from tests.observability.metrics.utils import (
    assert_vm_metric_labels,
    compare_kubevirt_vmi_info_metric_with_vm_info,
    get_metric_uid,
    wait_for_fresh_metric_uid,
    wait_for_metric_label_value,
)
from tests.utils import create_vms
from utilities.constants.monitoring import KUBEVIRT_HCO_HYPERCONVERGED_CR_EXISTS
from utilities.infra import unique_name
from utilities.monitoring import validate_metrics_value
from utilities.virt import VirtualMachineForTests, fedora_vm_body, migrate_vm_and_verify, running_vm

pytestmark = [pytest.mark.post_upgrade]


@pytest.mark.sno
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
@pytest.mark.sno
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
@pytest.mark.sno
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


@pytest.mark.sno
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

    def test_vm_info_and_vmi_info_uid_differ(self, prometheus, single_metric_vm):
        """
        Test that kubevirt_vm_info and kubevirt_vmi_info each report the correct Kubernetes uid
        for the same running VM, and that the two uid values differ.

        Jira: https://redhat.atlassian.net/browse/CNV-95594  # <skip-jira-utils-check>

        Preconditions:
            - Running Linux virtual machine

        Steps:
            1. Record the virtual machine's Kubernetes uid and the running VMI's Kubernetes uid
               from their resource metadata
            2. Query kubevirt_vm_info for the virtual machine and record its uid label value
            3. Query kubevirt_vmi_info for the virtual machine and record its uid label value

        Expected:
            - The uid label value from kubevirt_vm_info equals the virtual machine's Kubernetes uid
            - The uid label value from kubevirt_vmi_info equals the running VMI's Kubernetes uid
            - The uid label value from kubevirt_vm_info does not equal the uid label value from
              kubevirt_vmi_info
        """
        vm_uid = single_metric_vm.instance.metadata.uid
        vmi_uid = single_metric_vm.vmi.instance.metadata.uid
        vm_info_uid = get_metric_uid(
            prometheus=prometheus, metric_name=KUBEVIRT_VM_INFO.format(vm_name=single_metric_vm.name)
        )
        vmi_info_uid = get_metric_uid(
            prometheus=prometheus, metric_name=KUBEVIRT_VMI_INFO.format(vm_name=single_metric_vm.name)
        )
        assert vm_info_uid == vm_uid, f"kubevirt_vm_info uid {vm_info_uid} != VM uid {vm_uid}"
        assert vmi_info_uid == vmi_uid, f"kubevirt_vmi_info uid {vmi_info_uid} != VMI uid {vmi_uid}"
        assert vm_info_uid != vmi_info_uid, (
            f"kubevirt_vm_info uid {vm_info_uid} equals kubevirt_vmi_info uid {vmi_info_uid}"
        )

    def test_join_vmi_memory_unused_bytes_with_vm_info_by_uid(self, prometheus, single_metric_vm):
        """
        Test that joining kubevirt_vmi_memory_unused_bytes with kubevirt_vm_info on namespace and
        name, carrying the uid label across via group_left, surfaces the virtual machine's uid.

        Jira: https://redhat.atlassian.net/browse/CNV-95594  # <skip-jira-utils-check>

        Preconditions:
            - Running Linux virtual machine

        Steps:
            1. Record the virtual machine's uid from its resource metadata
            2. Run a Prometheus query joining kubevirt_vmi_memory_unused_bytes with
               kubevirt_vm_info on namespace and name, with group_left carrying the uid label
            3. Extract the uid label from the joined query result

        Expected:
            - The uid label value in the joined query result equals the virtual machine's uid
              recorded in step 1
        """
        vm_uid = single_metric_vm.instance.metadata.uid
        joined_uid = get_metric_uid(
            prometheus=prometheus,
            metric_name=KUBEVIRT_VMI_MEMORY_UNUSED_BYTES_JOIN_VM_INFO_BY_UID.format(
                vm_name=single_metric_vm.name, namespace=single_metric_vm.namespace
            ),
        )
        assert joined_uid == vm_uid, f"Joined query uid {joined_uid} != VM uid {vm_uid}"

    @pytest.mark.manual
    def test_kubevirt_vmi_info_has_panic_device_true_linux(self):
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

    test_kubevirt_vmi_info_has_panic_device_true_linux.__test__ = False


@pytest.mark.tier3
@pytest.mark.windows
@pytest.mark.sno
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

    @pytest.mark.manual
    def test_kubevirt_vmi_info_has_panic_device_false_windows(self):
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

    test_kubevirt_vmi_info_has_panic_device_false_windows.__test__ = False

    @pytest.mark.manual
    def test_kubevirt_vmi_info_has_panic_device_true_windows(self):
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

    test_kubevirt_vmi_info_has_panic_device_true_windows.__test__ = False


@pytest.fixture()
def vm_for_info_metric_uid_lifecycle(single_metrics_namespace, unprivileged_client):
    """Yield a running Linux VM, not shared with any other test, for tests that stop,
    delete, recreate, or migrate it. Deletes the VM (by name/namespace) at teardown.

    Unique name per invocation: single_metrics_namespace is module-scoped and shared across
    this module's tests, so a fixed name would let a prior test's not-yet-stale series
    satisfy this test's queries.
    """
    vm = create_vms(
        name_prefix=unique_name(name="test-vm-info-uid-lifecycle"),
        namespace_name=single_metrics_namespace.name,
        client=unprivileged_client,
        vm_count=1,
    )[0]
    running_vm(vm=vm)
    yield vm
    vm.clean_up()


class TestLinuxVMAndVMIInfoUidLifecycle:
    """
    kubevirt_vm_info / kubevirt_vmi_info uid behavior across virtual machine stop/start,
    delete/recreate, and live migration lifecycle transitions.

    Jira: https://redhat.atlassian.net/browse/CNV-95594  # <skip-jira-utils-check>

    Preconditions:
        - Running Linux virtual machine, not shared with other tests in this module
    """

    @pytest.mark.sno
    def test_vm_info_uid_unchanged_vmi_info_uid_changes_across_stop_start(
        self, prometheus, vm_for_info_metric_uid_lifecycle
    ):
        """
        Test that kubevirt_vm_info's uid stays unchanged and kubevirt_vmi_info's uid changes to a
        new value across a virtual machine stop/start cycle.

        Jira: https://redhat.atlassian.net/browse/CNV-95594  # <skip-jira-utils-check>

        Preconditions:
            - Running Linux virtual machine, not shared with other tests in this module

        Steps:
            1. Query kubevirt_vm_info for the virtual machine and record its uid label value
            2. Query kubevirt_vmi_info for the virtual machine and record its uid label value
            3. Stop the virtual machine
            4. Wait for kubevirt_vmi_info for the virtual machine to become absent
            5. Query kubevirt_vm_info for the virtual machine and record its uid label value
            6. Start the virtual machine
            7. Wait for kubevirt_vmi_info for the virtual machine to be reported again and record
               its uid label value
            8. Query kubevirt_vm_info for the virtual machine and record its uid label value

        Expected:
            - After the virtual machine is stopped, kubevirt_vmi_info for the virtual machine is
              absent, and the kubevirt_vm_info uid label value from step 5 equals the value from
              step 1
            - After the virtual machine is started, the kubevirt_vmi_info uid label value from
              step 7 does not equal the value from step 2, and the kubevirt_vm_info uid label
              value from step 8 equals the value from step 1
        """
        vm = vm_for_info_metric_uid_lifecycle
        vm_info_uid_1 = get_metric_uid(prometheus=prometheus, metric_name=KUBEVIRT_VM_INFO.format(vm_name=vm.name))
        vmi_info_uid_1 = get_metric_uid(prometheus=prometheus, metric_name=KUBEVIRT_VMI_INFO.format(vm_name=vm.name))

        vm.stop(wait=True)
        validate_metrics_value(
            prometheus=prometheus, metric_name=KUBEVIRT_VMI_INFO.format(vm_name=vm.name), expected_value=0
        )
        vm_info_uid_2 = get_metric_uid(prometheus=prometheus, metric_name=KUBEVIRT_VM_INFO.format(vm_name=vm.name))

        running_vm(vm=vm)
        new_vmi_uid = vm.vmi.instance.metadata.uid
        wait_for_metric_label_value(
            prometheus=prometheus,
            metric_name=KUBEVIRT_VMI_INFO.format(vm_name=vm.name),
            label="uid",
            expected_value=new_vmi_uid,
        )
        vm_info_uid_3 = get_metric_uid(prometheus=prometheus, metric_name=KUBEVIRT_VM_INFO.format(vm_name=vm.name))

        assert vm_info_uid_2 == vm_info_uid_1, (
            f"kubevirt_vm_info uid changed after stop: {vm_info_uid_2} != {vm_info_uid_1}"
        )
        assert new_vmi_uid != vmi_info_uid_1, f"VMI uid did not change after start: {new_vmi_uid} == {vmi_info_uid_1}"
        assert vm_info_uid_3 == vm_info_uid_1, (
            f"kubevirt_vm_info uid changed after start: {vm_info_uid_3} != {vm_info_uid_1}"
        )

    @pytest.mark.sno
    def test_vm_info_series_replaced_after_delete_and_recreate_with_same_name(
        self, prometheus, unprivileged_client, vm_for_info_metric_uid_lifecycle
    ):
        """
        Test that deleting a virtual machine and recreating a new virtual machine with the same
        name produces a kubevirt_vm_info series with a new uid, replacing the series for the
        deleted virtual machine's uid.

        Jira: https://redhat.atlassian.net/browse/CNV-95594  # <skip-jira-utils-check>

        Preconditions:
            - Running Linux virtual machine, not shared with other tests in this module

        Steps:
            1. Query kubevirt_vm_info for the virtual machine and record its uid label value
            2. Delete the virtual machine
            3. Create and start a new virtual machine with the same name and namespace as the
               deleted virtual machine
            4. Wait for kubevirt_vm_info for the virtual machine to update to the new series
            5. Query kubevirt_vm_info for the virtual machine and record its uid label value

        Expected:
            - The kubevirt_vm_info uid label value from step 5 does not equal the value from
              step 1, and no active kubevirt_vm_info series reports the uid value from step 1
        """
        vm = vm_for_info_metric_uid_lifecycle
        old_uid = get_metric_uid(prometheus=prometheus, metric_name=KUBEVIRT_VM_INFO.format(vm_name=vm.name))

        vm.clean_up()
        # teardown=False: the replacement VM keeps the same name/namespace as `vm`, so the
        # vm_for_info_metric_uid_lifecycle fixture's own `vm.clean_up()` (name/namespace-based,
        # not object-identity-based) deletes it at teardown; a second, local teardown here
        # would double-delete.
        with VirtualMachineForTests(
            client=unprivileged_client,
            name=vm.name,
            generate_unique_name=False,
            namespace=vm.namespace,
            body=fedora_vm_body(name=vm.name),
            teardown=False,
        ) as new_vm:
            running_vm(vm=new_vm)

        new_uid = new_vm.instance.metadata.uid
        wait_for_metric_label_value(
            prometheus=prometheus,
            metric_name=KUBEVIRT_VM_INFO.format(vm_name=vm.name),
            label="uid",
            expected_value=new_uid,
        )

        assert new_uid != old_uid, f"kubevirt_vm_info uid unchanged after recreate: {new_uid} == {old_uid}"
        validate_metrics_value(
            prometheus=prometheus, metric_name=KUBEVIRT_VM_INFO_BY_UID.format(uid=old_uid), expected_value=0
        )

    def test_vm_and_vmi_info_uid_unchanged_across_live_migration(
        self, prometheus, admin_client, vm_for_info_metric_uid_lifecycle
    ):
        """
        Test that kubevirt_vm_info's and kubevirt_vmi_info's uid values remain unchanged after a
        virtual machine live migration.

        Jira: https://redhat.atlassian.net/browse/CNV-95594  # <skip-jira-utils-check>

        Preconditions:
            - Running Linux virtual machine, not shared with other tests in this module
            - Two worker nodes available for migration

        Steps:
            1. Query kubevirt_vm_info for the virtual machine and record its uid label value
            2. Query kubevirt_vmi_info for the virtual machine and record its uid label value
            3. Live migrate the virtual machine to another node and wait for the migration to
               complete
            4. Query kubevirt_vm_info for the virtual machine and record its uid label value
            5. Query kubevirt_vmi_info for the virtual machine and record its uid label value

        Expected:
            - The kubevirt_vm_info uid label value from step 4 equals the value from step 1, and
              the kubevirt_vmi_info uid label value from step 5 equals the value from step 2
        """
        vm = vm_for_info_metric_uid_lifecycle
        vm_info_uid_1 = get_metric_uid(prometheus=prometheus, metric_name=KUBEVIRT_VM_INFO.format(vm_name=vm.name))
        vmi_info_uid_1 = get_metric_uid(prometheus=prometheus, metric_name=KUBEVIRT_VMI_INFO.format(vm_name=vm.name))

        migrate_vm_and_verify(vm=vm, client=admin_client)
        # A query's evaluation time is not the returned sample's scrape time: right after
        # migration completes, a query can still return a sample scraped before migration
        # started. Wait for a sample scraped after migration completed so this actually
        # exercises the post-migration metric state instead of re-reading a stale one.
        migration_completed_at = time.time()

        vm_info_uid_2 = wait_for_fresh_metric_uid(
            prometheus=prometheus, metric_name=KUBEVIRT_VM_INFO.format(vm_name=vm.name), since=migration_completed_at
        )
        vmi_info_uid_2 = wait_for_fresh_metric_uid(
            prometheus=prometheus, metric_name=KUBEVIRT_VMI_INFO.format(vm_name=vm.name), since=migration_completed_at
        )

        assert vm_info_uid_2 == vm_info_uid_1, (
            f"kubevirt_vm_info uid changed after live migration: {vm_info_uid_2} != {vm_info_uid_1}"
        )
        assert vmi_info_uid_2 == vmi_info_uid_1, (
            f"kubevirt_vmi_info uid changed after live migration: {vmi_info_uid_2} != {vmi_info_uid_1}"
        )
