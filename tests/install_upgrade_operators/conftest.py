import importlib
import logging
import pkgutil
import re

import pytest
from kubernetes.dynamic.exceptions import ResourceNotFoundError
from ocp_resources.cdi import CDI
from ocp_resources.deployment import Deployment
from ocp_resources.kubevirt import KubeVirt
from ocp_resources.network_addons_config import NetworkAddonsConfig
from ocp_resources.storage_class import StorageClass
from pytest_testconfig import py_config

from tests.install_upgrade_operators.constants import (
    ENABLE_MULTI_ARCH_BOOT_IMAGE_IMPORT,
    EXPECTED_KUBEVIRT_HARDCODED_FEATUREGATES,
    FG_ENABLED,
    HCO_DEFAULT_FEATUREGATES,
    KUBEVIRT_FEATUREGATE_VARIANTS,
    RESOURCE_NAME_STR,
    RESOURCE_NAMESPACE_STR,
    RESOURCE_TYPE_STR,
    S390X_SPECIFIC_KUBEVIRT_FEATUREGATES,
)
from tests.install_upgrade_operators.relationship_labels.constants import PART_OF_LABEL_KEY
from tests.install_upgrade_operators.utils import (
    get_network_addon_config,
    get_resource_by_name,
    get_resource_from_related_object,
)
from utilities.constants import HCO_PART_OF_LABEL_VALUE, HOSTPATH_PROVISIONER_CSI, HPP_POOL, MULTIARCH
from utilities.hco import ResourceEditorValidateHCOReconcile, get_hco_version
from utilities.infra import (
    get_daemonset_by_name,
    get_deployment_by_name,
    get_pod_by_name_prefix,
    wait_for_version_explorer_response,
)
from utilities.jira import is_jira_open
from utilities.operator import (
    disable_default_sources_in_operatorhub,
    get_machine_config_pools_conditions,
)
from utilities.pytest_utils import exit_pytest_execution
from utilities.storage import get_hyperconverged_cdi
from utilities.virt import get_hyperconverged_kubevirt

LOGGER = logging.getLogger(__name__)


@pytest.fixture(scope="session")
def discovered_cnv_deployments(admin_client, hco_namespace):
    """Discover CNV deployments in the HCO namespace.

    Returns:
        tuple[Deployment, ...]: Deployments matching the HCO part-of label.
    """
    return tuple(
        Deployment.get(
            client=admin_client,
            namespace=hco_namespace.name,
            label_selector=f"{PART_OF_LABEL_KEY}={HCO_PART_OF_LABEL_VALUE}",
        )
    )


@pytest.fixture(scope="session")
def iib_build_info(cnv_source, cnv_image_url, admin_client):
    """Queries Version Explorer for IIB build info.

    Returns:
        Build info dict for osbs/fbc sources, empty dict for other sources.
    """
    if cnv_source in ("osbs", "fbc"):
        iib_format_match = re.search(r"/iib:(\d+)$", cnv_image_url)
        assert iib_format_match, f"Cannot extract IIB number from: {cnv_image_url} (expected format: .../iib:<number>)"
        iib_number = iib_format_match.group(1)

        if build_info := wait_for_version_explorer_response(
            api_end_point="GetBuildByIIB",
            query_string=f"iib_number={iib_number}",
        ):
            return build_info
        exit_pytest_execution(
            admin_client=admin_client,
            log_message=f"Version Explorer returned empty response for IIB {iib_number}.",
        )
    return {}


@pytest.fixture()
def cnv_deployment_by_name(admin_client, hco_namespace, hpp_cr_installed, cnv_deployment_matrix__function__):
    deployment_name = cnv_deployment_matrix__function__
    if deployment_name == HPP_POOL:
        if not hpp_cr_installed:
            pytest.xfail(f"{deployment_name} deployment shouldn't be present on the cluster if HPP CR is not installed")
        hpp_pool_deployments = list(
            Deployment.get(
                client=admin_client,
                namespace=hco_namespace.name,
                label_selector=f"{StorageClass.Provisioner.HOSTPATH_CSI}/storagePool=hpp-csi-pvc-block-hpp",
            )
        )
        assert hpp_pool_deployments, "HPP pool deployment not found on this cluster"
        return hpp_pool_deployments[0]

    return get_deployment_by_name(
        namespace_name=hco_namespace.name,
        deployment_name=deployment_name,
        admin_client=admin_client,
    )


