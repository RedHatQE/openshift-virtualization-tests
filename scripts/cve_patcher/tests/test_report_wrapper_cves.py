"""Unit tests for scripts.cve_patcher.report_wrapper_cves.

Co-authored-by: Gemini 4 Neon <noreply@google.com>
"""

from __future__ import annotations

from io import BytesIO
from json import dumps, loads
from tomllib import loads as load_toml
from typing import TYPE_CHECKING
from unittest.mock import patch

from pytest import mark, raises

from scripts.cve_patcher.report_wrapper_cves import (
    GITHUB_API_URL,
    ISSUE_LABEL,
    ISSUE_TITLE,
    WRAPPER_PACKAGE,
    find_wrapper_cves_in_lock,
    find_wrapper_exclusive_packages,
    is_version_affected,
    load_osv_by_package,
    main,
    render_issue_body,
    sync_awareness_issue,
)

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any
    from urllib.request import Request

    from pytest import CaptureFixture, MonkeyPatch

MODULE = "scripts.cve_patcher.report_wrapper_cves"
REPO = "RedHatQE/openshift-virtualization-tests"
TOKEN = "test-token"
SAMPLE_LOCK_TOML = """
package = [
    { name = "root-app", version = "5.1", source = { virtual = "." }, dependencies = [{ name = "openshift-python-wrapper" }, { name = "openshift-python-utilities" }, { name = "kubernetes" }] },
    { name = "openshift-python-utilities", version = "6.0.0", dependencies = [{ name = "openshift-python-wrapper" }] },
    { name = "openshift-python-wrapper", version = "11.0.157", dependencies = [{ name = "FastMCP" }, { name = "oauthlib" }] },
    { name = "fastmcp", version = "2.1.0", dependencies = [{ name = "authlib" }] },
    { name = "authlib", version = "1.6.4" },
    { name = "kubernetes", version = "32.0.0", dependencies = [{ name = "oauthlib" }] },
    { name = "oauthlib", version = "3.2.2" },
]
"""
SAMPLE_FINDINGS: list[dict[str, Any]] = [
    {
        "branch": "main",
        "wrapper_version": "11.0.157",
        "package": "authlib",
        "version": "1.6.4",
        "fixed_versions": ["1.6.5"],
        "advisory_ids": ["CVE-2025-0001"],
        "dependency_path": [WRAPPER_PACKAGE, "fastmcp", "authlib"],
    }
]
SAMPLE_BODY = render_issue_body(findings=SAMPLE_FINDINGS)
PR_ISSUE = {"number": 9, "title": ISSUE_TITLE, "pull_request": {}}
STALE_ISSUE = {"number": 42, "title": ISSUE_TITLE, "body": "stale"}
MATCHING_ISSUE = {"number": 42, "title": ISSUE_TITLE, "body": SAMPLE_BODY}


def test_find_wrapper_exclusive_packages() -> None:
    """Exclusive chain is returned; shared dep excluded; utilities->wrapper keeps authlib exclusive; missing -> None."""
    wrapper_version, exclusive = find_wrapper_exclusive_packages(lock_data=load_toml(SAMPLE_LOCK_TOML))
    expected_exclusive = {
        (WRAPPER_PACKAGE, "11.0.157"): [WRAPPER_PACKAGE],
        ("fastmcp", "2.1.0"): [WRAPPER_PACKAGE, "fastmcp"],
        ("authlib", "1.6.4"): [WRAPPER_PACKAGE, "fastmcp", "authlib"],
    }
    assert (wrapper_version, exclusive) == ("11.0.157", expected_exclusive), f"Bad result: {exclusive}"
    missing = find_wrapper_exclusive_packages(lock_data={"package": [{"name": "root", "source": {"editable": "."}}]})
    assert missing == (None, {}), f"Expected (None, {{}}) when wrapper is missing, got {missing}"


