import logging
from typing import TYPE_CHECKING

import pytest
from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic.exceptions import ResourceNotFoundError
from ocp_resources.api_server import APIServer
from ocp_resources.cdi import CDI
from ocp_resources.exceptions import ExecOnPodError
from ocp_resources.kubevirt import KubeVirt
from ocp_resources.mig_controller import MigController
from ocp_resources.network_addons_config import NetworkAddonsConfig
from ocp_resources.network_policy import NetworkPolicy
from ocp_resources.pod import Pod
from ocp_resources.service import Service
from ocp_resources.ssp import SSP

if TYPE_CHECKING:
    from collections.abc import Generator

    from kubernetes.dynamic import DynamicClient
    from ocp_resources.hyperconverged import HyperConverged
    from ocp_resources.node import Node

from tests.install_upgrade_operators.constants import (
    KEY_NAME_STR,
    KEY_PATH_SEPARATOR,
    KUBEMACPOOL_SERVICE,
    RESOURCE_NAME_STR,
    RESOURCE_NAMESPACE_STR,
    RESOURCE_TYPE_STR,
)
from tests.install_upgrade_operators.crypto_policy.constants import (
    CONSOLE_PLUGIN_SERVICE_PORT,
    CRYPTO_POLICY_SPEC_DICT,
    CURVE_PROPAGATION_PENDING,
    FIPS_GO_EXCLUSIVE_UNSUPPORTED_GROUPS,
    KUBEVIRT_TLS_CONFIG_STR,
    MANAGED_CRS_LIST_WITH_AAQ,
    NON_FIPS_GROUPS,
    PQC_GROUP_SECP256R1_MLKEM768,
    PQC_GROUP_SECP384R1_MLKEM1024,
    PQC_GROUP_X25519_MLKEM768,
    TLS_MODERN_PROFILE,
    TLS_PROPAGATION_CUSTOM_GROUPS,
    TLS_PROPAGATION_CUSTOM_PROFILE,
    VIRT_OBSERVABILITY_CONTROLLER_METRICS_SERVICE,
    VM_CONSOLE_PROXY_SERVICE,
)
from tests.install_upgrade_operators.crypto_policy.utils import (
    CurvePropagationExpectation,
    detect_pod_tls_runtime,
    get_node_available_tls_groups,
    get_resource_crypto_policy,
    get_services_pqc_status,
    set_hco_crypto_policy,
    update_apiserver_crypto_policy,
)
from utilities.constants.components import (
    CDI_KUBEVIRT_HYPERCONVERGED,
    CLUSTER,
    HYPERCONVERGED_CLUSTER_CLI_DOWNLOAD,
    KUBEVIRT_CONSOLE_PLUGIN_SERVICE,
    KUBEVIRT_HCO_NAME,
    MIGCONTROLLER_KUBEVIRT_HYPERCONVERGED,
    SSP_KUBEVIRT_HYPERCONVERGED,
)
from utilities.constants.hco import TLS_SECURITY_PROFILE
from utilities.constants.timeouts import TIMEOUT_60MIN
from utilities.exceptions import MissingResourceException
from utilities.hco import (
    ResourceEditorValidateHCOReconcile,
    enabled_aaq_in_hco,
    wait_for_hco_conditions,
)
from utilities.infra import ExecCommandOnPod
from utilities.jira import is_jira_open
from utilities.operator import wait_for_cluster_operator_stabilize

LOGGER = logging.getLogger(__name__)


