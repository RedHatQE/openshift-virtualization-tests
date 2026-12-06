from __future__ import annotations

import ast
import logging
import shlex
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
import requests
from ocp_resources.cluster_role import ClusterRole
from ocp_resources.config_map import ConfigMap
from ocp_resources.daemon_set import DaemonSet
from ocp_resources.data_import_cron import DataImportCron
from ocp_resources.datavolume import DataVolume
from ocp_resources.hostpath_provisioner import HostPathProvisioner
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.resource import Resource
from ocp_resources.role_binding import RoleBinding
from ocp_resources.route import Route
from ocp_resources.service import Service
from ocp_resources.storage_class import StorageClass
from ocp_resources.storage_profile import StorageProfile
from ocp_resources.upload_token_request import UploadTokenRequest
from ocp_resources.volume_snapshot import VolumeSnapshot
from pyhelper_utils.shell import run_ssh_commands
from pytest_testconfig import config as py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from tests.storage.constants import (
    BLANK_DV_SIZE,
    DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION,
    NO_STORAGE_CLASS_FAILURE_MESSAGE,
)
from utilities import console
from utilities.constants import Images
from utilities.constants.cluster import LS_COMMAND
from utilities.constants.components import CDI_UPLOADPROXY
from utilities.constants.timeouts import (
    TIMEOUT_1MIN,
    TIMEOUT_2MIN,
    TIMEOUT_3MIN,
    TIMEOUT_5MIN,
    TIMEOUT_5SEC,
    TIMEOUT_20SEC,
    TIMEOUT_30MIN,
)
from utilities.exceptions import DataVolumeConditionMessageNotFoundError
from utilities.infra import (
    get_pod_by_name_prefix,
)
from utilities.ssp import validate_os_info_vmi_vs_windows_os
from utilities.storage import (
    PodWithPVC,
    construct_datavolume_source_dict,
    create_dv,
    get_containers_for_pods_with_pvc,
    wait_for_succeeded_dv,
    wait_for_volume_snapshot_ready_to_use,
)
from utilities.virt import (
    VirtualMachineForTests,
    vm_instance_from_template,
    wait_for_windows_vm,
)

if TYPE_CHECKING:
    from typing import Any

    from kubernetes.dynamic import DynamicClient

LOGGER = logging.getLogger(__name__)


@contextmanager
def import_image_to_dv(
    dv_name,
    images_https_server_name,
    storage_ns_name,
    https_server_certificate,
    client,
):
    url = get_file_url_https_server(images_https_server=images_https_server_name, file_name=Images.Cirros.QCOW2_IMG)
    with ConfigMap(
        name="https-cert-configmap",
        namespace=storage_ns_name,
        data={"tlsregistry.crt": https_server_certificate},
        client=client,
    ) as configmap:
        with create_dv(
            source="http",
            dv_name=dv_name,
            namespace=configmap.namespace,
            url=url,
            cert_configmap_name=configmap.name,
            storage_class=py_config["default_storage_class"],
            client=client,
        ) as dv:
            yield dv


@contextmanager
def upload_image_to_dv(dv_name, storage_ns_name, storage_class, client, consume_wffc=True):
    with create_dv(
        source="upload",
        dv_name=dv_name,
        namespace=storage_ns_name,
        size=Images.Cirros.DEFAULT_DV_SIZE,
        storage_class=storage_class,
        client=client,
        consume_wffc=consume_wffc,
    ) as dv:
        dv.wait_for_status(status=DataVolume.Status.UPLOAD_READY, timeout=TIMEOUT_2MIN)
        yield dv


def upload_token_request(storage_ns_name, pvc_name, data, client, uploadproxy_client):
    with UploadTokenRequest(name="upload-image", namespace=storage_ns_name, pvc_name=pvc_name, client=client) as utr:
        token = utr.create().status.token
        LOGGER.info("Ensure upload was successful")
        sampler = TimeoutSampler(
            wait_timeout=TIMEOUT_2MIN,
            sleep=5,
            func=upload_image,
            token=token,
            data=data,
            client=uploadproxy_client,
        )
        for sample in sampler:
            if sample == 200:
                break