def test_forked_multi_version_lock_disambiguates_exclusive_versions() -> None:
    """Forked uv.lock with two authlib versions keeps only wrapper's version exclusive and reported."""
    forked_lock_toml = f"""
package = [
    {{ name = "root-app", version = "5.1", source = {{ virtual = "." }}, dependencies = [{{ name = "{WRAPPER_PACKAGE}" }}, {{ name = "authlib", version = "1.6.6" }}] }},
    {{ name = "{WRAPPER_PACKAGE}", version = "11.0.157", dependencies = [{{ name = "authlib", version = "1.6.4" }}] }},
    {{ name = "authlib", version = "1.6.4" }},
    {{ name = "authlib", version = "1.6.6" }},
]
"""
    wrapper_version, exclusive_paths = find_wrapper_exclusive_packages(lock_data=load_toml(forked_lock_toml))
    assert wrapper_version == "11.0.157", f"Expected wrapper version '11.0.157', got {wrapper_version!r}"
    assert ("authlib", "1.6.4") in exclusive_paths, f"Expected ('authlib', '1.6.4') in {exclusive_paths}"
    assert ("authlib", "1.6.6") not in exclusive_paths, f"Unexpected ('authlib', '1.6.6') in {exclusive_paths}"
    assert exclusive_paths[("authlib", "1.6.4")] == [WRAPPER_PACKAGE, "authlib"], (
        f"Unexpected path for ('authlib', '1.6.4'): {exclusive_paths[('authlib', '1.6.4')]}"
    )

    affected_entry = {
        "package": {"ecosystem": "PyPI", "name": "authlib"},
        "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2.0.0"}]}],
    }
    osv_by_package = {
        "authlib": [
            ({"id": "GHSA-auth-multi", "aliases": ["CVE-2025-9999"], "affected": [affected_entry]}, affected_entry)
        ]
    }
    findings = find_wrapper_cves_in_lock(branch="main", lock_text=forked_lock_toml, osv_by_package=osv_by_package)
    assert [(item["package"], item["version"], item["dependency_path"]) for item in findings] == [
        ("authlib", "1.6.4", [WRAPPER_PACKAGE, "authlib"]),
    ], f"Expected only wrapper-exclusive authlib 1.6.4 finding, got {findings}"


@mark.parametrize(
    argnames="ver, range_spec, versions, expected",
    argvalues=[
        ("1.5.0", ("ECOSYSTEM", [{"introduced": "1.0.0"}, {"fixed": "2.0.0"}]), [], (True, ["2.0.0"])),
        ("2.0.0", ("ECOSYSTEM", [{"introduced": "1.0.0"}, {"fixed": "2.0.0"}]), [], (False, [])),
        ("1.5.0", ("ECOSYSTEM", [{"introduced": "0"}, {"last_affected": "1.5.0"}]), [], (True, [])),
        ("1.5.1", ("ECOSYSTEM", [{"introduced": "0"}, {"last_affected": "1.5.0"}]), [], (False, [])),
        ("3.0.0", ("ECOSYSTEM", [{"introduced": "1.0.0"}]), [], (True, [])),
        ("1.6.4", None, [123, "1.6.4"], (True, [])),
        ("1.5.0", ("GIT", [{"introduced": "0"}]), [], (False, [])),
        ("not-a-version", None, ["not-a-version"], (False, [])),
        (
            "11.0.0",
            (
                "ECOSYSTEM",
                [{"introduced": "9.0.0"}, {"fixed": "10.0.2"}, {"introduced": "11.0.0"}, {"fixed": "11.0.1"}],
            ),
            [],
            (True, ["11.0.1"]),
        ),
        (
            "9.5.0",
            (
                "ECOSYSTEM",
                [{"introduced": "9.0.0"}, {"fixed": "10.0.2"}, {"introduced": "11.0.0"}, {"fixed": "11.0.1"}],
            ),
            [],
            (True, ["10.0.2"]),
        ),
        (
            "2.1.0",
            ("ECOSYSTEM", [{"introduced": "1.0.0"}, {"fixed": "1.2.0"}, {"introduced": "2.0.0"}]),
            [],
            (True, []),
        ),
        ("2.0.0", ("ECOSYSTEM", [{"fixed": "1.5.0"}, {"introduced": "0"}]), [], (False, [])),
        ("1.0.0", ("ECOSYSTEM", [{"fixed": "1.5.0"}, {"introduced": "0"}]), [], (True, ["1.5.0"])),
        (
            "1.6.0",
            ("ECOSYSTEM", [{"introduced": "1.0.0"}, {"introduced": "2.0.0"}, {"fixed": "1.5.0"}, {"fixed": "2.5.0"}]),
            [],
            (False, []),
        ),
        ("2.5.0", ("ECOSYSTEM", [{"introduced": "0"}, {"last_affected": "2.10.0-NA"}]), [], (True, [])),
        ("1.5.0", ("ECOSYSTEM", [{"introduced": "1.5.0"}, {"last_affected": "1.5.0"}]), [], (True, [])),
        ("2.0.0", ("ECOSYSTEM", [{"introduced": "1.5.0"}, {"last_affected": "1.5.0"}]), [], (False, [])),
        ("1.5.0", ("ECOSYSTEM", [{"introduced": "1.5.0"}, {"fixed": "1.5.0"}]), [], (False, [])),
        ("2.0.0", ("ECOSYSTEM", [{"introduced": "1.5.0"}, {"fixed": "1.5.0"}]), [], (False, [])),
        (
            "1.6.4",
            ("ECOSYSTEM", [{"introduced": "2.0.0"}, {"fixed": "2.0.1"}]),
            ["1.6.4"],
            (True, []),
        ),
        (
            "1.6.4",
            ("ECOSYSTEM", [{"introduced": "3.0.0"}, {"fixed": "3.5.0"}]),
            ["1.6.4"],
            (True, []),
        ),
    ],
)
def test_is_version_affected(ver: str, range_spec: Any, versions: list[Any], expected: tuple[bool, list[str]]) -> None:
    """Verify range bounds, open-ended intervals, versions lists, non-ECOSYSTEM, and InvalidVersion."""
    affected: dict[str, Any] = {"versions": versions}
    if range_spec is not None:
        affected["ranges"] = [{"type": range_spec[0], "events": range_spec[1]}]
    result = is_version_affected(version_str=ver, affected_entry=affected)
    assert result == expected, f"Expected {expected} for version {ver!r}, got {result}"


