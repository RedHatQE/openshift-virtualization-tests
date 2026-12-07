import json
import logging
from pathlib import Path

import pytest
from ocp_resources.data_source import DataSource
from ocp_resources.resource import ResourceEditor
from ocp_resources.storage_class import StorageClass

from utilities.constants.images import OS_FLAVOR_FEDORA

LOGGER = logging.getLogger(__name__)


@pytest.fixture()
def updated_default_storage_class_scope_function(
    admin_client,
    storage_class_matrix__function__,
    removed_default_storage_classes,
):
    sc_name = [*storage_class_matrix__function__][0]
    sc = StorageClass(client=admin_client, name=sc_name)
    with ResourceEditor(
        patches={
            sc: {
                "metadata": {
                    "annotations": {StorageClass.Annotations.IS_DEFAULT_VIRT_CLASS: "true"},
                    "name": sc_name,
                }
            }
        }
    ):
        yield sc


@pytest.fixture(scope="module")
def latest_fedora_release_version() -> str:
    """Return the latest Fedora major version maintained by Renovate."""
    release_metadata_path = Path(__file__).with_name("fedora_release.json")
    with release_metadata_path.open(encoding="utf-8") as release_metadata_file:
        latest_fedora_version = json.load(release_metadata_file)["latest_major_version"]
    LOGGER.info(f"Latest Fedora release: {latest_fedora_version}")
    return latest_fedora_version


@pytest.fixture(scope="module")
def fedora_data_source(unprivileged_client, golden_images_namespace):
    return DataSource(
        client=unprivileged_client, name=OS_FLAVOR_FEDORA, namespace=golden_images_namespace.name, ensure_exists=True
    )
