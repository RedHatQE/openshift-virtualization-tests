# TODO: Remove ### unused_code: ignore ### from function docstring once it's used.

import json
import logging
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime
from pprint import pformat
from subprocess import TimeoutExpired
from typing import Any, TypedDict
from urllib.parse import urlparse

from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import NotFoundError, ResourceNotFoundError
from ocp_resources.catalog_source import CatalogSource
from ocp_resources.cluster_catalog import ClusterCatalog
from ocp_resources.cluster_extension import ClusterExtension
from ocp_resources.cluster_operator import ClusterOperator
from ocp_resources.cluster_service_version import ClusterServiceVersion
from ocp_resources.deployment import Deployment
from ocp_resources.image_content_source_policy import ImageContentSourcePolicy
from ocp_resources.machine_config_pool import MachineConfigPool
from ocp_resources.namespace import Namespace
from ocp_resources.operator_group import OperatorGroup
from ocp_resources.operator_hub import OperatorHub
from ocp_resources.pod import Pod
from ocp_resources.resource import Resource, ResourceEditor
from ocp_resources.subscription import Subscription
from packaging.version import parse
from pyhelper_utils.shell import run_command
from pytest_testconfig import config as py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

import utilities.infra
from utilities.constants.cluster import BASE_EXCEPTIONS_DICT
from utilities.constants.components import (
    MANAGED_BY_LABEL_KEY,
    MANAGED_BY_LABEL_VALUE_OLM,
    MANAGED_BY_LABEL_VALUE_OLM_V1,
)
from utilities.constants.hco import (
    CNV_NOT_INSTALLED,
    DEFAULT_RESOURCE_CONDITIONS,
    HOTFIX_STR,
    OLM_V0,
    OLM_V1,
    UpgradeStreams,
)
from utilities.constants.timeouts import (
    TIMEOUT_2MIN,
    TIMEOUT_3MIN,
    TIMEOUT_5MIN,
    TIMEOUT_5SEC,
    TIMEOUT_10MIN,
    TIMEOUT_10SEC,
    TIMEOUT_15MIN,
    TIMEOUT_20MIN,
    TIMEOUT_75MIN,
)
from utilities.data_collector import collect_ocp_must_gather
from utilities.exceptions import (
    CnvBundleMetadataResolutionError,
    CnvBundleNotFoundInCatalogError,
    CnvInstallStateError,
)
from utilities.hco import get_installed_hco_csv

LOGGER = logging.getLogger(__name__)

_FBC_BUNDLE_SCHEMA = "olm.bundle"
_FBC_CSV_METADATA_PROPERTY = "olm.csv.metadata"
_CATALOGD_ALL_PATH = "api/v1/all"
_CATALOGD_NOT_FOUND = "Error from server (NotFound)"


class CnvBundleMetadata(TypedDict):
    """Metadata of the installed CNV bundle, the same shape on OLM v0 (from the CSV) and OLM v1 (from the catalog).

    Stored as a plain dict in ``py_config["cnv_bundle_metadata"]``.
    """

    name: str  # CSV name (OLM v0) == bundle name (OLM v1)
    related_images: list[dict[str, str]]  # [{"name": ..., "image": ...}]
    annotations: dict[str, str]  # CSV metadata.annotations (OLM v0) / olm.csv.metadata annotations (OLM v1)


def get_mcps_with_different_transition_times(condition_type, machine_config_pools_list, initial_transition_times):
    """
    Return a set of machine config pool (MCP) names with different transition times.

    Filters a list of MCPs based on a given condition type and returns a set of names
    of the MCPs that have a different last transition time compared to the corresponding
    initial_transition_times entry.

    Args:
        condition_type (str): The condition type to match against.
        machine_config_pools_list (list): A list of machine config pools to filter.
        initial_transition_times (dict): A dictionary with MCP names as keys and
            initial transition times as values. Used to compare against the MCP's lastTransitionTime.

    Returns:
        set: A set of machine config pool names with different transition times.
    """
    date_format = "%Y-%m-%dT%H:%M:%SZ"
    return {
        mcp.name
        for mcp in machine_config_pools_list
        for condition in mcp.instance.status.conditions
        if (
            condition["type"] == condition_type
            and datetime.strptime(condition["lastTransitionTime"], date_format)
            > datetime.strptime(initial_transition_times[mcp.name], date_format)
        )
    }


def get_mcps_with_true_condition_status(condition_type, machine_config_pools_list):
    """
    Return a set of machine config pool (MCP) names with true status conditions.

    Filters a list of MCPs based on a given condition type and returns a set of names
    of the MCPs that have a true status condition.

    Args:
        condition_type (str): The condition type to match against.
        machine_config_pools_list (list): A list of machine config pools to filter.

    Returns:
        set: A set of machine config pool names with true status conditions.
    """
    return {
        mcp.name
        for mcp in machine_config_pools_list
        for condition in mcp.instance.status.conditions
        if (condition["type"] == condition_type and condition["status"] == Resource.Condition.Status.TRUE)
    }


def get_mcps_with_all_machines_ready(machine_config_pools_list):
    resulting_mcps = set()
    for mcp in machine_config_pools_list:
        mcp_instance_status = mcp.instance.status
        if (
            mcp_instance_status.readyMachineCount == mcp_instance_status.machineCount
            and mcp_instance_status.readyMachineCount == mcp_instance_status.updatedMachineCount
        ):
            resulting_mcps.add(mcp.name)

    return resulting_mcps


