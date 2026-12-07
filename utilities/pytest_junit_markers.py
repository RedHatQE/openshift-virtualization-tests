"""Helpers recording project markers as Datadog JUnit XML properties.

Records per-test project markers as Datadog Test Visibility JUnit XML
properties (``dd_tags[test.marker.<name>]="true"``) when ``--junitxml`` is
enabled.

Pure helper module invoked directly from root ``conftest.py``:
    - ``snapshot_project_markers`` is called from ``pytest_configure(tryfirst=True)``
      to snapshot ``pytest.ini`` markers via pytest's public
      ``config.getini(name="markers")`` API before built-in and third-party
      plugins register theirs.
    - ``attach_datadog_junit_markers`` is called from ``pytest_collection_finish``
      after all ``pytest_collection_modifyitems`` hooks have attached dynamic
      markers (team markers and ``tier2``, ``quarantined``, ``amd64``, ``nmstate``).
"""

from __future__ import annotations

from logging import getLogger
from typing import TYPE_CHECKING

from pytest import StashKey

if TYPE_CHECKING:
    from pytest import Config, Item

LOGGER = getLogger(name=__name__)
PROJECT_MARKERS_KEY = StashKey[frozenset[str]]()

# Excluded categories: execution ordering (early, first, last, order, incremental),
# data-collection plumbing (data_collector_scope, skip_must_gather_collection),
# and value-bearing ID markers (jira, polarion).
EXCLUDED_PROJECT_MARKERS: frozenset[str] = frozenset({
    "data_collector_scope",
    "early",
    "first",
    "incremental",
    "jira",
    "last",
    "order",
    "polarion",
    "skip_must_gather_collection",
})


def _parse_marker_names(marker_lines: list[str]) -> frozenset[str]:
    """Parse bare marker names from pytest ``markers`` ini configuration lines.

    Args:
        marker_lines: Raw marker definition lines from ``config.getini(name="markers")``.

    Returns:
        Frozenset of extracted marker names, ignoring blank lines and comments.
    """
    marker_names: set[str] = set()
    for raw_line in marker_lines:
        stripped_line = raw_line.strip()
        if not stripped_line or stripped_line.startswith("#"):
            continue
        marker_name = stripped_line.partition(":")[0].partition("(")[0].strip()
        if marker_name:
            marker_names.add(marker_name)
    return frozenset(marker_names)


def snapshot_project_markers(config: Config) -> frozenset[str]:
    """Snapshot project-defined markers from pytest.ini before plugins add theirs.

    Captures the markers declared in ``pytest.ini``, removes markers listed in
    ``EXCLUDED_PROJECT_MARKERS`` (execution-ordering, plumbing, and
    value-bearing ID markers), stashes the resulting allowlist on ``config``,
    and returns it.

    Args:
        config: Pytest configuration object.

    Returns:
        Frozenset of allowed project marker names.
    """
    ini_markers = _parse_marker_names(marker_lines=config.getini(name="markers"))
    allowed_markers = ini_markers - EXCLUDED_PROJECT_MARKERS
    config.stash[PROJECT_MARKERS_KEY] = allowed_markers
    return allowed_markers


def record_item_markers_for_datadog(item: Item, allowed_markers: frozenset[str]) -> None:
    """Record allowed project markers as Datadog JUnit XML properties on a test item.

    Deduplicates and sorts matching marker names from ``item.iter_markers()`` and
    appends ``("dd_tags[test.marker.<name>]", "true")`` to ``item.user_properties``
    for each matched marker. Idempotent: properties whose names already exist on
    ``item.user_properties`` are skipped.

    Args:
        item: Collected pytest test item to annotate.
        allowed_markers: Allowlist of project marker names to record.
    """
    existing_property_names = {prop_name for prop_name, _prop_value in item.user_properties}
    matched_markers = sorted({marker.name for marker in item.iter_markers()} & allowed_markers)
    for marker_name in matched_markers:
        property_name = f"dd_tags[test.marker.{marker_name}]"
        if property_name not in existing_property_names:
            item.user_properties.append((property_name, "true"))


def attach_datadog_junit_markers(config: Config, items: list[Item]) -> None:
    """Attach Datadog marker properties to collected items when JUnit XML is enabled.

    Called from ``pytest_collection_finish`` after all
    ``pytest_collection_modifyitems`` hooks have attached dynamic markers (such
    as team, ``tier2``, ``quarantined``, ``amd64``, and ``nmstate``). Does
    nothing when ``--junitxml`` is not configured.

    Args:
        config: Pytest configuration containing the stashed project markers.
        items: Collected test items to annotate.

    Raises:
        RuntimeError: If ``--junitxml`` is enabled without a prior
            ``snapshot_project_markers(config=config)`` call.
    """
    if not getattr(config.option, "xmlpath", None):
        return

    allowed_markers = config.stash.get(key=PROJECT_MARKERS_KEY, default=None)
    if allowed_markers is None:
        raise RuntimeError(
            "PROJECT_MARKERS_KEY is missing from config.stash; "
            "call snapshot_project_markers(config=config) in pytest_configure "
            "before attach_datadog_junit_markers()"
        )
    if not allowed_markers:
        LOGGER.warning(
            "No allowed project markers found in pytest config; skipping Datadog JUnit XML marker properties"
        )
        return

    for item in items:
        record_item_markers_for_datadog(item=item, allowed_markers=allowed_markers)

    LOGGER.info(
        f"Recorded Datadog JUnit XML marker properties for {len(items)} collected tests "
        f"using {len(allowed_markers)} allowed markers"
    )
