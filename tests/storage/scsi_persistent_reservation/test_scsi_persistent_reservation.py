"""
Windows Server failover clusters on a shared iSCSI LUN with SCSI persistent reservation.

Jira: https://redhat.atlassian.net/browse/CNV-103848  # <skip-jira-utils-check>
"""

import pytest


class TestScsiPersistentReservation:
    """
    Tests for a Windows Server failover cluster on a shared iSCSI LUN with SCSI persistent reservation.
    """

    @pytest.mark.manual
    def test_windows_shared_cluster_setup(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16871

        [NEGATIVE] Test that [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN.

        Preconditions:
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Set the FeatureGate to true in hco:; oc edit hco -n openshift-cnv; persistentReservation: true
            2. Create 2 * 70 GB ISCSI LUNs on the Netapp Storage Provider and Map them both to the Worker nodes of the cluster
            3. Create a storage class
            4. Create 3 PVs on the ISCSI LUNs
            5. Create 3 PVCs using the PV
            6. Create 3 VMS referencing the same 2 PVC's
            7. Start all 3 VMs
            8. Add a NAD to each VM
            9. Configure static IP Addresses on all NADs on all 3 VMS using a router as the default Gateway. Verify that you have ping between all vms
            10. Access each VM
            11. Install Virtio-Win-Guest-Tools from CD-Rom
            12. Install the Active Directory and Domain Controller on the Management VM (select one of the VMs for this and it will manage the Windows shared cluster)
            13. Create and Format the Disk in the Disk management tools:
            14. Install Windows Shared Cluster software on each of the 3 VMs
            15. Validate the Windows Server Failover cluster

        Expected:
            - Done
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.xtdkw8yhe56x
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.3fb4pi36wtas
            - DONE; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.2g3mkz4nc5x9
            - Done:; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.thlneovcrnr8
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.ndxgb9vnywgb
            - Done
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.whqvjgrdkfqc
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.mw8niyo7a5rm
            - Done:; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.9dtdon74uac2
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=kix.wn4ip514nb87
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.abwithkvyb09
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.bq198uu27x7d
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.2c9nbff1tti4
            - Done; See: https://learn.microsoft.com/en-us/troubleshoot/windows-server/high-availability/validate-hardware-failover-cluster
        """

    test_windows_shared_cluster_setup.__test__ = False

    @pytest.mark.manual
    def test_persist_command_via_guest_agent_with_multipath(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11761

        Test that [Storage] Create a VM with a persistently reserved ISCSI LUN and verify persist command via the guest agent with multipath enabled configured on the host. Connected to:.

        Preconditions:
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Create a PV as follows:; apiVersion: v1; kind: PersistentVolume; metadata:; name: pv-scsi-1; spec:; capacity:; storage: 1Gi; volumeMode: Block; accessModes:; ReadWriteOnce; persistentVolumeReclaimPolicy: Delete; storageClassName: local; local:; path: /dev/dm-0; nodeAffinity:; required:; nodeSelectorTerms:; matchExpressions:; key: kubernetes.io/hostname; operator: In; values:; node01; ---
            2. Create a PVC as follows:; apiVersion: v1; kind: PersistentVolumeClaim; metadata:; name: pvc-scsi-1; spec:; accessModes:; ReadWriteOnce; volumeMode: Block; resources:; requests:; storage: 1Gi; storageClassName: local; ---
            3. Create the VM as follows:; apiVersion: kubevirt.io/v1; kind: VirtualMachine; metadata:; labels:; kubevirt.io/vm: vm; name: vm; spec:; running: true; template:; metadata:; labels:; kubevirt.io/vm: vm; spec:; domain:; devices:; disks:; disk:; bus: virtio; name: containerdisk; disk:; bus: virtio; name: cloudinitdisk; lun:; bus: scsi; reservation: true; name: scsidisk; interfaces:; masquerade: {}; name: default; machine:; type: q35; resources:; requests:; memory: 1Gi; networks:; name: default; pod: {}; terminationGracePeriodSeconds: 0; volumes:; containerDisk:; image: registry:5000/kubevirt/fedora-with-test-tooling-container-disk:devel; name: containerdisk; cloudInitNoCloud:; userData: |-; #cloud-config; password: fedora; chpasswd: { expire: False }; name: cloudinitdisk; name: scsidisk; persistentVolumeClaim:; claimName: pvc-scsi-1; networks:; name: default; pod: {}; af
            4. The following steps are to be executed on the host:
            5. Install device-mapper-multipath on the host:; # On the host; $ yum install -y device-mapper-multipath targetcli sg3_utils strace; $ mpathconf --enable; $ systemctl restart multipathd; $ modprobe tcm_loop; $ mount -t configfs configfs /sys/kernel/config/; $ mkdir -p /disks; $ targetcli backstores/fileio create disk1 /disks/disk.img 1G; $ targetcli loopback/ create 50014051998a423d; $ targetcli loopback/naa.50014051998a423d/luns create /backstores/fileio/disk1; $ targetcli loopback/ create 50014051998a423e; $ targetcli loopback/naa.50014051998a423e/luns create /backstores/fileio/disk1; $ multipath -ll; mpatha (360014059d3f633190b84e6cb83a3f672) dm-0 LIO-ORG,disk1; size=1.0G features='0' hwhandler='1 alua' wp=rw; |-+- policy='service-time 0' prio=50 status=active; | `- 6:0:1:0 sda 8:0 active ready running; `-+- policy='service-time 0' prio=50 status=enabled; `- 7:0:1:0 sdb 8:16 active ready running
            6. Run the following steps on the vm guest:
            7. sg_persist -i -k /dev/sda; LIO-ORG disk1 4.0; Peripheral device type: disk; PR generation=0x0, there are NO registered reservation keys; sg_persist -o -G --param-sark=12345678 /dev/sda; LIO-ORG disk1 4.0; Peripheral device type: disk; sg_persist -i -k /dev/sda; LIO-ORG disk1 4.0; Peripheral device type: disk; PR generation=0x1, 1 registered reservation key follows:; 0x12345678; sg_persist -o -R --prout-type 5 --param-rk=12345678 /dev/sda; LIO-ORG disk1 4.0; Peripheral device type: disk; sg_persist -i -k /dev/sda; LIO-ORG disk1 4.0; Peripheral device type: disk; PR generation=0x1, 1 registered reservation key follows:; 0x12345678; sg_persist -i -r /dev/sda; LIO-ORG disk1 4.0; Peripheral device type: disk; PR generation=0x1, Reservation follows:; Key=0x12345678; scope: LU_SCOPE, type: Write Exclusive, registrants only; sg_persist -o -L --prout-type 5 --param-rk=12345678 /dev/sda; LIO-ORG disk1 4.0; Peripheral device type: disk

        Expected:
            - Done
            - PVC is successfully created
            - Done
            - Done
            - Done
        """

    test_persist_command_via_guest_agent_with_multipath.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16872

        Test that [Storage][ISCSI Persistent Reservation] Windows Server Failover Cluster - Validation Test - Happy Path.

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Perform Test Case CNV-10759 - [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN
            2. Run the Windows Server Failover Cluster Validation of just the storage section without background failures
            3. Run the Windows Server Failover Cluster Validation including all sections without background failures

        Expected:
            - Passed
            - All tests Passed successfully
            - All tests Passed successfully
        """

    test_failover_cluster_validation.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation_single_active_path(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16879

        Test that [Storage][ISCSI Persistent Reservation] Windows Server Failover Cluster - Validation Test - Single Active Path Failover.

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Perform Test Case CNV-10759 - [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN
            2. Run the Windows Server Failover Cluster Validation of just the storage section with single active path failures
            3. Run the Windows Server Failover Cluster Validation including all sections with single active path failures

        Expected:
            - Passed
            - All tests Passed successfully
            - All tests Passed successfully
        """

    test_failover_cluster_validation_single_active_path.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation_multiple_active_paths(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16880

        Test that [Storage][ISCSI Persistent Reservation] Windows Server Failover Cluster - Validation Test - Multiple Active Path Failover.

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Perform Test Case CNV-10759 - [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN
            2. Run the Windows Server Failover Cluster Validation of just the storage section with multiple active path failures
            3. Run the Windows Server Failover Cluster Validation including all sections with multiple active path failures

        Expected:
            - Passed
            - All tests Passed successfully
            - All tests Passed successfully
        """

    test_failover_cluster_validation_multiple_active_paths.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation_with_multipath_failovers(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11970

        Test that [Storage][ISCSI Persistent Reservation] Windows Server Failover Cluster - Validation test with multipath failovers.

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Run test CNV-10759 - [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN
            2. Run "oc debug node/node-name.redhat.com" and copy the multipath script descibed in the details section to the/tmp directory.
            3. Run the Windows Server Failover Cluster Validation while running multipath failovers every 30 seconds on the same node hosting the VM

        Expected:
            - Passed successfully
            - Passed successfully
            - All tests passed successfully
        """

    test_failover_cluster_validation_with_multipath_failovers.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_with_node_failovers(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16877

        [NEGATIVE] Test that [Storage][ISCSI Persistent Reservation] Windows Server Failover Cluster - test with node failovers.

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Run test case CNV-11969 - [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Validation Test - Happy Path
            2. Create the Windows Shared Failover Cluster
            3. Run a Large Copy Operation while failing failing the Active node of the vm
            4. Verify access to the second VM and write to the shared disk
            5. After the first node failed over comes up verify the vm is running and cannot access the shared disk
            6. Failover the Active node of the second vm currently holding the iscsi reservation
            7. Verify access to the first VM and write to the shared disk

        Expected:
            - Passed successfully
            - Cluster created successfully
            - The ISCSI Reservsation is failed over to the second VM in the cluster
            - VM accessed and writable
            - VM running and cannot access the shared disk
            - The ISCSI Reservsation is failed over to the first VM in the cluster
            - VM accessed and writable
        """

    test_failover_cluster_with_node_failovers.__test__ = False

    @pytest.mark.manual
    def test_large_copy_failover_all_multipath_paths(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16874

        [NEGATIVE] Test that [Storage][ISCSI Persistent Reservation] Windows Server Failover Cluster - Large Copy - Failover all multipath mappings.

        Preconditions:
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Run CNV-11969 - [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Validation Test - Happy Path with the full list of validations
            2. Create the WSFC cluster and allocate the shared iscsi/fc persistent reservation disk as per:; https://learn.microsoft.com/en-us/windows-server/failover-clustering/create-failover-cluster?pivots=windows-admin-center; https://learn.microsoft.com/en-us/previous-versions/windows/it-pro/windows-server-2012-r2-and-2012/dn505754(v=ws.11)
            3. Access Disc Manager on VM1 where the WSFC validation was run and which currently reserves the iscsi shared disk and verify the the disk is Reserved and all the right click options are executable(no need to run these now)
            4. Access This PC on VM1 where the WSFC validation was run and verify the D drive which is associated with the shared disk is displayed -
            5. Create a new directory and start copying a large file to Drive D:
            6. Failover the multipath switch on both the Active and failover path on the Openshift Vertualization Worker node hosting VM1
            7. Write to the shared disk from the second VM
            8. Restore/unblock the multipath switch on both the paths on VM1

        Expected:
            - Passed (only minor warnings allowed)
            - Done cluster created, shared disk allocated
            - Done
            - Done
            - copy operation running
            - The copy operation is paused; The VM is not rebooted; The second VM now has access to the shared disk
            - Done
            - The shared disk is now active on VM1 and no longer on VM2
        """

    test_large_copy_failover_all_multipath_paths.__test__ = False

    @pytest.mark.manual
    def test_large_copy_failover_one_multipath_path(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16875

        [NEGATIVE] Test that [Storage][ISCSI Persistent Reservation] Windows Server Failover Cluster - Large Copy - Failover one multipath mapping.

        Preconditions:
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Run CNV-11969 - [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Validation Test - Happy Path with the full list of validations
            2. Create the WSFC cluster and allocate the shared iscsi/fc persistent reservation disk as per:; https://learn.microsoft.com/en-us/windows-server/failover-clustering/create-failover-cluster?pivots=windows-admin-center; https://learn.microsoft.com/en-us/previous-versions/windows/it-pro/windows-server-2012-r2-and-2012/dn505754(v=ws.11)
            3. Access Disc Manager on VM1 where the WSFC validation was run and which currently reserves the iscsi shared disk and verify the the disk is Reserved and all the right click options are executable(no need to run these now)
            4. Access This PC on VM1 where the WSFC validation was run and verify the D drive which is associated with the shared disk is displayed -
            5. Create a new directory and start copying a large file to Drive D:
            6. Failover the multipath switch on the Active path on the Openshift Vertualization Worker node hosting VM1

        Expected:
            - Passed (only minor warnings allowed)
            - Done cluster created, shared disk allocated
            - Done
            - Done
            - copy operation running
            - The active path is failed over and the copy operation continues uninterupted
        """

    test_large_copy_failover_one_multipath_path.__test__ = False

    @pytest.mark.manual
    def test_large_copy_with_multipath_failovers(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16876

        Test that [Storage][ISCSI Persistent Reservation] Windows Server Failover Cluster - Large Copy - test with multipath failovers.

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Run test CNV-11970 - [Storage][ISCSI Persistent Reservation] Windows Server Failover Cluster - Validation test with multipath failovers
            2. Create the Windows Server Failover Cluster
            3. Run a Benchmark test on one of the VMs in the cluster
            4. Run the same Benchmark test on the same node and run the failover scripts described in the Details section simultaneously

        Expected:
            - All tests passed successfully
            - Cluster is created successfully
            - Runs successfully and result recorded
            - The Benchmark test runs successfully and result is recorded
        """

    test_large_copy_with_multipath_failovers.__test__ = False

    @pytest.mark.manual
    def test_flapping_multipathd_connectivity(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16878

        Test that [Sorage][ISCSI Persistent Reservation] - Flapping mulipathd connectivity.

        Preconditions:
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Run the following case failing over all multipathd paths on the node where the vm resides: CNV-12040 - [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Large Copy - Failover multipath mappings with live migration
            2. Disconnect all multipathd paths to the shared disk for a short time (3-5 seconds) and restore one of the paths.
            3. Run in a loop every 20 seconds a momentary(3-5 seconds) disconnection of all multipathd paths

        Expected:
            - Passed successfully
            - VM retains the reservation.; VM paused?; VM resumed?; After path is restored the vm
            - The VM retains the reservation; VM pasued?; VM resumed?; After the path is restored the disk is accessable.; After the path is restored writes to the disk succeed.
        """

    test_flapping_multipathd_connectivity.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_failover_on_vm_stop(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16873

        Test that [Storage][Validate failover of Shared cluster persistent disk between Windows cluster members by stopping the VM].

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Perform Test Case CNV-10759 - [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN
            2. Validate that the shared disk is owned by only one of the cluster member (VM) at a time.
            3. Validate that the current owner(VM-a) of the shared cluster disk can access and write to the drive (created a directory and a text file)
            4. Validate that the second cluster member(VM-b) cannot access the shared cluster disk
            5. Validate failover of the shared cluster disk to the second cluster member(VM-b) when shutting down the current owner(VM-a) of the shared disk
            6. Validate that the second cluster member (VM-b) is the owner of the shared cluster disk after the failover
            7. Validate that the second cluster member(VM-b) can now access and write to the drive (created a second directory and text file)
            8. Validate that after starting the first cluster member (VM-a) again, that it is not the owner of the shared cluster disk.
            9. Validate that after starting the first cluster member (VM-a) again, it cannot access the shared cluster disk.

        Expected:
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
        """

    test_shared_disk_failover_on_vm_stop.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_failover_on_vm_pause(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16881

        Test that [Storage][Validate failover of Shared cluster persistent disk between Windows cluster members by Pausing the VM].

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Perform Test Case CNV-10759 - [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN
            2. Validate that the shared disk is owned by only one of the cluster member (VM) at a time.
            3. Validate that the current owner(VM-a) of the shared cluster disk can access and write to the drive (created a directory and a text file)
            4. Validate that the second cluster member(VM-b) cannot access the shared cluster disk
            5. Validate failover of the shared cluster disk to the second cluster member(VM-b) when Pausing the current owner(VM-a) of the shared disk
            6. Validate that the second cluster member (VM-b) is the owner of the shared cluster disk after the failover of the reservation key
            7. Validate that the second cluster member(VM-b) can now access and write to the drive (created a second directory and text file)
            8. Validate that after Unpausing the first cluster member (VM-a) again, that it is not the owner of the shared cluster disk.
            9. Validate that after Unpausing the first cluster member (VM-a) again, it cannot access the shared cluster disk.

        Expected:
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
        """

    test_shared_disk_failover_on_vm_pause.__test__ = False


class TestScsiPersistentReservationLiveMigration:
    """
    Tests for a Windows Server failover cluster on a shared iSCSI LUN with SCSI persistent reservation,
    with live migration of its VMs.
    """

    @pytest.mark.manual
    def test_windows_shared_cluster_setup(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-10759

        [NEGATIVE] Test that [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN.

        Preconditions:
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Set the FeatureGate to true in hco:; oc edit hco -n openshift-cnv; persistentReservation: true
            2. Create 2 * 70 GB ISCSI LUNs on the Netapp Storage Provider and Map them both to the Worker nodes of the cluster
            3. Create a storage class
            4. Create 3 PVs on the ISCSI LUNs
            5. Create 3 PVCs using the PV
            6. Create 3 VMS referencing the same 2 PVC's
            7. Start all 3 VMs
            8. Add a NAD to each VM
            9. Configure static IP Addresses on all NADs on all 3 VMS using a router as the default Gateway. Verify that you have ping between all vms
            10. Access each VM
            11. Install Virtio-Win-Guest-Tools from CD-Rom
            12. Install the Active Directory and Domain Controller on the Management VM (select one of the VMs for this and it will manage the Windows shared cluster)
            13. Create and Format the Disk in the Disk management tools:
            14. Install Windows Shared Cluster software on each of the 3 VMs
            15. Validate the Windows Server Failover cluster

        Expected:
            - Done
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.xtdkw8yhe56x
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.3fb4pi36wtas
            - DONE; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.2g3mkz4nc5x9
            - Done:; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.thlneovcrnr8
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.ndxgb9vnywgb
            - Done
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.whqvjgrdkfqc
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.mw8niyo7a5rm
            - Done:; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.9dtdon74uac2
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=kix.wn4ip514nb87
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.abwithkvyb09
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.bq198uu27x7d
            - Done; See: https://docs.google.com/document/d/1mTBG2KLbSn1BP42eFPbITaeltgjunsynXLT1YhpVzFE/edit#bookmark=id.2c9nbff1tti4
            - Done; See: https://learn.microsoft.com/en-us/troubleshoot/windows-server/high-availability/validate-hardware-failover-cluster
        """

    test_windows_shared_cluster_setup.__test__ = False

    @pytest.mark.manual
    def test_failover_cluster_validation(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11969

        [NEGATIVE] Test that [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Validation Test - Happy Path.

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Perform Test Case CNV-10759 - [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN
            2. Migrate the vm1 to an available node
            3. Run the Windows Server Failover Cluster Validation of just the storage section without background failures
            4. Run the Windows Server Failover Cluster Validation including all sections without background failures
            5. Stop vm1 then start it again
            6. Migrate the second vm2 in the cluster to an unavailable node hosting vm1
            7. Migrate the second vm2 to an available node
            8. Run the Windows Server Failover Cluster Validation including all sections without background failuresAll tests Passed successfully
            9. Stop vm2 and restart it
            10. Run multiple iterations of this test

        Expected:
            - Passed
            - vm migrated
            - All tests Passed successfully
            - All tests Passed successfully
            - vm restarted
            - Should fail with migrationTargetPodUnschedulable
            - vm migrated
            - All tests Passed successfully
            - vm restarted
            - wsfc validation passes after each migration
        """

    test_failover_cluster_validation.__test__ = False

    @pytest.mark.manual
    def test_large_copy_during_live_migration(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-12039

        Test that [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Large Copy with live migration running DURING the copy operation.

        Preconditions:
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Run CNV-11969 - [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Validation Test - Happy Path with the full list of validations
            2. Create the WSFC cluster and allocate the shared iscsi/fc persistent reservation disk as per:; https://learn.microsoft.com/en-us/windows-server/failover-clustering/create-failover-cluster?pivots=windows-admin-center; https://learn.microsoft.com/en-us/previous-versions/windows/it-pro/windows-server-2012-r2-and-2012/dn505754(v=ws.11)
            3. Access Disc Manager on VM1 where the WSFC validation was run and which currently reserves the iscsi shared disk and verify the the disk is Reserved and all the right click options are executable(no need to run these now)
            4. Access This PC on VM1 where the WSFC validation was run and verify the D drive which is associated with the shared disk is displayed -
            5. Create a new directory and start copying a large file to Drive D:
            6. Live migrate VM1 to an available node DURING the copy operation
            7. Verify that that VM1 still has access to the shared iscsi disk
            8. Restart (vm1) and verify the reservation of the shared disk fails over to (vm2)
            9. Run several iterations of this test

        Expected:
            - Passed (only minor warnings allowed)
            - Done cluster created, shared disk allocated
            - Done
            - Done
            - copy operation running
            - The copy completes without interruption
            - Done
            - (vm2) now holds the reservation of the shared disk
            - Passed
        """

    test_large_copy_during_live_migration.__test__ = False

    @pytest.mark.manual
    def test_large_copy_multipath_failover(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-12040

        [NEGATIVE] Test that [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Large Copy - Failover multipath mappings with live migration.

        Preconditions:
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Run CNV-11969 - [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Validation Test - Happy Path with the full list of validations
            2. Migrate (vm1) to an available node on the cluster
            3. Access Disc Manager on (vm1) where the WSFC validation was run and which currently reserves the iscsi shared disk and verify the the disk is Reserved and all the right click options are executable(no need to run these now)
            4. Access This PC on (vm1) where the WSFC validation was run and verify the D drive which is associated with the shared disk is displayed -
            5. Create a new directory and start copying a large file to Drive D:
            6. Failover the multipath switch on the Active path on the Openshift Vertualization Worker node hosting (vm1)
            7. Write to the shared disk from (vm1)
            8. Restore/unblock the multipath switch on both the paths on VM1
            9. Stop (vm1) and verify that (vm2) now holds the reservation
            10. Run several iterations of the test each time

        Expected:
            - Passed (only minor warnings allowed)
            - (vm1) migrated
            - Done
            - Done
            - copy operation running
            - The copy operation continues; The VM is not rebooted; (vm1)retains access to the shared disk
            - Done
            - The shared disk is still active on VM1
            - (vm2) now holds the reservation
            - The copy operation runs without interuption and the vm owning the reservation retains the shared iscsi disk after each live migration
        """

    test_large_copy_multipath_failover.__test__ = False

    @pytest.mark.manual
    def test_flapping_multipathd_connectivity(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-15264

        [NEGATIVE] Test that [Sorage][ISCSI Persistent Reservation] Live Migration - - Flapping mulipathd connectivity and live migration.

        Preconditions:
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Run the following case failing over all multipathd paths on the node where the vm resides: CNV-12040 - [Storage][ISCSI Persistent Reservation] Live Migration - Windows Server Failover Cluster - Large Copy - Failover multipath mappings with live migration
            2. Migrate (vm1) to an available node
            3. Disconnect all multipathd path to the shared disk for a short time (3-5 seconds) and then restore the path
            4. Run in a loop of 5 where every 20 seconds a momentary(3-5 seconds) disconnection of all multipathd path
            5. Stop and then start (vm1) and verify that (vm2) now holds the reservation of the shared disk.
            6. Live migrate (vm2) to an unavailable node hosting (vm1)
            7. Live migrate (vm2) to an available node and verify it still holds the reservation
            8. Run several iterations of this test

        Expected:
            - Passed successfully
            - Done
            - VM retains the reservation.
            - The VM retains the reservation
            - (vm2) now holds the reservation
            - Should fail with migrationTargetPodUnschedulable
            - (vm2) holds the reservation
            - VM retains the reservation of the shared disk throughout muiltipathd flapping and after live migration
        """

    test_flapping_multipathd_connectivity.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_failover_on_vm_stop(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-11984

        Test that [Storage]Live Migration - Validate failover of Shared cluster persistent disk between Windows cluster members by stopping the VM with live migration before and after.

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Perform Test Case CNV-10759 - [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN
            2. Migrate the vm1 holding the reservation to another node
            3. Validate that the shared disk is owned by only one of the cluster member vm1
            4. Validate that the current owner(vm1) of the shared cluster disk can access and write to the drive (created a directory and a text file)
            5. Validate that the second cluster member(vm2) cannot access the shared cluster disk
            6. Validate failover of the shared cluster disk to the second cluster member(vm2) when shutting down the current owner(vm1 of the shared disk
            7. Validate that the second cluster member (vm2) is the owner of the shared cluster disk after the failover
            8. Validate that the second cluster member(vm2) can now access and write to the drive (created a second directory and text file)
            9. Validate that after starting the first cluster member (VM-a) again, that it is not the owner of the shared cluster disk.
            10. Validate that after starting the first cluster member (vm1) again, it cannot access the shared cluster disk.
            11. Migrate the restarted vm1 back to the previous node
            12. Validate that after the migration that the cluster member (vm2) is still the owner of the shared cluster disk.
            13. Validate after the migration that cluster member (vm2) cannot access the shared cluster disk
            14. Stop and start both vms and re-run several iterations of the test

        Expected:
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
        """

    test_shared_disk_failover_on_vm_stop.__test__ = False

    @pytest.mark.manual
    def test_shared_disk_failover_on_vm_pause(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-15971

        [NEGATIVE] Test that [Storage] Live Migration - Validate failover of Shared cluster persistent disk between Windows cluster members by Pausing the VM.

        Preconditions:
            - The prerequisite test case named in the source steps has completed
            - A Windows-capable OpenShift Virtualization environment is available
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. Perform Test Case CNV-10759 - [Storage][ISCSI Persistent Reservation] Set up and validate a Windows Shared Cluster using an ISCSI Persitent LUN
            2. Live migrate (vm1) to an available node on the cluster
            3. Validate that the shared disk is owned by (vm1)
            4. Validate that the current owner(VM-a) of the shared cluster disk can access and write to the drive (created a directory and a text file)
            5. Validate that the second cluster member(vm2) cannot access the shared cluster disk
            6. Validate failover of the shared cluster disk to the second cluster member(vm2) when Pausing the current owner(vm1) of the shared disk
            7. Validate that the second cluster member (VM-b) is the owner of the shared cluster disk after the failover of the reservation key
            8. Validate that the second cluster member(vm2) can now access and write to the drive (created a second directory and text file)
            9. Validate that after Unpausing the first cluster member (vm1) again, that it is not the owner of the shared cluster disk.
            10. Also validate that after Unpausing the first cluster member (vm1) again, it cannot access the shared cluster disk.
            11. Migrate (vm2) to an available node
            12. Verify that (vm2) holds the reservation
            13. Restart both vms and run several iterations of the test

        Expected:
            - Passed
            - Done
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - Passed
            - The vm fails over the reservation when paused and keeps the reservation after live migration
        """

    test_shared_disk_failover_on_vm_pause.__test__ = False

    @pytest.mark.manual
    def test_vm_holding_disk_reservation(self):
        """
        Jira: https://redhat.atlassian.net/browse/CNV-11239  # <skip-jira-utils-check>
        Polarion: CNV-16882

        Test that [Storage] Live Migration - Validate Live Migration of VM holding the reservation of the S3PR disk.

        Preconditions:
            - The storage and virtual machine resources named by the source steps are available and ready

        Steps:
            1. On a WSFC with 2 windows vm cluster members vm1 hosted on node1 and vm2 hosted on node2; Vm1 holds the current reservation. Copy a few files to the s3pr disk
            2. Migrate vm1 from node-a to node-b and verfify that the vm still holds the reservation to the s3pr disk by writing new files to the disk
            3. Migrate vm1 back to node-a and verfify that the vm still holds the reservation to the s3pr disk by writing new files to the disk
            4. Migrate back and forth between node-a and node-3 multiple times.; Verify each migration succeeds, that the vm retains the s3pr reservation and that files can be written to the s3pr disk

        Expected:
            - Done
            - Migration is successful.; vm1 retains the reservation; new files written to s3pr disk
            - Migration is successful.; vm1 retains the reservation; new files written to s3pr disk
            - each migration succeeds, that the vm retains the s3pr reservation and that files can be written to the s3pr disk
        """

    test_vm_holding_disk_reservation.__test__ = False