def wait_for_mcp_updated_condition_true(machine_config_pools_list, timeout=TIMEOUT_75MIN, sleep=TIMEOUT_5SEC):
    LOGGER.info(f"Waiting for MCPs to reach desired condition: {MachineConfigPool.Status.UPDATED}")
    sampler = TimeoutSampler(
        wait_timeout=timeout,
        sleep=sleep,
        func=get_mcps_with_true_condition_status,
        exceptions_dict=BASE_EXCEPTIONS_DICT,
        condition_type=MachineConfigPool.Status.UPDATED,
        machine_config_pools_list=machine_config_pools_list,
    )
    consecutive_checks_for_mcp_condition(mcp_sampler=sampler, machine_config_pools_list=machine_config_pools_list)


def wait_for_mcp_ready_machine_count(machine_config_pools_list):
    LOGGER.info("Waiting for MCPs to have all machines ready.")
    sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_10MIN,
        sleep=TIMEOUT_5SEC,
        func=get_mcps_with_all_machines_ready,
        exceptions_dict=BASE_EXCEPTIONS_DICT,
        machine_config_pools_list=machine_config_pools_list,
    )
    consecutive_checks_for_mcp_condition(mcp_sampler=sampler, machine_config_pools_list=machine_config_pools_list)


def consecutive_checks_for_mcp_condition(mcp_sampler, machine_config_pools_list):
    mcps_to_check = {mcp.name for mcp in machine_config_pools_list}
    consecutive_check = 0
    not_matching_mcps = set()
    try:
        for sample in mcp_sampler:
            if sample:
                not_matching_mcps = {mcp for mcp in mcps_to_check if mcp not in sample}
                if not not_matching_mcps:
                    consecutive_check += 1
                else:
                    consecutive_check = 0
                if consecutive_check == 3:
                    return
    except TimeoutExpiredError:
        collect_mcp_data_on_update_timeout(
            machine_config_pools_list=machine_config_pools_list,
            not_matching_mcps=not_matching_mcps,
            condition_type=MachineConfigPool.Status.UPDATED,
            since_time=mcp_sampler.wait_timeout + TIMEOUT_5MIN,
        )
        raise


def wait_for_mcp_update_end(machine_config_pools_list, timeout=TIMEOUT_75MIN):
    wait_for_mcp_updated_condition_true(machine_config_pools_list=machine_config_pools_list, timeout=timeout)
    wait_for_mcp_ready_machine_count(machine_config_pools_list=machine_config_pools_list)


def wait_for_mcp_update_start(machine_config_pools_list, initial_transition_times):
    updating_condition = MachineConfigPool.Status.UPDATING
    mcps_to_check = {mcp.name for mcp in machine_config_pools_list}
    LOGGER.info(
        "Waiting for MCP update to start. "
        f"Waiting for MCPs {mcps_to_check} to reach desired condition: {updating_condition}"
    )
    sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_15MIN,
        sleep=TIMEOUT_10SEC,
        func=get_mcps_with_different_transition_times,
        exceptions_dict=BASE_EXCEPTIONS_DICT,
        condition_type=updating_condition,
        machine_config_pools_list=machine_config_pools_list,
        initial_transition_times=initial_transition_times,
    )
    not_matching_mcps = set()
    try:
        for sample in sampler:
            if sample:
                not_matching_mcps = {mcp for mcp in mcps_to_check if mcp not in sample}
                if not not_matching_mcps:
                    return
    except TimeoutExpiredError:
        collect_mcp_data_on_update_timeout(
            machine_config_pools_list=machine_config_pools_list,
            not_matching_mcps=not_matching_mcps,
            condition_type=updating_condition,
            since_time=sampler.wait_timeout + TIMEOUT_5MIN,
        )
        updated_condition = MachineConfigPool.Status.UPDATED
        updated_mcps = get_mcps_with_true_condition_status(
            condition_type=updated_condition,
            machine_config_pools_list=machine_config_pools_list,
        )
        if updated_mcps:
            LOGGER.warning(f"Some of the MCPs reached {updated_condition}: {updated_mcps}. Continuing with the test.")
        else:
            LOGGER.error(f"None of the MCPs reached {updated_condition}.")
            raise


def collect_mcp_data_on_update_timeout(machine_config_pools_list, not_matching_mcps, condition_type, since_time):
    mcps_to_check = {mcp.name for mcp in machine_config_pools_list}
    LOGGER.error(
        f"Out of MCPs {mcps_to_check}, following MCPs {not_matching_mcps} were not at desired "
        f"condition {condition_type} before timeout.\n"
        f"Current MCP status={ {mcp.name: mcp.instance.status.conditions for mcp in machine_config_pools_list}!s}"
    )
    collect_ocp_must_gather(since_time=since_time)


def get_machine_config_pool_by_name(mcp_name: str, admin_client: DynamicClient) -> MachineConfigPool:
    mcp = MachineConfigPool(name=mcp_name, client=admin_client)
    if mcp.exists:
        return mcp
    raise ResourceNotFoundError(f"OperatorHub {mcp_name} not found")


def get_machine_config_pools_conditions(machine_config_pools):
    return {mcp.name: mcp.instance.status.conditions for mcp in machine_config_pools}