def test_end_to_end_osv_matching_dedup_and_render(tmp_path: Path) -> None:
    """Catches wrapper-exclusive CVEs, ignores shared/unaffected, deduplicates advisories, renders table."""
    specs = [
        (
            "GHSA-auth-1",
            ["CVE-2025-0001", "CVE-2025-[evil](https://evil.example)", "CVE-2025-9\nnewline"],
            "PyPI",
            "AuthLib",
            [{"introduced": "0"}, {"fixed": "1.6.5"}],
        ),
        ("GHSA-auth-2", [], "PyPI", "authlib", [{"introduced": "1.0.0"}, {"fixed": "1.6.6"}]),
        ("GHSA-bad\n[evil](https://evil.example)", [], "PyPI", "authlib", [{"introduced": "0"}]),
        ("MAL-2025-9", [], "PyPI", "fastmcp", [{"introduced": "2.0.0"}]),
        ("GHSA-shared", ["CVE-2025-7777"], "PyPI", "oauthlib", [{"introduced": "0"}]),
        ("GHSA-old-wrap", [], "PyPI", WRAPPER_PACKAGE, [{"introduced": "0"}, {"fixed": "11.0.100"}]),
        ("GHSA-npm", [], "npm", "authlib", [{"introduced": "0"}]),
    ]
    lines = []
    for adv_id, aliases, eco, pkg, events in specs:
        entry = {"package": {"ecosystem": eco, "name": pkg}, "ranges": [{"type": "ECOSYSTEM", "events": events}]}
        lines.append(dumps(obj={"id": adv_id, "aliases": aliases, "affected": [entry]}))
    osv_db = tmp_path / "pypi.nedb"
    osv_db.write_text(data="\n\n".join(lines) + "\n", encoding="utf-8")
    osv_by_package = load_osv_by_package(osv_db_path=osv_db)
    findings = find_wrapper_cves_in_lock(branch="main", lock_text=SAMPLE_LOCK_TOML, osv_by_package=osv_by_package)
    assert [(item["package"], item["advisory_ids"], item["fixed_versions"]) for item in findings] == [
        ("authlib", ["CVE-2025-0001", "GHSA-auth-2"], ["1.6.5", "1.6.6"]),
        ("fastmcp", ["MAL-2025-9"], []),
    ], f"Unexpected CVE findings: {findings}"
    empty_findings = find_wrapper_cves_in_lock(branch="main", lock_text="", osv_by_package=osv_by_package)
    assert not empty_findings, f"Expected empty findings for blank lockfile, got {empty_findings}"
    body = render_issue_body(findings=findings)
    expected_rows = [
        "| `authlib` | `1.6.4` | `1.6.5, 1.6.6` | `CVE-2025-0001`, `GHSA-auth-2` | `openshift-python-wrapper -> fastmcp -> authlib` |",
        "| `fastmcp` | `2.1.0` | `none` | `MAL-2025-9` | `openshift-python-wrapper -> fastmcp` |",
    ]
    assert all(row in body for row in expected_rows), f"Missing expected table row(s) in:\n{body}"


