"""Unit tests for .github/renovate-cve.json and .github/workflows/cve-patcher.yml."""

from __future__ import annotations

from json import loads
from pathlib import Path
from re import compile as compile_regex
from typing import TYPE_CHECKING

from pytest import mark
from yaml import safe_load

if TYPE_CHECKING:
    from re import Pattern
    from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
RENOVATE_CVE_CONFIG_PATH = REPO_ROOT / ".github" / "renovate-cve.json"
CVE_PATCHER_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "cve-patcher.yml"


def _load_renovate_cve_config() -> dict[str, Any]:
    return loads(RENOVATE_CVE_CONFIG_PATH.read_text(encoding="utf-8"))


def _compiled_allowed_commands() -> list[Pattern[str]]:
    r"""Compile allowedCommands with JS RegExp end-of-string semantics.

    Renovate evaluates allowedCommands with JavaScript RegExp (without ``/m``),
    where ``$`` matches only the true end of the string. Python's ``re`` allows
    ``$`` to match before a trailing newline, so trailing ``$`` is translated to
    ``\Z`` to mirror Renovate's runtime behavior accurately.
    """
    config = _load_renovate_cve_config()
    allowed_commands = config["allowedCommands"]
    assert isinstance(allowed_commands, list) and allowed_commands, (
        f"Expected non-empty allowedCommands list, got {allowed_commands!r}"
    )
    return [compile_regex(pattern[:-1] + r"\Z" if pattern.endswith("$") else pattern) for pattern in allowed_commands]


def test_shell_executor_explicitly_disabled() -> None:
    """Post-upgrade commands must not run through a shell executor."""
    config = _load_renovate_cve_config()
    assert config["allowShellExecutorForPostUpgradeCommands"] is False, (
        "Expected allowShellExecutorForPostUpgradeCommands to be False, "
        f"got {config.get('allowShellExecutorForPostUpgradeCommands')!r}"
    )


def test_vulnerability_alerts_retains_default_lockfile_pinning() -> None:
    """Vulnerability alerts must not set rangeStrategy to 'bump' so Renovate pins uv.lock."""
    config = _load_renovate_cve_config()
    vulnerability_alerts = config["vulnerabilityAlerts"]
    assert vulnerability_alerts.get("rangeStrategy") != "bump", (
        f"vulnerabilityAlerts.rangeStrategy must not be 'bump': {vulnerability_alerts!r}"
    )
    assert vulnerability_alerts == {
        "enabled": True,
        "labels": ["security-cve"],
    }, f"Unexpected vulnerabilityAlerts config: {vulnerability_alerts!r}"


def test_pep621_post_upgrade_task_rule() -> None:
    """PEP 621 vulnerability updates run update_pyproject_cve.py without re-enabling routine updates."""
    config = _load_renovate_cve_config()
    package_rules = config["packageRules"]
    assert package_rules[0] == {"matchPackageNames": ["*"], "enabled": False}, (
        f"Expected first packageRule to keep routine updates disabled, got {package_rules[0]!r}"
    )

    post_upgrade_rule = package_rules[1]
    assert post_upgrade_rule.get("matchManagers") == ["pep621"], (
        f"Expected matchManagers == ['pep621'], got {post_upgrade_rule.get('matchManagers')!r}"
    )
    expected_dep_types = [
        "project.dependencies",
        "project.optional-dependencies",
        "dependency-groups",
        "uv.lock",
    ]
    assert post_upgrade_rule.get("matchDepTypes") == expected_dep_types, (
        f"Expected matchDepTypes == {expected_dep_types!r}, got {post_upgrade_rule.get('matchDepTypes')!r}"
    )
    assert "enabled" not in post_upgrade_rule, (
        f"postUpgradeTasks rule must not set 'enabled' (routine updates must stay disabled): {post_upgrade_rule!r}"
    )
    expected_post_upgrade_tasks = {
        "commands": ["python3 /cve-patcher/update_pyproject_cve.py {{{depName}}} {{{newVersion}}}"],
        "fileFilters": ["pyproject.toml", "uv.lock"],
        "executionMode": "update",
        "installTools": {
            "python": {},
            "uv": {},
        },
    }
    assert post_upgrade_rule["postUpgradeTasks"] == expected_post_upgrade_tasks, (
        f"Unexpected postUpgradeTasks config: {post_upgrade_rule['postUpgradeTasks']!r}"
    )