def get_operator_hub(client: DynamicClient) -> OperatorHub:
    operator_hub_name = "cluster"
    operator_hub = OperatorHub(client=client, name=operator_hub_name)
    if operator_hub.exists:
        return operator_hub
    raise ResourceNotFoundError(f"OperatorHub {operator_hub_name} not found")


@contextmanager
def disable_default_sources_in_operatorhub(admin_client):
    operator_hub = get_operator_hub(client=admin_client)
    LOGGER.info("Disable default sources in operatorhub.")
    with ResourceEditor(patches={operator_hub: {"spec": {"disableAllDefaultSources": True}}}) as edited_source:
        # wait for all the catalogsources to disappear:
        sources = operator_hub.instance.status.sources
        for catalog_source_name in [catalog_source["name"] for catalog_source in sources]:
            wait_for_catalog_source_disabled(client=admin_client, catalog_name=catalog_source_name)
        yield edited_source


def get_catalog_source(client: DynamicClient, catalog_name: str) -> CatalogSource | None:
    market_place_namespace = py_config["marketplace_namespace"]
    catalog_source = CatalogSource(client=client, namespace=market_place_namespace, name=catalog_name)
    if catalog_source.exists:
        return catalog_source
    LOGGER.warning(f"CatalogSource {catalog_name} not found in namespace: {market_place_namespace}")
    return None


def wait_for_catalog_source_disabled(client: DynamicClient, catalog_name: str) -> None:
    LOGGER.info(f"Wait for catalogsource {catalog_name} to be disabled.")
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=10,
        func=get_catalog_source,
        client=client,
        catalog_name=catalog_name,
    )
    try:
        for catalog_source in samples:
            if not catalog_source:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"Catalogsource {catalog_name} did not get disabled.")
        raise


def create_catalog_source(
    catalog_name,
    image,
    admin_client,
    display_name="OpenShift Virtualization Index Image",
):
    LOGGER.info(f"Create catalog source {catalog_name}")
    with CatalogSource(
        name=catalog_name,
        namespace=py_config["marketplace_namespace"],
        display_name=display_name,
        source_type="grpc",
        image=image,
        publisher="Red Hat",
        teardown=False,
        client=admin_client,
    ) as catalog_source:
        return catalog_source


def wait_for_catalogsource_ready(admin_client, catalog_name):
    """
    ### unused_code: ignore ###
    """
    LOGGER.info(f"Wait for pods associated with catalog source: {catalog_name} to get to 'Running' state")

    def _get_catalog_source_pods_not_running():
        not_running = [
            _pod.name
            for _pod in utilities.infra.get_pods(
                client=admin_client,
                namespace=Namespace(client=admin_client, name=py_config["marketplace_namespace"]),
                label=f"olm.catalogSource={catalog_name}",
            )
            if _pod.instance.status.phase != Pod.Status.RUNNING
        ]
        LOGGER.info(f"Not running pods: {not_running}")
        return not_running

    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=10,
        func=_get_catalog_source_pods_not_running,
    )
    not_running_pod = None
    try:
        for not_running_pod in samples:
            if not not_running_pod:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"Pods {not_running_pod} associated with {catalog_name} did not go to running state.")
        raise


def create_operator_group(operator_group_name, namespace_name, admin_client, target_namespaces=None):
    """
        Create specified Operator group.

    Args:
        operator_group_name (str): name of the operator group
        namespace_name (str): Namespace name in which operator group be created.
        client: OpenShift client.
        target_namespaces (list): List of namespace names for which operator group can be a member. Default None.

    Returns:
        OperatorGroup: Operator group object.
    """
    LOGGER.info(f"Create operatorgroup {operator_group_name} in namespace {namespace_name}")
    with OperatorGroup(
        name=operator_group_name,
        namespace=namespace_name,
        target_namespaces=target_namespaces,
        teardown=False,
        client=admin_client,
    ) as operator_group:
        return operator_group


def create_subscription(
    subscription_name,
    package_name,
    namespace_name,
    catalogsource_name,
    admin_client,
    channel_name="stable",
    install_plan_approval="Automatic",
):
    """
    ### unused_code: ignore ###
    """
    LOGGER.info(f"Create subscription {subscription_name} on namespace {namespace_name}")
    with Subscription(
        name=subscription_name,
        package_name=package_name,
        namespace=namespace_name,
        channel=channel_name,
        install_plan_approval=install_plan_approval,
        source=catalogsource_name,
        source_namespace=py_config["marketplace_namespace"],
        teardown=False,
        client=admin_client,
    ) as subscription:
        return subscription


def approve_install_plan(install_plan):
    ResourceEditor(patches={install_plan: {"spec": {"approved": True}}}).update()
    install_plan.wait_for_status(status=install_plan.Status.COMPLETE, timeout=TIMEOUT_20MIN)


def get_install_plan_from_subscription(subscription):
    LOGGER.info(f"Wait for install plan to be created in subscription {subscription.name}.")
    install_plan_sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=30,
        func=lambda: subscription.instance.status.installplan,
    )
    try:
        for install_plan in install_plan_sampler:
            if install_plan:
                LOGGER.info(f"Install plan found {install_plan}.")
                return install_plan["name"]
    except TimeoutExpiredError:
        LOGGER.error(
            f"Subscription: {subscription.name}, did not get updated with install plan: {pformat(subscription)}"
        )
        raise


