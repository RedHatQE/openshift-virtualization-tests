"""
Upload tests
"""

import logging
import time
from random import shuffle

import pytest
from ocp_resources.datavolume import DataVolume
from ocp_resources.route import Route
from ocp_resources.upload_token_request import UploadTokenRequest

from tests.os_params import RHEL_LATEST
from tests.storage.cdi_upload.constants import HTTP_OK, HTTP_UNAUTHORIZED
from tests.storage.cdi_upload.utils import upload_images_to_multiple_dvs, wait_for_upload_response_code
from tests.storage.stop_status_utils import dv_stop_status_restart_threshold
from utilities.constants import Images
from utilities.constants.components import CDI_UPLOADPROXY
from utilities.constants.timeouts import TIMEOUT_3MIN

LOGGER = logging.getLogger(__name__)
# Fixed count to ensure consistent test behavior and reliability
CONCURRENT_UPLOAD_DVS_COUNT = 10


@pytest.mark.polarion("CNV-2318")
@pytest.mark.s390x
def test_cdi_uploadproxy_route_owner_references(admin_client, hco_namespace):
    route = Route(name=CDI_UPLOADPROXY, namespace=hco_namespace.name, client=admin_client)
    assert route.instance
    assert route.instance["metadata"]["ownerReferences"][0]["name"] == "cdi-deployment"
    assert route.instance["metadata"]["ownerReferences"][0]["kind"] == "Deployment"


@pytest.mark.parametrize(
    "data_volume_multi_storage_scope_function",
    [
        pytest.param(
            {
                "dv_name": "cnv-2018",
                "source": "upload",
                "dv_size": Images.Alpine.DEFAULT_DV_SIZE,
                "wait": False,
            },
            marks=(pytest.mark.polarion("CNV-2018")),
        ),
    ],
    indirect=True,
)
@pytest.mark.sno
@pytest.mark.polarion("CNV-2018")
@pytest.mark.s390x
def test_successful_upload_token_validity(
    admin_client,
    unprivileged_client,
    namespace,
    data_volume_multi_storage_scope_function,
    alpine_image_path,
):
    dv = data_volume_multi_storage_scope_function
    dv.wait_for_status(status=DataVolume.Status.UPLOAD_READY, timeout=TIMEOUT_3MIN)
    with UploadTokenRequest(
        client=unprivileged_client,
        name=dv.name,
        namespace=namespace.name,
        pvc_name=dv.pvc.name,
    ) as utr:
        token = utr.create().status.token
        wait_for_upload_response_code(
            token=shuffle(list(token)), data="test", response_code=HTTP_UNAUTHORIZED, client=admin_client
        )
    with UploadTokenRequest(
        client=unprivileged_client,
        name=dv.name,
        namespace=namespace.name,
        pvc_name=dv.pvc.name,
    ) as utr:
        token = utr.create().status.token
        wait_for_upload_response_code(token=token, data=alpine_image_path, response_code=HTTP_OK, client=admin_client)
        dv.wait_for_dv_success(stop_status_func=dv_stop_status_restart_threshold, dv=dv)


@pytest.mark.parametrize(
    "data_volume_multi_storage_scope_function",
    [
        pytest.param(
            {
                "dv_name": "cnv-2011",
                "source": "upload",
                "dv_size": "3Gi",
                "wait": False,
            },
            marks=(pytest.mark.polarion("CNV-2011")),
        ),
    ],
    indirect=True,
)
@pytest.mark.sno
@pytest.mark.polarion("CNV-2011")
@pytest.mark.s390x
def test_successful_upload_token_expiry(
    admin_client, unprivileged_client, namespace, data_volume_multi_storage_scope_function
):
    dv = data_volume_multi_storage_scope_function
    dv.wait_for_status(status=DataVolume.Status.UPLOAD_READY, timeout=TIMEOUT_3MIN)
    with UploadTokenRequest(
        client=unprivileged_client,
        name=dv.name,
        namespace=namespace.name,
        pvc_name=dv.pvc.name,
    ) as utr:
        token = utr.create().status.token
        LOGGER.info("Wait until token expires ...")
        time.sleep(310)
        wait_for_upload_response_code(token=token, data="test", response_code=HTTP_UNAUTHORIZED, client=admin_client)


@pytest.mark.sno
@pytest.mark.s390x
@pytest.mark.polarion("CNV-2015")
def test_successful_concurrent_uploads(
    admin_client,
    alpine_image_path,
    namespace,
    storage_class_matrix__module__,
):
    """Test concurrent uploads to multiple DataVolumes.

    Preconditions:
        - Storage class supporting dynamic provisioning

    Steps:
        1. Create 10 DataVolumes with "upload" source
        2. Wait for UPLOAD_READY status on all DataVolumes
        3. Upload images to all DataVolumes sequentially, CDI processes them concurrently

    Expected:
        - All uploads complete successfully with HTTP 200
    """

    upload_images_to_multiple_dvs(
        client=admin_client,
        namespace_name=namespace.name,
        storage_class=[*storage_class_matrix__module__][0],
        num_dvs=CONCURRENT_UPLOAD_DVS_COUNT,
        upload_file_path=alpine_image_path,
    )


@pytest.mark.sno
@pytest.mark.parametrize(
    "download_specified_image, data_volume_multi_storage_scope_function",
    [
        pytest.param(
            {
                "image_path": RHEL_LATEST.get("image_path"),
                "image_file": RHEL_LATEST.get("image_name"),
            },
            {
                "dv_name": "cnv-4511",
                "source": "upload",
                "dv_size": "3Gi",
                "wait": True,
            },
            marks=(pytest.mark.polarion("CNV-4511")),
        ),
    ],
    indirect=True,
)
@pytest.mark.s390x
def test_print_response_body_on_error_upload(
    admin_client,
    unprivileged_client,
    namespace,
    download_specified_image,
    data_volume_multi_storage_scope_function,
):
    """
    Check that CDI now reports validation failures as part of the body response
    in case for instance the disk image virtual size > PVC size > disk size
    """
    dv = data_volume_multi_storage_scope_function
    with UploadTokenRequest(
        client=unprivileged_client,
        name=dv.name,
        namespace=dv.namespace,
        pvc_name=dv.pvc.name,
    ) as utr:
        token = utr.create().status.token
        LOGGER.debug("Start upload an image asynchronously ...")

        # Upload should fail with an error
        wait_for_upload_response_code(
            token=token,
            data=download_specified_image,
            response_code=400,
            client=admin_client,
            asynchronous=True,
        )