@mark.parametrize(
    argnames="command",
    argvalues=[
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib 4.0.1",
        "python3 /cve-patcher/update_pyproject_cve.py certifi 2026.11.20",
        "python3 /cve-patcher/update_pyproject_cve.py python-multipart 0.0.30",
        "python3 /cve-patcher/update_pyproject_cve.py pkg_name 1.0.0+local1",
        "python3 /cve-patcher/update_pyproject_cve.py pkg.name 1!2.0.0",
    ],
)
def test_allowed_commands_accepts_valid_script_commands(command: str) -> None:
    """Valid rendered update_pyproject_cve.py commands match allowedCommands."""
    patterns = _compiled_allowed_commands()
    assert any(pattern.fullmatch(command) for pattern in patterns), (
        f"Expected valid command to match allowedCommands: {command!r}"
    )


@mark.parametrize(
    argnames="command",
    argvalues=[
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib 4.0.1; id",
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib 4.0.1 && whoami",
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib 4.0.1 | cat",
        "python3 /cve-patcher/update_pyproject_cve.py $(id) 1.0.0",
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib $(id)",
        "python3 /cve-patcher/update_pyproject_cve.py `id` 1.0.0",
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib 4.0.1\nid",
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib 4.0.1\n",
        "python3 /cve-patcher/update_pyproject_cve.py --pyproject /etc/passwd oauthlib 4.0.1",
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib 4.0.1 --pyproject /etc/passwd",
        "python3 /cve-patcher/update_pyproject_cve.py -dev 1.0.0",
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib 4.0.1 extra-arg",
        "python3 /cve-patcher/update_pyproject_cve.py oauthlib",
        "python3 /cve-patcher/../evil.py oauthlib 4.0.1",
        "python3 /tmp/update_pyproject_cve.py oauthlib 4.0.1",
        "uv add --no-sync oauthlib>=4.0.1",
    ],
)
def test_allowed_commands_rejects_unsafe_or_invalid_commands(command: str) -> None:
    """Shell metacharacters, newlines, extra flags/args, and path traversal are rejected."""
    patterns = _compiled_allowed_commands()
    assert not any(pattern.search(command) for pattern in patterns), (
        f"Expected unsafe/invalid command to be rejected by allowedCommands: {command!r}"
    )


def test_workflow_mounts_cve_patcher_scripts_read_only() -> None:
    """Renovate workflow mounts scripts/cve_patcher read-only via ';'-delimited docker-volumes."""
    workflow = safe_load(stream=CVE_PATCHER_WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["patch"]["steps"]
    renovate_steps = [
        step
        for step in steps
        if isinstance(step, dict) and str(step.get("uses", "")).startswith("renovatebot/github-action@")
    ]
    assert len(renovate_steps) == 1, f"Expected 1 Renovate step in workflow, got {renovate_steps!r}"

    docker_volumes = renovate_steps[0]["with"]["docker-volumes"]
    volumes = docker_volumes.split(";")
    assert "${{ runner.temp }}/osv-offline:/osv-offline:ro" in volumes, (
        f"Missing osv-offline mount in docker-volumes: {docker_volumes!r}"
    )
    assert "${{ github.workspace }}/scripts/cve_patcher:/cve-patcher:ro" in volumes, (
        f"Missing scripts/cve_patcher read-only mount in docker-volumes: {docker_volumes!r}"
    )