def wait_for_csv_successful_state(admin_client, namespace_name, subscription_name):
    subscription = Subscription(client=admin_client, name=subscription_name, namespace=namespace_name)
    if subscription.exists:
        csv = utilities.infra.get_csv_by_name(
            csv_name=subscription.instance.status.installedCSV,
            admin_client=admin_client,
            namespace=namespace_name,
        )
        csv.wait_for_status(status=ClusterServiceVersion.Status.SUCCEEDED, timeout=TIMEOUT_10MIN)
        return
    raise ResourceNotFoundError(f"Subscription {subscription_name} not found in namespace: {namespace_name}")


def wait_for_mcp_update_completion(machine_config_pools_list, initial_mcp_conditions, nodes, timeout=TIMEOUT_75MIN):
    initial_updating_transition_times = get_mcp_updating_transition_times(mcp_conditions=initial_mcp_conditions)

    wait_for_mcp_update_start(
        machine_config_pools_list=machine_config_pools_list,
        initial_transition_times=initial_updating_transition_times,
    )
    wait_for_mcp_update_end(
        machine_config_pools_list=machine_config_pools_list,
        timeout=timeout,
    )
    wait_for_nodes_to_have_same_kubelet_version(nodes=nodes)
    wait_for_all_nodes_ready(nodes=nodes)


def wait_for_all_nodes_ready(nodes):
    nodes_not_ready = None
    sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_10SEC,
        func=get_nodes_not_ready,
        exceptions_dict=BASE_EXCEPTIONS_DICT,
        nodes=nodes,
    )
    consecutive_checks = 0
    try:
        for nodes_not_ready in sampler:
            if not nodes_not_ready:
                consecutive_checks += 1
            else:
                consecutive_checks = 0
            if consecutive_checks == 3:
                return
    except TimeoutExpiredError:
        if nodes_not_ready:
            LOGGER.error(f"Some nodes are not ready: {(node.name for node in nodes_not_ready)}")
        raise


def get_nodes_not_ready(nodes):
    return [node for node in nodes if not node.kubelet_ready]


def wait_for_nodes_to_have_same_kubelet_version(nodes):
    node_versions = None
    sampler = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_10SEC,
        func=lambda: {node.name: node.instance.status.nodeInfo.kubeletVersion for node in nodes},
        exceptions_dict=BASE_EXCEPTIONS_DICT,
    )
    try:
        for node_versions in sampler:
            # Verify that all the node versions are equal
            if node_versions and len(set(node_versions.values())) == 1:
                return
    except TimeoutExpiredError:
        if node_versions:
            LOGGER.error(f"The kubelet version is not the same for all nodes: {node_versions}")
        raise


def get_mcp_updating_transition_times(mcp_conditions):
    """
    Extract the initial transition times for the Updating MCP condition
    """

    updating_transition_times = {}

    for role, conditions_list in mcp_conditions.items():
        for conditions in conditions_list:
            if conditions["type"] == MachineConfigPool.Status.UPDATING:
                updating_transition_times[role] = conditions["lastTransitionTime"]

    return updating_transition_times


def create_operator(operator_class, operator_name, admin_client, namespace_name=None):
    """
    ### unused_code: ignore ###
    """
    if namespace_name:
        operator = operator_class(name=operator_name, namespace=namespace_name, client=admin_client)
    else:
        operator = operator_class(name=operator_name, client=admin_client)
    if operator.exists:
        LOGGER.warning(f"Operator: {operator_name} already exists in namespace: {namespace_name}")
        return
    LOGGER.info(f"Operator: {operator_name} is getting deployed in namespace: {namespace_name}")
    operator.deploy(wait=True)
    return operator


def wait_for_package_manifest_to_exist(client, cr_name, catalog_name):
    LOGGER.info(f"Wait for package manifest creation for {cr_name} associated with catalog source: {catalog_name}")
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_10MIN,
        sleep=10,
        func=utilities.infra.get_raw_package_manifest,
        admin_client=client,
        name=cr_name,
        catalog_source=catalog_name,
    )
    try:
        for sample in samples:
            if sample:
                return
    except TimeoutExpiredError:
        LOGGER.error(f"{cr_name} package associated with {catalog_name} did not get created")
        raise


def update_image_in_catalog_source(client, image, catalog_source_name, cr_name):
    catalog = get_catalog_source(client=client, catalog_name=catalog_source_name)
    if catalog:
        LOGGER.info(f"Updating {catalog_source_name} image to {image}")
        ResourceEditor(patches={catalog: {"spec": {"image": image}}}).update()
    else:
        LOGGER.info(f"Creating CatalogSource {catalog_source_name} with image {image}.")
        create_catalog_source(
            catalog_name=catalog_source_name,
            image=image,
            admin_client=client,
        )
        LOGGER.info(f"Waiting for {cr_name} packagemanifest associated with {catalog_source_name} to appear")
        wait_for_package_manifest_to_exist(client=client, catalog_name=catalog_source_name, cr_name=cr_name)


def update_subscription_source(
    subscription: Subscription,
    subscription_source: str,
    subscription_channel: str,
) -> None:
    LOGGER.info(
        f"Update subscription {subscription.name} source to {subscription_source} on {subscription_channel} channel"
    )
    ResourceEditor({
        subscription: {
            "spec": {
                "channel": subscription_channel,
                "installPlanApproval": "Manual",
                "source": subscription_source,
            }
        }
    }).update()


