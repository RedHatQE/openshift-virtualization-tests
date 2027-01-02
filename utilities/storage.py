import logging
import math
import os
import shlex
from collections.abc import Collection, Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import cachetools.func
import kubernetes
import requests
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import NotFoundError
from ocp_resources.cdi import CDI
from ocp_resources.cdi_config import CDIConfig
from ocp_resources.data_source import DataSource
from ocp_resources.datavolume import DataVolume
from ocp_resources.hostpath_provisioner import HostPathProvisioner
from ocp_resources.namespace import Namespace
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.pod import Pod
from ocp_resources.resource import NamespacedResource, ResourceEditor
from ocp_resources.storage_class import StorageClass
from ocp_resources.storage_profile import StorageProfile
from ocp_resources.virtual_machine_snapshot import VirtualMachineSnapshot
from ocp_resources.volume_snapshot import VolumeSnapshot
from ocp_resources.volume_snapshot_class import VolumeSnapshotClass
from pyhelper_utils.shell import run_ssh_commands
from pytest import FixtureRequest
from pytest_testconfig import config as py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler, retry

import utilities.artifactory
import utilities.infra
import utilities.virt as virt_util
from utilities import console
from utilities.architecture import get_multiarch_cpu_arch
from utilities.artifactory import get_test_artifact_server_url
from utilities.constants import Images
from utilities.constants.components import HPP_POOL
from utilities.constants.images import OS_FLAVOR_WINDOWS
from utilities.constants.networking import POD_CONTAINER_SPEC
from utilities.constants.storage import (
    BIND_IMMEDIATE_ANNOTATION,
    CDI_LABEL,
    HOTPLUG_DISK_SERIAL,
)
from utilities.constants.timeouts import (
    TIMEOUT_1MIN,
    TIMEOUT_1SEC,
    TIMEOUT_2MIN,
    TIMEOUT_3MIN,
    TIMEOUT_5MIN,
    TIMEOUT_5SEC,
    TIMEOUT_6MIN,
    TIMEOUT_10MIN,
    TIMEOUT_10SEC,
    TIMEOUT_20SEC,
    TIMEOUT_30MIN,
    TIMEOUT_30SEC,
    TIMEOUT_60MIN,
)
from utilities.exceptions import UrlNotFoundError

if TYPE_CHECKING:
    from utilities.virt import VirtualMachineForTests

HOTPLUG_VOLUME = "hotplugVolume"
DATA_IMPORT_CRON_SUFFIX = "-image-cron"
RESOURCE_MANAGED_BY_DATA_IMPORT_CRON_LABEL = f"{NamespacedResource.ApiGroup.CDI_KUBEVIRT_IO}/dataImportCron"
HOSTPATH_CSI = "hostpath-csi"
HPP_CSI = "hpp-csi"


LOGGER = logging.getLogger(__name__)
_DEFAULT_DISK_SERIAL_COMMAND = shlex.split("sudo ls /dev/disk/by-id")


def create_dummy_first_consumer_pod(
    client: DynamicClient,
    volume_mode: str = DataVolume.VolumeMode.FILE,
    dv: DataVolume | None = None,
    pvc: PersistentVolumeClaim | None = None,
) -> None:
    """
    Create a dummy pod that will become the PVCs first consumer.

    Triggers start of CDI worker pod.

    Args:
        client: Kubernetes client to use for creating the pod.
        volume_mode: Volume mode for the PVC mount.
        dv: DataVolume to consume. Mutually exclusive with pvc.
        pvc: PVC to consume directly. Mutually exclusive with dv.
    """
    if not (pvc or dv):
        raise ValueError("Exactly one of the args: (dv,pvc) must be passed")
    if dv:
        for sample in TimeoutSampler(
            wait_timeout=TIMEOUT_20SEC,
            sleep=TIMEOUT_1SEC,
            func=lambda: (
                dv.instance.get("status").get("phase")
                in [
                    dv.Status.PENDING_POPULATION,
                    dv.Status.WAIT_FOR_FIRST_CONSUMER,
                ]
            ),
        ):
            if sample:
                break
        pvc = pvc or dv.pvc
    if not pvc:
        raise ValueError("Could not resolve PVC from provided arguments")
    with PodWithPVC(
        namespace=pvc.namespace,
        name=f"first-consumer-{pvc.name}",
        pvc_name=pvc.name,
        containers=get_containers_for_pods_with_pvc(volume_mode=volume_mode, pvc_name=pvc.name),
        client=client,
    ) as pod:
        LOGGER.info(
            f"Created dummy pod {pod.name} to be the first consumer of the PVC, "
            "this triggers the start of CDI worker pods in case the PVC is backed by DV"
        )


def _http_source_spec(*, url: str | None) -> dict[str, Any]:
    """Return the source spec of an http DataVolume source, validating the URL first.

    Raises:
        FileNotFoundError: When the URL is not reachable and not excluded from validation.
    """
    if not utilities.infra.url_excluded_from_validation(url):
        validate_file_exists_in_url(url=url)

    return {"http": {"url": url}}


def _registry_source_spec(*, url: str | None) -> dict[str, Any]:
    """Return the source spec of a registry DataVolume source, tagged with the cluster CPU architecture."""
    registry_spec: dict[str, Any] = {"url": url}
    if cpu_arch := get_multiarch_cpu_arch():
        registry_spec["platform"] = {"architecture": cpu_arch}

    return {"registry": registry_spec}


def _pvc_source_spec(*, source_pvc_name: str | None, source_pvc_namespace: str | None) -> dict[str, Any]:
    """Return the source spec of a PVC DataVolume source."""
    pvc_spec: dict[str, Any] = {"name": source_pvc_name}
    if source_pvc_namespace is not None:
        pvc_spec["namespace"] = source_pvc_namespace

    return {"pvc": pvc_spec}


def construct_datavolume_source_dict(
    source: str,
    url: str | None = None,
    secret_name: str | None = None,
    cert_configmap_name: str | None = None,
    source_pvc_name: str | None = None,
    source_pvc_namespace: str | None = None,
) -> dict[str, Any]:
    """
    Build a DataVolume source_dict.

    Args:
        source: Source type ("http", "registry", "pvc", "blank", "upload").
        url: URL for http/registry sources.
        secret_name: Optional Secret name for authentication (http/registry sources).
        cert_configmap_name: Optional ConfigMap name for TLS certificates (http/registry sources).
        source_pvc_name: PVC name for pvc source type.
        source_pvc_namespace: Namespace of the source PVC.

    Returns:
        dict[str, Any]: The constructed source_dict for DataVolume.
    """
    if source == "http":
        source_spec: dict[str, Any] = _http_source_spec(url=url)
    elif source == "registry":
        source_spec = _registry_source_spec(url=url)
    elif source == "pvc":
        source_spec = _pvc_source_spec(source_pvc_name=source_pvc_name, source_pvc_namespace=source_pvc_namespace)
    elif source == "blank":
        source_spec = {"blank": {}}
    elif source == "upload":
        source_spec = {"upload": {}}
    else:
        raise ValueError(f"Unsupported source type: {source}")

    if source in ("http", "registry"):
        if secret_name:
            source_spec[source]["secretRef"] = secret_name
        if cert_configmap_name:
            source_spec[source]["certConfigMap"] = cert_configmap_name

    return source_spec