@pytest.fixture(scope="session")
def resources_dict(hco_namespace):
    return {
        KubeVirt: {
            RESOURCE_NAME_STR: KUBEVIRT_HCO_NAME,
            RESOURCE_NAMESPACE_STR: hco_namespace.name,
            KEY_NAME_STR: KUBEVIRT_TLS_CONFIG_STR,
        },
        SSP: {
            RESOURCE_NAME_STR: SSP_KUBEVIRT_HYPERCONVERGED,
            RESOURCE_NAMESPACE_STR: hco_namespace.name,
            KEY_NAME_STR: TLS_SECURITY_PROFILE,
        },
        CDI: {
            RESOURCE_NAME_STR: CDI_KUBEVIRT_HYPERCONVERGED,
            KEY_NAME_STR: f"config{KEY_PATH_SEPARATOR}{TLS_SECURITY_PROFILE}",
        },
        NetworkAddonsConfig: {
            RESOURCE_NAME_STR: CLUSTER,
            KEY_NAME_STR: TLS_SECURITY_PROFILE,
        },
        MigController: {
            RESOURCE_NAME_STR: MIGCONTROLLER_KUBEVIRT_HYPERCONVERGED,
            RESOURCE_NAMESPACE_STR: hco_namespace.name,
            KEY_NAME_STR: TLS_SECURITY_PROFILE,
        },
    }


@pytest.fixture()
def resource_crypto_policy_settings(request, admin_client):
    yield get_resource_crypto_policy(
        resource=request.param.get(RESOURCE_TYPE_STR),
        name=request.param.get(RESOURCE_NAME_STR),
        key_name=request.param.get(KEY_NAME_STR),
        admin_client=admin_client,
        namespace=request.param.get(RESOURCE_NAMESPACE_STR),
    )


@pytest.fixture(scope="module")
def api_server(admin_client):
    api_server = APIServer(client=admin_client, name=CLUSTER)
    if api_server.exists:
        return api_server
    raise ResourceNotFoundError(f"{api_server.kind}: {CLUSTER} not found.")


@pytest.fixture()
def updated_api_server_crypto_policy(
    admin_client,
    hco_namespace,
    cnv_crypto_policy_matrix__function__,
    api_server,
):
    tls_security_spec = CRYPTO_POLICY_SPEC_DICT.get(cnv_crypto_policy_matrix__function__)
    assert tls_security_spec, f"{cnv_crypto_policy_matrix__function__} needs to be added to {CRYPTO_POLICY_SPEC_DICT}"
    with update_apiserver_crypto_policy(
        admin_client=admin_client,
        hco_namespace=hco_namespace,
        apiserver=api_server,
        tls_spec=tls_security_spec,
    ):
        yield


@pytest.fixture(scope="session")
def services_to_check_connectivity(hco_namespace, admin_client):
    services_list = []
    missing_services = []
    services_name_list = [
        "virt-api",
        "ssp-operator-service",
        "ssp-operator-metrics",
        "virt-template-validator",
        KUBEMACPOOL_SERVICE,
        "cdi-api",
        "hostpath-provisioner-operator-service",
    ]
    for service_name in services_name_list:
        service = Service(name=service_name, namespace=hco_namespace.name, client=admin_client)
        services_list.append(service) if service.exists else missing_services.append(service_name)

    if missing_services:
        raise MissingResourceException(f"Services: {missing_services}.")

    return services_list


@pytest.fixture(scope="module")
def cnv_services_with_template(hco_namespace, admin_client):
    """Discovers all CNV services with a clusterIP."""
    services_list = [
        service
        for service in Service.get(namespace=hco_namespace.name, client=admin_client)
        if service.instance.spec.clusterIP not in (None, "", "None")
        and service.name != HYPERCONVERGED_CLUSTER_CLI_DOWNLOAD
    ]
    assert services_list, f"No services found in {hco_namespace.name}"
    service_names = [svc.name for svc in services_list]
    LOGGER.info(f"Discovered {len(services_list)} services with clusterIP: {service_names}")
    return services_list