def cluster_with_icsp(client: DynamicClient) -> bool:
    icsp_list = list(ImageContentSourcePolicy.get(dyn_client=client))
    return len(icsp_list) > 0


def get_cluster_operator_status_conditions(admin_client, operator_conditions=None):
    operator_conditions = operator_conditions or DEFAULT_RESOURCE_CONDITIONS
    cluster_operator_status = {}
    for cluster_operator in list(ClusterOperator.get(client=admin_client)):
        operator_name = cluster_operator.name
        cluster_operator_status[operator_name] = {}
        for condition in cluster_operator.instance.get("status", {}).get("conditions", []):
            if condition["type"] in operator_conditions:
                if (
                    operator_name == "console"
                    and condition["type"] == Resource.Condition.DEGRADED
                    and condition["status"]
                    and "ConsoleNotificationSyncDegraded" in condition["message"]
                ):
                    cluster_operator_status[operator_name][condition["type"]] = Resource.Condition.Status.FALSE
                else:
                    cluster_operator_status[operator_name][condition["type"]] = condition["status"]

    return cluster_operator_status


def get_failed_cluster_operator(admin_client):
    cluster_operators_status_conditions = get_cluster_operator_status_conditions(admin_client=admin_client)
    failed_operators = {}
    for cluster_operator in cluster_operators_status_conditions:
        if sorted(cluster_operators_status_conditions[cluster_operator].items()) != sorted(
            DEFAULT_RESOURCE_CONDITIONS.items()
        ):
            LOGGER.info(
                f"{cluster_operator} current status condition: {cluster_operators_status_conditions[cluster_operator]}"
            )
            failed_operators[cluster_operator] = cluster_operators_status_conditions[cluster_operator]
    return failed_operators


def wait_for_cluster_operator_stabilize(admin_client, wait_timeout=TIMEOUT_20MIN):
    sampler = TimeoutSampler(
        wait_timeout=wait_timeout,
        sleep=10,
        func=get_failed_cluster_operator,
        admin_client=admin_client,
    )
    consecutive_check = 0
    sample = None
    try:
        for sample in sampler:
            if not sample:
                LOGGER.info(f"Found stable cluster operator: {consecutive_check} time.")
                consecutive_check += 1
            else:
                LOGGER.info(f"Following cluster operators are not yet stable: {sample}.")
                consecutive_check = 0
            if consecutive_check == 3:
                return

    except TimeoutExpiredError:
        LOGGER.error(f"Following cluster operators failed to stabilize: {sample}")
        if sample:
            raise


def get_hco_csv_name_by_version(cnv_target_version: str) -> str:
    return f"kubevirt-hyperconverged-operator.v{cnv_target_version}"


def determine_upgrade_stream(current_version: str, target_version: str) -> str:
    """Determine the CNV upgrade stream by comparing current and target versions.

    Args:
        current_version: The current CNV version string (e.g. "4.15.1-hotfix").
        target_version: The target CNV version string (e.g. "4.16.0").

    Returns:
        The upgrade stream identifier: one of UpgradeStreams.X_STREAM,
        UpgradeStreams.Y_STREAM, or UpgradeStreams.Z_STREAM.

    Raises:
        ValueError: If the target version is not newer than the current version,
            or if the stream cannot be determined.
    """
    current_cnv_version = parse(version=current_version.split("-")[0])
    target_cnv_version = parse(version=target_version.split("-")[0])

    if current_cnv_version.major < target_cnv_version.major:
        return UpgradeStreams.X_STREAM
    elif current_cnv_version.minor < target_cnv_version.minor:
        return UpgradeStreams.Y_STREAM
    elif current_cnv_version.micro < target_cnv_version.micro:
        return UpgradeStreams.Z_STREAM
    elif HOTFIX_STR in current_version:
        # if we reach here, this is an upgrade out of hotfix to next z-stream
        return UpgradeStreams.Z_STREAM
    else:
        if target_cnv_version <= current_cnv_version:
            raise ValueError(
                f"Cannot upgrade to older/identical versions,"
                f"current: {current_cnv_version} target: {target_cnv_version}"
            )
        raise ValueError(
            f"Unknown upgrade stream. Current cnv version: {current_cnv_version}, "
            f"target cnv version: {target_cnv_version}."
        )


def _list_cnv_cluster_extensions(client: DynamicClient) -> list[ClusterExtension]:
    # hco_cr_name is "kubevirt-hyperconverged" via global_config; fallback for unit tests where py_config is empty
    package_name = py_config.get("hco_cr_name") or "kubevirt-hyperconverged"
    return [
        cluster_extension
        for cluster_extension in ClusterExtension.get(client=client)
        if cluster_extension.instance.spec.source.catalog.packageName == package_name
    ]


def _select_single_cluster_extension(cluster_extensions: list[ClusterExtension]) -> ClusterExtension | None:
    package_name = py_config.get("hco_cr_name") or "kubevirt-hyperconverged"
    if len(cluster_extensions) > 1:
        raise CnvInstallStateError(
            f"More than one ClusterExtension installs package {package_name}: "
            f"{[cluster_extension.name for cluster_extension in cluster_extensions]}"
        )
    return cluster_extensions[0] if cluster_extensions else None