@contextmanager
def create_dv(
    dv_name: str,
    namespace: str,
    client: DynamicClient,
    storage_class: str | None = None,
    access_modes: str | None = None,
    volume_mode: str | None = None,
    url: str | None = None,
    source: str | None = None,
    content_type: str | None = None,
    size: str = "5Gi",
    secret_name: str | None = None,
    cert_configmap_name: str | None = None,
    source_pvc_name: str | None = None,
    source_pvc_namespace: str | None = None,
    annotations: dict[str, str] | None = None,
    teardown: bool = True,
    consume_wffc: bool = True,
    preallocation: bool | None = None,
    api_name: str = "storage",
    source_ref: dict[str, Any] | None = None,
    source_dict: dict[str, Any] | None = None,
    use_artifactory: bool = False,
) -> Generator[DataVolume]:
    """
    Create and manage a DataVolume with optional Artifactory resource lifecycle.

    Context manager that constructs a DataVolume from either a pre-built ``source_dict``/``source_ref``
    or by building one via ``construct_datavolume_source_dict`` from the ``source`` parameter.
    When ``use_artifactory`` is True for http/registry sources, creates namespace-scoped
    Artifactory Secret and ConfigMap resources that are cleaned up on exit.

    Args:
        dv_name: Name for the DataVolume resource.
        namespace: Target Kubernetes namespace.
        client: Kubernetes dynamic client.
        storage_class: StorageClass name.
        access_modes: PVC access mode (e.g. "ReadWriteOnce").
        volume_mode: PVC volume mode ("Block" or "Filesystem").
        url: Source URL for http/registry sources.
        source: Source type ("http", "registry", "pvc", "blank", "upload").
            Used to construct ``source_dict`` when neither ``source_dict`` nor ``source_ref`` is provided.
        content_type: CDI content type (e.g. "kubevirt").
        size: PVC size (default "5Gi").
        secret_name: Pre-existing Secret name for source authentication.
        cert_configmap_name: Pre-existing ConfigMap name for TLS certificates.
        source_pvc_name: PVC name for clone sources.
        source_pvc_namespace: Namespace of the source PVC for clone sources.
        annotations: Annotations dict to apply to the DataVolume.
        teardown: Whether to delete the DataVolume on context exit.
        consume_wffc: Whether to create a dummy consumer pod for WaitForFirstConsumer storage classes.
        preallocation: Whether to preallocate the target PVC.
        api_name: CDI API group name (default "storage").
        source_ref: Pre-built sourceRef dict for DataVolume.
        source_dict: Pre-built source dict for DataVolume.
        use_artifactory: Whether to create Artifactory Secret/ConfigMap for http/registry sources.

    Yields:
        DataVolume: The created DataVolume resource.

    Raises:
        ValueError: If ``source`` is not provided when ``source_dict`` and ``source_ref`` are both None.
    """
    artifactory_secret = None
    artifactory_config_map = None

    try:
        if source_dict is None and source_ref is None:
            if not source:
                raise ValueError("'source' is required when 'source_dict' and 'source_ref' are not provided")

            LOGGER.info("No 'source_dict' or 'source_ref' provided - will construct the 'source_dict'")

            if source in ("http", "registry") and use_artifactory:
                LOGGER.info(f"Creating artifactory resources for DV '{dv_name}' in namespace '{namespace}'")
                LOGGER.info(f"DV source is '{source}' with url: {url}")

                if not secret_name:
                    artifactory_secret = utilities.artifactory.get_artifactory_secret(
                        namespace=namespace, client=client
                    )
                    secret_name = artifactory_secret.name
                if not cert_configmap_name:
                    artifactory_config_map = utilities.artifactory.get_artifactory_config_map(
                        namespace=namespace, client=client
                    )
                    cert_configmap_name = artifactory_config_map.name

            source_dict = construct_datavolume_source_dict(
                source=source,
                url=url,
                secret_name=secret_name,
                cert_configmap_name=cert_configmap_name,
                source_pvc_name=source_pvc_name,
                source_pvc_namespace=source_pvc_namespace,
            )

        with DataVolume(
            name=dv_name,
            namespace=namespace,
            client=client,
            content_type=content_type,
            size=size,
            storage_class=storage_class,
            access_modes=access_modes,
            volume_mode=volume_mode,
            annotations=annotations,
            teardown=teardown,
            preallocation=preallocation,
            api_name=api_name,
            source_ref=source_ref,
            source_dict=source_dict,
        ) as dv:
            if storage_class and sc_volume_binding_mode_is_wffc(sc=storage_class, client=client) and consume_wffc:
                create_dummy_first_consumer_pod(client=client, dv=dv)
            yield dv

    finally:
        utilities.artifactory.cleanup_artifactory_secret_and_config_map(
            artifactory_secret=artifactory_secret, artifactory_config_map=artifactory_config_map
        )


def _resolve_storage_class(
    *, storage_class_matrix: dict[str, dict[str, Any]] | None, storage_class: str | None, params_dict: dict[str, Any]
) -> str | None:
    """Return the storage class to use, preferring the matrix over the explicit and parametrized values."""
    if storage_class_matrix:
        return [*storage_class_matrix][0]

    return storage_class or params_dict.get("storage_class")


def _resolve_dv_identity(
    *, params_dict: dict[str, Any], os_matrix: dict[str, dict[str, Any]] | None
) -> tuple[str, str, str | None]:
    """Return the DV name, image and size, taken from the OS matrix or from the parametrized values."""
    if os_matrix:
        os_matrix_key = [*os_matrix][0]
        return os_matrix_key, os_matrix[os_matrix_key]["image_path"], os_matrix[os_matrix_key].get("dv_size")

    image = params_dict.get("image", "")
    dv_name = (params_dict.get("dv_name") or "").replace(".", "-").lower()

    return dv_name, image, params_dict.get("dv_size")


def _existing_golden_image(*, client: DynamicClient, dv_name: str, dv_namespace: str) -> DataVolume | None:
    """Return the existing golden image DataVolume, or None when it was not created yet."""
    try:
        return list(DataVolume.get(client=client, name=dv_name, namespace=dv_namespace))[0]
    except NotFoundError:
        LOGGER.warning(f"Golden image {dv_name} not found; DV will be created.")
        return None


def _data_volume_kwargs(
    *,
    params_dict: dict[str, Any],
    dv_name: str,
    dv_namespace: str,
    source: str,
    dv_size: str | None,
    storage_class: str | None,
    consume_wffc: bool,
    bind_immediate: bool | None,
    url: str | None,
    client: DynamicClient,
) -> dict[str, Any]:
    """Build the create_dv arguments of the DataVolume fixture."""
    dv_kwargs = {
        "dv_name": dv_name,
        "namespace": dv_namespace,
        "source": source,
        "size": dv_size,
        "storage_class": storage_class,
        "access_modes": params_dict.get("access_modes"),
        "volume_mode": params_dict.get("volume_mode"),
        "consume_wffc": consume_wffc,
        "annotations": BIND_IMMEDIATE_ANNOTATION if bind_immediate else None,
        "preallocation": params_dict.get("preallocation", None),
        "url": url,
        "client": client,
        "use_artifactory": source == "http",
    }
    if params_dict.get("cert_configmap_name"):
        dv_kwargs["cert_configmap_name"] = params_dict["cert_configmap_name"]

    return dv_kwargs


