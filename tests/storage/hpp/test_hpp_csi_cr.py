"""
Test suite to verify the Hostpath Provisioner CSI Custom Resource permutations
"""

import io
import logging
import os
from collections.abc import Generator

import pytest
import yaml
from kubernetes.dynamic import DynamicClient
from ocp_resources.hostpath_provisioner import HostPathProvisioner
from ocp_resources.namespace import Namespace
from ocp_resources.node import Node
from ocp_resources.storage_class import StorageClass
from timeout_sampler import TimeoutExpiredError

from tests.storage.hpp.utils import (
    check_disk_count_in_vm_and_image_location,
    cirros_dv_on_hpp,
    clean_up_hpp_pool_resources,
    is_hpp_cr_with_pvc_template,
    verify_hpp_cr_deleted_successfully,
    verify_hpp_cr_installed_successfully,
    wait_for_terminating_hpp_pool_pvcs_deleted,
)
from utilities.storage import HppCsiStorageClass, create_vm_from_dv

LOGGER = logging.getLogger(__name__)

SC_NAME = HppCsiStorageClass.Name
SC_POOL = HppCsiStorageClass.StoragePool

STORAGE_CLASS_TO_STORAGE_POOL_MAPPING = {
    SC_NAME.HOSTPATH_CSI_BASIC: SC_POOL.HOSTPATH_CSI_BASIC,
    SC_NAME.HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS: SC_POOL.HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS,
    SC_NAME.HOSTPATH_CSI_PVC_TEMPLATE_OCS_BLOCK: SC_POOL.HOSTPATH_CSI_PVC_TEMPLATE_OCS_BLOCK,
}

pytestmark = [
    pytest.mark.hpp,
]


@pytest.fixture(scope="module")
def deteled_hostpath_provisioner_cr(
    admin_client: DynamicClient,
    hco_namespace: Namespace,
    schedulable_nodes: list[Node],
    hostpath_provisioner_scope_module: HostPathProvisioner,
) -> Generator[bool]:
    """
    Delete the pre-existing HPP CR before the module tests and restore it when they finish.

    Yields:
        bool: True when a CR was deleted and it used pvcTemplate storage pools, False otherwise.
    """
    if not hostpath_provisioner_scope_module.exists:
        yield False
        return

    yaml_object = io.StringIO(yaml.dump(hostpath_provisioner_scope_module.instance.to_dict()))
    is_cr_with_pvc_template = is_hpp_cr_with_pvc_template(hpp_custom_resource=hostpath_provisioner_scope_module)
    is_setup_completed = False
    # Restore the original HPP CR even if setup fails after the deletion, otherwise the
    # cluster is left without a hostpath provisioner for all subsequent tests.
    try:
        LOGGER.warning(f"Custom Resource {HostPathProvisioner.Name.HOSTPATH_PROVISIONER} already exists, deleting it")
        hostpath_provisioner_scope_module.clean_up()
        if hostpath_provisioner_scope_module.exists:
            raise TimeoutExpiredError(
                f"Setup: failed to delete the original {HostPathProvisioner.Name.HOSTPATH_PROVISIONER} "
                "Custom Resource before the tests, it still exists"
            )
        is_setup_completed = True
        yield is_cr_with_pvc_template
    finally:
        recreated_hpp_cr = HostPathProvisioner(name=HostPathProvisioner.Name.HOSTPATH_PROVISIONER, client=admin_client)
        if recreated_hpp_cr.exists:
            restore_error = (
                f"Restore: a {HostPathProvisioner.Name.HOSTPATH_PROVISIONER} Custom Resource still exists, "
                "cannot recreate the original HPP Custom Resource"
            )
            if is_setup_completed:
                # A CR left behind by the tests must not silently replace the original one.
                raise TimeoutExpiredError(restore_error)
            # Setup already failed and its exception is propagating; log instead of raising
            # so the root cause is not masked.
            LOGGER.error(restore_error)
        else:
            wait_for_terminating_hpp_pool_pvcs_deleted(hco_namespace=hco_namespace)
            LOGGER.info(f"Recreating the original {HostPathProvisioner.Name.HOSTPATH_PROVISIONER} Custom Resource")
            recreated_hpp_cr.yaml_file = yaml_object
            recreated_hpp_cr.deploy()
            # Confirm the restoration brought the original hostpath provisioner back.
            verify_hpp_cr_installed_successfully(
                hco_namespace=hco_namespace,
                schedulable_nodes=schedulable_nodes,
                admin_client=admin_client,
                hpp_custom_resource=recreated_hpp_cr,
            )


