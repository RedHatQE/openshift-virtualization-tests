import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from kubernetes.dynamic.exceptions import NotFoundError, ResourceNotFoundError
from ocp_resources.data_import_cron import DataImportCron
from ocp_resources.data_source import DataSource
from ocp_resources.datavolume import DataVolume
from ocp_resources.image_stream import ImageStream
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.template import Template
from ocp_resources.volume_snapshot import VolumeSnapshot

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.namespace import Namespace

from pytest_testconfig import py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler, retry

from tests.infrastructure.golden_images.constants import (
    DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION,
    DATA_IMPORT_CRON_UP_TO_DATE_CONDITION,
    DATA_SOURCE_READY_FOR_CONSUMPTION_MESSAGE,
)
from utilities.constants import Images
from utilities.constants.images import DEFAULT_FEDORA_REGISTRY_URL
from utilities.constants.storage import BIND_IMMEDIATE_ANNOTATION, REGISTRY_STR, WILDCARD_CRON_EXPRESSION
from utilities.constants.timeouts import (
    TIMEOUT_2MIN,
    TIMEOUT_5MIN,
    TIMEOUT_5SEC,
    TIMEOUT_10MIN,
    TIMEOUT_30SEC,
)
from utilities.exceptions import ResourceValueError
from utilities.ssp import (
    get_data_import_crons,
    matrix_auto_boot_data_import_cron_prefixes,
    wait_for_condition_message_value,
)
from utilities.storage import (
    DATA_IMPORT_CRON_SUFFIX,
    RESOURCE_MANAGED_BY_DATA_IMPORT_CRON_LABEL,
    construct_datavolume_source_dict,
)

LOGGER = logging.getLogger(__name__)


def generate_data_import_cron_dict(
    name,
    source_url=None,
    managed_data_source_name=None,
):
    return {
        "metadata": {
            "name": name,
            "annotations": {"cdi.kubevirt.io/storage.bind.immediate.requested": "true"},
        },
        "spec": {
            "retentionPolicy": "None",
            "managedDataSource": managed_data_source_name or "custom-data-source",
            "schedule": WILDCARD_CRON_EXPRESSION,
            "template": {
                "spec": {
                    "source": {
                        "registry": {
                            "url": source_url or DEFAULT_FEDORA_REGISTRY_URL,
                            "pullMethod": "node",
                        }
                    },
                    "storage": {"resources": {"requests": {"storage": "10Gi"}}},
                }
            },
        },
    }


def template_labels(os, architecture=None):
    return Template.generate_template_labels(
        os=os,
        workload=Template.Workload.SERVER,
        flavor=Template.Flavor.SMALL,
        architecture=architecture,
    )


def get_all_dic_volume_names(client: DynamicClient, namespace: str) -> list[str]:
    """
    Retrieve all DataImportCron-managed volume names from a namespace.

    The function fetches both PersistentVolumeClaims and VolumeSnapshots that are
    managed by DataImportCron (identified by the appropriate label selector) and
    returns their names.

    Args:
        client (DynamicClient): Dynamic client for resource queries.
        namespace (str): The namespace to search for volumes.

    Returns:
        list[str]: Combined list of PVC and VolumeSnapshot names managed by DataImportCron.
    """

    def _fetch_volume_names(resource_cls: type[PersistentVolumeClaim | VolumeSnapshot]) -> list[str]:
        return [
            volume.name
            for volume in resource_cls.get(
                client=client,
                namespace=namespace,
                label_selector=RESOURCE_MANAGED_BY_DATA_IMPORT_CRON_LABEL,
            )
            if volume.exists
        ]

    return _fetch_volume_names(PersistentVolumeClaim) + _fetch_volume_names(VolumeSnapshot)


def get_image_stream_current_digest(client: DynamicClient, namespace: Namespace, name: str) -> str | None:
    """
    Get the current image digest of an image stream's first imported tag.

    The golden image streams define a single spec tag, so the first status tag
    is the relevant one.

    Args:
        client: Client for resource queries.
        namespace: Namespace of the image stream.
        name: Image stream name.

    Returns:
        The digest (e.g., "sha256:...") of the most recently imported image, or None
        if the image stream exists but has not imported any image yet.

    Raises:
        ResourceNotFoundError: If the image stream does not exist, or its imported
            tag has no digest.
    """
    image_stream = ImageStream(client=client, name=name, namespace=namespace.name)
    try:
        status_tags = image_stream.instance.status.tags
    except NotFoundError as error:
        raise ResourceNotFoundError(f"ImageStream {namespace.name}/{name} does not exist") from error
    try:
        tag_items = status_tags[0].items if status_tags else []
        if not tag_items:
            return None
        return tag_items[0].image
    except AttributeError as error:
        raise ResourceNotFoundError(f"ImageStream {namespace.name}/{name} imported tag has no digest") from error