def create_windows_vm_validate_guest_agent_info(
    dv,
    namespace,
    unprivileged_client,
    vm_params,
):
    with vm_instance_from_template(
        request=vm_params,
        existing_data_volume=dv,
        namespace=namespace,
        unprivileged_client=unprivileged_client,
    ) as vm_dv:
        wait_for_windows_vm(vm=vm_dv, version=vm_params["os_version"], timeout=TIMEOUT_30MIN)
        validate_os_info_vmi_vs_windows_os(vm=vm_dv)


def upload_image(token, data, client, asynchronous=False):
    headers = {"Authorization": f"Bearer {token}"}
    uploadproxy = Route(name=CDI_UPLOADPROXY, namespace=py_config["hco_namespace"], client=client)
    uploadproxy_url = f"https://{uploadproxy.host}/v1alpha1/upload"
    if asynchronous:
        uploadproxy_url = f"{uploadproxy_url}-async"
    LOGGER.info(msg=f"Upload {data} to {uploadproxy_url}")
    try:
        with open(data, "rb") as fd:
            fd_data = fd.read()
    except OSError as error:
        LOGGER.error(
            f"Failed to read upload image (type={type(data).__name__}); treating input as raw data. error={error}"
        )
        fd_data = data

    return requests.post(
        url=uploadproxy_url, data=fd_data, headers=headers, verify=False, timeout=TIMEOUT_1MIN
    ).status_code


class HttpService(Service):
    def to_dict(self):
        super().to_dict()
        self.res.update({
            "spec": {
                "selector": {"name": "internal-http"},
                "ports": [
                    {"name": "rate-limit", "port": 82},
                    {"name": "http-auth", "port": 81},
                    {"name": "http-no-auth", "port": 80},
                    {"name": "https", "port": 443},
                ],
            }
        })


def get_file_url_https_server(images_https_server, file_name):
    return f"{images_https_server}{Images.Cirros.DIR}/{file_name}"


@contextmanager
def create_cluster_role(
    client: DynamicClient, name: str, api_groups: list[str], verbs: list[str], permissions_to_resources: list[str]
) -> Generator:
    """
    Create cluster role
    """
    with ClusterRole(
        client=client,
        name=name,
        rules=[
            {
                "apiGroups": api_groups,
                "resources": permissions_to_resources,
                "verbs": verbs,
            },
        ],
    ) as cluster_role:
        yield cluster_role


@contextmanager
def create_role_binding(
    client: DynamicClient,
    name: str,
    namespace: str,
    subjects_kind: str,
    subjects_name: str,
    role_ref_kind: str,
    role_ref_name: str,
    subjects_namespace: str | None = None,
    subjects_api_group: str | None = None,
) -> Generator:
    """
    Create role binding
    """
    with RoleBinding(
        client=client,
        name=name,
        namespace=namespace,
        subjects_kind=subjects_kind,
        subjects_name=subjects_name,
        subjects_api_group=subjects_api_group,
        subjects_namespace=subjects_namespace,
        role_ref_kind=role_ref_kind,
        role_ref_name=role_ref_name,
    ) as role_binding:
        yield role_binding


@contextmanager
def set_permissions(
    client: DynamicClient,
    role_name: str,
    role_api_groups: list[str],
    verbs: list[str],
    permissions_to_resources: list[str],
    binding_name: str,
    namespace: str,
    subjects_name: str,
    subjects_kind: str = "User",
    subjects_api_group: str | None = None,
    subjects_namespace: str | None = None,
) -> Generator:
    with create_cluster_role(
        client=client,
        name=role_name,
        api_groups=role_api_groups,
        permissions_to_resources=permissions_to_resources,
        verbs=verbs,
    ) as cluster_role:
        with create_role_binding(
            client=client,
            name=binding_name,
            namespace=namespace,
            subjects_kind=subjects_kind,
            subjects_name=subjects_name,
            subjects_api_group=subjects_api_group,
            subjects_namespace=subjects_namespace,
            role_ref_kind=cluster_role.kind,
            role_ref_name=cluster_role.name,
        ):
            yield


