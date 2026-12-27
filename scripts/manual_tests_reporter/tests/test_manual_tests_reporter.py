"""Tests for scripts.manual_tests_reporter.manual_tests_reporter CLI."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

import click
import pytest
from click.testing import CliRunner
from kubernetes.config import ConfigException
from yaml import YAMLError

from scripts.manual_tests_reporter.cluster_info import ClusterAttributes
from scripts.manual_tests_reporter.manual_tests_reporter import (
    _display_test_detail,
    _load_cluster_tags,
    _prepare_junit_output_path,
    _run_interactive_mode,
    _write_junit_with_retry,
    main,
)
from scripts.manual_tests_reporter.tests.utils import (
    make_detail,
    make_write_junit_failing_for,
    read_element_properties,
    write_manual_tests_dir,
)

REPORTER_MODULE = "scripts.manual_tests_reporter.manual_tests_reporter"


class TestLoadClusterTags:
    @pytest.mark.parametrize("include_hco_bundle_version", [True, False])
    def test_forwards_include_hco_bundle_version_to_cluster_info(
        self,
        include_hco_bundle_version: bool,
    ) -> None:
        """Verify _load_cluster_tags forwards include_hco_bundle_version to get_cluster_attributes."""
        cluster_attrs = ClusterAttributes(
            cnv_version="4.20.2",
            hco_bundle_version="v4.20.2.rhel9-72" if include_hco_bundle_version else None,
        )
        with patch(
            target="scripts.manual_tests_reporter.cluster_info.get_cluster_attributes",
            return_value=cluster_attrs,
        ) as get_attrs_mock:
            tags = _load_cluster_tags(include_hco_bundle_version=include_hco_bundle_version)

        get_attrs_mock.assert_called_once_with(include_hco_bundle_version=include_hco_bundle_version)
        expected_tags = (
            {"cnv_version": "4.20.2", "hco_bundle_version": "v4.20.2.rhel9-72"}
            if include_hco_bundle_version
            else {"cnv_version": "4.20.2"}
        )
        assert tags == expected_tags, f"Expected tags {expected_tags!r}, got {tags!r}"


class TestPrepareJunitOutputPath:
    def test_creates_missing_parent_directories(self, tmp_path: Path) -> None:
        """Verify missing parent directories are created for a valid file path."""
        output_path = tmp_path / "nested" / "dir" / "report.xml"
        _prepare_junit_output_path(junit_path=output_path)
        assert output_path.parent.is_dir(), f"Expected parent directory created at {output_path.parent}"

    def test_rejects_directory_path(self, tmp_path: Path) -> None:
        """Verify passing an existing directory raises ClickException."""
        with pytest.raises(expected_exception=click.ClickException, match="is a directory"):
            _prepare_junit_output_path(junit_path=tmp_path)

    def test_rejects_symlink_path(self, tmp_path: Path) -> None:
        """Verify passing a symlink raises ClickException."""
        target = tmp_path / "real.xml"
        target.write_text(data="", encoding="utf-8")
        symlink_path = tmp_path / "link.xml"
        symlink_path.symlink_to(target=target)

        with pytest.raises(expected_exception=click.ClickException, match="is a symlink"):
            _prepare_junit_output_path(junit_path=symlink_path)

    def test_rejects_uncreatable_parent_directory(self, tmp_path: Path) -> None:
        """Verify an OSError while creating parent directories raises ClickException."""
        blocking_file = tmp_path / "not_a_dir"
        blocking_file.write_text(data="blocker", encoding="utf-8")
        output_path = blocking_file / "report.xml"

        with pytest.raises(expected_exception=click.ClickException, match="Cannot create the directory"):
            _prepare_junit_output_path(junit_path=output_path)

    def test_rejects_unwritable_existing_file(self, tmp_path: Path) -> None:
        """Verify an existing unwritable destination file raises ClickException."""
        output_path = tmp_path / "readonly.xml"
        output_path.write_text(data="", encoding="utf-8")

        with (
            patch(target=f"{REPORTER_MODULE}.os.access", side_effect=[False]),
            pytest.raises(expected_exception=click.ClickException, match="is not writable"),
        ):
            _prepare_junit_output_path(junit_path=output_path)

    def test_rejects_unwritable_parent_directory(self, tmp_path: Path) -> None:
        """Verify an unwritable parent directory raises ClickException."""
        output_path = tmp_path / "report.xml"

        with (
            patch(target=f"{REPORTER_MODULE}.os.access", side_effect=[False]),
            pytest.raises(expected_exception=click.ClickException, match=r"directory.*is not writable"),
        ):
            _prepare_junit_output_path(junit_path=output_path)


class TestWriteJunitWithRetry:
    @pytest.mark.parametrize(
        ("invalid_alternate", "expected_errs", "forbidden_err"),
        [
            pytest.param("bad\x00path.xml", ("Path cannot contain NUL bytes.",), None, id="nul-byte"),
            pytest.param(None, ("Output path", "is a directory"), "--output", id="existing-directory"),
            pytest.param("~nonexistent_user_xyz/report.xml", ("✗ Invalid path:",), None, id="unexpandable-tilde"),
        ],
    )
    def test_reprompts_on_invalid_alternate_path_and_recovers(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        invalid_alternate: str | None,
        expected_errs: tuple[str, ...],
        forbidden_err: str | None,
    ) -> None:
        """Verify invalid alternate paths re-prompt and recover on a valid path."""
        initial_path = tmp_path / "initial.xml"
        existing_dir = tmp_path / "existing_dir"
        existing_dir.mkdir()
        recovered_path = tmp_path / "recovered.xml"
        first_alternate = str(existing_dir) if invalid_alternate is None else invalid_alternate

        with (
            patch(
                target=f"{REPORTER_MODULE}.write_junit_report",
                side_effect=make_write_junit_failing_for(failed_path=initial_path),
            ),
            patch(
                target=f"{REPORTER_MODULE}.click.prompt",
                side_effect=[first_alternate, str(recovered_path)],
            ) as prompt_mock,
        ):
            written_path = _write_junit_with_retry(target_path=initial_path, xml_content="<testsuites/>")

        stderr = capsys.readouterr().err
        assert written_path == recovered_path, f"Expected recovered path {recovered_path}, got {written_path}"
        for expected_err in expected_errs:
            assert expected_err in stderr, f"Expected {expected_err!r} in stderr:\n{stderr}"
        if forbidden_err is not None:
            assert forbidden_err not in stderr, f"Did not expect {forbidden_err!r} in stderr:\n{stderr}"
        assert prompt_mock.call_count == 2, f"Expected 2 retry prompts, got {prompt_mock.call_count}"
        assert not initial_path.exists(), f"Expected no file written at failed initial path {initial_path}"
        assert recovered_path.read_text(encoding="utf-8") == "<testsuites/>", (
            f"Expected recovered XML content written to {recovered_path}"
        )

    def test_expands_tilde_in_alternate_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Verify an alternate path starting with ~ expands against HOME and writes the report."""
        monkeypatch.setenv(name="HOME", value=str(tmp_path))
        initial_path = tmp_path / "initial.xml"
        expected_path = tmp_path / "recovered.xml"

        with (
            patch(
                target=f"{REPORTER_MODULE}.write_junit_report",
                side_effect=make_write_junit_failing_for(failed_path=initial_path),
            ),
            patch(target=f"{REPORTER_MODULE}.click.prompt", return_value="~/recovered.xml"),
        ):
            written_path = _write_junit_with_retry(target_path=initial_path, xml_content="<testsuites/>")

        assert written_path == expected_path, f"Expected expanded path {expected_path}, got {written_path}"
        assert not initial_path.exists(), f"Expected no file written at failed initial path {initial_path}"
        assert expected_path.read_text(encoding="utf-8") == "<testsuites/>", (
            f"Expected recovered XML content written to {expected_path}"
        )


