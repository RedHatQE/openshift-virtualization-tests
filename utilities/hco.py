import json
import logging
import re
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from kubernetes.dynamic.exceptions import NotFoundError, ResourceNotFoundError
from ocp_resources.cdi import CDI
from ocp_resources.custom_resource_definition import CustomResourceDefinition
from ocp_resources.data_source import DataSource
from ocp_resources.hyperconverged import HyperConverged
from ocp_resources.kubevirt import KubeVirt
from ocp_resources.namespace import Namespace
from ocp_resources.network_addons_config import NetworkAddonsConfig
from ocp_resources.package_manifest import PackageManifest
from ocp_resources.resource import Resource, ResourceEditor
from ocp_resources.ssp import SSP
from ocp_resources.subscription import Subscription
from pytest_testconfig import py_config
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

import utilities.infra
from utilities.constants.hco import (
    DEFAULT_HCO_CONDITIONS,
    ENABLE_COMMON_BOOT_IMAGE_IMPORT,
    EXPECTED_STATUS_CONDITIONS,
    FEATURE_GATES,
    HCO_SUBSCRIPTION,
    IMAGE_CRON_STR,
    SSP_CR_COMMON_TEMPLATES_LIST_KEY_NAME,
    VIRT_NETWORK_RESOURCES_INJECTOR_READY,
)
from utilities.constants.storage import StorageClassNames
from utilities.constants.timeouts import (
    TIMEOUT_2MIN,
    TIMEOUT_4MIN,
    TIMEOUT_5MIN,
    TIMEOUT_5SEC,
    TIMEOUT_10MIN,
    TIMEOUT_30MIN,
)
from utilities.ssp import (
    wait_for_at_least_one_auto_update_data_import_cron,
    wait_for_deleted_data_import_crons,
    wait_for_ssp_conditions,
)
from utilities.storage import verify_boot_sources_reimported

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient, ResourceInstance
    from ocp_resources.data_import_cron import DataImportCron

LOGGER = logging.getLogger(__name__)

DEFAULT_HCO_PROGRESSING_CONDITIONS = {
    Resource.Condition.PROGRESSING: Resource.Condition.Status.TRUE,
}
HCO_JSONPATCH_ANNOTATION_COMPONENT_DICT = {
    "kubevirt": {
        "api_group_prefix": "kubevirt",
        "config": "configuration/",
    },
    "cdi": {
        "api_group_prefix": "containerizeddataimporter",
        "config": "config/",
    },
    "cnao": {
        "api_group_prefix": "networkaddonsconfigs",
    },
    "ssp": {
        "api_group_prefix": "ssp",
    },
}
_FG_LIST_HEADER = "Feature-Gate list:"
# Matches "* gateName: <text> Phase: <Phase>" strictly without matching across other gate bullets
_FG_PHASE_RE = re.compile(r"\*\s+([a-zA-Z0-9_]+):\s+[^*]+?Phase:\s+(\w+)", re.IGNORECASE)
_FG_ENABLED_PHASES = frozenset({"beta"})
_FG_DISABLED_PHASES = frozenset({"alpha", "deprecated"})


