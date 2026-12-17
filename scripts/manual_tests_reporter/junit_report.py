# Co-authored-by: Claude <noreply@anthropic.com>
"""JUnit XML report builder and writer for manual test results.

Builds a JUnit XML report from collected manual test verdicts with
``dd_tags[...]`` properties for downstream Datadog Test Visibility upload
via the Jenkins job.

Note: durations are not tracked for manual verdicts, so every suite and
testcase intentionally reports ``time="0"``.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, get_args
from xml.etree import ElementTree

from simple_logger.logger import get_logger

LOGGER = get_logger(name=__name__)

# Maximum allowed JUnit XML payload size in bytes (50 MiB intake cap).
MAX_JUNIT_BYTES = 50 * 1024 * 1024

# Characters illegal in XML 1.0 (control chars other than tab/newline/CR),
# plus lone surrogates and the two noncharacters — none of them are
# encodable as UTF-8, so leaving them in turns the file write into a
# UnicodeEncodeError at the very end of a session.
_ILLEGAL_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")

# Datadog tag keys/values allow alphanumerics and _ . : / @ + -; anything
# else (spaces, quotes, backslashes...) makes datadog-ci reject or mangle
# the tag. The Jenkins upload pipeline sanitizes its tag values the same
# way (replacing illegal characters with underscores).
_ILLEGAL_TAG_CHARS = re.compile(r"[^A-Za-z0-9_.:/@+\-]")

# Job-name slug sanitization: collapse runs of disallowed chars to "-".
_NON_ALNUM_RUN = re.compile(r"[^a-z0-9]+")
_NON_VERSION_CHARS_RUN = re.compile(r"[^a-z0-9.]+")
_CNV_XY_VERSION_RE = re.compile(r"^[vV]?(\d+)\.(\d+)(?:$|[.\-+])")
_MAX_JOB_SCOPE_LEN = 40

# Verdict status type for a manual test result — single source of truth
Status = Literal["PASSED", "FAILED", "SKIPPED"]

# Valid verdict statuses for a manual test result, derived from Status
VALID_STATUSES = frozenset(get_args(Status))


@dataclass
class ManualTestResult:
    """Verdict for a single manual test.

    Attributes:
        test: Pytest-style node ID of the test.
        status: Verdict — ``PASSED``, ``FAILED`` or ``SKIPPED``.
        comment: Optional tester comment.
        issue_type_label: Defect classification label for failures.
        file_path: Optional repository-relative path to the test file.
    """

    test: str
    status: Status
    comment: str = ""
    issue_type_label: str | None = None
    file_path: str | None = None


# Defect label -> ``tfa.classification`` value. The vocabulary is RootCoz's,
# so a manual failure lands in the same Datadog facet buckets as an analysed
# CI failure. "To Investigate" and "No Defect" fold to ``unknown`` while the
# tester's original label is preserved on <failure type>.
CLASSIFICATION_BY_DEFECT_LABEL: dict[str, str] = {
    "Product Bug": "product_bug",
    "Automation Bug": "code_issue",
    "System Issue": "infrastructure",
    "To Investigate": "unknown",
    "No Defect": "unknown",
}

# Classification used when a failure carries no (or an unknown) defect label.
_DEFAULT_CLASSIFICATION = "unknown"

# Ordered defect labels offered by the interactive CLI. Declared here, next to
# the classification map above, so the vocabulary has a single home; the CLI
# only adds the numeric chooser keys.
DEFECT_LABELS: tuple[str, ...] = tuple(CLASSIFICATION_BY_DEFECT_LABEL)

# Defect label used when a failure carries none. Shared with the CLI's
# summary so the two cannot drift.
UNCLASSIFIED_LABEL = "Unclassified"


def classification_for_issue_type(issue_type_label: str | None) -> str:
    """Map a defect label to its ``tfa.classification`` tag value.

    Args:
        issue_type_label: Defect label chosen for the failure, e.g.
            ``"Product Bug"``; None when the tester gave no classification.

    Returns:
        The RootCoz classification tag value (e.g. ``"product_bug"``), or
        ``"unknown"`` when the label is absent or unrecognized.
    """
    return CLASSIFICATION_BY_DEFECT_LABEL.get(issue_type_label or "", _DEFAULT_CLASSIFICATION)


def _dd_tag_property(parent: ElementTree.Element, key: str, value: str) -> None:
    """Append a Datadog-ingestible tag property.

    Datadog only ingests ``<property name="dd_tags[key]">``; a plain-named
    property ships in the XML but is dropped on upload.

    Args:
        parent: ``<properties>`` element to append to.
        key: Tag key, e.g. ``"cluster"``.
        value: Tag value, e.g. ``"bm15a-tlv2"``.
    """
    ElementTree.SubElement(
        parent,
        "property",
        attrib={
            "name": f"dd_tags[{_sanitize_tag_text(text=key)}]",
            "value": _sanitize_tag_text(text=value),
        },
    )


def normalize_suite_name(suite_name: str) -> str:
    """Sanitize and validate a JUnit ``<testsuite>`` name.

    Args:
        suite_name: Raw suite name supplied by the caller.

    Returns:
        The XML-sanitized, whitespace-trimmed suite name.

    Raises:
        ValueError: If ``suite_name`` is empty after sanitization and stripping.
    """
    sanitized = _sanitize_xml_text(text=suite_name).strip()
    if not sanitized:
        raise ValueError("suite_name must be a non-empty string")
    return sanitized


def normalize_job_name(job_name: str) -> str:
    """Sanitize and validate a Datadog ``job_name`` suite tag.

    Args:
        job_name: Raw job name supplied by the caller.

    Returns:
        The Datadog-tag-sanitized, whitespace-trimmed job name.

    Raises:
        ValueError: If ``job_name`` is empty after sanitization and stripping.
    """
    sanitized = _sanitize_tag_text(text=job_name.strip())
    if not sanitized:
        raise ValueError("job_name must be a non-empty string")
    return sanitized


def derive_cnv_xy_version(cnv_version: str) -> str | None:
    """Derive the X.Y version prefix from a full CNV version string.

    Args:
        cnv_version: Full CNV version string (e.g., ``"4.20.2"``,
            ``"4.20-rc1"``, or ``"v4.20.2.rhel9-102"``).

    Returns:
        The ``"<major>.<minor>"`` version string (e.g., ``"4.20"``), or
        None when the string does not start with numeric major.minor components.
    """
    match = _CNV_XY_VERSION_RE.match(string=cnv_version.strip())
    if match:
        return f"{match.group(1)}.{match.group(2)}"
    return None


def build_default_job_name(
    tests_dir: Path,
    cnv_xy_version: str | None = None,
    marker: str | None = None,
    arch: str | None = None,
) -> str:
    """Build the default Datadog ``job_name`` for a manual test run.

    Format: ``manual-cnv-<cnv_xy_version>-<scope>`` (or ``manual-<scope>``
    when ``cnv_xy_version`` is absent/blank), with an optional
    ``-<arch>`` suffix for non-``amd64`` architectures.

    Args:
        tests_dir: Directory or test file path scanned for manual tests.
        cnv_xy_version: Optional CNV X.Y version (e.g., ``"4.20"``).
        marker: Optional pytest marker expression used as scope fallback.
        arch: Optional CPU architecture (e.g., ``"arm64"``, ``"amd64"``).

    Returns:
        Normalized default job name string.
    """
    parts = tests_dir.resolve().parts
    last_tests_idx: int | None = None
    for idx, part in enumerate(parts):
        if part == "tests":
            last_tests_idx = idx

    rel_parts: list[str] = []
    if last_tests_idx is not None:
        after_tests_idx = last_tests_idx + 1
        rel_parts = list(parts[after_tests_idx:])
    if rel_parts:
        rel_parts[-1] = rel_parts[-1].removesuffix(".py")
        raw_scope = "-".join(rel_parts[:2])
    elif marker and marker.strip():
        raw_scope = re.sub(
            pattern=r"\b(?:and|or|not)\b",
            repl=" ",
            string=marker,
            flags=re.IGNORECASE,
        )
    else:
        raw_scope = "pytest"

    scope = _NON_ALNUM_RUN.sub(repl="-", string=raw_scope.lower()).strip("-")[:_MAX_JOB_SCOPE_LEN].rstrip("-")
    if not scope:
        scope = "pytest"

    xy_version = ""
    if cnv_xy_version:
        cleaned_xy = _sanitize_xml_text(text=cnv_xy_version).strip().lower()
        xy_version = _NON_VERSION_CHARS_RUN.sub(repl="-", string=cleaned_xy).strip(".-")
    job_name = f"manual-cnv-{xy_version}-{scope}" if xy_version else f"manual-{scope}"

    if arch:
        sanitized_arch = _NON_ALNUM_RUN.sub(repl="-", string=arch.lower()).strip("-")
        if sanitized_arch and sanitized_arch != "amd64":
            job_name = f"{job_name}-{sanitized_arch}"

    return job_name


def _sanitize_xml_text(text: str) -> str:
    """Remove characters that are illegal in XML 1.0 or unencodable as UTF-8.

    Args:
        text: User-supplied text destined for an XML attribute or body.

    Returns:
        The text with illegal control characters, lone surrogates and the two
        noncharacters removed.
    """
    return _ILLEGAL_XML_CHARS.sub(repl="", string=text)


def _sanitize_tag_text(text: str) -> str:
    """Sanitize a value destined for a ``dd_tags[...]`` property.

    Datadog rejects or mangles tags containing characters outside its allowed
    set, so XML-illegal control characters are removed first and every
    character Datadog forbids in a tag becomes ``_``.

    Args:
        text: User-supplied tag key or value.

    Returns:
        The sanitized, tag-legal text.
    """
    return _ILLEGAL_TAG_CHARS.sub(repl="_", string=_sanitize_xml_text(text=text))


def _node_id_to_classname_and_name(node_id: str) -> tuple[str, str]:
    """Split a pytest node ID the way pytest's own junitxml plugin does.

    datadog-ci derives the test identity (full name, suite, module) from
    ``classname`` + ``name``, so the values must match what ``pytest
    --junitxml`` writes for the same node. pytest converts the module path
    to dots, drops the ``.py`` suffix and appends the class with ``.``,
    keeping any ``[param]`` id on the test name.

    Args:
        node_id: Pytest-style node ID, e.g.
            ``tests/foo/test_bar.py::TestClass::test_method[param]``.

    Returns:
        A tuple of (classname, name), e.g.
        ``("tests.foo.test_bar.TestClass", "test_method[param]")``.
        For a standalone test the classname is the dotted module path.
    """
    path_part, separator, scopes = node_id.partition("::")
    if not separator:
        return node_id, node_id
    module_path = path_part.removesuffix(".py").replace("/", ".")
    scope_head, bracket, param_suffix = scopes.partition("[")
    *class_names, func_name = scope_head.split("::")
    name = f"{func_name}{bracket}{param_suffix}"
    if class_names:
        module_path = ".".join([module_path, *class_names])
    return module_path, name


def build_junit_xml(
    results: list[ManualTestResult],
    suite_name: str,
    suite_tags: dict[str, str] | None = None,
    polarion_lookup: dict[str, str] | None = None,
) -> str:
    """Build a JUnit XML report from manual test results.

    Args:
        results: List of test verdicts.
        suite_name: Non-empty name for the ``<testsuite>`` element.
        suite_tags: Optional suite-level tags, emitted as ``dd_tags[<key>]``
            properties directly under ``<testsuite>``.
        polarion_lookup: Optional node_id -> Polarion ID mapping; matching
            tests get a ``dd_tags[polarion_id]`` property.

    Returns:
        The JUnit XML document as a string starting with an XML declaration.

    Raises:
        ValueError: If ``suite_name`` is empty after sanitization/stripping,
            or if any result has a status outside ``VALID_STATUSES``.
    """
    sanitized_suite_name = normalize_suite_name(suite_name=suite_name)

    for result in results:
        if result.status not in VALID_STATUSES:
            raise ValueError(
                f"Invalid status {result.status!r} for test {result.test!r}; "
                f"expected one of: {', '.join(sorted(VALID_STATUSES))}"
            )

    polarion_lookup = polarion_lookup or {}
    passed_count = sum(1 for result in results if result.status == "PASSED")
    failed_count = sum(1 for result in results if result.status == "FAILED")
    skipped_count = sum(1 for result in results if result.status == "SKIPPED")

    root = ElementTree.Element("testsuites")
    suite = ElementTree.SubElement(
        root,
        "testsuite",
        attrib={
            "name": sanitized_suite_name,
            "tests": str(len(results)),
            "failures": str(failed_count),
            "errors": "0",
            "skipped": str(skipped_count),
            "time": "0",
            "timestamp": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )

    normalized_suite_tags: list[tuple[str, str]] = []
    for raw_key, raw_value in (suite_tags or {}).items():
        sanitized_key = _sanitize_tag_text(text=raw_key.strip().lower())
        sanitized_value = _sanitize_tag_text(text=raw_value.strip())
        if sanitized_key and sanitized_value:
            normalized_suite_tags.append((sanitized_key, sanitized_value))
    if normalized_suite_tags:
        suite_properties = ElementTree.SubElement(suite, "properties")
        for tag_key, tag_value in normalized_suite_tags:
            _dd_tag_property(parent=suite_properties, key=tag_key, value=tag_value)

    for result in results:
        classname, name = _node_id_to_classname_and_name(node_id=result.test)
        testcase_attrib: dict[str, str] = {
            "classname": _sanitize_xml_text(text=classname),
            "name": _sanitize_xml_text(text=name),
            "time": "0",
        }
        file_attr = result.file_path
        if not file_attr:
            path_part, separator, _ = result.test.partition("::")
            if separator and path_part:
                file_attr = path_part
        if file_attr:
            sanitized_file = _sanitize_xml_text(text=file_attr)
            if sanitized_file:
                testcase_attrib["file"] = sanitized_file

        testcase = ElementTree.SubElement(suite, "testcase", attrib=testcase_attrib)

        testcase_tags: list[tuple[str, str]] = []
        polarion_id = polarion_lookup.get(result.test)
        if polarion_id:
            sanitized_polarion_id = _sanitize_tag_text(text=polarion_id.strip())
            if sanitized_polarion_id:
                testcase_tags.append(("polarion_id", sanitized_polarion_id))
        if result.status == "FAILED":
            testcase_tags.append((
                "tfa.classification",
                classification_for_issue_type(issue_type_label=result.issue_type_label),
            ))
        if testcase_tags:
            properties = ElementTree.SubElement(testcase, "properties")
            for tag_key, tag_value in testcase_tags:
                _dd_tag_property(parent=properties, key=tag_key, value=tag_value)

        if result.status == "FAILED":
            defect_label = result.issue_type_label or UNCLASSIFIED_LABEL
            sanitized_defect = _sanitize_xml_text(text=defect_label)
            sanitized_comment = _sanitize_xml_text(text=result.comment)
            failure = ElementTree.SubElement(
                testcase,
                "failure",
                attrib={
                    "type": sanitized_defect,
                    "message": sanitized_comment,
                },
            )
            failure.text = f"{sanitized_defect}: {sanitized_comment}" if sanitized_comment else sanitized_defect
        elif result.status == "SKIPPED":
            sanitized_comment = _sanitize_xml_text(text=result.comment)
            skipped_attrib = {"message": sanitized_comment} if sanitized_comment else {}
            ElementTree.SubElement(testcase, "skipped", attrib=skipped_attrib)

    LOGGER.info(
        f"Built JUnit report '{sanitized_suite_name}': "
        f"{passed_count} passed, {failed_count} failed, {skipped_count} skipped"
    )
    ElementTree.indent(tree=root, space="  ")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{ElementTree.tostring(element=root, encoding="unicode")}'


def write_junit_report(xml_path: Path, xml_content: str) -> None:
    """Write a JUnit XML document to disk atomically.

    The document is written to a sibling ``.partial`` file and then renamed
    onto the destination, so an interrupted or failing write never leaves a
    truncated report at the final path. Writing through a symlink is
    refused: following a link would overwrite whatever it points at.

    Args:
        xml_path: Destination file path.
        xml_content: JUnit XML document string.

    Raises:
        ValueError: The UTF-8 encoded XML size reaches or exceeds ``MAX_JUNIT_BYTES``.
        OSError: The destination is a symlink, or the write/rename failed.
    """
    xml_bytes = xml_content.encode(encoding="utf-8")
    if len(xml_bytes) >= MAX_JUNIT_BYTES:
        raise ValueError(f"JUnit XML size ({len(xml_bytes)} bytes) exceeds the {MAX_JUNIT_BYTES} byte limit")

    if xml_path.is_symlink():
        raise OSError(f"Refusing to write the report through the symlink {xml_path}")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=xml_path.parent,
            prefix=f".{xml_path.name}.",
            suffix=".partial",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(xml_bytes)
        os.replace(src=tmp_path, dst=xml_path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    LOGGER.info(f"Wrote JUnit report to {xml_path}")
