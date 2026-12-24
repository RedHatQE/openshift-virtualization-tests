import logging
from contextlib import contextmanager
from typing import TypedDict

import deepdiff
import pytest
from benedict import benedict
from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import NotFoundError
from ocp_resources.hyperconverged import HyperConverged
from ocp_resources.node import Node
from ocp_resources.pod import Pod
from ocp_resources.resource import Resource, ResourceEditor
from ocp_resources.service import Service
from packaging.version import Version
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from tests.install_upgrade_operators.constants import (
    KEY_NAME_STR,
    RESOURCE_NAME_STR,
    RESOURCE_NAMESPACE_STR,
)
from tests.install_upgrade_operators.crypto_policy.constants import (
    CRYPTO_POLICY_EXPECTED_DICT,
    MANAGED_CRS_LIST,
    MIN_TLS_VERSIONS,
    OPENSSL_CONNECTION_SUCCESS_INDICATOR,
    PQC_HANDSHAKE_FAILURE_INDICATOR,
    TLS_INTERMEDIATE_CIPHERS_IANA_OPENSSL_SYNTAX,
)
from tests.install_upgrade_operators.utils import (
    get_resource_by_name,
    get_resource_key_value,
)
from utilities.constants.components import CLUSTER
from utilities.constants.hco import TLS_SECURITY_PROFILE
from utilities.constants.timeouts import (
    TIMEOUT_2MIN,
    TIMEOUT_10SEC,
    TIMEOUT_60MIN,
)
from utilities.exceptions import MissingResourceException
from utilities.hco import ResourceEditorValidateHCOReconcile, wait_for_hco_conditions
from utilities.infra import ExecCommandOnPod
from utilities.operator import wait_for_cluster_operator_stabilize

LOGGER = logging.getLogger(__name__)


def get_resource_crypto_policy(
    resource: Resource, name: str, key_name: str, admin_client: DynamicClient, namespace: str | None = None
) -> dict | None:
    """
    This function is used to get crypto policy settings associated with a resource

    Args:
        resource (Resource): Resource kind
        name (str): name of a resource
        key_name (str): full key path with separator
        namespace (str, optional): namespace for the resource
        admin_client (DynamicClient): Dynamic client object

    Returns:
        dict | None: crypto policy settings value associated with the resource
    """
    return get_resource_key_value(
        key_name=key_name,
        resource=get_resource_by_name(
            resource_kind=resource, name=name, admin_client=admin_client, namespace=namespace
        ),
    )


def get_resources_crypto_policy_dict(
    resources_dict: dict, admin_client: DynamicClient, resources: list[Resource] = MANAGED_CRS_LIST
) -> dict:
    """
    This function collects crypto policy corresponding to each resources in the list
    'resources'

    Args:
        resources_dict (dict): Dict containing resource name, key_name, namespace
        resources (list): List of resource objects whose TLS policies are required
        admin_client (DynamicClient): Dynamic client object

    Returns:
        dict: crypto policy settings value for each resource in 'resources'
    """
    return {
        resource: get_resource_crypto_policy(
            resource=resource,
            name=resources_dict[resource][RESOURCE_NAME_STR],
            key_name=resources_dict[resource][KEY_NAME_STR],
            admin_client=admin_client,
            namespace=resources_dict[resource].get(RESOURCE_NAMESPACE_STR),
        )
        for resource in resources
    }


def wait_for_crypto_policy_update(
    resource: Resource,
    resource_namespace: str,
    resource_name: str,
    key_name: str,
    expected_policy: dict,
    admin_client: DynamicClient,
) -> str | None:
    sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_2MIN,
        sleep=2,
        func=get_resource_crypto_policy,
        resource=resource,
        name=resource_name,
        key_name=key_name,
        admin_client=admin_client,
        namespace=resource_namespace,
    )
    sample = None
    try:
        for sample in sampler:
            # TODO: remove log message once the test and feature deemed to be stable
            LOGGER.info(f"{resource_name} actual: {sample}, expected: {expected_policy}")
            # Filter actual to only keys present in expected — OCP 4.22+ API adds empty
            # profile-type keys (e.g. intermediate: {}, modern: {}) as CRD defaults.
            filtered_sample = (
                {
                    policy_key: policy_value
                    for policy_key, policy_value in sample.items()
                    if policy_key in expected_policy
                }
                if sample
                else sample
            )
            if filtered_sample and not deepdiff.DeepDiff(
                filtered_sample,
                expected_policy,
                ignore_type_in_groups=[(benedict, dict)],
            ):
                return None
    except TimeoutExpiredError:
        error_message = (
            f"For resource {resource} {resource_name}, expected policy {expected_policy}, did not match {sample} "
        )
        LOGGER.error(error_message)
        return error_message
    return None


