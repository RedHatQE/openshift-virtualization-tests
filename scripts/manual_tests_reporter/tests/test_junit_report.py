"""Tests for scripts.manual_tests_reporter.junit_report module."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import patch
from xml.etree.ElementTree import fromstring

import pytest

from scripts.manual_tests_reporter import junit_report as junit_report_module
from scripts.manual_tests_reporter.junit_report import (
    _EXCLUDE_FROM_TIER2_MARKERS,
    _TEAM_MARKERS,
    CLASSIFICATION_BY_DEFECT_LABEL,
    UNCLASSIFIED_LABEL,
    VALID_STATUSES,
    ManualTestResult,
    _format_duration,
    _node_id_to_classname_and_name,
    _sanitize_tag_text,
    _sanitize_tag_value,
    _sanitize_xml_text,
    build_default_job_name,
    build_junit_xml,
    classification_for_issue_type,
    derive_cnv_xy_version,
    normalize_job_display_name,
    normalize_job_name,
    normalize_suite_name,
    resolve_testcase_markers,
    write_junit_report,
)
from scripts.manual_tests_reporter.tests.utils import extract_ast_literal_assignment, read_element_properties

JUNIT_REPORT_MODULE = "scripts.manual_tests_reporter.junit_report"


class TestClassificationForIssueType:
    @pytest.mark.parametrize(
        ("issue_type_label", "expected"),
        [
            *CLASSIFICATION_BY_DEFECT_LABEL.items(),
            (None, "unknown"),
            ("", "unknown"),
            ("Unrecognized Label", "unknown"),
        ],
    )
    def test_maps_defect_labels(self, issue_type_label: str | None, expected: str) -> None:
        """Verify defect labels map to RootCoz classifications with 'unknown' fallback."""
        actual = classification_for_issue_type(issue_type_label=issue_type_label)
        assert actual == expected, f"Expected {expected!r} for {issue_type_label!r}, got {actual!r}"

    def test_valid_statuses_matches_expected_verdicts(self) -> None:
        """Verify VALID_STATUSES contains exactly PASSED, FAILED, and SKIPPED."""
        assert VALID_STATUSES == frozenset({"PASSED", "FAILED", "SKIPPED"}), (
            f"Unexpected VALID_STATUSES: {VALID_STATUSES!r}"
        )


class TestSanitizers:
    @pytest.mark.parametrize(
        ("raw_text", "expected"),
        [
            ("plain text", "plain text"),
            ("keep\ttab\nnewline\rcr", "keep\ttab\nnewline\rcr"),
            ("null\x00bell\x07vtab\x0bform\x0cunit\x1f", "nullbellvtabformunit"),
            ("surrogate\ud800end", "surrogateend"),
            ("nonchar\ufffeand\uffff", "noncharand"),
        ],
    )
    def test_sanitize_xml_text(self, raw_text: str, expected: str) -> None:
        """Verify XML 1.0 illegal control chars, surrogates, and noncharacters are stripped."""
        actual = _sanitize_xml_text(text=raw_text)
        assert actual == expected, f"Expected {expected!r}, got {actual!r}"

    @pytest.mark.parametrize(
        ("raw_text", "expected"),
        [
            ("bm15a-tlv2", "bm15a-tlv2"),
            ("tester@redhat.com", "tester@redhat.com"),
            ("v4.22:a/b+c_d", "v4.22:a/b+c_d"),
            ("gating and not tier3", "gating_and_not_tier3"),
            ("it's a 'value'!", "it_s_a__value__"),
            ("bad\x00key\ud800 name", "badkey_name"),
        ],
    )
    def test_sanitize_tag_text(self, raw_text: str, expected: str) -> None:
        """Verify illegal XML chars are removed and disallowed tag chars become underscores."""
        actual = _sanitize_tag_text(text=raw_text)
        assert actual == expected, f"Expected {expected!r}, got {actual!r}"

    @pytest.mark.parametrize(
        ("raw_text", "expected"),
        [
            ("CNV Network", "CNV Network"),
            ("tier2 and network", "tier2 and network"),
            ("  CNV Network  ", "CNV Network"),
            ("CNV\t\nNetwork\r\nTeam", "CNV Network Team"),
            ("bad\x00val\x07\ud800\ufffe name", "badval name"),
            ("\x00\x01\t\n ", ""),
        ],
    )
    def test_sanitize_tag_value(self, raw_text: str, expected: str) -> None:
        """Verify tag values preserve internal single spaces while removing illegal chars and collapsing tabs/newlines."""
        actual = _sanitize_tag_value(text=raw_text)
        assert actual == expected, f"Expected {expected!r} for {raw_text!r}, got {actual!r}"


class TestNormalizeSuiteName:
    @pytest.mark.parametrize(
        ("raw_name", "expected"),
        [
            ("manual-suite", "manual-suite"),
            ("  padded suite  ", "padded suite"),
            ("Manual\x01Suite\x00", "ManualSuite"),
        ],
    )
    def test_normalizes_valid_suite_names(self, raw_name: str, expected: str) -> None:
        """Verify valid suite names are sanitized and trimmed."""
        actual = normalize_suite_name(suite_name=raw_name)
        assert actual == expected, f"Expected {expected!r} for {raw_name!r}, got {actual!r}"

    @pytest.mark.parametrize("invalid_name", ["", "   \t\n", "\x00\x01\x1f", " \x01 "])
    def test_rejects_empty_after_sanitization(self, invalid_name: str) -> None:
        """Verify empty, whitespace-only, or control-char-only suite names raise ValueError."""
        with pytest.raises(expected_exception=ValueError, match="suite_name"):
            normalize_suite_name(suite_name=invalid_name)


class TestNormalizeJobName:
    @pytest.mark.parametrize(
        ("raw_name", "expected"),
        [
            ("manual-cnv-4.20-network", "manual-cnv-4.20-network"),
            ("ci/job:1.0+test@host", "ci/job:1.0+test@host"),
            ("  padded-job  ", "padded-job"),
            ("my custom job!", "my_custom_job_"),
            ("bad\x00job\x01 name", "badjob_name"),
        ],
    )
    def test_normalizes_valid_job_names(self, raw_name: str, expected: str) -> None:
        """Verify valid job names are trimmed and Datadog-tag-sanitized."""
        actual = normalize_job_name(job_name=raw_name)
        assert actual == expected, f"Expected {expected!r} for {raw_name!r}, got {actual!r}"

    @pytest.mark.parametrize("invalid_name", ["", "   \t\n", "\x01", "\x00\x1f", " \x01 "])
    def test_rejects_empty_after_sanitization(self, invalid_name: str) -> None:
        """Verify empty, whitespace-only, or control-char-only job names raise ValueError."""
        with pytest.raises(expected_exception=ValueError, match="job_name"):
            normalize_job_name(job_name=invalid_name)


class TestNormalizeJobDisplayName:
    @pytest.mark.parametrize(
        ("raw_name", "expected"),
        [
            ("CNV Network", "CNV Network"),
            ("  tier2 and network  ", "tier2 and network"),
            ("Manual\t\nRun\r\nSuite", "Manual Run Suite"),
            ("Job\x00\x01 Name", "Job Name"),
        ],
    )
    def test_normalizes_valid_display_names(self, raw_name: str, expected: str) -> None:
        """Verify display names preserve internal spaces while stripping control chars and outer whitespace."""
        actual = normalize_job_display_name(job_display_name=raw_name)
        assert actual == expected, f"Expected {expected!r} for {raw_name!r}, got {actual!r}"

    @pytest.mark.parametrize("invalid_name", ["", "   \t\n", "\x01", "\x00\x1f", " \x01 "])
    def test_rejects_empty_after_sanitization(self, invalid_name: str) -> None:
        """Verify blank or control-char-only display names raise ValueError."""
        with pytest.raises(expected_exception=ValueError, match="job_display_name"):
            normalize_job_display_name(job_display_name=invalid_name)


class TestFormatDuration:
    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (0.0, "0"),
            (-1.5, "0"),
            (0.001, "0"),
            (float("nan"), "0"),
            (float("inf"), "0"),
            (float("-inf"), "0"),
            (12.345, "12.35"),
            (42.5, "42.5"),
            (10.0, "10"),
        ],
    )
    def test_formats_duration(self, seconds: float, expected: str) -> None:
        """Verify duration clamping, rounding, and trailing-zero trimming."""
        actual = _format_duration(seconds=seconds)
        assert actual == expected, f"Expected {expected!r} for {seconds!r}, got {actual!r}"


class TestResolveTestcaseMarkers:
    @pytest.mark.parametrize(
        ("file_path", "explicit_markers", "arch", "expected"),
        [
            pytest.param(
                "tests/network/test_ping.py",
                [
                    "manual",
                    "polarion(CNV-1234)",
                    "parametrize(x, [1])",
                    "usefixtures(admin_client)",
                    "jira(CNV-999)",
                    "skip",
                    "skipif(True)",
                    "xfail",
                    "order(1)",
                    "dependency",
                    "filterwarnings(ignore)",
                    "tryfirst",
                    "trylast",
                    "timeout(60)",
                    "gating(fast)",
                    "SMOKE",
                ],
                "amd64",
                ("amd64", "gating", "network", "smoke", "tier2"),
                id="explicit-with-args-plumbing-filtered-network-tier2-amd64",
            ),
            pytest.param(
                "tests/install_upgrade_operators/test_hco.py",
                ["manual"],
                None,
                ("iuo", "tier2"),
                id="implicit-iuo-team-and-tier2",
            ),
            pytest.param(
                "tests/deprecated_api/test_v1alpha.py",
                ["manual"],
                "multi",
                (
                    "data_protection",
                    "infrastructure",
                    "iuo",
                    "network",
                    "observability",
                    "storage",
                    "tier2",
                    "virt",
                ),
                id="deprecated-api-multi-team-and-multi-arch-omitted",
            ),
            pytest.param(
                "tests/network/test_dpdk.py",
                ["manual", "tier3"],
                " ARM64 ",
                ("arm64", "network", "tier3"),
                id="tier3-suppresses-tier2-and-normalizes-arch",
            ),
            pytest.param(
                "tests/network/test_ovs.py",
                ["manual", "ovs_dpdk"],
                "",
                ("network", "ovs_dpdk"),
                id="ovs-dpdk-suppresses-tier2",
            ),
            pytest.param(
                "tests/chaos/test_pod_kill.py",
                ["manual"],
                "MULTI",
                ("chaos",),
                id="chaos-dir-adds-chaos-and-suppresses-tier2",
            ),
            pytest.param(
                "custom_dir/test_standalone.py",
                ["manual"],
                None,
                ("tier2",),
                id="path-outside-tests-gets-only-tier2",
            ),
            pytest.param(
                "tests/network/tests/storage/test_x.py",
                ["manual"],
                None,
                ("network", "tier2"),
                id="nested-tests-dir-uses-first-tests-component",
            ),
        ],
    )
    def test_resolves_markers(
        self,
        file_path: str,
        explicit_markers: list[str],
        arch: str | None,
        expected: tuple[str, ...],
    ) -> None:
        """Verify explicit, team, tier2, and arch marker resolution rules."""
        actual = resolve_testcase_markers(
            file_path=file_path,
            explicit_markers=explicit_markers,
            arch=arch,
        )
        assert actual == expected, (
            f"Expected {expected!r} for file_path={file_path!r}, explicit_markers={explicit_markers!r}, "
            f"arch={arch!r}; got {actual!r}"
        )

    def test_marker_tables_match_root_conftest(self) -> None:
        """Verify junit_report marker mirrors stay in sync with root conftest.py via AST parsing."""
        conftest_path = Path(__file__).resolve().parents[3] / "conftest.py"
        assert conftest_path.is_file(), f"Expected root conftest.py at {conftest_path}"

        raw_team_markers = extract_ast_literal_assignment(source_path=conftest_path, target_name="TEAM_MARKERS")
        assert isinstance(raw_team_markers, dict), f"Expected dict for TEAM_MARKERS, got {type(raw_team_markers)!r}"
        conftest_team_markers = {team: tuple(directories) for team, directories in raw_team_markers.items()}
        assert _TEAM_MARKERS == conftest_team_markers, (
            f"junit_report._TEAM_MARKERS drifted from conftest.TEAM_MARKERS: "
            f"{_TEAM_MARKERS!r} != {conftest_team_markers!r}"
        )

        raw_exclude_markers = extract_ast_literal_assignment(
            source_path=conftest_path,
            target_name="EXCLUDE_MARKER_FROM_TIER2_MARKER",
        )
        assert isinstance(raw_exclude_markers, list), (
            f"Expected list for EXCLUDE_MARKER_FROM_TIER2_MARKER, got {type(raw_exclude_markers)!r}"
        )
        conftest_exclude_markers = frozenset(raw_exclude_markers)
        assert _EXCLUDE_FROM_TIER2_MARKERS == conftest_exclude_markers, (
            f"junit_report._EXCLUDE_FROM_TIER2_MARKERS drifted from conftest.EXCLUDE_MARKER_FROM_TIER2_MARKER: "
            f"{_EXCLUDE_FROM_TIER2_MARKERS!r} != {conftest_exclude_markers!r}"
        )


class TestDeriveCnvXyVersion:
    @pytest.mark.parametrize(
        ("cnv_version", "expected"),
        [
            ("4.20.2", "4.20"),
            ("4.20-rc1", "4.20"),
            ("v4.20.2.rhel9-102", "4.20"),
            ("V4.20.0", "4.20"),
            (" 4.21 ", "4.21"),
            ("4.20", "4.20"),
            ("", None),
            ("   ", None),
            ("4", None),
            ("v4", None),
            ("custom-build", None),
            ("custom.build", None),
            ("4. .2", None),
            ("latest.nightly", None),
            (".20", None),
            ("4.", None),
            (".", None),
            ("v", None),
        ],
    )
    def test_derive_cnv_xy_version(self, cnv_version: str, expected: str | None) -> None:
        """Verify X.Y extraction from valid CNV versions and None fallback on invalid inputs."""
        actual = derive_cnv_xy_version(cnv_version=cnv_version)
        assert actual == expected, f"Expected {expected!r} for {cnv_version!r}, got {actual!r}"


class TestBuildDefaultJobName:
    @pytest.mark.parametrize(
        ("rel_path", "cnv_xy_version", "marker", "arch", "expected"),
        [
            ("tests/storage/cdi", "4.20", None, None, "manual-cnv-4.20-storage-cdi"),
            ("tests/storage/cdi/deep/sub", "4.20", None, None, "manual-cnv-4.20-storage-cdi"),
            ("tests/network", "4.20", None, None, "manual-cnv-4.20-network"),
            ("tests/storage/test_cdi.py", "4.20", None, None, "manual-cnv-4.20-storage-test-cdi"),
            ("tests/test_single.py", "4.20", None, None, "manual-cnv-4.20-test-single"),
            ("tests", "4.20", "tier2 and storage", None, "manual-cnv-4.20-tier2-storage"),
            ("tests", "4.20", "smoke OR not tier3", None, "manual-cnv-4.20-smoke-tier3"),
            ("tests", "4.20", "and or not", None, "manual-cnv-4.20-pytest"),
            ("tests", "4.20", "!!!", None, "manual-cnv-4.20-pytest"),
            ("tests", "4.20", None, None, "manual-cnv-4.20-pytest"),
            ("tests", "4.20", "   ", None, "manual-cnv-4.20-pytest"),
            ("custom_suite", "4.20", None, None, "manual-cnv-4.20-pytest"),
            ("tests/storage/cdi", None, None, None, "manual-storage-cdi"),
            ("tests/storage/cdi", "   ", None, None, "manual-storage-cdi"),
            ("tests/storage", "4.20 beta", None, None, "manual-cnv-4.20-beta-storage"),
            ("tests/storage", "\x01", None, None, "manual-storage"),
            ("tests", None, None, None, "manual-pytest"),
            ("tests/storage/cdi", "4.20", None, "amd64", "manual-cnv-4.20-storage-cdi"),
            ("tests/storage/cdi", "4.20", None, "AMD64", "manual-cnv-4.20-storage-cdi"),
            ("tests/storage/cdi", "4.20", None, "arm64", "manual-cnv-4.20-storage-cdi-arm64"),
            ("tests/storage/cdi", "4.20", None, "s390x", "manual-cnv-4.20-storage-cdi-s390x"),
            ("tests/storage/cdi", "4.20", None, "   ", "manual-cnv-4.20-storage-cdi"),
            ("tests/net@work!!/sub__dir", "4.20", None, None, "manual-cnv-4.20-net-work-sub-dir"),
            (
                "tests/very_long_domain_name_12345/and_another_very_long_segment_67890",
                "4.20",
                None,
                None,
                "manual-cnv-4.20-very-long-domain-name-12345-and-another",
            ),
        ],
    )
    def test_builds_expected_job_name(
        self,
        tmp_path: Path,
        rel_path: str,
        cnv_xy_version: str | None,
        marker: str | None,
        arch: str | None,
        expected: str,
    ) -> None:
        """Verify job_name construction across paths, markers, versions, arches, and truncation."""
        actual = build_default_job_name(
            tests_dir=tmp_path / rel_path,
            cnv_xy_version=cnv_xy_version,
            marker=marker,
            arch=arch,
        )
        assert actual == expected, (
            f"Expected {expected!r} for rel_path={rel_path!r}, cnv_xy_version={cnv_xy_version!r}, "
            f"marker={marker!r}, arch={arch!r}; got {actual!r}"
        )
        assert not actual.endswith("-"), f"Expected no trailing '-' in job_name, got {actual!r}"


class TestNodeIdToClassnameAndName:
    @pytest.mark.parametrize(
        ("node_id", "expected"),
        [
            ("tests/foo/test_bar.py::TestClass::test_method", ("tests.foo.test_bar.TestClass", "test_method")),
            ("tests/foo/test_bar.py::test_func", ("tests.foo.test_bar", "test_func")),
            ("tests/foo/test_bar.py::TestClass::test_param[1]", ("tests.foo.test_bar.TestClass", "test_param[1]")),
            (
                "tests/net/test_ipv6.py::TestIPv6::test_ping[fd00::1]",
                ("tests.net.test_ipv6.TestIPv6", "test_ping[fd00::1]"),
            ),
            (
                "tests/net/test_ipv6.py::test_ping[fd00::1-2001:db8::2]",
                ("tests.net.test_ipv6", "test_ping[fd00::1-2001:db8::2]"),
            ),
            (
                "tests/foo/test_bar.py::TestClass::Nested::test_deep",
                ("tests.foo.test_bar.TestClass.Nested", "test_deep"),
            ),
            ("standalone_without_separator", ("standalone_without_separator", "standalone_without_separator")),
        ],
    )
    def test_matches_pytest_junitxml_format(self, node_id: str, expected: tuple[str, str]) -> None:
        """Verify classname and name match pytest's junitxml splitting rules."""
        actual = _node_id_to_classname_and_name(node_id=node_id)
        assert actual == expected, f"Expected {expected!r} for {node_id!r}, got {actual!r}"


