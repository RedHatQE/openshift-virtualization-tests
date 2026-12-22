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
from pytest_testconfig import py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler, retry

from tests.infrastructure.golden_images.constants import (
    DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION,
    DATA_SOURCE_READY_FOR_CONSUMPTION_MESSAGE,
)
from utilities.constants import Images
from utilities.constants.images import DEFAULT_FEDORA_REGISTRY_URL
from utilities.constants.storage import BIND_IMMEDIATE_ANNOTATION, REGISTRY_STR, WILDCARD_CRON_EXPRESSION
from utilities.constants.timeouts import TIMEOUT_2MIN, TIMEOUT_5MIN, TIMEOUT_5SEC, TIMEOUT_10MIN, TIMEOUT_30SEC
from utilities.exceptions import ResourceValueError
from utilities.ssp import get_data_import_crons, matrix_auto_boot_data_import_cron_prefixes, wait_for_condition_message_value
from utilities.storage import DATA_IMPORT_CRON_SUFFIX, RESOURCE_MANAGED_BY_DATA_IMPORT_CRON_LABEL, construct_datavolume_source_dict

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient
    from ocp_resources.data_source import DataSource
    from ocp_resources.namespace import Namespace

LOGGER = logging.getLogger(__name__)


def generate_data_import_cron_dict(name, source_url=None, managed_data_source_name=None):
    return {"metadata": {"name": name, "annotations": {"cdi.kubevirt.io/storage.bind.immediate.requested": "true"}}, "spec": {"retentionPolicy": "None", "managedDataSource": managed_data_source_name or "custom-data-source", "schedule": WILDCARD_CRON_EXPRESSION, "template": {"spec": {"source": {"registry": {"url": source_url or DEFAULT_FEDORA_REGISTRY_URL, "pullMethod": "node"}}, "storage": {"resources": {"requests": {"storage": "10Gi"}}}}}}}


def wait_for_data_import_cron_imported_digest(data_import_cron: DataImportCron) -> None:
    def imported_digest():
        cron = data_import_cron.instance
        conditions = getattr(getattr(cron, "status", None), "conditions", None) or []
        if not any(c["type"] == DataImportCron.Condition.UP_TO_DATE and c["status"] == DataImportCron.Condition.Status.TRUE for c in conditions):
            return False
        annotations = getattr(cron.metadata, "annotations", None) or {}
        image_ref = annotations.get(DATA_IMPORT_CRON_IMAGE_STREAM_DOCKER_REF_ANNOTATION)
        return bool(image_ref and re.search(r"@sha256:[0-9a-f]{64}$", image_ref))
    for sample in TimeoutSampler(wait_timeout=TIMEOUT_5MIN, sleep=TIMEOUT_5SEC, func=imported_digest):
        if sample:
            return


def wait_for_existing_auto_update_data_import_crons(admin_client: DynamicClient, namespace: Namespace) -> None:
    def missing(client, ns, prefixes):
        existing = {re.sub(DATA_IMPORT_CRON_SUFFIX, "", d.name) for d in get_data_import_crons(admin_client=client, namespace=ns)}
        return list(set(prefixes) - existing)
    for sample in TimeoutSampler(wait_timeout=TIMEOUT_2MIN, sleep=TIMEOUT_5SEC, func=missing, client=admin_client, ns=namespace, prefixes=matrix_auto_boot_data_import_cron_prefixes()):
        if not sample:
            return


def wait_for_created_volume_from_data_import_cron(custom_data_source: DataSource) -> None:
    for sample in TimeoutSampler(wait_timeout=TIMEOUT_5MIN, sleep=TIMEOUT_5SEC, func=lambda: custom_data_source.source.exists):
        if sample:
            return


def get_all_dic_volume_names(client: DynamicClient, namespace: str) -> list[str]:
    def names(cls):
        return [v.name for v in cls.get(client=client, namespace=namespace, label_selector=RESOURCE_MANAGED_BY_DATA_IMPORT_CRON_LABEL) if v.exists]
    return names(PersistentVolumeClaim) + names(VolumeSnapshot)