def test_render_issue_body_sanitizes_cells_and_filters_invalid_advisory_ids() -> None:
    """Markdown cells escape pipes/backticks/newlines and non-matching advisory IDs are skipped."""
    dirty_findings: list[dict[str, Any]] = [
        {
            "branch": "feat|x\r\n`y`",
            "wrapper_version": "11.0.157",
            "package": "auth|lib",
            "version": "1.6.4`bad`",
            "fixed_versions": ["1.6.5"],
            "advisory_ids": [
                "CVE-2025-0001",
                "CVE-2025|inject",
                "bad id\nwith newline",
                "[click](https://evil.example)",
            ],
            "dependency_path": [WRAPPER_PACKAGE, "pkg\nname"],
        }
    ]
    body = render_issue_body(findings=dirty_findings)
    expected_row = (
        r"| `feat\|x \`y\`` | `11.0.157` | `auth\|lib` | `1.6.4\`bad\`` | `1.6.5` "
        "| `CVE-2025-0001` | `openshift-python-wrapper -> pkg name` |"
    )
    assert expected_row in body, f"Expected sanitized row in:\n{body}"
    assert "inject" not in body and "newline" not in body and "evil.example" not in body, (
        f"Invalid advisory ID leaked into:\n{body}"
    )


@mark.parametrize(
    argnames="open_issues, findings, expected, write_spec",
    argvalues=[
        (
            [PR_ISSUE],
            SAMPLE_FINDINGS,
            "created",
            ("POST", {"title": ISSUE_TITLE, "body": SAMPLE_BODY, "labels": [ISSUE_LABEL]}),
        ),
        ([STALE_ISSUE], SAMPLE_FINDINGS, "updated", ("PATCH", {"body": SAMPLE_BODY})),
        ([MATCHING_ISSUE], SAMPLE_FINDINGS, "unchanged", None),
        ([STALE_ISSUE], [], "closed", ("PATCH", {"state": "closed"})),
        ([], [], "none", None),
    ],
)
def test_sync_awareness_issue(open_issues: list[Any], findings: list[Any], expected: str, write_spec: Any) -> None:
    """Verify create, update, unchanged, close, no-op, and PR-ignoring transitions."""
    recorded: list[Request] = []

    def fake_urlopen(url: Request, **_kwargs: Any) -> BytesIO:
        recorded.append(url)
        return BytesIO(initial_bytes=dumps(obj=open_issues).encode("utf-8") if url.method == "GET" else b"{}")

    with patch(target=f"{MODULE}.urlopen", side_effect=fake_urlopen):
        action = sync_awareness_issue(repo=REPO, token=TOKEN, findings=findings)
    assert action == expected, f"Expected action {expected!r}, got {action!r}"
    if write_spec is None:
        assert len(recorded) == 1, f"Expected only GET request, got {[req.method for req in recorded]}"
        return
    methods = [req.method for req in recorded]
    assert methods == ["GET", write_spec[0]], f"Expected ['GET', {write_spec[0]!r}], got {methods}"
    sent = loads(recorded[1].data.decode("utf-8")) if recorded[1].data else {}
    assert sent == write_spec[1], f"Unexpected payload: {sent}"


