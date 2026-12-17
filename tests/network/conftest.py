"""
Pytest conftest file for CNV network tests
"""

import logging
from collections.abc import Generator

import pytest
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import ResourceNotFoundError
from ocp_resources.hyperconverged import HyperConverged
from ocp_resources.kubevirt import KubeVirt
from ocp_resources.namespace import Namespace
from ocp_resources.network_config_openshift_io import Network
from ocp_resources.performance_profile import PerformanceProfile
from ocp_resources.pod import Pod
from timeout_sampler import TimeoutExpiredError

from libs.net.cluster import ipv4_supported_cluster, ipv6_supported_cluster
from utilities.constants.components import CLUSTER, CLUSTER_NETWORK_ADDONS_OPERATOR, VIRT_HANDLER
from utilities.constants.hco import HCO_DEFAULT_CPU_MODEL_KEY
from utilities.constants.namespaces import NamespacesNames
from utilities.exceptions import ClusterSanityError
from utilities.hco import ResourceEditorValidateHCOReconcile
from utilities.infra import (
    get_deployment_by_name,
    wait_for_pods_running,
)
from utilities.network import (
    get_cluster_cni_type,
)
from utilities.pytest_utils import exit_pytest_execution

LOGGER = logging.getLogger(__name__)
ISTIO_SYSTEM_DEFAULT_NS = "istio-system"


def get_index_number():
    num = 1
    while True:
        yield num
        num += 1


@pytest.fixture(scope="session")
def index_number():
    return get_index_number()


@pytest.fixture(scope="session")
def virt_handler_pod(admin_client):
    for pod in Pod.get(
        client=admin_client,
        label_selector=f"{Pod.ApiGroup.KUBEVIRT_IO}={VIRT_HANDLER}",
    ):
        return pod

    raise ResourceNotFoundError(f"No {VIRT_HANDLER} Pod found.")


@pytest.fixture(scope="module")
def ipv6_primary_interface_cloud_init_data() -> dict[str, dict] | None:
    if ipv6_supported_cluster():
        return {
            "ethernets": {
                "eth0": {
                    "addresses": ["fd10:0:2::2/120"],
                    "gateway6": "fd10:0:2::1",
                    "dhcp4": ipv4_supported_cluster(),
                    "dhcp6": False,
                },
            },
        }
    return None


@pytest.fixture(scope="session")
def istio_system_namespace(admin_client):
    return Namespace(name=ISTIO_SYSTEM_DEFAULT_NS, client=admin_client).exists


@pytest.fixture(scope="module")
def sriov_workers_node1(sriov_workers):
    """
    Get first worker nodes with SR-IOV capabilities
    """
    return sriov_workers[0]


@pytest.fixture(scope="class")
def sriov_workers_node2(sriov_workers):
    """
    Get second worker nodes with SR-IOV capabilities
    """
    return sriov_workers[1]


@pytest.fixture(scope="session")
def cluster_network_mtu(admin_client):
    network_resource = Network(name=CLUSTER, client=admin_client)
    if not network_resource.exists:
        raise ResourceNotFoundError(f"{CLUSTER} Network resource not found.")

    return network_resource.instance.status.clusterNetworkMTU


@pytest.fixture(scope="session")
def network_overhead(ovn_kubernetes_cluster):
    # The cluster network overlay overhead that should be subtracted from the cluster MTU, based on
    # https://docs.openshift.com/container-platform/4.12/networking/changing-cluster-network-mtu.html#mtu-value-selection_changing-cluster-network-mtu
    return 100 if ovn_kubernetes_cluster else 50


@pytest.fixture(scope="session")
def cluster_hardware_mtu(network_overhead, cluster_network_mtu):
    # cluster_network_mtu contains the pod network MTU. We should add to it the network overlay to get the hardware MTU.
    return cluster_network_mtu + network_overhead