def get_importer_pod(
    client,
    namespace,
):
    try:
        for pod in TimeoutSampler(
            wait_timeout=30,
            sleep=1,
            func=get_pod_by_name_prefix,
            client=client,
            pod_prefix="importer",
            namespace=namespace,
        ):
            if pod:
                return pod
    except TimeoutExpiredError:
        LOGGER.error("Importer pod not found")
        raise


def wait_for_dv_condition_message(dv: DataVolume, expected_message: str, timeout: int = TIMEOUT_5MIN) -> None:
    """
    Wait for DataVolume condition to contain expected message.

    Uses substring matching (not exact match) because CDI messages
    often include variable context like timestamps, pod names, or URLs.

    Monitors ADDED and MODIFIED events. DELETED events cause immediate failure.
    Other event types are logged and ignored.

    Example:
        Expected: "certificate signed by unknown authority"
        Actual message: "Unable to connect: ... x509: certificate signed by unknown authority"

    Args:
        dv: DataVolume resource to monitor for condition messages
        expected_message: Expected message substring to find in condition messages
        timeout: Timeout in seconds for the operation, default is TIMEOUT_5MIN.

    Raises:
        DataVolumeConditionMessageNotFoundError: If expected message not found within timeout
            or if the DataVolume is deleted during monitoring.
    """
    LOGGER.info(f"Watching {dv.name} for message: {expected_message} for up to {timeout} seconds.")
    last_conditions: list[dict[str, str]] = []
    deleted = False
    for event in dv.watcher(timeout=timeout):
        event_type = event["type"]
        if event_type == "DELETED":
            deleted = True
            break
        if event_type not in ("ADDED", "MODIFIED"):
            LOGGER.info(f"Ignoring {event_type} event for DataVolume {dv.name}")
            continue
        last_conditions = (event["object"].status or {}).get("conditions", [])
        if any(expected_message in condition.get("message", "") for condition in last_conditions):
            LOGGER.info(f"Found expected message in {dv.name}: {expected_message}")
            return

    reason = f"DataVolume '{dv.name}' was deleted" if deleted else f"Timed out after {timeout} seconds"
    LOGGER.error(f"{reason} while waiting for message: {expected_message}")
    raise DataVolumeConditionMessageNotFoundError(
        dv_name=dv.name, expected_message=expected_message, last_conditions=last_conditions
    )


def assert_pvc_snapshot_clone_annotation(pvc, storage_class):
    clone_type_annotation_str = f"{Resource.ApiGroup.CDI_KUBEVIRT_IO}/cloneType"
    clone_type_annotation = pvc.instance["metadata"].get("annotations").get(clone_type_annotation_str)
    # For snapshot capable storage, 'csi-clone' may be set in the StorageProfile
    expected_clone_type_annotation = StorageProfile(name=storage_class, client=pvc.client).instance.status.cloneStrategy
    assert clone_type_annotation == expected_clone_type_annotation, (
        f"{clone_type_annotation_str}: {clone_type_annotation}, expected: '{expected_clone_type_annotation}'"
    )


def hpp_cr_suffix(is_hpp_cr_legacy):
    return "" if is_hpp_cr_legacy else "-csi"


def is_hpp_cr_legacy(hostpath_provisioner):
    # Only New HPP CR has storage storagePools field.
    # If there are no explicit storagePools in the CR - it's a Legacy CR.
    return not hostpath_provisioner.instance.spec.storagePools


def get_hpp_daemonset(hco_namespace, hpp_cr_suffix, admin_client):
    daemonset = DaemonSet(
        name=f"{HostPathProvisioner.Name.HOSTPATH_PROVISIONER}{hpp_cr_suffix}",
        namespace=hco_namespace.name,
        client=admin_client,
    )
    assert daemonset.exists, "hpp_daemonset does not exist"
    return daemonset