def get_data_import_cron_imported_image_digest(data_import_cron: DataImportCron) -> str | None:
    """
    Get the image digest a DataImportCron last resolved from its image stream.

    Args:
        data_import_cron: The DataImportCron to read the annotation from.

    Returns:
        The digest (e.g., "sha256:...") recorded by CDI for the last import, or None if
        CDI has not resolved the image stream yet.
    """
    image_ref = data_import_cron.instance.metadata.annotations.get(DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION)
    _, separator, digest = (image_ref or "").rpartition("@")
    return digest if separator else None


def get_data_import_cron_up_to_date(data_import_cron: DataImportCron) -> bool:
    """
    Check whether a DataImportCron's latest import is up to date.

    CDI sets the UpToDate condition to True only after the import matching the
    current desired digest completed successfully, so it serves as the import
    completion signal (the desired-digest annotation alone is set before the
    import starts and stays set if the import fails).

    Args:
        data_import_cron: The DataImportCron to check.

    Returns:
        True if the UpToDate condition is set to True, False otherwise, including
        when the conditions are not populated yet.
    """
    # status.conditions are conditionally populated before the first import
    try:
        conditions = data_import_cron.instance.status.conditions
    except AttributeError:
        return False
    for condition in conditions:
        if condition["type"] == DATA_IMPORT_CRON_UP_TO_DATE_CONDITION:
            return condition["status"] == "True"
    return False


def wait_for_data_import_cron_tracks_image_stream(
    admin_client: DynamicClient, namespace: Namespace, data_import_cron: DataImportCron
) -> None:
    """
    Wait until a DataImportCron delivers the current image of its image stream.

    Polls until the digest recorded by the DataImportCron matches the current digest
    of the image stream it imports from, and the DataImportCron's UpToDate condition
    confirms the import of that digest completed successfully. CDI updates the managed
    DataSource to the completed import in the same reconcile pass that sets UpToDate,
    so a completed wait also means the DataSource serves the current image.

    Args:
        admin_client: Admin client for resource queries.
        namespace: Namespace holding the image stream.
        data_import_cron: The DataImportCron to verify.

    Raises:
        TimeoutExpiredError: If the DataImportCron does not deliver the image stream's
            current image within the timeout.
    """
    image_stream_name = data_import_cron.instance.spec.template.spec.source.registry.imageStream

    def _data_import_cron_tracks_image_stream() -> bool:
        return get_image_stream_current_digest(
            client=admin_client,
            namespace=namespace,
            name=image_stream_name,
        ) == get_data_import_cron_imported_image_digest(
            data_import_cron=data_import_cron
        ) and get_data_import_cron_up_to_date(data_import_cron=data_import_cron)

    try:
        for sample in TimeoutSampler(
            wait_timeout=TIMEOUT_10MIN,
            sleep=TIMEOUT_5SEC,
            func=_data_import_cron_tracks_image_stream,
        ):
            if sample:
                return
    except TimeoutExpiredError:
        LOGGER.error(
            f"DataImportCron {data_import_cron.name} does not deliver the current image "
            f"of image stream {image_stream_name}"
        )
        raise


def wait_for_existing_auto_update_data_import_crons(admin_client: DynamicClient, namespace: Namespace) -> None:
    """
    Wait for all expected auto-update DataImportCrons to be created in the namespace.

    The function polls for the presence of DataImportCrons matching the expected
    auto-boot prefixes and returns when all are found or raises TimeoutExpiredError
    if any are missing after the timeout period.

    Args:
        admin_client (DynamicClient): Admin client for resource queries.
        namespace (Namespace): The namespace to check for DataImportCrons.

    Raises:
        TimeoutExpiredError: If not all expected DataImportCrons are created within 2 minutes.
    """

    def _get_missing_data_import_crons(
        _client: DynamicClient, _namespace: Namespace, _auto_boot_data_import_cron_prefixes: list[str]
    ) -> list[str]:
        data_import_crons = get_data_import_crons(admin_client=_client, namespace=_namespace)

        extract_existing_dic_prefixes = {re.sub(DATA_IMPORT_CRON_SUFFIX, "", dic.name) for dic in data_import_crons}

        return list(set(_auto_boot_data_import_cron_prefixes) - extract_existing_dic_prefixes)

    sample = None
    auto_boot_data_import_cron_prefixes = matrix_auto_boot_data_import_cron_prefixes()
    try:
        for sample in TimeoutSampler(
            wait_timeout=TIMEOUT_2MIN,
            sleep=TIMEOUT_5SEC,
            func=_get_missing_data_import_crons,
            _client=admin_client,
            _namespace=namespace,
            _auto_boot_data_import_cron_prefixes=auto_boot_data_import_cron_prefixes,
        ):
            if not sample:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"Some dataImportCron resources are missing: {sample}")
        raise


