import logging

import pytest
from ocp_resources.data_import_cron import DataImportCron
from pytest_testconfig import py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from tests.infrastructure.golden_images.constants import CUSTOM_DATA_SOURCE_NAME
from tests.infrastructure.golden_images.update_boot_source.utils import (
    wait_for_data_import_cron_imported_digest,
    wait_for_existing_auto_update_data_import_crons,
)
from utilities.constants.architecture import MULTIARCH
from utilities.constants.images import OS_FLAVOR_RHEL

LOGGER = logging.getLogger(__name__)
pytestmark = [pytest.mark.post_upgrade, pytest.mark.arm64]


def test_rhel_image_imported_digest(golden_images_data_import_crons_scope_class, subtests):
    """Verify each RHEL golden image DataImportCron records its imported digest."""
    arch_suffix = f"-{py_config['cpu_arch']}"
    rhel_dics = [
        dic for dic in golden_images_data_import_crons_scope_class
        if OS_FLAVOR_RHEL in dic.name.lower()
        and (py_config.get("cluster_type") != MULTIARCH or dic.instance.spec.managedDataSource.endswith(arch_suffix))
    ]
    assert rhel_dics, "No RHEL DataImportCrons found in the golden images namespace"
    for rhel_dic in rhel_dics:
        with subtests.test(rhel_dic_name=rhel_dic.name):
            wait_for_data_import_cron_imported_digest(data_import_cron=rhel_dic)


class TestDataImportCronValidation:
    @pytest.mark.s390x
    def test_opt_in_data_import_cron_creation(self, admin_client, golden_images_namespace):
        wait_for_existing_auto_update_data_import_crons(admin_client=admin_client, namespace=golden_images_namespace)

    @pytest.mark.s390x
    def test_data_import_cron_blocked_update(self, admin_client, golden_images_data_import_crons_scope_function):
        first = golden_images_data_import_crons_scope_function[0]
        with pytest.raises(Exception):
            first.update({"spec": {"managedDataSource": CUSTOM_DATA_SOURCE_NAME}})
