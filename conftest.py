"""
Pytest conftest file for CNV tests
"""

import bdb
import datetime
import logging
import os
import os.path
import pathlib
import re
import shlex
import shutil
import traceback
from typing import Any

import pytest
import shortuuid
from _pytest.nodes import Collector, Node
from _pytest.reports import CollectReport, TestReport
from _pytest.runner import CallInfo
from kubernetes.dynamic.exceptions import ConflictError
from ocp_resources.network_config_openshift_io import Network
from packaging.version import Version
from pyhelper_utils.shell import run_command
from pytest import Item
from pytest_testconfig import config as py_config

import utilities.cluster

# TODO: Remove this import when utilities modules are refactored...
import utilities.infra  # noqa
from libs.storage.config import StorageClassConfig
from utilities.bitwarden import get_cnv_tests_secret_by_name
from utilities.constants.architecture import AMD_64
from utilities.constants.namespaces import NamespacesNames
from utilities.constants.pytest import QUARANTINED, SETUP_ERROR
from utilities.constants.timeouts import TIMEOUT_5MIN
from utilities.data_collector import collect_default_cnv_must_gather_with_vm_gather, get_data_collector_dir, get_scope_identifier, set_data_collector_directory, set_data_collector_values
from utilities.database import Database
from utilities.debug import remote_debugger_enabled, remote_post_mortem
from utilities.exceptions import MissingEnvironmentVariableError, StorageSanityError
from utilities.junit_ai_utils import enrich_junit_xml, setup_ai_analysis
from utilities.logger import setup_logging
from utilities.pytest_utils import (
    INI_MARKER_COUNT_KEY,
    _inject_failure_junit,
    assert_incremental_classes_fully_collected,
    attach_datadog_junit_markers,
    config_default_storage_class,
    deploy_run_in_progress_config_map,
    deploy_run_in_progress_namespace,
    filter_deprecated_api_tests,
    filter_hpp_tests,
    filter_multiarch_tests,
    filter_ocs_tests,
    filter_post_test_alerts_tests,
    filter_sno_only_tests,
    filter_upgrade_tests,
    get_artifactory_server_url,
    get_base_matrix_name,
    get_cnv_version_explorer_url,
    get_matrix_params,
    get_tests_cluster_markers,
    mark_nmstate_dependent_tests,
    patch_paramiko_for_fips,
    reorder_early_fixtures,
    run_in_progress_config_map,
    separator,
    skip_if_pytest_flags_exists,
    stop_if_run_in_progress,
    update_cpu_arch_related_config,
    update_latest_os_config,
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
        py_config["storage_class_matrix"] = StorageClassConfig(name=conformance_storage_class).construct_storage_class_matrix(storage_config=config.getoption("conformance_storage_class_config"))
        py_config["default_storage_class"] = conformance_storage_class


def pytest_collection_finish(session):
    assert_incremental_classes_fully_collected(items=session.items)
    validate_collected_tests_arch_params(session=session)
    if session.config.getoption("--collect-tests-markers"):
        get_tests_cluster_markers(items=session.items, filepath=session.config.getoption("--tests-markers-file"))
        pytest.exit(reason="Run with --collect-tests-markers. no tests are executed", returncode=0)
    attach_datadog_junit_markers(config=session.config, items=session.items)