def _wait_for_data_volume(
    *,
    dv: DataVolume,
    params_dict: dict[str, Any],
    source: str,
    consume_wffc: bool,
    storage_class: str | None,
    bind_immediate: bool | None,
    image: str,
    client: DynamicClient,
) -> None:
    """Wait for the DataVolume to reach the state the fixture parameters ask for."""
    if not params_dict.get("wait", True):
        return

    if source == "upload":
        dv.wait_for_status(status=DataVolume.Status.UPLOAD_READY, timeout=TIMEOUT_3MIN)
        return

    # In the case of WFFC Storage Class && caller asking to NOT consume && WFFC feature gate enabled
    # and bind_immediate is False (i.e bind_immediate annotation will be added, import will not wait
    # first consumer)
    # We will hand out a DV that has nothing on it, just waiting to be further consumed by kubevirt
    # It will be in a status 'PendingPopulation' (for csi storage)
    if (
        not consume_wffc
        and storage_class
        and sc_volume_binding_mode_is_wffc(sc=storage_class, client=client)
        and not bind_immediate
    ):
        dv.wait_for_status(status=dv.Status.PENDING_POPULATION, timeout=TIMEOUT_10SEC)
        return

    dv.wait_for_dv_success(timeout=TIMEOUT_60MIN if OS_FLAVOR_WINDOWS in image else TIMEOUT_30MIN)


def data_volume(
    namespace: Namespace,
    client: DynamicClient,
    storage_class_matrix: dict[str, dict[str, Any]] | None = None,
    storage_class: str | None = None,
    request: FixtureRequest | None = None,
    os_matrix: dict[str, dict[str, Any]] | None = None,
    check_dv_exists: bool = False,
    bind_immediate: bool | None = None,
) -> Generator[DataVolume]:
    """
    DV creation using create_dv.

    Args:
        namespace: The Namespace object where the DataVolume will be created.
        client: DynamicClient for API operations.
        storage_class_matrix (dict): Optional dictionary containing storage class configuration.
        storage_class (str): Name of the storage class to use.
        request: Optional pytest request fixture containing parametrized test data in request.param.
        os_matrix (dict): Contains current os_matrix attributes
        check_dv_exists (bool): Skip DV creation if DV exists. Used for golden images. IF the DV exists in golden images
            namespace, it can be used for cloning.
        bind_immediate (bool): If True, adds the cdi.kubevirt.io/storage.bind.immediate.requested annotation

    Yields:
        DataVolume: The created or existing DataVolume resource.
    """
    params_dict = request.param if request else {}
    storage_class = _resolve_storage_class(
        storage_class_matrix=storage_class_matrix, storage_class=storage_class, params_dict=params_dict
    )

    # DV name is the only mandatory value; the rest can come from request.param
    # or from rhel_os_matrix / windows_os_matrix (passed as os_matrix)
    source = params_dict.get("source", "http")
    consume_wffc = params_dict.get("consume_wffc", True)
    dv_namespace = namespace.name
    dv_name, image, dv_size = _resolve_dv_identity(params_dict=params_dict, os_matrix=os_matrix)

    # Don't need URL for DVs that are not http
    url = f"{get_test_artifact_server_url()}{image}" if source == "http" else None

    # For golden images; images are created once per module in the golden images namespace and
    # cloned when using common templates. If the DV exists, yield it, else create a new one.
    # If the SC is HPP, cdi.kubevirt.io/storage.bind.immediate.requested annotation should be
    # used to avoid wffc.
    if check_dv_exists:
        consume_wffc = False
        bind_immediate = True
        if golden_image := _existing_golden_image(client=client, dv_name=dv_name, dv_namespace=dv_namespace):
            # The fixture ends here: falling through would create the DV and yield a second time,
            # which pytest reports as a teardown error.
            yield golden_image
            return

    dv_kwargs = _data_volume_kwargs(
        params_dict=params_dict,
        dv_name=dv_name,
        dv_namespace=dv_namespace,
        source=source,
        dv_size=dv_size,
        storage_class=storage_class,
        consume_wffc=consume_wffc,
        bind_immediate=bind_immediate,
        url=url,
        client=client,
    )
    with create_dv(**{k: v for k, v in dv_kwargs.items() if v is not None}) as dv:
        _wait_for_data_volume(
            dv=dv,
            params_dict=params_dict,
            source=source,
            consume_wffc=consume_wffc,
            storage_class=storage_class,
            bind_immediate=bind_immediate,
            image=image,
            client=client,
        )
        yield dv


@retry(wait_timeout=TIMEOUT_1MIN, sleep=TIMEOUT_1SEC)
def get_downloaded_artifact(remote_name, local_name):
    """
    Download image or artifact to local tmpdir path
    """
    artifactory_header = utilities.artifactory.get_artifactory_header()
    url = f"{get_test_artifact_server_url()}{remote_name}"
    resp = requests.head(
        url,
        headers=artifactory_header,
        verify=False,
        allow_redirects=True,
    )
    assert resp.status_code == requests.codes.ok, f"Unable to connect to {url} with error: {resp}."
    LOGGER.info(f"Download {url} to {local_name}")
    with requests.get(url, headers=artifactory_header, verify=False, stream=True) as created_request:
        created_request.raise_for_status()
        with open(local_name, "wb") as file_downloaded:
            file_downloaded.writelines(created_request.iter_content(chunk_size=8192))
    try:
        assert os.path.isfile(local_name)
        return True

    except FileNotFoundError as err:
        LOGGER.error(err)
        raise


def get_storage_class_dict_from_matrix(storage_class: str) -> dict:
    storages = py_config["system_storage_class_matrix"]
    matching_storage_classes = [sc for sc in storages if [*sc][0] == storage_class]
    if not matching_storage_classes:
        raise ValueError(f"{storage_class} not found in {storages}")
    return matching_storage_classes[0]


def sc_volume_binding_mode_is_wffc(sc: str, client: DynamicClient) -> bool:
    return (
        StorageClass(name=sc, client=client).instance["volumeBindingMode"]
        == StorageClass.VolumeBindingMode.WaitForFirstConsumer
    )


@contextmanager
def virtctl_volume(
    action,
    namespace,
    vm_name,
    volume_name,
    bus=None,
    serial=None,
    persist=None,
):
    operation = {"add": "addvolume"}
    volume_operation = operation[action]
    command = [
        f"{volume_operation}",
        f"{vm_name}",
        f"--volume-name={volume_name}",
    ]
    if serial:
        command.append(f"--serial={serial}")
    if persist:
        command.append("--persist")
    if bus:
        command.append(f"--bus={bus}")

    add_command_returned = False
    try:
        result = utilities.infra.run_virtctl_command(command=command, namespace=namespace)
        add_command_returned = True
        yield result
    finally:
        # Only remove a volume this context actually attempted to add: if addvolume raised
        # before returning, the volume may pre-exist and must not be removed.
        if add_command_returned:
            # clean up:
            command = [
                "removevolume",
                "--persist",
                f"{vm_name}",
                f"--volume-name={volume_name}",
            ]
            utilities.infra.run_virtctl_command(command=command, namespace=namespace)


