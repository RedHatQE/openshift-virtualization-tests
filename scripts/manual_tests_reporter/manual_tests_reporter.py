#!/usr/bin/env -S uv run python
"""Manual Test Reporter — JUnit XML generator for manual tests.

Interactive CLI that collects tests marked with ``@pytest.mark.manual``,
shows full test context (docstrings, markers, preconditions) one-by-one,
lets the tester mark each as pass/fail/skip, and writes a JUnit XML report
ready for upload via the Jenkins manual tests upload job.
"""

from __future__ import annotations

import importlib
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

import click
from kubernetes.client.exceptions import ApiException
from kubernetes.config import ConfigException
from simple_logger.logger import get_logger
from urllib3.exceptions import HTTPError
from yaml import YAMLError

from scripts.manual_tests_reporter.collector import (
    ManualTestDetail,
    collect_manual_tests,
)
from scripts.manual_tests_reporter.junit_report import (
    DEFECT_LABELS,
    UNCLASSIFIED_LABEL,
    ManualTestResult,
    build_default_job_name,
    build_junit_xml,
    derive_cnv_xy_version,
    normalize_job_display_name,
    normalize_job_name,
    normalize_suite_name,
    resolve_testcase_markers,
    write_junit_report,
)
from utilities.exceptions import UnsupportedCPUArchitectureError

LOGGER = get_logger(name=__name__)

TERMINAL_WIDTH = 80
_DEFAULT_SUITE_NAME = "pytest"
_DEFAULT_TESTS_DIR = Path(__file__).resolve().parents[2] / "tests"

# Canonical suite-level Datadog tag order matching the JUnit XML specification.
_CANONICAL_SUITE_TAG_ORDER: tuple[str, ...] = (
    "cnv_xy_version",
    "cnv_version",
    "hco_bundle_version",
    "ocp_version",
    "cnv_channel",
    "iib_image",
    "job_name",
    "job_display_name",
    "cluster",
    "cluster_domain",
    "cluster_id",
    "storage_class",
    "cni",
    "ip_stack",
    "arch",
    "marker",
    "team",
    "tier",
)

# Interactive chooser: numeric key -> defect label.
_DEFECT_TYPES: dict[str, str] = {str(index): label for index, label in enumerate(DEFECT_LABELS, start=1)}
_DEFAULT_DEFECT_CHOICE = str(DEFECT_LABELS.index("To Investigate") + 1)


def _load_cluster_tags(include_hco_bundle_version: bool = True) -> dict[str, str]:
    """Lazily load cluster_info and query optional suite-level cluster tags.

    The ``cluster_info`` module transitively pulls the ``utilities.*`` chain,
    which resolves cluster architecture at import time. Loading it dynamically
    keeps non-``--from-cluster`` runs completely offline.

    Args:
        include_hco_bundle_version: Whether to resolve ``hco_bundle_version``
            from the cluster via InstallPlan and ``machine-config-daemon``.

    Returns:
        Dictionary of suite-level cluster tags derived from the cluster.

    Raises:
        click.ClickException: If the cluster modules fail to load.
    """
    try:
        cluster_info = importlib.import_module(name="scripts.manual_tests_reporter.cluster_info")
    except (
        ApiException,
        ConfigException,
        HTTPError,
        OSError,
        UnsupportedCPUArchitectureError,
        YAMLError,
    ) as exc:
        raise click.ClickException(
            f"--from-cluster requires cluster access, but the cluster modules failed to load: {exc}\n"
            "Provide a kubeconfig."
        ) from exc
    raw_cluster = cluster_info.get_cluster_attributes(include_hco_bundle_version=include_hco_bundle_version)
    return cluster_info.cluster_attributes_to_tags(cluster_attrs=raw_cluster)