@pytest.fixture(scope="class")
def services_tls_runtime(cnv_services_with_vm_console_proxy, admin_client, hco_namespace, fips_enabled_cluster):
    """Detects TLS runtime (Go or OpenSSL) for each service's backing pod. Only runs on FIPS clusters."""
    if not fips_enabled_cluster:
        return {}
    runtime_map: dict[str, str] = {}
    for service in cnv_services_with_vm_console_proxy:
        service_name = service.name
        if service_name == VIRT_OBSERVABILITY_CONTROLLER_METRICS_SERVICE:
            continue
        label_selector = ",".join(f"{key}={value}" for key, value in service.instance.spec.selector.items())
        pods = list(Pod.get(client=admin_client, namespace=hco_namespace.name, label_selector=label_selector))
        try:
            runtime = detect_pod_tls_runtime(pod=pods[0])
        except ExecOnPodError, ApiException:
            # Leave service_name out of runtime_map rather than guessing a runtime:
            # curve_propagation_expectations already asserts every probed service is
            # present here and raises a clear, service-scoped error when it is not.
            LOGGER.exception(f"Failed to detect TLS runtime for service {service_name}")
            continue
        if runtime == "unknown":
            # Same reasoning as the except block above: an inconclusive check is not a
            # runtime, so leave it out rather than risk it being read as "go".
            LOGGER.warning(f"TLS runtime check inconclusive for service {service_name}: in-pod grep failed")
            continue
        runtime_map[service_name] = runtime
    LOGGER.info(f"TLS runtime detection: {runtime_map}")
    return runtime_map


@pytest.fixture(scope="package")
def enabled_aaq(admin_client, hco_namespace, hyperconverged_resource_scope_session):
    with enabled_aaq_in_hco(
        client=admin_client,
        hco_namespace=hco_namespace,
        hyperconverged_resource=hyperconverged_resource_scope_session,
    ):
        yield


@pytest.fixture()
def modern_tls_profile_applied(admin_client, hco_namespace, api_server, enabled_aaq):
    """Applies Modern TLS profile to apiserver, waits for propagation, and reverts on exit."""
    with update_apiserver_crypto_policy(
        admin_client=admin_client,
        hco_namespace=hco_namespace,
        apiserver=api_server,
        tls_spec=TLS_MODERN_PROFILE,
    ):
        wait_for_cluster_operator_stabilize(admin_client=admin_client, wait_timeout=TIMEOUT_60MIN)
        wait_for_hco_conditions(
            admin_client=admin_client,
            hco_namespace=hco_namespace,
            list_dependent_crs_to_check=MANAGED_CRS_LIST_WITH_AAQ,
        )
        yield


@pytest.fixture(scope="module")
def verified_node_pqc_support(workers_utility_pods, worker_node1, fips_enabled_cluster):
    """Verifies that worker node OpenSSL supports required PQC TLS groups."""
    available_groups = get_node_available_tls_groups(
        utility_pods=workers_utility_pods,
        node=worker_node1,
    )
    # X25519MLKEM768 is non-NIST and blocked by the FIPS crypto module
    required_groups = [PQC_GROUP_SECP256R1_MLKEM768, PQC_GROUP_SECP384R1_MLKEM1024]
    if not fips_enabled_cluster:
        required_groups.append(PQC_GROUP_X25519_MLKEM768)
    missing_groups = [group for group in required_groups if group not in available_groups]
    assert not missing_groups, f"PQC groups not found on node: {missing_groups}. Available: {available_groups}"


@pytest.fixture(scope="package")
def console_plugin_test_network_policy(hco_namespace, admin_client):
    """Temporarily allows ingress to kubevirt-console-plugin pods for TLS testing."""
    with NetworkPolicy(
        name="allow-tls-test-console-plugin",
        namespace=hco_namespace.name,
        client=admin_client,
        pod_selector={"matchLabels": {"app.kubernetes.io/component": "kubevirt-console-plugin"}},
        ingress=[{"ports": [{"protocol": "TCP", "port": CONSOLE_PLUGIN_SERVICE_PORT}]}],
        policy_types=["Ingress"],
    ):
        yield


@pytest.fixture(scope="module")
def pqc_status_by_service(
    verified_node_pqc_support,
    enabled_aaq,
    workers_utility_pods,
    worker_node1,
    cnv_services_with_template,
    console_plugin_test_network_policy,
):
    """PQC acceptance status for each CNV service."""
    results = get_services_pqc_status(
        worker_exec=ExecCommandOnPod(utility_pods=workers_utility_pods, node=worker_node1),
        services=cnv_services_with_template,
        pqc_groups=[PQC_GROUP_X25519_MLKEM768, PQC_GROUP_SECP256R1_MLKEM768, PQC_GROUP_SECP384R1_MLKEM1024],
    )
    accepted, rejected, unreachable = [], [], []
    for name, status in results.items():
        if status is True:
            accepted.append(name)
        elif status is False:
            rejected.append(name)
        else:
            unreachable.append(name)
    LOGGER.info(
        f"PQC probe summary: {len(accepted)} accepted, {len(rejected)} rejected ({rejected}),"
        f" {len(unreachable)} unreachable ({unreachable})"
    )
    return results


