"""Report High/Critical CVEs originating exclusively from openshift-python-wrapper.

Co-authored-by: Gemini 4 Neon <noreply@google.com>
"""

from __future__ import annotations

from argparse import ArgumentParser
from collections import defaultdict, deque
from json import dumps
from json import loads as load_json
from logging import INFO, basicConfig, getLogger
from operator import itemgetter
from os import environ
from pathlib import Path
from re import compile as compile_regex
from re import sub
from tomllib import loads
from typing import TYPE_CHECKING
from urllib.parse import quote
from urllib.request import Request, urlopen

from packaging.version import InvalidVersion, Version

if TYPE_CHECKING:
    from typing import Any

LOGGER = getLogger(name=__name__)

WRAPPER_PACKAGE = "openshift-python-wrapper"
ISSUE_TITLE = "High/Critical CVEs via openshift-python-wrapper"
ISSUE_LABEL = "security-cve"
GITHUB_API_URL = "https://api.github.com"
HTTP_TIMEOUT_SECONDS = 60
REPO_PATTERN = compile_regex(pattern=r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
ADVISORY_ID_PATTERN = compile_regex(pattern=r"^[A-Za-z0-9._-]+$")
EVENT_KIND_ORDER = {"introduced": 0, "fixed": 1, "last_affected": 2}
ZERO_VERSION = Version(version="0")


def _normalize_name(name: str) -> str:
    return sub(pattern=r"[-_.]+", repl="-", string=name).lower()


def _validate_repo(repo: str) -> None:
    if not REPO_PATTERN.fullmatch(repo) or any(segment in {".", ".."} for segment in repo.split("/")):
        raise ValueError(f"Invalid GitHub repository slug: {repo!r}")


def _sanitize_cell(value: str) -> str:
    return sub(pattern=r"[\r\n]+", repl=" ", string=value).replace("|", r"\|").replace("`", r"\`")


def _parse_version(raw_version: object) -> Version | None:
    if not isinstance(raw_version, str):
        return None
    try:
        return Version(version=raw_version)
    except InvalidVersion:
        return None


def find_wrapper_exclusive_packages(lock_data: dict[str, Any]) -> tuple[str | None, dict[tuple[str, str], list[str]]]:
    """Return ``(wrapper_version, {(pkg, ver): shortest_path})`` for packages dominated by ``openshift-python-wrapper``.

    Args:
        lock_data: Parsed ``uv.lock`` TOML mapping.

    Returns:
        Tuple of ``(wrapper_version, exclusive_paths)``, or ``(None, {})`` when the wrapper is absent.
    """
    nodes_by_name: dict[str, set[tuple[str, str]]] = defaultdict(set)
    roots: set[tuple[str, str]] = set()
    wrapper_nodes: set[tuple[str, str]] = set()
    packages = lock_data.get("package") or []

    for package in packages:
        package_name = _normalize_name(name=str(package["name"]))
        raw_version = package.get("version")
        node = (package_name, raw_version if isinstance(raw_version, str) else "")
        nodes_by_name[package_name].add(node)
        if package.get("source") in ({"virtual": "."}, {"editable": "."}):
            roots.add(node)
        if package_name == WRAPPER_PACKAGE and isinstance(raw_version, str):
            wrapper_nodes.add(node)

    if not wrapper_nodes:
        return None, {}

    children: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for package in packages:
        package_name = _normalize_name(name=str(package["name"]))
        raw_version = package.get("version")
        node = (package_name, raw_version if isinstance(raw_version, str) else "")
        dep_groups = [
            package.get("dependencies") or [],
            *(package.get("optional-dependencies") or {}).values(),
            *(package.get("dev-dependencies") or {}).values(),
        ]
        for deps in dep_groups:
            for dep in deps:
                dep_name = _normalize_name(name=str(dep["name"]))
                dep_version = dep.get("version")
                if isinstance(dep_version, str):
                    children[node].add((dep_name, dep_version))
                else:
                    children[node].update(nodes_by_name.get(dep_name, ()))

    other_reachable: set[tuple[str, str]] = {root for root in roots if root not in wrapper_nodes}
    other_queue = deque(iterable=other_reachable)
    while other_queue:
        for neighbor in children[other_queue.popleft()]:
            if neighbor not in wrapper_nodes and neighbor not in other_reachable:
                other_reachable.add(neighbor)
                other_queue.append(neighbor)

    sorted_wrapper_nodes = sorted(wrapper_nodes)
    wrapper_paths: dict[tuple[str, str], list[str]] = {node: [node[0]] for node in sorted_wrapper_nodes}
    wrapper_queue = deque(iterable=sorted_wrapper_nodes)
    while wrapper_queue:
        current = wrapper_queue.popleft()
        for neighbor in sorted(children[current]):
            if neighbor not in wrapper_paths:
                wrapper_paths[neighbor] = [*wrapper_paths[current], neighbor[0]]
                wrapper_queue.append(neighbor)

    wrapper_version = ", ".join(sorted(ver for _, ver in wrapper_nodes))
    return wrapper_version, {node: path for node, path in wrapper_paths.items() if node not in other_reachable}


def is_version_affected(version_str: str, affected_entry: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return ``(matched, sorted_unique_fixed_versions)`` for ``version_str`` against an OSV ``affected`` entry.

    Args:
        version_str: Locked package version string to evaluate.
        affected_entry: Single OSV ``affected`` record for the package.

    Returns:
        Tuple of ``(matched, fixed_versions)`` where ``fixed_versions`` are unique and sorted by ``Version``.
    """
    if (target := _parse_version(raw_version=version_str)) is None:
        return False, []

    matched_explicit = any(_parse_version(raw_version=ver) == target for ver in affected_entry.get("versions") or [])
    matched = False
    fixed_versions: set[str] = set()

    for range_entry in affected_entry.get("ranges") or []:
        if range_entry.get("type") != "ECOSYSTEM":
            continue
        parsed_events: list[tuple[tuple[int, Version, int], str, Version | None, str]] = []
        for event in range_entry.get("events") or []:
            if "introduced" in event:
                raw_ver = event["introduced"]
                if raw_ver == "0":
                    parsed_events.append(((0, ZERO_VERSION, EVENT_KIND_ORDER["introduced"]), "introduced", None, "0"))
                elif (parsed_ver := _parse_version(raw_version=raw_ver)) is not None:
                    parsed_events.append((
                        (1, parsed_ver, EVENT_KIND_ORDER["introduced"]),
                        "introduced",
                        parsed_ver,
                        raw_ver,
                    ))
            elif "fixed" in event:
                raw_ver = event["fixed"]
                if (parsed_ver := _parse_version(raw_version=raw_ver)) is not None:
                    parsed_events.append(((1, parsed_ver, EVENT_KIND_ORDER["fixed"]), "fixed", parsed_ver, raw_ver))
            elif "last_affected" in event:
                raw_ver = event["last_affected"]
                if (parsed_ver := _parse_version(raw_version=raw_ver)) is not None:
                    parsed_events.append((
                        (1, parsed_ver, EVENT_KIND_ORDER["last_affected"]),
                        "last_affected",
                        parsed_ver,
                        raw_ver,
                    ))

        in_interval = False
        matched_current_interval = False
        for _, kind, parsed_ver, raw_ver in sorted(parsed_events, key=itemgetter(0)):
            if kind == "introduced":
                in_interval = True
                if parsed_ver is None or target >= parsed_ver:
                    matched_current_interval = True
            elif kind == "fixed":
                if in_interval:
                    if matched_current_interval and parsed_ver is not None and target < parsed_ver:
                        fixed_versions.add(raw_ver)
                        matched = True
                    in_interval = False
                    matched_current_interval = False
            elif kind == "last_affected":
                if in_interval:
                    if matched_current_interval and parsed_ver is not None and target <= parsed_ver:
                        matched = True
                    in_interval = False
                    matched_current_interval = False

        if in_interval and matched_current_interval:
            matched = True

    is_affected = matched or matched_explicit
    return is_affected, sorted(fixed_versions, key=Version) if is_affected else []


def load_osv_by_package(osv_db_path: Path) -> dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]:
    """Index filtered OSV ``pypi.nedb`` records by normalized PyPI package name.

    Args:
        osv_db_path: Path to the filtered newline-delimited JSON ``pypi.nedb`` file.

    Returns:
        Mapping of normalized PyPI package name to ``(advisory, affected_entry)`` pairs.
    """
    osv_by_package: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    for raw_line in osv_db_path.read_text(encoding="utf-8").split("\n"):
        if not (stripped := raw_line.strip()):
            continue
        advisory = load_json(s=stripped)
        for affected_entry in advisory.get("affected") or []:
            pkg_info = affected_entry.get("package") or {}
            if pkg_info.get("ecosystem") == "PyPI" and (pkg_name := pkg_info.get("name")):
                osv_by_package[_normalize_name(name=str(pkg_name))].append((advisory, affected_entry))
    return dict(osv_by_package)


def find_wrapper_cves_in_lock(
    branch: str,
    lock_text: str,
    osv_by_package: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]],
) -> list[dict[str, Any]]:
    """Return deduplicated High/Critical CVE findings in ``openshift-python-wrapper``'s exclusive subtree.

    Args:
        branch: Git branch name associated with ``lock_text``.
        lock_text: Raw ``uv.lock`` TOML content.
        osv_by_package: OSV advisories indexed by normalized PyPI package name.

    Returns:
        Sorted list of deduplicated finding dictionaries for affected packages.
    """
    lock_data = loads(lock_text)
    wrapper_version, exclusive_paths = find_wrapper_exclusive_packages(lock_data=lock_data)
    if wrapper_version is None or not exclusive_paths:
        return []

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for package in lock_data.get("package") or []:
        package_name = _normalize_name(name=str(package.get("name") or ""))
        locked_version = package.get("version")
        if not isinstance(locked_version, str) or (node := (package_name, locked_version)) not in exclusive_paths:
            continue
        for advisory, affected_entry in osv_by_package.get(package_name, ()):
            matched, fixed_versions = is_version_affected(version_str=locked_version, affected_entry=affected_entry)
            if not matched:
                continue
            finding = grouped.setdefault(
                (branch, package_name, locked_version),
                {
                    "branch": branch,
                    "wrapper_version": wrapper_version,
                    "package": package_name,
                    "version": locked_version,
                    "fixed_versions": set(),
                    "advisory_ids": set(),
                    "dependency_path": exclusive_paths[node],
                },
            )
            cve_aliases = [
                alias_str
                for alias in advisory.get("aliases") or []
                if (alias_str := str(alias)).startswith("CVE-") and ADVISORY_ID_PATTERN.fullmatch(alias_str)
            ]
            advisory_id = str(advisory.get("id") or "")
            valid_ids = cve_aliases or ([advisory_id] if ADVISORY_ID_PATTERN.fullmatch(advisory_id) else [])
            finding["advisory_ids"].update(valid_ids)
            finding["fixed_versions"].update(fixed_versions)

    return [
        {
            **entry,
            "fixed_versions": sorted(entry["fixed_versions"], key=Version),
            "advisory_ids": sorted(entry["advisory_ids"]),
        }
        for _, entry in sorted(grouped.items())
    ]


def render_issue_body(findings: list[dict[str, Any]]) -> str:
    """Render a Markdown summary table for ``openshift-python-wrapper`` CVE findings."""
    lines = [
        "High/Critical CVEs found in `openshift-python-wrapper` or dependencies pulled exclusively by it.",
        "",
        "| Branch | openshift-python-wrapper | Package | Locked | Fix | Advisories | Dependency path |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for finding in findings:
        branch = _sanitize_cell(value=str(finding["branch"]))
        wrapper_version = _sanitize_cell(value=str(finding["wrapper_version"]))
        package = _sanitize_cell(value=str(finding["package"]))
        version = _sanitize_cell(value=str(finding["version"]))
        fixes = _sanitize_cell(value=", ".join(finding["fixed_versions"]) or "none")
        advisories = (
            ", ".join(
                f"`{_sanitize_cell(value=adv_id)}`"
                for adv_id in finding["advisory_ids"]
                if ADVISORY_ID_PATTERN.fullmatch(str(adv_id))
            )
            or "none"
        )
        dependency_path = _sanitize_cell(value=" -> ".join(finding["dependency_path"]))
        lines.append(
            f"| `{branch}` | `{wrapper_version}` | `{package}` | `{version}` | `{fixes}` | {advisories} "
            f"| `{dependency_path}` |"
        )
    return "\n".join(lines) + "\n"


def _github_request(
    url: str,
    token: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    accept: str = "application/vnd.github+json",
) -> bytes:
    headers = {"Authorization": f"Bearer {token}", "Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    data = dumps(obj=payload).encode("utf-8") if payload is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    with urlopen(url=Request(url=url, data=data, headers=headers, method=method), timeout=HTTP_TIMEOUT_SECONDS) as resp:
        return resp.read()


def sync_awareness_issue(repo: str, token: str, findings: list[dict[str, Any]]) -> str:
    """Create, update, close, or keep the rolling GitHub awareness issue in sync.

    Args:
        repo: GitHub repository slug in ``owner/name`` format.
        token: GitHub API bearer token.
        findings: Deduplicated CVE finding dictionaries across configured branches.

    Returns:
        One of ``"created"``, ``"updated"``, ``"unchanged"``, ``"closed"``, or ``"none"``.

    Raises:
        ValueError: If ``repo`` is not a valid ``owner/name`` repository slug.
    """
    _validate_repo(repo=repo)
    issues_url = f"{GITHUB_API_URL}/repos/{repo}/issues"
    existing: dict[str, Any] | None = None
    page = 1
    while True:
        page_url = f"{issues_url}?state=open&labels={ISSUE_LABEL}&per_page=100&page={page}"
        page_items = load_json(s=_github_request(url=page_url, token=token).decode("utf-8"))
        existing = next(
            (issue for issue in page_items if "pull_request" not in issue and issue.get("title") == ISSUE_TITLE),
            None,
        )
        if existing is not None or len(page_items) < 100:
            break
        page += 1

    if findings:
        body = render_issue_body(findings=findings)
        if existing is None:
            payload = {"title": ISSUE_TITLE, "body": body, "labels": [ISSUE_LABEL]}
            _github_request(url=issues_url, token=token, method="POST", payload=payload)
            return "created"
        if existing.get("body") == body:
            return "unchanged"
        _github_request(url=f"{issues_url}/{existing['number']}", token=token, method="PATCH", payload={"body": body})
        return "updated"
    if existing is None:
        return "none"
    _github_request(url=f"{issues_url}/{existing['number']}", token=token, method="PATCH", payload={"state": "closed"})
    return "closed"


def main(argv: list[str] | None = None) -> None:
    """Parse CLI arguments, scan configured branch lockfiles, and sync the awareness issue.

    Args:
        argv: Optional CLI argument list; defaults to ``sys.argv[1:]`` when ``None``.

    Raises:
        ValueError: If ``GH_TOKEN`` is not set or the configured repository slug is invalid.
    """
    basicConfig(level=INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = ArgumentParser(description="Report High/Critical CVEs originating from openshift-python-wrapper.")
    parser.add_argument("--osv-db", required=True, type=Path, help="Path to filtered pypi.nedb.")
    parser.add_argument("--config", required=True, type=Path, help="Path to Renovate CVE config JSON.")
    parser.add_argument("--dry-run", action="store_true", help="Print rendered issue body without updating GitHub.")
    args = parser.parse_args(argv)

    if not (token := environ.get("GH_TOKEN")):
        raise ValueError("GH_TOKEN environment variable is required")
    config = load_json(s=args.config.read_text(encoding="utf-8"))
    repo, branches = config["repositories"][0], config["baseBranchPatterns"]
    _validate_repo(repo=repo)
    osv_by_package = load_osv_by_package(osv_db_path=args.osv_db)

    findings: list[dict[str, Any]] = []
    for branch in branches:
        url = f"{GITHUB_API_URL}/repos/{repo}/contents/uv.lock?ref={quote(string=branch, safe='')}"
        lock_text = _github_request(url=url, token=token, accept="application/vnd.github.raw+json").decode("utf-8")
        findings.extend(find_wrapper_cves_in_lock(branch=branch, lock_text=lock_text, osv_by_package=osv_by_package))

    LOGGER.info(f"Found {len(findings)} openshift-python-wrapper CVE finding(s) across {len(branches)} branch(es)")
    if args.dry_run:
        print(render_issue_body(findings=findings) if findings else "No openshift-python-wrapper CVEs found.")
        return
    LOGGER.info(f"Awareness issue sync for {repo}: {sync_awareness_issue(repo=repo, token=token, findings=findings)}")


if __name__ == "__main__":
    main()