def assert_crypto_policy_propagated_to_components(
    crypto_policy: str,
    resources_dict: dict,
    updated_resource_kind: str,
    admin_client: DynamicClient,
    managed_crs_list: list[Resource] | None = None,
) -> None:
    """
    This function is used to assert whether the updated crypto policy settings
    propagated to all CNV components - CDI, KubeVirt, CNAO & SSP

    Args:
        crypto_policy (str): Name of the policy ( "old" or "custom" )
        resources_dict (dict): values for resources(name,key_name,namespace_name)
                               in dict
        updated_resource_kind (str): Resource kind of the updated resource
            ( HyperConverged or APIServer )
        admin_client (DynamicClient): Dynamic client object

    Raises:
        AssertionError: When TLS crypto policy of HCO managed CRs(KubeVirt, SSP, CNAO
        & CDI) doesn't match with the expected 'crypto_policy'
    """
    conflicting_resources = []
    selected_managed_crs = managed_crs_list or MANAGED_CRS_LIST
    for resource in selected_managed_crs:
        expected_value = CRYPTO_POLICY_EXPECTED_DICT[crypto_policy][resource]
        error_message = wait_for_crypto_policy_update(
            resource=resource,
            resource_namespace=resources_dict[resource].get(RESOURCE_NAMESPACE_STR),
            resource_name=resources_dict[resource][RESOURCE_NAME_STR],
            key_name=resources_dict[resource][KEY_NAME_STR],
            expected_policy=expected_value,
            admin_client=admin_client,
        )
        if error_message:
            conflicting_resources.append(resource.kind)
    assert not conflicting_resources, (
        f"After updating the resource {updated_resource_kind} with {crypto_policy}, "
        f"following CRs are found inconsistent: {','.join(conflicting_resources)}"
    )


def assert_no_crypto_policy_in_hco(
    crypto_policy: str, hco_namespace: str, hco_name: str, admin_client: DynamicClient
) -> None:
    hco_crypto_policy = get_resource_crypto_policy(
        resource=HyperConverged,
        name=hco_name,
        key_name=f"security->{TLS_SECURITY_PROFILE}",
        admin_client=admin_client,
        namespace=hco_namespace,
    )
    assert not hco_crypto_policy, (
        f"On updating APIServer {CLUSTER} with {crypto_policy}, HCO crypto policy was set up to {hco_crypto_policy}:"
    )


def compose_openssl_command(service_spec, version, cipher="", extra_arguments=""):
    return (
        f"openssl s_client -connect {service_spec.clusterIP}:{service_spec.ports[0].port} "
        f"-tls{version.replace('.', '_')} {cipher} -brief <<< 'Q' 2>&1 {extra_arguments}"
    )


def assert_tls_version_connection(utility_pods, node, services, minimal_version, fips_enabled):
    failed_service = {}
    skip_tls_version = "1.2"
    for service in services:
        service_instance = service.instance
        service_name = service_instance.metadata.name
        LOGGER.info(f"Checking service: {service_name}")
        for version in set(MIN_TLS_VERSIONS.values()):
            if version == skip_tls_version and fips_enabled:
                LOGGER.info(f"Skipping connection validation for TLSv{skip_tls_version} as it is not supported")
                continue
            cmd = compose_openssl_command(
                service_spec=service_instance.spec,
                version=version,
                extra_arguments="| grep 'Protocol version:'",
            )
            out = ExecCommandOnPod(utility_pods=utility_pods, node=node).exec(command=cmd, ignore_rc=True)
            # All TLS versions below the `minimal` configured version should be blocked
            if Version(version) < Version(minimal_version) and version in out:
                failed_service[service_name] = f"TLS v{version} should be blocked. Expected minimal v{minimal_version}"

            # All versions equal or greater to `minimal` configured should be accepted (present in output)
            if Version(version) >= Version(minimal_version) and version not in out:
                failed_service[service_name] = f"Can't connect with TLS v{version}. Expected minimal v{minimal_version}"

    assert not failed_service, f"Some services connections failed:\n {failed_service}"


def assert_tls_ciphers_blocked(utility_pods, node, services, tls_version, allowed_ciphers):
    failed_service = {}
    for service in services:
        service_name = service.name
        service_spec = service.instance.spec
        LOGGER.info(f"Checking service: {service_name}")
        for cipher_openssl in TLS_INTERMEDIATE_CIPHERS_IANA_OPENSSL_SYNTAX.values():
            # check only non-allowed ciphers, because not all explicitly set ciphers may be accepted by cluster itself
            if cipher_openssl not in allowed_ciphers:
                cmd = compose_openssl_command(
                    service_spec=service_spec,
                    version=tls_version,
                    cipher=f"-cipher {cipher_openssl}",
                    extra_arguments="| grep 'Ciphersuite:'",
                )
                out = ExecCommandOnPod(utility_pods=utility_pods, node=node).exec(command=cmd, ignore_rc=True)
                if cipher_openssl in out:
                    failed_service[service_name] = (
                        f"Cipher {cipher_openssl} should be blocked. Allowed ciphers: {allowed_ciphers}"
                    )

    assert not failed_service, f"Some services connections failed:\n {failed_service}"