@pytest.fixture(scope="class")
def custom_curve_profile_applied(
    admin_client: DynamicClient, enabled_aaq: None, hyperconverged_resource_scope_class: HyperConverged
) -> Generator[None]:
    """Applies a Custom TLS curve profile directly to HCO, reconciles, and reverts on exit."""
    with set_hco_crypto_policy(
        admin_client=admin_client,
        hco_resource=hyperconverged_resource_scope_class,
        tls_spec=TLS_PROPAGATION_CUSTOM_PROFILE,
        list_resource_reconcile=MANAGED_CRS_LIST_WITH_AAQ,
    ):
        yield


@pytest.fixture(scope="class")
def enabled_vm_console_proxy(
    admin_client: DynamicClient,
    hyperconverged_resource_scope_class: HyperConverged,
    custom_curve_profile_applied: None,
) -> Generator[None]:
    """Enables deployVmConsoleProxy so vm-console-proxy's TLS curve propagation can be probed.

    Requests custom_curve_profile_applied so the Custom curve profile is already in place
    before SSP provisions vm-console-proxy, instead of racing a later reconcile (CNV-99599).
    """
    with ResourceEditorValidateHCOReconcile(
        admin_client=admin_client,
        patches={hyperconverged_resource_scope_class: {"spec": {"deployment": {"deployVmConsoleProxy": True}}}},
        wait_for_reconcile_post_update=True,
        list_resource_reconcile=[SSP],
    ):
        yield


@pytest.fixture(scope="class")
def vm_console_proxy_service(admin_client: DynamicClient, hco_namespace, enabled_vm_console_proxy: None) -> Service:
    """The vm-console-proxy Service, once deployVmConsoleProxy is enabled."""
    service = Service(name=VM_CONSOLE_PROXY_SERVICE, namespace=hco_namespace.name, client=admin_client)
    if service.exists:
        return service
    raise MissingResourceException(f"Service {VM_CONSOLE_PROXY_SERVICE}")


@pytest.fixture(scope="class")
def cnv_services_with_vm_console_proxy(
    cnv_services_with_template: list[Service], vm_console_proxy_service: Service
) -> list[Service]:
    """cnv_services_with_template plus vm-console-proxy.

    vm-console-proxy is feature-gated and not discovered by cnv_services_with_template, so
    it is appended here instead - every downstream per-service computation (runtime
    detection, expected curves, pending-Jira gate) then covers it the same way it covers
    every other service, with no vm-console-proxy-specific logic of its own.
    """
    return [*cnv_services_with_template, vm_console_proxy_service]


@pytest.fixture(scope="module")
def probe_groups(fips_enabled_cluster):
    """TLS groups probed by the curve propagation test.
    On FIPS clusters, groups in `NON_FIPS_GROUPS` are removed because the worker OpenSSL cannot offer them.
    """
    # secp384r1 (classical, not a hybrid) is the negative probe: unlike the PQC hybrids,
    # Go doesn't reject it unconditionally under FIPS, and the FIPS worker's OpenSSL
    # supports it (X25519 doesn't). Verified live: both Go and OpenSSL services negotiate
    # it by default and reject it once omitted from the Custom profile.
    groups = [*TLS_PROPAGATION_CUSTOM_GROUPS, "secp384r1"]
    if fips_enabled_cluster:
        groups = [group for group in groups if group not in NON_FIPS_GROUPS]
    return groups


@pytest.fixture(scope="module")
def verified_node_curve_propagation_support(workers_utility_pods, worker_node1, probe_groups):
    """Verifies that worker node OpenSSL supports every TLS group probed by the curve propagation test."""
    available_groups = get_node_available_tls_groups(
        utility_pods=workers_utility_pods,
        node=worker_node1,
    )
    missing_groups = [group for group in probe_groups if group not in available_groups]
    assert not missing_groups, f"TLS groups not found on node: {missing_groups}. Available: {available_groups}"


