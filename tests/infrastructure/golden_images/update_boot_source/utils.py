import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from ocp_resources.data_import_cron import DataImportCron
from ocp_resources.datavolume import DataVolume
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.template import Template
from ocp_resources.volume_snapshot import VolumeSnapshot

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.data_source import DataSource
    from ocp_resources.namespace import Namespace

from pytest_testconfig import py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler, retry
from utilities.constants.images import DEFAULT_FEDORA_REGISTRY_URL
from utilities.constants.storage import BIND_IMMEDIATE_ANNOTATION, REGISTRY_STR, WILDCARD_CRON_EXPRESSION
from utilities.constants.timeouts import (
    TIMEOUT_2MIN,
    TIMEOUT_5MIN,
    TIMEOUT_5SEC,
    TIMEOUT_10MIN,
    TIMEOUT_30SEC,
)

from tests.infrastructure.golden_images.constants import (
    DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION,
    DATA_SOURCE_READY_FOR_CONSUMPTION_MESSAGE,
)
from utilities.constants import Images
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


def generate_data_import_cron_dict(name, source_url=None, managed_data_source_name=None):
    return {
        "metadata": {"name": name, "annotations": {"cdi.kubevirt.io/storage.bind.immediate.requested": "true"}},
        "spec": {
            "retentionPolicy": "None",
            "managedDataSource": managed_data_source_name or "custom-data-source",
            "schedule": WILDCARD_CRON_EXPRESSION,
            "template": {
                "spec": {
                    "source": {"registry": {"url": source_url or DEFAULT_FEDORA_REGISTRY_URL, "pullMethod": "node"}},
                    "storage": {"resources": {"requests": {"storage": "10Gi"}}},
                }
            },
        },
    }


def template_labels(os):
    return Template.generate_template_labels(
        os=os,
        workload=Template.Workload.SERVER,
        flavor=Template.Flavor.SMALL,
    )


def get_all_dic_volume_names(client: DynamicClient, namespace: str) -> list[str]:
    def _fetch_volume_names(resource_cls: type[PersistentVolumeClaim] | type[VolumeSnapshot]) -> list[str]:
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


def wait_for_data_import_cron_imported_digest(data_import_cron: DataImportCron) -> None:
    """Wait until a DataImportCron is up to date and records a SHA-256 image digest."""

    def _imported_digest() -> bool:
        cron_instance = data_import_cron.instance
        if cron_instance.status is None:
            return False
        conditions = cron_instance.status.conditions
        if conditions is None:
            return False
        if not any(
            condition["type"] == DataImportCron.Condition.UP_TO_DATE
            and condition["status"] == DataImportCron.Condition.Status.TRUE
            for condition in conditions
        ):
            return False
        annotations = cron_instance.metadata.annotations
        if annotations is None:
            return False
        image_ref = annotations.get(DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION)
        return image_ref is not None and bool(re.search(pattern=r"@sha256:[0-9a-f]{64}$", string=image_ref))

    for sample in TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_5SEC,
        func=_imported_digest,
    ):
        if sample:
            return


def wait_for_existing_auto_update_data_import_crons(admin_client: DynamicClient, namespace: Namespace) -> None:
    def _get_missing_data_import_crons(
        _client: DynamicClient,
        _namespace: Namespace,
        _auto_boot_data_import_cron_prefixes: list[str],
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
    try:
        for sample in TimeoutSampler(
            wait_timeout=TIMEOUT_30SEC,
            sleep=TIMEOUT_5SEC,
            func=lambda: data_source.source.name != volume_name,
        ):
            if sample:
                raise ResourceValueError(
                    f"DataSource {data_source.name} volume reference was updated, "
                    f"expected {volume_name}, spec: {data_source.instance.spec}"
                )
    except TimeoutExpiredError:
        return


@retry(wait_timeout=TIMEOUT_10MIN, sleep=TIMEOUT_5SEC)
def wait_for_data_source_updated_referenced_volume(
    data_source: DataSource,
    match_volume_name: bool,
    volume_name: str,
) -> bool:
    if match_volume_name:
        return data_source.source.name == volume_name
    return data_source.source.name != volume_name
