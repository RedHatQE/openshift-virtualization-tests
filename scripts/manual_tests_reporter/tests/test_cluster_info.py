# Co-authored-by: Claude <noreply@anthropic.com>
"""Tests for scripts.manual_tests_reporter.cluster_info module."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client.exceptions import ApiException
from kubernetes.config import ConfigException
from kubernetes.dynamic.exceptions import ResourceNotFoundError
from urllib3.exceptions import HTTPError
from yaml import YAMLError

from scripts.manual_tests_reporter.cluster_info import (
    ClusterAttributes,
    _derive_ip_stack,
    _extract_domain_from_api_url,
    cluster_attributes_to_tags,
    get_cluster_attributes,
)
from scripts.manual_tests_reporter.tests.utils import make_cluster_node

CLUSTER_INFO_MODULE = "scripts.manual_tests_reporter.cluster_info"


class TestClusterAttributes:
    def test_defaults_are_none(self) -> None:
        """Verify all ten ClusterAttributes fields default to None."""
        attrs = ClusterAttributes()
        assert attrs == ClusterAttributes(
            cnv_version=None,
            cnv_xy_version=None,
            ocp_version=None,
            cluster=None,
            cluster_domain=None,
            cluster_id=None,
            storage_class=None,
            cni=None,
            ip_stack=None,
            arch=None,
        ), f"Expected all default fields to be None, got {attrs!r}"


class TestExtractDomainFromApiUrl:
    @pytest.mark.parametrize(
        ("api_url", "expected"),
        [
            ("https://api.cnv-qe-bm-01.example.com:6443", "cnv-qe-bm-01.example.com"),
            ("https://cluster.example.com:6443", "cluster.example.com"),
            ("https://api.:6443", None),
            ("", None),
            ("not-a-url", None),
            ("https://[::1", None),
        ],
    )
    def test_extract_domain_from_api_url(self, api_url: str, expected: str | None) -> None:
        """Verify API URL domain extraction strips leading 'api.' and returns None on invalid URLs."""
        actual = _extract_domain_from_api_url(api_url=api_url)
        assert actual == expected, f"Expected {expected!r} for {api_url!r}, got {actual!r}"


class TestDeriveIpStack:
    @pytest.mark.parametrize(
        ("cluster_networks", "expected"),
        [
            ([{"cidr": "10.128.0.0/14"}], "ipv4"),
            ([{"cidr": "fd01::/48"}], "ipv6"),
            ([{"cidr": "10.128.0.0/14"}, {"cidr": "fd01::/48"}], "dual"),
            ([SimpleNamespace(cidr="10.128.0.0/14")], "ipv4"),
            ([SimpleNamespace(cidr="fd01::/48"), SimpleNamespace(cidr="10.128.0.0/14")], "dual"),
            ([{"cidr": "not-a-cidr"}, {"cidr": "10.128.0.0/14"}], "ipv4"),
            ([], None),
            (None, None),
            (42, None),
            ("10.128.0.0/14", None),
            (b"10.128.0.0/14", None),
            ([{"cidr": ""}, {"cidr": 123}, {"cidr": "invalid"}, {}], None),
        ],
    )
    def test_derive_ip_stack(self, cluster_networks: object, expected: str | None) -> None:
        """Verify IP stack derivation across IPv4, IPv6, dual-stack, and invalid inputs."""
        actual = _derive_ip_stack(cluster_networks=cluster_networks)
        assert actual == expected, f"Expected {expected!r} for {cluster_networks!r}, got {actual!r}"


class TestGetClusterAttributes:
    def test_happy_path_single_arch(self) -> None:
        """Verify all ten attributes are populated from a connected single-arch cluster."""
        hco_mock = MagicMock()
        hco_mock.exists = True
        hco_mock.instance.status.versions = [SimpleNamespace(version="4.20.2")]

        cluster_version_mock = MagicMock()
        cluster_version_mock.instance.status.desired.version = "4.20.5"
        cluster_version_mock.instance.spec.clusterID = "11111111-2222-3333-4444-555555555555"

        infra_mock = MagicMock()
        infra_mock.instance.status.infrastructureName = "bm15a-tlv2"
        infra_mock.instance.status.apiServerURL = "https://api.bm15a-tlv2.example.com:6443"

        sc_mock = MagicMock()
        sc_mock.name = "ocs-storagecluster-ceph-rbd"

        network_mock = MagicMock()
        network_mock.instance.status.networkType = "OVNKubernetes"
        network_mock.instance.spec.clusterNetwork = [{"cidr": "10.128.0.0/14"}, {"cidr": "fd01::/48"}]

        nodes = [
            make_cluster_node(labels={"kubernetes.io/arch": "amd64"}, is_worker=True),
            make_cluster_node(labels={"kubernetes.io/arch": " amd64 "}, is_worker=True),
        ]

        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", return_value=MagicMock()),
            patch(target=f"{CLUSTER_INFO_MODULE}.HyperConverged", return_value=hco_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=cluster_version_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", return_value=infra_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", return_value=sc_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", return_value=network_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter(nodes)),
        ):
            attrs = get_cluster_attributes()

        assert attrs == ClusterAttributes(
            cnv_version="4.20.2",
            cnv_xy_version="4.20",
            ocp_version="4.20.5",
            cluster="bm15a-tlv2",
            cluster_domain="bm15a-tlv2.example.com",
            cluster_id="11111111-2222-3333-4444-555555555555",
            storage_class="ocs-storagecluster-ceph-rbd",
            cni="OVNKubernetes",
            ip_stack="dual",
            arch="amd64",
        ), f"Unexpected cluster attributes: {attrs!r}"

    @pytest.mark.parametrize(
        ("nodes", "expected_arch"),
        [
            (
                [
                    make_cluster_node(
                        labels={"kubernetes.io/arch": "amd64", "node-role.kubernetes.io/control-plane": ""},
                    ),
                    make_cluster_node(labels={"kubernetes.io/arch": "arm64"}, is_worker=True),
                ],
                "arm64",
            ),
            (
                [
                    make_cluster_node(labels={"kubernetes.io/arch": "amd64"}, is_worker=True),
                    make_cluster_node(labels={"kubernetes.io/arch": "arm64"}, is_worker=True),
                    make_cluster_node(labels={"kubernetes.io/arch": "   "}, is_worker=True),
                    make_cluster_node(labels=None),
                ],
                "multi",
            ),
            (
                [
                    make_cluster_node(
                        labels={"kubernetes.io/arch": "s390x", "node-role.kubernetes.io/control-plane": ""},
                    ),
                ],
                "s390x",
            ),
            (
                [
                    make_cluster_node(labels={"kubernetes.io/arch": "amd64"}),
                    make_cluster_node(labels={"kubernetes.io/arch": "arm64"}),
                    make_cluster_node(labels={"kubernetes.io/arch": "   "}),
                    make_cluster_node(labels=None),
                ],
                "multi",
            ),
            (
                [make_cluster_node(labels=None), make_cluster_node(labels={"kubernetes.io/arch": "  "})],
                None,
            ),
        ],
    )
    def test_worker_first_arch_derivation(self, nodes: list[MagicMock], expected_arch: str | None) -> None:
        """Verify arch prefers worker nodes, falls back to all nodes (e.g. SNO), and detects multi-arch."""
        hco_mock = MagicMock()
        hco_mock.exists = False

        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", return_value=MagicMock()),
            patch(target=f"{CLUSTER_INFO_MODULE}.HyperConverged", return_value=hco_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", side_effect=ResourceNotFoundError("no infra")),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", side_effect=ResourceNotFoundError("no net")),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter(nodes)),
        ):
            attrs = get_cluster_attributes()

        assert attrs.arch == expected_arch, f"Expected arch={expected_arch!r}, got {attrs.arch!r}"

    @pytest.mark.parametrize(
        ("cv_instance", "infra_instance", "expected_ocp", "expected_id", "expected_cluster", "expected_domain"),
        [
            (
                SimpleNamespace(status=SimpleNamespace(), spec=SimpleNamespace(clusterID="uuid-only")),
                SimpleNamespace(status=SimpleNamespace(infrastructureName="cluster-only")),
                None,
                "uuid-only",
                "cluster-only",
                None,
            ),
            (
                SimpleNamespace(
                    status=SimpleNamespace(desired=SimpleNamespace(version="4.20.9")),
                    spec=SimpleNamespace(),
                ),
                SimpleNamespace(status=SimpleNamespace(apiServerURL="https://api.only-domain.example.com:6443")),
                "4.20.9",
                None,
                None,
                "only-domain.example.com",
            ),
        ],
    )
    def test_independent_field_degradation(
        self,
        cv_instance: SimpleNamespace,
        infra_instance: SimpleNamespace,
        expected_ocp: str | None,
        expected_id: str | None,
        expected_cluster: str | None,
        expected_domain: str | None,
    ) -> None:
        """Verify missing sub-fields on ClusterVersion, Infrastructure, and absent HCO degrade independently."""
        hco_mock = MagicMock()
        hco_mock.exists = False

        cv_mock = MagicMock()
        cv_mock.instance = cv_instance

        infra_mock = MagicMock()
        infra_mock.instance = infra_instance

        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", return_value=MagicMock()),
            patch(target=f"{CLUSTER_INFO_MODULE}.HyperConverged", return_value=hco_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=cv_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", return_value=infra_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", side_effect=ResourceNotFoundError("no net")),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter([])),
        ):
            attrs = get_cluster_attributes()

        assert attrs == ClusterAttributes(
            cnv_version=None,
            cnv_xy_version=None,
            ocp_version=expected_ocp,
            cluster=expected_cluster,
            cluster_domain=expected_domain,
            cluster_id=expected_id,
            storage_class=None,
            cni=None,
            ip_stack=None,
            arch=None,
        ), f"Unexpected degraded cluster attributes: {attrs!r}"

    @pytest.mark.parametrize(
        "exc",
        [
            ConfigException("no kubeconfig"),
            ApiException(status=401),
            HTTPError("connection refused"),
            OSError("network unreachable"),
            YAMLError("malformed kubeconfig"),
        ],
    )
    def test_connection_failure_returns_empty_attributes(self, exc: Exception) -> None:
        """Verify client connection failures return empty attributes without querying resources."""
        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", side_effect=exc),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure") as infra_mock,
        ):
            attrs = get_cluster_attributes()

        assert attrs == ClusterAttributes(), f"Expected empty ClusterAttributes on {type(exc).__name__}, got {attrs!r}"
        assert not infra_mock.called, "Expected no resource queries after client connection failure"

    def test_partial_query_failures_preserve_successful_fields(self) -> None:
        """Verify individual query failures degrade to None without blocking other attributes."""
        infra_mock = MagicMock()
        infra_mock.instance.status.infrastructureName = "bm15a"
        infra_mock.instance.status.apiServerURL = "https://api.bm15a.example.com:6443"

        nodes = [make_cluster_node(labels={"kubernetes.io/arch": "arm64"}, is_worker=True)]

        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", return_value=MagicMock()),
            patch(target=f"{CLUSTER_INFO_MODULE}.HyperConverged", side_effect=ApiException(status=403)),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", side_effect=HTTPError("timeout")),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", return_value=infra_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", side_effect=ValueError("no default sc")),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", side_effect=ApiException(status=403)),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter(nodes)),
        ):
            attrs = get_cluster_attributes()

        assert attrs == ClusterAttributes(
            cnv_version=None,
            cnv_xy_version=None,
            ocp_version=None,
            cluster="bm15a",
            cluster_domain="bm15a.example.com",
            cluster_id=None,
            storage_class=None,
            cni=None,
            ip_stack=None,
            arch="arm64",
        ), f"Expected partial attributes with failing queries set to None, got {attrs!r}"

    def test_network_field_and_node_failures_degrade_softly(self) -> None:
        """Verify missing HCO/ClusterVersion/network attributes and node query errors degrade to None."""
        hco_mock = MagicMock()
        hco_mock.exists = True
        hco_mock.instance.status.versions = []

        cv_mock = MagicMock()
        cv_mock.instance = SimpleNamespace(status=SimpleNamespace(), spec=SimpleNamespace())

        network_mock = MagicMock()
        network_mock.instance = SimpleNamespace(status=SimpleNamespace(), spec=SimpleNamespace())

        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", return_value=MagicMock()),
            patch(target=f"{CLUSTER_INFO_MODULE}.HyperConverged", return_value=hco_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=cv_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", side_effect=HTTPError("timeout")),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", side_effect=ApiException(status=500)),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", return_value=network_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", side_effect=HTTPError("reset")),
        ):
            attrs = get_cluster_attributes()

        assert attrs == ClusterAttributes(), f"Expected all fields None on query errors, got {attrs!r}"

    def test_resource_not_found_errors_degrade_softly(self) -> None:
        """Verify ResourceNotFoundError across all CR queries degrades every attribute to None."""
        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", return_value=MagicMock()),
            patch(
                target=f"{CLUSTER_INFO_MODULE}.HyperConverged",
                side_effect=ResourceNotFoundError("HyperConverged CRD missing"),
            ),
            patch(
                target=f"{CLUSTER_INFO_MODULE}.get_clusterversion",
                side_effect=ResourceNotFoundError("ClusterVersion CRD missing"),
            ),
            patch(
                target=f"{CLUSTER_INFO_MODULE}.get_infrastructure",
                side_effect=ResourceNotFoundError("Infrastructure CRD missing"),
            ),
            patch(
                target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class",
                side_effect=ResourceNotFoundError("StorageClass CRD missing"),
            ),
            patch(
                target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork",
                side_effect=ResourceNotFoundError("Network CRD missing"),
            ),
            patch(
                target=f"{CLUSTER_INFO_MODULE}.Node.get",
                side_effect=ResourceNotFoundError("Node resource missing"),
            ),
        ):
            attrs = get_cluster_attributes()

        assert attrs == ClusterAttributes(), f"Expected all fields None on ResourceNotFoundError, got {attrs!r}"


class TestClusterAttributesToTags:
    def test_excludes_none_and_blank_values(self) -> None:
        """Verify None and whitespace-only attributes are omitted while valid values are stripped."""
        tags = cluster_attributes_to_tags(
            cluster_attrs=ClusterAttributes(
                cnv_version="",
                cnv_xy_version="   ",
                cluster=" bm15a-tlv2 ",
                arch="amd64",
            ),
        )
        assert tags == {"cluster": "bm15a-tlv2", "arch": "amd64"}, (
            f"Expected only non-blank stripped tags, got {tags!r}"
        )

    def test_full_mapping_and_key_order(self) -> None:
        """Verify all ten populated attributes map to their suite tag keys in canonical order."""
        tags = cluster_attributes_to_tags(
            cluster_attrs=ClusterAttributes(
                cnv_version="4.20.2",
                cnv_xy_version="4.20",
                ocp_version="4.20.5",
                cluster="bm15a-tlv2",
                cluster_domain="bm15a-tlv2.example.com",
                cluster_id="11111111-2222-3333-4444-555555555555",
                storage_class="ocs-storagecluster-ceph-rbd",
                cni="OVNKubernetes",
                ip_stack="dual",
                arch="multi",
            ),
        )
        expected_items = [
            ("cnv_xy_version", "4.20"),
            ("cnv_version", "4.20.2"),
            ("ocp_version", "4.20.5"),
            ("cluster", "bm15a-tlv2"),
            ("cluster_domain", "bm15a-tlv2.example.com"),
            ("cluster_id", "11111111-2222-3333-4444-555555555555"),
            ("storage_class", "ocs-storagecluster-ceph-rbd"),
            ("cni", "OVNKubernetes"),
            ("ip_stack", "dual"),
            ("arch", "multi"),
        ]
        assert list(tags.items()) == expected_items, (
            f"Expected all ten tags in canonical order {expected_items!r}, got {list(tags.items())!r}"
        )

    def test_all_none_returns_empty_dict(self) -> None:
        """Verify an empty ClusterAttributes produces an empty tag dict."""
        tags = cluster_attributes_to_tags(cluster_attrs=ClusterAttributes())
        assert tags == {}, f"Expected empty dict, got {tags!r}"
