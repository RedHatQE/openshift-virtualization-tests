# Co-authored-by: Claude <noreply@anthropic.com>
"""Auto-fill optional suite-level cluster tags from a connected cluster.

Queries the OpenShift cluster for the ten optional suite-level tags
carried by the JUnit XML report: ``cnv_xy_version``, ``cnv_version``,
``ocp_version``, ``cluster``, ``cluster_domain``, ``cluster_id``,
``storage_class``, ``cni``, ``ip_stack``, and ``arch``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from ipaddress import ip_network
from urllib.parse import urlparse

from kubernetes.client.exceptions import ApiException
from kubernetes.config import ConfigException
from kubernetes.dynamic.exceptions import ResourceNotFoundError
from ocp_resources.hyperconverged import HyperConverged
from ocp_resources.network_config_openshift_io import Network as ClusterNetwork
from ocp_resources.node import Node
from simple_logger.logger import get_logger
from urllib3.exceptions import HTTPError
from yaml import YAMLError

from scripts.manual_tests_reporter.junit_report import derive_cnv_xy_version
from utilities.cluster import cache_admin_client
from utilities.constants.namespaces import NamespacesNames
from utilities.infra import get_clusterversion, get_infrastructure
from utilities.storage import get_default_storage_class

LOGGER = get_logger(name=__name__)


@dataclass
class ClusterAttributes:
    """Optional suite-level cluster tags auto-filled from a connected cluster.

    Attributes:
        cnv_version: Full CNV version from the HyperConverged CR (e.g., ``"4.20.2"``).
        cnv_xy_version: CNV X.Y version derived from ``cnv_version`` (e.g., ``"4.20"``).
        ocp_version: OpenShift version from ClusterVersion (e.g., ``"4.20.5"``).
        cluster: Cluster infrastructure name (e.g., ``"bm15a-tlv2"``).
        cluster_domain: Cluster base domain extracted from ``apiServerURL``.
        cluster_id: Cluster UUID from ClusterVersion ``spec.clusterID``.
        storage_class: Default storage class name (e.g., ``"ocs-storagecluster-ceph-rbd"``).
        cni: Cluster network plugin (e.g., ``"OVNKubernetes"``).
        ip_stack: Cluster IP family stack (``"ipv4"``, ``"ipv6"``, or ``"dual"``).
        arch: Cluster node CPU architecture (e.g., ``"amd64"`` or ``"multi"``).
    """

    cnv_version: str | None = None
    cnv_xy_version: str | None = None
    ocp_version: str | None = None
    cluster: str | None = None
    cluster_domain: str | None = None
    cluster_id: str | None = None
    storage_class: str | None = None
    cni: str | None = None
    ip_stack: str | None = None
    arch: str | None = None


def _extract_domain_from_api_url(api_url: str) -> str | None:
    """Extract the cluster base domain from an OpenShift API server URL.

    Args:
        api_url: API server URL (e.g., ``"https://api.cluster.example.com:6443"``).

    Returns:
        The cluster base domain with any leading ``"api."`` stripped, or
        None if no valid hostname can be parsed.
    """
    try:
        hostname = urlparse(url=api_url).hostname
    except ValueError:
        return None
    if not hostname:
        return None
    return hostname.removeprefix("api.") or None


def _derive_ip_stack(cluster_networks: object) -> str | None:
    """Derive the cluster IP stack from ``spec.clusterNetwork`` CIDR entries.

    Args:
        cluster_networks: Sequence of cluster network entries carrying ``cidr``.

    Returns:
        ``"ipv4"``, ``"ipv6"``, or ``"dual"``, or None if no valid CIDRs
        were present.
    """
    if not isinstance(cluster_networks, Iterable) or isinstance(cluster_networks, (str, bytes)):
        return None

    versions: set[int] = set()
    for entry in cluster_networks:
        cidr = entry.get("cidr") if isinstance(entry, Mapping) else getattr(entry, "cidr", None)
        if not isinstance(cidr, str) or not cidr:
            continue
        try:
            versions.add(ip_network(address=cidr, strict=False).version)
        except ValueError:
            continue

    if versions == {4}:
        return "ipv4"
    if versions == {6}:
        return "ipv6"
    if versions == {4, 6}:
        return "dual"
    return None


def get_cluster_attributes() -> ClusterAttributes:
    """Query the connected OpenShift cluster for optional suite-level tags.

    Returns:
        ClusterAttributes with as many fields filled as possible.
        Fields that could not be determined are left as None.

    Note:
        Each query catches AttributeError/KeyError/IndexError/TypeError on
        purpose: CR ``status`` and ``spec`` shapes vary with cluster state
        (including empty HCO ``status.versions`` lists), so these are
        remote-data conditions here, not programming errors. Connection
        failures (ConfigException/ApiException/HTTPError) are likewise
        expected when running without a reachable cluster.
    """
    attrs = ClusterAttributes()

    try:
        # Cluster-wide attribute auto-fill requires a cluster-scoped admin client;
        # correctness requires it here (read-only status queries, no per-test client reuse).
        client = cache_admin_client()
    except (OSError, AttributeError, TypeError, ConfigException, ApiException, HTTPError, YAMLError) as exc:
        LOGGER.warning(f"Failed to connect to cluster: {exc}")
        return attrs

    # CNV version (and derived X.Y) from HyperConverged CR.
    # utilities.hco.get_hco_version is not reused here because it depends on
    # pytest_testconfig (py_config["hco_cr_name"], unavailable in a standalone
    # CLI run without --tc-file) and uses ensure_exists=True rather than
    # skipping silently when CNV is not installed.
    try:
        hco = HyperConverged(
            client=client,
            namespace=NamespacesNames.OPENSHIFT_CNV,
            name="kubevirt-hyperconverged",
        )
        if hco.exists:
            attrs.cnv_version = hco.instance.status.versions[0].version or None
    except (AttributeError, KeyError, IndexError, TypeError, ApiException, HTTPError, ResourceNotFoundError) as exc:
        LOGGER.warning(f"Failed to get CNV version from HyperConverged CR: {exc}")

    if attrs.cnv_version:
        attrs.cnv_xy_version = derive_cnv_xy_version(cnv_version=attrs.cnv_version)

    # OpenShift version and cluster UUID from ClusterVersion
    try:
        cluster_version = get_clusterversion(client=client)
        cv_instance = cluster_version.instance if cluster_version is not None else None
    except (AttributeError, KeyError, TypeError, ApiException, HTTPError, ResourceNotFoundError) as exc:
        LOGGER.warning(f"Failed to get ClusterVersion resource: {exc}")
        cv_instance = None

    if cv_instance is not None:
        try:
            attrs.ocp_version = cv_instance.status.desired.version or None
        except (AttributeError, KeyError, TypeError) as exc:
            LOGGER.warning(f"Failed to get OCP version from ClusterVersion: {exc}")

        try:
            attrs.cluster_id = cv_instance.spec.clusterID or None
        except (AttributeError, KeyError, TypeError) as exc:
            LOGGER.warning(f"Failed to get cluster ID from ClusterVersion: {exc}")

    # Cluster infrastructure name and base domain
    try:
        infra_instance = get_infrastructure(admin_client=client).instance
    except (AttributeError, KeyError, TypeError, ApiException, HTTPError, ResourceNotFoundError) as exc:
        LOGGER.warning(f"Failed to get cluster Infrastructure resource: {exc}")
        infra_instance = None

    if infra_instance is not None:
        try:
            attrs.cluster = infra_instance.status.infrastructureName or None
        except (AttributeError, KeyError, TypeError) as exc:
            LOGGER.warning(f"Failed to get cluster infrastructure name: {exc}")

        try:
            api_url = infra_instance.status.apiServerURL
            if isinstance(api_url, str) and api_url:
                attrs.cluster_domain = _extract_domain_from_api_url(api_url=api_url)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            LOGGER.warning(f"Failed to get cluster domain from apiServerURL: {exc}")

    # Default storage class
    try:
        default_sc = get_default_storage_class(client=client)
        attrs.storage_class = default_sc.name if default_sc else None
    except (AttributeError, KeyError, TypeError, ValueError, ApiException, HTTPError, ResourceNotFoundError) as exc:
        LOGGER.warning(f"Failed to get default storage class: {exc}")

    # Cluster network plugin (cni) and IP stack (ip_stack)
    try:
        network_instance = ClusterNetwork(client=client, name="cluster").instance
    except (AttributeError, KeyError, ApiException, HTTPError, NotImplementedError, ResourceNotFoundError) as exc:
        LOGGER.warning(f"Failed to get cluster network info: {exc}")
    else:
        try:
            attrs.cni = network_instance.status.networkType or None
        except (AttributeError, KeyError, TypeError) as exc:
            LOGGER.warning(f"Failed to get cluster CNI type: {exc}")

        try:
            attrs.ip_stack = _derive_ip_stack(cluster_networks=network_instance.spec.clusterNetwork)
        except (AttributeError, KeyError, TypeError) as exc:
            LOGGER.warning(f"Failed to get cluster IP stack: {exc}")

    # Cluster CPU architecture (prefer workers, fall back to all nodes when no worker-labeled nodes exist)
    try:
        worker_archs: set[str] = set()
        all_archs: set[str] = set()
        for node in Node.get(client=client):
            labels = node.labels or {}
            arch_value = labels.get("kubernetes.io/arch")
            if isinstance(arch_value, str) and arch_value.strip():
                stripped_arch = arch_value.strip()
                all_archs.add(stripped_arch)
                if "node-role.kubernetes.io/worker" in labels:
                    worker_archs.add(stripped_arch)
        selected_archs = worker_archs or all_archs
        if len(selected_archs) == 1:
            attrs.arch = next(iter(selected_archs))
        elif len(selected_archs) > 1:
            attrs.arch = "multi"
    except (AttributeError, TypeError, ApiException, HTTPError, ResourceNotFoundError) as exc:
        LOGGER.warning(f"Failed to get cluster architecture from nodes: {exc}")

    LOGGER.info(f"Cluster attributes: {attrs}")
    return attrs


def cluster_attributes_to_tags(cluster_attrs: ClusterAttributes) -> dict[str, str]:
    """Convert cluster attributes to a suite-level tag dictionary.

    Args:
        cluster_attrs: Attributes from the connected cluster.

    Returns:
        Dictionary of tag keys to values, excluding None and empty entries.
    """
    mapping: dict[str, str | None] = {
        "cnv_xy_version": cluster_attrs.cnv_xy_version,
        "cnv_version": cluster_attrs.cnv_version,
        "ocp_version": cluster_attrs.ocp_version,
        "cluster": cluster_attrs.cluster,
        "cluster_domain": cluster_attrs.cluster_domain,
        "cluster_id": cluster_attrs.cluster_id,
        "storage_class": cluster_attrs.storage_class,
        "cni": cluster_attrs.cni,
        "ip_stack": cluster_attrs.ip_stack,
        "arch": cluster_attrs.arch,
    }
    return {key: value.strip() for key, value in mapping.items() if value and value.strip()}