@pytest.fixture()
def cnv_daemonset_by_name(
    admin_client,
    hco_namespace,
    hpp_cr_installed,
    cnv_daemonset_matrix__function__,
):
    daemonset_name = cnv_daemonset_matrix__function__
    if daemonset_name == HOSTPATH_PROVISIONER_CSI and not hpp_cr_installed:
        pytest.xfail(f"{daemonset_name} daemonset shouldn't be present on the cluster if HPP CR is not installed")
    return get_daemonset_by_name(
        admin_client=admin_client,
        namespace_name=hco_namespace.name,
        daemonset_name=daemonset_name,
    )


@pytest.fixture()
def cnv_pods_by_type(
    admin_client,
    hco_namespace,
    hpp_cr_installed,
    cnv_pod_matrix__function__,
):
    pod_prefix = cnv_pod_matrix__function__
    if pod_prefix.startswith((HOSTPATH_PROVISIONER_CSI, HPP_POOL)) and not hpp_cr_installed:
        pytest.xfail(f"{pod_prefix} pods shouldn't be present on the cluster if HPP CR is not installed")
    pod_list = get_pod_by_name_prefix(
        client=admin_client,
        namespace=hco_namespace.name,
        pod_prefix=pod_prefix,
        get_all=True,
    )
    return pod_list


@pytest.fixture(scope="session")
def ocp_resources_submodule_list():
    """
    Gets the list of submodules in ocp_resources. This list is needed to make get and patch call to the right resource
    """
    path = importlib.util.find_spec("ocp_resources").submodule_search_locations
    return [module.name for module in pkgutil.iter_modules(path)]


@pytest.fixture(scope="session")
def cnv_registry_source(cnv_source):
    return py_config["cnv_registry_sources"][cnv_source]


@pytest.fixture()
def kubevirt_resource(admin_client, hco_namespace):
    return get_hyperconverged_kubevirt(admin_client=admin_client, hco_namespace=hco_namespace)


@pytest.fixture()
def cdi_resource_scope_function(admin_client):
    return get_hyperconverged_cdi(admin_client=admin_client)


@pytest.fixture()
def cnao_resource(admin_client):
    return get_network_addon_config(admin_client=admin_client)


@pytest.fixture()
def cnao_spec(cnao_resource):
    return cnao_resource.instance.to_dict()["spec"]


@pytest.fixture()
def updated_hco_cr(request, hyperconverged_resource_scope_function, admin_client, hco_namespace):
    """
    This fixture updates HCO CR with values specified via request.param
    """
    with ResourceEditorValidateHCOReconcile(
        patches={hyperconverged_resource_scope_function: request.param["patch"]},
        list_resource_reconcile=request.param.get("list_resource_reconcile", [NetworkAddonsConfig, CDI, KubeVirt]),
        wait_for_reconcile_post_update=True,
    ):
        yield


@pytest.fixture()
def updated_kubevirt_cr(request, kubevirt_resource, admin_client, hco_namespace):
    """
    Attempts to update kubevirt CR
    """
    with ResourceEditorValidateHCOReconcile(
        patches={kubevirt_resource: request.param["patch"]},
        list_resource_reconcile=[KubeVirt],
        wait_for_reconcile_post_update=True,
    ):
        yield


@pytest.fixture()
def ssp_cr_spec(ssp_resource_scope_function):
    return ssp_resource_scope_function.instance.to_dict()["spec"]


@pytest.fixture(scope="module")
def hco_spec_scope_module(hyperconverged_resource_scope_module):
    return hyperconverged_resource_scope_module.instance.to_dict()["spec"]


@pytest.fixture(scope="class")
def hco_version_scope_class(admin_client, hco_namespace):
    return get_hco_version(client=admin_client, hco_ns_name=hco_namespace.name)


@pytest.fixture()
def disabled_default_sources_in_operatorhub(admin_client, installing_cnv):
    if installing_cnv:
        yield
    else:
        with disable_default_sources_in_operatorhub(admin_client=admin_client):
            yield