@mark.parametrize(argnames="dry_run", argvalues=[True, False])
def test_main_dry_run_and_live_sync(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str], dry_run: bool
) -> None:
    """Parses args, fetches uv.lock per branch, prints on --dry-run, or calls sync_awareness_issue."""
    osv_db, cfg = tmp_path / "pypi.nedb", tmp_path / "renovate-cve.json"
    adv = '{"id":"MAL-2025-1","affected":[{"package":{"ecosystem":"PyPI","name":"authlib"},"versions":["1.6.4"]}]}\n'
    osv_db.write_text(data=adv, encoding="utf-8")
    cfg.write_text(data=f'{{"repositories":["{REPO}"],"baseBranchPatterns":["main","cnv-4.18"]}}', encoding="utf-8")
    monkeypatch.setenv(name="GH_TOKEN", value=TOKEN)
    argv = ["--osv-db", str(osv_db), "--config", str(cfg), *(["--dry-run"] if dry_run else [])]
    with (
        patch(target=f"{MODULE}._github_request", return_value=SAMPLE_LOCK_TOML.encode("utf-8")) as mock_request,
        patch(target=f"{MODULE}.sync_awareness_issue", return_value="created") as mock_sync,
    ):
        main(argv=argv)
    urls = [call.kwargs["url"] for call in mock_request.call_args_list]
    assert [url.split("ref=")[1] for url in urls] == ["main", "cnv-4.18"], f"Unexpected branch fetches: {urls}"
    if dry_run:
        mock_sync.assert_not_called()
        assert "MAL-2025-1" in (out := capsys.readouterr().out) and "`cnv-4.18`" in out, f"Unexpected output: {out}"
    else:
        assert mock_sync.call_count == 1, f"Expected 1 sync call, got {mock_sync.call_count}"
        synced_findings = mock_sync.call_args.kwargs["findings"]
        assert len(synced_findings) == 2, f"Expected 2 findings, got {len(synced_findings)}: {synced_findings}"


def test_sync_awareness_issue_paginates() -> None:
    """Paginates GET /issues past 100 PRs/unrelated items and updates matching issue on page 2."""
    page_one = [PR_ISSUE, *({"number": idx, "title": f"Other {idx}"} for idx in range(99))]
    pages = [page_one, [STALE_ISSUE]]
    recorded: list[Request] = []

    def fake_urlopen(url: Request, **_kwargs: Any) -> BytesIO:
        recorded.append(url)
        if url.method == "GET":
            return BytesIO(initial_bytes=dumps(obj=pages[len(recorded) - 1]).encode("utf-8"))
        return BytesIO(initial_bytes=b"{}")

    with patch(target=f"{MODULE}.urlopen", side_effect=fake_urlopen):
        action = sync_awareness_issue(repo=REPO, token=TOKEN, findings=SAMPLE_FINDINGS)
    assert action == "updated", f"Expected 'updated', got {action!r}"
    actual_requests = [(req.method, req.full_url) for req in recorded]
    assert actual_requests == [
        ("GET", f"{GITHUB_API_URL}/repos/{REPO}/issues?state=open&labels={ISSUE_LABEL}&per_page=100&page=1"),
        ("GET", f"{GITHUB_API_URL}/repos/{REPO}/issues?state=open&labels={ISSUE_LABEL}&per_page=100&page=2"),
        ("PATCH", f"{GITHUB_API_URL}/repos/{REPO}/issues/{STALE_ISSUE['number']}"),
    ], f"Unexpected requests: {actual_requests}"


@mark.parametrize(
    argnames="bad_repo",
    argvalues=["../evil", "owner/..", "./repo", "owner/repo/extra", "owner/repo\n", "owner/repo?x=1", "bad"],
)
def test_invalid_repo_rejected(tmp_path: Path, monkeypatch: MonkeyPatch, bad_repo: str) -> None:
    """Invalid repository slugs raise ValueError before issuing GitHub API requests."""
    with raises(expected_exception=ValueError, match="Invalid GitHub repository"):
        sync_awareness_issue(repo=bad_repo, token=TOKEN, findings=[])
    osv_db, cfg = tmp_path / "pypi.nedb", tmp_path / "renovate-cve.json"
    osv_db.write_text(data="", encoding="utf-8")
    cfg.write_text(data=dumps(obj={"repositories": [bad_repo], "baseBranchPatterns": ["main"]}), encoding="utf-8")
    monkeypatch.setenv(name="GH_TOKEN", value=TOKEN)
    with raises(expected_exception=ValueError, match="Invalid GitHub repository"):
        main(argv=["--osv-db", str(osv_db), "--config", str(cfg)])


def test_main_missing_gh_token_raises(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """Missing GH_TOKEN raises ValueError before reading files."""
    monkeypatch.delenv(name="GH_TOKEN", raising=False)
    with raises(expected_exception=ValueError, match="GH_TOKEN"):
        main(argv=["--osv-db", str(tmp_path / "pypi.nedb"), "--config", str(tmp_path / "renovate-cve.json")])