@contextmanager
def set_hco_crypto_policy(
    admin_client: DynamicClient,
    hco_resource: HyperConverged,
    tls_spec: dict,
    list_resource_reconcile: list[Resource] = MANAGED_CRS_LIST,
):
    with ResourceEditorValidateHCOReconcile(
        admin_client=admin_client,
        patches={hco_resource: {"spec": {"security": {TLS_SECURITY_PROFILE: tls_spec}}}},
        wait_for_reconcile_post_update=True,
        list_resource_reconcile=list_resource_reconcile,
    ):
        yield


@contextmanager
def update_apiserver_crypto_policy(
    admin_client,
    hco_namespace,
    apiserver,
    tls_spec,
):
    with ResourceEditor(
        patches={apiserver: {"spec": {TLS_SECURITY_PROFILE: tls_spec}}},
    ):
        yield
    wait_for_cluster_operator_stabilize(admin_client=admin_client, wait_timeout=TIMEOUT_60MIN)
    wait_for_hco_conditions(
        admin_client=admin_client,
        hco_namespace=hco_namespace,
        list_dependent_crs_to_check=MANAGED_CRS_LIST,
    )


def check_service_accepts_tls_version(utility_pods: list, node: Node, service: Resource, tls_version: str) -> bool:
    """Checks whether a service accepts a connection with the given TLS version.

    Retries on transient API failures (e.g. node unavailability during TLS rollover).

    Args:
        utility_pods: List of utility pods for command execution.
        node: Node resource to run the command from.
        service: Service resource to connect to.
        tls_version: TLS version string (e.g. "1.2", "1.3").

    Returns:
        bool: True if the service accepted the TLS connection.
    """
    command = compose_openssl_command(
        service_spec=service.instance.spec,
        version=tls_version,
        extra_arguments="| grep 'Protocol version:'",
    )
    sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_2MIN,
        sleep=10,
        func=ExecCommandOnPod(utility_pods=utility_pods, node=node).exec,
        exceptions_dict={ApiException: []},
        command=command,
        ignore_rc=True,
    )
    for output in sampler:
        return tls_version in output
    return False


def get_node_available_tls_groups(utility_pods: list, node: Node) -> list[str]:
    """Returns the list of TLS groups supported by OpenSSL on the given node.

    Args:
        utility_pods: List of utility pods for command execution.
        node: Node resource to query.

    Returns:
        list[str]: TLS group names available on the node.
    """
    output = ExecCommandOnPod(utility_pods=utility_pods, node=node).exec(
        command="openssl list -tls-groups",
    )
    return [group.strip() for group in output.strip().split(":") if group.strip()]


def detect_pod_tls_runtime(pod: Pod) -> str:
    """Detects whether a pod's main process links OpenSSL or uses Go's native TLS stack.

    Captures grep's own exit code before `if` consumes it, so a check failure (file
    unreadable, no grep in the image) is distinguishable from a genuine Go service
    (grep rc=1, pattern not found).

    Args:
        pod: Pod to run the in-pod check against.

    Returns:
        str: "openssl", "go", or "unknown" if the in-pod check itself failed.
    """
    output = pod.execute(
        command=[
            "sh",
            "-c",
            (
                "grep -q libssl /proc/1/maps; rc=$?; "
                "if [ $rc -eq 0 ]; then echo openssl; elif [ $rc -eq 1 ]; then echo go; else echo unknown; fi"
            ),
        ]
    )
    return output.strip()


def compose_openssl_probe_command(service: Service, groups: str, connect_timeout: int = TIMEOUT_10SEC) -> str:
    """Builds an openssl s_client command probing the given TLS group(s).

    Explicitly requests TLS 1.3, since the PQC hybrid groups (e.g. SecP256r1MLKEM768)
    only negotiate over TLS 1.3 - relying on openssl's default offered versions would
    make the probe depend on the client tool's version defaults rather than the group
    itself.

    Args:
        service: Service resource to probe (provides clusterIP and port).
        groups: Colon-separated TLS group names to offer (e.g. "SecP256r1MLKEM768:secp256r1").
        connect_timeout: Timeout in seconds for the TLS connection attempt.

    Returns:
        str: The openssl command string.

    Raises:
        MissingResourceException: If the service no longer exists on the cluster.
    """
    try:
        service_spec = service.instance.spec
    except NotFoundError as error:
        raise MissingResourceException(f"Service {service.name}") from error
    return (
        f"echo | timeout {connect_timeout}"
        f" openssl s_client -connect {service_spec.clusterIP}:{service_spec.ports[0].port}"
        f" -tls1_3 -groups {groups} 2>&1"
    )


