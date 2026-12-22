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

from tests.infrastructure.golden_images.constants import (
    DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION,
    DATA_SOURCE_READY_FOR_CONSUMPTION_MESSAGE,
)
from utilities.constants import Images
from utilities.constants.timeouts import TIMEOUT_10MIN
from utilities.constants.images import DEFAULT_FEDORA_REGISTRY_URL
from utilities.constants.storage import BIND_IMMEDIATE_ANNOTATION, REGISTRY_STR, WILDCARD_CRON_EXPRESSION
from utilities.constants.timeouts import TIMEOUT_2MIN, TIMEOUT_5MIN, TIMEOUT_5SEC, TIMEOUT_30SEC
from utilities.exceptions import ResourceValueError
from utilities.ssp import get_data_import_crons, matrix_auto_boot_data_import_cron_prefixes
from utilities.storage import DATA_IMPORT_CRON_SUFFIX, RESOURCE_MANAGED_BY_DATA_IMPORT_CRON_LABEL

LOGGER = logging.getLogger(__name__)


def generate_data_import_cron_dict(name, source_url=None, managed_data_source_name=None):
    return {
        "metadata": {"name": name, "annotations": {BIND_IMMEDIATE_ANNOTATION: "true"}},
        "spec": {
            "retentionPolicy": "None",
            "managedDataSource": managed_data_source_name or "custom-data-source",
            "schedule": WILDCARD_CRON_EXPRESSION,
            "template": {"spec": {"source": {"registry": {"url": source_url or DEFAULT_FEDORA_REGISTRY_URL, "pullMethod": "node"}}, "storage": {"resources": {"requests": {"storage": "10Gi"}}}}},
        },
    }


def template_labels(os):
    return Template.generate_template_labels(os=os, workload=Template.Workload.SERVER, flavor=Template.Flavor.SMALL)


def get_all_dic_volume_names(client: DynamicClient, namespace: str) -> list[str]:
    def _fetch_volume_names(resource_cls: type[PersistentVolumeClaim] | type[VolumeSnapshot]) -> list[str]:
        return [volume.name for volume in resource_cls.get(client=client, namespace=namespace, label_selector=RESOURCE_MANAGED_BY_DATA_IMPORT_CRON_LABEL) if volume.exists]
    return _fetch_volume_names(PersistentVolumeClaim) + _fetch_volume_names(VolumeSnapshot)


def wait_for_data_import_cron_imported_digest(data_import_cron: DataImportCron) -> None:
    def _imported_digest() -> bool:
        cron_instance = data_import_cron.instance
        if cron_instance.status is None or cron_instance.status.conditions is None:
            return False
        if not any(condition["type"] == DataImportCron.Condition.UP_TO_DATE and condition["status"] == DataImportCron.Condition.Status.TRUE for condition in cron_instance.status.conditions):
            return False
        annotations = cron_instance.metadata.annotations
        if annotations is None:
            return False
        image_ref = annotations.get(DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION)
        return image_ref is not None and bool(re.search(pattern=r"@sha256:[0-9a-f]{64}$", string=image_ref))
    for sample in TimeoutSampler(wait_timeout=TIMEOUT_5MIN, sleep=TIMEOUT_5SEC, func=_imported_digest):
        if sample:
            return


def wait_for_existing_auto_update_data_import_crons(admin_client: DynamicClient, namespace: Namespace) -> None:
    def _get_missing_data_import_crons(_client, _namespace, _auto_boot_data_import_cron_prefixes):
        data_import_crons = get_data_import_crons(admin_client=_client, namespace=_namespace)
        existing = {re.sub(DATA_IMPORT_CRON_SUFFIX, "", dic.name) for dic in data_import_crons}
        return list(set(_auto_boot_data_import_cron_prefixes) - existing)
    sample = None
    try:
        for sample in TimeoutSampler(wait_timeout=TIMEOUT_2MIN, sleep=TIMEOUT_5SEC, func=_get_missing_data_import_crons, _client=admin_client, _namespace=namespace, _auto_boot_data_import_cron_prefixes=matrix_auto_boot_data_import_cron_prefixes()):
            if not sample:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"Some dataImportCron resources are missing: {sample}")
        raise


def wait_for_created_volume_from_data_import_cron(custom_data_source: DataSource) -> None:
    try:
        for sample in TimeoutSampler(wait_timeout=TIMEOUT_5MIN, sleep=TIMEOUT_5SEC, func=lambda: custom_data_source.source.exists):
            if sample:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"Volume was not created under {custom_data_source.namespace} namespace, DataSource conditions: {custom_data_source.instance.get('status', {}).get('conditions')}")
        raise