def check_snapshot_indication(snapshot, is_online):
    snapshot_indications = snapshot.instance.status.indications
    online = "Online"
    if is_online:
        assert online in snapshot_indications, f"No Snapshot indication '{online}'"
    else:
        assert not snapshot_indications, (
            f"Snapshot should not have indications, current indications: {snapshot_indications}"
        )


@contextmanager
def create_pod_for_pvc(pvc, volume_mode):
    with PodWithPVC(
        namespace=pvc.namespace,
        name=f"{pvc.name}-pod",
        pvc_name=pvc.name,
        containers=get_containers_for_pods_with_pvc(volume_mode=volume_mode, pvc_name=pvc.name),
        client=pvc.client,
    ) as pod:
        pod.wait_for_status(status=pod.Status.RUNNING)
        yield pod


def get_file_url(url, file_name):
    return f"{url}{file_name}"


def assert_num_files_in_pod(pod, expected_num_of_files):
    files = [
        line for line in pod.execute(command=shlex.split("ls -1 /pvc")).splitlines() if line and line != "lost+found"
    ]
    num_of_files_in_pod = len(files)
    assert num_of_files_in_pod == expected_num_of_files, (
        f"Number of files in pod is {num_of_files_in_pod}, while the expected is {expected_num_of_files}"
    )


def assert_use_populator(pvc, storage_class, cluster_csi_drivers_names):
    expected_use_populator_value = (
        StorageClass(name=storage_class, client=pvc.client).instance.get("provisioner") in cluster_csi_drivers_names
    )
    assert pvc.use_populator == expected_use_populator_value


def assert_windows_directory_existence(
    expected_result: bool, windows_vm: VirtualMachineForTests, directory_path: str
) -> None:
    cmd = shlex.split(f'powershell -command "Test-Path -Path {directory_path}"')
    out = run_ssh_commands(host=windows_vm.ssh_exec, commands=cmd, wait_timeout=TIMEOUT_2MIN, sleep=TIMEOUT_5SEC)[
        0
    ].strip()
    assert expected_result == ast.literal_eval(out), f"Directory exist: {out}, expected result: {expected_result}"


def create_windows_directory(windows_vm: VirtualMachineForTests, directory_path: str) -> None:
    cmd = shlex.split(
        f'powershell -command "New-Item -Path {directory_path} -ItemType Directory -Force"',
    )
    run_ssh_commands(host=windows_vm.ssh_exec, commands=cmd, wait_timeout=TIMEOUT_2MIN, sleep=TIMEOUT_5SEC)
    assert_windows_directory_existence(
        expected_result=True,
        windows_vm=windows_vm,
        directory_path=directory_path,
    )


def expected_hotplug_serials(count: int, serial: str) -> list[str]:
    """Build the expected serial list for hotplugged disks.

    Single-disk uses the bare serial; multi-disk appends an index suffix to distinguish disks,
    matching the indexed assignment done in the hotplugged_dvs_scope_class fixture.

    Args:
        count: Number of hotplugged disks.
        serial: Base serial string.

    Returns:
        List of expected serial strings.
    """
    if count == 1:
        return [serial]
    return [f"{serial}-{idx}" for idx in range(count)]


def assert_disk_bus(vm: VirtualMachineForTests, volume: DataVolume, expected_bus: str) -> None:
    """Assert that a hotplugged volume has the expected disk bus type.

    Args:
        vm: Virtual machine instance.
        volume: DataVolume expected to be hotplugged.
        expected_bus: Expected bus type (e.g., "virtio", "scsi")

    Raises:
        AssertionError: If disk is not found or bus type does not match.
    """
    disk = next(
        (
            disk_entry
            for disk_entry in vm.vmi.instance.spec.domain.devices.disks
            if disk_entry.get("name") == volume.name
        ),
        None,
    )
    assert disk is not None, f"Disk {volume.name} not found in VM {vm.name}"
    actual_bus = disk.get("disk", {}).get("bus")
    assert actual_bus == expected_bus, f"Disk {volume.name} has bus '{actual_bus}' but expected '{expected_bus}'"