class ResourceEditorValidateHCOReconcile(ResourceEditor):
    def __init__(
        self,
        admin_client,
        hco_namespace="openshift-cnv",
        consecutive_checks_count=3,
        list_resource_reconcile=None,
        wait_for_reconcile_post_update=False,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.admin_client = admin_client
        self.hco_namespace = Namespace(client=self.admin_client, name=hco_namespace)
        self.wait_for_reconcile_post_update = wait_for_reconcile_post_update
        self._consecutive_checks_count = consecutive_checks_count
        self.list_resource_reconcile = list_resource_reconcile or []
        LOGGER.info(f"Patches: {self.patches}")

    def update(self, backup_resources=False):
        super().update(backup_resources=backup_resources)
        if self.wait_for_reconcile_post_update:
            wait_for_hco_conditions(
                admin_client=self.admin_client,
                hco_namespace=self.hco_namespace,
                consecutive_checks_count=self._consecutive_checks_count,
                list_dependent_crs_to_check=self.list_resource_reconcile,
            )

    def restore(self):
        super().restore()
        wait_for_hco_conditions(
            admin_client=self.admin_client,
            hco_namespace=self.hco_namespace,
            consecutive_checks_count=self._consecutive_checks_count,
            list_dependent_crs_to_check=self.list_resource_reconcile,
        )


def get_hco_expected_conditions(hco_instance: ResourceInstance) -> dict[str, str]:
    """Returns expected HCO status conditions based on the HCO instance spec.

    Includes VirtNetworkResourcesInjectorReady only when
    spec.deployment.deployNetworkResourcesInjector is explicitly enabled.

    Args:
        hco_instance: HyperConverged resource instance (from hco_resource.instance).

    Returns:
        Dict mapping condition type to expected status value.
    """
    conditions = dict(DEFAULT_HCO_CONDITIONS)
    if hco_instance.to_dict()["spec"].get("deployment", {}).get("deployNetworkResourcesInjector"):
        conditions[VIRT_NETWORK_RESOURCES_INJECTOR_READY] = Resource.Condition.Status.TRUE
    return conditions


def wait_for_hco_conditions(
    admin_client,
    hco_namespace,
    expected_conditions=None,
    wait_timeout=TIMEOUT_10MIN,
    sleep=5,
    consecutive_checks_count=3,
    condition_key1="type",
    condition_key2="status",
    list_dependent_crs_to_check=None,
):
    """Checking HCO conditions.

    If list_dependent_crs_to_check information is passed, we would wait for them to
    stabilize first, before checking hco.status.conditions. Please note, EXPECTED_STATUS_CONDITIONS defines what all
    CRs can be checked currently. Any new CRs and associated default conditions need to be added in
    EXPECTED_STATUS_CONDITIONS in order for option list_dependent_crs_to_check to work as expected.

    When expected_conditions is None, conditions are resolved dynamically from the live HCO spec
    (e.g. VirtNetworkResourcesInjectorReady is included only when deployNetworkResourcesInjector is enabled).
    """
    if list_dependent_crs_to_check:
        LOGGER.info(f"Waiting for {len(list_dependent_crs_to_check)} CRs managed by HCO to reconcile: ")
        for resource in list_dependent_crs_to_check:
            utilities.infra.wait_for_consistent_resource_conditions(
                dynamic_client=admin_client,
                namespace=getattr(resource, "namespace", None),
                resource_kind=resource,
                expected_conditions=EXPECTED_STATUS_CONDITIONS[resource],
                consecutive_checks_count=consecutive_checks_count,
            )
    if expected_conditions is None:
        hco_resource = utilities.infra.get_hyperconverged_resource(client=admin_client, hco_ns_name=hco_namespace.name)
        expected_conditions = get_hco_expected_conditions(hco_instance=hco_resource.instance)

    utilities.infra.wait_for_consistent_resource_conditions(
        dynamic_client=admin_client,
        namespace=hco_namespace.name,
        expected_conditions=expected_conditions,
        resource_kind=HyperConverged,
        condition_key1=condition_key1,
        condition_key2=condition_key2,
        total_timeout=wait_timeout,
        polling_interval=sleep,
        consecutive_checks_count=consecutive_checks_count,
    )


def wait_for_ds(ds):
    LOGGER.info(f"Waiting for daemonset {ds.name} to be up to date.")
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_4MIN,
        sleep=5,
        func=lambda: ds.instance.to_dict(),
    )
    try:
        for sample in samples:
            status = sample.get("status")
            metadata = sample.get("metadata")
            if metadata.get("generation") == status.get("observedGeneration") and (
                status.get("desiredNumberScheduled")
                == status.get("currentNumberScheduled")
                == status.get("updatedNumberScheduled")
            ):
                break
    except TimeoutExpiredError:
        LOGGER.error(f"Timeout waiting for daemonset {ds.name} to be up to date.")
        raise


def wait_for_dp(dp):
    LOGGER.info(f"Waiting for deployment {dp.name} to be up to date.")
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_4MIN,
        sleep=5,
        func=lambda: dp.instance.to_dict(),
    )
    try:
        for sample in samples:
            status = sample.get("status")
            metadata = sample.get("metadata")
            if metadata.get("generation") == status.get("observedGeneration") and status.get("replicas") == status.get(
                "updatedReplicas",
            ):
                break
    except TimeoutExpiredError:
        LOGGER.error(f"Timeout waiting for deployment {dp.name} to be up to date.")
        raise