def wait_for_created_volume_from_data_import_cron(custom_data_source: DataSource) -> None:
    """
    Wait for a DataImportCron to create a volume referenced by a DataSource.

    The function polls the DataSource's source reference and waits until it exists,
    indicating that the DataImportCron has successfully created the backing volume.

    Args:
        custom_data_source (DataSource): The DataSource resource to monitor for volume creation.

    Raises:
        TimeoutExpiredError: If the volume is not created within 5 minutes.
    """
    try:
        for sample in TimeoutSampler(
            wait_timeout=TIMEOUT_5MIN,
            sleep=TIMEOUT_5SEC,
            func=lambda: custom_data_source.source.exists,
        ):
            if sample:
                return
    except TimeoutExpiredError:
        LOGGER.error(
            f"Volume was not created under {custom_data_source.namespace} namespace, "
            f"DataSource conditions: {custom_data_source.instance.get('status', {}).get('conditions')}"
        )
        raise


@contextmanager
def fedora_dv_for_data_source(name: str, data_source: DataSource, client: DynamicClient) -> Generator[DataVolume]:
    """
    Creates a registry-sourced DataVolume using the default Fedora image, waits for the DV to
    succeed, then waits for the DataSource to report it is ready for consumption.

    Args:
        name (str): Name for the DataVolume to create.
        data_source (DataSource): The DataSource whose namespace the DV is created in.
            The DataSource is also monitored for readiness after the DV succeeds.
        client (DynamicClient): Client used to create the DataVolume.

    Yields:
        DataVolume: The created and ready DataVolume resource.
    """
    with DataVolume(
        client=client,
        name=name,
        namespace=data_source.namespace,
        source_dict=construct_datavolume_source_dict(source=REGISTRY_STR, url=DEFAULT_FEDORA_REGISTRY_URL),
        size=Images.Fedora.DEFAULT_DV_SIZE,
        storage_class=py_config["default_storage_class"],
        annotations=BIND_IMMEDIATE_ANNOTATION,
        api_name="storage",
    ) as dv:
        dv.wait_for_dv_success()
        wait_for_condition_message_value(
            resource=data_source,
            expected_message=DATA_SOURCE_READY_FOR_CONSUMPTION_MESSAGE,
        )
        yield dv


def wait_for_data_source_unchanged_referenced_volume(data_source: DataSource, volume_name: str) -> None:
    """
    Assert that a DataSource's referenced volume does not change within a short observation window.

    Polls the DataSource and raises ResourceValueError immediately if the
    source name diverges from ``volume_name``. A TimeoutExpiredError (meaning no change was
    observed) is treated as success and suppressed.

    Args:
        data_source (DataSource): The DataSource resource to observe.
        volume_name (str): The volume name that must remain as the DataSource's source reference.

    Raises:
        ResourceValueError: If the DataSource's source reference changes to a different volume
            before the observation window expires.
    """
    try:
        for sample in TimeoutSampler(
            wait_timeout=TIMEOUT_30SEC,
            sleep=TIMEOUT_5SEC,
            func=lambda: data_source.source.name != volume_name,
        ):
            if sample:
                raise ResourceValueError(
                    f"DataSource {data_source.name} volume reference was updated, "
                    f"expected {volume_name}, "
                    f"spec: {data_source.instance.spec}"
                )
    except TimeoutExpiredError:
        return


@retry(wait_timeout=TIMEOUT_10MIN, sleep=TIMEOUT_5SEC)
def wait_for_data_source_updated_referenced_volume(
    data_source: DataSource,
    match_volume_name: bool,
    volume_name: str,
) -> bool:
    """Wait for DataSource volume reference to update within a 10-minute window.

    This function polls the DataSource resource to verify its volume reference
    updates as expected, either by checking for an exact match or verifying
    that reconciliation occurred (any change from previous value).

    Args:
        data_source: The DataSource resource to monitor.
        match_volume_name: If True, wait for volume reference to match volume_name exactly.
            If False, wait for volume reference to change from volume_name (the previous value).
        volume_name: When match_volume_name=True, the expected volume name.
            When match_volume_name=False, the previous volume name that should change.

    Returns:
        bool: True when the selected volume-reference condition is met.
            False when the selected volume-reference condition is not met.
            The `retry` decorator uses this value to stop polling.

    Raises:
        TimeoutExpiredError: If the expected condition is not met within 10 minutes.
    """

    if match_volume_name:
        return data_source.source.name == volume_name
    else:
        return data_source.source.name != volume_name
