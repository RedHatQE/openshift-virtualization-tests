"""Shared iSCSI storage validation for Windows Server Failover Clustering."""

from __future__ import annotations

from typing import TYPE_CHECKING

from kubernetes.utils.quantity import parse_quantity
from pytest import mark

from tests.storage.wsfc.utils import verify_vm_lun_multipath, windows_lun_ids

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.pod import Pod

    from utilities.virt import VirtualMachineForTests


@mark.tier3
@mark.special_infra
@mark.windows
@mark.high_resource_vm
class TestSharedIscsiLuns:
    """
    Verify shared Trident iSCSI LUNs on the workers and in the Windows guests.

    Markers:
        - tier3: Requires three workers with access to a Trident iSCSI multipath backend.
        - special_infra: Requires a Trident iSCSI StorageClass and workers configured for iSCSI multipath.
        - windows: Requires Windows Server golden images.
        - high_resource_vm: Runs three Windows VMs with 16 GiB each.

    Preconditions:
        - Trident iSCSI provides a ReadWriteMany Block StorageClass with the Delete reclaim policy.
        - On all three workers, multipathd and either iscsid.service or iscsid.socket are active.
        - The multipath defaults include find_multipaths no and reservation_key file.
        - Two shared ReadWriteMany Block LUNs of 50 GiB and 70 GiB are attached with SCSI persistent reservations enabled.
        - One Windows Server 2025 VM and two Windows Server 2019 VMs run on separate workers.
    """

    def test_shared_iscsi_lun_host_multipath(
        self,
        admin_client: DynamicClient,
        workers_utility_pods: list[Pod],
        running_shared_iscsi_vms: list[VirtualMachineForTests],
        shared_iscsi_luns: dict[str, str],
    ) -> None:
        """
        Verify that every worker provides multipath access to the same two iSCSI LUNs.

        Jira: https://redhat.atlassian.net/browse/CNV-83048  # <skip-jira-utils-check>

        Steps:
            1. Check the host multipath maps for both LUNs attached to each VM.

        Expected:
            - Each LUN has the same WWID across workers and at least two healthy iSCSI paths on each worker.
        """
        expected_wwids: dict[str, str] = {}
        for vm in running_shared_iscsi_vms:
            wwid_by_lun = {
                lun_name: verify_vm_lun_multipath(
                    vm=vm, lun_name=lun_name, admin_client=admin_client, utility_pods=workers_utility_pods
                )
                for lun_name in shared_iscsi_luns
            }
            assert len(set(wwid_by_lun.values())) == len(shared_iscsi_luns), (
                f"{vm.name}: shared LUN WWIDs must be distinct, got {wwid_by_lun}"
            )
            expected_wwids = expected_wwids or wwid_by_lun
            assert wwid_by_lun == expected_wwids, f"{vm.name}: expected WWIDs {expected_wwids}, got {wwid_by_lun}"

    def test_windows_vms_see_shared_iscsi_luns(
        self, ready_windows_guests: list[VirtualMachineForTests], shared_iscsi_luns: dict[str, str]
    ) -> None:
        """
        Verify that three Windows Server guests see the same two shared LUNs.

        Jira: https://redhat.atlassian.net/browse/CNV-83048  # <skip-jira-utils-check>

        Preconditions:
            - All Windows guests accept SSH using the test credentials.

        Steps:
            1. Read the Windows disk inventory for both LUNs on each VM.

        Expected:
            - All three guests report matching disk identities and the expected capacities for both shared LUNs.
        """
        lun_sizes = {name: int(parse_quantity(quantity=size)) for name, size in shared_iscsi_luns.items()}
        expected_guest_ids: dict[str, str] = {}
        for vm in ready_windows_guests:
            guest_ids = windows_lun_ids(vm=vm, lun_sizes=lun_sizes)
            expected_guest_ids = expected_guest_ids or guest_ids
            assert guest_ids == expected_guest_ids, (
                f"{vm.name}: expected Windows disk identities {expected_guest_ids}, got {guest_ids}"
            )
