"""Cluster binary download fixtures (virtctl, oc)."""

import logging
import os
from typing import TYPE_CHECKING

import pytest

from utilities.constants.components import VIRTCTL_CLI_DOWNLOADS
from utilities.infra import download_file_from_cluster
from utilities.pytest_utils import exit_pytest_execution

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

LOGGER = logging.getLogger(__name__)


def _download_binary_or_exit(
    binary_name: str,
    console_spec_links_name: str,
    dest_dir: os.PathLike[str],
    admin_client: "DynamicClient",
) -> str:
    """Download a session binary, aborting the session when it cannot be provisioned.

    The fixtures are session-scoped: letting a download failure propagate errors
    every dependent test and triggers a must-gather per test.
    """
    try:
        return download_file_from_cluster(
            get_console_spec_links_name=console_spec_links_name, dest_dir=dest_dir, admin_client=admin_client
        )
    except Exception as error:
        exit_pytest_execution(
            admin_client=admin_client,
            log_message=(
                f"Failed to download {binary_name} from the cluster; aborting the session instead of "
                f"erroring every dependent test: {error}"
            ),
            return_code=100,
        )


@pytest.fixture(scope="session")
def bin_directory(tmpdir_factory):
    return tmpdir_factory.mktemp("bin")


@pytest.fixture(scope="session")
def os_path_environment():
    return os.environ["PATH"]


@pytest.fixture(scope="session")
def virtctl_binary(installing_cnv, bin_directory, admin_client):
    if installing_cnv:
        return
    installed_virtctl = os.environ.get("CNV_TESTS_VIRTCTL_BIN")
    if installed_virtctl:
        LOGGER.warning(f"Using previously installed: {installed_virtctl}")
        return
    return _download_binary_or_exit(
        binary_name="virtctl",
        console_spec_links_name=VIRTCTL_CLI_DOWNLOADS,
        dest_dir=bin_directory,
        admin_client=admin_client,
    )


@pytest.fixture(scope="session")
def oc_binary(bin_directory, admin_client):
    installed_oc = os.environ.get("CNV_TESTS_OC_BIN")
    if installed_oc:
        LOGGER.warning(f"Using previously installed: {installed_oc}")
        return
    return _download_binary_or_exit(
        binary_name="oc",
        console_spec_links_name="oc-cli-downloads",
        dest_dir=bin_directory,
        admin_client=admin_client,
    )


@pytest.fixture(scope="session")
def bin_directory_to_os_path(os_path_environment, bin_directory, virtctl_binary, oc_binary):
    LOGGER.info(f"Adding {bin_directory} to $PATH")
    os.environ["PATH"] = f"{bin_directory}:{os_path_environment}"