def _prepare_junit_output_path(junit_path: Path, label: str = "--output") -> None:
    """Validate the JUnit output path and create its parent directory.

    Runs before interactive prompting so an unusable output path fails fast
    instead of discarding a finished session.

    Args:
        junit_path: Destination file path from ``--output`` / ``--junit-output``.
        label: Label used in error messages to refer to the path.

    Raises:
        click.ClickException: The path is a directory or a symlink, its
            parent cannot be created, or the destination is not writable.
    """
    if junit_path.is_dir():
        raise click.ClickException(f"{label} {junit_path} is a directory; pass a file path.")
    if junit_path.is_symlink():
        raise click.ClickException(
            f"{label} {junit_path} is a symlink; pass a regular file path (writing through a "
            "link would overwrite its target)."
        )
    try:
        junit_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise click.ClickException(f"Cannot create the directory for {label} {junit_path}: {exc}") from exc
    if junit_path.exists() and not os.access(path=junit_path, mode=os.W_OK):
        raise click.ClickException(f"{label} {junit_path} is not writable.")
    if not os.access(path=junit_path.parent, mode=os.W_OK):
        raise click.ClickException(f"The directory for {label} {junit_path} is not writable.")


def _write_junit_with_retry(target_path: Path, xml_content: str) -> Path:
    """Write a JUnit XML report, prompting for an alternate path on I/O errors.

    Creates missing parent directories before writing. If writing fails with
    ``OSError`` (or an alternate path fails validation in
    ``_prepare_junit_output_path``), prompts the tester for an alternate output
    path so collected verdicts are preserved instead of discarded.

    A ``ValueError`` from ``write_junit_report`` (for example, exceeding the
    50 MiB size cap) or a blank/Ctrl-C retry prompt terminates the process with
    exit code 1, discarding collected verdicts.

    Args:
        target_path: Initial destination file path.
        xml_content: JUnit XML document string.

    Returns:
        Path where the JUnit report was successfully written.
    """
    current_path = target_path
    retrying = False
    while True:
        try:
            if retrying:
                _prepare_junit_output_path(junit_path=current_path, label="Output path")
            else:
                current_path.parent.mkdir(parents=True, exist_ok=True)
            write_junit_report(xml_path=current_path, xml_content=xml_content)
            return current_path
        except ValueError as exc:
            LOGGER.error(f"Failed to write JUnit report to {current_path}: {exc}")
            click.echo(message=f"\n✗ Failed to write JUnit report: {exc}", err=True)
            sys.exit(1)
        except (click.ClickException, OSError) as exc:
            LOGGER.error(f"Failed to write JUnit report to {current_path}: {exc}")
            click.echo(message=f"\n✗ Failed to write JUnit report to {current_path}: {exc}", err=True)
            while True:
                try:
                    alternate_path = click.prompt(
                        text="Enter an alternate output path to retry (or leave blank to abort)",
                        default="",
                        show_default=False,
                        type=str,
                    ).strip()
                except click.Abort, KeyboardInterrupt:
                    sys.exit(1)
                if not alternate_path:
                    sys.exit(1)
                if "\x00" in alternate_path:
                    click.echo(message="Path cannot contain NUL bytes.", err=True)
                    continue
                try:
                    current_path = Path(alternate_path).expanduser()
                except RuntimeError as path_exc:
                    click.echo(message=f"✗ Invalid path: {path_exc}", err=True)
                    continue
                break
            retrying = True


def _display_test_detail(test: ManualTestDetail, index: int, total: int) -> None:
    """Display a single test's full context to stdout.

    Renders the test header, markers, fixtures, Polarion ID, docstrings,
    and separator lines using a fixed-width terminal format.

    Args:
        test: Manual test detail to display.
        index: 1-based index of the current test.
        total: Total number of tests.
    """
    header_line = "═" * TERMINAL_WIDTH
    separator_line = "─" * TERMINAL_WIDTH

    click.echo(message=f"\n{header_line}")
    click.echo(message=f"[{index}/{total}] {test.file_path}")
    if test.class_name:
        click.echo(message=f"       {test.class_name}::{test.method_name}")
    else:
        click.echo(message=f"       {test.method_name}")
    click.echo(message=header_line)
    click.echo()

    if test.module_markers:
        click.echo(message=f"Module markers: {', '.join(f'@{marker}' for marker in test.module_markers)}")
    if test.class_name:
        click.echo(message=f"Class:          {test.class_name}")
    if test.class_fixtures:
        click.echo(
            message=f"Class fixtures: @usefixtures({', '.join(f'"{fixture}"' for fixture in test.class_fixtures)})"
        )
    if test.class_markers:
        click.echo(message=f"Class markers:  {', '.join(f'@{marker}' for marker in test.class_markers)}")
    if test.test_markers:
        click.echo(message=f"Test markers:   {', '.join(f'@{marker}' for marker in test.test_markers)}")
    if test.polarion_id:
        click.echo(message=f"Polarion:       {test.polarion_id}")

    for section_label, docstring in (
        ("Module", test.module_docstring),
        ("Class docs", test.class_docstring),
        ("Description", test.test_docstring),
    ):
        if docstring and docstring.strip():
            click.echo()
            click.echo(message=f"{section_label}:")
            for line in docstring.strip().splitlines():
                click.echo(message=f"  {line}")

    click.echo()
    click.echo(message=separator_line)