class TestBuildJunitXml:
    @pytest.mark.parametrize("invalid_suite_name", ["", "   ", "\x00\x01"])
    def test_empty_suite_name_raises(self, invalid_suite_name: str) -> None:
        """Verify empty, whitespace-only, or control-char-only suite_name raises ValueError."""
        with pytest.raises(expected_exception=ValueError, match="suite_name"):
            build_junit_xml(results=[], suite_name=invalid_suite_name)

    @pytest.mark.parametrize("invalid_status", ["passed", "ERROR", ""])
    def test_invalid_status_raises(self, invalid_status: Any) -> None:
        """Verify results with a status outside VALID_STATUSES raise ValueError."""
        results = [ManualTestResult(test="tests/net/test_a.py::test_one", status=invalid_status)]
        with pytest.raises(expected_exception=ValueError, match="Invalid status"):
            build_junit_xml(results=results, suite_name="manual-suite")

    def test_structure_counts_declaration_and_timestamp(self) -> None:
        """Verify XML declaration, testsuite attributes, counts, and ISO-8601 UTC timestamp."""
        results = [
            ManualTestResult(test="tests/net/test_a.py::TestA::test_pass", status="PASSED"),
            ManualTestResult(
                test="tests/net/test_a.py::TestA::test_fail",
                status="FAILED",
                comment="ping failed",
                issue_type_label="Product Bug",
            ),
            ManualTestResult(test="tests/net/test_a.py::test_skip", status="SKIPPED", comment="n/a"),
        ]
        xml_content = build_junit_xml(results=results, suite_name="manual-suite")

        assert xml_content.startswith('<?xml version="1.0" encoding="UTF-8"?>\n'), (
            f"Expected UTF-8 XML declaration at start, got {xml_content[:60]!r}"
        )
        root = fromstring(text=xml_content)
        assert root.tag == "testsuites", f"Expected <testsuites> root, got <{root.tag}>"
        suite = root.find("testsuite")
        assert suite is not None, "Expected a <testsuite> element"
        assert suite.get("name") == "manual-suite", f"Unexpected suite name: {suite.get('name')!r}"
        assert suite.get("tests") == "3", f"Expected tests='3', got {suite.get('tests')!r}"
        assert suite.get("failures") == "1", f"Expected failures='1', got {suite.get('failures')!r}"
        assert suite.get("errors") == "0", f"Expected errors='0', got {suite.get('errors')!r}"
        assert suite.get("skipped") == "1", f"Expected skipped='1', got {suite.get('skipped')!r}"
        assert suite.get("time") == "0", f"Expected time='0', got {suite.get('time')!r}"
        timestamp = suite.get("timestamp") or ""
        assert re.fullmatch(pattern=r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", string=timestamp), (
            f"Expected ISO-8601 UTC Z timestamp, got {timestamp!r}"
        )

    def test_suite_properties_emitted_and_sanitized(self) -> None:
        """Verify suite tags preserve internal spaces, collapse tabs/newlines, and drop empty entries."""
        xml_content = build_junit_xml(
            results=[ManualTestResult(test="tests/net/test_a.py::test_one", status="PASSED")],
            suite_name="pytest",
            suite_tags={
                "cluster": "bm15a-tlv2",
                "storage_class": "ocs-storagecluster-ceph-rbd",
                "cni": "OVNKubernetes",
                "ip_stack": "dual",
                "arch": "amd64",
                "MARKER": "tier2 and network",
                "team": "CNV Network",
                "job_display_name": "Manual\t\nRun",
                "empty_val": "   ",
                "   ": "ignored",
            },
        )
        suite = fromstring(text=xml_content).find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        props = read_element_properties(parent=suite)
        assert props == {
            "dd_tags[cluster]": "bm15a-tlv2",
            "dd_tags[storage_class]": "ocs-storagecluster-ceph-rbd",
            "dd_tags[cni]": "OVNKubernetes",
            "dd_tags[ip_stack]": "dual",
            "dd_tags[arch]": "amd64",
            "dd_tags[marker]": "tier2 and network",
            "dd_tags[team]": "CNV Network",
            "dd_tags[job_display_name]": "Manual Run",
        }, f"Unexpected suite properties: {props!r}"

    def test_durations_summed_on_suite_and_emitted_per_testcase(self) -> None:
        """Verify testcase durations emit per-testcase time and sum into testsuite time."""
        results = [
            ManualTestResult(test="tests/net/test_a.py::test_fast", status="PASSED", duration_seconds=12.345),
            ManualTestResult(test="tests/net/test_a.py::test_slow", status="FAILED", duration_seconds=42.5),
            ManualTestResult(test="tests/net/test_a.py::test_neg", status="SKIPPED", duration_seconds=-3.0),
        ]
        suite = fromstring(text=build_junit_xml(results=results, suite_name="pytest")).find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        assert suite.get("time") == "54.84", f"Expected summed suite time='54.84', got {suite.get('time')!r}"
        testcase_times = [case.get("time") for case in suite.findall("testcase")]
        assert testcase_times == ["12.35", "42.5", "0"], f"Unexpected testcase times: {testcase_times!r}"

    def test_non_finite_durations_clamped_and_excluded_from_suite_sum(self) -> None:
        """Verify NaN, +inf, and -inf durations format as '0' and are excluded from testsuite time."""
        results = [
            ManualTestResult(test="tests/net/test_a.py::test_valid", status="PASSED", duration_seconds=12.5),
            ManualTestResult(test="tests/net/test_a.py::test_nan", status="PASSED", duration_seconds=float("nan")),
            ManualTestResult(test="tests/net/test_a.py::test_pos_inf", status="FAILED", duration_seconds=float("inf")),
            ManualTestResult(
                test="tests/net/test_a.py::test_neg_inf",
                status="SKIPPED",
                duration_seconds=float("-inf"),
            ),
        ]
        suite = fromstring(text=build_junit_xml(results=results, suite_name="pytest")).find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        assert suite.get("time") == "12.5", (
            f"Expected non-finite durations excluded from suite time '12.5', got {suite.get('time')!r}"
        )
        testcase_times = [case.get("time") for case in suite.findall("testcase")]
        assert testcase_times == ["12.5", "0", "0", "0"], (
            f"Expected non-finite testcase times formatted as '0', got {testcase_times!r}"
        )

    def test_testcase_marker_properties_precede_polarion_and_classification(self) -> None:
        """Verify per-test dd_tags[test.marker.*] properties are emitted before polarion_id and tfa.classification."""
        results = [
            ManualTestResult(
                test="tests/network/test_a.py::test_fail",
                status="FAILED",
                issue_type_label="Product Bug",
                markers=("tier2", "Network", "amd64", "network", "   "),
            )
        ]
        suite = fromstring(
            text=build_junit_xml(
                results=results,
                suite_name="pytest",
                polarion_lookup={"tests/network/test_a.py::test_fail": "CNV-2001"},
            )
        ).find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        testcase = suite.find("testcase")
        assert testcase is not None, "Expected <testcase> element"
        props = read_element_properties(parent=testcase)
        expected_ordered = [
            ("dd_tags[test.marker.amd64]", "true"),
            ("dd_tags[test.marker.network]", "true"),
            ("dd_tags[test.marker.tier2]", "true"),
            ("dd_tags[polarion_id]", "CNV-2001"),
            ("dd_tags[tfa.classification]", "product_bug"),
        ]
        assert list(props.items()) == expected_ordered, (
            f"Expected ordered properties {expected_ordered!r}, got {list(props.items())!r}"
        )

    @pytest.mark.parametrize("suite_tags", [None, {}, {"cluster": "   "}])
    def test_suite_properties_omitted_when_empty(self, suite_tags: dict[str, str] | None) -> None:
        """Verify <testsuite><properties> is omitted when no non-empty suite tags are provided."""
        xml_content = build_junit_xml(
            results=[ManualTestResult(test="tests/net/test_a.py::test_one", status="PASSED")],
            suite_name="pytest",
            suite_tags=suite_tags,
        )
        suite = fromstring(text=xml_content).find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        assert suite.find("properties") is None, f"Expected no suite <properties> for {suite_tags!r}"

    def test_testcase_file_attribute_resolution(self) -> None:
        """Verify file attribute uses explicit file_path, falls back to node_id path, or is omitted."""
        results = [
            ManualTestResult(
                test="tests/net/test_a.py::test_explicit",
                status="PASSED",
                file_path="custom/path/test_a.py",
            ),
            ManualTestResult(
                test="tests/net/test_b.py::TestB::test_derived",
                status="PASSED",
                file_path=None,
            ),
            ManualTestResult(
                test="bare_node_id",
                status="PASSED",
                file_path=None,
            ),
        ]
        suite = fromstring(text=build_junit_xml(results=results, suite_name="pytest")).find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        testcases = suite.findall("testcase")
        assert len(testcases) == 3, f"Expected 3 testcases, got {len(testcases)}"
        assert testcases[0].get("file") == "custom/path/test_a.py", (
            f"Expected explicit file_path, got {testcases[0].get('file')!r}"
        )
        assert testcases[1].get("file") == "tests/net/test_b.py", (
            f"Expected derived file_path, got {testcases[1].get('file')!r}"
        )
        assert testcases[2].get("file") is None, f"Expected omitted file attribute, got {testcases[2].get('file')!r}"
        assert all(testcase.get("time") == "0" for testcase in testcases), "Expected time='0' on every testcase"

    def test_testcase_properties_failure_and_skipped_elements(self) -> None:
        """Verify per-test properties, <failure>, and <skipped> rendering across verdicts."""
        results = [
            ManualTestResult(test="tests/net/test_a.py::test_pass_plain", status="PASSED"),
            ManualTestResult(test="tests/net/test_a.py::test_pass_polarion", status="PASSED"),
            ManualTestResult(
                test="tests/net/test_a.py::test_fail_with_comment",
                status="FAILED",
                comment="interface down",
                issue_type_label="System Issue",
            ),
            ManualTestResult(
                test="tests/net/test_a.py::test_fail_unclassified",
                status="FAILED",
                comment="",
                issue_type_label=None,
            ),
            ManualTestResult(test="tests/net/test_a.py::test_skip_comment", status="SKIPPED", comment="no hardware"),
            ManualTestResult(test="tests/net/test_a.py::test_skip_plain", status="SKIPPED", comment=""),
        ]
        polarion_lookup = {
            "tests/net/test_a.py::test_pass_polarion": "CNV-1001",
            "tests/net/test_a.py::test_fail_with_comment": "CNV-1002",
        }
        suite = fromstring(
            text=build_junit_xml(results=results, suite_name="pytest", polarion_lookup=polarion_lookup)
        ).find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        cases = {case.get("name"): case for case in suite.findall("testcase")}

        # Passed without polarion_id -> no <properties>
        assert cases["test_pass_plain"].find("properties") is None, (
            "Expected no <properties> on passed test without polarion_id"
        )

        # Passed with polarion_id -> only polarion_id property
        assert read_element_properties(parent=cases["test_pass_polarion"]) == {
            "dd_tags[polarion_id]": "CNV-1001",
        }, "Expected dd_tags[polarion_id] on passed test with Polarion ID"

        # Failed with comment + defect + polarion_id
        fail_with_comment = cases["test_fail_with_comment"]
        assert read_element_properties(parent=fail_with_comment) == {
            "dd_tags[polarion_id]": "CNV-1002",
            "dd_tags[tfa.classification]": "infrastructure",
        }, "Expected both polarion_id and tfa.classification on failed test"
        failure_elem = fail_with_comment.find("failure")
        assert failure_elem is not None, "Expected <failure> element"
        assert failure_elem.get("type") == "System Issue", f"Unexpected failure type: {failure_elem.get('type')!r}"
        assert failure_elem.get("message") == "interface down", (
            f"Unexpected failure message: {failure_elem.get('message')!r}"
        )
        assert failure_elem.text == "System Issue: interface down", f"Unexpected failure text: {failure_elem.text!r}"

        # Failed without comment or defect label
        fail_unclassified = cases["test_fail_unclassified"]
        assert read_element_properties(parent=fail_unclassified) == {
            "dd_tags[tfa.classification]": "unknown",
        }, "Expected 'unknown' classification when issue_type_label is None"
        unclassified_elem = fail_unclassified.find("failure")
        assert unclassified_elem is not None, "Expected <failure> element on unclassified failure"
        assert unclassified_elem.get("type") == UNCLASSIFIED_LABEL, (
            f"Expected {UNCLASSIFIED_LABEL!r}, got {unclassified_elem.get('type')!r}"
        )
        assert unclassified_elem.get("message") == "", (
            f"Expected empty message, got {unclassified_elem.get('message')!r}"
        )
        assert unclassified_elem.text == UNCLASSIFIED_LABEL, f"Unexpected failure text: {unclassified_elem.text!r}"

        # Skipped with comment vs without comment
        skipped_with_comment = cases["test_skip_comment"].find("skipped")
        assert skipped_with_comment is not None, "Expected <skipped> element"
        assert skipped_with_comment.get("message") == "no hardware", (
            f"Expected skip message 'no hardware', got {skipped_with_comment.get('message')!r}"
        )
        skipped_plain = cases["test_skip_plain"].find("skipped")
        assert skipped_plain is not None, "Expected <skipped/> element"
        assert skipped_plain.attrib == {}, f"Expected no attributes on plain <skipped/>, got {skipped_plain.attrib!r}"

    def test_illegal_xml_chars_and_surrogates_stripped(self) -> None:
        """Verify illegal XML control chars and lone surrogates are stripped before serialization."""
        results = [
            ManualTestResult(
                test="tests/net/test_a.py::test_bad\x00",
                status="FAILED",
                comment="boom\x01\ud800\ufffe",
                issue_type_label="Product\x02 Bug",
            )
        ]
        xml_content = build_junit_xml(results=results, suite_name="Manual\x01Suite")
        xml_content.encode(encoding="utf-8")
        assert "\ud800" not in xml_content, "Expected lone surrogate removed"
        suite = fromstring(text=xml_content).find("testsuite")
        assert suite is not None, "Expected parseable <testsuite>"
        assert suite.get("name") == "ManualSuite", f"Expected sanitized suite name, got {suite.get('name')!r}"
        failure = suite.find("testcase/failure")
        assert failure is not None, "Expected <failure> element"
        assert failure.get("message") == "boom", f"Expected sanitized failure message, got {failure.get('message')!r}"
        assert failure.get("type") == "Product Bug", f"Expected sanitized failure type, got {failure.get('type')!r}"