@pytest.fixture(scope="module")
def cnao_deployment(hco_namespace, admin_client):
    return get_deployment_by_name(
        namespace_name=hco_namespace.name,
        deployment_name=CLUSTER_NETWORK_ADDONS_OPERATOR,
        admin_client=admin_client,
    )


@pytest.fixture(scope="session")
def ovn_kubernetes_cluster(admin_client):
    return get_cluster_cni_type(admin_client=admin_client) == "OVNKubernetes"


@pytest.fixture(scope="session")
def network_operator(admin_client):
    return Network(
        name=CLUSTER, api_group=Network.ApiGroup.OPERATOR_OPENSHIFT_IO, ensure_exists=True, client=admin_client
    )


@pytest.fixture(scope="session")
def mtv_namespace_scope_session(admin_client: DynamicClient) -> Namespace:
    return Namespace(name=NamespacesNames.OPENSHIFT_MTV, client=admin_client)


@pytest.fixture(scope="session")
def hco_default_cpu_model_for_migration(
    admin_client: DynamicClient,
    hyperconverged_resource_scope_session: HyperConverged,
    host_cpu_model: dict[str, str] | None,
    cluster_common_modern_node_cpu: str | None,
) -> Generator[str | None]:
    """
    Sets HCO defaultCPUModel to a CPU model supported by all nodes on heterogeneous-CPU clusters.

    VMs without an explicit CPU model default to host-model, which can live-migrate only to nodes
    matching the source node CPU. A cluster default CPU model common to all nodes makes every node
    a valid migration target.
    Interim workaround until homogeneous clusters are provided for network test runs: Jira - VMEDO-1557.

    Yields:
        The CPU model set as HCO defaultCPUModel, or None when HCO is left unchanged:
        the cluster is homogeneous, or ARM (VMs use host-passthrough; named CPU models do not apply).

    Raises:
        ClusterSanityError: If the cluster is heterogeneous and no CPU model is common to all nodes.
    """
    # host_cpu_model is None only on arm64
    if host_cpu_model is None:
        LOGGER.info(
            f"arm64 cluster, HCO {HCO_DEFAULT_CPU_MODEL_KEY} is not changed. "
            f"VMs use host-passthrough and nodes have no CPU model labels"
        )
        yield None
        return

    if len(set(host_cpu_model.values())) == 1:
        LOGGER.info(f"Homogeneous CPU cluster, HCO {HCO_DEFAULT_CPU_MODEL_KEY} is not changed")
        yield None
        return

    if not cluster_common_modern_node_cpu:
        raise ClusterSanityError(
            err_str=(
                "Heterogeneous CPU cluster has no CPU model common to all nodes, VMs cannot live-migrate. "
                f"Host model per node: {host_cpu_model}"
            )
        )
    LOGGER.info(
        f"Heterogeneous CPU cluster (host model per node: {host_cpu_model}), "
        f"setting HCO {HCO_DEFAULT_CPU_MODEL_KEY} to {cluster_common_modern_node_cpu} for the test session"
    )
    with ResourceEditorValidateHCOReconcile(
        admin_client=admin_client,
        patches={
            hyperconverged_resource_scope_session: {
                "spec": {
                    "virtualization": {
                        "virtualMachineOptions": {HCO_DEFAULT_CPU_MODEL_KEY: cluster_common_modern_node_cpu}
                    }
                }
            }
        },
        wait_for_reconcile_post_update=True,
        list_resource_reconcile=[KubeVirt],
    ):
        yield cluster_common_modern_node_cpu
    LOGGER.info(f"HCO {HCO_DEFAULT_CPU_MODEL_KEY} restored")