def _run_interactive_mode(tests: list[ManualTestDetail], arch: str | None = None) -> list[ManualTestResult]:
    """Run interactive test result collection.

    Presents each manual test one-by-one and collects a verdict from the
    tester via the terminal. Quitting early (``q``) or interrupting
    (Ctrl-C / Ctrl-D) returns the verdicts collected so far.

    Args:
        tests: List of manual tests to present.
        arch: Optional cluster CPU architecture tag used to resolve per-test markers.

    Returns:
        List of ``ManualTestResult`` entries collected during the session.
    """
    results: list[ManualTestResult] = []
    total = len(tests)

    try:
        for index, test in enumerate(tests, start=1):
            markers = resolve_testcase_markers(
                file_path=test.file_path,
                explicit_markers=test.module_markers + test.class_markers + test.test_markers,
                arch=arch,
            )
            _display_test_detail(test=test, index=index, total=total)
            start_time = monotonic()

            while True:
                choice = (
                    click
                    .prompt(
                        text="Result (p=pass, f=fail, s=skip, q=quit)",
                        type=str,
                    )
                    .strip()
                    .lower()
                )

                if choice == "p":
                    duration_seconds = round(number=max(0.0, monotonic() - start_time), ndigits=2)
                    results.append(
                        ManualTestResult(
                            test=test.node_id,
                            status="PASSED",
                            file_path=test.file_path,
                            markers=markers,
                            duration_seconds=duration_seconds,
                        )
                    )
                    break
                elif choice == "f":
                    while True:
                        click.echo(message="Defect type:")
                        for key, label in _DEFECT_TYPES.items():
                            click.echo(message=f"  {key}. {label}")
                        defect_choice = click.prompt(
                            text=f"Choose (1-{len(_DEFECT_TYPES)}, default={_DEFAULT_DEFECT_CHOICE})",
                            type=str,
                            default=_DEFAULT_DEFECT_CHOICE,
                            show_default=False,
                        ).strip()
                        if defect_choice in _DEFECT_TYPES:
                            break
                        click.echo(message=f"Invalid choice '{defect_choice}'. Use 1-{len(_DEFECT_TYPES)}.")
                    issue_type_label = _DEFECT_TYPES[defect_choice]
                    comment = click.prompt(text="Comment (optional)", default="", show_default=False)
                    duration_seconds = round(number=max(0.0, monotonic() - start_time), ndigits=2)
                    results.append(
                        ManualTestResult(
                            test=test.node_id,
                            status="FAILED",
                            comment=comment,
                            issue_type_label=issue_type_label,
                            file_path=test.file_path,
                            markers=markers,
                            duration_seconds=duration_seconds,
                        )
                    )
                    break
                elif choice == "s":
                    duration_seconds = round(number=max(0.0, monotonic() - start_time), ndigits=2)
                    results.append(
                        ManualTestResult(
                            test=test.node_id,
                            status="SKIPPED",
                            file_path=test.file_path,
                            markers=markers,
                            duration_seconds=duration_seconds,
                        )
                    )
                    break
                elif choice == "q":
                    click.echo(message="Quitting — keeping results collected so far.")
                    return results
                else:
                    click.echo(message="Invalid choice. Use p/f/s/q.")
    except click.Abort, KeyboardInterrupt:
        click.echo(message="\nInterrupted — keeping results collected so far.")
        return results

    return results