def virtctl_memory_dump(
    namespace,
    action,
    vm_name,
    claim_name=None,
    storage_class=None,
    create_claim=None,
):
    """
    Dump the memory of a running VM to a PVC.

    Args:
        namespace (:obj: `Namespace`): namespace resource
        action (str): get - trigger memory dump; remove - disassociation of the memory dump pvc
        vm_name (str): virtual machine name
        claim_name (str): PVC name to contain the memory dump
        storage_class (str): Storage class for the memory dump PVC
        create_claim (bool): If true, create new PVC that will contain memory dump
    """
    command = [
        "memory-dump",
        action,
        vm_name,
    ]
    if claim_name:
        command.append(f"--claim-name={claim_name}")
    if create_claim:
        command.append("--create-claim")
    if storage_class:
        command.append(f"--storage-class={storage_class}")

    return utilities.infra.run_virtctl_command(command=command, namespace=namespace)


def _resolve_upload_storage_config(
    *, storage_class: str, volume_mode: str | None, access_mode: str | None
) -> tuple[str, str, str]:
    """Return the storage class, volume mode and access mode for an upload, completed from the matrix."""
    storage_class_dict = get_storage_class_dict_from_matrix(storage_class=storage_class)
    storage_class = [*storage_class_dict][0]

    return (
        storage_class,
        volume_mode or storage_class_dict[storage_class]["volume_mode"],
        access_mode or storage_class_dict[storage_class]["access_mode"],
    )


def _virtctl_upload_command(
    *,
    name: str,
    pvc: bool,
    image_path: str,
    size: str,
    client: DynamicClient,
    storage_class: str | None,
    volume_mode: str | None,
    access_mode: str | None,
    uploadproxy_url: str | None,
    wait_secs: int | None,
    insecure: bool,
    no_create: bool,
    consume_wffc: bool,
) -> list[str]:
    """Build the virtctl image-upload command for the requested DataVolume or PVC."""
    command = [
        "image-upload",
        "pvc" if pvc else "dv",
        f"{name}",
        f"--image-path={image_path}",
        f"--size={size}",
    ]
    if storage_class:
        storage_class, volume_mode, access_mode = _resolve_upload_storage_config(
            storage_class=storage_class, volume_mode=volume_mode, access_mode=access_mode
        )
        command.append(f"--storage-class={storage_class}")

    if access_mode:
        command.append(f"--access-mode={access_mode}")

    if uploadproxy_url:
        command.append(f"--uploadproxy-url={uploadproxy_url}")

    if wait_secs:
        command.append(f"--wait-secs={wait_secs}")

    if insecure:
        command.append("--insecure")

    if volume_mode:
        command.append(f"--volume-mode={volume_mode.lower()}")

    if no_create:
        command.append("--no-create")

    if (
        storage_class
        and sc_volume_binding_mode_is_wffc(sc=storage_class, client=client)
        and consume_wffc
        and not no_create
    ):
        command.append("--force-bind")

    return command


@contextmanager
def virtctl_upload_dv(
    namespace,
    name,
    image_path,
    size,
    client,
    pvc=False,
    storage_class=None,
    volume_mode=None,
    access_mode=None,
    uploadproxy_url=None,
    wait_secs=None,
    insecure=False,
    no_create=False,
    consume_wffc=True,
    cleanup=True,
):
    resource_to_cleanup = (
        PersistentVolumeClaim(namespace=namespace, name=name, client=client)
        if pvc
        else DataVolume(namespace=namespace, name=name, client=client)
    )
    command = _virtctl_upload_command(
        name=name,
        pvc=pvc,
        image_path=image_path,
        size=size,
        client=client,
        storage_class=storage_class,
        volume_mode=volume_mode,
        access_mode=access_mode,
        uploadproxy_url=uploadproxy_url,
        wait_secs=wait_secs,
        insecure=insecure,
        no_create=no_create,
        consume_wffc=consume_wffc,
    )

    try:
        yield utilities.infra.run_virtctl_command(command=command, namespace=namespace)
    finally:
        if cleanup:
            resource_to_cleanup.clean_up()


def check_upload_virtctl_result(
    result,
    expected_success=True,
    expected_output="Processing completed successfully",
    assert_message=None,
):
    LOGGER.info("Check status and output of virtctl")
    status, out, err = result
    assert_message = assert_message or err
    if expected_success:
        assert status, assert_message
        assert expected_output in out, out
    else:
        assert not status, assert_message
        assert expected_output in err, err


class ErrorMsg:
    """
    error messages that might show in pod containers
    """

    EXIT_STATUS_2 = (
        "Unable to process data: "
        "Unable to transfer source data to target directory: unable to untar files from endpoint: exit status 2"
    )
    CERTIFICATE_SIGNED_UNKNOWN_AUTHORITY = "certificate signed by unknown authority"
    DISK_IMAGE_IN_CONTAINER_NOT_FOUND = (
        "Unable to process data: Unable to transfer source data to scratch space: "
        "Failed to read registry image: Failed to find VM disk image file in the container image"
    )
    DATA_VOLUME_TOO_SMALL = "DataVolume too small to contain image"
    LARGER_PVC_REQUIRED = "A larger PVC is required"
    LARGER_PVC_REQUIRED_CLONE = "target resources requests storage size is smaller than the source"
    INVALID_FORMAT_FOR_QCOW = "Unable to process data: Invalid format qcow for image "
    COULD_NOT_OPEN_SIZE_TOO_BIG = "Unable to process data: qemu-img: Could not open '/data/disk.img': L1 size too big"
    REQUESTED_RANGE_NOT_SATISFIABLE = (
        "Unable to process data: qemu-img: curl: The requested URL returned error: 416 Requested Range Not Satisfiable"
    )
    CANNOT_CREATE_RESOURCE = r".*cannot create resource.*|.*has insufficient permissions in clone source namespace.*"
    CANNOT_DELETE_RESOURCE = r".*cannot delete resource.*|.*has insufficient permissions in clone source namespace.*"
    ASSUMING_PVC_SUCCESSFULLY_POPULATED = "PVC {pvc_name} already successfully {populated}"


def get_containers_for_pods_with_pvc(volume_mode, pvc_name):
    if volume_mode == DataVolume.VolumeMode.BLOCK:
        volume_path = {"volumeDevices": [{"devicePath": "/pvc/disk.img", "name": pvc_name}]}
    else:
        volume_path = {"volumeMounts": [{"mountPath": "/pvc", "name": pvc_name}]}
    return [{**POD_CONTAINER_SPEC, **volume_path}]


class PodWithPVC(Pod):
    def __init__(self, name, namespace, pvc_name, containers, teardown=True, client=None):
        super().__init__(name=name, namespace=namespace, containers=containers, teardown=teardown, client=client)
        self._pvc_name = pvc_name

    def to_dict(self):
        super().to_dict()
        self.res.update({
            "spec": {
                "containers": self.containers,
                "volumes": [
                    {
                        "name": self._pvc_name,
                        "persistentVolumeClaim": {"claimName": self._pvc_name},
                    }
                ],
            }
        })

    def delete(self, wait=False, timeout=TIMEOUT_3MIN, body=None):
        return super().delete(
            wait=wait,
            timeout=timeout,
            body=kubernetes.client.V1DeleteOptions(grace_period_seconds=0),
        )


def data_volume_template_dict_with_pvc_source(
    target_dv_name: str,
    target_dv_namespace: str,
    source_dv: DataVolume,
    volume_mode: str | None = None,
    size: str | None = None,
    storage_class: str | None = None,
) -> dict[str, Any]:
    dv = DataVolume(
        name=target_dv_name,
        namespace=target_dv_namespace,
        client=source_dv.client,
        source_dict=construct_datavolume_source_dict(
            source="pvc",
            source_pvc_name=source_dv.name,
            source_pvc_namespace=source_dv.namespace,
        ),
        storage_class=storage_class,
        volume_mode=volume_mode,
        size=size or source_dv.size,
        api_name="storage",
    )
    dv.to_dict()
    return dv.res