@pytest.fixture(scope="module")
def verified_deleted_hostpath_provisioner_cr(
    deteled_hostpath_provisioner_cr: bool,
    admin_client: DynamicClient,
    hco_namespace: Namespace,
    schedulable_nodes: list[Node],
) -> Generator[None]:
    """Verify the deleted HPP CR's workloads are gone and its pool PVCs remain Bound."""
    verify_hpp_cr_deleted_successfully(
        hco_namespace=hco_namespace,
        schedulable_nodes=schedulable_nodes,
        admin_client=admin_client,
        is_hpp_cr_with_pvc_template=deteled_hostpath_provisioner_cr,
    )
    yield


@pytest.fixture(scope="module")
def cleaned_up_original_hpp_cr(
    verified_deleted_hostpath_provisioner_cr: None,
    deteled_hostpath_provisioner_cr: bool,
    admin_client: DynamicClient,
    hco_namespace: Namespace,
) -> Generator[None]:
    """Delete the HPP pool PVCs and PVs left behind by the original CR, if it used pvcTemplate storage pools."""
    if deteled_hostpath_provisioner_cr:
        clean_up_hpp_pool_resources(admin_client=admin_client, hco_namespace=hco_namespace)
    yield


@pytest.fixture()
def hpp_csi_cr_pool_resources_cleanup(
    admin_client: DynamicClient, hco_namespace: Namespace
) -> Generator[dict[str, bool]]:
    """
    Delete the HPP pool PVCs and PVs left behind after the function-scoped HPP CR is deleted.

    hpp_csi_custom_resource requests this fixture, so this teardown runs after that fixture
    deletes the CR and verifies the deletion, including when the verification fails. Cleanup is
    skipped while the CR or its pool pods are still present, so storage still in use is not deleted.

    Yields:
        dict: shared state where hpp_csi_custom_resource records whether its CR uses pvcTemplate
            storage pools; cleanup runs only in that case.
    """
    hpp_cr_state = {"is_cr_with_pvc_template": False}
    yield hpp_cr_state
    if hpp_cr_state["is_cr_with_pvc_template"]:
        clean_up_hpp_pool_resources(admin_client=admin_client, hco_namespace=hco_namespace)


@pytest.fixture()
def hpp_csi_custom_resource(
    request,
    admin_client,
    schedulable_nodes,
    hco_namespace,
    cleaned_up_original_hpp_cr,
    hpp_csi_cr_pool_resources_cleanup,
):
    """
    Creates HPP CSI Custom resource from yaml
    """
    file_path = os.path.abspath(f"tests/storage/hpp/manifests/{request.param}")
    assert os.path.exists(file_path)

    with HostPathProvisioner(yaml_file=file_path, client=admin_client) as hpp_csi_cr:
        is_cr_with_pvc_template = is_hpp_cr_with_pvc_template(hpp_custom_resource=hpp_csi_cr)
        hpp_csi_cr_pool_resources_cleanup["is_cr_with_pvc_template"] = is_cr_with_pvc_template
        verify_hpp_cr_installed_successfully(
            hco_namespace=hco_namespace,
            schedulable_nodes=schedulable_nodes,
            admin_client=admin_client,
            hpp_custom_resource=hpp_csi_cr,
        )
        yield hpp_csi_cr

    verify_hpp_cr_deleted_successfully(
        hco_namespace=hco_namespace,
        schedulable_nodes=schedulable_nodes,
        admin_client=admin_client,
        is_hpp_cr_with_pvc_template=is_cr_with_pvc_template,
    )