def apply_np_changes(
    admin_client,
    hco,
    hco_namespace,
    infra_placement=None,
    workloads_placement=None,
    exclude_deployments=None,
):
    node_placements = hco.instance.to_dict()["spec"].get("deployment", {}).get("nodePlacements", {})
    current_infra = node_placements.get("infra")
    current_workloads = node_placements.get("workload")
    target_infra = infra_placement if infra_placement is not None else current_infra
    target_workloads = workloads_placement if workloads_placement is not None else current_workloads
    if target_workloads != current_workloads or target_infra != current_infra:
        patch = {
            "spec": {
                "deployment": {
                    "nodePlacements": {
                        "infra": target_infra or None,
                        "workload": target_workloads or None,
                    },
                },
            },
        }
        LOGGER.info(f"Updating HCO with node placement. {patch}")
        editor = ResourceEditor(patches={hco: patch})
        editor.update(backup_resources=False)
        wait_for_hco_post_update_stable_state(
            admin_client=admin_client,
            hco_namespace=hco_namespace,
            exclude_deployments=exclude_deployments,
        )
    else:
        LOGGER.info("No actual changes to node placement configuration, skipping")


def wait_for_hco_post_update_stable_state(admin_client, hco_namespace, exclude_deployments=None):
    """Waits for hco to reach stable state post hco update

    Args:
        admin_client (DynamicClient): Dynamic client object
        hco_namespace (Namespace): Namespace object
        exclude_deployments (list): List of deployment names to exclude from verification

    """
    exclude_deployments = exclude_deployments or []

    LOGGER.info("Waiting for all HCO conditions to detect that it's back to a stable configuration.")
    wait_for_hco_conditions(
        admin_client=admin_client,
        hco_namespace=hco_namespace,
        consecutive_checks_count=6,
        list_dependent_crs_to_check=[CDI, NetworkAddonsConfig, KubeVirt],
    )
    # unfortunately at this time we are not really done:
    # HCO propagated the change to components operators that propagated it
    # to their operands (deployments and daemonsets)
    # so all the CNV operators reports progressing=False and even HCO reports progressing=False
    # but deployment and daemonsets controllers has still to kill and restart pods.
    # with the following lines we can wait for all the deployment and daemonsets in
    # openshift-cnv namespace to be back to uptodate status.
    # The main issue is that if we check it too fast, we can even check before
    # deployment and daemonsets controller report uptodate=false.
    # We have also to compare the observedGeneration with the generation number
    # to be sure that the relevant controller already updated the status
    for ds in utilities.infra.get_daemonsets(admin_client=admin_client, namespace=hco_namespace.name):
        # We need to skip checking "hostpath-provisioner" daemonset, since it is not managed by HCO CR
        if not ds.name.startswith(StorageClassNames.HOSTPATH):
            wait_for_ds(ds=ds)
    for deployment in utilities.infra.get_deployments(
        admin_client=admin_client,
        namespace=hco_namespace.name,
    ):
        if deployment.name not in exclude_deployments:
            wait_for_dp(dp=deployment)
        else:
            LOGGER.info(f"Skipping deployment {deployment.name} verification as it is excluded: {exclude_deployments}.")
    utilities.infra.wait_for_pods_running(
        admin_client=admin_client,
        namespace=hco_namespace,
        number_of_consecutive_checks=3,
        filter_pods_by_name=IMAGE_CRON_STR,
    )


def add_labels_to_nodes(nodes, node_labels):
    """Adds given labels to a list of nodes

    Args:
        nodes (list): list of nodes
        node_labels (dict): dictionary of labels to be applied

    Returns:
        dictionary with information on labels applied for all the nodes and associated resource editors for the same

    """
    node_resources = {}
    for index, node in enumerate(nodes, start=1):
        labels = {key: f"{value}{index}" for key, value in node_labels.items()}
        node_resource = ResourceEditor(patches={node: {"metadata": {"labels": labels}}})
        node_resource.update(backup_resources=True)
        node_resources[node_resource] = {"node": node.name, "labels": labels}
    return node_resources


