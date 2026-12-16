"""
Pytest conftest file for CNV tests
"""

import logging

import pytest
import utilities.cluster
from pytest_testconfig import config as py_config

# TODO: Remove this import when utilities modules are refactored...
import utilities.infra  # noqa
from libs.storage.config import StorageClassConfig
from utilities.pytest_utils import (
    INI_MARKER_COUNT_KEY,
    assert_incremental_classes_fully_collected,
    attach_datadog_junit_markers,
    get_tests_cluster_markers,
    patch_paramiko_for_fips,
    validate_collected_tests_arch_params,
)

pytest_plugins = ["tests.fixtures.pytest_config"]
LOGGER = logging.getLogger(__name__)
BASIC_LOGGER = logging.getLogger("basic")


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    config.stash[INI_MARKER_COUNT_KEY] = len(config.getini(name="markers"))
    config.stash[INI_MARKER_COUNT_KEY] = len(config.getini(name="markers"))
    patch_paramiko_for_fips()
    deprecation_tests_dir_path = "tests/deprecated_api"
    file_or_dir = config.option.file_or_dir
    if file_or_dir and deprecation_tests_dir_path not in file_or_dir and file_or_dir != ["tests"]:
        config.option.file_or_dir.append(deprecation_tests_dir_path)
    if conformance_storage_class := config.getoption("conformance_storage_class"):
        py_config["storage_class_matrix"] = StorageClassConfig(
            name=conformance_storage_class
        ).construct_storage_class_matrix(storage_config=config.getoption("conformance_storage_class_config"))
        py_config["default_storage_class"] = conformance_storage_class


def pytest_collection_finish(session):
    assert_incremental_classes_fully_collected(items=session.items)
    validate_collected_tests_arch_params(session=session)
    if session.config.getoption("--collect-tests-markers"):
        get_tests_cluster_markers(items=session.items, filepath=session.config.getoption("--tests-markers-file"))
        pytest.exit(reason="Run with --collect-tests-markers. no tests are executed", returncode=0)
    attach_datadog_junit_markers(config=session.config, items=session.items)