def check_file_in_vm(
    vm: VirtualMachineForTests,
    file_name: str,
    file_content: str,
    username: str | None = None,
    password: str | None = None,
) -> None:
    """
    Check that a file exists in a VM with expected content.
    VM must be running before calling this function.

    Args:
        vm: VirtualMachine instance
        file_name: Name of the file to check
        file_content: Expected content in the file
        username: Optional username for console login (defaults to vm.username)
        password: Optional password for console login (defaults to vm.password)
    """
    LOGGER.info(f"Verifying file {file_name} exists in VM {vm.name}")
    with console.Console(vm=vm, username=username, password=password) as vm_console:
        LOGGER.info(f"Checking file contents for {file_name} in VM {vm.name}")
        vm_console.sendline(LS_COMMAND)
        vm_console.expect(pattern=file_name, timeout=TIMEOUT_20SEC)
        vm_console.sendline(f"cat {file_name}")
        vm_console.expect(pattern=file_content, timeout=TIMEOUT_20SEC)


def get_storage_class_for_storage_migration(storage_class: str, cluster_storage_classes_names: list[str]) -> str:
    """Validate that the requested storage class exists in the cluster.

    Args:
        storage_class: Name of the storage class to validate.
        cluster_storage_classes_names: List of available storage class names in the cluster.

    Returns:
        The validated storage class name if it exists.

    Raises:
        pytest.Failed: If the storage class is not found in the cluster.
    """
    if storage_class in cluster_storage_classes_names:
        return storage_class

    pytest.fail(
        NO_STORAGE_CLASS_FAILURE_MESSAGE.format(
            storage_class=storage_class, cluster_storage_classes_names=cluster_storage_classes_names
        )
    )


def blank_dv_template(name: str, namespace: str, storage_class_name: str, client: DynamicClient) -> dict[str, Any]:
    """Build a blank DataVolume template dict suitable for VM dataVolumeTemplates.

    Args:
        name: DataVolume name.
        namespace: Target namespace (stripped from the returned dict for template use).
        storage_class_name: Storage class for the blank PVC.
        client: DynamicClient used to render the DataVolume resource.

    Returns:
        Mutable DataVolume resource dict with namespace removed, ready for use in
        VM dataVolumeTemplates.
    """
    data_volume = DataVolume(
        name=name,
        namespace=namespace,
        client=client,
        source_dict=construct_datavolume_source_dict(source="blank"),
        size=BLANK_DV_SIZE,
        storage_class=storage_class_name,
        api_name="storage",
    )
    data_volume.to_dict()
    del data_volume.res["metadata"]["namespace"]
    return data_volume.res