def get_hco_spec(admin_client, hco_namespace):
    return utilities.infra.get_hyperconverged_resource(
        client=admin_client,
        hco_ns_name=hco_namespace.name,
    ).instance.to_dict()["spec"]


class HcoOperatorInfo:
    """CSV-shaped stand-in used when Subscription/CSV are absent (OLM v1).

    Session fixtures read ``name``, ``instance.spec.version``, and
    ``instance.spec.relatedImages``. Methods that require a real CSV
    (for example ``wait_for_status``) raise ``ResourceNotFoundError``.
    """

    def __init__(self, name: str, version: str, related_images: list[dict[str, str]]):
        self.name = name
        self.instance = SimpleNamespace(
            spec=SimpleNamespace(version=version, relatedImages=related_images),
            metadata=SimpleNamespace(annotations={}),
        )

    def wait_for_status(self, *args: Any, **kwargs: Any) -> None:
        raise ResourceNotFoundError(
            f"ClusterServiceVersion is not present for {self.name}; "
            "OLM v1 installs OpenShift Virtualization via ClusterExtension."
        )


def _related_image_entry(item: Any) -> dict[str, str]:
    """Normalize PackageManifest/CSV relatedImages entries to ``{name, image}``."""
    if isinstance(item, str):
        return {"name": item, "image": item}
    if isinstance(item, dict):
        image = item["image"]
        return {"name": item.get("name") or image, "image": image}
    image = item.image
    return {"name": getattr(item, "name", None) or image, "image": image}


def _related_images_from_package_manifests(admin_client: DynamicClient, cnv_version: str) -> list[dict[str, str]]:
    """Return relatedImages from a PackageManifest channel matching ``cnv_version``."""
    package_name = py_config["hco_cr_name"]
    marketplace_namespace = py_config["marketplace_namespace"]
    for resource_field in PackageManifest.get(
        client=admin_client,
        namespace=marketplace_namespace,
        field_selector=f"metadata.name={package_name}",
        raw=True,
    ):
        for channel in resource_field.status.channels or []:
            csv_desc = channel.currentCSVDesc
            if not csv_desc or csv_desc.version != cnv_version:
                continue
            related_images = csv_desc.relatedImages or []
            LOGGER.info(
                f"Using PackageManifest {package_name} channel {channel.name} "
                f"(version {cnv_version}) relatedImages ({len(related_images)} entries)."
            )
            return [_related_image_entry(item=item) for item in related_images]
    return []


def _related_images_from_deployments(admin_client: DynamicClient, namespace: str) -> list[dict[str, str]]:
    """Build a relatedImages-like list from live Deployment container images."""
    related_images: list[dict[str, str]] = []
    seen_images: set[str] = set()
    for deployment in utilities.infra.get_deployments(admin_client=admin_client, namespace=namespace):
        for container in deployment.instance.spec.template.spec.containers:
            image = container.image
            if image in seen_images:
                continue
            seen_images.add(image)
            related_images.append({"name": image, "image": image})
    LOGGER.info(f"Built {len(related_images)} relatedImages entries from Deployments in namespace {namespace}.")
    return related_images


def get_hco_operator_info_without_csv(admin_client: DynamicClient, hco_namespace: Namespace) -> HcoOperatorInfo:
    """Resolve HCO operator metadata when Subscription/CSV are absent (OLM v1).

    Prefers PackageManifest relatedImages for the installed HCO version; falls back
    to live Deployment images when no matching PackageManifest channel exists.

    Args:
        admin_client: Cluster admin client.
        hco_namespace: Namespace hosting the HyperConverged CR.

    Returns:
        Stand-in exposing CSV-like ``name`` / ``instance.spec`` fields used by fixtures.
    """
    cnv_version = get_hco_version(client=admin_client, hco_ns_name=hco_namespace.name)
    related_images = _related_images_from_package_manifests(admin_client=admin_client, cnv_version=cnv_version)
    if not related_images:
        LOGGER.warning(
            f"No PackageManifest relatedImages for CNV version {cnv_version}; "
            "falling back to Deployment images in the HCO namespace."
        )
        related_images = _related_images_from_deployments(
            admin_client=admin_client,
            namespace=hco_namespace.name,
        )
    return HcoOperatorInfo(
        name=f"kubevirt-hyperconverged-operator.v{cnv_version}",
        version=cnv_version,
        related_images=related_images,
    )