@pytest.fixture(scope="session", autouse=True)
def network_sanity(
    admin_client,
    junitxml_plugin,
    request,
    istio_system_namespace,
    cluster_network_mtu,
    network_overhead,
    sriov_workers,
    conformance_tests,
    nmstate_namespace,
    mtv_namespace_scope_session,
    sriov_namespace,
    sriov_node_policy,
    ovs_dpdk_dra_driver_namespace,
    hco_default_cpu_model_for_migration,
):
    """
    Ensures the test cluster meets network requirements before executing tests.
    A failure in these checks results in pytest exiting with a predefined
    return code and a message recorded in JUnit XML.
    """
    failure_msgs = []
    collected_tests = request.session.items

    def _verify_multi_nic(_request):
        marker_args = _request.config.getoption("-m")
        # TODO: add multi_nic marker to tests that require multiple NICs
        if marker_args and "single_nic" in marker_args and "not single_nic" not in marker_args:
            LOGGER.info("Running only single-NIC network cases, no need to verify multi NIC support")
            return

        # TODO: network tests should be marked with multi_nic to allow explicit checks based on markers
        if conformance_tests:
            LOGGER.info(
                "Running conformance tests which run only single-nic tests, no need to verify multi NIC support"
            )
            return

        if any(test.get_closest_marker("ovs_dpdk") for test in collected_tests):
            LOGGER.info("OVS-DPDK tests do not require multiple host NICs; skipping multi NIC verification")
            return

        LOGGER.info("Verifying if the cluster has multiple NICs for network tests")
        # Lazily resolve hosts_common_available_ports only when needed
        hosts_common_available_ports = _request.getfixturevalue(argname="hosts_common_available_ports")
        if len(hosts_common_available_ports) <= 1:
            failure_msgs.append(
                f"Cluster lacks multiple NICs, only {hosts_common_available_ports} common available ports found"
            )
        else:
            LOGGER.info(f"Validated network lane is running against a multinic-cluster: {hosts_common_available_ports}")

    def _verify_dpdk():
        if any(test.get_closest_marker("dpdk") for test in collected_tests):
            LOGGER.info("Verifying if the cluster supports running DPDK tests...")
            dpdk_performance_profile_name = "dpdk"
            if not PerformanceProfile(name=dpdk_performance_profile_name, client=admin_client).exists:
                failure_msgs.append(
                    f"DPDK is not configured, the {PerformanceProfile.kind}/{dpdk_performance_profile_name} "
                    "does not exist"
                )
            else:
                LOGGER.info("Validated network lane is running against a DPDK-enabled cluster")

    def _verify_ovsdpdk() -> None:
        if any(test.get_closest_marker("ovs_dpdk") for test in collected_tests):
            LOGGER.info("Verifying if the cluster supports running OVS-DPDK tests")
            if not ovs_dpdk_dra_driver_namespace.exists:
                failure_msgs.append(
                    f"OVS-DPDK DRA driver is not installed, the '{ovs_dpdk_dra_driver_namespace.name}' namespace "
                    "does not exist"
                )
            else:
                LOGGER.info(
                    f"Validated network lane is running against an OVS-DPDK-enabled cluster "
                    f"with '{ovs_dpdk_dra_driver_namespace.name}' namespace"
                )

    def _verify_service_mesh():
        if any(test.get_closest_marker("service_mesh") for test in collected_tests):
            LOGGER.info("Verifying if the cluster supports running service-mesh tests...")
            if not istio_system_namespace:
                failure_msgs.append(
                    f"Service mesh operator is not installed, the '{ISTIO_SYSTEM_DEFAULT_NS}' namespace does not exist"
                )
            else:
                LOGGER.info(
                    "Validated service mesh operator is running against a valid cluster with "
                    f"'{ISTIO_SYSTEM_DEFAULT_NS}' namespace"
                )

    def _verify_jumbo_frame():
        if any(test.get_closest_marker("jumbo_frame") for test in collected_tests):
            LOGGER.info("Verifying if the cluster supports running jumbo frame tests...")
            minimum_required_mtu = 7950 - network_overhead
            if cluster_network_mtu < minimum_required_mtu:
                failure_msgs.append(
                    f"Cluster's network MTU is too small to support jumbo frame tests "
                    f"Current MTU: {cluster_network_mtu}, Minimum required MTU: {minimum_required_mtu}."
                )
            else:
                LOGGER.info(f"Cluster supports jumbo frame tests with an MTU of {cluster_network_mtu}")

    def _verify_sriov():
        if any(test.get_closest_marker("sriov") for test in collected_tests):
            LOGGER.info("Verifying if the cluster supports running SRIOV tests...")
            if not sriov_namespace.exists:
                failure_msgs.append(
                    f"SRIOV operator is not installed, the '{sriov_namespace.name}' namespace does not exist"
                )
                return
            if len(sriov_workers) < 2:
                failure_msgs.append(
                    "SRIOV tests require at least 2 SRIOV-capable worker nodes, but fewer were detected"
                )
                return
            if not sriov_node_policy:
                failure_msgs.append(f"No SR-IOV network node policy found in namespace {sriov_namespace.name}")
                return
            LOGGER.info(
                "Validated SRIOV operator is running against a valid cluster with "
                f"'{sriov_namespace.name}' namespace, "
                f"has {len(sriov_workers)} SRIOV-capable worker nodes "
                f"and '{sriov_node_policy.name}' {sriov_node_policy.kind}"
            )

    def _verify_ip_family(family, is_supported_in_cluster):
        if any(test.get_closest_marker(family) for test in collected_tests):
            LOGGER.info(f"Verifying if the cluster supports running {family} tests...")
            if not is_supported_in_cluster:
                failure_msgs.append(f"{family} is not supported in this cluster")
            else:
                LOGGER.info(f"Validated network lane is running against an {family} supported cluster")

    def _verify_nmstate_running_pods(_admin_client, namespace):
        if any(test.get_closest_marker("nmstate") for test in collected_tests):
            LOGGER.info("Verifying if the cluster supports running K-NMState dependent tests")
            if not namespace:
                failure_msgs.append(f"Knmstate namespace '{NamespacesNames.OPENSHIFT_NMSTATE}' does not exist.")
                return

            LOGGER.info("Verifying all pods in nmstate namespace are running")
            try:
                wait_for_pods_running(
                    admin_client=_admin_client,
                    namespace=namespace,
                )
            except TimeoutExpiredError:
                failure_msgs.append(f"Some pods are not running in nmstate namespace '{namespace.name}'")

    def _verify_mtv_installed():
        if any(test.get_closest_marker("mtv") for test in collected_tests):
            LOGGER.info("Verifying if the MTV operator is installed in the cluster...")
            if not mtv_namespace_scope_session.exists:
                failure_msgs.append(
                    f"MTV operator is not installed, the '{mtv_namespace_scope_session.name}' namespace does not exist"
                )
            else:
                LOGGER.info(
                    f"Validated MTV operator is installed in the cluster with "
                    f"'{mtv_namespace_scope_session.name}' namespace"
                )

    _verify_multi_nic(_request=request)
    _verify_dpdk()
    _verify_ovsdpdk()
    _verify_service_mesh()
    _verify_jumbo_frame()
    _verify_sriov()
    _verify_ip_family(family="ipv4", is_supported_in_cluster=ipv4_supported_cluster())
    _verify_ip_family(family="ipv6", is_supported_in_cluster=ipv6_supported_cluster())
    _verify_nmstate_running_pods(_admin_client=admin_client, namespace=nmstate_namespace)
    _verify_mtv_installed()

    if failure_msgs:
        err_msg = "\n".join(failure_msgs)
        LOGGER.error(f"Network cluster verification failed! Missing components:\n{err_msg}")
        exit_pytest_execution(
            log_message=err_msg,
            return_code=91,
            filename="network_cluster_sanity_failure.txt",
            junitxml_property=junitxml_plugin,
            message="Network cluster verification failed",
            admin_client=admin_client,
        )