@pytest.fixture(scope="module")
def worker_exec(workers_utility_pods: list[Pod], worker_node1: Node) -> ExecCommandOnPod:
    """ExecCommandOnPod instance shared by the curve propagation test's subtests."""
    return ExecCommandOnPod(utility_pods=workers_utility_pods, node=worker_node1)


@pytest.fixture(scope="class")
def pending_jira_by_service(cnv_services_with_vm_console_proxy: list[Service]) -> dict[str, str | None]:
    """Resolves the curve-propagation pending-Jira gate for each CNV service.

    A service's Jira is cleared to None once that Jira is no longer open, so the
    propagation test auto-switches from xfail to a strict assertion once resolved.
    """
    jira_open_by_id: dict[str, bool] = {}
    pending_by_service: dict[str, str | None] = {}
    for service in cnv_services_with_vm_console_proxy:
        pending_jira = CURVE_PROPAGATION_PENDING.get(service.name)
        if pending_jira:
            if pending_jira not in jira_open_by_id:
                jira_open_by_id[pending_jira] = is_jira_open(jira_id=pending_jira)
            if not jira_open_by_id[pending_jira]:
                pending_jira = None
        pending_by_service[service.name] = pending_jira
    return pending_by_service


@pytest.fixture(scope="class")
def expected_negotiable_curves_by_service(
    cnv_services_with_vm_console_proxy: list[Service], fips_enabled_cluster: bool, services_tls_runtime: dict[str, str]
) -> dict[str, set[str]]:
    """Computes the TLS curve set each CNV service is expected to negotiate under the Custom profile."""
    expected_by_service: dict[str, set[str]] = {}
    for service in cnv_services_with_vm_console_proxy:
        service_name = service.name
        if service_name == VIRT_OBSERVABILITY_CONTROLLER_METRICS_SERVICE:
            continue
        expected_negotiable = set(TLS_PROPAGATION_CUSTOM_GROUPS)
        if fips_enabled_cluster:
            assert service_name in services_tls_runtime, f"TLS runtime not detected for service {service_name}"
            # Under FIPS, neither runtime negotiates NON_FIPS_GROUPS; Go additionally rejects
            # the NIST-paired hybrids that OpenSSL still negotiates (matching the PQC audit test).
            expected_negotiable.difference_update(NON_FIPS_GROUPS)
            if services_tls_runtime[service_name] == "go":
                expected_negotiable.difference_update(FIPS_GO_EXCLUSIVE_UNSUPPORTED_GROUPS)
        # The console-plugin handler strips Curve25519-based groups unconditionally
        # (GetFIPSCompliantGroups), so it never negotiates them on any cluster.
        if service_name == KUBEVIRT_CONSOLE_PLUGIN_SERVICE:
            expected_negotiable.difference_update(NON_FIPS_GROUPS)
        expected_by_service[service_name] = expected_negotiable
    return expected_by_service


@pytest.fixture(scope="class")
def curve_propagation_expectations(
    cnv_services_with_vm_console_proxy: list[Service],
    fips_enabled_cluster: bool,
    pending_jira_by_service: dict[str, str | None],
    expected_negotiable_curves_by_service: dict[str, set[str]],
) -> dict[str, CurvePropagationExpectation]:
    """Per-service expected curve negotiation outcome and pending-Jira gate.

    Computed once as test setup so the test itself only decides which services need to
    run, without deciding per-service business rules inline. The actual TLS probing
    happens inside each subtest, so a single probe failure does not hide the results of
    the others.
    """
    LOGGER.info(f"Curve propagation test running on a {'FIPS' if fips_enabled_cluster else 'non-FIPS'} cluster")
    return {
        service.name: {
            "service": service,
            "expected_negotiable": expected_negotiable_curves_by_service[service.name],
            "pending_jira": pending_jira_by_service[service.name],
        }
        for service in cnv_services_with_vm_console_proxy
        if service.name != VIRT_OBSERVABILITY_CONTROLLER_METRICS_SERVICE
    }