class VMWithSeveralBlankDisks(VirtualMachineForTests):
    """VM that injects blank data disks at creation time to avoid post-creation PATCH calls."""

    def __init__(self, blank_disk_storage_class_name: str, num_blank_disks: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.blank_disk_storage_class_name = blank_disk_storage_class_name
        self.num_blank_disks = num_blank_disks

    def to_dict(self) -> None:
        """Build the VM resource dict and add blank disk entries to it.

        Note:
            Do not call more than once. Each call appends the blank disks to the resource dict,
            so a second call will result in duplicate disks.
        """
        super().to_dict()
        template_spec = self.res["spec"]["template"]["spec"]
        disks = template_spec["domain"]["devices"]["disks"]
        volumes = template_spec["volumes"]
        dv_templates = self.res["spec"]["dataVolumeTemplates"]

        for disk_index in range(self.num_blank_disks):
            dv_name = f"{self.name}-blank-{disk_index}"
            template = blank_dv_template(
                name=dv_name,
                namespace=self.namespace,
                storage_class_name=self.blank_disk_storage_class_name,
                client=self.client,
            )
            dv_templates.append(template)
            disks.append({"disk": {"bus": self.disk_type}, "name": dv_name})
            volumes.append({"name": dv_name, "dataVolume": {"name": dv_name}})


def mount_hotplug_volume(vm: VirtualMachineForTests, device: str, mount_path: str) -> None:
    """Format and mount a hotplugged disk device in the guest.

    Args:
        vm: VM in which to mount the device.
        device: Full device path in the guest (e.g. '/dev/sda').
        mount_path: Directory path to mount the device to.
    """
    run_ssh_commands(
        host=vm.ssh_exec,
        commands=[
            shlex.split(cmd)
            for cmd in [
                f"sudo mkfs.ext4 {device}",
                f"sudo mkdir -p {mount_path}",
                f"sudo mount {device} {mount_path}",
                f"sudo chmod 777 {mount_path}",
            ]
        ],
        wait_timeout=TIMEOUT_2MIN,
        sleep=TIMEOUT_5SEC,
    )


def wait_for_data_import_cron_imported_digest(data_import_cron: DataImportCron, expected_digest: str) -> None:
    """
    Wait until a DataImportCron completes an import of the expected image digest.

    Polls until the digest recorded by the DataImportCron (in the
    ``cdi.kubevirt.io/storage.import.imageStreamDockerRef`` annotation) matches
    ``expected_digest``, and the DataImportCron's UpToDate condition confirms the
    import of that digest completed successfully.

    Args:
        data_import_cron: The DataImportCron to verify.
        expected_digest: The sha256 digest (hex, without the ``sha256:`` prefix) the
            DataImportCron is expected to import.

    Raises:
        TimeoutExpiredError: If the DataImportCron does not complete an import of the
            expected digest within the timeout.
    """

    def _imported_expected_digest() -> bool:
        cron_instance = data_import_cron.instance
        if cron_instance.status is None:
            return False
        if not any(
            condition["type"] == DataImportCron.Condition.UP_TO_DATE and condition["status"] == "True"
            for condition in cron_instance.status.conditions
        ):
            return False
        image_ref = cron_instance.metadata.annotations[DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION]
        return image_ref.endswith(f"@sha256:{expected_digest}")

    try:
        for sample in TimeoutSampler(
            wait_timeout=TIMEOUT_5MIN,
            sleep=TIMEOUT_5SEC,
            func=_imported_expected_digest,
        ):
            if sample:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"DataImportCron {data_import_cron.name} did not complete an import of digest {expected_digest}")
        raise


def wait_for_succeeded_imported_object(
    namespace: str,
    name: str,
    storage_with_import_cron_source_snapshot: bool,
    client: DynamicClient,
) -> None:
    """
    Wait until the DataImportCron imported object (DataVolume/PVC or VolumeSnapshot) succeeds.

    Args:
        namespace: Namespace where the imported object was created by the DataImportCron.
        name: Name of the imported object.
        storage_with_import_cron_source_snapshot: True if the DataImportCron source format is
            a VolumeSnapshot, False if it is a DataVolume/PVC.
        client: Client for the imported object lookups.
    """
    if storage_with_import_cron_source_snapshot:
        wait_for_volume_snapshot_ready_to_use(namespace=namespace, name=name, client=client)
    else:
        wait_for_succeeded_dv(namespace=namespace, dv_name=name, client=client)


def assert_first_imported_object_was_deleted(namespace: str, name: str, client: DynamicClient) -> None:
    """
    Verify that the first object imported by the DataImportCron was garbage-collected (deleted).

    Args:
        namespace: Namespace where the imported object was created by the DataImportCron.
        name: Name of the imported object.
        client: Client for the imported object lookups.

    Raises:
        TimeoutExpiredError: If the object still exists when the timeout expires, meaning
            garbage collection did not delete it.
    """
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_3MIN,
        sleep=TIMEOUT_5SEC,
        func=lambda: (
            PersistentVolumeClaim(namespace=namespace, name=name, client=client).exists
            or VolumeSnapshot(namespace=namespace, name=name, client=client).exists
        ),
    )
    try:
        for sample in samples:
            if not sample:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"Garbage collection failed, first object '{name}' was not deleted")
        raise
