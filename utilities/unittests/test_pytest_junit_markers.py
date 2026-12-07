"""Unit and integration tests for utilities.pytest_junit_markers."""

from __future__ import annotations

from ast import (
    AnnAssign,
    Assign,
    AsyncFunctionDef,
    Attribute,
    Call,
    Constant,
    FunctionDef,
    Name,
    literal_eval,
    parse,
    walk,
)
from os import environ, pathsep
from pathlib import Path
from sys import executable
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree

from pyhelper_utils.shell import run_command
from pytest import Stash, fixture, raises

from utilities.pytest_junit_markers import (
    EXCLUDED_PROJECT_MARKERS,
    PROJECT_MARKERS_KEY,
    _parse_marker_names,
    attach_datadog_junit_markers,
    record_item_markers_for_datadog,
    snapshot_project_markers,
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


class TestSnapshotProjectMarkers:
    """Test cases for snapshot_project_markers."""

    def test_snapshots_ini_markers_and_subtracts_excluded_markers(self) -> None:
        """Project markers from pytest.ini are stashed and returned with excluded markers removed."""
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

        returned_markers = snapshot_project_markers(config=mock_config)

        mock_config.getini.assert_called_once_with(name="markers")
        stashed_markers = mock_config.stash[PROJECT_MARKERS_KEY]
        assert isinstance(returned_markers, frozenset), "Returned project markers must be a frozenset"
        assert isinstance(stashed_markers, frozenset), "Stashed project markers must be a frozenset"
        assert returned_markers == frozenset({"smoke", "tier2", "virt"}), (
            f"Unexpected returned markers: {returned_markers}"
        )
        assert stashed_markers == returned_markers, (
            f"Stashed markers {stashed_markers} did not match returned markers {returned_markers}"
        )
        assert stashed_markers.isdisjoint(EXCLUDED_PROJECT_MARKERS), (
            f"Excluded markers leaked into stash: {stashed_markers & EXCLUDED_PROJECT_MARKERS}"
        )

    def test_empty_ini_markers_stashes_empty_frozenset(self) -> None:
        """Empty markers ini value stashes and returns an empty frozenset."""
        mock_config = MagicMock()
        mock_config.stash = Stash()
        mock_config.getini.return_value = []

        returned_markers = snapshot_project_markers(config=mock_config)

        assert returned_markers == frozenset(), f"Expected empty frozenset return value, got: {returned_markers}"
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


class TestAttachDatadogJunitMarkers:
    """Test cases for attach_datadog_junit_markers."""

    def test_noop_when_xmlpath_is_none(self) -> None:
        """Helper does nothing when config.option.xmlpath is None."""
        mock_config = MagicMock()
        mock_config.option = SimpleNamespace(xmlpath=None)
        mock_config.stash = Stash()
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [SimpleNamespace(name="smoke")]

        attach_datadog_junit_markers(config=mock_config, items=[mock_item])

        assert mock_item.user_properties == [], "Expected no user_properties when xmlpath is None"

    def test_noop_when_xmlpath_attribute_is_missing(self) -> None:
        """Helper does nothing when config.option does not define xmlpath."""
        mock_config = MagicMock()
        mock_config.option = SimpleNamespace()
        mock_config.stash = Stash()
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [SimpleNamespace(name="smoke")]

        attach_datadog_junit_markers(config=mock_config, items=[mock_item])

        assert mock_item.user_properties == [], "Expected no user_properties when xmlpath attribute is missing"

    def test_raises_runtime_error_when_project_markers_not_snapshotted(self) -> None:
        """Helper raises RuntimeError when xmlpath is set but PROJECT_MARKERS_KEY was not stashed."""
        mock_config = MagicMock()
        mock_config.option = SimpleNamespace(xmlpath="/tmp/junit.xml")
        mock_config.stash = Stash()
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [SimpleNamespace(name="smoke")]

        with raises(expected_exception=RuntimeError, match=r"PROJECT_MARKERS_KEY.*snapshot_project_markers"):
            attach_datadog_junit_markers(config=mock_config, items=[mock_item])

        assert mock_item.user_properties == [], "Expected no user_properties when snapshot is missing"

    def test_warns_and_returns_early_when_allowed_markers_empty(self) -> None:
        """Helper logs a warning and skips annotation when allowed project markers are empty."""
        mock_config = MagicMock()
        mock_config.option = SimpleNamespace(xmlpath="/tmp/junit.xml")
        mock_config.stash = Stash()
        mock_config.stash[PROJECT_MARKERS_KEY] = frozenset()
        mock_item = MagicMock()
        mock_item.user_properties = []
        mock_item.iter_markers.return_value = [SimpleNamespace(name="smoke")]

        with patch("utilities.pytest_junit_markers.LOGGER") as mock_logger:
            attach_datadog_junit_markers(config=mock_config, items=[mock_item])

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

        attach_datadog_junit_markers(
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
            attach_datadog_junit_markers(config=mock_config, items=[mock_item])

        mock_logger.info.assert_called_once()
        summary_message = mock_logger.info.call_args.args[0]
        assert "1 collected tests" in summary_message, f"Unexpected summary log: {summary_message}"
        assert "3 allowed markers" in summary_message, f"Unexpected summary log: {summary_message}"
        mock_logger.warning.assert_not_called()


class TestPytestJunitMarkersArchitecture:
    """Architectural guards ensuring pytest_junit_markers stays a pure helper module."""

    def test_helper_module_contains_no_pytest_hooks_or_fixtures(self) -> None:
        """utilities/pytest_junit_markers.py defines only pure helpers without pytest hooks or fixtures."""
        helper_module_path = REPO_ROOT / "utilities" / "pytest_junit_markers.py"
        module_tree = parse(source=helper_module_path.read_text(encoding="utf-8"), filename=str(helper_module_path))

        hook_functions: list[str] = []
        decorated_pytest_symbols: list[str] = []

        for node in walk(module_tree):
            if not isinstance(node, (FunctionDef, AsyncFunctionDef)):
                continue
            if node.name.startswith("pytest_"):
                hook_functions.append(node.name)
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, Call) else decorator
                decorator_name = (
                    target.id if isinstance(target, Name) else target.attr if isinstance(target, Attribute) else None
                )
                if decorator_name in {"fixture", "hookimpl"}:
                    decorated_pytest_symbols.append(f"{node.name} (@{decorator_name})")

        assert not hook_functions, f"utilities/pytest_junit_markers.py must not define pytest hooks: {hook_functions}"
        assert not decorated_pytest_symbols, (
            f"utilities/pytest_junit_markers.py must not define pytest fixtures or hookimpls: "
            f"{decorated_pytest_symbols}"
        )

    def test_root_conftest_pytest_plugins_excludes_utilities_modules(self) -> None:
        """Root conftest.py pytest_plugins must not register any utilities.* plugin module."""
        root_conftest_path = REPO_ROOT / "conftest.py"
        conftest_tree = parse(source=root_conftest_path.read_text(encoding="utf-8"), filename=str(root_conftest_path))

        plugins_node = None
        for statement in conftest_tree.body:
            if isinstance(statement, Assign):
                for target in statement.targets:
                    if isinstance(target, Name) and target.id == "pytest_plugins":
                        plugins_node = statement.value
                        break
            elif isinstance(statement, AnnAssign) and isinstance(statement.target, Name):
                if statement.target.id == "pytest_plugins":
                    plugins_node = statement.value

        assert plugins_node is not None, "Expected top-level pytest_plugins assignment in root conftest.py"
        configured_plugins = literal_eval(plugins_node)
        assert isinstance(configured_plugins, (list, tuple)), (
            f"Expected pytest_plugins to be a list or tuple, got: {type(configured_plugins).__name__}"
        )

        utilities_plugins = [
            plugin_name
            for plugin_name in configured_plugins
            if isinstance(plugin_name, str) and (plugin_name == "utilities" or plugin_name.startswith("utilities."))
        ]
        assert not utilities_plugins, (
            f"Root conftest.py pytest_plugins must not include utilities.* modules: {utilities_plugins}"
        )

    def test_root_conftest_wires_snapshot_and_attach_hooks(self) -> None:
        """Root conftest.py wires snapshot_project_markers and attach_datadog_junit_markers in the required hooks."""
        root_conftest_path = REPO_ROOT / "conftest.py"
        conftest_tree = parse(source=root_conftest_path.read_text(encoding="utf-8"), filename=str(root_conftest_path))

        top_level_functions = {
            statement.name: statement for statement in conftest_tree.body if isinstance(statement, FunctionDef)
        }
        assert "pytest_configure" in top_level_functions, "Expected top-level pytest_configure hook in root conftest.py"
        assert "pytest_collection_finish" in top_level_functions, (
            "Expected top-level pytest_collection_finish hook in root conftest.py"
        )

        configure_fn = top_level_functions["pytest_configure"]
        has_tryfirst_hookimpl = any(
            isinstance(decorator, Call)
            and (
                (isinstance(decorator.func, Name) and decorator.func.id == "hookimpl")
                or (isinstance(decorator.func, Attribute) and decorator.func.attr == "hookimpl")
            )
            and any(
                keyword.arg == "tryfirst" and isinstance(keyword.value, Constant) and keyword.value.value is True
                for keyword in decorator.keywords
            )
            for decorator in configure_fn.decorator_list
        )
        assert has_tryfirst_hookimpl, (
            "Root conftest.py pytest_configure must be decorated with @pytest.hookimpl(tryfirst=True)"
        )

        configure_calls_snapshot = any(
            isinstance(node, Call)
            and (
                (isinstance(node.func, Name) and node.func.id == "snapshot_project_markers")
                or (isinstance(node.func, Attribute) and node.func.attr == "snapshot_project_markers")
            )
            for node in walk(configure_fn)
        )
        assert configure_calls_snapshot, "Root conftest.py pytest_configure must call snapshot_project_markers"

        collection_finish_fn = top_level_functions["pytest_collection_finish"]
        collection_finish_calls_attach = any(
            isinstance(node, Call)
            and (
                (isinstance(node.func, Name) and node.func.id == "attach_datadog_junit_markers")
                or (isinstance(node.func, Attribute) and node.func.attr == "attach_datadog_junit_markers")
            )
            for node in walk(collection_finish_fn)
        )
        assert collection_finish_calls_attach, (
            "Root conftest.py pytest_collection_finish must call attach_datadog_junit_markers"
        )


class TestPytestJunitMarkersIntegration:
    """End-to-end pytest integration tests for Datadog JUnit XML marker properties."""

    @staticmethod
    def _run_pytest_subprocess(project_dir: Path, extra_args: list[str] | None = None) -> tuple[bool, str, str]:
        """Run pytest in an isolated subprocess without inherited PYTEST_* env vars."""
        subprocess_env = {key: value for key, value in environ.items() if not key.startswith("PYTEST_")}
        existing_pythonpath = subprocess_env.get("PYTHONPATH")
        pythonpath_entries = [str(project_dir), str(REPO_ROOT)]
        if existing_pythonpath:
            pythonpath_entries.append(existing_pythonpath)
        subprocess_env["PYTHONPATH"] = pathsep.join(pythonpath_entries)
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
                "-p",
                "late_marker_plugin",
                "-W",
                "error::pytest.PytestUnknownMarkWarning",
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
        """Create an isolated pytest project mirroring root conftest.py and a separate plugin."""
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
                    trylast_dynamic_marker: marker added dynamically by a trylast collection hook
                    jira(ticket_id): excluded jira marker
                    order(index): excluded order marker
                """
            ),
            encoding="utf-8",
        )
        (tmp_path / "late_marker_plugin.py").write_text(
            data=dedent(
                """\
                import pytest


                @pytest.hookimpl(tryfirst=True)
                def pytest_configure(config):
                    config.addinivalue_line("markers", "plugin_only_marker: registered after tryfirst snapshot")


                @pytest.hookimpl(trylast=True)
                def pytest_collection_modifyitems(items):
                    for item in items:
                        item.add_marker(pytest.mark.trylast_dynamic_marker)
                """
            ),
            encoding="utf-8",
        )
        (tmp_path / "conftest.py").write_text(
            data=dedent(
                """\
                import pytest

                from utilities.pytest_junit_markers import attach_datadog_junit_markers, snapshot_project_markers


                @pytest.hookimpl(tryfirst=True)
                def pytest_configure(config):
                    snapshot_project_markers(config=config)


                @pytest.fixture
                def sample_fixture():
                    return "fixture-value"


                def pytest_collection_modifyitems(session, config, items):
                    for item in items:
                        item.add_marker(pytest.mark.dynamic_marker)
                        item.add_marker(pytest.mark.tier2)
                        item.add_marker(pytest.mark.plugin_only_marker)


                def pytest_collection_finish(session):
                    attach_datadog_junit_markers(config=session.config, items=session.items)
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
            ("dd_tags[test.marker.trylast_dynamic_marker]", "true"),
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