@pytest.fixture(scope="module")
def deleted_hpp_storage_classes(request, admin_client, cluster_storage_classes):
    deleted_storage_classes_list = []
    for storage_class in request.param:
        storage_class_object = StorageClass(name=storage_class, client=admin_client)
        if storage_class_object.exists:
            yaml_object = io.StringIO(yaml.dump(storage_class_object.instance.to_dict()))
            storage_class_object.clean_up()
            deleted_storage_classes_list.append((storage_class_object, yaml_object))
    yield
    # Recreate HPP Storage class after the test if it was deleted
    for storage_class_object, yaml_object in deleted_storage_classes_list:
        storage_class_object.yaml_file = yaml_object
        storage_class_object.deploy()


@pytest.fixture()
def hpp_csi_storage_classes(request, admin_client, cluster_storage_classes):
    created_storage_classes_dict = {}
    for storage_class in request.param:
        sc = HppCsiStorageClass(
            name=storage_class,
            client=admin_client,
            storage_pool=STORAGE_CLASS_TO_STORAGE_POOL_MAPPING[storage_class],
        )
        sc.deploy()
        if HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC == storage_class:
            created_storage_classes_dict["basic"] = sc
        elif HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS == storage_class:
            created_storage_classes_dict["pvc-ocs-fs"] = sc
        elif HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_BLOCK == storage_class:
            created_storage_classes_dict["pvc-ocs-block"] = sc
    yield created_storage_classes_dict

    for _storage_class in created_storage_classes_dict.values():
        _storage_class.clean_up()


@pytest.fixture()
def cirros_data_volume_on_hpp_basic(request, namespace):
    with cirros_dv_on_hpp(
        dv_name=request.param["dv_name"],
        storage_class=request.param["storage_class"],
        namespace=namespace,
    ) as dv:
        yield dv


@pytest.fixture()
def vm_from_template_with_existing_dv_on_hpp_basic(
    cirros_data_volume_on_hpp_basic,
):
    with create_vm_from_dv(dv=cirros_data_volume_on_hpp_basic, client=cirros_data_volume_on_hpp_basic.client) as vm:
        yield vm


@pytest.fixture()
def cirros_data_volume_on_hpp_pvc(request, namespace):
    with cirros_dv_on_hpp(
        dv_name=request.param["dv_name"],
        storage_class=request.param["storage_class"],
        namespace=namespace,
    ) as dv:
        yield dv


@pytest.fixture()
def vm_from_template_with_existing_dv_on_hpp_pvc(
    cirros_data_volume_on_hpp_pvc,
):
    with create_vm_from_dv(dv=cirros_data_volume_on_hpp_pvc, client=cirros_data_volume_on_hpp_pvc.client) as vm:
        yield vm