@pytest.fixture(scope="session")
def cnv_image_url(pytestconfig):
    return pytestconfig.option.cnv_image


@pytest.fixture(scope="module")
def machine_config_pools_conditions_scope_module(machine_config_pools):
    return get_machine_config_pools_conditions(machine_config_pools=machine_config_pools)


@pytest.fixture()
def ocp_resource_by_name(admin_client, ocp_resources_submodule_list, related_object_from_hco_status):
    return get_resource_from_related_object(
        related_obj=related_object_from_hco_status,
        ocp_resources_submodule_list=ocp_resources_submodule_list,
        admin_client=admin_client,
    )


@pytest.fixture()
def related_object_from_hco_status(
    hco_status_related_objects,
    cnv_related_object_matrix__function__,
):
    LOGGER.info(cnv_related_object_matrix__function__)
    kind_name = list(cnv_related_object_matrix__function__.values())[0]
    related_object_name = list(cnv_related_object_matrix__function__.keys())[0]

    LOGGER.info(f"Looking for related object {related_object_name}, kind {kind_name}")
    for obj in hco_status_related_objects:
        if obj.name == related_object_name and obj.kind == kind_name:
            return obj
    raise ResourceNotFoundError(
        f"Related object {related_object_name}, kind {kind_name} not found in "
        f"hco.status.relatedObjects: {hco_status_related_objects}"
    )


@pytest.fixture()
def updated_resource(
    request,
    admin_client,
):
    cr_kind = request.param.get(RESOURCE_TYPE_STR)
    cr = get_resource_by_name(
        resource_kind=cr_kind,
        name=request.param.get(RESOURCE_NAME_STR),
        admin_client=admin_client,
        namespace=request.param.get(RESOURCE_NAMESPACE_STR),
    )
    with ResourceEditorValidateHCOReconcile(
        patches={cr: request.param["patch"]},
        action="replace",
        list_resource_reconcile=request.param.get("list_resource_reconcile", [cr_kind]),
        wait_for_reconcile_post_update=True,
    ):
        yield cr


@pytest.fixture(scope="session")
def jira_88737_open():
    return is_jira_open(jira_id="CNV-88737")


@pytest.fixture(scope="session")
def passt_enabled_in_hco_and_jira_92995_open(hyperconverged_resource_scope_session):
    annotations = hyperconverged_resource_scope_session.instance.metadata.annotations or {}
    hco_annotated = annotations.get("hco.kubevirt.io/deployPasstNetworkBinding") == "true"
    return hco_annotated and is_jira_open(jira_id="CNV-92995")


@pytest.fixture(scope="session")
def kubevirt_active_featuregates(admin_client, hco_namespace):
    """Return the current KubeVirt featureGates before any test modification.

    Needed because CNV 4.22 z-streams differ in which hardcoded featuregates
    HCO propagates to KubeVirt (see KUBEVIRT_FEATUREGATE_VARIANTS in constants).

    Returns:
        set[str]: Current featureGates from the KubeVirt CR, or empty set if unset.
    """
    kv = get_hyperconverged_kubevirt(admin_client=admin_client, hco_namespace=hco_namespace)
    fgs = kv.instance.spec.configuration.developerConfiguration.featureGates
    return set(fgs) if fgs else set()


@pytest.fixture()
def expected_value(request, is_s390x_cluster, kubevirt_active_featuregates):
    expected = request.param.copy()
    if request.param == EXPECTED_KUBEVIRT_HARDCODED_FEATUREGATES:
        if is_s390x_cluster:
            expected |= S390X_SPECIFIC_KUBEVIRT_FEATUREGATES
        # Different CNV 4.22 z-streams have different hardcoded featuregates.
        if "DeclarativeHotplugVolumes" in kubevirt_active_featuregates:
            expected = (expected - {"HotplugVolumes"}) | {"DeclarativeHotplugVolumes"}
        expected |= (KUBEVIRT_FEATUREGATE_VARIANTS - {"DeclarativeHotplugVolumes"}) & kubevirt_active_featuregates
    elif request.param == HCO_DEFAULT_FEATUREGATES:
        if py_config["cluster_type"] == MULTIARCH:
            expected[ENABLE_MULTI_ARCH_BOOT_IMAGE_IMPORT] = FG_ENABLED
    return expected
