import pytest
from pytest_testconfig import py_config
from utilities.constants.architecture import MULTIARCH
from utilities.constants.images import OS_FLAVOR_RHEL
from tests.infrastructure.golden_images.update_boot_source.utils import wait_for_data_import_cron_imported_digest


def test_rhel_image_imported_digest(golden_images_data_import_crons_scope_class, subtests):
    cpu_arch = py_config["cpu_arch"]
    arch_suffix = f"-{cpu_arch}"
    rhel_dics = [
        dic for dic in golden_images_data_import_crons_scope_class
        if OS_FLAVOR_RHEL in dic.name.lower()
        and (py_config.get("cluster_type") != MULTIARCH or dic.instance.spec.managedDataSource.endswith(arch_suffix))
    ]
    assert rhel_dics, "No RHEL DataImportCrons found in the golden images namespace"
    for rhel_dic in rhel_dics:
        with subtests.test(rhel_dic_name=rhel_dic.name):
            wait_for_data_import_cron_imported_digest(data_import_cron=rhel_dic)