class TestWriteJunitReport:
    def test_writes_utf8_xml_atomically_without_partial_leftover(self, tmp_path: Path) -> None:
        """Verify report is written as valid UTF-8 and no sibling .partial file remains."""
        xml_path = tmp_path / "report.xml"
        xml_content = build_junit_xml(
            results=[ManualTestResult(test="tests/net/test_a.py::test_ok", status="PASSED")],
            suite_name="suite-✓",
        )
        write_junit_report(xml_path=xml_path, xml_content=xml_content)

        assert xml_path.read_text(encoding="utf-8") == xml_content, "Written XML content did not match input"
        remaining_files = list(tmp_path.iterdir())
        assert remaining_files == [xml_path], (
            f"Expected only {xml_path} with no .partial files, found {remaining_files!r}"
        )

    def test_rejects_symlink_destination(self, tmp_path: Path) -> None:
        """Verify writing through a symlink destination raises OSError and leaves target intact."""
        target = tmp_path / "target.xml"
        target.write_text(data="original", encoding="utf-8")
        symlink_path = tmp_path / "report.xml"
        symlink_path.symlink_to(target=target)

        with pytest.raises(expected_exception=OSError, match="symlink"):
            write_junit_report(xml_path=symlink_path, xml_content="<testsuites/>")

        assert target.read_text(encoding="utf-8") == "original", "Expected symlink target to remain untouched"

    def test_enforces_max_junit_bytes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify payloads at or above MAX_JUNIT_BYTES raise ValueError without writing."""
        monkeypatch.setattr(target=junit_report_module, name="MAX_JUNIT_BYTES", value=64)
        xml_path = tmp_path / "oversized.xml"
        oversized_payload = "<testsuites>" + ("x" * 64) + "</testsuites>"

        with pytest.raises(expected_exception=ValueError, match="exceeds"):
            write_junit_report(xml_path=xml_path, xml_content=oversized_payload)

        assert not xml_path.exists(), "Expected no file written when payload exceeds MAX_JUNIT_BYTES"

    def test_cleans_up_partial_on_replace_failure(self, tmp_path: Path) -> None:
        """Verify the temporary .partial file is removed if os.replace raises OSError."""
        xml_path = tmp_path / "report.xml"
        with (
            patch(target=f"{JUNIT_REPORT_MODULE}.os.replace", side_effect=OSError("disk full")),
            pytest.raises(expected_exception=OSError, match="disk full"),
        ):
            write_junit_report(xml_path=xml_path, xml_content="<testsuites/>")

        remaining_files = list(tmp_path.iterdir())
        assert remaining_files == [], f"Expected temporary .partial cleaned up on failure, found {remaining_files!r}"

    def test_writes_report_with_long_basename_without_partial_leftover(self, tmp_path: Path) -> None:
        """Verify writing to a 245-character basename succeeds without leaving .manual-report-*.partial files."""
        long_path = tmp_path / f"{'r' * 241}.xml"
        xml_content = "<testsuites/>"

        write_junit_report(xml_path=long_path, xml_content=xml_content)

        assert long_path.read_text(encoding="utf-8") == xml_content, "Written XML content did not match input"
        remaining_files = list(tmp_path.iterdir())
        assert remaining_files == [long_path], (
            f"Expected only {long_path} with no .manual-report-*.partial files, found {remaining_files!r}"
        )
