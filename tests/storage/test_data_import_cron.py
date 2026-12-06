"""
Automation for DataImportCron
"""

import pytest
from ocp_resources.persistent_volume_claim import PersistentVolumeClaim
from ocp_resources.volume_snapshot import VolumeSnapshot

from tests.storage.utils import assert_first_imported_object_was_deleted


@pytest.mark.s390x
@pytest.mark.usefixtures("data_import_cron_imported_digest")
def test_data_import_cron_garbage_collection(
    admin_client,
    namespace,
    second_object_cleanup,
    rhel8_image_stream,
    data_import_cron_image_stream,
    first_imported_object,
    first_object_name,
    second_imported_object,
    second_object_name,
    storage_with_import_cron_source_snapshot,
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-10844 # <skip-jira-utils-check>
    Polarion: CNV-7602
    """
    assert_first_imported_object_was_deleted(namespace=namespace.name, name=first_object_name, client=admin_client)
    resource_class = VolumeSnapshot if storage_with_import_cron_source_snapshot else PersistentVolumeClaim
    assert resource_class(namespace=namespace.name, name=second_object_name, client=admin_client).exists, (
        f"Second {resource_class.kind} '{second_object_name}' does not exist"
    )