def get_installed_hco_csv(admin_client: DynamicClient, hco_namespace: Namespace) -> Any:
    """Return the installed HCO CSV (OLM v0) or a CSV-shaped stand-in (OLM v1).

    OLM v0: Subscription exists → return the installed ClusterServiceVersion.
    OLM v1: no Subscription/CSV (ClusterExtension install) → return HcoOperatorInfo
    with version from HCO status and relatedImages from PackageManifest (or Deployments).
    """
    subscription_name = py_config["hco_subscription"] or HCO_SUBSCRIPTION
    subscription = Subscription(
        client=admin_client,
        name=subscription_name,
        namespace=hco_namespace.name,
    )
    if subscription.exists:
        return utilities.infra.get_csv_by_name(
            csv_name=subscription.instance.status.installedCSV,
            admin_client=admin_client,
            namespace=hco_namespace.name,
        )

    LOGGER.info(
        f"Subscription {subscription_name} not found in {hco_namespace.name}; "
        "resolving HCO operator info without CSV (OLM v1)."
    )
    return get_hco_operator_info_without_csv(admin_client=admin_client, hco_namespace=hco_namespace)


def get_hco_version(client, hco_ns_name):
    """Get current hco version

    Args:
        client (DynamicClient): Dynamic client object
        hco_ns_name (str): hco namespace name

    Returns:
        str: hyperconverged operator version

    """
    return (
        utilities.infra
        .get_hyperconverged_resource(client=client, hco_ns_name=hco_ns_name)
        .instance.status.versions[0]
        .version
    )


def wait_for_hco_version(client, hco_ns_name, cnv_version):
    """Wait for hco version to get updated.

    Args:
        client (DynamicClient): Dynamic client object
        hco_ns_name (str): hco namespace name
        cnv_version (str): cnv version string that should match with current cnv version

    Returns:
        str: hco version string

    Raises:
        TimeoutExpiredError: if hco resource is not updated with expected version string

    """
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_30MIN,
        sleep=5,
        func=get_hco_version,
        client=client,
        hco_ns_name=hco_ns_name,
    )
    sample = None
    try:
        for sample in samples:
            if sample and sample == cnv_version:
                LOGGER.info(f"HCO version updated to {cnv_version}")
                return sample
    except TimeoutExpiredError:
        LOGGER.error(f"Expected HCO version: {cnv_version}, actual hco version: {sample}")
        raise


def disable_common_boot_image_import_hco_spec(
    admin_client: DynamicClient,
    hco_resource: HyperConverged,
    golden_images_namespace: Namespace,
    golden_images_data_import_crons: list[DataImportCron],
    exclude_data_source_names: Collection[str] | None = None,
) -> Iterator[None]:
    if hco_resource.instance.spec.workloadSources.enableCommonBootImageImport:
        update_common_boot_image_import_spec(
            hco_resource=hco_resource,
            enable=False,
        )
        wait_for_deleted_data_import_crons(data_import_crons=golden_images_data_import_crons)
        yield
        # Always enable enableCommonBootImageImport spec after test execution
        enable_common_boot_image_import_spec_wait_for_data_import_cron(
            hco_resource=hco_resource,
            admin_client=admin_client,
            namespace=golden_images_namespace,
            exclude_data_source_names=exclude_data_source_names,
        )
    else:
        yield