def data_volume_template_with_source_ref_dict(
    data_source: DataSource, storage_class: str | None = None, name: str | None = None
) -> dict[str, Any]:
    """Build a DataVolume template dict backed by a DataSource source reference.

    Args:
        data_source: The DataSource to clone from.
        storage_class: Storage class for the PVC; if None, the cluster default is used.
        name: Explicit DataVolume name. If None, a unique name is generated from the
            DataSource name. The namespace is stripped from the returned dict so the
            template is safe to embed in a VM's ``dataVolumeTemplates`` list.

    Returns:
        Mutable DataVolume resource dict with ``metadata.namespace`` removed, ready for
        use in VM ``dataVolumeTemplates``.
    """
    dv = DataVolume(
        name=name if name is not None else utilities.infra.unique_name(name=data_source.name),
        namespace=data_source.namespace,
        client=data_source.client,
        size=get_dv_size_from_datasource(data_source=data_source),
        storage_class=storage_class,
        api_name="storage",
        source_ref={
            "kind": data_source.kind,
            "name": data_source.name,
            "namespace": data_source.namespace,
        },
    )
    dv.to_dict()
    # dataVolumeTemplate is not required to have the namespace explicitly set
    dv.res["metadata"].pop("namespace", None)
    return dv.res


def overhead_size_for_dv(image_size, overhead_value):
    """
    Calculate the size of the dv to include overhead and rounds up

    DV creation can be with a fraction only if the corresponding  mebibyte is an integer
    """
    dv_size = image_size / (1 - overhead_value) * 1024
    return f"{math.ceil(dv_size)}Mi"


def cdi_feature_gate_list_with_added_feature(feature: str, client: DynamicClient) -> list[str]:
    return [
        *CDIConfig(name="config", client=client).instance.to_dict().get("spec", {}).get("featureGates", []),
        feature,
    ]


def get_hyperconverged_cdi(admin_client):
    for cdi in CDI.get(
        client=admin_client,
        name="cdi-kubevirt-hyperconverged",
    ):
        return cdi


def write_file(
    vm: virt_util.VirtualMachineForTests,
    filename: str,
    content: str,
    stop_vm: bool = True,
    kubeconfig: str | None = None,
) -> None:
    """
    Start VM if not running, write a file in the VM and stop the VM.

    Args:
        vm: VirtualMachine instance
        filename: Path to the file to write in the VM
        content: Content to write to the file
        stop_vm: Whether to stop the VM after writing the file
        kubeconfig: Optional path to kubeconfig file for remote cluster access
    """
    if not vm.ready:
        vm.start(wait=True)
    prompt = r"\$ "
    with console.Console(vm=vm, prompt=prompt, kubeconfig=kubeconfig) as vm_console:
        vm_console.sendline(f"echo '{content}' >> {filename} && sync")
        vm_console.expect(prompt)
    if stop_vm:
        vm.stop(wait=True)


def write_file_via_ssh(
    vm: virt_util.VirtualMachineForTests, filename: str, content: str, use_sudo: bool = False
) -> None:
    """
    Write content to a file in VM using SSH connection with retry.

    Args:
        vm: VirtualMachine instance with SSH connectivity
        filename: Path to the file to write in the VM
        content: Content to write to the file
        use_sudo: Write via "sudo tee" instead of shell redirection. Required for paths the
            unprivileged SSH user cannot write directly, e.g. raw block devices.
    """
    quoted_content = shlex.quote(s=content)
    quoted_filename = shlex.quote(s=filename)
    if use_sudo:
        cmd = shlex.split(f"echo {quoted_content} | sudo tee {quoted_filename} && sync")
    else:
        cmd = shlex.split(f"echo {quoted_content} > {quoted_filename} && sync")
    run_ssh_commands(host=vm.ssh_exec, commands=cmd, wait_timeout=TIMEOUT_2MIN, sleep=TIMEOUT_5SEC)


def write_file_windows_vm(vm: virt_util.VirtualMachineForTests, file_path: str, content: str) -> None:
    """
    Write content to a file on Windows VM using PowerShell over SSH with retry.

    Args:
        vm: Windows VirtualMachine instance with SSH connectivity
        file_path: Full path to the file on Windows (e.g., "C:/test.txt")
        content: Content to write to the file
    """
    cmd = shlex.split(f'powershell -command "\\"{content}\\" | Out-File -FilePath {file_path} -Append"')
    run_ssh_commands(host=vm.ssh_exec, commands=cmd, wait_timeout=TIMEOUT_2MIN, sleep=TIMEOUT_5SEC)


def run_command_on_vm_and_check_output(
    vm: virt_util.VirtualMachineForTests, command: str, expected_result: str
) -> None:
    """Run command on VM via SSH with retry and verify output matches expected result.

    Command execution is retried with 2-minute timeout and 5-second intervals.

    Args:
        vm (VirtualMachineForTests): VM to run command on.
        command (str): Command to run.
        expected_result (str): Expected result to check.

    Raises:
        AssertionError: If command output differs from expected result.
    """
    cmd_output = run_ssh_commands(
        host=vm.ssh_exec,
        commands=shlex.split(f"bash -c {shlex.quote(command)}"),
        wait_timeout=TIMEOUT_2MIN,
        sleep=TIMEOUT_5SEC,
    )[0].strip()
    expected_result = expected_result.strip()
    assert expected_result == cmd_output, (
        f"Command output mismatch.\nCommand: {command}\nExpected: '{expected_result}'\nActual: '{cmd_output}'"
    )


def assert_disk_serial(
    vm: virt_util.VirtualMachineForTests,
    serials: list[str] | None = None,
    command: list[str] = _DEFAULT_DISK_SERIAL_COMMAND,
) -> None:
    """Assert that hotplug disk serial(s) are visible inside the VM.

    Args:
        vm: Virtual machine instance to inspect.
        serials: Serial strings to verify. Defaults to [HOTPLUG_DISK_SERIAL].
        command: Shell command whose output is searched for the serial strings.
    """
    if serials is None:
        serials = [HOTPLUG_DISK_SERIAL]
    output = run_ssh_commands(host=vm.ssh_exec, commands=command, wait_timeout=TIMEOUT_2MIN, sleep=TIMEOUT_5SEC)[0]
    missing = [serial for serial in serials if serial not in output]
    assert not missing, f"Disk serial(s) {missing} not found in VM, output: {output}"


def assert_hotplugvolume_nonexist(vm: virt_util.VirtualMachineForTests) -> None:
    """Assert no volume in the VM still carries a hotplugVolume marker.

    After a hotplugged disk is persisted the marker must be removed from every
    volumeStatus entry; a leftover indicates the disk was not fully converted
    to a regular disk.

    Args:
        vm: Virtual machine instance to inspect.
    """
    hotplug_statuses = [status for status in vm.vmi.instance.status.volumeStatus if HOTPLUG_VOLUME in status]
    assert not hotplug_statuses, f"Hotplug disk was not converted to a regular disk in {hotplug_statuses}"