@click.command(
    help="Manual Test Reporter — generate JUnit XML for @pytest.mark.manual tests.",
    epilog="Collects manual test verdicts interactively and writes a JUnit XML report "
    "for upload via the Jenkins manual tests upload job.",
)
@click.option(
    "--tests-dir",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default=_DEFAULT_TESTS_DIR,
    show_default=True,
    help="Tests directory to scan for @pytest.mark.manual tests.",
)
@click.option(
    "-m",
    "--marker",
    type=str,
    default=None,
    help="Pytest marker expression (e.g., 'gating', 'smoke and not tier3'); also sets the marker suite tag.",
)
@click.option(
    "-k",
    "--keyword",
    type=str,
    default=None,
    help="Keyword filter on test node IDs (e.g., 'test_connectivity').",
)
@click.option(
    "-o",
    "--output",
    "--junit-output",
    "output_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Destination JUnit XML file path (default: ./manual_tests_junit_<timestamp>.xml).",
)
@click.option(
    "--suite-name",
    type=str,
    default=_DEFAULT_SUITE_NAME,
    show_default=True,
    help="Name attribute for the JUnit <testsuite> element.",
)
@click.option(
    "--from-cluster",
    is_flag=True,
    default=False,
    help="Auto-fill optional cluster suite tags from the connected cluster.",
)
@click.option(
    "--cnv-version",
    type=str,
    default=None,
    help="Override the full CNV version suite tag (e.g., 4.20.2); also derives cnv_xy_version if omitted.",
)
@click.option(
    "--cnv-xy-version",
    type=str,
    default=None,
    help="Override the CNV X.Y version suite tag (e.g., 4.20).",
)
@click.option(
    "--hco-bundle-version",
    type=str,
    default=None,
    help="Override the HCO bundle version suite tag (e.g., v5.1.0.rhel9-72).",
)
@click.option(
    "--ocp-version",
    type=str,
    default=None,
    help="Override the OpenShift version suite tag (e.g., 4.20.5).",
)
@click.option(
    "--cnv-channel",
    type=str,
    default=None,
    help="Override the CNV channel suite tag (e.g., stable, candidate, nightly).",
)
@click.option(
    "--iib-image",
    type=str,
    default=None,
    help="Override the IIB catalog image suite tag.",
)
@click.option(
    "--job-name",
    type=str,
    default=None,
    help="Explicit Datadog job_name tag; if omitted, a default is suggested and prompted before verdicts.",
)
@click.option(
    "--job-display-name",
    type=str,
    default=None,
    help="Optional Datadog job_display_name override (defaults to job_name if omitted).",
)
@click.option("--cluster", type=str, default=None, help="Override the cluster suite tag.")
@click.option("--cluster-domain", type=str, default=None, help="Override the cluster_domain suite tag.")
@click.option("--cluster-id", type=str, default=None, help="Override the cluster_id suite tag.")
@click.option(
    "--storage-class",
    "--sc",
    "storage_class",
    type=str,
    default=None,
    help="Override the storage_class suite tag.",
)
@click.option("--cni", type=str, default=None, help="Override the cni suite tag.")
@click.option("--ip-stack", type=str, default=None, help="Override the ip_stack suite tag (ipv4, ipv6, dual).")
@click.option("--arch", type=str, default=None, help="Override the arch suite tag (e.g., amd64, arm64, multi).")
@click.option(
    "--team",
    type=str,
    default=None,
    help="Optional suite-level team override (e.g., 'CNV Network'; omitted unless explicitly passed).",
)
@click.option(
    "--tier",
    type=str,
    default=None,
    help="Optional suite-level tier override (e.g., '2'; omitted unless explicitly passed).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print summary, suite metadata, and target output path without writing the XML file.",
)
def main(
    tests_dir: Path,
    marker: str | None,
    keyword: str | None,
    output_path: Path | None,
    suite_name: str,
    from_cluster: bool,
    cnv_version: str | None,
    cnv_xy_version: str | None,
    hco_bundle_version: str | None,
    ocp_version: str | None,
    cnv_channel: str | None,
    iib_image: str | None,
    job_name: str | None,
    job_display_name: str | None,
    cluster: str | None,
    cluster_domain: str | None,
    cluster_id: str | None,
    storage_class: str | None,
    cni: str | None,
    ip_stack: str | None,
    arch: str | None,
    team: str | None,
    tier: str | None,
    dry_run: bool,
) -> None:
    """Collect manual test verdicts interactively and write a JUnit XML report."""
    # Pre-session validation (fail fast before interactive prompting)
    try:
        normalized_suite_name = normalize_suite_name(suite_name=suite_name)
    except ValueError as exc:
        raise click.ClickException(f"--suite-name must be a non-empty string: {exc}") from exc

    normalized_job_name: str | None = None
    if job_name is not None:
        try:
            normalized_job_name = normalize_job_name(job_name=job_name)
        except ValueError as exc:
            raise click.ClickException(f"--job-name must be a non-empty string: {exc}") from exc

    normalized_job_display_name: str | None = None
    if job_display_name is not None:
        try:
            normalized_job_display_name = normalize_job_display_name(job_display_name=job_display_name)
        except ValueError as exc:
            raise click.ClickException(f"--job-display-name must be a non-empty string: {exc}") from exc

    # Collect manual tests before touching the filesystem or cluster so empty
    # scans or invalid -m expressions do not create output directories.
    filter_parts: list[str] = []
    if marker:
        filter_parts.append(f"-m '{marker}'")
    if keyword:
        filter_parts.append(f"-k '{keyword}'")
    filter_msg = f" (filters: {', '.join(filter_parts)})" if filter_parts else ""
    click.echo(message=f"Scanning {tests_dir} for manual tests{filter_msg}...")
    collected_tests = collect_manual_tests(
        tests_dir=tests_dir,
        marker_filter=marker,
        keyword_filter=keyword,
    )
    if not collected_tests:
        click.echo(message="No manual tests found.")
        sys.exit(0)
    click.echo(message=f"Found {len(collected_tests)} manual tests.\n")

    if not dry_run:
        if output_path is not None:
            _prepare_junit_output_path(junit_path=output_path)
        elif not os.access(path=Path.cwd(), mode=os.W_OK):
            raise click.ClickException(
                f"Current directory {Path.cwd()} is not writable; pass --output to a writable path."
            )

    raw_suite_tags: dict[str, str] = {}
    hco_bundle_override = hco_bundle_version.strip() if hco_bundle_version is not None else ""
    if from_cluster:
        cluster_tags = _load_cluster_tags(include_hco_bundle_version=not hco_bundle_override)
        raw_suite_tags.update(cluster_tags)
        click.echo(message=f"Loaded {len(cluster_tags)} cluster tags from connected cluster.")

    cli_tag_overrides: dict[str, str | None] = {
        "cnv_xy_version": cnv_xy_version,
        "cnv_version": cnv_version,
        "hco_bundle_version": hco_bundle_version,
        "ocp_version": ocp_version,
        "cnv_channel": cnv_channel,
        "iib_image": iib_image,
        "cluster": cluster,
        "cluster_domain": cluster_domain,
        "cluster_id": cluster_id,
        "storage_class": storage_class,
        "cni": cni,
        "ip_stack": ip_stack,
        "arch": arch,
        "marker": marker,
        "team": team,
        "tier": tier,
    }
    for tag_key, tag_value in cli_tag_overrides.items():
        if tag_value is not None and tag_value.strip():
            raw_suite_tags[tag_key] = tag_value.strip()

    cnv_version_override = cnv_version.strip() if cnv_version is not None else ""
    cnv_xy_override = cnv_xy_version.strip() if cnv_xy_version is not None else ""
    if cnv_version_override and not cnv_xy_override:
        derived_xy = derive_cnv_xy_version(cnv_version=cnv_version_override)
        if derived_xy is not None:
            raw_suite_tags["cnv_xy_version"] = derived_xy
        else:
            raw_suite_tags.pop("cnv_xy_version", None)
    elif hco_bundle_override and not raw_suite_tags.get("cnv_xy_version"):
        derived_xy = derive_cnv_xy_version(cnv_version=hco_bundle_override)
        if derived_xy is not None:
            raw_suite_tags["cnv_xy_version"] = derived_xy

    if normalized_job_name is not None:
        resolved_job_name = normalized_job_name
    else:
        suggested_job_name = build_default_job_name(
            tests_dir=tests_dir,
            cnv_xy_version=raw_suite_tags.get("cnv_xy_version"),
            marker=marker,
            arch=raw_suite_tags.get("arch"),
        )
        try:
            entered_job_name = click.prompt(
                text="Job name (press Enter to accept or enter a custom name)",
                default=suggested_job_name,
                type=str,
            ).strip()
        except click.Abort, KeyboardInterrupt:
            click.echo(message="\nAborted — no JUnit report was written.")
            sys.exit(0)
        try:
            resolved_job_name = normalize_job_name(job_name=entered_job_name)
        except ValueError:
            resolved_job_name = suggested_job_name

    raw_suite_tags["job_name"] = resolved_job_name
    raw_suite_tags["job_display_name"] = (
        normalized_job_display_name if normalized_job_display_name is not None else resolved_job_name
    )

    suite_tags = {
        tag_key: raw_suite_tags[tag_key] for tag_key in _CANONICAL_SUITE_TAG_ORDER if raw_suite_tags.get(tag_key)
    }

    # Interactive verdict collection
    results = _run_interactive_mode(tests=collected_tests, arch=suite_tags.get("arch"))

    # Summary
    pass_count = sum(1 for result in results if result.status == "PASSED")
    failed_results = [result for result in results if result.status == "FAILED"]
    skipped_count = sum(1 for result in results if result.status == "SKIPPED")
    click.echo(message="\n── Summary ──")
    click.echo(message=f"Collected: {len(collected_tests)} tests")
    click.echo(message=f"  PASSED:  {pass_count}")
    click.echo(message=f"  FAILED:  {len(failed_results)}")
    if failed_results:
        defect_counts: dict[str, int] = {}
        for result in failed_results:
            label = result.issue_type_label or UNCLASSIFIED_LABEL
            defect_counts[label] = defect_counts.get(label, 0) + 1
        for label, count in sorted(defect_counts.items()):
            click.echo(message=f"    {label}: {count}")
    click.echo(message=f"  Skipped: {skipped_count}")

    if not results:
        click.echo(message="\nNo results collected — no JUnit report was written.")
        sys.exit(0)

    timestamp = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
    target_path = output_path or Path(f"manual_tests_junit_{timestamp}.xml")

    if dry_run:
        click.echo(message=f"\nSuite name: {normalized_suite_name}")
        if suite_tags:
            click.echo(message="Suite tags:")
            for tag_key, tag_value in suite_tags.items():
                click.echo(message=f"  {tag_key} = {tag_value}")
        click.echo(message=f"Output path: {target_path}")
        click.echo(message="Dry run — no JUnit report was written.")
        sys.exit(0)

    polarion_lookup = {test.node_id: test.polarion_id for test in collected_tests if test.polarion_id}
    try:
        xml_content = build_junit_xml(
            results=results,
            suite_name=normalized_suite_name,
            suite_tags=suite_tags or None,
            polarion_lookup=polarion_lookup,
        )
    except ValueError as exc:
        LOGGER.error(f"Failed to build JUnit report: {exc}")
        click.echo(message=f"\n✗ Failed to build JUnit report: {exc}", err=True)
        sys.exit(1)

    written_path = _write_junit_with_retry(target_path=target_path, xml_content=xml_content)

    click.echo(message=f"\n✓ Wrote JUnit report ({len(results)} results) to: {written_path}")
    click.echo(message="  Upload this file using the Jenkins manual tests upload job.")


if __name__ == "__main__":
    main()
