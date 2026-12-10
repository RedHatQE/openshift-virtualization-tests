"""Shared iSCSI storage validation for Windows Server Failover Clustering."""

from __future__ import annotations

from typing import TYPE_CHECKING

from kubernetes.utils.quantity import parse_quantity
from pytest import mark

from tests.storage.wsfc.constants import WINDOWS_VMS
from tests.storage.wsfc.utils import verify_vm_lun_multipath, windows_lun_ids

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
    from ocp_resources.pod import Pod

    from utilities.virt import VirtualMachineForTests


@mark.tier3
@mark.special_infra
@mark.windows
@mark.high_resource_vm
def test_windows_vms_see_shared_iscsi_luns(
    admin_client: DynamicClient,
    workers_utility_pods: list[Pod],
    running_shared_iscsi_vms: list[VirtualMachineForTests],
    shared_iscsi_luns: list[PersistentVolumeClaim],
) -> None:
    """
    Verify that three Windows Server VMs see the same pair of Trident iSCSI LUNs.

    Jira: https://redhat.atlassian.net/browse/CNV-83048  # <skip-jira-utils-check>

    Preconditions:
        - Trident iSCSI provides a ReadWriteMany Block StorageClass and multipath access on three workers.
        - The Trident iSCSI StorageClass uses the Delete reclaim policy for test LUN cleanup.
        - All three workers have multipathd and either iscsid.service or iscsid.socket active.
        - The multipath defaults include find_multipaths no and reservation_key file.
        - OpenShift Virtualization has SCSI persistent reservations enabled.
        - The suite can obtain Windows Server 2019 and 2025 golden images and their SSH credentials.

    Steps:
        1. Create two shared ReadWriteMany Block PVCs of 50 GiB and 70 GiB.
        2. Start one Windows Server 2025 VM and two Windows Server 2019 VMs with 16 GiB each on separate workers.
        3. Check the host multipath maps and the Windows disk inventory for both LUNs on each VM.

    Expected:
        - Each LUN has the same WWID on all workers and at least two healthy iSCSI paths per worker.
        - All three guests report matching disk identities and the expected capacities.
        - The VMs are deleted before the shared PVCs.

    Markers:
        - tier3: Requires three workers with access to a Trident iSCSI multipath backend.
        - special_infra: Requires a QE environment with the iSCSI StorageClass configured.
        - windows: Requires Windows Server golden images.
        - high_resource_vm: Runs three Windows VMs with 16 GiB each.
    """
    lun_sizes = {claim.name: int(parse_quantity(quantity=claim.size)) for claim in shared_iscsi_luns}
    expected_versions = {preference: version for version, preference in WINDOWS_VMS.values()}
    expected_wwids: dict[str, str] = {}
    expected_guest_ids: dict[str, str] = {}
    for vm in running_shared_iscsi_vms:
        wwid_by_lun = {
            name: verify_vm_lun_multipath(
                vm=vm, lun_name=name, admin_client=admin_client, utility_pods=workers_utility_pods
            )
            for name in lun_sizes
        }
        assert len(set(wwid_by_lun.values())) == len(lun_sizes), f"{vm.name}: shared LUN WWIDs must be distinct"
        expected_wwids = expected_wwids or wwid_by_lun
        assert wwid_by_lun == expected_wwids, f"{vm.name}: expected WWIDs {expected_wwids}, got {wwid_by_lun}"

        guest_ids = windows_lun_ids(
            vm=vm, expected_version=expected_versions[vm.vm_preference.name], lun_sizes=lun_sizes
        )
        expected_guest_ids = expected_guest_ids or guest_ids
        assert guest_ids == expected_guest_ids, (
            f"{vm.name}: expected Windows disk identities {expected_guest_ids}, got {guest_ids}"
        )
