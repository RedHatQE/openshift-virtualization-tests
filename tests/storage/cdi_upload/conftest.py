"""
CDI Import
"""

import logging
import uuid

import pytest
from ocp_resources.datavolume import DataVolume
from ocp_resources.user_defined_network import Layer2UserDefinedNetwork
from timeout_sampler import TimeoutSampler

from libs.net.ip import random_ipv4_address
from libs.net.udn import create_udn_namespace
from tests.storage.cdi_upload.utils import download_image_to_file
from utilities.constants import Images
from utilities.constants.timeouts import TIMEOUT_1MIN, TIMEOUT_2MIN
from utilities.storage import (
    check_upload_virtctl_result,
    create_dv,
    get_downloaded_artifact,
    virtctl_upload_dv,
)

LOGGER = logging.getLogger(__name__)
DEFAULT_DV_SIZE = Images.Cdi.DEFAULT_DV_SIZE
LOCAL_PATH = f"/tmp/{Images.Cdi.QCOW2_IMG}"


@pytest.fixture(scope="module")
def alpine_image_path(tmp_path_factory, internal_http_route):
    """Download the Alpine QCOW2 image from the internal HTTP server to a local temp file.

    Retries the full HTTP GET and file write as one unit until it succeeds or the
    timeout expires, so transient 503s while the Route backend registers are handled
    automatically.

    Args:
        tmp_path_factory: Pytest factory for temporary directories, supports module scope.
        internal_http_route: OpenShift Route exposing the in-cluster HTTP image server.

    Yields:
        str: Absolute path to the downloaded QCOW2 file on the execution server.
    """
    local_name = str(tmp_path_factory.mktemp("cdi_upload") / Images.Alpine.QCOW2_IMG_VERSIONED)
    url = f"http://{internal_http_route.host}/{Images.Alpine.QCOW2_IMG_VERSIONED}"
    for sample in TimeoutSampler(
        wait_timeout=TIMEOUT_1MIN,
        sleep=1,
        func=download_image_to_file,
        url=url,
        dest=local_name,
    ):
        if sample:
            break
    yield local_name


@pytest.fixture()
def download_specified_image(request, tmpdir_factory):
    local_path = tmpdir_factory.mktemp("cdi_upload").join(request.param.get("image_file"))
    get_downloaded_artifact(remote_name=request.param.get("image_path"), local_name=local_path)
    return local_path


@pytest.fixture()
def uploaded_dv_with_immediate_binding(
    request,
    namespace,
    storage_class_name_immediate_binding_scope_module,
    tmpdir,
    unprivileged_client,
):
    image_file = request.param.get("image_file")
    dv_name = image_file.split(".")[0].replace("_", "-").lower()
    local_path = f"{tmpdir}/{image_file}"
    get_downloaded_artifact(remote_name=request.param.get("remote_name"), local_name=local_path)
    with virtctl_upload_dv(
        client=namespace.client,
        namespace=namespace.name,
        name=dv_name,
        size=request.param.get("dv_size"),
        storage_class=storage_class_name_immediate_binding_scope_module,
        image_path=local_path,
        insecure=True,
    ) as res:
        check_upload_virtctl_result(result=res)
        dv = DataVolume(namespace=namespace.name, name=dv_name, client=unprivileged_client)
        dv.wait_for_dv_success(timeout=TIMEOUT_1MIN)
        assert dv.pvc.bound(), f"PVC status is {dv.pvc.status}"
        yield dv
        dv.delete(wait=True)


@pytest.fixture(scope="class")
def uploaded_dv_scope_class(unprivileged_client, namespace, storage_class_name_scope_class):
    dv_name = f"upload-existing-dv-{str(uuid.uuid4())[:8]}"
    get_downloaded_artifact(
        remote_name=f"{Images.Cdi.DIR}/{Images.Cdi.QCOW2_IMG}",
        local_name=LOCAL_PATH,
    )
    with create_dv(
        source="upload",
        dv_name=dv_name,
        namespace=namespace.name,
        size=DEFAULT_DV_SIZE,
        storage_class=storage_class_name_scope_class,
        client=unprivileged_client,
    ) as dv:
        dv.wait_for_status(status=DataVolume.Status.UPLOAD_READY, timeout=TIMEOUT_2MIN)
        with virtctl_upload_dv(
            client=namespace.client,
            namespace=namespace.name,
            name=dv.name,
            size=DEFAULT_DV_SIZE,
            image_path=LOCAL_PATH,
            insecure=True,
            storage_class=storage_class_name_scope_class,
            no_create=True,
        ) as upload_result:
            check_upload_virtctl_result(result=upload_result)
            yield dv


@pytest.fixture(scope="module")
def udn_namespace_for_dv_upload(admin_client):
    yield from create_udn_namespace(name="test-cdi-upload-udn-ns", client=admin_client)


@pytest.fixture(scope="module")
def primary_udn_for_upload(admin_client, udn_namespace_for_dv_upload):
    with Layer2UserDefinedNetwork(
        name="layer2-udn-upload",
        namespace=udn_namespace_for_dv_upload.name,
        role="Primary",
        subnets=[str(random_ipv4_address(net_seed=0, host_address=0))],
        ipam={"lifecycle": "Persistent"},
        client=admin_client,
    ) as udn:
        udn.wait_for_condition(
            condition="NetworkAllocationSucceeded",
            status=udn.Condition.Status.TRUE,
        )
        yield udn