def wait_for_vm_volume_ready(
    vm: virt_util.VirtualMachineForTests, volume_name: str, wait_for_disk_in_spec: bool = True
) -> None:
    """Wait for a volume to be ready in the VM.

    Args:
        vm: Virtual machine instance
        volume_name: Name of the volume to wait for
        wait_for_disk_in_spec: If True, also waits for the disk to appear in VM spec (needed for persist=True)
    """
    sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_2MIN,
        sleep=TIMEOUT_1SEC,
        func=lambda: vm.vmi.instance,
    )
    for sample in sampler:
        volume_status = next(
            (
                volume_status_entry
                for volume_status_entry in sample.status.volumeStatus
                if volume_status_entry.get("name") == volume_name
            ),
            None,
        )
        if volume_status and volume_status.get("reason") == "VolumeReady":
            # If persist is used, also wait for disk in spec
            if not wait_for_disk_in_spec or any(
                disk.get("name") == volume_name for disk in sample.spec.domain.devices.disks
            ):
                return


def generate_data_source_dict(dv):
    return {"pvc": {"name": dv.name, "namespace": dv.namespace}}


def create_or_update_data_source(admin_client, dv):
    """
    Create or updates a data source referencing a provided DV.

    As dataSources are automatically created with CNV deployment for golden images support, they can be re-used.
    If a dataSource already exists (with the same name as the target dv), it will be updated.
    Otherwise a new dataSource will be created.

    Args:
        admin_client (client)
        dv (DataVolume): which will be referenced in the data source

    Yields:
        DataSource object
    """
    target_name = dv.name
    target_namespaces = dv.namespace
    try:
        for data_source in DataSource.get(client=admin_client, name=target_name, namespace=target_namespaces):
            LOGGER.info(f"Updating existing dataSource {data_source.name}")
            with ResourceEditor(patches={data_source: generate_data_source_dict(dv=dv)}):
                yield data_source
    except NotFoundError:
        with DataSource(
            name=target_name,
            namespace=target_namespaces,
            client=admin_client,
            source=generate_data_source_dict(dv=dv),
        ) as data_source:
            yield data_source


class HppCsiStorageClass(StorageClass):
    class Name:
        # Without explicit storage pool, used with the Legacy HPP CR
        HOSTPATH_CSI_LEGACY = f"{HOSTPATH_CSI}-legacy"
        HOSTPATH_CSI_BASIC = f"{HOSTPATH_CSI}-basic"  # Part of fresh deployment
        HOSTPATH_CSI_PVC_BLOCK = f"{HOSTPATH_CSI}-pvc-block"  # Part of fresh deployment
        HOSTPATH_CSI_PVC_TEMPLATE_OCS_BLOCK = f"{HOSTPATH_CSI}-pvc-template-ocs-block"
        HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS = f"{HOSTPATH_CSI}-pvc-template-ocs-fs"
        HOSTPATH_CSI_PVC_TEMPLATE_LSO = f"{HOSTPATH_CSI}-pvc-template-lso"

    class StoragePool:
        HOSTPATH_CSI_BASIC = f"{HPP_CSI}-local-basic"
        HOSTPATH_CSI_PVC_BLOCK = f"{HPP_CSI}-pvc-block"
        HOSTPATH_CSI_PVC_TEMPLATE_OCS_BLOCK = f"{HPP_CSI}-pvc-template-ocs-block"
        HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS = f"{HPP_CSI}-pvc-template-ocs-fs"
        HOSTPATH_CSI_PVC_TEMPLATE_LSO = f"{HPP_CSI}-pvc-template-lso"

    def __init__(self, name, client, storage_pool=None, teardown=True):
        super().__init__(
            name=name,
            teardown=teardown,
            provisioner=StorageClass.Provisioner.HOSTPATH_CSI,
            reclaim_policy=StorageClass.ReclaimPolicy.DELETE,
            volume_binding_mode=StorageClass.VolumeBindingMode.WaitForFirstConsumer,
            client=client,
        )
        self._storage_pool = storage_pool

    def to_dict(self):
        super().to_dict()
        if self._storage_pool:
            self.res.update({
                "parameters": {"storagePool": self._storage_pool},
            })


def get_default_storage_class(client: DynamicClient) -> StorageClass:
    storage_classes = list(StorageClass.get(client=client))
    for annotation in [StorageClass.Annotations.IS_DEFAULT_VIRT_CLASS, StorageClass.Annotations.IS_DEFAULT_CLASS]:
        for sc in storage_classes:
            if sc.instance.metadata.get("annotations", {}).get(annotation) == "true":
                return sc
    raise ValueError("No default storage class defined")


def is_snapshot_supported_by_sc(sc_name, client):
    sc_instance = StorageClass(client=client, name=sc_name).instance
    for vsc in VolumeSnapshotClass.get(client=client):
        if vsc.instance.get("driver") == sc_instance.get("provisioner"):
            return True
    return False


def assert_guest_disk_count(vm: VirtualMachineForTests) -> None:
    """Assert that the number of disks visible inside the guest matches the VM spec.

    Swap disks are excluded from the count because they are provisioned by the OS
    and not declared in the VM spec.

    Args:
        vm: A running VM with SSH access.

    Raises:
        AssertionError: If guest disk count does not match the VM spec disk count.
    """
    expected_disks = len(vm.instance.spec.template.spec.domain.devices.disks)
    guest_disk_count = int(
        run_ssh_commands(
            host=vm.ssh_exec,
            commands=[shlex.split("lsblk --nodeps --noheadings | grep disk | grep -v SWAP | wc -l")],
            wait_timeout=TIMEOUT_2MIN,
            sleep=TIMEOUT_5SEC,
        )[0].strip()
    )
    LOGGER.info(f"Guest reports {guest_disk_count} disk(s), VM spec declares {expected_disks} disk(s)")
    assert guest_disk_count == expected_disks, (
        f"Guest disk count ({guest_disk_count}) does not match VM spec ({expected_disks} disks expected)"
    )


def add_dv_to_vm(vm, dv_name=None, template_dv=None):
    """
    Add another DV to a VM

    Can also be used to add a dataVolumeTemplate DV, just pass in template_dv param
    """
    if not (dv_name or template_dv):
        raise ValueError("Either a dv_name (of an existing DV) or template_dv (dataVolumeTemplate spec) must be passed")
    vm_instance = vm.instance.to_dict()
    template_spec = vm_instance["spec"]["template"]["spec"]
    dv_name = dv_name or template_dv["metadata"]["name"]
    patch = {
        "spec": {
            "template": {
                "spec": {
                    "domain": {
                        "devices": {
                            "disks": [
                                *template_spec["domain"]["devices"]["disks"],
                                {"disk": {"bus": "virtio"}, "name": dv_name},
                            ]
                        }
                    },
                    "volumes": [
                        *template_spec["volumes"],
                        {"name": dv_name, "dataVolume": {"name": dv_name}},
                    ],
                },
            },
        }
    }
    if template_dv:
        patch["spec"]["dataVolumeTemplates"] = [
            *vm_instance["spec"].setdefault("dataVolumeTemplates", []),
            template_dv,
        ]
    ResourceEditor(patches={vm: patch}).update()


def create_hpp_storage_class(
    storage_class_name,
    admin_client,
):
    storage_class = HppCsiStorageClass(
        name=storage_class_name,
        client=admin_client,
    )
    storage_class.deploy()


