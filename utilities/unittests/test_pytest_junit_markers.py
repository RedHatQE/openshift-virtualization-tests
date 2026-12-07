"""Unit and integration tests for utilities.pytest_junit_markers."""

from __future__ import annotations

from os import environ, pathsep
from pathlib import Path
from sys import executable
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree

from pyhelper_utils.shell import run_command
from pytest import Stash, fixture

from utilities.pytest_junit_markers import (
    EXCLUDED_PROJECT_MARKERS,
    PROJECT_MARKERS_KEY,
    _parse_marker_names,
    pytest_collection_modifyitems,
    pytest_configure,
    record_item_markers_for_datadog,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestParseMarkerNames:
    """Test cases for _parse_marker_names."""

    def test_parses_plain_marker_names(self) -> None:
        """Plain marker names without descriptions are returned as a frozenset."""
        result = _parse_marker_names(marker_lines=["smoke", "gating", "virt"])
        assert result == frozenset({"smoke", "gating", "virt"}), f"Unexpected parsed markers: {result}"

    def test_parses_markers_with_descriptions(self) -> None:
        """Marker entries with ': description' keep only the marker name."""
        result = _parse_marker_names(
            marker_lines=[
                "tier2: customer use case tests",
                "special_infra: requires hardware: gpu or sriov",
            ]
        )
        assert result == frozenset({"tier2", "special_infra"}), f"Unexpected parsed markers: {result}"

    def test_parses_markers_with_arguments_and_descriptions(self) -> None:
        """Marker entries with '(arg): description' strip the argument signature."""
        result = _parse_marker_names(
            marker_lines=[
                "jira(ticket_id): link test to jira issue",
                "order(index): execution order",
                "custom_arg(flag)",
            ]
        )
        assert result == frozenset({"jira", "order", "custom_arg"}), f"Unexpected parsed markers: {result}"

    def test_strips_leading_and_trailing_whitespace(self) -> None:
        """Whitespace around lines and marker names is stripped."""
        result = _parse_marker_names(
            marker_lines=[
                "   smoke   ",
                "\t tier3 : complex tests  ",
                "  sriov (nic) : SR-IOV tests ",
            ]
        )
        assert result == frozenset({"smoke", "tier3", "sriov"}), f"Unexpected parsed markers: {result}"

    def test_skips_blank_comment_and_unnamed_lines(self) -> None:
        """Blank lines, comment lines, and lines with empty names are ignored."""
        result = _parse_marker_names(
            marker_lines=[
                "",
                "   ",
                "\t\n",
                "# top-level comment",
                "   # indented comment",
                ": description without name",
                "(arg): missing marker name",
                "amd64: x86_64 architecture",
                "amd64: duplicate entry",
            ]
        )
        assert result == frozenset({"amd64"}), f"Unexpected parsed markers: {result}"

    def test_empty_input_returns_empty_frozenset(self) -> None:
        """Empty marker list returns an empty frozenset."""
        result = _parse_marker_names(marker_lines=[])
        assert result == frozenset(), f"Expected empty frozenset, got: {result}"


class TestPytestConfigure:
    """Test cases for pytest_configure hook."""

    def test_snapshots_ini_markers_and_subtracts_excluded_markers(self) -> None:
        """Project markers from pytest.ini are stashed with excluded markers removed."""
        mock_config = MagicMock()
        mock_config.stash = Stash()
        mock_config.getini.return_value = [
            "smoke: smoke suite",
            "tier2: default tier",
            "virt: virtualization team",
            "# comment line",
            "",
            *(f"{marker_name}: excluded plumbing marker" for marker_name in sorted(EXCLUDED_PROJECT_MARKERS)),
        ]

        pytest_configure(config=mock_config)

        mock_config.getini.assert_called_once_with(name="markers")
        stashed_markers = mock_config.stash[PROJECT_MARKERS_KEY]
        assert isinstance(stashed_markers, frozenset), "Stashed project markers must be a frozenset"
        assert stashed_markers == frozenset({"smoke", "tier2", "virt"}), (
            f"Unexpected stashed markers: {stashed_markers}"
        )
        assert stashed_markers.isdisjoint(EXCLUDED_PROJECT_MARKERS), (
            f"Excluded markers leaked into stash: {stashed_markers & EXCLUDED_PROJECT_MARKERS}"
        )

    def test_empty_ini_markers_stashes_empty_frozenset(self) -> None:
        """Empty markers ini value stashes an empty frozenset."""
        mock_config = MagicMock()
        mock_config.stash = Stash()
        mock_config.getini.return_value = []

        pytest_configure(config=mock_config)

        assert mock_config.stash[PROJECT_MARKERS_KEY] == frozenset(), "Expected empty frozenset in config stash"


class TestRecordItemMarkersForDatadog:
    """Test cases for record_item_markers_for_datadog."""

    def test_emits_allowed_markers_sorted_alphabetically(self) -> None:
        """Allowed markers are emitted as sorted dd_tags user properties."""
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [
            SimpleNamespace(name="virt"),
            SimpleNamespace(name="amd64"),
            SimpleNamespace(name="gating"),
        ]

        record_item_markers_for_datadog(
            item=mock_item,
            allowed_markers=frozenset({"amd64", "gating", "virt", "unused"}),
        )

        assert mock_item.user_properties == [
            ("dd_tags[test.marker.amd64]", "true"),
            ("dd_tags[test.marker.gating]", "true"),
            ("dd_tags[test.marker.virt]", "true"),
        ], f"Unexpected user_properties: {mock_item.user_properties}"

    def test_deduplicates_repeated_markers(self) -> None:
        """Markers applied at multiple levels (e.g., module and function) are emitted once."""
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [
            SimpleNamespace(name="tier2"),
            SimpleNamespace(name="smoke"),
            SimpleNamespace(name="tier2"),
            SimpleNamespace(name="smoke"),
        ]

        record_item_markers_for_datadog(
            item=mock_item,
            allowed_markers=frozenset({"smoke", "tier2"}),
        )

        assert mock_item.user_properties == [
            ("dd_tags[test.marker.smoke]", "true"),
            ("dd_tags[test.marker.tier2]", "true"),
        ], f"Repeated markers were not deduplicated: {mock_item.user_properties}"

    def test_ignores_disallowed_builtin_and_excluded_markers(self) -> None:
        """Builtin pytest markers and repo-excluded markers are not recorded."""
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [
            SimpleNamespace(name="parametrize"),
            SimpleNamespace(name="usefixtures"),
            SimpleNamespace(name="skip"),
            SimpleNamespace(name="xfail"),
            SimpleNamespace(name="jira"),
            SimpleNamespace(name="order"),
            SimpleNamespace(name="network"),
        ]

        record_item_markers_for_datadog(
            item=mock_item,
            allowed_markers=frozenset({"network", "smoke"}),
        )

        assert mock_item.user_properties == [
            ("dd_tags[test.marker.network]", "true"),
        ], f"Disallowed markers leaked into user_properties: {mock_item.user_properties}"

    def test_preserves_existing_user_properties(self) -> None:
        """Existing item.user_properties entries are preserved untouched."""
        existing_properties = [("polarion-testcase-id", "sample-case-id"), ("custom_key", "custom_value")]
        mock_item = MagicMock()
        mock_item.user_properties = list(existing_properties)
        mock_item.iter_markers.return_value = [SimpleNamespace(name="gating")]

        record_item_markers_for_datadog(
            item=mock_item,
            allowed_markers=frozenset({"gating"}),
        )

        assert mock_item.user_properties == [
            *existing_properties,
            ("dd_tags[test.marker.gating]", "true"),
        ], f"Existing user_properties were modified: {mock_item.user_properties}"

    def test_idempotent_when_called_twice(self) -> None:
        """Calling record_item_markers_for_datadog twice does not duplicate marker properties."""
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [
            SimpleNamespace(name="virt"),
            SimpleNamespace(name="smoke"),
        ]
        allowed_markers = frozenset({"smoke", "virt"})

        record_item_markers_for_datadog(item=mock_item, allowed_markers=allowed_markers)
        record_item_markers_for_datadog(item=mock_item, allowed_markers=allowed_markers)

        assert mock_item.user_properties == [
            ("dd_tags[test.marker.smoke]", "true"),
            ("dd_tags[test.marker.virt]", "true"),
        ], f"Calling record_item_markers_for_datadog twice produced duplicates: {mock_item.user_properties}"

    def test_skips_existing_dd_tag_property_and_handles_unhashable_property_values(self) -> None:
        """Pre-existing dd_tags properties are not duplicated even with unhashable user_properties values."""
        existing_properties = [
            ("unhashable_metadata", {"nested": ["value"]}),
            ("dd_tags[test.marker.smoke]", "true"),
        ]
        mock_item = MagicMock()
        mock_item.user_properties = list(existing_properties)
        mock_item.iter_markers.return_value = [
            SimpleNamespace(name="smoke"),
            SimpleNamespace(name="tier2"),
        ]

        record_item_markers_for_datadog(
            item=mock_item,
            allowed_markers=frozenset({"smoke", "tier2"}),
        )

        assert mock_item.user_properties == [
            *existing_properties,
            ("dd_tags[test.marker.tier2]", "true"),
        ], f"Unexpected user_properties after deduplication: {mock_item.user_properties}"

    def test_does_nothing_when_no_allowed_markers_present(self) -> None:
        """No properties are added when the item has no matching allowed markers."""
        mock_item = MagicMock()
        mock_item.user_properties = [("existing", "value")]
        mock_item.iter_markers.return_value = [
            SimpleNamespace(name="parametrize"),
            SimpleNamespace(name="jira"),
        ]

        record_item_markers_for_datadog(
            item=mock_item,
            allowed_markers=frozenset({"smoke", "tier2"}),
        )

        assert mock_item.user_properties == [("existing", "value")], (
            f"Unexpected properties appended: {mock_item.user_properties}"
        )


class TestPytestCollectionModifyitems:
    """Test cases for pytest_collection_modifyitems hook."""

    def test_noop_when_xmlpath_is_none(self) -> None:
        """Hook does nothing when config.option.xmlpath is None."""
        mock_config = MagicMock()
        mock_config.option = SimpleNamespace(xmlpath=None)
        mock_config.stash = Stash()
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [SimpleNamespace(name="smoke")]

        pytest_collection_modifyitems(config=mock_config, items=[mock_item])

        assert mock_item.user_properties == [], "Expected no user_properties when xmlpath is None"

    def test_noop_when_xmlpath_attribute_is_missing(self) -> None:
        """Hook does nothing when config.option does not define xmlpath."""
        mock_config = MagicMock()
        mock_config.option = SimpleNamespace()
        mock_config.stash = Stash()
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [SimpleNamespace(name="smoke")]

        pytest_collection_modifyitems(config=mock_config, items=[mock_item])

        assert mock_item.user_properties == [], "Expected no user_properties when xmlpath attribute is missing"

    def test_warns_and_returns_early_when_allowed_markers_empty(self) -> None:
        """Hook logs a warning and skips annotation when allowed project markers are empty."""
        mock_config = MagicMock()
        mock_config.option = SimpleNamespace(xmlpath="/tmp/junit.xml")
        mock_config.stash = Stash()
        mock_config.stash[PROJECT_MARKERS_KEY] = frozenset()
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [SimpleNamespace(name="smoke")]

        with patch("utilities.pytest_junit_markers.LOGGER") as mock_logger:
            pytest_collection_modifyitems(config=mock_config, items=[mock_item])

        assert mock_item.user_properties == [], "Expected no user_properties when allowed_markers is empty"
        mock_logger.warning.assert_called_once()
        warning_message = mock_logger.warning.call_args.args[0]
        assert "No allowed project markers found" in warning_message, f"Unexpected warning log: {warning_message}"
        mock_logger.info.assert_not_called()

    def test_annotates_all_items_when_xmlpath_is_set(self) -> None:
        """All collected items are annotated from stashed project markers when xmlpath is configured."""
        mock_config = MagicMock()
        mock_config.option = SimpleNamespace(xmlpath="/tmp/junit.xml")
        mock_config.stash = Stash()
        mock_config.stash[PROJECT_MARKERS_KEY] = frozenset({"amd64", "smoke", "tier2"})

        first_item = MagicMock()
        first_item.user_properties = []
        first_item.iter_markers.return_value = [
            SimpleNamespace(name="smoke"),
            SimpleNamespace(name="jira"),
        ]

        second_item = MagicMock()
        second_item.user_properties = [("existing", "prop")]
        second_item.iter_markers.return_value = [
            SimpleNamespace(name="tier2"),
            SimpleNamespace(name="amd64"),
            SimpleNamespace(name="parametrize"),
        ]

        pytest_collection_modifyitems(
            config=mock_config,
            items=[first_item, second_item],
        )

        assert first_item.user_properties == [
            ("dd_tags[test.marker.smoke]", "true"),
        ], f"Unexpected first_item properties: {first_item.user_properties}"
        assert second_item.user_properties == [
            ("existing", "prop"),
            ("dd_tags[test.marker.amd64]", "true"),
            ("dd_tags[test.marker.tier2]", "true"),
        ], f"Unexpected second_item properties: {second_item.user_properties}"

    def test_logs_summary_info_when_items_annotated(self) -> None:
        """An INFO summary log is emitted after annotating collected items."""
        mock_config = MagicMock()
        mock_config.option = SimpleNamespace(xmlpath="/tmp/junit.xml")
        mock_config.stash = Stash()
        mock_config.stash[PROJECT_MARKERS_KEY] = frozenset({"amd64", "smoke", "tier2"})

        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [SimpleNamespace(name="smoke")]

        with patch("utilities.pytest_junit_markers.LOGGER") as mock_logger:
            pytest_collection_modifyitems(config=mock_config, items=[mock_item])

        mock_logger.info.assert_called_once()
        summary_message = mock_logger.info.call_args.args[0]
        assert "1 collected tests" in summary_message, f"Unexpected summary log: {summary_message}"
        assert "3 allowed markers" in summary_message, f"Unexpected summary log: {summary_message}"
        mock_logger.warning.assert_not_called()


class TestPytestJunitMarkersIntegration:
    """End-to-end pytest integration tests for Datadog JUnit XML marker properties."""

    @staticmethod
    def _run_pytest_subprocess(project_dir: Path, extra_args: list[str] | None = None) -> tuple[bool, str, str]:
        """Run pytest in an isolated subprocess without inherited PYTEST_* env vars."""
        subprocess_env = {key: value for key, value in environ.items() if not key.startswith("PYTEST_")}
        existing_pythonpath = subprocess_env.get("PYTHONPATH")
        subprocess_env["PYTHONPATH"] = (
            f"{REPO_ROOT}{pathsep}{existing_pythonpath}" if existing_pythonpath else str(REPO_ROOT)
        )
        return run_command(
            command=[
                executable,
                "-m",
                "pytest",
                "-c",
                str(project_dir / "pytest.ini"),
                "-o",
                "addopts=",
                "-p",
                "no:cacheprovider",
                *(extra_args or []),
                str(project_dir / "test_sample.py"),
            ],
            verify_stderr=False,
            check=False,
            cwd=str(project_dir),
            env=subprocess_env,
        )

    @fixture
    def sample_pytest_project(self, tmp_path: Path) -> Path:
        """Create an isolated pytest project with pytest.ini, conftest.py, and test module."""
        (tmp_path / "pytest.ini").write_text(
            data=dedent(
                """\
                [pytest]
                testpaths = .
                markers =
                    smoke: smoke tests
                    tier2: default customer use case tests
                    virt: virtualization team tests
                    dynamic_marker: marker added dynamically during collection
                    jira(ticket_id): excluded jira marker
                    order(index): excluded order marker
                """
            ),
            encoding="utf-8",
        )
        (tmp_path / "conftest.py").write_text(
            data=dedent(
                """\
                import pytest

                pytest_plugins = ["utilities.pytest_junit_markers"]


                def pytest_configure(config):
                    config.addinivalue_line("markers", "plugin_only_marker: registered after tryfirst snapshot")


                @pytest.fixture
                def sample_fixture():
                    return "fixture-value"


                def pytest_collection_modifyitems(session, config, items):
                    for item in items:
                        item.add_marker(pytest.mark.dynamic_marker)
                        item.add_marker(pytest.mark.tier2)
                        item.add_marker(pytest.mark.plugin_only_marker)
                """
            ),
            encoding="utf-8",
        )
        (tmp_path / "test_sample.py").write_text(
            data=dedent(
                """\
                import pytest

                pytestmark = [pytest.mark.virt, pytest.mark.smoke]


                @pytest.mark.smoke
                @pytest.mark.jira("sample-ticket")
                @pytest.mark.order(1)
                @pytest.mark.usefixtures("sample_fixture")
                @pytest.mark.parametrize("param_value", ["alpha"])
                def test_passing_with_markers(param_value):
                    assert param_value == "alpha"


                @pytest.mark.xfail(reason="expected failure for marker test")
                def test_xfailed_with_markers():
                    assert False


                @pytest.mark.skip(reason="skipped for marker test")
                def test_skipped_with_markers():
                    assert True
                """
            ),
            encoding="utf-8",
        )
        return tmp_path

    def test_junitxml_contains_only_deduplicated_semantic_and_dynamic_marker_tags(
        self,
        sample_pytest_project: Path,
    ) -> None:
        """Running pytest with --junitxml emits only allowed semantic and dynamic marker properties."""
        junit_xml_path = sample_pytest_project / "junit.xml"
        success, stdout, stderr = self._run_pytest_subprocess(
            project_dir=sample_pytest_project,
            extra_args=[f"--junitxml={junit_xml_path}"],
        )

        assert success, f"pytest subprocess failed.\nstdout:\n{stdout}\nstderr:\n{stderr}"
        assert junit_xml_path.is_file(), f"Expected JUnit XML file at {junit_xml_path}"

        xml_root = ElementTree.parse(source=junit_xml_path).getroot()
        testcases = xml_root.findall(".//testcase")
        assert len(testcases) == 3, f"Expected 3 testcases in JUnit XML, found {len(testcases)}"

        expected_properties = [
            ("dd_tags[test.marker.dynamic_marker]", "true"),
            ("dd_tags[test.marker.smoke]", "true"),
            ("dd_tags[test.marker.tier2]", "true"),
            ("dd_tags[test.marker.virt]", "true"),
        ]

        for testcase in testcases:
            testcase_name = testcase.attrib["name"]
            properties = [
                (prop.attrib["name"], prop.attrib["value"]) for prop in testcase.findall("./properties/property")
            ]
            property_names = [prop_name for prop_name, _prop_value in properties]

            assert len(property_names) == len(set(property_names)), (
                f"Duplicate properties emitted for {testcase_name}: {properties}"
            )
            assert properties == expected_properties, f"Unexpected JUnit properties for {testcase_name}: {properties}"

    def test_running_without_junitxml_succeeds(self, sample_pytest_project: Path) -> None:
        """Running pytest without --junitxml succeeds without breaking collection or execution."""
        success, stdout, stderr = self._run_pytest_subprocess(project_dir=sample_pytest_project)

        assert success, f"pytest without --junitxml failed.\nstdout:\n{stdout}\nstderr:\n{stderr}"
        assert not (sample_pytest_project / "junit.xml").exists(), "Unexpected junit.xml created"