def find_cnv_cluster_extension(client: DynamicClient) -> ClusterExtension | None:
    """Find the ClusterExtension that installs CNV (OLM v1).

    Args:
        client: Cluster admin client.

    Returns:
        The ClusterExtension whose ``spec.source.catalog.packageName`` is the CNV package, or ``None`` when there is
        none or the ClusterExtension CRD is not served.

    Raises:
        CnvInstallStateError: If more than one ClusterExtension installs the CNV package.
    """
    try:
        cluster_extensions = _list_cnv_cluster_extensions(client=client)
    except ResourceNotFoundError:
        # The OLM v1 API is not served on this cluster, so CNV was not installed through it.
        return None
    return _select_single_cluster_extension(cluster_extensions=cluster_extensions)


def get_cnv_cluster_extension(client: DynamicClient) -> ClusterExtension:
    """Get the ClusterExtension that installs CNV, for callers that already know CNV is installed with OLM v1.

    Args:
        client: Cluster admin client.

    Returns:
        The ClusterExtension whose ``spec.source.catalog.packageName`` is the CNV package.

    Raises:
        ResourceNotFoundError: If no ClusterExtension installs the CNV package.
        CnvInstallStateError: If more than one ClusterExtension installs the CNV package.
    """
    cluster_extension = _select_single_cluster_extension(cluster_extensions=_list_cnv_cluster_extensions(client=client))
    if cluster_extension is None:
        package_name = py_config.get("hco_cr_name") or "kubevirt-hyperconverged"
        raise ResourceNotFoundError(f"No ClusterExtension installs package {package_name}")
    return cluster_extension


def _cnv_subscription_exists(client: DynamicClient, hco_namespace_name: str, subscription_name: str) -> bool:
    try:
        return bool(Subscription(client=client, name=subscription_name, namespace=hco_namespace_name).exists)
    except ResourceNotFoundError:
        # The OLM v0 API is not served on this cluster, so CNV was not installed through it.
        return False


def get_cnv_install_kind(client: DynamicClient, hco_namespace_name: str, subscription_name: str) -> str:
    """Detect how CNV is installed, by looking for its OLM v1 ClusterExtension and its OLM v0 Subscription.

    Both OLM generations' CRDs can be served on the same cluster, so the objects decide, not the CRDs.

    Args:
        client: Cluster admin client.
        hco_namespace_name: Namespace of the CNV Subscription.
        subscription_name: Name of the CNV Subscription.

    Returns:
        ``OLM_V1`` if the CNV ClusterExtension exists, ``OLM_V0`` if the CNV Subscription exists,
        ``CNV_NOT_INSTALLED`` if neither does.

    Raises:
        CnvInstallStateError: If both exist, or more than one ClusterExtension installs the CNV package.
    """
    # Prefer the Deployment's managed-by label (the value the app-label tests expect on v1).
    # Fallback to the CE packageName scan for --install windows where the Deployment doesn't exist yet.
    try:
        deployment = Deployment(client=client, name="hco-operator", namespace=hco_namespace_name)
        managed_by = deployment.instance.metadata.labels.get(MANAGED_BY_LABEL_KEY)
        if managed_by == MANAGED_BY_LABEL_VALUE_OLM_V1:
            return OLM_V1
        if managed_by == MANAGED_BY_LABEL_VALUE_OLM:
            return OLM_V0
    except NotFoundError, ResourceNotFoundError, NotImplementedError:
        pass
    has_cluster_extension = find_cnv_cluster_extension(client=client) is not None
    has_subscription = _cnv_subscription_exists(
        client=client, hco_namespace_name=hco_namespace_name, subscription_name=subscription_name
    )
    if has_cluster_extension and has_subscription:
        package_name = py_config.get("hco_cr_name") or "kubevirt-hyperconverged"
        raise CnvInstallStateError(
            f"CNV is installed through both OLM v1 (a ClusterExtension for package {package_name}) "
            f"and OLM v0 (Subscription {subscription_name} in namespace {hco_namespace_name})"
        )
    if has_cluster_extension:
        return OLM_V1
    if has_subscription:
        return OLM_V0
    return CNV_NOT_INSTALLED


def get_cluster_extension_catalog(client: DynamicClient, cluster_extension: ClusterExtension) -> ClusterCatalog:
    """Get the single ClusterCatalog selected by a ClusterExtension.

    Args:
        client: Cluster admin client.
        cluster_extension: ClusterExtension whose ``spec.source.catalog.selector.matchLabels`` select the catalog.

    Returns:
        The ClusterCatalog matching the selector.

    Raises:
        CnvInstallStateError: If the selector is missing, uses ``matchExpressions``, or does not match exactly one
            ClusterCatalog.
    """
    selector = cluster_extension.instance.to_dict()["spec"]["source"]["catalog"].get("selector")
    if not selector or not selector.get("matchLabels") or selector.get("matchExpressions"):
        raise CnvInstallStateError(
            f"ClusterExtension {cluster_extension.name}: only a spec.source.catalog.selector with matchLabels "
            f"is supported, got: {selector}"
        )
    label_selector = ",".join(f"{label}={value}" for label, value in selector["matchLabels"].items())
    cluster_catalogs = list(ClusterCatalog.get(client=client, label_selector=label_selector))
    if len(cluster_catalogs) != 1:
        raise CnvInstallStateError(
            f"ClusterExtension {cluster_extension.name}: selector {label_selector} matches "
            f"{[cluster_catalog.name for cluster_catalog in cluster_catalogs]}, expected exactly one ClusterCatalog"
        )
    return cluster_catalogs[0]