def enable_common_boot_image_import_spec_wait_for_data_import_cron(
    hco_resource: HyperConverged,
    admin_client: DynamicClient,
    namespace: Namespace,
    exclude_data_source_names: Collection[str] | None = None,
) -> None:
    hco_namespace = Namespace(client=admin_client, name=hco_resource.namespace)
    update_common_boot_image_import_spec(
        hco_resource=hco_resource,
        enable=True,
    )
    wait_for_at_least_one_auto_update_data_import_cron(admin_client=admin_client, namespace=namespace)
    wait_for_ssp_conditions(admin_client=admin_client, hco_namespace=hco_namespace)
    wait_for_hco_conditions(admin_client=admin_client, hco_namespace=hco_namespace)
    assert verify_boot_sources_reimported(
        admin_client=admin_client,
        namespace=namespace.name,
        consecutive_checks_count=1,
        exclude_data_source_names=exclude_data_source_names,
    )


def update_common_boot_image_import_spec(hco_resource, enable):
    def _wait_for_spec_update(_hco_resource, _enable):
        LOGGER.info(f"Wait for HCO {ENABLE_COMMON_BOOT_IMAGE_IMPORT} spec to be set to {_enable}.")
        try:
            for sample in TimeoutSampler(
                wait_timeout=TIMEOUT_2MIN,
                sleep=5,
                func=lambda: _hco_resource.instance.spec.workloadSources.enableCommonBootImageImport == _enable,
            ):
                if sample:
                    return
        except TimeoutExpiredError:
            LOGGER.error(f"{ENABLE_COMMON_BOOT_IMAGE_IMPORT} was not updated to {_enable}")
            raise

    editor = ResourceEditor(
        patches={hco_resource: {"spec": {"workloadSources": {ENABLE_COMMON_BOOT_IMAGE_IMPORT: enable}}}},
    )
    editor.update(backup_resources=True)
    _wait_for_spec_update(_hco_resource=hco_resource, _enable=enable)


def get_hco_namespace(admin_client, namespace="openshift-cnv"):
    hco_ns = Namespace(client=admin_client, name=namespace)
    if hco_ns.exists:
        return hco_ns
    raise ResourceNotFoundError(f"Namespace: {namespace} not found.")


def get_json_patch_annotation_values(component, path, value=None, op="add"):
    component_dict = HCO_JSONPATCH_ANNOTATION_COMPONENT_DICT[component]
    return {
        f"{component_dict['api_group_prefix']}.{Resource.ApiGroup.KUBEVIRT_IO}/jsonpatch": json.dumps([
            {
                "op": op,
                "path": f"/spec/{component_dict.get('config', '')}{path}",
                "value": value,
            },
        ]),
    }


def hco_cr_jsonpatch_annotations_dict(component, path, value=None, op="add"):
    # https://github.com/kubevirt/hyperconverged-cluster-operator/blob/main/docs/cluster-configuration.md#jsonpatch-annotations
    return {
        "metadata": {
            "annotations": get_json_patch_annotation_values(component=component, path=path, value=value, op=op),
        },
    }


@contextmanager
def update_hco_annotations(
    admin_client,
    resource,
    path,
    value=None,
    overwrite_patches=False,
    component="kubevirt",
    op="add",
    resource_list=None,
):
    """Update jsonpatch annotation in HCO CR.

    Args:
        admin_client (DynamicClient): Kubernetes admin client
        resource (HyperConverged): HCO resource object
        path (str): key path in KubeVirt CR
        value (any): key value
        overwrite_patches (bool): if True - overwrites existing jsonpatch annotation/s
        component (str): component getting json patched
        op (str): operation string
        resource_list(list): list of resources that we should wait for reconciliation after restore

    """
    if not resource_list:
        resource_list = [KubeVirt]
    jsonpatch_key = (
        f"{HCO_JSONPATCH_ANNOTATION_COMPONENT_DICT[component]['api_group_prefix']}."
        f"{Resource.ApiGroup.KUBEVIRT_IO}/jsonpatch"
    )
    resource_existing_jsonpatch_annotation = resource.instance.metadata.get("annotations", {}).get(jsonpatch_key)
    hco_config_jsonpath_dict = hco_cr_jsonpatch_annotations_dict(
        component=component,
        path=path,
        value=value,
        op=op,
    )
    # Avoid overwriting existing jsonpatch annotations
    # example:
    # '[{"op": "add", "path": "/spec/configuration/machineType", "value": "pc-q35-rhel8.4.0"},
    # {"op": "add", "path": "/spec/configuration/cpuModel", "value": "Haswell-noTSX"}]]'
    if resource_existing_jsonpatch_annotation and not overwrite_patches:
        try:
            existing_patches = json.loads(resource_existing_jsonpatch_annotation)
        except json.JSONDecodeError, TypeError:
            LOGGER.warning(
                f"Existing jsonpatch annotation for key {jsonpatch_key!r} is not valid JSON "
                f"({resource_existing_jsonpatch_annotation!r}); ignoring and overwriting.",
            )
            existing_patches = None
        if isinstance(existing_patches, list) and existing_patches:
            hco_annotations_dict = hco_config_jsonpath_dict["metadata"]["annotations"]
            hco_annotations_dict[jsonpatch_key] = json.dumps(
                existing_patches + json.loads(hco_annotations_dict[jsonpatch_key])
            )
        elif existing_patches is not None and not isinstance(existing_patches, list):
            LOGGER.warning(
                f"Existing jsonpatch annotation for key {jsonpatch_key!r} is not a list "
                f"(got {type(existing_patches).__name__!r}); ignoring and overwriting.",
            )

    with ResourceEditorValidateHCOReconcile(
        admin_client=admin_client,
        patches={resource: hco_config_jsonpath_dict},
        list_resource_reconcile=resource_list,
        wait_for_reconcile_post_update=True,
    ):
        yield