class HPPWithStoragePool(HostPathProvisioner):
    def __init__(self, name, backend_storage_class_name, volume_size, client, teardown=False):
        super().__init__(name=name, teardown=teardown, client=client)
        self.backend_storage_class_name = backend_storage_class_name
        self.volume_size = volume_size

    def to_dict(self):
        super().to_dict()
        self.res.update({
            "spec": {
                "imagePullPolicy": "IfNotPresent",
                "storagePools": [
                    {
                        "name": HppCsiStorageClass.StoragePool.HOSTPATH_CSI_BASIC,
                        "path": f"/var/{HppCsiStorageClass.StoragePool.HOSTPATH_CSI_BASIC}",
                    },
                    {
                        "name": HppCsiStorageClass.StoragePool.HOSTPATH_CSI_PVC_BLOCK,
                        "pvcTemplate": {
                            "volumeMode": "Block",
                            "storageClassName": self.backend_storage_class_name,
                            "accessModes": ["ReadWriteOnce"],
                            "resources": {
                                "requests": {"storage": self.volume_size},
                            },
                        },
                        "path": f"/var/{HppCsiStorageClass.StoragePool.HOSTPATH_CSI_PVC_BLOCK}",
                    },
                ],
                "workload": {
                    "nodeSelector": {"kubernetes.io/os": "linux"},
                },
            }
        })


def wait_for_hpp_pool_pods_to_be_running(admin_client, schedulable_nodes):
    LOGGER.info(f"Wait for {HPP_POOL} pods to be Running")
    for hpp_pool_pods in wait_for_hpp_pods(client=admin_client, pod_prefix=HPP_POOL):
        if len(hpp_pool_pods) == len(schedulable_nodes):
            for pod in hpp_pool_pods:
                pod.wait_for_status(status=pod.Status.RUNNING, timeout=TIMEOUT_2MIN)
            break


def verify_hpp_pool_pvcs_are_bound(schedulable_nodes, hco_namespace):
    LOGGER.info(f"Wait for {HPP_POOL} PVCs to be Bound")
    pvcs = utilities.infra.get_resources_by_name_prefix(
        prefix=HPP_POOL,
        namespace=hco_namespace.name,
        api_resource_name=PersistentVolumeClaim,
        client=hco_namespace.client,
    )
    num_of_pvcs = len(pvcs)
    num_of_schedulable_nodes = len(schedulable_nodes)
    assert num_of_pvcs == num_of_schedulable_nodes, (
        f"There are {num_of_pvcs} {HPP_POOL} PVCs, but expected to be {num_of_schedulable_nodes}."
        f"Existing PVC: {[pvc.name for pvc in pvcs]}"
    )
    for pvc in pvcs:
        pvc.wait_for_status(status=pvc.Status.BOUND, timeout=TIMEOUT_5MIN)


def wait_for_hpp_pods(client, pod_prefix):
    return TimeoutSampler(
        wait_timeout=TIMEOUT_2MIN,
        sleep=3,
        func=utilities.infra.get_pod_by_name_prefix,
        client=client,
        namespace=py_config["hco_namespace"],
        pod_prefix=f"{pod_prefix}-",
        get_all=True,
    )


def verify_hpp_pool_health(admin_client, schedulable_nodes, hco_namespace):
    wait_for_hpp_pool_pods_to_be_running(admin_client=admin_client, schedulable_nodes=schedulable_nodes)
    # Check there are as many 'hpp-pool-' PVCs as schedulable_nodes, and they are Bound
    verify_hpp_pool_pvcs_are_bound(schedulable_nodes=schedulable_nodes, hco_namespace=hco_namespace)


def wait_for_cdi_worker_pod(pod_name, storage_ns_name, admin_client):
    try:
        for sample in TimeoutSampler(
            wait_timeout=TIMEOUT_30SEC,
            sleep=TIMEOUT_1SEC,
            func=lambda: list(
                Pod.get(
                    namespace=storage_ns_name,
                    label_selector=CDI_LABEL,
                    client=admin_client,
                )
            ),
        ):
            if sample:
                pods = [pod for pod in sample if pod_name in pod.name]
                if pods:
                    return pods[0]
    except TimeoutExpiredError:
        LOGGER.error(f"Pod: {pod_name} with label: {CDI_LABEL} not found in namespace: {storage_ns_name}")
        raise


def get_storage_class_with_specified_volume_mode(
    volume_mode: str, sc_names: list[str], client: DynamicClient
) -> str | None:
    sc_with_volume_mode = f"Storage class with volume mode '{volume_mode}'"
    for storage_class_name in sc_names:
        for claim_property_set in StorageProfile(name=storage_class_name, client=client).instance.status[
            "claimPropertySets"
        ]:
            if claim_property_set["volumeMode"] == volume_mode:
                LOGGER.info(f"{sc_with_volume_mode}: '{storage_class_name}'")
                return storage_class_name
    LOGGER.error(f"No {sc_with_volume_mode} among {sc_names}")
    return None


@contextmanager
def create_vm_from_dv(
    dv,
    client: DynamicClient,
    vm_name="cirros-vm",
    image=None,
    start=True,
    os_flavor=Images.Cirros.OS_FLAVOR,
    node_selector=None,
    cpu_model=None,
    memory_guest=Images.Cirros.DEFAULT_MEMORY_SIZE,
    wait_for_cloud_init=False,
    wait_for_interfaces=False,
):
    with virt_util.VirtualMachineForTests(
        name=vm_name,
        namespace=dv.namespace,
        data_volume=dv,
        image=image,
        node_selector=node_selector,
        cpu_model=cpu_model,
        memory_guest=memory_guest,
        os_flavor=os_flavor,
        client=client,
    ) as vm:
        if start:
            virt_util.running_vm(
                vm=vm,
                wait_for_interfaces=wait_for_interfaces,
                wait_for_cloud_init=wait_for_cloud_init,
            )
        yield vm


@contextmanager
def update_default_sc(default, storage_class):
    is_default = str(default).lower()
    with ResourceEditor(
        patches={
            storage_class: {
                "metadata": {
                    "annotations": {
                        StorageClass.Annotations.IS_DEFAULT_CLASS: is_default,
                        StorageClass.Annotations.IS_DEFAULT_VIRT_CLASS: is_default,
                    },
                    "name": storage_class.name,
                },
            }
        }
    ):
        yield


def verify_dv_and_pvc_does_not_exist(name: str, namespace: str, client: DynamicClient, timeout: int = TIMEOUT_10MIN):
    dv = DataVolume(namespace=namespace, name=name, client=client)
    pvc = PersistentVolumeClaim(namespace=namespace, name=name, client=client)

    samples = TimeoutSampler(wait_timeout=timeout, sleep=TIMEOUT_5SEC, func=lambda: dv.exists or pvc.exists)
    try:
        for sample in samples:
            if not sample:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"The PVC and DV {name} should be deleted\n{pvc.instance.get('status', {})}")
        raise


def wait_for_volume_snapshot_ready_to_use(namespace: str, name: str, client: DynamicClient) -> VolumeSnapshot:
    ready_to_use_status = "readyToUse"
    LOGGER.info(f"Wait for VolumeSnapshot '{name}' in '{namespace}' to be '{ready_to_use_status}'")
    volume_snapshot = VolumeSnapshot(namespace=namespace, name=name, client=client)
    volume_snapshot.wait(timeout=TIMEOUT_10MIN)
    try:
        for sample in TimeoutSampler(
            wait_timeout=TIMEOUT_5MIN,
            sleep=TIMEOUT_5SEC,
            func=lambda: volume_snapshot.instance.get("status", {}).get(ready_to_use_status) is True,
        ):
            if sample:
                LOGGER.info(f"VolumeSnapshot '{name}' in namespace '{namespace}' reached '{ready_to_use_status}'")
                return volume_snapshot
    except TimeoutExpiredError:
        fail_msg = f"failed to reach {ready_to_use_status} status" if volume_snapshot.exists else "failed to create"
        LOGGER.error(f"The volume snapshot {name} {fail_msg}")
        raise