def get_cnv_catalog_image(client: DynamicClient) -> str:
    """Get the digest-pinned image of the ClusterCatalog that the CNV ClusterExtension installs from.

    Args:
        client: Cluster admin client.

    Returns:
        ClusterCatalog ``status.resolvedSource.image.ref``.

    Raises:
        ResourceMissingFieldError: If the ClusterCatalog status does not hold the resolved image yet.
    """
    cluster_catalog = get_cluster_extension_catalog(
        client=client, cluster_extension=get_cnv_cluster_extension(client=client)
    )
    # Health check (Installed=True) and installing_cnv guard cover the half-installed case.
    return cluster_catalog.instance.to_dict()["status"]["resolvedSource"]["image"]["ref"]


def get_cnv_cluster_extension_version(client: DynamicClient) -> str:
    """Get the installed CNV version from the ClusterExtension.

    Args:
        client: Cluster admin client.

    Returns:
        ClusterExtension ``status.install.bundle.version``.

    Raises:
        ResourceMissingFieldError: If the ClusterExtension has not installed a bundle yet.
    """
    # Health check (Installed=True) and installing_cnv guard cover the half-installed case.
    return get_cnv_cluster_extension(client=client).instance.to_dict()["status"]["install"]["bundle"]["version"]


def _get_catalogd_raw_path(catalog_base_url: str) -> str:
    """Build the API server proxy path that serves the whole FBC stream of a ClusterCatalog.

    Args:
        catalog_base_url: ClusterCatalog ``status.urls.base``, e.g.
            ``https://catalogd-service.openshift-catalogd.svc/catalogs/hco-clustercatalog``.

    Returns:
        A path for ``oc get --raw``: ``/api/v1/namespaces/<namespace>/services/https:<service>:<port>/proxy/
        <catalog path>/api/v1/all`` (the port defaults to 443).
    """
    parsed_url = urlparse(url=catalog_base_url)
    service_name, namespace_name = parsed_url.netloc.split(":")[0].split(".")[:2]
    return (
        f"/api/v1/namespaces/{namespace_name}/services/https:{service_name}:{parsed_url.port or 443}"
        f"/proxy/{parsed_url.path.strip('/')}/{_CATALOGD_ALL_PATH}"
    )


def _find_fbc_bundle(documents: Iterable[dict[str, Any]], bundle_name: str, source: str) -> dict[str, Any]:
    """Find an ``olm.bundle`` document by name.

    Args:
        documents: FBC documents, e.g. the lines of a catalogd stream.
        bundle_name: Name of the bundle to find.
        source: Where the documents come from, for the error message.

    Returns:
        The first ``olm.bundle`` document named ``bundle_name``.

    Raises:
        CnvBundleNotFoundInCatalogError: If the documents hold no such bundle.
    """
    for document in documents:
        if document.get("schema") == _FBC_BUNDLE_SCHEMA and document.get("name") == bundle_name:
            return document
    raise CnvBundleNotFoundInCatalogError(f"The catalog ({source}) holds no {_FBC_BUNDLE_SCHEMA} named {bundle_name}")


def _bundle_metadata_from_fbc(bundle: dict[str, Any]) -> CnvBundleMetadata:
    """Convert an ``olm.bundle`` document to the bundle metadata.

    Args:
        bundle: ``olm.bundle`` document, from ``_find_fbc_bundle``.

    Returns:
        The bundle name, related images and the annotations of its ``olm.csv.metadata`` property.

    Raises:
        CnvBundleMetadataResolutionError: If the bundle has no ``olm.csv.metadata`` property.
    """
    csv_metadata = next(
        (prop["value"] for prop in bundle["properties"] if prop["type"] == _FBC_CSV_METADATA_PROPERTY), None
    )
    if csv_metadata is None:
        raise CnvBundleMetadataResolutionError(
            f"{_FBC_BUNDLE_SCHEMA} {bundle['name']} has no {_FBC_CSV_METADATA_PROPERTY} property"
        )
    return CnvBundleMetadata(
        name=bundle["name"],
        related_images=[
            {"name": related_image["name"], "image": related_image["image"]}
            for related_image in bundle["relatedImages"]
        ],
        annotations=csv_metadata.get("annotations", {}),
    )


def _fetch_catalogd_bundle(raw_path: str, bundle_name: str) -> dict[str, Any] | None:
    """Read one bundle from catalogd, with a single ``oc get --raw`` of the catalog stream.

    Args:
        raw_path: API server proxy path of the catalog stream, from ``_get_catalogd_raw_path``.
        bundle_name: Name of the bundle to find.

    Returns:
        The ``olm.bundle`` document, or ``None`` when the API server answered NotFound. catalogd runs several
        replicas and only the leader serves the catalog, so a follower answers NotFound: callers retry.

    Raises:
        CnvBundleMetadataResolutionError: If the request failed for any other reason.
        CnvBundleNotFoundInCatalogError: If the catalog does not hold the bundle.
    """
    succeeded, stdout, stderr = run_command(
        command=["oc", "get", "--raw", raw_path],
        check=False,
        verify_stderr=False,
        log_errors=False,
        timeout=TIMEOUT_2MIN,
    )
    if not succeeded:
        if _CATALOGD_NOT_FOUND in stderr:
            return None
        raise CnvBundleMetadataResolutionError(f"catalogd request {raw_path} failed: {stderr}")
    # The stream is 50+ MB of one JSON document per line: parse only the lines that can be the bundle.
    return _find_fbc_bundle(
        documents=(
            json.loads(line) for line in stdout.splitlines() if _FBC_BUNDLE_SCHEMA in line and bundle_name in line
        ),
        bundle_name=bundle_name,
        source=f"catalogd {raw_path}",
    )