def is_hco_tainted(admin_client, hco_namespace):
    hco = utilities.infra.get_hyperconverged_resource(
        client=admin_client,
        hco_ns_name=hco_namespace,
    )
    return [condition for condition in hco.instance.status.conditions if condition["type"] == "TaintedConfiguration"]


def wait_for_auto_boot_config_stabilization(admin_client, hco_namespace):
    wait_for_ssp_conditions(admin_client=admin_client, hco_namespace=hco_namespace)
    wait_for_hco_conditions(admin_client=admin_client, hco_namespace=hco_namespace)


def update_hco_templates_spec(
    admin_client,
    hco_namespace,
    hyperconverged_resource,
    updated_template,
    custom_datasource_name=None,
    golden_images_namespace=None,
):
    with ResourceEditorValidateHCOReconcile(
        admin_client=admin_client,
        patches={
            hyperconverged_resource: {
                "spec": {"workloadSources": {SSP_CR_COMMON_TEMPLATES_LIST_KEY_NAME: [updated_template]}},
            },
        },
        list_resource_reconcile=[SSP, CDI],
        wait_for_reconcile_post_update=True,
    ):
        wait_for_auto_boot_config_stabilization(admin_client=admin_client, hco_namespace=hco_namespace)
        yield updated_template
    # delete the datasource associated with custom template that was created earlier, as it won't be cleaned up
    # otherwise
    if custom_datasource_name:
        DataSource(
            client=admin_client,
            name=custom_datasource_name,
            namespace=golden_images_namespace.name,
        ).clean_up()


@contextmanager
def enabled_aaq_in_hco(client, hco_namespace, hyperconverged_resource, enable_acrq_support=False):
    application_aware_config = {"enable": True}
    if enable_acrq_support:
        application_aware_config["allowApplicationAwareClusterResourceQuota"] = True
    patches = {
        hyperconverged_resource: {"spec": {"deployment": {"applicationAwareConfig": application_aware_config}}},
    }

    with ResourceEditorValidateHCOReconcile(
        patches=patches,
        list_resource_reconcile=[KubeVirt],
        wait_for_reconcile_post_update=True,
        admin_client=client,
    ):
        yield
    # need to wait when all AAQ system pods removed
    samples = TimeoutSampler(
        wait_timeout=TIMEOUT_5MIN,
        sleep=TIMEOUT_5SEC,
        func=utilities.infra.get_pod_by_name_prefix,
        client=client,
        pod_prefix="aaq-(controller|server)",
        namespace=hco_namespace.name,
        get_all=True,
    )
    sample = None
    try:
        for sample in samples:
            if not sample:
                break
    except TimeoutExpiredError:
        LOGGER.error(f"Some AAQ pods still present: {sample}")
        raise
    except NotFoundError, ResourceNotFoundError:
        LOGGER.info("AAQ system PODs removed.")