class TestDisplayTestDetail:
    def test_renders_class_test_with_all_metadata(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Verify class test displays markers, fixtures, Polarion ID, and all docstrings."""
        detail = make_detail(
            module_markers=["network"],
            class_markers=["gating"],
            test_markers=["manual", "tier2"],
            class_name="TestConnectivity",
            class_fixtures=["admin_client", "namespace"],
            polarion_id="CNV-1234",
            module_docstring="Module summary.",
            class_docstring="Class preconditions.",
            test_docstring="Step 1: verify ping.",
        )
        _display_test_detail(test=detail, index=1, total=2)
        captured = capsys.readouterr().out

        expected_snippets = [
            "[1/2] tests/net/test_a.py",
            "TestConnectivity::test_one",
            "Module markers: @network",
            "Class:          TestConnectivity",
            'Class fixtures: @usefixtures("admin_client", "namespace")',
            "Class markers:  @gating",
            "Test markers:   @manual, @tier2",
            "Polarion:       CNV-1234",
            "Module:\n  Module summary.",
            "Class docs:\n  Class preconditions.",
            "Description:\n  Step 1: verify ping.",
        ]
        for snippet in expected_snippets:
            assert snippet in captured, f"Expected {snippet!r} in display output:\n{captured}"

    def test_renders_standalone_test_without_optional_sections(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Verify standalone test omits class, marker, Polarion, and docstring sections."""
        detail = make_detail(
            node_id="tests/net/test_a.py::test_one",
            class_name=None,
        )
        _display_test_detail(test=detail, index=2, total=2)
        captured = capsys.readouterr().out

        assert "[2/2] tests/net/test_a.py" in captured, f"Missing header in output:\n{captured}"
        assert "       test_one" in captured, f"Missing standalone method name in output:\n{captured}"
        for omitted_label in ("Class:", "Polarion:", "Module:", "Class docs:", "Description:"):
            assert omitted_label not in captured, f"Did not expect {omitted_label!r} in output:\n{captured}"


class TestRunInteractiveMode:
    def test_collects_pass_fail_skip_with_retries_and_defaults(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Verify pass, fail (explicit + retry + default defect), skip, and invalid verdict retry."""
        tests = [
            make_detail(node_id="tests/net/test_a.py::test_pass"),
            make_detail(node_id="tests/net/test_a.py::test_fail_explicit"),
            make_detail(node_id="tests/net/test_a.py::test_fail_default"),
            make_detail(node_id="tests/net/test_a.py::test_skip"),
        ]
        # Sequence of prompt answers:
        # 1) invalid verdict "x", then "p"
        # 2) "f", invalid defect "9", then "1" (Product Bug), comment "packet drop"
        # 3) "f", default defect "4" (To Investigate), empty comment ""
        # 4) "s"
        prompt_responses = iter(["x", "p", "f", "9", "1", "packet drop", "f", "4", "", "s"])
        monotonic_values = iter([10.0, 22.346, 30.0, 72.5, 100.0, 101.25, 200.0, 200.0])

        with (
            patch(target=f"{REPORTER_MODULE}.click.prompt", side_effect=prompt_responses),
            patch(target=f"{REPORTER_MODULE}.monotonic", side_effect=monotonic_values),
        ):
            results = _run_interactive_mode(tests=tests, arch="amd64")

        captured = capsys.readouterr().out
        assert "Invalid choice. Use p/f/s/q." in captured, f"Expected verdict retry message in output:\n{captured}"
        assert "Invalid choice '9'." in captured, f"Expected defect retry message in output:\n{captured}"
        assert len(results) == 4, f"Expected 4 results, got {len(results)}"
        assert [
            (result.test, result.status, result.issue_type_label, result.comment, result.duration_seconds)
            for result in results
        ] == [
            ("tests/net/test_a.py::test_pass", "PASSED", None, "", 12.35),
            ("tests/net/test_a.py::test_fail_explicit", "FAILED", "Product Bug", "packet drop", 42.5),
            ("tests/net/test_a.py::test_fail_default", "FAILED", "To Investigate", "", 1.25),
            ("tests/net/test_a.py::test_skip", "SKIPPED", None, "", 0.0),
        ], f"Unexpected interactive results: {results!r}"
        assert all(result.markers == ("amd64", "tier2") for result in results), (
            f"Expected resolved markers ('amd64', 'tier2') on all results, got {[result.markers for result in results]!r}"
        )

    def test_quit_returns_partial_results(self) -> None:
        """Verify entering 'q' stops the session and returns verdicts collected so far."""
        tests = [
            make_detail(node_id="tests/net/test_a.py::test_first"),
            make_detail(node_id="tests/net/test_a.py::test_second"),
        ]
        with patch(target=f"{REPORTER_MODULE}.click.prompt", side_effect=["p", "q"]):
            results = _run_interactive_mode(tests=tests)

        assert len(results) == 1, f"Expected 1 partial result, got {len(results)}"
        assert results[0].test == "tests/net/test_a.py::test_first", f"Unexpected test: {results[0]!r}"
        assert results[0].status == "PASSED", f"Unexpected status: {results[0]!r}"

    @pytest.mark.parametrize("interrupt_exc", [click.Abort(), KeyboardInterrupt()])
    def test_interrupt_returns_partial_results(self, interrupt_exc: BaseException) -> None:
        """Verify Ctrl-C or click.Abort preserves verdicts collected prior to the interrupt."""
        tests = [
            make_detail(node_id="tests/net/test_a.py::test_first"),
            make_detail(node_id="tests/net/test_a.py::test_second"),
        ]
        with patch(target=f"{REPORTER_MODULE}.click.prompt", side_effect=["s", interrupt_exc]):
            results = _run_interactive_mode(tests=tests)

        assert len(results) == 1, f"Expected 1 partial result after interrupt, got {len(results)}"
        assert results[0].status == "SKIPPED", f"Expected SKIPPED, got {results[0].status!r}"


class TestMainCli:
    @pytest.mark.parametrize("output_flag", ["--output", "-o", "--junit-output"])
    def test_interactive_run_writes_junit_xml_for_output_flag_aliases(
        self,
        tmp_path: Path,
        output_flag: str,
    ) -> None:
        """Verify interactive run writes valid JUnit XML with Polarion ID and failure classification."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=2, polarion_id="CNV-5555")
        output_path = tmp_path / "out" / "report.xml"
        runner = CliRunner()

        with patch(target=f"{REPORTER_MODULE}.monotonic", side_effect=[100.0, 112.346, 200.0, 242.5]):
            result = runner.invoke(
                cli=main,
                args=["--tests-dir", str(tests_dir), output_flag, str(output_path)],
                input="\np\nf\n1\nbroken route\n",
            )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert output_path.is_file(), f"Expected JUnit report written to {output_path}"
        assert "Product Bug: 1" in result.output, f"Expected failure breakdown in summary:\n{result.output}"

        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element in output XML"
        assert suite.get("tests") == "2", f"Expected tests='2', got {suite.get('tests')!r}"
        assert suite.get("failures") == "1", f"Expected failures='1', got {suite.get('failures')!r}"
        assert suite.get("time") == "54.85", f"Expected suite time='54.85', got {suite.get('time')!r}"
        assert list(read_element_properties(parent=suite).items()) == [
            ("dd_tags[job_name]", "manual-network"),
            ("dd_tags[job_display_name]", "manual-network"),
        ], "Expected auto-constructed job_name and defaulting job_display_name tags on testsuite"

        testcases = suite.findall("testcase")
        assert [case.get("time") for case in testcases] == ["12.35", "42.5"], (
            f"Expected per-testcase durations ['12.35', '42.5'], got {[case.get('time') for case in testcases]!r}"
        )
        assert list(read_element_properties(parent=testcases[0]).items()) == [
            ("dd_tags[test.marker.network]", "true"),
            ("dd_tags[test.marker.tier2]", "true"),
            ("dd_tags[polarion_id]", "CNV-5555"),
        ], "Expected per-test markers before Polarion ID property on first testcase"
        assert list(read_element_properties(parent=testcases[1]).items()) == [
            ("dd_tags[test.marker.network]", "true"),
            ("dd_tags[test.marker.tier2]", "true"),
            ("dd_tags[tfa.classification]", "product_bug"),
        ], "Expected per-test markers before tfa.classification on failed testcase"

    def test_default_timestamped_output_path_in_cwd(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Verify omitting --output writes a timestamped report in the current working directory."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        monkeypatch.chdir(path=work_dir)
        runner = CliRunner()

        result = runner.invoke(cli=main, args=["--tests-dir", str(tests_dir)], input="\np\n")

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        written_files = list(work_dir.glob("manual_tests_junit_*.xml"))
        assert len(written_files) == 1, f"Expected 1 timestamped XML file in {work_dir}, found {written_files!r}"

    def test_from_cluster_and_cli_tag_overrides(self, tmp_path: Path) -> None:
        """Verify --from-cluster loads all 13 cluster tags and CLI flags override them in canonical 18-key order."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1, marker="gating")
        output_path = tmp_path / "tagged.xml"
        cluster_attrs = ClusterAttributes(
            cnv_xy_version="4.19",
            cnv_version="4.19.1",
            hco_bundle_version="v4.19.1.rhel9-10",
            ocp_version="4.19.3",
            cnv_channel="candidate",
            iib_image="registry-proxy.engineering.redhat.com/rh-osbs/iib:100000",
            cluster="cluster-from-ocp",
            cluster_domain="from-ocp.example.com",
            cluster_id="cluster-from-ocp",
            storage_class="sc-from-ocp",
            cni="OVNKubernetes",
            ip_stack="ipv4",
            arch="amd64",
        )
        runner = CliRunner()

        with patch(
            target="scripts.manual_tests_reporter.cluster_info.get_cluster_attributes",
            return_value=cluster_attrs,
        ):
            result = runner.invoke(
                cli=main,
                args=[
                    "--tests-dir",
                    str(tests_dir),
                    "--output",
                    str(output_path),
                    "--suite-name",
                    "net-manual",
                    "--from-cluster",
                    "--cnv-version",
                    "4.20.2",
                    "--cnv-xy-version",
                    "4.20-custom",
                    "--hco-bundle-version",
                    "v4.20.2.rhel9-72",
                    "--ocp-version",
                    "4.20.5",
                    "--cnv-channel",
                    "stable",
                    "--iib-image",
                    "registry-proxy.engineering.redhat.com/rh-osbs/iib:999999",
                    "--cluster",
                    "override-cluster",
                    "--cluster-domain",
                    "override.example.com",
                    "--cluster-id",
                    "override-cluster",
                    "--sc",
                    "override-sc",
                    "--cni",
                    "Multus",
                    "--ip-stack",
                    "dual",
                    "--arch",
                    "multi",
                    "--job-name",
                    "override-job",
                    "--job-display-name",
                    "CNV Network Manual",
                    "--team",
                    "CNV Network",
                    "--tier",
                    "2",
                    "-m",
                    "gating",
                    "-k",
                    "test_manual_0",
                ],
                input="p\n",
            )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert "Loaded 13 cluster tags from connected cluster." in result.output, (
            f"Expected cluster load banner in output:\n{result.output}"
        )
        assert "-m 'gating'" in result.output and "-k 'test_manual_0'" in result.output, (
            f"Expected active filter summary in output:\n{result.output}"
        )
        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        assert suite.get("name") == "net-manual", f"Expected suite name 'net-manual', got {suite.get('name')!r}"
        expected_suite_props = [
            ("dd_tags[cnv_xy_version]", "4.20-custom"),
            ("dd_tags[cnv_version]", "4.20.2"),
            ("dd_tags[hco_bundle_version]", "v4.20.2.rhel9-72"),
            ("dd_tags[ocp_version]", "4.20.5"),
            ("dd_tags[cnv_channel]", "stable"),
            ("dd_tags[iib_image]", "registry-proxy.engineering.redhat.com/rh-osbs/iib:999999"),
            ("dd_tags[job_name]", "override-job"),
            ("dd_tags[job_display_name]", "CNV Network Manual"),
            ("dd_tags[cluster]", "override-cluster"),
            ("dd_tags[cluster_domain]", "override.example.com"),
            ("dd_tags[cluster_id]", "override-cluster"),
            ("dd_tags[storage_class]", "override-sc"),
            ("dd_tags[cni]", "Multus"),
            ("dd_tags[ip_stack]", "dual"),
            ("dd_tags[arch]", "multi"),
            ("dd_tags[marker]", "gating"),
            ("dd_tags[team]", "CNV Network"),
            ("dd_tags[tier]", "2"),
        ]
        actual_suite_props = list(read_element_properties(parent=suite).items())
        assert actual_suite_props == expected_suite_props, (
            f"Expected all 18 canonical suite tags in order {expected_suite_props!r}, got {actual_suite_props!r}"
        )
        testcase = suite.find("testcase")
        assert testcase is not None, "Expected <testcase> element"
        assert list(read_element_properties(parent=testcase).items()) == [
            ("dd_tags[test.marker.gating]", "true"),
            ("dd_tags[test.marker.network]", "true"),
            ("dd_tags[test.marker.tier2]", "true"),
        ], "Expected gating/network/tier2 markers with multi arch omitted"

    @pytest.mark.parametrize(
        ("from_cluster", "cluster_xy", "bundle_version", "expected_xy", "expected_job_name"),
        [
            pytest.param(False, None, "v5.1.0.rhel9-72", "5.1", "manual-cnv-5.1-network", id="derived-from-bundle"),
            pytest.param(False, None, "custom-bundle", None, "manual-network", id="non-numeric-bundle"),
            pytest.param(True, "4.20", "v5.1.0.rhel9-72", "4.20", "manual-cnv-4.20-network", id="preserves-cluster-xy"),
        ],
    )
    def test_hco_bundle_version_fallback_derives_cnv_xy_version(
        self,
        tmp_path: Path,
        from_cluster: bool,
        cluster_xy: str | None,
        bundle_version: str,
        expected_xy: str | None,
        expected_job_name: str,
    ) -> None:
        """Verify --hco-bundle-version derives cnv_xy_version only when cnv_xy_version is otherwise unset."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        output_path = tmp_path / "bundle_fallback.xml"
        runner = CliRunner()
        args = [
            "--tests-dir",
            str(tests_dir),
            "--output",
            str(output_path),
            "--hco-bundle-version",
            bundle_version,
        ]
        if from_cluster:
            args.append("--from-cluster")

        cluster_attrs = ClusterAttributes(cnv_xy_version=cluster_xy)
        with patch(
            target="scripts.manual_tests_reporter.cluster_info.get_cluster_attributes",
            return_value=cluster_attrs,
        ):
            result = runner.invoke(cli=main, args=args, input="\np\n")

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        props = read_element_properties(parent=suite)
        assert props["dd_tags[hco_bundle_version]"] == bundle_version, f"Unexpected bundle version in {props!r}"
        assert props.get("dd_tags[cnv_xy_version]") == expected_xy, (
            f"Expected cnv_xy_version={expected_xy!r}, got {props!r}"
        )
        assert props["dd_tags[job_name]"] == expected_job_name, (
            f"Expected job_name={expected_job_name!r}, got {props!r}"
        )
        assert props["dd_tags[job_display_name]"] == expected_job_name, (
            f"Expected job_display_name={expected_job_name!r}, got {props!r}"
        )

    @pytest.mark.parametrize(
        ("cli_bundle_arg", "cluster_tags", "expected_include_bundle", "expected_bundle_tag"),
        [
            pytest.param(
                None,
                {"cnv_version": "4.20.2", "hco_bundle_version": "v4.19.1.rhel9-10"},
                True,
                "v4.19.1.rhel9-10",
                id="omitted-queries-cluster",
            ),
            pytest.param(
                "v4.20.2.rhel9-72",
                {"cnv_version": "4.20.2"},
                False,
                "v4.20.2.rhel9-72",
                id="explicit-skips-cluster-lookup",
            ),
            pytest.param(
                "   ",
                {"cnv_version": "4.20.2", "hco_bundle_version": "v4.19.1.rhel9-10"},
                True,
                "v4.19.1.rhel9-10",
                id="whitespace-still-queries-cluster",
            ),
        ],
    )
    def test_from_cluster_hco_bundle_version_lookup_control(
        self,
        tmp_path: Path,
        cli_bundle_arg: str | None,
        cluster_tags: dict[str, str],
        expected_include_bundle: bool,
        expected_bundle_tag: str,
    ) -> None:
        """Verify --hco-bundle-version controls whether --from-cluster queries HCO bundle via pod-exec."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        output_path = tmp_path / "bundle_control.xml"
        runner = CliRunner()
        args = [
            "--tests-dir",
            str(tests_dir),
            "--output",
            str(output_path),
            "--from-cluster",
        ]
        if cli_bundle_arg is not None:
            args.extend(["--hco-bundle-version", cli_bundle_arg])

        with patch(
            target=f"{REPORTER_MODULE}._load_cluster_tags",
            return_value=cluster_tags,
        ) as load_tags_mock:
            result = runner.invoke(cli=main, args=args, input="\np\n")

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        load_tags_mock.assert_called_once_with(include_hco_bundle_version=expected_include_bundle)
        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        props = read_element_properties(parent=suite)
        assert props["dd_tags[hco_bundle_version]"] == expected_bundle_tag, (
            f"Expected dd_tags[hco_bundle_version]={expected_bundle_tag!r}, got {props!r}"
        )

    @pytest.mark.parametrize(
        ("cli_cnv_version", "expected_xy", "expected_job_name"),
        [
            ("4.21.3", "4.21", "manual-cnv-4.21-network"),
            ("custom-build", None, "manual-network"),
        ],
    )
    def test_cnv_version_override_recomputes_or_clears_cnv_xy_version(
        self,
        tmp_path: Path,
        cli_cnv_version: str,
        expected_xy: str | None,
        expected_job_name: str,
    ) -> None:
        """Verify overriding --cnv-version without --cnv-xy-version recomputes or clears cluster cnv_xy_version."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        output_path = tmp_path / "recomputed.xml"
        cluster_attrs = ClusterAttributes(cnv_version="4.19.1", cnv_xy_version="4.19")
        runner = CliRunner()

        with patch(
            target="scripts.manual_tests_reporter.cluster_info.get_cluster_attributes",
            return_value=cluster_attrs,
        ):
            result = runner.invoke(
                cli=main,
                args=[
                    "--tests-dir",
                    str(tests_dir),
                    "--output",
                    str(output_path),
                    "--from-cluster",
                    "--cnv-version",
                    cli_cnv_version,
                ],
                input="\np\n",
            )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        props = read_element_properties(parent=suite)
        assert props["dd_tags[cnv_version]"] == cli_cnv_version, f"Unexpected cnv_version in {props!r}"
        assert props.get("dd_tags[cnv_xy_version]") == expected_xy, (
            f"Expected cnv_xy_version={expected_xy!r} in {props!r}"
        )
        assert props["dd_tags[job_name]"] == expected_job_name, f"Expected job_name={expected_job_name!r} in {props!r}"

    @pytest.mark.parametrize(
        ("prompt_input", "expected_job_name"),
        [
            ("\np\n", "manual-cnv-4.20-network"),
            ("custom-manual-run\np\n", "custom-manual-run"),
            ("   \np\n", "manual-cnv-4.20-network"),
            ("\x01\np\n", "manual-cnv-4.20-network"),
        ],
    )
    def test_interactive_job_name_prompt_accept_override_and_blank_fallback(
        self,
        tmp_path: Path,
        prompt_input: str,
        expected_job_name: str,
    ) -> None:
        """Verify job_name prompt accepts default on Enter, overrides on custom text, and falls back on blank or control-char-only input."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        output_path = tmp_path / "job_name.xml"
        runner = CliRunner()

        result = runner.invoke(
            cli=main,
            args=["--tests-dir", str(tests_dir), "--output", str(output_path), "--cnv-version", "4.20.2"],
            input=prompt_input,
        )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        props = read_element_properties(parent=suite)
        assert props["dd_tags[job_name]"] == expected_job_name, (
            f"Expected job_name={expected_job_name!r}, got {props!r}"
        )

    @pytest.mark.parametrize("abort_exc", [click.Abort(), KeyboardInterrupt()])
    def test_abort_at_job_name_prompt_exits_zero_without_writing(
        self,
        tmp_path: Path,
        abort_exc: BaseException,
    ) -> None:
        """Verify Ctrl-C or click.Abort at the job_name prompt exits 0 without prompting verdicts or writing XML."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        output_path = tmp_path / "aborted.xml"
        runner = CliRunner()

        with (
            patch(target=f"{REPORTER_MODULE}.click.prompt", side_effect=abort_exc),
            patch(target=f"{REPORTER_MODULE}._run_interactive_mode") as interactive_mock,
        ):
            result = runner.invoke(
                cli=main,
                args=["--tests-dir", str(tests_dir), "--output", str(output_path)],
            )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert "Aborted — no JUnit report was written." in result.output, (
            f"Expected abort message in output:\n{result.output}"
        )
        assert not interactive_mock.called, "Expected abort before interactive verdict collection"
        assert not output_path.exists(), "Expected no XML report written on job_name abort"

    def test_explicit_job_name_skips_prompt(self, tmp_path: Path) -> None:
        """Verify passing --job-name skips the interactive job_name prompt and writes trimmed value."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        output_path = tmp_path / "explicit_job.xml"
        runner = CliRunner()

        result = runner.invoke(
            cli=main,
            args=["--tests-dir", str(tests_dir), "--output", str(output_path), "--job-name", "  ci-manual-job  "],
            input="p\n",
        )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert "Job name (" not in result.output, f"Expected job_name prompt to be skipped:\n{result.output}"
        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        assert read_element_properties(parent=suite) == {
            "dd_tags[job_name]": "ci-manual-job",
            "dd_tags[job_display_name]": "ci-manual-job",
        }, "Expected trimmed --job-name value and defaulting job_display_name in XML properties"

    @pytest.mark.parametrize("blank_job_name", ["", "   \t", "\x01", "\x00\x1f"])
    def test_blank_job_name_fails_fast_before_prompting(self, tmp_path: Path, blank_job_name: str) -> None:
        """Verify blank or XML-control-char-only --job-name fails fast before prompting."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        runner = CliRunner()

        with patch(target=f"{REPORTER_MODULE}._run_interactive_mode") as interactive_mock:
            result = runner.invoke(
                cli=main,
                args=["--tests-dir", str(tests_dir), "--job-name", blank_job_name],
            )

        assert result.exit_code != 0, f"Expected non-zero exit code, got {result.exit_code}"
        assert "--job-name must be a non-empty string" in result.output, (
            f"Expected job-name validation error in output:\n{result.output}"
        )
        assert not interactive_mock.called, "Expected failure before interactive prompting"

    @pytest.mark.parametrize("blank_display_name", ["", "   \t", "\x01", "\x00\x1f"])
    def test_blank_job_display_name_fails_fast_before_prompting(
        self,
        tmp_path: Path,
        blank_display_name: str,
    ) -> None:
        """Verify blank or XML-control-char-only --job-display-name fails fast before prompting."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        runner = CliRunner()

        with patch(target=f"{REPORTER_MODULE}._run_interactive_mode") as interactive_mock:
            result = runner.invoke(
                cli=main,
                args=["--tests-dir", str(tests_dir), "--job-display-name", blank_display_name],
            )

        assert result.exit_code != 0, f"Expected non-zero exit code, got {result.exit_code}"
        assert "--job-display-name must be a non-empty string" in result.output, (
            f"Expected job-display-name validation error in output:\n{result.output}"
        )
        assert not interactive_mock.called, "Expected failure before interactive prompting"

    def test_arch_propagates_to_testcase_markers(self, tmp_path: Path) -> None:
        """Verify non-multi --arch emits dd_tags[test.marker.<arch>] on generated testcases."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        output_path = tmp_path / "arch_markers.xml"
        runner = CliRunner()

        result = runner.invoke(
            cli=main,
            args=["--tests-dir", str(tests_dir), "--output", str(output_path), "--arch", "amd64", "--job-name", "job"],
            input="p\n",
        )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        testcase = suite.find("testcase")
        assert testcase is not None, "Expected <testcase> element"
        assert list(read_element_properties(parent=testcase).items()) == [
            ("dd_tags[test.marker.amd64]", "true"),
            ("dd_tags[test.marker.network]", "true"),
            ("dd_tags[test.marker.tier2]", "true"),
        ], "Expected amd64, network, and tier2 per-test markers"

    @pytest.mark.parametrize(
        "import_exc",
        [
            ConfigException("no kubeconfig found"),
            OSError("cannot read kubeconfig"),
            YAMLError("malformed kubeconfig"),
        ],
    )
    def test_from_cluster_fails_when_cluster_module_import_errored(
        self,
        tmp_path: Path,
        import_exc: Exception,
    ) -> None:
        """Verify --from-cluster fails cleanly when lazy cluster_info import errors."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        runner = CliRunner()

        with patch(target=f"{REPORTER_MODULE}.importlib.import_module", side_effect=import_exc):
            result = runner.invoke(cli=main, args=["--tests-dir", str(tests_dir), "--from-cluster"])

        assert result.exit_code != 0, f"Expected non-zero exit code, got {result.exit_code}"
        assert str(import_exc) in result.output, f"Expected import error in output:\n{result.output}"
        assert "Provide a kubeconfig." in result.output, f"Expected guidance in output:\n{result.output}"

    @pytest.mark.parametrize("invalid_suite_name", ["   ", "\x01", "\x00\x1f"])
    def test_blank_suite_name_fails_fast_before_prompting(
        self,
        tmp_path: Path,
        invalid_suite_name: str,
    ) -> None:
        """Verify blank or XML-control-char-only --suite-name fails fast before prompting."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        runner = CliRunner()

        with patch(target=f"{REPORTER_MODULE}._run_interactive_mode") as interactive_mock:
            result = runner.invoke(cli=main, args=["--tests-dir", str(tests_dir), "--suite-name", invalid_suite_name])

        assert result.exit_code != 0, f"Expected non-zero exit code, got {result.exit_code}"
        assert "--suite-name must be a non-empty string" in result.output, (
            f"Expected suite-name validation error in output:\n{result.output}"
        )
        assert not interactive_mock.called, "Expected failure before interactive prompting"

    def test_no_tests_found_exits_zero_without_creating_output_dir(self, tmp_path: Path) -> None:
        """Verify an empty scan exits 0 and does not create the --output parent directory."""
        empty_tests_dir = tmp_path / "empty_tests"
        empty_tests_dir.mkdir()
        nonexistent_dir = tmp_path / "missing_empty_dir"
        output_path = nonexistent_dir / "report.xml"
        runner = CliRunner()

        result = runner.invoke(cli=main, args=["--tests-dir", str(empty_tests_dir), "--output", str(output_path)])

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert "No manual tests found." in result.output, f"Expected empty-scan notice in output:\n{result.output}"
        assert not nonexistent_dir.exists(), f"Expected {nonexistent_dir} not to be created on empty collection"

    def test_invalid_marker_does_not_create_output_dir(self, tmp_path: Path) -> None:
        """Verify an invalid -m expression fails without creating the --output parent directory."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        nonexistent_dir = tmp_path / "missing_marker_dir"
        output_path = nonexistent_dir / "report.xml"
        runner = CliRunner()

        result = runner.invoke(
            cli=main,
            args=["--tests-dir", str(tests_dir), "-m", "gating and (", "--output", str(output_path)],
        )

        assert result.exit_code != 0, f"Expected non-zero exit code, got {result.exit_code}"
        assert "Invalid marker expression" in result.output, f"Expected marker error in output:\n{result.output}"
        assert not nonexistent_dir.exists(), f"Expected {nonexistent_dir} not to be created on invalid -m"

    def test_unwritable_cwd_without_output_fails_fast_before_prompting(self, tmp_path: Path) -> None:
        """Verify unwritable cwd fails fast before prompting when --output is omitted."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        runner = CliRunner()

        with (
            patch(target=f"{REPORTER_MODULE}.os.access", side_effect=lambda path, mode: mode != os.W_OK),
            patch(target=f"{REPORTER_MODULE}._run_interactive_mode") as interactive_mock,
        ):
            result = runner.invoke(cli=main, args=["--tests-dir", str(tests_dir)])

        assert result.exit_code != 0, f"Expected non-zero exit code, got {result.exit_code}"
        assert "is not writable" in result.output, f"Expected unwritable cwd error in output:\n{result.output}"
        assert "pass --output" in result.output, f"Expected --output hint in output:\n{result.output}"
        assert not interactive_mock.called, "Expected failure before interactive prompting"

    def test_quit_after_verdict_writes_partial_report(self, tmp_path: Path) -> None:
        """Verify quitting with 'q' after collecting verdicts writes a report containing them."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=2)
        output_path = tmp_path / "partial.xml"
        runner = CliRunner()

        result = runner.invoke(
            cli=main,
            args=["--tests-dir", str(tests_dir), "--output", str(output_path)],
            input="\np\nq\n",
        )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert output_path.is_file(), f"Expected partial report at {output_path}"
        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        assert suite.get("tests") == "1", f"Expected 1 test in partial report, got {suite.get('tests')!r}"

    def test_quit_with_zero_verdicts_writes_nothing_and_exits_zero(self, tmp_path: Path) -> None:
        """Verify quitting before recording any verdict exits 0 and writes no file."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        output_path = tmp_path / "empty.xml"
        runner = CliRunner()

        result = runner.invoke(
            cli=main,
            args=["--tests-dir", str(tests_dir), "--output", str(output_path)],
            input="\nq\n",
        )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert "No results collected" in result.output, f"Expected no-results message in output:\n{result.output}"
        assert not output_path.exists(), "Expected no report file when zero verdicts collected"

    def test_interrupt_after_verdict_writes_partial_report(self, tmp_path: Path) -> None:
        """Verify Ctrl-C after 1 verdict writes a JUnit XML report with that verdict."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=2)
        output_path = tmp_path / "interrupted.xml"
        runner = CliRunner()

        with patch(target=f"{REPORTER_MODULE}.click.prompt", side_effect=["", "s", KeyboardInterrupt()]):
            result = runner.invoke(
                cli=main,
                args=["--tests-dir", str(tests_dir), "--output", str(output_path)],
            )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert output_path.is_file(), f"Expected partial report written to {output_path}"
        suite = ElementTree.parse(source=output_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element"
        assert suite.get("tests") == "1", f"Expected 1 test recorded, got {suite.get('tests')!r}"
        assert suite.get("skipped") == "1", f"Expected skipped='1', got {suite.get('skipped')!r}"

    def test_dry_run_prints_metadata_and_creates_no_output_dir(self, tmp_path: Path) -> None:
        """Verify --dry-run prints job_name and all suite tags without writing XML or creating parent dirs."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        nonexistent_dir = tmp_path / "dry_missing_dir"
        output_path = nonexistent_dir / "dry.xml"
        runner = CliRunner()

        result = runner.invoke(
            cli=main,
            args=[
                "--tests-dir",
                str(tests_dir),
                "--output",
                str(output_path),
                "--suite-name",
                "preview-suite",
                "--cnv-version",
                "4.20.2",
                "--ocp-version",
                "4.20.5",
                "--cluster",
                "bm15a",
                "--cluster-domain",
                "bm15a.example.com",
                "--cluster-id",
                "11111111-2222-3333-4444-555555555555",
                "--storage-class",
                "ocs",
                "--cni",
                "OVNKubernetes",
                "--ip-stack",
                "dual",
                "--arch",
                "arm64",
                "--dry-run",
            ],
            input="\np\n",
        )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert not nonexistent_dir.exists(), f"Expected --dry-run not to create {nonexistent_dir}"
        assert not output_path.exists(), "Expected --dry-run not to create output file"
        for expected_line in (
            "Suite name: preview-suite",
            "Suite tags:",
            "cnv_version = 4.20.2",
            "cnv_xy_version = 4.20",
            "ocp_version = 4.20.5",
            "cluster = bm15a",
            "cluster_domain = bm15a.example.com",
            "cluster_id = 11111111-2222-3333-4444-555555555555",
            "storage_class = ocs",
            "cni = OVNKubernetes",
            "ip_stack = dual",
            "arch = arm64",
            "job_name = manual-cnv-4.20-network-arm64",
            f"Output path: {output_path}",
            "Dry run — no JUnit report was written.",
        ):
            assert expected_line in result.output, f"Expected {expected_line!r} in dry-run output:\n{result.output}"

    @pytest.mark.parametrize(
        ("target_attr", "exc", "retry_input", "expected_msg_fragment", "expect_path_in_log"),
        [
            pytest.param(
                "build_junit_xml",
                ValueError("invalid report"),
                None,
                "Failed to build JUnit report: invalid report",
                False,
                id="build-value-error",
            ),
            pytest.param(
                "write_junit_report",
                ValueError("payload too large"),
                None,
                "Failed to write JUnit report: payload too large",
                True,
                id="write-value-error",
            ),
            pytest.param(
                "write_junit_report",
                OSError("permission denied"),
                "   \n",
                "Failed to write JUnit report to",
                True,
                id="os-error-blank-retry",
            ),
            pytest.param(
                "write_junit_report",
                OSError("permission denied"),
                click.Abort(),
                "Failed to write JUnit report to",
                True,
                id="os-error-click-abort",
            ),
            pytest.param(
                "write_junit_report",
                OSError("permission denied"),
                KeyboardInterrupt(),
                "Failed to write JUnit report to",
                True,
                id="os-error-keyboard-interrupt",
            ),
        ],
    )
    def test_write_failure_exits_one_cleanly(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        target_attr: str,
        exc: Exception,
        retry_input: str | BaseException | None,
        expected_msg_fragment: str,
        expect_path_in_log: bool,
    ) -> None:
        """Verify build/write ValueError exits 1 immediately and OSError aborts cleanly on blank/Ctrl-C."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=1)
        output_path = tmp_path / "fail.xml"
        runner = CliRunner()

        with (
            caplog.at_level(level="ERROR"),
            patch(target=f"{REPORTER_MODULE}.{target_attr}", side_effect=exc),
        ):
            if isinstance(retry_input, BaseException):
                with patch(target=f"{REPORTER_MODULE}.click.prompt", side_effect=["p", retry_input]):
                    result = runner.invoke(
                        cli=main,
                        args=["--tests-dir", str(tests_dir), "--output", str(output_path), "--job-name", "ci-job"],
                    )
            else:
                cli_input = f"\np\n{retry_input}" if retry_input is not None else "\np\n"
                result = runner.invoke(
                    cli=main,
                    args=["--tests-dir", str(tests_dir), "--output", str(output_path)],
                    input=cli_input,
                )

        assert result.exit_code == 1, f"Expected exit code 1, got {result.exit_code}:\n{result.output}"
        assert expected_msg_fragment in result.output, f"Expected {expected_msg_fragment!r} in output:\n{result.output}"
        assert str(exc) in result.output, f"Expected {str(exc)!r} in output:\n{result.output}"
        assert str(exc) in caplog.text, f"Expected {str(exc)!r} in error log:\n{caplog.text}"
        if expect_path_in_log:
            assert str(output_path) in caplog.text, f"Expected target path {output_path} in error log:\n{caplog.text}"
        if isinstance(exc, ValueError):
            assert "Enter an alternate output path" not in result.output, (
                f"Expected ValueError to exit immediately without retry prompt:\n{result.output}"
            )
        if retry_input == "   \n":
            assert "Enter an alternate output path" in result.output, (
                f"Expected OSError to prompt for an alternate output path:\n{result.output}"
            )

    @pytest.mark.parametrize(
        ("verdict_input", "alternate_relpath", "expected_tests", "expected_skipped"),
        [
            pytest.param("p\ns\n", "recovered.xml", "2", "1", id="full-verdicts-flat"),
            pytest.param("p\nq\n", "subdir/recovered.xml", "1", "0", id="partial-verdicts-nested"),
        ],
    )
    def test_write_oserror_retries_alternate_path_preserving_verdicts(
        self,
        tmp_path: Path,
        verdict_input: str,
        alternate_relpath: str,
        expected_tests: str,
        expected_skipped: str,
    ) -> None:
        """Verify OSError on initial write prompts for an alternate path, writes XML, and preserves verdicts."""
        tests_dir = write_manual_tests_dir(tmp_path=tmp_path, test_count=2)
        initial_path = tmp_path / "initial.xml"
        alternate_path = tmp_path / alternate_relpath
        runner = CliRunner()

        with patch(
            target=f"{REPORTER_MODULE}.write_junit_report",
            side_effect=make_write_junit_failing_for(failed_path=initial_path),
        ):
            result = runner.invoke(
                cli=main,
                args=["--tests-dir", str(tests_dir), "--output", str(initial_path), "--job-name", "ci-job"],
                input=f"{verdict_input}{alternate_path}\n",
            )

        assert result.exit_code == 0, f"Expected exit code 0, got {result.exit_code}:\n{result.output}"
        assert f"Failed to write JUnit report to {initial_path}: disk full" in result.output, (
            f"Expected initial write error in output:\n{result.output}"
        )
        assert f"Wrote JUnit report ({expected_tests} results) to: {alternate_path}" in result.output, (
            f"Expected recovery confirmation in output:\n{result.output}"
        )
        assert not initial_path.exists(), f"Expected no file written at failed initial path {initial_path}"
        assert alternate_path.is_file(), f"Expected recovered report written to {alternate_path}"
        suite = ElementTree.parse(source=alternate_path).getroot().find("testsuite")
        assert suite is not None, "Expected <testsuite> element in recovered XML"
        assert suite.get("tests") == expected_tests, f"Expected tests={expected_tests!r}, got {suite.get('tests')!r}"
        assert suite.get("skipped") == expected_skipped, (
            f"Expected skipped={expected_skipped!r}, got {suite.get('skipped')!r}"
        )