def _get_catalogd_bundle(raw_path: str, bundle_name: str) -> dict[str, Any]:
    """Read one bundle from catalogd, retrying while the request lands on a follower replica.

    Args:
        raw_path: API server proxy path of the catalog stream, from ``_get_catalogd_raw_path``.
        bundle_name: Name of the bundle to find.

    Returns:
        The ``olm.bundle`` document.

    Raises:
        TimeoutExpiredError: If no replica served the catalog before the timeout.
        CnvBundleMetadataResolutionError: If the request failed for a reason other than a follower replica.
        CnvBundleNotFoundInCatalogError: If the catalog does not hold the bundle.
    """
    try:
        # The sampler raises when its budget ends, so the generator always yields a bundle first.
        return next(
            bundle
            for bundle in TimeoutSampler(
                wait_timeout=TIMEOUT_3MIN,
                sleep=TIMEOUT_5SEC,
                func=_fetch_catalogd_bundle,
                exceptions_dict={TimeoutExpired: []},
                raw_path=raw_path,
                bundle_name=bundle_name,
            )
            if bundle is not None
        )
    except TimeoutExpiredError as timeout_error:
        # TimeoutSampler wraps every exception that is not retried into a TimeoutExpiredError. A failure that waiting
        # cannot fix has to reach the caller as itself, not as a timeout.
        if isinstance(timeout_error.last_exp, CnvInstallStateError):
            raise timeout_error.last_exp from None
        raise


def get_installed_bundle_metadata(client: DynamicClient) -> CnvBundleMetadata:
    """Get the metadata of the CNV bundle that the ClusterExtension installed (OLM v1), from its catalog.

    Args:
        client: Cluster admin client.

    Returns:
        The bundle name, related images and CSV annotations.

    Raises:
        ResourceMissingFieldError: If the ClusterExtension or ClusterCatalog status is not populated yet.
        CnvInstallStateError: If the ClusterCatalog cannot be selected.
        CnvBundleNotFoundInCatalogError: If the catalog does not hold the installed bundle.
        CnvBundleMetadataResolutionError: If the catalog could not be read.
        TimeoutExpiredError: If no catalogd replica served the catalog in time.
    """
    cluster_extension = get_cnv_cluster_extension(client=client)
    # Health check (Installed=True) and installing_cnv guard cover the half-installed case.
    bundle_name = cluster_extension.instance.to_dict()["status"]["install"]["bundle"]["name"]
    cluster_catalog = get_cluster_extension_catalog(client=client, cluster_extension=cluster_extension)
    catalog_base_url = cluster_catalog.instance.to_dict()["status"]["urls"]["base"]
    bundle_metadata = _bundle_metadata_from_fbc(
        bundle=_get_catalogd_bundle(
            raw_path=_get_catalogd_raw_path(catalog_base_url=catalog_base_url), bundle_name=bundle_name
        )
    )
    LOGGER.info(
        f"Resolved CNV bundle {bundle_metadata['name']} from catalogd, "
        f"{len(bundle_metadata['related_images'])} related images"
    )
    return bundle_metadata


def get_cnv_bundle_metadata(client: DynamicClient, install_kind: str, hco_namespace_name: str) -> CnvBundleMetadata:
    """Get the metadata of the installed CNV bundle, whichever OLM generation installed it.

    Args:
        client: Cluster admin client.
        install_kind: ``OLM_V0`` (read from the installed CSV) or ``OLM_V1`` (read from the catalog).
        hco_namespace_name: Namespace of the CNV Subscription and CSV (OLM v0).

    Returns:
        The bundle name, related images and CSV annotations.

    Raises:
        ValueError: If ``install_kind`` is neither ``OLM_V0`` nor ``OLM_V1``.
        CnvInstallStateError: On OLM v0, if the CSV of the Subscription cannot be read.
    """
    if install_kind == OLM_V1:
        return get_installed_bundle_metadata(client=client)
    if install_kind != OLM_V0:
        raise ValueError(
            f"CNV bundle metadata is only available for {OLM_V0} and {OLM_V1} installs, got {install_kind!r}"
        )
    try:
        cnv_csv = get_installed_hco_csv(
            admin_client=client, hco_namespace=Namespace(client=client, name=hco_namespace_name)
        )
    except (ResourceNotFoundError, AttributeError) as csv_error:
        # The Subscription exists but its CSV is not installed yet (status.installedCSV missing or the CSV is gone).
        raise CnvInstallStateError(
            f"CNV is installed with OLM v0, but the CSV of its Subscription in namespace {hco_namespace_name} "
            f"cannot be read: {csv_error!r}"
        ) from csv_error
    csv_dict = cnv_csv.instance.to_dict()
    return CnvBundleMetadata(
        name=cnv_csv.name,
        related_images=[
            {"name": related_image["name"], "image": related_image["image"]}
            for related_image in csv_dict["spec"]["relatedImages"]
        ],
        annotations=csv_dict["metadata"].get("annotations", {}),
    )
