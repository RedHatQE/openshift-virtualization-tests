"""Auto-fill optional suite-level cluster tags from a connected cluster.

Queries the OpenShift cluster for the thirteen optional suite-level tags
carried by the JUnit XML report: ``cnv_xy_version``, ``cnv_version``,
``hco_bundle_version``, ``ocp_version``, ``cnv_channel``, ``iib_image``,
``cluster``, ``cluster_domain``, ``cluster_id``, ``storage_class``,
``cni``, ``ip_stack``, and ``arch``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from re import compile as compile_pattern
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from kubernetes.client.exceptions import ApiException
from kubernetes.config import ConfigException
from kubernetes.dynamic.exceptions import ResourceNotFoundError
from ocp_resources.catalog_source import CatalogSource
from ocp_resources.exceptions import ExecOnPodError
from ocp_resources.hyperconverged import HyperConverged
from ocp_resources.installplan import InstallPlan
from ocp_resources.network_config_openshift_io import Network as ClusterNetwork
from ocp_resources.node import Node
from ocp_resources.pod import Pod
from ocp_resources.subscription import Subscription
from simple_logger.logger import get_logger
from urllib3.exceptions import HTTPError
from websocket import WebSocketException
from yaml import YAMLError

from scripts.manual_tests_reporter.junit_report import derive_cnv_xy_version
from utilities.cluster import cache_admin_client
from utilities.constants.namespaces import NamespacesNames
from utilities.infra import get_clusterversion, get_infrastructure
from utilities.storage import get_default_storage_class

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

LOGGER = get_logger(name=__name__)

_OCI_IMAGE_REF_RE = compile_pattern(
    pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]+)?(?:/[A-Za-z0-9._-]+)+(?:[:@][A-Za-z0-9._:-]+)?$"
)
_POD_EXEC_TIMEOUT_SECONDS = 30


@dataclass
class ClusterAttributes:
    """Optional suite-level cluster tags auto-filled from a connected cluster.

    Attributes:
        cnv_xy_version: CNV X.Y version derived from ``cnv_version`` (e.g., ``"4.20"``).
        cnv_version: Full CNV version from the HyperConverged CR (e.g., ``"4.20.2"``).
        hco_bundle_version: HCO bundle version from skopeo image labels (e.g., ``"v5.1.0.rhel9-72"``).
        ocp_version: OpenShift version from ClusterVersion (e.g., ``"4.20.5"``).
        cnv_channel: CNV Subscription channel (e.g., ``"stable"``, ``"nightly"``).
        iib_image: IIB catalog image when installed from an IIB CatalogSource.
        cluster: Cluster infrastructure name (e.g., ``"bm15a-tlv2"``).
        cluster_domain: Cluster base domain extracted from ``apiServerURL``.
        cluster_id: Cluster infrastructure name matching ``cluster``.
        storage_class: Default storage class name (e.g., ``"ocs-storagecluster-ceph-rbd"``).
        cni: Cluster network plugin (e.g., ``"OVNKubernetes"``).
        ip_stack: Cluster IP family stack (``"ipv4"``, ``"ipv6"``, or ``"dual"``).
        arch: Cluster node CPU architecture (e.g., ``"amd64"`` or ``"multi"``).
    """

    cnv_xy_version: str | None = None
    cnv_version: str | None = None
    hco_bundle_version: str | None = None
    ocp_version: str | None = None
    cnv_channel: str | None = None
    iib_image: str | None = None
    cluster: str | None = None
    cluster_domain: str | None = None
    cluster_id: str | None = None
    storage_class: str | None = None
    cni: str | None = None
    ip_stack: str | None = None
    arch: str | None = None


def _extract_domain_from_api_url(api_url: str) -> str | None:
    """Extract the cluster base domain from an OpenShift API server URL.

    Strips a leading ``"api."`` prefix and, when three or more dot-separated
    labels remain, strips the leading cluster-name label so
    ``"https://api.rnetser-test.itup.cnv-qe.rhood.us:6443"`` resolves to
    ``"itup.cnv-qe.rhood.us"``.

    Args:
        api_url: API server URL (e.g., ``"https://api.cluster.example.com:6443"``).

    Returns:
        The cluster base domain, or None if no valid hostname can be parsed.
    """
    try:
        hostname = urlparse(url=api_url).hostname
    except ValueError:
        return None
    if not hostname:
        return None
    host = hostname.strip()
    if not host:
        return None
    stripped_host = host.rstrip(".")
    if not stripped_host:
        return None
    try:
        ip_address(address=stripped_host)
    except ValueError:
        pass
    else:
        return None
    host = host.removeprefix("api.").rstrip(".")
    if not host:
        return None
    parts = host.split(".")
    if any(not label for label in parts):
        return None
    if len(parts) >= 3:
        return ".".join(parts[1:])
    return host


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


def _get_hco_bundle_version(client: DynamicClient, installed_csv: str) -> str | None:
    """Resolve the HCO bundle version by inspecting its bundle image via skopeo.

    Finds the InstallPlan bundle lookup matching ``installed_csv`` and runs
    ``skopeo inspect`` inside a running ``machine-config-daemon`` pod to read
    the image's ``version`` and ``release`` labels.

    Args:
        client: Privileged Kubernetes dynamic client.
        installed_csv: Installed ClusterServiceVersion identifier from the HCO
            Subscription status.

    Returns:
        Bundle version string in ``"<version>-<release>"`` format (e.g.
        ``"v5.1.0.rhel9-72"``), or None if it could not be determined.
    """
    try:
        bundle_image: str | None = None
        for install_plan in InstallPlan.get(client=client, namespace=NamespacesNames.OPENSHIFT_CNV):
            status = getattr(install_plan.instance, "status", None)
            bundle_lookups = getattr(status, "bundleLookups", None) or ()
            for lookup in bundle_lookups:
                identifier = (
                    lookup.get("identifier") if isinstance(lookup, Mapping) else getattr(lookup, "identifier", None)
                )
                if identifier == installed_csv:
                    candidate = lookup.get("path") if isinstance(lookup, Mapping) else getattr(lookup, "path", None)
                    if isinstance(candidate, str) and _OCI_IMAGE_REF_RE.fullmatch(string=candidate):
                        bundle_image = candidate
                        break
            if bundle_image is not None:
                break

        if not bundle_image:
            LOGGER.warning(f"No valid InstallPlan bundle lookup found for {installed_csv}")
            return None

        daemon_pod: Pod | None = None
        for pod in Pod.get(
            client=client,
            namespace="openshift-machine-config-operator",
            label_selector="k8s-app=machine-config-daemon",
        ):
            status = getattr(pod.instance, "status", None)
            if getattr(status, "phase", None) == "Running":
                daemon_pod = pod
                break

        if daemon_pod is None:
            LOGGER.warning(f"No Running machine-config-daemon pod found to inspect HCO bundle for {installed_csv}")
            return None

        output = daemon_pod.execute(
            command=[
                "chroot",
                "/rootfs",
                "skopeo",
                "inspect",
                "--authfile=/var/lib/kubelet/config.json",
                "--no-tags",
                '--format={{ if and .Labels.version .Labels.release }}{{ printf "%s-%s" .Labels.version .Labels.release }}{{ end }}',
                "--",
                f"docker://{bundle_image}",
            ],
            timeout=_POD_EXEC_TIMEOUT_SECONDS,
            container="machine-config-daemon",
        ).strip()
        if not output or "<no value>" in output or "\n" in output or output.startswith("-") or output.endswith("-"):
            LOGGER.warning(f"Unexpected skopeo bundle version output for {installed_csv}: {output!r}")
            return None
        return output
    except (
        ExecOnPodError,
        OSError,
        WebSocketException,
        ApiException,
        HTTPError,
        ResourceNotFoundError,
        AttributeError,
        KeyError,
        TypeError,
    ) as exc:
        LOGGER.warning(f"Failed to get HCO bundle version for {installed_csv}: {exc}")
        return None


def get_cluster_attributes(include_hco_bundle_version: bool = True) -> ClusterAttributes:
    """Query the connected OpenShift cluster for optional suite-level tags.

    Args:
        include_hco_bundle_version: Whether to resolve ``hco_bundle_version``
            by inspecting the InstallPlan bundle image via a
            ``machine-config-daemon`` pod. Set to ``False`` when the caller
            already has an explicit override.

    Returns:
        ClusterAttributes with as many fields filled as possible.
        Fields that could not be determined are left as None.

    Note:
        Each query catches AttributeError/KeyError/IndexError/TypeError on
        purpose: CR ``status`` and ``spec`` shapes vary with cluster state
        (including empty HCO ``status.versions`` lists), so these are
        remote-data conditions here, not programming errors. Connection
        failures (ConfigException/ApiException/HTTPError) and MCD pod-exec
        failures (ExecOnPodError/OSError/WebSocketException) are likewise
        expected when running without a reachable cluster or healthy daemon
        pod.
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

    # CNV channel, optional IIB catalog image, and HCO bundle version from Subscription
    installed_csv: str | None = None
    catalog_source_name: str | None = None
    catalog_source_namespace: str | None = None
    try:
        for subscription in Subscription.get(client=client, namespace=NamespacesNames.OPENSHIFT_CNV):
            spec = getattr(subscription.instance, "spec", None)
            if getattr(spec, "name", None) != "kubevirt-hyperconverged":
                continue
            channel = getattr(spec, "channel", None)
            if isinstance(channel, str) and channel.strip():
                attrs.cnv_channel = channel.strip()
            source = getattr(spec, "source", None)
            source_ns = getattr(spec, "sourceNamespace", None)
            if isinstance(source, str) and source.strip() and isinstance(source_ns, str) and source_ns.strip():
                catalog_source_name = source.strip()
                catalog_source_namespace = source_ns.strip()
            status = getattr(subscription.instance, "status", None)
            csv_value = getattr(status, "installedCSV", None)
            if isinstance(csv_value, str) and csv_value.strip():
                installed_csv = csv_value.strip()
            break
    except (AttributeError, KeyError, TypeError, ApiException, HTTPError, ResourceNotFoundError) as exc:
        LOGGER.warning(f"Failed to get CNV Subscription details: {exc}")

    if catalog_source_name and catalog_source_namespace:
        try:
            catalog_source = CatalogSource(
                client=client,
                name=catalog_source_name,
                namespace=catalog_source_namespace,
            )
            if catalog_source.exists:
                image = catalog_source.instance.spec.image
                if isinstance(image, str) and image.strip():
                    stripped_image = image.strip()
                    lower_image = stripped_image.lower()
                    if "/iib:" in lower_image or "/iib@" in lower_image:
                        attrs.iib_image = stripped_image
        except (AttributeError, KeyError, TypeError, ApiException, HTTPError, ResourceNotFoundError) as exc:
            LOGGER.warning(f"Failed to get CatalogSource image for {catalog_source_name}: {exc}")

    if include_hco_bundle_version and installed_csv:
        attrs.hco_bundle_version = _get_hco_bundle_version(client=client, installed_csv=installed_csv)
        if attrs.hco_bundle_version and not attrs.cnv_xy_version:
            attrs.cnv_xy_version = derive_cnv_xy_version(cnv_version=attrs.hco_bundle_version)

    # OpenShift version from ClusterVersion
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

    # Cluster infrastructure name (used for both cluster and cluster_id) and base domain
    try:
        infra_instance = get_infrastructure(admin_client=client).instance
    except (AttributeError, KeyError, TypeError, ApiException, HTTPError, ResourceNotFoundError) as exc:
        LOGGER.warning(f"Failed to get cluster Infrastructure resource: {exc}")
        infra_instance = None

    if infra_instance is not None:
        try:
            infra_name = infra_instance.status.infrastructureName or None
            attrs.cluster = infra_name
            attrs.cluster_id = infra_name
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
        "hco_bundle_version": cluster_attrs.hco_bundle_version,
        "ocp_version": cluster_attrs.ocp_version,
        "cnv_channel": cluster_attrs.cnv_channel,
        "iib_image": cluster_attrs.iib_image,
        "cluster": cluster_attrs.cluster,
        "cluster_domain": cluster_attrs.cluster_domain,
        "cluster_id": cluster_attrs.cluster_id,
        "storage_class": cluster_attrs.storage_class,
        "cni": cluster_attrs.cni,
        "ip_stack": cluster_attrs.ip_stack,
        "arch": cluster_attrs.arch,
    }
    return {key: value.strip() for key, value in mapping.items() if value and value.strip()}
