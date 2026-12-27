"""Tests for scripts.manual_tests_reporter.cluster_info module."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client.exceptions import ApiException
from kubernetes.config import ConfigException
from kubernetes.dynamic.exceptions import ResourceNotFoundError
from ocp_resources.exceptions import ExecOnPodError
from urllib3.exceptions import HTTPError
from websocket import WebSocketException
from yaml import YAMLError

from scripts.manual_tests_reporter.cluster_info import (
    _POD_EXEC_TIMEOUT_SECONDS,
    ClusterAttributes,
    _derive_ip_stack,
    _extract_domain_from_api_url,
    _get_hco_bundle_version,
    cluster_attributes_to_tags,
    get_cluster_attributes,
)
from scripts.manual_tests_reporter.tests.utils import (
    make_cluster_node,
    make_install_plan,
    make_mcd_pod,
    make_subscription,
)

CLUSTER_INFO_MODULE = "scripts.manual_tests_reporter.cluster_info"


class TestClusterAttributes:
    def test_defaults_are_none(self) -> None:
        """Verify all thirteen ClusterAttributes fields default to None."""
        attrs = ClusterAttributes()
        assert attrs == ClusterAttributes(
            cnv_xy_version=None,
            cnv_version=None,
            hco_bundle_version=None,
            ocp_version=None,
            cnv_channel=None,
            iib_image=None,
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
            ("https://api.rnetser-test.itup.cnv-qe.rhood.us:6443", "itup.cnv-qe.rhood.us"),
            ("https://api.rnetser-test.itup.cnv-qe.rhood.us.:6443", "itup.cnv-qe.rhood.us"),
            ("https://api.cnv-qe-bm-01.example.com:6443", "example.com"),
            ("https://cluster.example.com:6443", "example.com"),
            ("https://api.example.com:6443", "example.com"),
            ("https://192.168.1.10:6443", None),
            ("https://[fd00::1]:6443", None),
            ("https://api.:6443", None),
            ("https://api..example.com:6443", None),
            ("https://.:6443", None),
            ("https://   :6443", None),
            ("", None),
            ("not-a-url", None),
            ("https://[::1", None),
        ],
    )
    def test_extract_domain_from_api_url(self, api_url: str, expected: str | None) -> None:
        """Verify API URL domain extraction strips api./cluster prefixes and returns None on invalid URLs."""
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


class TestGetHcoBundleVersion:
    @pytest.mark.parametrize(
        ("install_plans", "pods", "expected"),
        [
            pytest.param(
                [
                    make_install_plan(bundle_lookups=[{"identifier": "other-csv.v1.0.0", "path": "reg/other:v1"}]),
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/container-native-virtualization/hco-bundle-registry:v5.1.0",
                            }
                        ]
                    ),
                ],
                [
                    make_mcd_pod(phase="Pending"),
                    make_mcd_pod(phase="Running", exec_output="  v5.1.0.rhel9-72 \n"),
                ],
                "v5.1.0.rhel9-72",
                id="happy-path-dict-lookup",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            SimpleNamespace(
                                identifier="kubevirt-hyperconverged-operator.v5.1.0",
                                path="registry.redhat.io/cnv/hco-bundle@sha256:abcdef",
                            )
                        ]
                    )
                ],
                [make_mcd_pod(phase="Running", exec_output="v5.1.0.rhel9-72")],
                "v5.1.0.rhel9-72",
                id="happy-path-object-lookup",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco-bundle:v5.1.0",
                            }
                        ]
                    )
                ],
                [make_mcd_pod(phase="Running", exec_output="<no value>-<no value>\n")],
                None,
                id="no-value-skopeo-output",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco-bundle:v5.1.0",
                            }
                        ]
                    )
                ],
                [make_mcd_pod(phase="Running", exec_output="   \n")],
                None,
                id="blank-skopeo-output",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco-bundle:v5.1.0",
                            }
                        ]
                    )
                ],
                [make_mcd_pod(phase="Running", exec_output="-")],
                None,
                id="dash-only-skopeo-output",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco-bundle:v5.1.0",
                            }
                        ]
                    )
                ],
                [make_mcd_pod(phase="Running", exec_output="v4.20.2-")],
                None,
                id="trailing-dash-skopeo-output",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco-bundle:v5.1.0",
                            }
                        ]
                    )
                ],
                [make_mcd_pod(phase="Running", exec_output="-72")],
                None,
                id="leading-dash-skopeo-output",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco-bundle:v5.1.0",
                            }
                        ]
                    )
                ],
                [make_mcd_pod(phase="Running", exec_output="v4.20.2-72\nextra")],
                None,
                id="multiline-skopeo-output",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco bundle:v5.1.0",
                            }
                        ]
                    )
                ],
                [],
                None,
                id="whitespace-bundle-image",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco-bundle\x00:v5.1.0",
                            }
                        ]
                    )
                ],
                [],
                None,
                id="nul-byte-bundle-image",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco-bundle\x07:v5.1.0",
                            }
                        ]
                    )
                ],
                [],
                None,
                id="control-char-bundle-image",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "not-an-image",
                            }
                        ]
                    )
                ],
                [],
                None,
                id="plain-word-bundle-image",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "-invalid-flag-bundle:v5.1.0",
                            }
                        ]
                    )
                ],
                [],
                None,
                id="leading-dash-bundle-image",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "",
                            }
                        ]
                    )
                ],
                [],
                None,
                id="empty-bundle-image",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": 12345,
                            }
                        ]
                    )
                ],
                [],
                None,
                id="non-string-bundle-image",
            ),
            pytest.param(
                [make_install_plan(bundle_lookups=None)],
                [],
                None,
                id="missing-bundle-lookups",
            ),
            pytest.param(
                [
                    make_install_plan(
                        bundle_lookups=[
                            {
                                "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                                "path": "registry.redhat.io/cnv/hco-bundle:v5.1.0",
                            }
                        ]
                    )
                ],
                [make_mcd_pod(phase="Pending")],
                None,
                id="no-running-mcd-pod",
            ),
        ],
    )
    def test_resolves_or_degrades_bundle_version(
        self,
        install_plans: list[MagicMock],
        pods: list[MagicMock],
        expected: str | None,
    ) -> None:
        """Verify HCO bundle version resolution across valid lookups, malformed images, and pod states."""
        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.InstallPlan.get", return_value=iter(install_plans)),
            patch(target=f"{CLUSTER_INFO_MODULE}.Pod.get", return_value=iter(pods)),
        ):
            actual = _get_hco_bundle_version(
                client=MagicMock(),
                installed_csv="kubevirt-hyperconverged-operator.v5.1.0",
            )

        assert actual == expected, f"Expected bundle version {expected!r}, got {actual!r}"
        if expected is not None:
            daemon_pod = next(pod for pod in pods if pod.instance.status.phase == "Running")
            daemon_pod.execute.assert_called_once()
            assert daemon_pod.execute.call_args.kwargs["timeout"] == _POD_EXEC_TIMEOUT_SECONDS == 30, (
                f"Expected pod execute timeout={_POD_EXEC_TIMEOUT_SECONDS} (30), "
                f"got {daemon_pod.execute.call_args.kwargs!r}"
            )

    @pytest.mark.parametrize(
        ("install_plan_exc", "exec_exc"),
        [
            pytest.param(ResourceNotFoundError("no InstallPlan CRD"), None, id="installplan-not-found"),
            pytest.param(ApiException(status=403), None, id="installplan-api-error"),
            pytest.param(None, ExecOnPodError(command="skopeo", rc=1, out="", err="boom"), id="exec-on-pod-error"),
            pytest.param(None, HTTPError("connection reset"), id="pod-exec-http-error"),
            pytest.param(None, OSError("socket closed"), id="pod-exec-os-error"),
            pytest.param(None, WebSocketException("ws closed"), id="pod-exec-websocket-error"),
        ],
    )
    def test_exceptions_soft_degrade_to_none(
        self,
        install_plan_exc: Exception | None,
        exec_exc: Exception | None,
    ) -> None:
        """Verify Kubernetes and pod exec exceptions soft-degrade to None."""
        valid_plan = make_install_plan(
            bundle_lookups=[
                {
                    "identifier": "kubevirt-hyperconverged-operator.v5.1.0",
                    "path": "registry.redhat.io/cnv/hco-bundle:v5.1.0",
                }
            ]
        )
        pod = make_mcd_pod(phase="Running", exec_side_effect=exec_exc)

        with (
            patch(
                target=f"{CLUSTER_INFO_MODULE}.InstallPlan.get",
                side_effect=install_plan_exc if install_plan_exc is not None else [iter([valid_plan])],
            ),
            patch(target=f"{CLUSTER_INFO_MODULE}.Pod.get", return_value=iter([pod])),
        ):
            actual = _get_hco_bundle_version(
                client=MagicMock(),
                installed_csv="kubevirt-hyperconverged-operator.v5.1.0",
            )

        assert actual is None, f"Expected None on error, got {actual!r}"


class TestGetClusterAttributes:
    def test_happy_path_single_arch(self) -> None:
        """Verify all thirteen attributes are populated from a connected single-arch cluster."""
        hco_mock = MagicMock()
        hco_mock.exists = True
        hco_mock.instance.status.versions = [SimpleNamespace(version="4.20.2")]

        subscriptions = [
            make_subscription(name="other-operator", channel="alpha", source="other", installed_csv="other.v1"),
            make_subscription(
                name="kubevirt-hyperconverged",
                channel=" stable ",
                source="iib-catalog",
                source_namespace="openshift-marketplace",
                installed_csv="kubevirt-hyperconverged-operator.v4.20.2",
            ),
        ]

        catalog_source_mock = MagicMock()
        catalog_source_mock.exists = True
        catalog_source_mock.instance.spec.image = "registry-proxy.engineering.redhat.com/rh-osbs/iib:123456"

        install_plans = [
            make_install_plan(
                bundle_lookups=[
                    {
                        "identifier": "kubevirt-hyperconverged-operator.v4.20.2",
                        "path": "registry.redhat.io/cnv/hco-bundle:v4.20.2",
                    }
                ]
            )
        ]
        mcd_pods = [make_mcd_pod(phase="Running", exec_output="v4.20.2.rhel9-72\n")]

        cluster_version_mock = MagicMock()
        cluster_version_mock.instance.status.desired.version = "4.20.5"
        cluster_version_mock.instance.spec.clusterID = "11111111-2222-3333-4444-555555555555"

        infra_mock = MagicMock()
        infra_mock.instance.status.infrastructureName = "bm15a-tlv2"
        infra_mock.instance.status.apiServerURL = "https://api.bm15a-tlv2.itup.cnv-qe.rhood.us:6443"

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
            patch(target=f"{CLUSTER_INFO_MODULE}.Subscription.get", return_value=iter(subscriptions)),
            patch(target=f"{CLUSTER_INFO_MODULE}.CatalogSource", return_value=catalog_source_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.InstallPlan.get", return_value=iter(install_plans)),
            patch(target=f"{CLUSTER_INFO_MODULE}.Pod.get", return_value=iter(mcd_pods)),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=cluster_version_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", return_value=infra_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", return_value=sc_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", return_value=network_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter(nodes)),
        ):
            attrs = get_cluster_attributes()

        assert attrs == ClusterAttributes(
            cnv_xy_version="4.20",
            cnv_version="4.20.2",
            hco_bundle_version="v4.20.2.rhel9-72",
            ocp_version="4.20.5",
            cnv_channel="stable",
            iib_image="registry-proxy.engineering.redhat.com/rh-osbs/iib:123456",
            cluster="bm15a-tlv2",
            cluster_domain="itup.cnv-qe.rhood.us",
            cluster_id="bm15a-tlv2",
            storage_class="ocs-storagecluster-ceph-rbd",
            cni="OVNKubernetes",
            ip_stack="dual",
            arch="amd64",
        ), f"Unexpected cluster attributes: {attrs!r}"

    def test_skips_hco_bundle_version_lookup_when_disabled(self) -> None:
        """Verify include_hco_bundle_version=False skips InstallPlan/Pod queries while keeping other attributes."""
        hco_mock = MagicMock()
        hco_mock.exists = True
        hco_mock.instance.status.versions = [SimpleNamespace(version="4.20.2")]

        subscription = make_subscription(
            name="kubevirt-hyperconverged",
            channel="stable",
            source="iib-catalog",
            source_namespace="openshift-marketplace",
            installed_csv="kubevirt-hyperconverged-operator.v4.20.2",
        )

        catalog_source_mock = MagicMock()
        catalog_source_mock.exists = True
        catalog_source_mock.instance.spec.image = "registry-proxy.engineering.redhat.com/rh-osbs/iib:123456"

        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", return_value=MagicMock()),
            patch(target=f"{CLUSTER_INFO_MODULE}.HyperConverged", return_value=hco_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.Subscription.get", return_value=iter([subscription])),
            patch(target=f"{CLUSTER_INFO_MODULE}.CatalogSource", return_value=catalog_source_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.InstallPlan.get") as install_plan_get_mock,
            patch(target=f"{CLUSTER_INFO_MODULE}.Pod.get") as pod_get_mock,
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", side_effect=ResourceNotFoundError("no infra")),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", side_effect=ResourceNotFoundError("no net")),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter([])),
        ):
            attrs = get_cluster_attributes(include_hco_bundle_version=False)

        install_plan_get_mock.assert_not_called()
        pod_get_mock.assert_not_called()
        assert attrs.hco_bundle_version is None, f"Expected hco_bundle_version=None, got {attrs.hco_bundle_version!r}"
        assert attrs.cnv_version == "4.20.2", f"Expected cnv_version='4.20.2', got {attrs.cnv_version!r}"
        assert attrs.cnv_xy_version == "4.20", f"Expected cnv_xy_version='4.20', got {attrs.cnv_xy_version!r}"
        assert attrs.cnv_channel == "stable", f"Expected cnv_channel='stable', got {attrs.cnv_channel!r}"
        assert attrs.iib_image == "registry-proxy.engineering.redhat.com/rh-osbs/iib:123456", (
            f"Expected iib_image populated, got {attrs.iib_image!r}"
        )

    @pytest.mark.parametrize(
        ("hco_exc",),
        [
            pytest.param(None, id="hco-missing"),
            pytest.param(ApiException(status=403), id="hco-api-error"),
        ],
    )
    def test_cnv_xy_version_derived_from_hco_bundle_when_hco_fails(
        self,
        hco_exc: Exception | None,
    ) -> None:
        """Verify cnv_xy_version falls back to hco_bundle_version when HyperConverged lookup fails."""
        hco_mock = MagicMock()
        hco_mock.exists = False
        hco_patch = (
            patch(target=f"{CLUSTER_INFO_MODULE}.HyperConverged", side_effect=hco_exc)
            if hco_exc is not None
            else patch(target=f"{CLUSTER_INFO_MODULE}.HyperConverged", return_value=hco_mock)
        )

        subscription = make_subscription(
            channel="stable",
            source=None,
            source_namespace=None,
            installed_csv="kubevirt-hyperconverged-operator.v4.20.2",
        )
        install_plans = [
            make_install_plan(
                bundle_lookups=[
                    {
                        "identifier": "kubevirt-hyperconverged-operator.v4.20.2",
                        "path": "registry.redhat.io/cnv/hco-bundle:v4.20.2",
                    }
                ]
            )
        ]
        mcd_pods = [make_mcd_pod(phase="Running", exec_output="v4.20.2.rhel9-72\n")]

        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", return_value=MagicMock()),
            hco_patch,
            patch(target=f"{CLUSTER_INFO_MODULE}.Subscription.get", return_value=iter([subscription])),
            patch(target=f"{CLUSTER_INFO_MODULE}.InstallPlan.get", return_value=iter(install_plans)),
            patch(target=f"{CLUSTER_INFO_MODULE}.Pod.get", return_value=iter(mcd_pods)),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", side_effect=ResourceNotFoundError("no infra")),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", side_effect=ResourceNotFoundError("no net")),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter([])),
        ):
            attrs = get_cluster_attributes()

        assert attrs.cnv_version is None, f"Expected cnv_version=None when HCO fails, got {attrs.cnv_version!r}"
        assert attrs.hco_bundle_version == "v4.20.2.rhel9-72", (
            f"Expected hco_bundle_version='v4.20.2.rhel9-72', got {attrs.hco_bundle_version!r}"
        )
        assert attrs.cnv_xy_version == "4.20", (
            f"Expected cnv_xy_version='4.20' derived from hco_bundle_version, got {attrs.cnv_xy_version!r}"
        )

    @pytest.mark.parametrize(
        ("catalog_exists", "catalog_image", "catalog_exc", "expected_iib"),
        [
            pytest.param(
                True,
                " registry-proxy.engineering.redhat.com/rh-osbs/iib:987654 ",
                None,
                "registry-proxy.engineering.redhat.com/rh-osbs/iib:987654",
                id="iib-tag",
            ),
            pytest.param(
                True,
                "registry-proxy.engineering.redhat.com/rh-osbs/IIB@sha256:deadbeef",
                None,
                "registry-proxy.engineering.redhat.com/rh-osbs/IIB@sha256:deadbeef",
                id="iib-digest-uppercase",
            ),
            pytest.param(
                True,
                "registry.redhat.io/redhat/redhat-operator-index:v5.0",
                None,
                None,
                id="non-iib-index",
            ),
            pytest.param(
                False,
                "registry-proxy.engineering.redhat.com/rh-osbs/iib:987654",
                None,
                None,
                id="catalog-source-missing",
            ),
            pytest.param(
                True,
                None,
                ApiException(status=403),
                None,
                id="catalog-source-api-error",
            ),
        ],
    )
    def test_iib_image_resolution(
        self,
        catalog_exists: bool,
        catalog_image: str | None,
        catalog_exc: Exception | None,
        expected_iib: str | None,
    ) -> None:
        """Verify iib_image is populated only for existing IIB CatalogSources and degrades softly on errors."""
        hco_mock = MagicMock()
        hco_mock.exists = False

        subscription = make_subscription(channel="nightly", installed_csv=None)

        catalog_source_mock = MagicMock()
        catalog_source_mock.exists = catalog_exists
        catalog_source_mock.instance.spec.image = catalog_image

        catalog_patch = (
            patch(target=f"{CLUSTER_INFO_MODULE}.CatalogSource", side_effect=catalog_exc)
            if catalog_exc is not None
            else patch(target=f"{CLUSTER_INFO_MODULE}.CatalogSource", return_value=catalog_source_mock)
        )

        with (
            patch(target=f"{CLUSTER_INFO_MODULE}.cache_admin_client", return_value=MagicMock()),
            patch(target=f"{CLUSTER_INFO_MODULE}.HyperConverged", return_value=hco_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.Subscription.get", return_value=iter([subscription])),
            catalog_patch,
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", side_effect=ResourceNotFoundError("no infra")),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", side_effect=ResourceNotFoundError("no net")),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter([])),
        ):
            attrs = get_cluster_attributes()

        assert attrs.cnv_channel == "nightly", f"Expected cnv_channel='nightly', got {attrs.cnv_channel!r}"
        assert attrs.iib_image == expected_iib, f"Expected iib_image={expected_iib!r}, got {attrs.iib_image!r}"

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
            patch(target=f"{CLUSTER_INFO_MODULE}.Subscription.get", return_value=iter([])),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", side_effect=ResourceNotFoundError("no infra")),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", side_effect=ResourceNotFoundError("no net")),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter(nodes)),
        ):
            attrs = get_cluster_attributes()

        assert attrs.arch == expected_arch, f"Expected arch={expected_arch!r}, got {attrs.arch!r}"

    @pytest.mark.parametrize(
        ("cv_instance", "infra_instance", "expected_ocp", "expected_cluster", "expected_domain"),
        [
            (
                SimpleNamespace(status=SimpleNamespace(), spec=SimpleNamespace(clusterID="uuid-only")),
                SimpleNamespace(status=SimpleNamespace(infrastructureName="cluster-only")),
                None,
                "cluster-only",
                None,
            ),
            (
                SimpleNamespace(
                    status=SimpleNamespace(desired=SimpleNamespace(version="4.20.9")),
                    spec=SimpleNamespace(),
                ),
                SimpleNamespace(
                    status=SimpleNamespace(apiServerURL="https://api.only-domain.itup.cnv-qe.rhood.us:6443")
                ),
                "4.20.9",
                None,
                "itup.cnv-qe.rhood.us",
            ),
        ],
    )
    def test_independent_field_degradation(
        self,
        cv_instance: SimpleNamespace,
        infra_instance: SimpleNamespace,
        expected_ocp: str | None,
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
            patch(target=f"{CLUSTER_INFO_MODULE}.Subscription.get", return_value=iter([])),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", return_value=cv_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", return_value=infra_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", return_value=None),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", side_effect=ResourceNotFoundError("no net")),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter([])),
        ):
            attrs = get_cluster_attributes()

        assert attrs == ClusterAttributes(
            cnv_xy_version=None,
            cnv_version=None,
            hco_bundle_version=None,
            ocp_version=expected_ocp,
            cnv_channel=None,
            iib_image=None,
            cluster=expected_cluster,
            cluster_domain=expected_domain,
            cluster_id=expected_cluster,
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
            patch(target=f"{CLUSTER_INFO_MODULE}.Subscription.get", side_effect=ApiException(status=403)),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_clusterversion", side_effect=HTTPError("timeout")),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_infrastructure", return_value=infra_mock),
            patch(target=f"{CLUSTER_INFO_MODULE}.get_default_storage_class", side_effect=ValueError("no default sc")),
            patch(target=f"{CLUSTER_INFO_MODULE}.ClusterNetwork", side_effect=ApiException(status=403)),
            patch(target=f"{CLUSTER_INFO_MODULE}.Node.get", return_value=iter(nodes)),
        ):
            attrs = get_cluster_attributes()

        assert attrs == ClusterAttributes(
            cnv_xy_version=None,
            cnv_version=None,
            hco_bundle_version=None,
            ocp_version=None,
            cnv_channel=None,
            iib_image=None,
            cluster="bm15a",
            cluster_domain="example.com",
            cluster_id="bm15a",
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
            patch(target=f"{CLUSTER_INFO_MODULE}.Subscription.get", return_value=iter([])),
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
                target=f"{CLUSTER_INFO_MODULE}.Subscription.get",
                side_effect=ResourceNotFoundError("Subscription CRD missing"),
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
        """Verify all thirteen populated attributes map to their suite tag keys in canonical order."""
        tags = cluster_attributes_to_tags(
            cluster_attrs=ClusterAttributes(
                cnv_xy_version="4.20",
                cnv_version="4.20.2",
                hco_bundle_version="v4.20.2.rhel9-72",
                ocp_version="4.20.5",
                cnv_channel="stable",
                iib_image="registry-proxy.engineering.redhat.com/rh-osbs/iib:123456",
                cluster="bm15a-tlv2",
                cluster_domain="itup.cnv-qe.rhood.us",
                cluster_id="bm15a-tlv2",
                storage_class="ocs-storagecluster-ceph-rbd",
                cni="OVNKubernetes",
                ip_stack="dual",
                arch="multi",
            ),
        )
        expected_items = [
            ("cnv_xy_version", "4.20"),
            ("cnv_version", "4.20.2"),
            ("hco_bundle_version", "v4.20.2.rhel9-72"),
            ("ocp_version", "4.20.5"),
            ("cnv_channel", "stable"),
            ("iib_image", "registry-proxy.engineering.redhat.com/rh-osbs/iib:123456"),
            ("cluster", "bm15a-tlv2"),
            ("cluster_domain", "itup.cnv-qe.rhood.us"),
            ("cluster_id", "bm15a-tlv2"),
            ("storage_class", "ocs-storagecluster-ceph-rbd"),
            ("cni", "OVNKubernetes"),
            ("ip_stack", "dual"),
            ("arch", "multi"),
        ]
        assert list(tags.items()) == expected_items, (
            f"Expected all thirteen tags in canonical order {expected_items!r}, got {list(tags.items())!r}"
        )

    def test_all_none_returns_empty_dict(self) -> None:
        """Verify an empty ClusterAttributes produces an empty tag dict."""
        tags = cluster_attributes_to_tags(cluster_attrs=ClusterAttributes())
        assert tags == {}, f"Expected empty dict, got {tags!r}"