def get_hco_feature_gates(hco: HyperConverged) -> list[dict[str, str]]:
    """Return the live HCO spec.featureGates list.

    Args:
        hco: HyperConverged resource to read.

    Returns:
        The feature-gates list. Missing or null is treated as an empty list (phase defaults).

    Raises:
        TypeError: If spec.featureGates is present but not a list (for example a v1beta1 dict).
    """
    gates = hco.instance.to_dict()["spec"].get("featureGates")
    if gates is None:
        return []
    if not isinstance(gates, list):
        raise TypeError(f"spec.featureGates must be a list, got {type(gates).__name__}: {gates}")
    return gates


def parse_hco_fg_phases(admin_client: DynamicClient) -> dict[str, str]:
    """Discover feature-gate lifecycle phases from the v1 HCO CRD description.

    Args:
        admin_client: Dynamic client used to read the HyperConverged CRD.

    Returns:
        Map of gate name to lower-cased phase (alpha, beta, deprecated).

    Raises:
        ValueError: If no phases are parsed (the CRD description format likely changed).
    """
    crd = CustomResourceDefinition(client=admin_client, name=f"hyperconvergeds.{Resource.ApiGroup.HCO_KUBEVIRT_IO}")
    versions = crd.instance.to_dict()["spec"]["versions"]
    v1_version = next(version for version in versions if version["name"] == Resource.ApiVersion.V1)
    description = v1_version["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]["featureGates"].get(
        "description", ""
    )
    gate_list = description.split(_FG_LIST_HEADER, 1)[-1] if _FG_LIST_HEADER in description else ""
    phases = {name: phase.lower() for name, phase in _FG_PHASE_RE.findall(gate_list)}
    if not phases:
        raise ValueError(
            "Failed to parse feature gate phases from the HCO CRD; "
            "the featureGates description format may have changed."
        )
    return phases


def is_feature_gate_enabled(hco_resource: HyperConverged, name: str) -> bool:
    """Return whether a feature gate is effectively enabled on the HCO CR.

    A list entry wins: omitted ``state`` is Enabled. An absent gate uses its CRD
    lifecycle-phase default (beta enabled; alpha/deprecated disabled).

    Args:
        hco_resource: HyperConverged resource to read.
        name: Feature gate name.

    Returns:
        True if the gate is enabled (explicitly or by phase default).

    Raises:
        KeyError: If the gate is absent from the CR and unknown in the CRD.
        ValueError: If the CRD phase string is not a known lifecycle phase.
    """
    for entry in get_hco_feature_gates(hco=hco_resource):
        if entry.get("name") == name:
            return entry.get("state", "Enabled") != "Disabled"

    phases = parse_hco_fg_phases(admin_client=hco_resource.client)
    if name not in phases:
        raise KeyError(f"Feature gate {name!r} not found in HCO CRD definitions.")

    phase = phases[name]
    if phase in _FG_ENABLED_PHASES:
        return True
    if phase in _FG_DISABLED_PHASES:
        return False
    raise ValueError(f"Unknown feature gate phase {phase!r} for {name!r}.")


def hco_feature_gates_patch(
    hco_resource: HyperConverged,
    enable: list[str] | None = None,
    disable: list[str] | None = None,
) -> dict[str, Any]:
    """Build a merge-patch for HCO spec.featureGates preserving existing gates.

    Args:
        hco_resource: HyperConverged resource whose current list is merged.
        enable: Gate names to enable (``state`` omitted).
        disable: Gate names to disable (``state: Disabled``).

    Returns:
        Patch dict of the form ``{"spec": {"featureGates": [...]}}``.

    Raises:
        ValueError: If both enable and disable are empty.
    """
    deltas = {name: True for name in enable or []}
    deltas.update({name: False for name in disable or []})

    if not deltas:
        raise ValueError("At least one gate must be passed to enable or disable.")

    merged = [dict(entry) for entry in get_hco_feature_gates(hco=hco_resource) if entry.get("name") not in deltas]
    merged.extend(
        {"name": name} if enabled else {"name": name, "state": "Disabled"} for name, enabled in deltas.items()
    )
    return {"spec": {FEATURE_GATES: merged}}
