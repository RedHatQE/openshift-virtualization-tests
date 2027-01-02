import logging

import pytest
from packaging.version import parse
from pytest_testconfig import config as py_config

import utilities.hco
from utilities.constants.components import MANAGED_BY_LABEL_VALUE_OLM, MANAGED_BY_LABEL_VALUE_OLM_V1
from utilities.constants.hco import CNV_NOT_INSTALLED, CNV_OPERATOR_PACKAGE_NAME, HCO_SUBSCRIPTION, OLM_V1
from utilities.infra import get_clusterversion, get_subscription
from utilities.must_gather import get_must_gather_image
from utilities.operator import (
    disable_default_sources_in_operatorhub,
    get_cnv_bundle_metadata,
    get_cnv_cluster_extension_version,
    get_hco_csv_name_by_version,
)

LOGGER = logging.getLogger(__name__)


@pytest.fixture(scope="session")
def installing_cnv(pytestconfig):
    return pytestconfig.option.install


@pytest.fixture(scope="session")
def openshift_current_version(admin_client):
    return get_clusterversion(client=admin_client).instance.status.history[0].version


@pytest.fixture(scope="session")
def ocp_current_version(openshift_current_version):
    return parse(version=openshift_current_version.split("-")[0])


@pytest.fixture(scope="session")
def cnv_target_version(pytestconfig):
    return pytestconfig.option.cnv_version


@pytest.fixture(scope="session")
def cnv_channel(pytestconfig):
    return pytestconfig.option.cnv_channel


@pytest.fixture(scope="session")
def hco_target_csv_name(cnv_target_version):
    return get_hco_csv_name_by_version(cnv_target_version=cnv_target_version) if cnv_target_version else None


@pytest.fixture(scope="session")
def cnv_source(pytestconfig):
    return pytestconfig.option.cnv_source or "osbs"


@pytest.fixture(scope="session")
def is_production_source(cnv_source):
    return cnv_source == "production"


@pytest.fixture(scope="session")
def csv_scope_session(admin_client, hco_namespace, installing_cnv):
    if not installing_cnv:
        return utilities.hco.get_installed_hco_csv(admin_client=admin_client, hco_namespace=hco_namespace)


@pytest.fixture(scope="session")
def cnv_install_kind():
    return py_config["cnv_install_kind"]


@pytest.fixture(scope="session")
def operator_deployment_managed_by_label_value(cnv_install_kind):
    # OLM v1 sets its own managed-by value on the operator Deployments; their pods and pod templates keep the OLM v0 one
    return MANAGED_BY_LABEL_VALUE_OLM_V1 if cnv_install_kind == OLM_V1 else MANAGED_BY_LABEL_VALUE_OLM


@pytest.fixture(scope="session")
def cnv_bundle_metadata(installing_cnv, cnv_install_kind):
    if installing_cnv:
        return py_config["cnv_bundle_metadata"]
    if cnv_install_kind == CNV_NOT_INSTALLED:
        raise ValueError(
            f"CNV is not installed: no ClusterExtension for package {CNV_OPERATOR_PACKAGE_NAME} and no Subscription "
            f"{py_config['hco_subscription'] or HCO_SUBSCRIPTION} in namespace {py_config['hco_namespace']} "
            "were found at session start"
        )
    return py_config["cnv_bundle_metadata"]


@pytest.fixture(scope="session")
def current_cnv_bundle_metadata(admin_client, hco_namespace, cnv_install_kind):
    """The CNV bundle that is installed when this fixture is first requested.

    ``cnv_bundle_metadata`` is the state at session start. This one is resolved on first use instead, so it follows an
    upgrade that ran earlier in the same session, as the CSV-based fixtures did.
    """
    return get_cnv_bundle_metadata(
        client=admin_client, install_kind=cnv_install_kind, hco_namespace_name=hco_namespace.name
    )


@pytest.fixture(scope="session")
def cnv_current_version(admin_client, installing_cnv, hco_namespace, cnv_install_kind):
    if installing_cnv:
        return "CNV not yet installed."
    if cnv_install_kind == OLM_V1:
        return get_cnv_cluster_extension_version(client=admin_client)
    version = utilities.hco.get_installed_hco_csv(
        admin_client=admin_client, hco_namespace=hco_namespace
    ).instance.spec.version
    if not version:
        raise ValueError("CSV spec.version is missing (field is optional in schema).")
    return version


@pytest.fixture(scope="session")
def cnv_subscription_scope_session(
    admin_client,
    installing_cnv,
    hco_namespace,
):
    if not installing_cnv:
        return get_subscription(
            admin_client=admin_client,
            namespace=hco_namespace.name,
            subscription_name=py_config["hco_subscription"] or HCO_SUBSCRIPTION,
        )


@pytest.fixture(scope="session")
def cnv_related_images_scope_session(current_cnv_bundle_metadata):
    return current_cnv_bundle_metadata["related_images"]


@pytest.fixture(scope="package")
def must_gather_image_url(admin_client, hco_namespace, cnv_install_kind):
    # Resolved per package, not from the session-start snapshot: post-upgrade must-gather tests need the image of the
    # CNV version installed now.
    bundle_metadata = get_cnv_bundle_metadata(
        client=admin_client, install_kind=cnv_install_kind, hco_namespace_name=hco_namespace.name
    )
    LOGGER.info(f"CNV bundle name is: {bundle_metadata['name']}")
    return get_must_gather_image(related_images=bundle_metadata["related_images"])


@pytest.fixture(scope="module")
def disabled_default_sources_in_operatorhub_scope_module(admin_client, installing_cnv):
    if installing_cnv:
        yield
    else:
        with disable_default_sources_in_operatorhub(admin_client=admin_client):
            yield