@pytest.mark.parametrize(
    "hpp_csi_custom_resource, deleted_hpp_storage_classes, hpp_csi_storage_classes, cirros_data_volume_on_hpp_basic",
    [
        pytest.param(
            "hpp-cr-basic.yaml",
            [HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC],
            [HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC],
            {
                "dv_name": "dv-cnv-7834",
                "storage_class": HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC,
            },
        ),
    ],
    indirect=True,
)
@pytest.mark.s390x
def test_install_and_delete_hpp_csi_cr_basic(
    admin_client,
    hpp_csi_custom_resource,
    deleted_hpp_storage_classes,
    hpp_csi_storage_classes,
    utility_pods_for_hpp_test,
    cirros_data_volume_on_hpp_basic,
    vm_from_template_with_existing_dv_on_hpp_basic,
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-10502 # <skip-jira-utils-check>
    Polarion: CNV-7834
    """
    check_disk_count_in_vm_and_image_location(
        vm=vm_from_template_with_existing_dv_on_hpp_basic,
        dv=cirros_data_volume_on_hpp_basic,
        hpp_csi_storage_class=hpp_csi_storage_classes["basic"],
        admin_client=admin_client,
    )


@pytest.mark.parametrize(
    "hpp_csi_custom_resource, deleted_hpp_storage_classes, hpp_csi_storage_classes, cirros_data_volume_on_hpp_pvc",
    [
        pytest.param(
            "hpp-cr-pvc_template_ocs_fs.yaml",
            [
                HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC,
                HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS,
            ],
            [
                HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC,
                HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS,
            ],
            {
                "dv_name": "dv-cnv-7967-pvc-ocs-fs",
                "storage_class": HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS,
            },
        ),
        pytest.param(
            "hpp-cr-pvc_template_ocs_block.yaml",
            [
                HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC,
                HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_BLOCK,
            ],
            [
                HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC,
                HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_BLOCK,
            ],
            {
                "dv_name": "dv-cnv-8899-pvc-ocs-block",
                "storage_class": HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_BLOCK,
            },
        ),
    ],
    indirect=True,
)
@pytest.mark.s390x
def test_install_and_delete_hpp_csi_cr_with_pvc_template(
    admin_client,
    hpp_csi_custom_resource,
    deleted_hpp_storage_classes,
    hpp_csi_storage_classes,
    utility_pods_for_hpp_test,
    cirros_data_volume_on_hpp_pvc,
    vm_from_template_with_existing_dv_on_hpp_pvc,
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-10502 # <skip-jira-utils-check>
    Polarion: CNV-7967
    Polarion: CNV-8899
    """
    storage_class = hpp_csi_storage_classes.get("pvc-ocs-fs", hpp_csi_storage_classes.get("pvc-ocs-block"))
    check_disk_count_in_vm_and_image_location(
        vm=vm_from_template_with_existing_dv_on_hpp_pvc,
        dv=cirros_data_volume_on_hpp_pvc,
        hpp_csi_storage_class=storage_class,
        admin_client=admin_client,
    )


@pytest.mark.parametrize(
    "hpp_csi_custom_resource, deleted_hpp_storage_classes, hpp_csi_storage_classes, "
    "cirros_data_volume_on_hpp_basic, cirros_data_volume_on_hpp_pvc",
    [
        pytest.param(
            "hpp-cr-basic_and_pvc_template_ocs_fs.yaml",
            [
                HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC,
                HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS,
            ],
            [
                HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC,
                HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS,
            ],
            {
                "dv_name": "dv-cnv-7832-basic",
                "storage_class": HppCsiStorageClass.Name.HOSTPATH_CSI_BASIC,
            },
            {
                "dv_name": "dv-cnv-7832-pvc",
                "storage_class": HppCsiStorageClass.Name.HOSTPATH_CSI_PVC_TEMPLATE_OCS_FS,
            },
        ),
    ],
    indirect=True,
)
@pytest.mark.s390x
def test_install_and_delete_hpp_csi_cr_basic_and_with_pvc_template(
    admin_client,
    hpp_csi_custom_resource,
    deleted_hpp_storage_classes,
    hpp_csi_storage_classes,
    utility_pods_for_hpp_test,
    cirros_data_volume_on_hpp_basic,
    vm_from_template_with_existing_dv_on_hpp_basic,
    cirros_data_volume_on_hpp_pvc,
    vm_from_template_with_existing_dv_on_hpp_pvc,
):
    """
    Jira: https://redhat.atlassian.net/browse/CNV-10502 # <skip-jira-utils-check>
    Polarion: CNV-7832
    """
    check_disk_count_in_vm_and_image_location(
        vm=vm_from_template_with_existing_dv_on_hpp_basic,
        dv=cirros_data_volume_on_hpp_basic,
        hpp_csi_storage_class=hpp_csi_storage_classes["basic"],
        admin_client=admin_client,
    )
    check_disk_count_in_vm_and_image_location(
        vm=vm_from_template_with_existing_dv_on_hpp_pvc,
        dv=cirros_data_volume_on_hpp_pvc,
        hpp_csi_storage_class=hpp_csi_storage_classes["pvc-ocs-fs"],
        admin_client=admin_client,
    )