def wait_for_succeeded_dv(namespace: str, dv_name: str, client: DynamicClient):
    dv = DataVolume(namespace=namespace, name=dv_name, client=client)
    try:
        samples = TimeoutSampler(
            wait_timeout=TIMEOUT_2MIN,
            sleep=TIMEOUT_5SEC,
            func=lambda: dv.exists,
        )
        for sample in samples:
            if sample:
                dv.wait_for_dv_success(timeout=TIMEOUT_6MIN)
                return
    except TimeoutExpiredError:
        fail_msg = f"failed to import successfully\n {dv.instance}" if dv.exists else "does not exist"
        LOGGER.error(f"The DV {dv_name} {fail_msg}")
        raise


def get_data_sources_managed_by_data_import_cron(client: DynamicClient, namespace: str) -> list[DataSource]:
    return list(
        DataSource.get(
            client=client,
            namespace=namespace,
            label_selector=RESOURCE_MANAGED_BY_DATA_IMPORT_CRON_LABEL,
        )
    )


def verify_boot_sources_reimported(
    admin_client: DynamicClient,
    namespace: str,
    consecutive_checks_count: int = 6,
    exclude_data_source_names: Collection[str] | None = None,
) -> bool:
    """Verify DataImportCron-managed DataSources reach Ready=True.

    Checks DataSources sequentially each with its own timeout. Stops on the first
    DataSource that does not become ready.

    Args:
        admin_client: Cluster admin client.
        namespace: Namespace containing the DataImportCron-managed DataSources.
        consecutive_checks_count: Consecutive Ready=True polls required for stability.
        exclude_data_source_names: DataSources whose name is in this collection
            are skipped (e.g. custom DIC templates without valid sources).
            When None, all DIC-managed DataSources are verified.

    Returns:
        True if all non-excluded DIC-managed DataSources reached Ready=True, otherwise False
    """
    try:
        for data_source in get_data_sources_managed_by_data_import_cron(client=admin_client, namespace=namespace):
            if exclude_data_source_names is not None and data_source.name in exclude_data_source_names:
                LOGGER.info(f"Skipping DataSource {data_source.name}: excluded from verification")
                continue
            LOGGER.info(f"Waiting for DataSource {data_source.name} consistent ready status")
            utilities.infra.wait_for_consistent_resource_conditions(
                dynamic_client=admin_client,
                expected_conditions={DataSource.Condition.READY: DataSource.Condition.Status.TRUE},
                resource_kind=DataSource,
                namespace=namespace,
                total_timeout=TIMEOUT_10MIN,
                consecutive_checks_count=consecutive_checks_count,
                resource_name=data_source.name,
            )
        return True
    except TimeoutExpiredError as exception:
        LOGGER.error(
            f"Boot source DataSource did not reach Ready=True within {TIMEOUT_10MIN}s. "
            f"namespace={namespace!r}, data_source={data_source.name!r}, timeout_error={exception!r}"
        )
        return False


@contextmanager
def remove_default_storage_classes(cluster_storage_classes):
    sc_resources = []
    for sc in cluster_storage_classes:
        sc_annotations = sc.instance.metadata.get("annotations", {})
        if (
            sc_annotations.get(StorageClass.Annotations.IS_DEFAULT_VIRT_CLASS) == "true"
            or sc_annotations.get(StorageClass.Annotations.IS_DEFAULT_CLASS) == "true"
        ):
            sc_resources.append(
                ResourceEditor(
                    patches={
                        sc: {
                            "metadata": {
                                "annotations": {
                                    StorageClass.Annotations.IS_DEFAULT_CLASS: "false",
                                    StorageClass.Annotations.IS_DEFAULT_VIRT_CLASS: "false",
                                },
                                "name": sc.name,
                            }
                        }
                    }
                )
            )
    for editor in sc_resources:
        editor.update(backup_resources=True)
    try:
        yield
    finally:
        for editor in sc_resources:
            editor.restore()


@contextmanager
def vm_snapshot(vm, name):
    vm.stop(wait=True)
    with VirtualMachineSnapshot(
        name=name,
        namespace=vm.namespace,
        vm_name=vm.name,
        client=vm.client,
    ) as snapshot:
        snapshot.wait_snapshot_done()
        virt_util.running_vm(vm=vm, wait_for_interfaces=False)
        yield snapshot


@cachetools.func.ttl_cache(ttl=TIMEOUT_60MIN)
@retry(wait_timeout=TIMEOUT_1MIN, sleep=TIMEOUT_10SEC)
def validate_file_exists_in_url(url):
    response = requests.head(url, headers=utilities.artifactory.get_artifactory_header(), verify=False, timeout=10)
    if response.status_code != 200:
        raise UrlNotFoundError(url_request=response)

    return True


def persist_storage_class_default(default: bool, storage_class: StorageClass) -> None:
    """
    Update the default storage class to be persistent.

    Args:
        default (bool): Whether the storage class should be the default storage class.
        storage_class (StorageClass): The storage class to update.
    """
    is_default = str(default).lower()
    editor = ResourceEditor(
        patches={
            storage_class: {
                "metadata": {
                    "annotations": {
                        StorageClass.Annotations.IS_DEFAULT_CLASS: is_default,
                        StorageClass.Annotations.IS_DEFAULT_VIRT_CLASS: is_default,
                    },
                    "name": storage_class.name,
                },
            }
        }
    )
    # Apply the changes to be persistent without backup for restoration
    editor.update(backup_resources=False)


def get_dv_size_from_datasource(data_source: DataSource) -> str | int | None:
    """
    Returns the DataVolume size from a DataSource's underlying instance.

    Args:
        data_source: DataSource whose underlying instance size or restore size to read.

    Returns:
        The storage request value (str or int) from spec.resources.requests.storage if present;
        otherwise the restore size from status.restoreSize; None if neither exists.
    """
    source_dict = data_source.source.instance.to_dict()
    source_spec_dict = source_dict["spec"]
    dv_size = source_spec_dict.get("resources", {}).get("requests", {}).get("storage") or source_dict.get(
        "status", {}
    ).get("restoreSize")
    return dv_size


def verify_file_in_windows_vm(
    windows_vm: virt_util.VirtualMachineForTests, file_name_with_path: str, file_content: str
) -> None:
    """
    Verify that a file on a Windows VM contains the expected content.

    Args:
        windows_vm: The Windows VM to check.
        file_name_with_path: Full path to the file on the Windows guest (e.g., "C:/test.txt").
        file_content: Expected file content.

    Raises:
        AssertionError: If file content does not match expected content.
    """
    cmd = shlex.split(f"powershell -NoProfile -Command \"Get-Content -LiteralPath '{file_name_with_path}'\"")
    out = run_ssh_commands(host=windows_vm.ssh_exec, commands=cmd, wait_timeout=TIMEOUT_2MIN, sleep=TIMEOUT_5SEC)[
        0
    ].strip()
    assert out == file_content, f"'{out}' does not equal '{file_content}'"