def classify_openssl_probe_output(output: str) -> bool | None:
    """Classifies an openssl s_client probe output into a negotiation result.

    Args:
        output: Raw stdout/stderr of an openssl s_client probe command.

    Returns:
        bool | None: True if the handshake succeeded (group negotiated / profile accepted),
            False if the service rejected the group (reachable but refused), and None when
            neither indicator is present (service/group unreachable or ambiguous).
    """
    if OPENSSL_CONNECTION_SUCCESS_INDICATOR not in output and PQC_HANDSHAKE_FAILURE_INDICATOR not in output:
        return None
    return PQC_HANDSHAKE_FAILURE_INDICATOR not in output


def get_services_pqc_status(
    worker_exec: ExecCommandOnPod,
    services: list[Service],
    pqc_groups: list[str],
) -> dict[str, bool | None]:
    """Probes each service for PQC key exchange acceptance.

    Tries each PQC group in order and accepts if any group negotiates successfully.

    Args:
        worker_exec: ExecCommandOnPod instance for running commands on a worker node.
        services: List of Service resources to check.
        pqc_groups: List of PQC group names to try (e.g. ["X25519MLKEM768", "SecP256r1MLKEM768"]).

    Returns:
        dict[str, bool | None]: Mapping of service name to PQC status:
            True = accepted PQC, False = rejected PQC, None = unreachable.
    """
    results: dict[str, bool | None] = {}
    for service in services:
        service_name = service.name
        LOGGER.info(f"Probing PQC on service: {service_name}")
        accepted = False
        unreachable = True
        for group in pqc_groups:
            output = worker_exec.exec(
                command=compose_openssl_probe_command(service=service, groups=group),
                ignore_rc=True,
            )
            negotiated = classify_openssl_probe_output(output=output)
            if negotiated is None:
                continue
            unreachable = False
            if negotiated:
                LOGGER.info(f"Service {service_name} accepts PQC ({group})")
                accepted = True
                break
        if unreachable:
            LOGGER.warning(f"Service {service_name} is unreachable during PQC probe")
            results[service_name] = None
        elif accepted:
            results[service_name] = True
        else:
            LOGGER.warning(f"Service {service_name} rejected all PQC groups: {pqc_groups}")
            results[service_name] = False
    return results


class CurvePropagationExpectation(TypedDict):
    service: Service
    expected_negotiable: set[str]
    pending_jira: str | None


def probe_service_curve_negotiated(
    worker_exec: ExecCommandOnPod,
    service: Service,
    group: str,
) -> bool | None:
    """Probes a single service for a single TLS group.

    Args:
        worker_exec: ExecCommandOnPod instance for running commands on a worker node.
        service: Service resource to probe.
        group: TLS group name to probe.

    Returns:
        bool | None: True if the group negotiated, False if the service rejected it
            (reachable), None if neither indicator was seen (service/group unreachable).
    """
    output = worker_exec.exec(
        command=compose_openssl_probe_command(service=service, groups=group),
        ignore_rc=True,
    )
    negotiated = classify_openssl_probe_output(output=output)
    LOGGER.info(f"Service {service.name} TLS group {group}: negotiated={negotiated}")
    return negotiated


def assert_curve_reachable_or_xfail_pending(
    negotiated: bool | None,
    service_name: str,
    group: str,
    pending_jira: str | None,
) -> None:
    """Asserts a probed service/group was reachable, then xfails if its propagation is pending.

    Args:
        negotiated: Result of probe_service_curve_negotiated for this service/group.
        service_name: Name of the probed service, for the assertion/xfail message.
        group: TLS group name that was probed, for the assertion/xfail message.
        pending_jira: Jira issue tracking this service's curve propagation, if still open.

    Raises:
        AssertionError: If the service/group combination was unreachable.
        _pytest.outcomes.XFailed: If pending_jira is set, via pytest.xfail().
    """
    # Reachability is asserted for every service, including pending ones: None means
    # the probe saw neither a successful handshake nor a rejection.
    assert negotiated is not None, f"Service {service_name} is unreachable for curve {group}"
    if pending_jira:
        xfail_reason = f"Service {service_name} curve propagation pending {pending_jira}"
        LOGGER.warning(xfail_reason)
        pytest.xfail(reason=xfail_reason)
