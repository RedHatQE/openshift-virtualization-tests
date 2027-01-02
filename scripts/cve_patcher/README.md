# CVE Patcher

<!-- Co-authored-by: Gemini 4 Neon <noreply@google.com> -->

Opens security PRs only for High/Critical PyPI CVEs across `main`, `cnv-5.0`, `cnv-4.23`, and `cnv-4.22`.

Severity is `CVSS >= 7.0` (preferring CVSS v4 over v3, with `database_specific.severity` HIGH/CRITICAL fallback).

## How it works

- [`.github/workflows/cve-patcher.yml`](../../.github/workflows/cve-patcher.yml) runs daily at 06:00 UTC and via `workflow_dispatch`.
- [`scripts/cve_patcher/filter_osv_db.py`](filter_osv_db.py) downloads the PyPI database (`pypi-*.nedb.zst`) from `renovatebot/osv-offline` (`v2/index.json`), verifies its SHA-256 checksum, strips withdrawn, Low/Medium, and unrated records (preserving High/Critical and non-withdrawn `MAL-*` malicious-package records), and writes `"${RUNNER_TEMP}/osv-offline/pypi.nedb"`, which is bind-mounted read-only into Renovate at `/osv-offline`. Severity scoring prefers CVSS v4 over v3 and falls back to `database_specific.severity` (`HIGH`/`CRITICAL`) only when no CVSS vector parses, so a CVSS v4 rescore below `7.0` drops an advisory even if its legacy v3 score or label was higher.
- `renovatebot/github-action` runs self-hosted Renovate with `OSV_OFFLINE_ROOT_DIR=/osv-offline`, `OSV_OFFLINE_DISABLE_DOWNLOAD=true`, `.github/renovate-cve.json`, and `BOT3_TOKEN`. The Renovate container image is pinned by immutable OCI digest in `.github/workflows/cve-patcher.yml`; Renovate's `osvVulnerabilityAlerts` is marked experimental upstream — re-verify behavior whenever the image digest is bumped.
- Renovate handles `pep621`/`uv.lock` updates (direct and transitive), PR lifecycle, rebasing, closed-PR respect, `Signed-off-by` (`:gitSignOff`), `security-cve` labeling (exempt from `close-stale-prs.yml`), and a separate `CVE Dependency Dashboard` issue for unresolved OSV vulnerabilities.
- CVE PRs update both `pyproject.toml` and `uv.lock` while keeping Renovate's default `update-lockfile` (`vulnerabilityFixStrategy: "lowest"`) pinning:
  - `.github/workflows/cve-patcher.yml` bind-mounts `scripts/cve_patcher` read-only at `/cve-patcher:ro` via `docker-volumes` (semicolon-delimited alongside `/osv-offline:ro`).
  - A `postUpgradeTasks` rule for `pep621` (`project.dependencies`, `project.optional-dependencies`, `dependency-groups`, and `uv.lock`) invokes `python3 /cve-patcher/update_pyproject_cve.py {{{depName}}} {{{newVersion}}}` (strictly allowlisted via `allowedCommands`, with `allowShellExecutorForPostUpgradeCommands: false`, using Containerbase `python` and `uv`). `build-system.requires` (e.g., `hatchling`, which is not locked in `uv.lock`) is intentionally excluded from `postUpgradeTasks` and tracked on the `CVE Dependency Dashboard` instead.
  - For direct dependencies declared in `pyproject.toml`, [`scripts/cve_patcher/update_pyproject_cve.py`](update_pyproject_cve.py) bumps the lower bound in place via `uv add --no-sync` (preserving extras, groups/optionals, compatible-release/upper bounds, and markers).
  - For transitive (`uv.lock`-only) dependencies, the helper adds or updates the floor under `[tool.uv] constraint-dependencies` and runs `uv lock`, avoiding breaking Linux installs on platform-marked packages (such as `pywin32`) or promoting dev-only transitive deps into `[project].dependencies`.
- Uses `branchPrefix: "renovate-cve/"` and `requireConfig: "ignored"`, while `renovate.json` disables `osvVulnerabilityAlerts` and `vulnerabilityAlerts` so routine Friday updates on `main` (via Mend Renovate App) never collide.
- [`scripts/cve_patcher/report_wrapper_cves.py`](report_wrapper_cves.py) scans each configured branch's `uv.lock` against the filtered `pypi.nedb` and maintains a single rolling GitHub issue (`High/Critical CVEs via openshift-python-wrapper`, labeled `security-cve`) for High/Critical CVEs originating from `openshift-python-wrapper` itself or dependencies pulled exclusively by it, auto-closing the issue once resolved.

## Dependabot alerts

GitHub Dependabot alerts are currently disabled on this repository. If ever enabled and the Renovate token has read access to them, `.github/renovate-cve.json`'s `vulnerabilityAlerts` would ingest them globally across all `baseBranchPatterns` without `filter_osv_db.py`'s High/Critical filter. Prefer a dedicated single-repo fine-grained PAT (or GitHub App token) scoped to Contents, Pull requests, and Issues (Write) while omitting `Dependabot alerts: Read` and `Workflows: Write`.

## Release branches

Update `baseBranchPatterns` in `.github/renovate-cve.json` when release branches are added or retired.

## Local usage and tests

```console
uv run --only-group cve-patcher --locked python scripts/cve_patcher/filter_osv_db.py --output-dir "$(mktemp -d)"
GH_TOKEN="$(gh auth token)" uv run --only-group cve-patcher --locked python scripts/cve_patcher/report_wrapper_cves.py --osv-db <dir>/pypi.nedb --config .github/renovate-cve.json --dry-run  # GH_TOKEN is required to fetch branch uv.lock files
uv run tox -e cve-patcher-unittests
```
