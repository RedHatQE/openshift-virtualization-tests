#!/usr/bin/env -S uv run python


"""
Pytest Marker Analyzer

Analyzes PR changes to determine if tests with specific markers should run
based on static dependency analysis.

For full documentation, see README.md in this directory.

Quick usage:
    uv run python scripts/test_analyzer/pytest_marker_analyzer.py --help

Co-authored-by: Claude <noreply@anthropic.com>
"""

from __future__ import annotations

import argparse
import ast
import base64
import builtins
import copy
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tokenize
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from pyhelper_utils.shell import run_command
from simple_logger.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from typing import Literal

    ScopeGraphNode = tuple[Literal["local"], int, str] | tuple[Literal["fixture"], str]

# Configure logging
logger = get_logger(name=__name__, level=logging.INFO)

# Constants
GITHUB_API_MAX_PER_PAGE = 100
GITHUB_API_TIMEOUT_SECONDS = 30
MAX_RESPONSE_SIZE = 10 * 1024 * 1024  # 10MB
PYTEST_COLLECTION_TIMEOUT_SECONDS = 300  # 5 minutes instead of 60
MAX_TRANSITIVE_IMPORT_DEPTH = 2
MAX_CONFTEST_SEARCH_ITERATIONS = 100
REPORT_TIMEOUT_SECONDS = 10
MAX_FILES_PER_PR = 10000
_BUILTIN_NAMES = frozenset(dir(builtins))
_PYTEST_BUILTIN_FIXTURES = frozenset({
    "self",
    "request",
    "tmp_path",
    "tmp_path_factory",
    "tmpdir",
    "tmpdir_factory",
    "monkeypatch",
    "caplog",
    "capsys",
    "capfd",
    "capsysbinary",
    "capfdbinary",
    "capteesys",
    "pytestconfig",
    "cache",
    "recwarn",
    "record_property",
    "record_testsuite_property",
    "record_xml_attribute",
    "doctest_namespace",
    "pytester",
    "testdir",
    "subtests",
    "worker_id",
})

# Parallelization settings
MAX_WORKERS = min(32, (os.cpu_count() or 1) + 4)


class AnalyzerGitError(RuntimeError):
    """Raised when a git operation needed for change detection fails.

    Signals that the analyzer cannot determine the PR change set. Callers must
    fail loudly (non-zero exit) instead of reporting "no changes", which would
    silently skip every test.
    """


def validate_repo_name(repo: str) -> None:
    """Validate GitHub repo name format strictly.

    Args:
        repo: Repository in owner/repo format

    Raises:
        ValueError: If repo format is invalid or contains dangerous characters
    """
    if "/" not in repo or repo.count("/") != 1:
        raise ValueError(f"Invalid repo format: {repo}. Expected 'owner/repo'")

    # Check for valid characters only (alphanumeric, dash, underscore, dot)
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*/[a-zA-Z0-9][a-zA-Z0-9._-]*$", repo):
        raise ValueError(f"Invalid repo format: {repo}. Contains invalid characters")

    # Reject shell metacharacters that could enable command injection
    dangerous_chars = ["`", "$", "|", "&", ";", "\n", "\r", "\\", '"', "'", "<", ">", "(", ")"]
    if any(char in repo for char in dangerous_chars):
        raise ValueError(f"Invalid characters in repo name: {repo}")


def cleanup_temp_dir(temp_dir: str | None) -> None:
    """Clean up temporary directory if it exists."""
    if temp_dir:
        try:
            shutil.rmtree(path=temp_dir)
            logger.info(msg="Cleaned up temporary directory", extra={"temp_dir": temp_dir})
        except OSError as e:
            logger.warning(msg="Failed to clean up temporary directory", extra={"temp_dir": temp_dir, "error": str(e)})


def _handle_github_api_error(e: urllib.error.HTTPError, context: str = "") -> None:
    """Handle common GitHub API errors with appropriate messages."""
    error_body = ""
    try:
        error_body = e.read().decode()
    except (OSError, UnicodeDecodeError):  # fmt: skip
        logger.info(msg="Failed to read GitHub API error body")

    if e.code == 401:
        raise RuntimeError(
            "GitHub API authentication failed. Please provide a valid token via "
            "--github-token or GITHUB_TOKEN environment variable"
        ) from e
    elif e.code == 403:
        if "rate limit" in error_body.lower():
            raise RuntimeError(
                "GitHub API rate limit exceeded. Please provide authentication token via "
                "--github-token or GITHUB_TOKEN environment variable to increase rate limits"
            ) from e
        raise RuntimeError(f"GitHub API forbidden (403): {error_body}") from e
    elif e.code == 404:
        raise RuntimeError(f"{context} not found (404): {error_body}") from e
    else:
        raise RuntimeError(f"GitHub API error: {e.code} {e.reason}\n{error_body}") from e


def get_pr_info(repo: str, pr_number: int, token: str | None = None) -> dict[str, Any]:
    """Get PR information including base branch.

    Args:
        repo: Repository in owner/repo format
        pr_number: PR number
        token: Optional GitHub token for authentication

    Returns:
        Dictionary with PR info including 'base_ref' field

    Raises:
        ValueError: If repo format is invalid or PR number is invalid
        RuntimeError: If GitHub API request fails
    """
    validate_repo_name(repo=repo)

    if pr_number <= 0:
        raise ValueError(f"Invalid PR number: {pr_number}. Must be positive integer")

    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}"

    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "pytest-marker-analyzer",
    }
    if token:
        headers["Authorization"] = f"token {token}"

    request = urllib.request.Request(url, headers=headers)

    try:
        logger.info(msg="Fetching PR info")
        with urllib.request.urlopen(request, timeout=GITHUB_API_TIMEOUT_SECONDS) as response:
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > MAX_RESPONSE_SIZE:
                raise RuntimeError(f"Response too large: {content_length} bytes (max: {MAX_RESPONSE_SIZE})")

            data = json.loads(response.read().decode())
            return {
                "base_ref": data["base"]["ref"],
                "base_sha": data["base"].get("sha"),
                "head_ref": data["head"]["ref"],
                "head_sha": data["head"].get("sha"),
                "number": data["number"],
            }

    except urllib.error.HTTPError as e:
        _handle_github_api_error(e=e, context=f"PR {repo}#{pr_number}")

    except urllib.error.URLError as e:
        raise RuntimeError(f"Failed to connect to GitHub API: {e}") from e
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Failed to parse GitHub API response: {e}") from e


def get_pr_changed_files(repo: str, pr_number: int, token: str | None = None) -> list[str]:
    """Get list of changed files from a GitHub PR (handles pagination).

    Args:
        repo: Repository in owner/repo format
        pr_number: PR number
        token: Optional GitHub token for authentication

    Returns:
        List of file paths changed in the PR

    Raises:
        ValueError: If repo format is invalid or PR number is invalid
        RuntimeError: If GitHub API request fails
    """
    # Validate inputs
    validate_repo_name(repo=repo)

    # Validate PR number
    if pr_number <= 0:
        raise ValueError(f"Invalid PR number: {pr_number}. Must be positive integer")

    files = []
    page = 1
    per_page = GITHUB_API_MAX_PER_PAGE

    while True:
        url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/files?per_page={per_page}&page={page}"

        headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "pytest-marker-analyzer",
        }
        if token:
            headers["Authorization"] = f"token {token}"

        request = urllib.request.Request(url, headers=headers)

        try:
            logger.info(msg="Fetching PR files page", extra={"page": page})
            with urllib.request.urlopen(request, timeout=GITHUB_API_TIMEOUT_SECONDS) as response:
                # Check response size to prevent memory exhaustion
                content_length = response.headers.get("Content-Length")
                if content_length and int(content_length) > MAX_RESPONSE_SIZE:
                    raise RuntimeError(f"Response too large: {content_length} bytes (max: {MAX_RESPONSE_SIZE})")

                data = json.loads(response.read().decode())
                page_files = [file["filename"] for file in data]
                files.extend(page_files)

                if len(files) >= MAX_FILES_PER_PR:
                    logger.warning(msg="PR has many files, truncating for safety", extra={"file_count": len(files)})
                    break

                logger.info(msg="Fetched PR files page", extra={"page": page, "file_count": len(page_files)})

                # Check if we've fetched all pages
                if len(page_files) < per_page:
                    break

                page += 1

        except urllib.error.HTTPError as e:
            _handle_github_api_error(e=e, context=f"PR {repo}#{pr_number} files")

        except urllib.error.URLError as e:
            raise RuntimeError(f"Failed to connect to GitHub API: {e}") from e
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Failed to parse GitHub API response: {e}") from e

    logger.info(msg="Fetched changed files from PR", extra={"file_count": len(files), "pr_number": pr_number})
    return files


def _extract_ref_from_contents_url(contents_url: str | None) -> str | None:
    """Extract the ``ref`` query parameter from a GitHub PR file ``contents_url``.

    Args:
        contents_url: Optional ``contents_url`` field from the GitHub PR files API.

    Returns:
        The commit SHA or ref from the ``ref`` query parameter, or ``None`` when
        absent.
    """
    if not contents_url:
        return None
    parsed = urllib.parse.urlparse(url=contents_url)
    ref_values = urllib.parse.parse_qs(qs=parsed.query).get("ref")
    return ref_values[0] if ref_values else None


def get_pr_file_diff(
    repo: str,
    pr_number: int,
    file_path: str,
    token: str | None = None,
    expected_head_sha: str | None = None,
) -> str | None:
    """Get the diff content for a specific file in a PR from GitHub API.

    Args:
        repo: Repository in owner/repo format.
        pr_number: PR number.
        file_path: Path to the file to get diff for.
        token: Optional GitHub token.
        expected_head_sha: Optional PR head SHA that the file patch's
            ``contents_url`` ``ref`` query parameter must match when present
            (exempting ``status == "removed"`` entries, whose ``contents_url``
            points to the base SHA).

    Returns:
        The unified diff content as a string (patch field from GitHub API),
        ``""`` when the patch is absent or unavailable, or ``None`` when the
        patch's ``contents_url`` ``ref`` does not match ``expected_head_sha``.
    """
    validate_repo_name(repo=repo)
    if pr_number <= 0:
        raise ValueError(f"Invalid PR number: {pr_number}. Must be positive integer")

    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/files"
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "pytest-marker-analyzer",
    }
    if token:
        headers["Authorization"] = f"token {token}"

    # Note: This function fetches all files but only returns diff for requested file.
    # For better efficiency with many files, could implement caching at caller level.
    page = 1
    per_page = GITHUB_API_MAX_PER_PAGE

    while True:
        paginated_url = f"{url}?per_page={per_page}&page={page}"
        request = urllib.request.Request(paginated_url, headers=headers)

        try:
            with urllib.request.urlopen(request, timeout=GITHUB_API_TIMEOUT_SECONDS) as response:
                content_length = response.headers.get("Content-Length")
                if content_length and int(content_length) > MAX_RESPONSE_SIZE:
                    raise RuntimeError(f"Response too large: {content_length} bytes")

                files = json.loads(response.read().decode())

                for file in files:
                    if file["filename"] == file_path:
                        # Removed files do not exist at PR head, so GitHub's API
                        # sets their contents_url ref to the base SHA.
                        if expected_head_sha is not None and file.get("status") != "removed":
                            patch_ref = _extract_ref_from_contents_url(contents_url=file.get("contents_url"))
                            if patch_ref is not None and patch_ref != expected_head_sha:
                                logger.warning(
                                    msg="PR file patch ref does not match expected head SHA",
                                    extra={
                                        "file_path": file_path,
                                        "expected_head_sha": expected_head_sha,
                                        "patch_ref": patch_ref,
                                    },
                                )
                                return None
                        # GitHub provides patch content in the 'patch' field
                        return file.get("patch", "")

                # Check if we've fetched all pages
                if len(files) < per_page:
                    break

                page += 1

        except urllib.error.HTTPError as e:
            logger.warning(msg="Failed to get PR diff for file", extra={"file_path": file_path, "http_code": e.code})
            return ""
        except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:  # fmt: skip
            logger.warning(msg="Failed to get PR diff for file", extra={"file_path": file_path, "error": str(e)})
            return ""

    return ""


def _prefetch_pr_diffs(
    repo: str,
    pr_number: int,
    token: str | None = None,
    expected_head_sha: str | None = None,
    previous_filenames_out: dict[str, str] | None = None,
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    """Pre-fetch all file diffs and statuses from a PR in a single paginated API call.

    Avoids N separate API calls when analyzing N changed files by fetching
    all file patches and their statuses in one pass.

    Args:
        repo: Repository in owner/repo format.
        pr_number: PR number.
        token: Optional GitHub token for authentication.
        expected_head_sha: Optional PR head SHA that every non-removed file's
            ``contents_url`` ``ref`` query parameter must match when present
            (exempting ``status == "removed"`` entries, whose ``contents_url``
            points to the base SHA).
        previous_filenames_out: Optional dictionary populated in place with
            ``{filename: previous_filename}`` entries for files with
            ``status == "renamed"``.  Cleared when ``(None, None)`` is returned
            on a ``contents_url`` ref mismatch or pagination/API error.

    Returns:
        Tuple of ``(diffs, statuses)`` where ``diffs`` maps file path to unified
        diff content (patch field) and ``statuses`` maps file path to the GitHub
        file status string (``"added"``, ``"modified"``, ``"removed"``,
        ``"renamed"``), or ``(None, None)`` when a file entry's ``contents_url``
        ref does not match ``expected_head_sha`` or when fetching any page fails.
    """
    validate_repo_name(repo=repo)
    if pr_number <= 0:
        raise ValueError(f"Invalid PR number: {pr_number}. Must be positive integer")

    diffs: dict[str, str] = {}
    statuses: dict[str, str] = {}
    page = 1
    per_page = GITHUB_API_MAX_PER_PAGE

    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "pytest-marker-analyzer",
    }
    if token:
        headers["Authorization"] = f"token {token}"

    while True:
        url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/files?per_page={per_page}&page={page}"
        request = urllib.request.Request(url, headers=headers)

        try:
            with urllib.request.urlopen(request, timeout=GITHUB_API_TIMEOUT_SECONDS) as response:
                content_length = response.headers.get("Content-Length")
                if content_length and int(content_length) > MAX_RESPONSE_SIZE:
                    raise RuntimeError(f"Response too large: {content_length} bytes")

                files = json.loads(response.read().decode())
                for file_data in files:
                    filename = file_data["filename"]
                    # Removed files do not exist at PR head, so GitHub's API
                    # sets their contents_url ref to the base SHA.
                    if expected_head_sha is not None and file_data.get("status") != "removed":
                        patch_ref = _extract_ref_from_contents_url(contents_url=file_data.get("contents_url"))
                        if patch_ref is not None and patch_ref != expected_head_sha:
                            logger.warning(
                                msg="PR file patch ref does not match expected head SHA during prefetch",
                                extra={
                                    "pr_number": pr_number,
                                    "file_path": filename,
                                    "expected_head_sha": expected_head_sha,
                                    "patch_ref": patch_ref,
                                },
                            )
                            if previous_filenames_out is not None:
                                previous_filenames_out.clear()
                            return None, None
                    patch = file_data.get("patch", "")
                    if patch:
                        diffs[filename] = patch
                    status = file_data.get("status", "modified")
                    statuses[filename] = status
                    if previous_filenames_out is not None and status == "renamed":
                        previous_filename = file_data.get("previous_filename")
                        if isinstance(previous_filename, str) and previous_filename:
                            previous_filenames_out[filename] = previous_filename

                if len(files) < per_page:
                    break
                page += 1

        except urllib.error.HTTPError as exc:
            logger.warning(
                msg="Failed to prefetch PR diffs",
                extra={"pr_number": pr_number, "page": page, "http_code": exc.code},
            )
            if previous_filenames_out is not None:
                previous_filenames_out.clear()
            return None, None
        except (urllib.error.URLError, json.JSONDecodeError, OSError, RuntimeError) as exc:
            logger.warning(
                msg="Failed to prefetch PR diffs",
                extra={"pr_number": pr_number, "page": page, "error": str(exc)},
            )
            if previous_filenames_out is not None:
                previous_filenames_out.clear()
            return None, None

    logger.info(msg="Pre-fetched PR file diffs", extra={"file_count": len(diffs)})
    return diffs, statuses


def checkout_pr(repo: str, pr_number: int, workdir: Path, token: str | None = None) -> bool:
    """Clone repository and checkout PR head.

    Args:
        repo: Repository in owner/repo format
        pr_number: PR number
        workdir: Directory to clone into
        token: Optional GitHub token for authentication

    Returns:
        True if checkout successful

    Raises:
        RuntimeError: If git operations fail
    """
    validate_repo_name(repo=repo)
    logger.info(msg="Checking out PR from repository", extra={"pr_number": pr_number, "repo": repo})

    # Construct clone URL with authentication
    env = os.environ.copy()
    if token:
        # Embed token in URL for authentication
        clone_url = f"https://x-access-token:{token}@github.com/{repo}.git"
        env["GIT_TERMINAL_PROMPT"] = "0"
    else:
        clone_url = f"https://github.com/{repo}.git"

    try:
        # Clone repository with depth=1 for speed
        logger.info(msg="Cloning repository", extra={"repo": repo, "workdir": str(workdir)})
        subprocess.run(
            ["git", "clone", "--depth=1", clone_url, str(workdir)],
            capture_output=True,
            text=True,
            check=True,
            timeout=300,  # 5 minute timeout
            env=env,
        )

        # Fetch PR head
        logger.info(msg="Fetching PR head", extra={"pr_number": pr_number})
        subprocess.run(
            ["git", "-C", str(workdir), "fetch", "origin", f"pull/{pr_number}/head:pr-{pr_number}"],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
            env=env,
        )

        # Checkout PR branch
        logger.info(msg="Checking out PR branch...")
        subprocess.run(
            ["git", "-C", str(workdir), "checkout", f"pr-{pr_number}"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
            env=env,
        )

        logger.info(msg="Checkout successful")
        return True

    except subprocess.CalledProcessError as e:
        stderr = e.stderr if hasattr(e, "stderr") else ""
        # Sanitize any token from error message
        stderr = re.sub(r"://[^@]*@", "://<redacted>@", stderr)
        raise RuntimeError(f"Git operation failed: {e}\n{stderr}") from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"Git operation timed out: {e}") from e


def extract_marker_names(marker_expression: str) -> set[str]:
    """Extract marker names from a pytest marker expression.

    Args:
        marker_expression: Pytest marker expression (e.g., "smoke and not slow")

    Returns:
        Set of marker names found in the expression

    Examples:
        >>> extract_marker_names("smoke")
        {'smoke'}
        >>> extract_marker_names("smoke and sanity")
        {'smoke', 'sanity'}
        >>> extract_marker_names("smoke and not slow")
        {'smoke', 'slow'}
        >>> extract_marker_names("(smoke or sanity) and not slow")
        {'smoke', 'sanity', 'slow'}
    """
    # Remove parentheses and split by operators
    # Extract word tokens that could be markers (exclude: and, or, not)
    tokens = re.findall(pattern=r"\b\w+\b", string=marker_expression)
    # Filter out boolean operators
    operators = {"and", "or", "not"}
    return {token for token in tokens if token not in operators}


def is_marker(decorator: ast.AST, marker_names: set[str]) -> bool:
    """Check if decorator is pytest.mark.<marker> for any of the specified marker names.

    Args:
        decorator: AST node representing a decorator
        marker_names: Set of marker names to check for (extracted from marker expression)

    Returns:
        True if decorator matches any of the specified marker names
    """
    if isinstance(decorator, ast.Attribute):
        if isinstance(decorator.value, ast.Attribute):
            return (
                isinstance(decorator.value.value, ast.Name)
                and decorator.value.value.id == "pytest"
                and decorator.value.attr == "mark"
                and decorator.attr in marker_names
            )
    elif isinstance(decorator, ast.Call):
        return is_marker(decorator=decorator.func, marker_names=marker_names)
    return False


def check_pytestmark_assignment(node: ast.Assign, marker_names: set[str]) -> bool:
    """Check if an assignment is pytestmark with one of the specified markers.

    Handles both single marker and list of markers:
        pytestmark = pytest.mark.smoke
        pytestmark = [pytest.mark.smoke, pytest.mark.gating]

    Args:
        node: AST assignment node
        marker_names: Set of marker names to check for

    Returns:
        True if assignment is pytestmark with any of the specified markers
    """
    # Check if this is a pytestmark assignment
    if not (len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)):
        return False

    if node.targets[0].id != "pytestmark":
        return False

    # Check the value being assigned
    value = node.value

    # Case 1: pytestmark = pytest.mark.smoke
    if is_marker(decorator=value, marker_names=marker_names):
        return True

    # Case 2: pytestmark = [pytest.mark.smoke, pytest.mark.gating, ...]
    if isinstance(value, ast.List):
        for element in value.elts:
            if is_marker(decorator=element, marker_names=marker_names):
                return True

    return False


def check_parametrize_marks(decorator: ast.AST, marker_names: set[str]) -> bool:
    """Check if a parametrize decorator has any pytest.param() with the specified markers.

    Handles pattern: @pytest.mark.parametrize(..., [pytest.param(..., marks=pytest.mark.smoke())])

    Args:
        decorator: AST decorator node (should be parametrize call)
        marker_names: Set of marker names to check for

    Returns:
        True if any pytest.param has the specified marker in its marks
    """
    # Check if this is @pytest.mark.parametrize
    if not isinstance(decorator, ast.Call):
        return False

    func = decorator.func
    if not isinstance(func, ast.Attribute):
        return False

    # Verify it's pytest.mark.parametrize
    if not (
        isinstance(func.value, ast.Attribute)
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "pytest"
        and func.value.attr == "mark"
        and func.attr == "parametrize"
    ):
        return False

    # Check the arguments - typically (param_names, param_values)
    # param_values can be a list containing pytest.param() calls
    if len(decorator.args) < 2:
        return False

    param_values = decorator.args[1]

    # param_values should be a list or tuple
    if not isinstance(param_values, (ast.List, ast.Tuple)):
        return False

    # Check each element in the list for pytest.param(..., marks=...)
    for element in param_values.elts:
        if has_marker_in_param(node=element, marker_names=marker_names):
            return True

    return False


def has_marker_in_param(node: ast.AST, marker_names: set[str]) -> bool:
    """Check if a pytest.param() call has the specified marker in its marks argument.

    Args:
        node: AST node (should be pytest.param() call)
        marker_names: Set of marker names to check for

    Returns:
        True if pytest.param has the marker in marks
    """
    # Check if this is a pytest.param() call
    if not isinstance(node, ast.Call):
        return False

    func = node.func
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "pytest"
        and func.attr == "param"
    ):
        return False

    # Look for marks keyword argument
    for keyword in node.keywords:
        if keyword.arg is not None and keyword.arg == "marks":
            # marks can be a single marker or a tuple of markers
            marks_value = keyword.value

            # Case 1: marks=pytest.mark.smoke()
            if is_marker(decorator=marks_value, marker_names=marker_names):
                return True

            # Case 2: marks=(pytest.mark.polarion(...), pytest.mark.smoke())
            if isinstance(marks_value, ast.Tuple):
                for mark in marks_value.elts:
                    if is_marker(decorator=mark, marker_names=marker_names):
                        return True

    return False


def extract_usefixtures_from_decorator(decorator: ast.AST) -> set[str]:
    """Extract fixture names from @pytest.mark.usefixtures decorator."""
    fixtures = set()

    # Check for @pytest.mark.usefixtures("fixture_name") pattern
    if isinstance(decorator, ast.Call):
        func = decorator.func
        if isinstance(func, ast.Attribute):
            if (
                isinstance(func.value, ast.Attribute)
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == "pytest"
                and func.value.attr == "mark"
                and func.attr == "usefixtures"
            ):
                # Extract fixture names from arguments
                for arg in decorator.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        fixtures.add(arg.value)

    return fixtures


@dataclass
class MarkedTest:
    """Represents a test with specified markers and its dependencies.

    Attributes:
        file_path: Absolute path to the test file.
        test_name: Name of the test function/method.
        node_id: Pytest node id for the test.
        dependencies: Set of resolved file paths that this test depends on via
            Python imports or in-scope ``conftest.py`` files.
        test_file_dependencies: Set of resolved file paths reachable via
            Python imports originating from ``file_path`` itself (kept
            separate from conftest/plugin transitive closures so conftest
            narrowing cannot clear the test's own transitive imports).
        transitive_test_file_dependencies: Set of resolved file paths
            discovered as imports of modules imported by ``file_path``
            (depth >= 2 from ``file_path``, including paths also directly
            imported by ``file_path`` when an intermediate module imports them).
        conftest_dependencies: Frozenset of resolved file paths reachable via
            in-scope ``conftest.py`` files and their static ``pytest_plugins``
            transitive closures (kept separate from ``test_file_dependencies``
            so conftest pathway checks only run when a conftest/plugin actually
            reaches the changed file).
        plugin_dependencies: Set of resolved in-repo ``pytest_plugins`` module
            file paths loaded by in-scope ``conftest.py`` files (kept separate
            from Python-import ``dependencies`` so plugin fixture loading is
            not conflated with direct/transitive Python imports).
        fixtures: Set of fixture names used by this test.
        symbol_imports: Mapping of resolved dependency file path to the set of
            symbol names imported from that file. Files present in
            ``dependencies`` but absent from ``symbol_imports`` are treated as
            opaque (file-level fallback).
        direct_opaque_imports: Set of resolved file paths imported opaquely by
            this test file itself (bare ``import``, ``from mod import *``, or
            submodule imports such as ``from pkg import submod`` which also
            mark ``pkg/__init__.py`` opaque). Kept separate from conftest
            imports so a conftest-only check cannot clear the test's own
            direct opaque import.
        direct_star_imports: Set of resolved file paths imported via
            ``from mod import *`` in this test file itself (additive-only edits
            in these modules can shadow existing test globals).
        direct_package_submodule_imports: Mapping of resolved package
            ``__init__.py`` paths to the set of submodule names imported via
            ``from pkg import submod`` in this test file itself (adding a
            matching symbol in ``pkg/__init__.py`` shadows the submodule).
        transitive_star_imports: Set of resolved file paths imported via
            ``from mod import *`` in intermediate modules reachable from this
            test file's own Python imports.
        transitive_package_submodule_imports: Mapping of resolved package
            ``__init__.py`` paths to submodule names imported via
            ``from pkg import submod`` in intermediate modules reachable from
            this test file's own Python imports.
        has_relative_imports: Whether the test file itself contains any
            runtime relative import (``ast.ImportFrom`` with ``level > 0``),
            or ``None`` if the test file failed to read/parse during analysis.
    """

    file_path: Path
    test_name: str
    node_id: str
    dependencies: set[Path] = field(default_factory=set)
    test_file_dependencies: set[Path] = field(default_factory=set)
    transitive_test_file_dependencies: set[Path] = field(default_factory=set)
    conftest_dependencies: frozenset[Path] = field(default_factory=frozenset)
    plugin_dependencies: set[Path] = field(default_factory=set)
    fixtures: set[str] = field(default_factory=set)
    symbol_imports: dict[Path, set[str]] = field(default_factory=dict)
    direct_opaque_imports: set[Path] = field(default_factory=set)
    direct_star_imports: set[Path] = field(default_factory=set)
    direct_package_submodule_imports: dict[Path, set[str]] = field(default_factory=dict)
    transitive_star_imports: set[Path] = field(default_factory=set)
    transitive_package_submodule_imports: dict[Path, set[str]] = field(default_factory=dict)
    has_relative_imports: bool | None = False


@dataclass
class AnalysisResult:
    """Results of marked test analysis."""

    should_run_tests: bool
    reason: str
    marker_expression: str
    affected_tests: list[dict[str, Any]]
    changed_files: list[str]
    total_tests: int


@dataclass
class Fixture:
    """Represents a fixture with its dependencies."""

    name: str
    file_path: Path | None
    fixture_deps: set[str] = field(default_factory=set)  # Other fixtures it uses
    function_calls: set[str] = field(default_factory=set)  # Functions called or symbols/attributes referenced
    is_autouse: bool = False


@dataclass
class SymbolClassification:
    """Classification of symbols in a changed file.

    Separates symbols into those that were modified (existing symbols that
    changed) and those that are entirely new additions.  New symbols cannot
    break existing tests, so they can be safely excluded from impact analysis.
    """

    modified_symbols: set[str]
    new_symbols: set[str]
    modified_members: dict[str, set[str]] = field(default_factory=dict)
    """class_name -> set of modified member names (after transitive expansion).
    Absent class = no member-level info, fall back to class-level."""
    has_unattributed_changes: bool = False
    """True when some changed lines could not be mapped to any named symbol.

    This covers import reorderings, comments between functions, and other
    module-level code that is not a function, class, or variable assignment.
    When set, callers that already have symbol-level import data can still
    use the ``modified_symbols`` set for narrowing instead of falling back
    to file-level dependency tracking.
    """
    has_runtime_docstring_change: bool = False
    """True when a runtime-observable leading docstring (module, class, or function) changed.

    Indicates that the module or a dependent module may read docstrings at
    runtime and a leading docstring (module, class, or function) changed, so
    callers must fall back to file-level impact tracking even when no named
    symbol changed.
    """
    static_defined_symbols: frozenset[str] | None = None
    """Unconditional static top-level bound names in the changed module.

    Populated when module-level ``__getattr__`` is in ``modified_symbols`` so
    callers accessing attributes outside this set are treated as affected by
    PEP 562 dynamic attribute resolution, while unaffected static bindings
    remain narrowable.  ``None`` when ``__getattr__`` is not modified or when
    the changed module's static bindings are unavailable (failing closed on
    all accessed attributes if ``__getattr__`` is in ``modified_symbols``).
    """


def _iter_function_header_nodes(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """Return AST nodes evaluated in the enclosing scope for a function definition.

    Includes decorators, positional/keyword defaults, parameter annotations
    (including ``*vararg`` and ``**kwarg``), return annotation, and PEP 695
    type parameters.

    Args:
        node: Function or async function definition AST node.

    Returns:
        List of header AST nodes evaluated in the enclosing scope.
    """
    header_nodes: list[ast.AST] = [
        *node.decorator_list,
        *node.args.defaults,
        *[kw_default for kw_default in node.args.kw_defaults if kw_default is not None],
        *[
            param.annotation
            for param in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            if param.annotation is not None
        ],
    ]
    if node.args.vararg is not None and node.args.vararg.annotation is not None:
        header_nodes.append(node.args.vararg.annotation)
    if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
        header_nodes.append(node.args.kwarg.annotation)
    if node.returns is not None:
        header_nodes.append(node.returns)
    header_nodes.extend(node.type_params)
    return header_nodes


def _static_top_level_defined_names(module: ast.Module) -> frozenset[str]:
    """Return names unconditionally bound at top level of ``module`` and not deleted.

    Excludes conditional bindings inside control-flow blocks, bare annotations
    without values, names deleted via ``del`` outside nested scopes, names
    removed via module-namespace dict mutations (``globals()``, module-level
    0-arg ``vars()``/``locals()``, ``vars(sys.modules[...])``,
    ``sys.modules[...].__dict__``, or ``delattr(sys.modules[...], ...)``),
    and names declared ``global`` anywhere in ``module`` (which could be
    deleted or mutated dynamically at runtime).  Fails closed (returns an
    empty frozenset) on ``exec(...)``, qualified ``builtins`` namespace/delete
    calls, non-literal or bulk namespace removals, or module-object/namespace
    escapes into arbitrary calls.

    Args:
        module: Parsed module AST.

    Returns:
        Frozenset of static top-level bound names that cannot trigger module
        ``__getattr__``.
    """
    defined: set[str] = set()
    unsafe_deleted: set[str] = set()
    invalidate_all = False

    sys_aliases: set[str] = {"sys"}
    sys_modules_aliases: set[str] = set()
    builtins_aliases: set[str] = {"builtins", "__builtins__"}
    aliased_builtin_funcs: set[str] = set()
    for walked_node in ast.walk(node=module):
        if isinstance(walked_node, ast.Import):
            for alias in walked_node.names:
                root_module = alias.name.split(".")[0]
                bound_name = alias.asname or root_module
                if root_module == "sys":
                    sys_aliases.add(bound_name)
                elif root_module == "builtins":
                    builtins_aliases.add(bound_name)
        elif isinstance(walked_node, ast.ImportFrom):
            if walked_node.level == 0 and walked_node.module == "sys":
                for alias in walked_node.names:
                    if alias.name == "modules":
                        sys_modules_aliases.add(alias.asname or alias.name)
            elif walked_node.level == 0 and walked_node.module == "builtins":
                for alias in walked_node.names:
                    if alias.name in {"exec", "delattr", "globals", "vars", "locals"}:
                        bound_name = alias.asname or alias.name
                        if alias.name == "exec" or alias.asname is not None:
                            aliased_builtin_funcs.add(bound_name)
            for alias in walked_node.names:
                if alias.name == "sys":
                    sys_aliases.add(alias.asname or alias.name)
                elif alias.name == "builtins":
                    builtins_aliases.add(alias.asname or alias.name)

    def is_sys_expr(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in sys_aliases
        return isinstance(expr, ast.Attribute) and expr.attr == "sys"

    def is_sys_modules_expr(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in sys_modules_aliases
        return isinstance(expr, ast.Attribute) and expr.attr == "modules" and is_sys_expr(expr=expr.value)

    def is_builtins_expr(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in builtins_aliases
        return isinstance(expr, ast.Attribute) and expr.attr in {"builtins", "__builtins__"}

    module_obj_aliases: set[str] = set()
    namespace_dict_aliases: set[str] = set()

    def is_current_module_object(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name) and expr.id in module_obj_aliases:
            return True
        if isinstance(expr, ast.Subscript) and is_sys_modules_expr(expr=expr.value):
            return True
        return bool(
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "get"
            and is_sys_modules_expr(expr=expr.func.value)
            and expr.args
        )

    def is_module_namespace_dict(expr: ast.expr, *, in_nested_scope: bool) -> bool:
        if isinstance(expr, ast.Name) and expr.id in namespace_dict_aliases:
            return True
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            if expr.func.id == "globals" and not expr.args and not expr.keywords:
                return True
            if expr.func.id in {"vars", "locals"} and not expr.args and not expr.keywords and not in_nested_scope:
                return True
            if (
                expr.func.id == "vars"
                and len(expr.args) == 1
                and not expr.keywords
                and is_current_module_object(expr=expr.args[0])
            ):
                return True
        if isinstance(expr, ast.Attribute) and expr.attr == "__dict__":
            return is_current_module_object(expr=expr.value)
        return False

    def record_aliases(target_names: set[str], value_expr: ast.expr, *, in_nested_scope: bool) -> None:
        if is_sys_expr(expr=value_expr):
            sys_aliases.update(target_names)
        if is_sys_modules_expr(expr=value_expr):
            sys_modules_aliases.update(target_names)
        if is_builtins_expr(expr=value_expr):
            builtins_aliases.update(target_names)
        if is_current_module_object(expr=value_expr):
            module_obj_aliases.update(target_names)
        if is_module_namespace_dict(expr=value_expr, in_nested_scope=in_nested_scope):
            namespace_dict_aliases.update(target_names)
        if isinstance(value_expr, ast.Name) and value_expr.id in {
            "exec",
            "delattr",
            "globals",
            "vars",
            "locals",
            *aliased_builtin_funcs,
        }:
            aliased_builtin_funcs.update(target_names)

    def collect_aliases(node: ast.AST, *, in_nested_scope: bool) -> None:
        if isinstance(node, ast.Assign):
            assigned_names: set[str] = set()
            for target in node.targets:
                assigned_names.update(_binding_target_names(target=target))
            record_aliases(target_names=assigned_names, value_expr=node.value, in_nested_scope=in_nested_scope)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            record_aliases(
                target_names=_binding_target_names(target=node.target),
                value_expr=node.value,
                in_nested_scope=in_nested_scope,
            )
        elif isinstance(node, ast.NamedExpr):
            record_aliases(
                target_names={node.target.id},
                value_expr=node.value,
                in_nested_scope=in_nested_scope,
            )

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for header_node in _iter_function_header_nodes(node=node):
                collect_aliases(node=header_node, in_nested_scope=in_nested_scope)
            for stmt_node in node.body:
                collect_aliases(node=stmt_node, in_nested_scope=True)
            return
        if isinstance(node, ast.ClassDef):
            class_header_nodes: list[ast.AST] = [
                *node.decorator_list,
                *node.bases,
                *node.keywords,
                *node.type_params,
            ]
            for header_node in class_header_nodes:
                collect_aliases(node=header_node, in_nested_scope=in_nested_scope)
            for stmt_node in node.body:
                collect_aliases(node=stmt_node, in_nested_scope=True)
            return
        if isinstance(node, ast.Lambda):
            for expr_node in (
                *node.args.defaults,
                *[kw_default for kw_default in node.args.kw_defaults if kw_default is not None],
            ):
                collect_aliases(node=expr_node, in_nested_scope=in_nested_scope)
            collect_aliases(node=node.body, in_nested_scope=True)
            return
        for ast_node in ast.iter_child_nodes(node=node):
            collect_aliases(node=ast_node, in_nested_scope=in_nested_scope)

    prev_alias_count = -1
    while (
        len(sys_aliases)
        + len(sys_modules_aliases)
        + len(builtins_aliases)
        + len(aliased_builtin_funcs)
        + len(module_obj_aliases)
        + len(namespace_dict_aliases)
        != prev_alias_count
    ):
        prev_alias_count = (
            len(sys_aliases)
            + len(sys_modules_aliases)
            + len(builtins_aliases)
            + len(aliased_builtin_funcs)
            + len(module_obj_aliases)
            + len(namespace_dict_aliases)
        )
        for top_stmt in module.body:
            collect_aliases(node=top_stmt, in_nested_scope=False)

    def inspect_delete_target(target: ast.AST, *, in_nested_scope: bool) -> None:
        nonlocal invalidate_all
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                inspect_delete_target(target=element, in_nested_scope=in_nested_scope)
            return
        if isinstance(target, ast.Subscript) and is_module_namespace_dict(
            expr=target.value,
            in_nested_scope=in_nested_scope,
        ):
            if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                unsafe_deleted.add(target.slice.value)
            else:
                invalidate_all = True
            return
        if isinstance(target, ast.Attribute) and is_current_module_object(expr=target.value):
            unsafe_deleted.add(target.attr)
            return
        if not in_nested_scope:
            unsafe_deleted.update(_binding_target_names(target=target))

    read_only_arg_builtins = {"getattr", "hasattr", "isinstance", "type", "id", "dir"}

    def collect_non_scope_deletes(node: ast.AST, *, in_nested_scope: bool = False) -> None:
        nonlocal invalidate_all
        if invalidate_all:
            return
        if isinstance(node, ast.Global):
            unsafe_deleted.update(node.names)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                inspect_delete_target(target=target, in_nested_scope=in_nested_scope)
        elif isinstance(node, ast.ExceptHandler) and node.name is not None and not in_nested_scope:
            unsafe_deleted.add(node.name)
        elif isinstance(node, ast.Call):
            is_handled_builtin = False
            if isinstance(node.func, ast.Name) and (node.func.id == "exec" or node.func.id in aliased_builtin_funcs):
                invalidate_all = True
                return
            if (
                isinstance(node.func, ast.Attribute)
                and is_builtins_expr(expr=node.func.value)
                and node.func.attr in {"exec", "globals", "delattr", "vars", "locals"}
            ):
                invalidate_all = True
                return
            if isinstance(node.func, ast.Attribute) and is_module_namespace_dict(
                expr=node.func.value,
                in_nested_scope=in_nested_scope,
            ):
                if node.func.attr in {"pop", "__delitem__"}:
                    if (
                        node.args
                        and not isinstance(node.args[0], ast.Starred)
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                        and (node.func.attr == "pop" or not node.keywords)
                    ):
                        unsafe_deleted.add(node.args[0].value)
                    else:
                        invalidate_all = True
                elif node.func.attr in {"clear", "popitem"}:
                    invalidate_all = True
            elif isinstance(node.func, ast.Name) and node.func.id == "delattr":
                is_handled_builtin = True
                if (
                    len(node.args) == 2
                    and not node.keywords
                    and not isinstance(node.args[0], ast.Starred)
                    and is_current_module_object(expr=node.args[0])
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                ):
                    unsafe_deleted.add(node.args[1].value)
                elif (
                    node.args and (isinstance(node.args[0], ast.Starred) or is_current_module_object(expr=node.args[0]))
                ) or any(is_current_module_object(expr=keyword.value) for keyword in node.keywords):
                    invalidate_all = True
            elif isinstance(node.func, ast.Name) and (
                node.func.id in read_only_arg_builtins
                or (node.func.id == "vars" and len(node.args) == 1 and not node.keywords)
            ):
                is_handled_builtin = True

            if not is_handled_builtin:
                call_arg_exprs: list[ast.expr] = [
                    arg.value if isinstance(arg, ast.Starred) else arg for arg in node.args
                ]
                call_arg_exprs.extend(keyword.value for keyword in node.keywords)
                if any(
                    is_current_module_object(expr=arg_expr)
                    or is_module_namespace_dict(expr=arg_expr, in_nested_scope=in_nested_scope)
                    for arg_expr in call_arg_exprs
                ):
                    invalidate_all = True
                    return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for header_node in _iter_function_header_nodes(node=node):
                collect_non_scope_deletes(node=header_node, in_nested_scope=in_nested_scope)
            for stmt_node in node.body:
                collect_non_scope_deletes(node=stmt_node, in_nested_scope=True)
            return
        if isinstance(node, ast.ClassDef):
            class_header_nodes: list[ast.AST] = [
                *node.decorator_list,
                *node.bases,
                *node.keywords,
                *node.type_params,
            ]
            for header_node in class_header_nodes:
                collect_non_scope_deletes(node=header_node, in_nested_scope=in_nested_scope)
            for stmt_node in node.body:
                collect_non_scope_deletes(node=stmt_node, in_nested_scope=True)
            return
        if isinstance(node, ast.Lambda):
            for expr_node in (
                *node.args.defaults,
                *[kw_default for kw_default in node.args.kw_defaults if kw_default is not None],
            ):
                collect_non_scope_deletes(node=expr_node, in_nested_scope=in_nested_scope)
            collect_non_scope_deletes(node=node.body, in_nested_scope=True)
            return
        for ast_node in ast.iter_child_nodes(node=node):
            collect_non_scope_deletes(node=ast_node, in_nested_scope=in_nested_scope)

    for stmt in module.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                defined.update(_binding_target_names(target=target))
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            defined.update(_binding_target_names(target=stmt.target))
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                defined.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom) and not any(alias.name == "*" for alias in stmt.names):
            for alias in stmt.names:
                defined.add(alias.asname or alias.name)
        elif isinstance(stmt, ast.TypeAlias) and isinstance(stmt.name, ast.Name):
            defined.add(stmt.name.id)
        collect_non_scope_deletes(node=stmt, in_nested_scope=False)
        if invalidate_all:
            return frozenset()

    return frozenset(defined - unsafe_deleted)


def _dynamic_getattr_overlapping(
    accessed_symbols: set[str] | frozenset[str],
    classification: SymbolClassification,
) -> set[str]:
    """Return accessed symbols that may resolve dynamically via modified ``__getattr__``.

    Args:
        accessed_symbols: Attribute or symbol names accessed on the changed file.
        classification: Symbol classification for the changed file.

    Returns:
        Empty set when ``"__getattr__"`` is not in
        ``classification.modified_symbols``; otherwise all symbols in
        ``accessed_symbols`` not proven to be unconditional static top-level
        bindings in ``classification.static_defined_symbols`` (or all of
        ``accessed_symbols`` when ``static_defined_symbols`` is ``None``).
    """
    if "__getattr__" not in classification.modified_symbols:
        return set()
    if classification.static_defined_symbols is None:
        return set(accessed_symbols)
    return {sym for sym in accessed_symbols if sym not in classification.static_defined_symbols}


def _overlapping_modified_symbols(
    accessed_symbols: set[str] | frozenset[str],
    classification: SymbolClassification,
) -> set[str]:
    """Return symbols in ``accessed_symbols`` affected by ``classification``.

    Includes direct overlap with ``classification.modified_symbols`` plus any
    accessed attribute not proven to be a static top-level binding when
    module-level ``__getattr__`` is in ``classification.modified_symbols``.

    Args:
        accessed_symbols: Attribute or symbol names accessed on the changed file.
        classification: Symbol classification for the changed file.

    Returns:
        Set of overlapping affected symbol names.
    """
    return set(accessed_symbols & classification.modified_symbols) | _dynamic_getattr_overlapping(
        accessed_symbols=accessed_symbols,
        classification=classification,
    )


@dataclass
class ClassMemberInfo:
    """Tracks class members with line ranges and internal call graph."""

    class_name: str
    members: dict[str, tuple[int, int]]  # member_name -> (start_line, end_line)
    internal_calls: dict[str, set[str]]  # method -> {self.X() callees}
    has_unresolved_staticmethod_forwarding: bool = False


@dataclass
class SymbolMap:
    """Hierarchical mapping of source lines to symbols."""

    top_level: list[tuple[int, int, str]]  # (start, end, name) sorted by start
    class_members: dict[str, ClassMemberInfo]  # class_name -> member info


class SourcesCache(TypedDict, total=False):
    """Fetched base and new versions of one file, filled in lazily."""

    old: str | None
    new: str | None


class ImportVisitor(ast.NodeVisitor):
    """AST visitor to extract import statements from Python files.

    Captures both module-level imports (backward compatible via ``imports``)
    and per-module imported symbol names for symbol-level dependency tracking.

    Attributes:
        imports: Set of module names (backward compatible).
        symbol_imports: Mapping of module name to the specific symbol names
            imported via ``from module import name1, name2`` statements.
        opaque_imports: Modules imported without specific names (bare
            ``import module`` or ``from module import *``), which cannot be
            analyzed at the symbol level and must fall back to file-level
            dependency tracking.
        star_imports: Modules imported via ``from module import *``.
        has_relative_imports: ``True`` if any runtime relative import
            (``node.level > 0``) was encountered.
    """

    def __init__(self) -> None:
        self.imports: set[str] = set()
        self.symbol_imports: dict[str, set[str]] = {}
        self.opaque_imports: set[str] = set()
        self.star_imports: set[str] = set()
        self.has_relative_imports: bool = False

    def visit_Import(self, node: ast.Import) -> None:
        """Visit import statements (import x).

        Bare imports are opaque because we cannot determine which specific
        symbols are used without analyzing every attribute access.
        """
        for alias in node.names:
            self.imports.add(alias.name)
            self.opaque_imports.add(alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Visit from-import statements (from x import y).

        Star imports are treated as opaque since every symbol in the module
        could potentially be used.

        Relative imports (``from . import x`` where ``node.module`` is None,
        or ``from .submodule import func`` where ``node.level > 0``) are
        recorded via ``has_relative_imports`` and otherwise skipped because
        they cannot be resolved to a file path without knowing the importing
        module's package context.
        """
        if node.level > 0:
            self.has_relative_imports = True
            return
        if not node.module:
            return

        self.imports.add(node.module)
        if any(alias.name == "*" for alias in node.names):
            self.opaque_imports.add(node.module)
            self.star_imports.add(node.module)
        else:
            if node.module not in self.symbol_imports:
                self.symbol_imports[node.module] = set()
            for alias in node.names:
                self.symbol_imports[node.module].add(alias.name)
                # Track potential submodule imports:
                # "from pkg import submod" may refer to pkg/submod.py
                self.imports.add(f"{node.module}.{alias.name}")

    def visit_Module(self, node: ast.Module) -> None:
        """Visit module statements, skipping only provably inert top-level ``if TYPE_CHECKING:`` blocks.

        Only top-level ``if TYPE_CHECKING:`` / ``if typing.TYPE_CHECKING:``
        blocks proven inert by ``_safe_type_checking_stmt_indices`` have their
        ``if`` body skipped (their ``else``/``elif`` branches are still
        visited because they execute at runtime).  All other top-level and
        nested ``if TYPE_CHECKING:`` statements are visited in full.
        """
        safe_tc_indices = _safe_type_checking_stmt_indices(body=node.body, allow_orelse=True)
        for index, stmt in enumerate(node.body):
            if index in safe_tc_indices and isinstance(stmt, ast.If):
                for child in stmt.orelse:
                    self.visit(node=child)
                continue
            self.visit(node=stmt)

    def visit_If(self, node: ast.If) -> None:
        """Visit both branches of any ``If`` statement not skipped by ``visit_Module``."""
        self.generic_visit(node=node)

    @staticmethod
    def _is_type_checking_guard(node: ast.If) -> bool:
        """Check whether an ``If`` node guards a ``TYPE_CHECKING`` block."""
        test = node.test
        # ``if TYPE_CHECKING:``
        if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
            return True
        # ``if typing.TYPE_CHECKING:``
        return (
            isinstance(test, ast.Attribute)
            and isinstance(test.value, ast.Name)
            and test.value.id == "typing"
            and test.attr == "TYPE_CHECKING"
        )


class FixtureVisitor(ast.NodeVisitor):
    """AST visitor to extract fixture usage from test functions."""

    def __init__(self, marker_names: set[str]) -> None:
        self.fixtures: set[str] = set()
        self.marker_names = marker_names

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Visit function definitions to extract fixture parameters."""
        # Check for pytest.mark.<marker> decorator
        has_marker = False
        for decorator in node.decorator_list:
            if is_marker(decorator=decorator, marker_names=self.marker_names):
                has_marker = True
            # Extract fixtures from @pytest.mark.usefixtures decorator
            self.fixtures.update(extract_usefixtures_from_decorator(decorator=decorator))

        if has_marker or node.name.startswith("test_"):
            # Extract function parameters (fixtures)
            for arg in node.args.args:
                if arg.arg != "self":
                    self.fixtures.add(arg.arg)

        self.generic_visit(node=node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Visit class definitions to extract fixtures from class-level decorators."""
        # Check for class-level @pytest.mark.usefixtures decorator
        for decorator in node.decorator_list:
            self.fixtures.update(extract_usefixtures_from_decorator(decorator=decorator))

        self.generic_visit(node=node)


class FunctionCallVisitor(ast.NodeVisitor):
    """AST visitor to extract function calls and symbol references."""

    def __init__(self) -> None:
        self.function_calls: set[str] = set()
        self.referenced_symbols: set[str] = set()

    def visit_Call(self, node: ast.Call) -> None:
        """Visit function calls."""
        # Extract function name
        if isinstance(node.func, ast.Name):
            self.function_calls.add(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            # For method calls like obj.method(), we track the method name
            self.function_calls.add(node.func.attr)

        self.generic_visit(node=node)

    def visit_Name(self, node: ast.Name) -> None:
        """Visit loaded name references."""
        if isinstance(node.ctx, ast.Load):
            self.referenced_symbols.add(node.id)
        self.generic_visit(node=node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """Visit attribute accesses."""
        self.referenced_symbols.add(node.attr)
        self.generic_visit(node=node)


class AttributeAccessCollector(ast.NodeVisitor):
    """Collects attribute access names from an AST subtree.

    Sets has_dynamic_access when getattr(), setattr(), or delattr() is detected,
    signaling that member-level narrowing is unsafe.
    """

    def __init__(self) -> None:
        self.accessed_attrs: set[str] = set()
        self.has_dynamic_access: bool = False

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.accessed_attrs.add(node.attr)
        self.generic_visit(node=node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id in ("getattr", "setattr", "delattr"):
            self.has_dynamic_access = True
        self.generic_visit(node=node)


def _collect_function_symbol_references(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Collect function calls and symbol/attribute references in a function.

    Visits decorators, positional and keyword default expressions, and body
    statements.

    Args:
        func_node: Function or async function AST node.

    Returns:
        Set of called function names and referenced symbol/attribute names.
    """
    call_visitor = FunctionCallVisitor()
    for decorator in func_node.decorator_list:
        call_visitor.visit(node=decorator)
    for default_expr in func_node.args.defaults:
        call_visitor.visit(node=default_expr)
    for kw_default in func_node.args.kw_defaults:
        if kw_default is not None:
            call_visitor.visit(node=kw_default)
    for stmt in func_node.body:
        call_visitor.visit(node=stmt)
    return call_visitor.function_calls | call_visitor.referenced_symbols


class FixtureDefinitionVisitor(ast.NodeVisitor):
    """AST visitor to extract fixture definitions and their dependencies."""

    def __init__(self) -> None:
        self.fixtures: dict[str, Fixture] = {}
        self.file_path: Path | None = None

    def _record_fixture_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Record fixture metadata when ``node`` is decorated as a pytest fixture."""
        registered_name, _ = _registered_fixture_name(node=node)
        if registered_name is not None:
            fixture_deps = {
                arg.arg
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
                if arg.arg not in ("self", "request")
            }
            literal_gfv_names, _ = _collect_getfixturevalue_requests(node=node)
            fixture_deps.update(literal_gfv_names)

            # Extract function calls and symbol references across decorators,
            # default argument expressions, and fixture body.
            function_calls = _collect_function_symbol_references(func_node=node)
            is_autouse = any(_is_autouse_fixture_decorator(decorator=decorator) for decorator in node.decorator_list)

            fixture = Fixture(
                name=registered_name,
                file_path=self.file_path,
                fixture_deps=fixture_deps,
                function_calls=function_calls,
                is_autouse=is_autouse,
            )
            self.fixtures[registered_name] = fixture

        self.generic_visit(node=node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Visit function definitions to find fixtures."""
        self._record_fixture_function(node=node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Visit async function definitions to find fixtures."""
        self._record_fixture_function(node=node)


def _process_test_file_for_markers(
    test_file: Path, marker_names: set[str], repo_root: Path
) -> list[tuple[str, str, Path]]:
    """Process a single test file to extract marked tests.

    Args:
        test_file: Path to test file
        marker_names: Set of marker names to look for
        repo_root: Repository root path

    Returns:
        List of tuples (node_id, test_name, file_path)
    """
    results = []
    try:
        source = test_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(test_file))

        # Check for module-level pytestmark assignment
        module_has_marker = False
        for node in tree.body:
            if isinstance(node, ast.Assign) and check_pytestmark_assignment(node=node, marker_names=marker_names):
                module_has_marker = True
                break

        tests = []
        if module_has_marker:
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name.startswith("test_"):
                        tests.append(node.name)
                elif isinstance(node, ast.ClassDef):
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            if item.name.startswith("test_"):
                                tests.append(f"{node.name}::{item.name}")
        else:
            # Check class-level and method-level markers
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name.startswith("test_"):
                        for decorator in node.decorator_list:
                            if is_marker(decorator=decorator, marker_names=marker_names):
                                tests.append(node.name)
                                break
                            elif check_parametrize_marks(decorator=decorator, marker_names=marker_names):
                                tests.append(node.name)
                                break
                elif isinstance(node, ast.ClassDef):
                    class_has_marker = False
                    for decorator in node.decorator_list:
                        if is_marker(decorator=decorator, marker_names=marker_names):
                            class_has_marker = True
                            break
                    if class_has_marker:
                        for item in node.body:
                            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                if item.name.startswith("test_"):
                                    tests.append(f"{node.name}::{item.name}")
                    else:
                        for item in node.body:
                            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                if item.name.startswith("test_"):
                                    for decorator in item.decorator_list:
                                        if is_marker(decorator=decorator, marker_names=marker_names):
                                            tests.append(f"{node.name}::{item.name}")
                                            break
                                        elif check_parametrize_marks(decorator=decorator, marker_names=marker_names):
                                            tests.append(f"{node.name}::{item.name}")
                                            break

        for test_name in tests:
            try:
                rel_path = test_file.relative_to(other=repo_root)
                node_id = f"{rel_path}::{test_name}"
                results.append((node_id, test_name, test_file))
            except ValueError:
                logger.info(msg="File path outside repository root", extra={"file": str(test_file)})

    except (SyntaxError, UnicodeDecodeError, OSError) as e:  # fmt: skip
        logger.info(msg="Skipping file due to parsing error", extra={"file": str(test_file), "error": str(e)})

    return results


def _process_conftest_with_imports(
    conftest: Path, repo_root: Path
) -> tuple[dict[str, Fixture], dict[Path, set[str]], set[Path], bool | None]:
    """Process conftest: extract fixtures + symbol imports + opaque deps in single parse.

    Parses the conftest file once and runs both ``FixtureDefinitionVisitor``
    and ``ImportVisitor`` on the same AST tree.  This provides the caller
    with fixture definitions alongside the conftest's own import metadata,
    enabling symbol-level dependency tracking through conftest files.

    Args:
        conftest: Path to conftest.py file.
        repo_root: Repository root path.

    Returns:
        Tuple of ``(fixtures, symbol_imports, opaque_deps, has_relative_imports)``
        where:
        - fixtures: dict of fixture name to Fixture object
        - symbol_imports: mapping of resolved file path to imported symbol names
        - opaque_deps: set of file paths imported opaquely (bare import / star import)
        - has_relative_imports: whether any runtime relative import was seen, or
          ``None`` if parsing/reading failed
    """
    fixtures: dict[str, Fixture] = {}
    symbol_imports: dict[Path, set[str]] = {}
    opaque_deps: set[Path] = set()
    has_relative_imports: bool | None = None

    try:
        source = conftest.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(conftest))

        # Extract fixtures
        fixture_visitor = FixtureDefinitionVisitor()
        fixture_visitor.file_path = conftest
        fixture_visitor.visit(node=tree)
        fixtures = fixture_visitor.fixtures

        # Extract imports
        import_visitor = ImportVisitor()
        import_visitor.visit(node=tree)
        has_relative_imports = import_visitor.has_relative_imports

        symbol_imports, opaque_deps = _resolve_visitor_symbol_imports(visitor=import_visitor, repo_root=repo_root)

    except (SyntaxError, UnicodeDecodeError, OSError) as e:  # fmt: skip
        logger.info(
            msg="Skipping conftest file due to parsing error",
            extra={"file": str(conftest), "error": str(e)},
        )

    return fixtures, symbol_imports, opaque_deps, has_relative_imports


def _extract_imports_from_file(file_path: Path) -> set[str]:
    """Extract import statements from a Python file.

    Args:
        file_path: Path to Python file

    Returns:
        Set of imported module names
    """
    imports = set()
    try:
        source = file_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(file_path))
        visitor = ImportVisitor()
        visitor.visit(node=tree)
        imports = visitor.imports
    except (SyntaxError, UnicodeDecodeError, OSError) as e:  # fmt: skip
        logger.info(msg="Error extracting imports from file", extra={"file": str(file_path), "error": str(e)})
    return imports


def _extract_fixtures_from_file(file_path: Path, marker_names: set[str]) -> set[str]:
    """Extract fixture names used in test file.

    Args:
        file_path: Path to test file
        marker_names: Set of marker names

    Returns:
        Set of fixture names
    """
    fixtures = set()
    try:
        source = file_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(file_path))
        visitor = FixtureVisitor(marker_names=marker_names)
        visitor.visit(node=tree)
        fixtures = visitor.fixtures
    except (SyntaxError, UnicodeDecodeError, OSError) as e:  # fmt: skip
        logger.info(msg="Error extracting fixtures from file", extra={"file": str(file_path), "error": str(e)})
    return fixtures


def _resolve_module_to_path(module: str, repo_root: Path) -> Path | None:
    """Resolve a single dotted module name to a file path.

    Checks for a matching Python package (``__init__.py``) or module (``.py``)
    relative to *repo_root*, then falls back to the ``tests/`` subdirectory.

    Args:
        module: Dotted module name (e.g. ``utilities.virt``).
        repo_root: Repository root path.

    Returns:
        Resolved file path, or ``None`` if the module cannot be resolved.
    """
    module_path = repo_root / module.replace(".", "/")

    if (module_path / "__init__.py").exists():
        return module_path / "__init__.py"
    if module_path.with_suffix(".py").exists():
        return module_path.with_suffix(".py")

    tests_module_path = repo_root / "tests" / module.replace(".", "/")
    if (tests_module_path / "__init__.py").exists():
        return tests_module_path / "__init__.py"
    if tests_module_path.with_suffix(".py").exists():
        return tests_module_path.with_suffix(".py")

    return None


def _resolve_imports_helper(imports: set[str], repo_root: Path) -> set[Path]:
    """Resolve import module names to file paths.

    Args:
        imports: Set of module names.
        repo_root: Repository root path.

    Returns:
        Set of resolved file paths.
    """
    resolved = set()
    for module in imports:
        path = _resolve_module_to_path(module=module, repo_root=repo_root)
        if path is not None:
            resolved.add(path)
    return resolved


def _resolve_visitor_symbol_imports(visitor: ImportVisitor, repo_root: Path) -> tuple[dict[Path, set[str]], set[Path]]:
    """Resolve ImportVisitor results to file paths, separating symbol and opaque imports.

    Checks each ``from module import name`` entry to see whether ``module.name``
    resolves to an in-repo submodule path (``from pkg import submod``) and adds
    both the submodule path AND the parent package path (``pkg/__init__.py``)
    to ``opaque_deps`` because Python executes ``pkg/__init__.py`` as the
    package initializer whenever it loads ``pkg/submod.py`` or
    ``pkg/submod/__init__.py`` (so any edit in ``pkg/__init__.py`` can affect
    the submodule and its callers). Enforces ``Path``-level disjointness
    between ``symbol_imports`` and ``opaque_deps`` by removing any path present
    in ``opaque_deps`` from ``symbol_imports``.

    Args:
        visitor: ImportVisitor that has already visited an AST tree.
        repo_root: Repository root path for module resolution.

    Returns:
        Tuple of (symbol_imports, opaque_deps) where:
        - symbol_imports maps resolved file paths to imported symbol names
          (only modules with explicit ``from module import name`` imports,
          excluding any path present in ``opaque_deps``).
        - opaque_deps is the set of resolved file paths imported opaquely
          (bare ``import``, ``from module import *``, or submodule
          ``from pkg import submod`` imports and their parent packages).
    """
    symbol_imports: dict[Path, set[str]] = {}
    opaque_deps: set[Path] = set()

    for module, symbols in visitor.symbol_imports.items():
        has_submodule_import = False
        for symbol_name in symbols:
            submodule_path = _resolve_module_to_path(module=f"{module}.{symbol_name}", repo_root=repo_root)
            if submodule_path is not None:
                opaque_deps.add(submodule_path)
                has_submodule_import = True
        if module in visitor.opaque_imports or not symbols:
            continue
        resolved_path = _resolve_module_to_path(module=module, repo_root=repo_root)
        if resolved_path is not None:
            if has_submodule_import:
                opaque_deps.add(resolved_path)
            elif resolved_path in symbol_imports:
                symbol_imports[resolved_path].update(symbols)
            else:
                symbol_imports[resolved_path] = set(symbols)

    for module in visitor.opaque_imports:
        resolved_path = _resolve_module_to_path(module=module, repo_root=repo_root)
        if resolved_path is not None:
            opaque_deps.add(resolved_path)

    for opaque_path in opaque_deps:
        symbol_imports.pop(opaque_path, None)

    return symbol_imports, opaque_deps


def _resolve_visitor_opaque_import_details(
    visitor: ImportVisitor,
    repo_root: Path,
) -> tuple[set[Path], dict[Path, set[str]]]:
    """Resolve star-import paths and package submodule imports from an ImportVisitor.

    Args:
        visitor: ImportVisitor that has already visited an AST tree.
        repo_root: Repository root path for module resolution.

    Returns:
        Tuple ``(star_imports, package_submodule_imports)`` where
        ``star_imports`` holds resolved file paths imported via
        ``from mod import *`` and ``package_submodule_imports`` maps each
        resolved package ``__init__.py`` path to the submodule names imported
        via ``from pkg import submod``.
    """
    star_imports: set[Path] = set()
    package_submodule_imports: dict[Path, set[str]] = {}

    for module in visitor.star_imports:
        resolved_path = _resolve_module_to_path(module=module, repo_root=repo_root)
        if resolved_path is not None:
            star_imports.add(resolved_path)

    for module, symbols in visitor.symbol_imports.items():
        submodule_names: set[str] = set()
        for symbol_name in symbols:
            submodule_path = _resolve_module_to_path(module=f"{module}.{symbol_name}", repo_root=repo_root)
            if submodule_path is not None:
                submodule_names.add(symbol_name)
        if submodule_names:
            package_path = _resolve_module_to_path(module=module, repo_root=repo_root)
            if package_path is not None:
                package_submodule_imports.setdefault(package_path, set()).update(submodule_names)

    return star_imports, package_submodule_imports


def _pinned_read_cache_key(
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
) -> str | None:
    """Return the pinned-file cache namespace key, or ``None`` if PR head is missing.

    Args:
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether the analyzer is running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.

    Returns:
        Cache namespace string matching ``_read_pinned_repo_file_with_status``
        (``"git:<sha>"``, ``"github:<repo>:<sha>"``, or ``"disk"``), or
        ``None`` when ``github_pr_info`` is provided without ``pr_head_ref``.
    """
    if github_pr_info is not None:
        if pr_head_ref is None:
            return None
        if is_checkout:
            return f"git:{pr_head_ref}"
        return f"github:{github_pr_info['repo']}:{pr_head_ref}"
    if local_head_ref is not None:
        return f"git:{local_head_ref}"
    return "disk"


def _read_intermediate_source(
    file_path: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
) -> str | None:
    """Read an intermediate module's source at the pinned revision, failing closed on error.

    When ``github_pr_info`` is set and ``pr_head_ref`` is ``None``, returns
    ``None`` immediately without falling back to the working tree.  Delegates
    unconditionally to ``_read_pinned_repo_file_with_status`` (using local
    ``git show`` in verified ``--checkout`` mode with zero GitHub API calls, or
    direct disk reads when no pinned revision is active) so
    ``pinned_file_cache`` always obeys the ``(source, is_not_found)`` contract.
    Reuses ``pinned_file_cache`` protected by ``pinned_file_lock`` when
    provided.

    Args:
        file_path: Path to the intermediate Python module to read.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether the analyzer is running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache mapping
            ``(cache_key, file_path)`` to ``(source, is_not_found)``.
        pinned_file_lock: Optional lock synchronizing access to
            ``pinned_file_cache`` across worker threads.

    Returns:
        File contents as a string, or ``None`` if the file cannot be read or is
        absent at the pinned revision.
    """
    cache_key = _pinned_read_cache_key(
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
    )
    if cache_key is None:
        logger.warning(
            msg="PR head ref unavailable for intermediate module read — failing closed",
            extra={"file": str(file_path), "is_checkout": is_checkout},
        )
        return None

    cache_entry = (cache_key, file_path)
    if pinned_file_cache is not None:
        if pinned_file_lock is not None:
            with pinned_file_lock:
                cached_result = pinned_file_cache.get(cache_entry)
        else:
            cached_result = pinned_file_cache.get(cache_entry)
        if cached_result is not None:
            return cached_result[0]

    read_result = _read_pinned_repo_file_with_status(
        file_path=file_path,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        file_cache=None,
    )

    if pinned_file_cache is not None:
        if pinned_file_lock is not None:
            with pinned_file_lock:
                pinned_file_cache[cache_entry] = read_result
        else:
            pinned_file_cache[cache_entry] = read_result

    return read_result[0]


def _extract_file_imports(
    file_path: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
) -> tuple[dict[Path, set[str]], set[Path]] | None:
    """Extract both symbol-level and opaque imports from a Python file.

    Parses the file with ``ImportVisitor`` and resolves explicit symbol imports
    separately from opaque imports (bare ``import`` or ``from x import *``).
    Reads the file via ``_read_intermediate_source`` so pinned PR and local
    revisions never fall back to dirty working-tree edits, and caches parsed
    results per ``(file_path, ref_key)`` when ``file_imports_cache`` is
    provided.

    Args:
        file_path: Path to the Python file to analyze.
        repo_root: Repository root path for module resolution.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether the analyzer is running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache mapping
            ``(cache_key, file_path)`` to ``(source, is_not_found)``.
        pinned_file_lock: Optional lock synchronizing access to
            ``pinned_file_cache`` across worker threads.
        file_imports_cache: Optional per-run cache mapping
            ``(file_path, ref_key)`` to parsed ``(symbol_imports, opaque_deps)``
            or ``None`` on read/parse failure.
        file_imports_lock: Optional lock synchronizing access to
            ``file_imports_cache`` across worker threads.

    Returns:
        Tuple ``(symbol_imports, opaque_deps)`` resolved to repository paths,
        or ``None`` if the file cannot be read or parsed.
    """
    ref_key = _pinned_read_cache_key(
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
    )
    if ref_key is None:
        logger.warning(
            msg="PR head ref unavailable for import extraction — failing closed",
            extra={"file": str(file_path), "is_checkout": is_checkout},
        )
        return None

    cache_key = (file_path, ref_key)
    if file_imports_cache is not None:
        if file_imports_lock is not None:
            with file_imports_lock:
                if cache_key in file_imports_cache:
                    return file_imports_cache[cache_key]
        elif cache_key in file_imports_cache:
            return file_imports_cache[cache_key]

    source = _read_intermediate_source(
        file_path=file_path,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    result: tuple[dict[Path, set[str]], set[Path]] | None
    if source is None:
        result = None
    else:
        try:
            tree = ast.parse(source=source, filename=str(file_path))
            visitor = ImportVisitor()
            visitor.visit(node=tree)
            result = _resolve_visitor_symbol_imports(visitor=visitor, repo_root=repo_root)
        except SyntaxError as exc:
            logger.info(
                msg="Error extracting imports from file",
                extra={"file": str(file_path), "error": str(exc)},
            )
            result = None

    if file_imports_cache is not None:
        if file_imports_lock is not None:
            with file_imports_lock:
                file_imports_cache[cache_key] = result
        else:
            file_imports_cache[cache_key] = result

    return result


def _extract_file_star_imports(
    file_path: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
) -> frozenset[Path] | None:
    """Extract resolved in-repo ``from <mod> import *`` and relative import markers from a Python file.

    Always parses the pinned source via ``ast.parse`` so syntax errors fail
    closed by returning ``None`` while preserving pinned-read and
    ``if TYPE_CHECKING:`` semantics.

    Args:
        file_path: Path to the Python file to inspect.
        repo_root: Repository root path for module resolution.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.

    Returns:
        Frozenset of resolved in-repo star-import paths (including ``file_path``
        when any runtime relative import is present), or ``None`` if the file
        cannot be read or parsed.
    """
    source = _read_intermediate_source(
        file_path=file_path,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    if source is None:
        return None
    try:
        tree = ast.parse(source=source, filename=str(file_path))
    except SyntaxError as exc:
        logger.info(
            msg="Error parsing file for star-import extraction",
            extra={"file": str(file_path), "error": str(exc)},
        )
        return None
    visitor = ImportVisitor()
    visitor.visit(node=tree)
    star_imports, _ = _resolve_visitor_opaque_import_details(visitor=visitor, repo_root=repo_root)
    if visitor.has_relative_imports:
        star_imports.add(file_path)
    return frozenset(star_imports)


def _symbol_start_line(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
    """Return the start line of a symbol, including its decorators.

    Args:
        node: AST node for a function, async function, or class definition.

    Returns:
        Line number of the first decorator if present, otherwise the ``def``/``class`` line.
    """
    if node.decorator_list:
        return node.decorator_list[0].lineno
    return node.lineno


def _build_line_to_symbol_map(source: str) -> SymbolMap:
    """Build a hierarchical mapping from line ranges to symbols.

    Parses the AST of the given source to identify top-level definitions
    (functions, async functions, classes, and module-level assignments) and
    their line ranges.  Decorator lines are included in the range so that
    changes to markers (e.g. ``@pytest.mark.s390x``) map to the decorated
    symbol.  For classes, also extracts member-level line ranges and
    intra-class call graphs.

    Args:
        source: Python source code text.

    Returns:
        SymbolMap with top-level symbols and class member details.
    """
    tree = ast.parse(source)
    symbols: list[tuple[int, int, str]] = []
    class_members: dict[str, ClassMemberInfo] = {}

    top_level_class_counts: dict[str, int] = {}
    top_level_classes: dict[str, ast.ClassDef] = {}
    for top_node in ast.iter_child_nodes(tree):
        if isinstance(top_node, ast.ClassDef):
            top_level_class_counts[top_node.name] = top_level_class_counts.get(top_node.name, 0) + 1
            top_level_classes[top_node.name] = top_node
    module_classes = {
        class_name: class_def
        for class_name, class_def in top_level_classes.items()
        if top_level_class_counts[class_name] == 1
    }

    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append((_symbol_start_line(node=node), node.end_lineno or node.lineno, node.name))

        elif isinstance(node, ast.ClassDef):
            symbols.append((_symbol_start_line(node=node), node.end_lineno or node.lineno, node.name))
            # Extract class members with line ranges
            members: dict[str, tuple[int, int]] = {}
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    members[child.name] = (_symbol_start_line(node=child), child.end_lineno or child.lineno)
            # Build intra-class call graph
            internal_calls, has_unresolved_staticmethod_forwarding = _analyze_intra_class_call_graph(
                class_node=node,
                module_classes=module_classes,
            )
            class_members[node.name] = ClassMemberInfo(
                class_name=node.name,
                members=members,
                internal_calls=internal_calls,
                has_unresolved_staticmethod_forwarding=has_unresolved_staticmethod_forwarding,
            )

        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols.append((
                        node.lineno,
                        node.end_lineno or node.lineno,
                        target.id,
                    ))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            symbols.append((
                node.lineno,
                node.end_lineno or node.lineno,
                node.target.id,
            ))

    symbols.sort(key=lambda entry: entry[0])
    return SymbolMap(
        top_level=symbols,
        class_members=class_members,
    )


_OLD_REVISION_CACHE: dict[tuple[str, str, int, str, str, str], str | None] = {}
_GITHUB_TREE_ENTRIES_CACHE: dict[tuple[str, str], dict[str, tuple[str, str, str]]] = {}
_GITHUB_TREE_ENTRIES_LOCK = threading.Lock()
_GIT_COMMIT_EXISTS_CACHE: dict[tuple[str, str], bool] = {}
_GIT_COMMIT_EXISTS_LOCK = threading.Lock()


def _repo_relative_path(file_path: Path, repo_root: Path) -> Path | None:
    """Return ``file_path`` relative to ``repo_root`` without dereferencing symlinks.

    Normalizes ``..`` segments lexically via ``os.path.normpath`` before
    checking containment against both the lexically normalized ``repo_root``
    and ``repo_root.resolve()``, falling back to ``file_path.resolve()`` only
    when lexical containment fails.  Rejects any candidate whose relative path
    still contains ``".."`` segments.

    Args:
        file_path: Relative or absolute file path.
        repo_root: Repository root path.

    Returns:
        Relative ``Path`` within ``repo_root``, or ``None`` when ``file_path``
        lies outside ``repo_root``.
    """
    resolved_root = repo_root.resolve()
    norm_repo_root = Path(os.path.normpath(repo_root if repo_root.is_absolute() else Path.cwd().resolve() / repo_root))
    candidate = (
        Path(os.path.normpath(file_path))
        if file_path.is_absolute()
        else Path(os.path.normpath(Path.cwd().resolve() / file_path))
    )
    for root_candidate in (norm_repo_root, resolved_root):
        if candidate.is_relative_to(root_candidate):
            relative_path = candidate.relative_to(root_candidate)
            if ".." not in relative_path.parts:
                return relative_path
    resolved_file = file_path.resolve()
    if resolved_file.is_relative_to(resolved_root):
        relative_path = resolved_file.relative_to(resolved_root)
        if ".." not in relative_path.parts:
            return relative_path
    return None


def _format_repo_relative_path(file_path: Path, repo_root: Path) -> str:
    """Format a file path relative to ``repo_root`` lexically without crashing.

    Preserves symlink paths lexically (matching Git paths) instead of
    dereferencing symlinks that may point outside ``repo_root``.

    Args:
        file_path: File path to format.
        repo_root: Repository root path.

    Returns:
        POSIX-formatted path relative to ``repo_root``, or
        ``file_path.as_posix()`` when ``file_path`` lies outside ``repo_root``.
    """
    relative_path = _repo_relative_path(file_path=file_path, repo_root=repo_root)
    if relative_path is not None:
        return relative_path.as_posix()
    return file_path.as_posix()


def _normalize_repo_path(file_path: Path, repo_root: Path) -> Path:
    """Normalize a repository path while preserving lexical symlink paths.

    Args:
        file_path: Relative or absolute file path.
        repo_root: Repository root path.

    Returns:
        Path anchored lexically under ``repo_root`` when ``file_path`` is a
        symlink or traverses a symlink pointing outside ``repo_root``,
        otherwise the resolved path.
    """
    resolved_root = repo_root.resolve()
    if not file_path.is_absolute():
        cwd_candidate = Path(os.path.normpath(Path.cwd().resolve() / file_path))
        candidate = (
            cwd_candidate
            if cwd_candidate.is_relative_to(resolved_root)
            else Path(os.path.normpath(resolved_root / file_path))
        )
    else:
        candidate = Path(os.path.normpath(file_path))
    relative_lexical = _repo_relative_path(file_path=candidate, repo_root=repo_root)
    if relative_lexical is not None:
        if candidate.is_symlink() or not candidate.resolve().is_relative_to(resolved_root):
            return resolved_root / relative_lexical
        return candidate.resolve()
    return file_path.resolve() if file_path.is_absolute() else candidate.resolve()


def _resolve_local_head_sha(repo_root: Path) -> str | None:
    """Resolve the local repository's current ``HEAD`` commit SHA.

    Args:
        repo_root: Repository root path.

    Returns:
        Stripped commit SHA string, or ``None`` when ``HEAD`` cannot be
        resolved.
    """
    try:
        succeeded, stdout, stderr = run_command(
            command=["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            timeout=10,
            check=False,
            verify_stderr=False,
            log_errors=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.warning(
            msg="Failed to resolve local HEAD commit SHA",
            extra={"repo_root": str(repo_root), "error": str(exc)},
        )
        return None
    if not succeeded:
        logger.warning(
            msg="git rev-parse HEAD failed",
            extra={"repo_root": str(repo_root), "stderr": stderr.strip()},
        )
        return None
    return stdout.strip() or None


def _resolve_git_merge_base(
    base_branch: str,
    repo_root: Path,
    local_head_ref: str | None = None,
) -> str | None:
    """Return the local merge base of ``base_branch`` and ``target_ref``.

    Args:
        base_branch: Base branch or ref to compare against.
        repo_root: Repository root path.
        local_head_ref: Optional pinned local commit SHA; defaults to ``"HEAD"``.

    Returns:
        Merge-base commit SHA, or ``None`` when git cannot resolve it.
    """
    target_ref = local_head_ref or "HEAD"
    try:
        succeeded, stdout, stderr = run_command(
            command=["git", "merge-base", base_branch, target_ref],
            verify_stderr=False,
            check=False,
            log_errors=False,
            cwd=repo_root,
            encoding="utf-8",
            timeout=10,
        )
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:
        logger.warning(msg="Failed to resolve merge base", extra={"base": base_branch, "error": str(exc)})
        return None
    if not succeeded or not stdout.strip():
        logger.warning(
            msg="git merge-base failed",
            extra={"base": base_branch, "stderr": stderr.strip()},
        )
        return None
    return stdout.strip()


def _fetch_merge_base_sha(
    github_pr_info: dict[str, Any],
    base_branch: str,
    pr_head_ref: str | None = None,
    pr_base_ref: str | None = None,
) -> str | None:
    """Return the merge base of the pull request's head and base revision.

    Args:
        github_pr_info: Dict with ``repo``, ``pr_number``, and optional ``token``.
        base_branch: Base ref of the pull request (fallback when ``pr_base_ref``
            is not supplied).
        pr_head_ref: Optional pinned PR head commit SHA; used directly when
            provided instead of re-fetching the PR head SHA from GitHub.
        pr_base_ref: Optional pinned PR base commit SHA matching the accepted
            PR patch; preferred over ``base_branch`` when provided so PR
            retargeting cannot compare against a stale base branch.

    Returns:
        Merge-base commit SHA, or ``None`` when the GitHub API cannot resolve it
        or the PR number is unknown.
    """
    if github_pr_info.get("pr_number") is None:
        logger.warning(
            msg="Cannot resolve merge base without a PR number",
            extra={"repo": github_pr_info.get("repo"), "base": pr_base_ref or base_branch},
        )
        return None

    head_sha = pr_head_ref or _fetch_pr_head_sha(github_pr_info=github_pr_info)
    if not head_sha:
        return None

    effective_base = pr_base_ref or github_pr_info.get("base_sha") or base_branch
    repo = github_pr_info["repo"]
    token = github_pr_info.get("token")
    url = f"https://api.github.com/repos/{repo}/compare/{effective_base}...{head_sha}"
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "pytest-marker-analyzer",
    }
    if token:
        headers["Authorization"] = f"token {token}"

    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=GITHUB_API_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode())["merge_base_commit"]["sha"]
    except (urllib.error.URLError, json.JSONDecodeError, KeyError, OSError) as exc:
        logger.warning(
            msg="Failed to resolve merge base with the base branch",
            extra={"base": effective_base, "error": str(exc)},
        )
        return None


def _resolve_old_revision(
    base_branch: str,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None,
    pr_head_ref: str | None = None,
    local_head_ref: str | None = None,
    pr_base_ref: str | None = None,
) -> str | None:
    """Resolve the revision the changed-file diff is computed against.

    ``git diff <base>...HEAD`` and the GitHub pull-request file patch both
    describe the changes since the merge base with ``base_branch``, never since
    its tip.  Reading the old version of a file from the tip would map old line
    numbers onto a different revision whenever the base branch advanced, so the
    merge base is used in both modes.  The result is cached per run.

    Args:
        base_branch: Base branch or ref to compare against.
        repo_root: Repository root path.
        github_pr_info: Optional dict with ``repo``, ``pr_number``, and
            ``token`` keys for GitHub API access.
        pr_head_ref: Optional pinned PR head commit SHA forwarded to
            ``_fetch_merge_base_sha`` and included in the cache key.
        local_head_ref: Optional pinned local commit SHA forwarded to
            ``_resolve_git_merge_base`` and included in the cache key.
        pr_base_ref: Optional pinned PR base commit SHA forwarded to
            ``_fetch_merge_base_sha`` and included in the cache key.

    Returns:
        Merge-base revision, or ``None`` when it cannot be resolved — callers
        must then stay conservative.
    """
    effective_pr_base = pr_base_ref or (github_pr_info.get("base_sha") if github_pr_info else None) or ""
    cache_key = (
        str(repo_root),
        base_branch,
        github_pr_info.get("pr_number", 0) if github_pr_info else 0,
        pr_head_ref or "",
        local_head_ref or "",
        effective_pr_base,
    )
    if cache_key not in _OLD_REVISION_CACHE:
        _OLD_REVISION_CACHE[cache_key] = (
            _fetch_merge_base_sha(
                github_pr_info=github_pr_info,
                base_branch=base_branch,
                pr_head_ref=pr_head_ref,
                pr_base_ref=pr_base_ref,
            )
            if github_pr_info
            else _resolve_git_merge_base(
                base_branch=base_branch,
                repo_root=repo_root,
                local_head_ref=local_head_ref,
            )
        )
    return _OLD_REVISION_CACHE[cache_key]


def _fetch_old_file_source(
    file_path: Path,
    base_branch: str,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None,
    pr_head_ref: str | None = None,
    local_head_ref: str | None = None,
    pr_base_ref: str | None = None,
) -> str | None:
    """Fetch the version of a file the changed-file diff is computed against.

    Works in both analysis modes: the GitHub Contents API is used when
    ``github_pr_info`` is provided (remote PR analysis), otherwise ``git show``
    reads the file in the local checkout.  Both read the merge base with
    ``base_branch`` rather than its tip, the revision ``git diff <base>...HEAD``
    and the pull-request patch describe.

    Args:
        file_path: Absolute path to the file in the working tree.
        base_branch: Base branch or ref to compare against.
        repo_root: Repository root path.
        github_pr_info: Optional dict with ``repo``, ``pr_number``, and
            ``token`` keys for GitHub API access.
        pr_head_ref: Optional pinned PR head commit SHA used to resolve the
            merge base consistently with prefetched diffs.
        local_head_ref: Optional pinned local commit SHA used to resolve the
            merge base consistently with local diffs and ``git show``.
        pr_base_ref: Optional pinned PR base commit SHA used to resolve the
            merge base consistently with prefetched diffs.

    Returns:
        The file content at the merge base, or ``None`` when it cannot be
        obtained (absent there, unexpected encoding, unresolvable merge base,
        API or git error).  Callers must stay conservative on ``None``.
    """
    old_source: str | None = None

    try:
        relative_path = str(file_path.relative_to(repo_root))
    except ValueError:
        relative_path = str(file_path)

    old_revision = _resolve_old_revision(
        base_branch=base_branch,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        local_head_ref=local_head_ref,
        pr_base_ref=pr_base_ref,
    )
    if old_revision is None:
        return None

    if github_pr_info:
        # Remote mode: use GitHub Contents API
        repo = github_pr_info["repo"]
        token = github_pr_info.get("token")
        encoded_path = urllib.parse.quote(string=relative_path, safe="/")
        url = f"https://api.github.com/repos/{repo}/contents/{encoded_path}?ref={old_revision}"

        headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "pytest-marker-analyzer",
        }
        if token:
            headers["Authorization"] = f"token {token}"

        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=GITHUB_API_TIMEOUT_SECONDS) as response:
                data = json.loads(response.read().decode())
                if not isinstance(data, dict) or data.get("type") != "file":
                    logger.warning(
                        msg="Non-file entry from GitHub Contents API for base file",
                        extra={
                            "file": relative_path,
                            "entry_type": data.get("type") if isinstance(data, dict) else type(data).__name__,
                        },
                    )
                    return None
                if not _is_github_regular_file_entry(
                    repo=repo,
                    ref=old_revision,
                    relative_path=relative_path,
                    token=token,
                    repo_root=repo_root,
                ):
                    logger.warning(
                        msg="Base GitHub path is not a regular file blob (e.g. symlink) — falling back conservatively",
                        extra={"file": relative_path, "ref": old_revision},
                    )
                    return None
                if data.get("encoding") == "base64":
                    old_source = base64.b64decode(data["content"]).decode("utf-8")
                else:
                    logger.warning(
                        msg="Unexpected encoding from GitHub Contents API",
                        extra={"file": relative_path, "encoding": data.get("encoding")},
                    )
                    return None
        except urllib.error.HTTPError as exc:
            logger.warning(
                msg="GitHub Contents API error fetching base file",
                extra={"file": relative_path, "http_code": exc.code},
            )
            return None
        except (urllib.error.URLError, json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            logger.warning(
                msg="Error fetching base file from GitHub",
                extra={"file": relative_path, "error": str(exc)},
            )
            return None
    else:
        # Local mode: use git show
        try:
            result = subprocess.run(
                ["git", "show", f"{old_revision}:{relative_path}"],
                capture_output=True,
                text=True,
                cwd=repo_root,
                timeout=10,
            )
            if result.returncode != 0:
                logger.warning(
                    msg="git show failed for base file",
                    extra={"file": relative_path, "returncode": result.returncode, "stderr": result.stderr.strip()},
                )
                return None
            if not _is_git_regular_file_entry(
                repo_root=repo_root,
                ref=old_revision,
                relative_path=relative_path,
            ):
                logger.warning(
                    msg="Base git path is not a regular file (e.g. symlink) — falling back conservatively",
                    extra={"file": relative_path, "ref": old_revision},
                )
                return None
            old_source = result.stdout
        except (subprocess.SubprocessError, OSError) as exc:
            logger.warning(
                msg="Error running git show for base file",
                extra={"file": relative_path, "error": str(exc)},
            )
            return None

    return old_source


def _split_lines_lf(text: str) -> list[str]:
    r"""Split ``text`` on LF (``\n``) only so embedded control characters never shift line numbers.

    Unlike ``str.splitlines()``, does not split on form feeds (``\x0c``),
    vertical tabs (``\x0b``), NEL (``\x85``), Unicode line/paragraph
    separators (``\u2028``/``\u2029``), or bare CR (``\r``), keeping line
    numbers aligned with ``git diff`` and ``io.StringIO`` (note that
    ``ast.parse`` treats bare ``\r`` as a line break).
    A single trailing empty element produced by a terminating ``\n`` is
    omitted, and a trailing ``\r`` before ``\n`` (CRLF) is stripped.

    Args:
        text: Diff or source text to split into lines.

    Returns:
        List of lines split strictly on ``\n``.
    """
    if not text:
        return []
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def _parse_diff_for_changed_lines(diff_content: str) -> set[int]:
    """Parse unified diff to extract changed line numbers on the new-file side.

    Processes ``@@ -a,b +c,d @@`` hunk headers and counts context (`` ``)
    and addition (``+``) lines to compute actual line numbers.  Only
    addition lines are reported since they represent the changed code in
    the current version of the file.

    Args:
        diff_content: Unified diff text (e.g. from ``git diff`` or GitHub
            API patch field).

    Returns:
        Set of 1-based line numbers that were added or modified.
    """
    changed_lines: set[int] = set()
    current_line = 0
    in_hunk = False

    for line in _split_lines_lf(text=diff_content):
        if line.startswith("diff --git "):
            in_hunk = False
            continue

        if line.startswith("@@"):
            match = re.search(pattern=r"\+(\d+)", string=line)
            if match:
                current_line = int(match.group(1))
                in_hunk = True
            continue

        if not in_hunk or current_line == 0:
            continue

        if line.startswith("+"):
            changed_lines.add(current_line)
            current_line += 1
        elif line.startswith("-"):
            # Removed lines do not advance the new-file line counter
            pass
        elif line.startswith("\\"):
            # "\ No newline at end of file" marker — not a real line
            pass
        else:
            # Context line — advances new-file counter without marking
            current_line += 1

    return changed_lines


def _diff_has_deletions(diff_content: str) -> bool:
    """Check if a unified diff contains any deletion lines.

    Deletion lines start with ``-`` inside a hunk; pre-hunk ``---`` file
    headers are ignored, while deleted lines whose content begins with ``--``
    (for example ``----`` for a deleted ``---`` line) are still recognized.
    A diff with no deletions means only additions were made, which is a
    strong signal that symbols touching only added lines are genuinely new.

    Args:
        diff_content: Unified diff text.

    Returns:
        ``True`` if the diff contains at least one deletion line.
    """
    in_hunk = False
    for line in _split_lines_lf(text=diff_content):
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if re.match(pattern=r"^@@ -\d+", string=line):
            in_hunk = True
            continue
        if not in_hunk and line.startswith("---"):
            continue
        if line.startswith("-"):
            return True
    return False


# Quoted segments are stripped before counting parentheses so that a literal
# like "(" does not unbalance a statement. Escapes, nested quotes and multi-line
# strings are not modelled, which can still leave a count wrong.
_QUOTED_SEGMENT_PATTERN = re.compile(pattern=r"""(?:"[^"]*"|'[^']*')""")


def _iter_diff_statements(diff_content: str) -> Iterator[tuple[str, str, int, int]]:
    """Iterate the changed statements of a unified diff.

    Continuation lines of a statement with unbalanced parentheses are joined so
    that a multi-line import is inspected as a whole instead of being ignored or
    misread line by line.  Grouping is only reliable for balanced statements:
    parentheses inside string literals are stripped before counting, but
    imperfect literal detection (escapes, nested quotes, multi-line strings) can
    still leave the count unbalanced, in which case the following deleted lines
    are joined into the same statement.  Callers must therefore not rely on a
    statement starting a definition; deleted definitions are detected per line
    (see ``_extract_deleted_symbols_from_diff``).

    Args:
        diff_content: Unified diff text.

    Yields:
        A ``(sign, statement, old_line_number, new_line_number)`` 4-tuple per
        changed statement, where ``sign`` is the diff marker of its first line
        (``"+"`` or ``"-"``), ``statement`` is that line's content plus the
        content of following lines carrying the same marker while parentheses
        are unbalanced, ``old_line_number`` is the 1-based line in the old file
        that the statement's first line carries, and ``new_line_number`` is the
        corresponding 1-based line in the new file.  File headers, hunk headers
        and context lines are yielded as
        ``("", "", old_line_number, new_line_number)`` so callers can tell where
        a run of changed statements ends.
    """
    lines = _split_lines_lf(text=diff_content)
    old_line_number = 0
    new_line_number = 0
    in_hunk = False
    index = 0
    while index < len(lines):
        line = lines[index]
        sign = line[:1]
        if line.startswith("diff --git "):
            in_hunk = False
            index += 1
            yield "", "", old_line_number, new_line_number
            continue
        hunk_header = re.match(pattern=r"^@@ -(\d+)(?:,\d+)?(?:\s+\+(\d+))?", string=line)
        if hunk_header:
            old_line_number = int(hunk_header.group(1))
            new_line_number = int(hunk_header.group(2)) if hunk_header.group(2) is not None else 0
            in_hunk = True
            index += 1
            yield "", "", old_line_number, new_line_number
            continue
        if sign not in {"+", "-"} or (not in_hunk and line.startswith(("---", "+++"))):
            index += 1
            yield "", "", old_line_number, new_line_number
            if in_hunk and not line.startswith("\\"):
                # Context lines exist in both versions, so they advance both counters too.
                old_line_number += 1
                new_line_number += 1
            continue
        statement_old_line = old_line_number
        statement_new_line = new_line_number
        parts: list[str] = []
        open_parentheses = 0
        while index < len(lines) and lines[index][:1] == sign:
            content = lines[index][1:]
            parts.append(content)
            unquoted = _QUOTED_SEGMENT_PATTERN.sub(repl="", string=content)
            open_parentheses += unquoted.count("(") - unquoted.count(")")
            if sign == "-":
                old_line_number += 1
            elif sign == "+":
                new_line_number += 1
            index += 1
            if open_parentheses == 0:
                break
        yield sign, "\n".join(parts), statement_old_line, statement_new_line


def _deleted_definition_name(statement: str) -> str | None:
    """Return the name of the function or class defined by a statement.

    Args:
        statement: Stripped statement text, e.g. ``def foo(...):``.

    Returns:
        The defined name, or ``None`` when the statement defines neither a
        function nor a class.
    """
    func_match = re.match(pattern=r"(?:async\s+)?def\s+(\w+)\s*\(", string=statement)
    if func_match:
        return func_match.group(1)
    class_match = re.match(pattern=r"class\s+(\w+)[\s:(]", string=statement)
    return class_match.group(1) if class_match else None


def _extract_deleted_symbols_from_diff(
    diff_content: str,
    get_old_symbol_map: Callable[[], SymbolMap | None] | None = None,
    non_behavioral_symbols: set[str] | None = None,
    non_behavioral_members: dict[str, set[str]] | None = None,
    old_type_checking_lines: set[int] | None = None,
) -> set[str]:
    """Extract names of functions and classes that were deleted in a diff.

    Scans every deletion line (``-``) inside diff hunks individually for
    ``def`` and ``class`` statements to identify symbols that were removed.
    Per-line scanning keeps a following deleted definition from being
    swallowed by a preceding one whose statement grouping stayed open (an
    unbalanced parenthesis).

    When ``get_old_symbol_map`` and ``non_behavioral_symbols`` /
    ``non_behavioral_members`` are provided, deleted ``def``/``class`` headers
    inside a top-level symbol or class member proven behaviourally equal to
    its base version (for example, a reformatted signature) are excluded.

    Note:
        When a class with methods is deleted, both the class name *and* its member
        method names are returned as separate symbols.  This may cause broader
        dependency matching than strictly necessary (a member name like ``setup``
        could collide with an unrelated top-level function), but is acceptable
        because over-reporting is safer than under-reporting for test selection.

    Args:
        diff_content: Unified diff text.
        get_old_symbol_map: Optional lazy provider returning the old-file
            line→symbol map, or ``None`` when unavailable.
        non_behavioral_symbols: Optional top-level symbols proven behaviourally
            equal to their base version.
        non_behavioral_members: Optional mapping of class names to members
            proven behaviourally equal to their base version.
        old_type_checking_lines: Optional 1-based line numbers inside safe
            top-level ``if TYPE_CHECKING:`` blocks in the base file whose
            deletions are non-behavioral.

    Returns:
        Set of deleted function/class names.
    """
    confirmed_non_behavioral_symbols = non_behavioral_symbols or set()
    confirmed_non_behavioral_members = non_behavioral_members or {}
    deleted_symbols: set[str] = set()
    old_line_number = 0
    in_hunk = False
    for diff_line in _split_lines_lf(text=diff_content):
        if diff_line.startswith("diff --git "):
            in_hunk = False
            continue
        hunk_header = re.match(pattern=r"^@@ -(\d+)", string=diff_line)
        if hunk_header:
            old_line_number = int(hunk_header.group(1))
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if diff_line.startswith("\\"):
            continue
        if diff_line.startswith("+"):
            continue
        if diff_line.startswith("-"):
            if old_type_checking_lines is not None and old_line_number in old_type_checking_lines:
                old_line_number += 1
                continue
            deleted_name = _deleted_definition_name(statement=diff_line[1:].strip())
            if deleted_name is not None:
                is_non_behavioral = False
                if (
                    confirmed_non_behavioral_symbols or confirmed_non_behavioral_members
                ) and get_old_symbol_map is not None:
                    old_symbol, old_member = _old_symbol_at_line(
                        symbol_map=get_old_symbol_map(),
                        line_number=old_line_number,
                    )
                    if old_symbol is not None and (
                        old_symbol in confirmed_non_behavioral_symbols
                        or (
                            old_member is not None
                            and old_member in confirmed_non_behavioral_members.get(old_symbol, set())
                        )
                    ):
                        is_non_behavioral = True
                if not is_non_behavioral:
                    deleted_symbols.add(deleted_name)
            old_line_number += 1
        elif old_line_number > 0:
            old_line_number += 1
    return deleted_symbols


_IMPORT_ALIAS_PATTERN = re.compile(pattern=r"^([A-Za-z_][\w.]*)(?:\s+as\s+([A-Za-z_]\w*))?$")


def _extract_imported_names(line: str) -> set[str] | None:
    """Extract the module-level names bound by an import statement.

    Args:
        line: Stripped source line (or diff statement) starting with
            ``import `` or ``from ``.  Multi-line statements may be passed
            with their continuation lines.

    Returns:
        Set of names the statement binds.  Empty set for a multi-line import
        opener (``from x import (``) whose names live on continuation lines.
        ``None`` when the names cannot be determined (star import, unusual
        syntax) — the caller must then stay conservative.
    """
    # Strip comments per line so a multi-line import keeps the names that
    # follow a trailing comment.
    statement = "\n".join(part.split("#")[0] for part in line.split("\n")).strip()
    if statement.startswith("import "):
        operands = statement.removeprefix("import ")
    else:
        _, import_separator, operands = statement.partition(" import ")
        if not import_separator:
            return None

    operands = operands.strip().strip("()").strip()
    if not operands:
        return set()

    names: set[str] = set()
    for operand in operands.split(","):
        operand = operand.strip()
        if not operand:
            # Trailing comma (as in "from x import (a,)")
            continue
        match = _IMPORT_ALIAS_PATTERN.match(string=operand)
        if match is None:
            # Star import or unexpected syntax — cannot narrow
            return None
        alias_name, imported_alias = match.group(1), match.group(2)
        names.add(imported_alias or alias_name.split(".")[0])
    return names


def _old_symbol_at_line(symbol_map: SymbolMap | None, line_number: int) -> tuple[str | None, str | None]:
    """Return the symbols enclosing a line of an old file.

    Args:
        symbol_map: Line→symbol map of the old file, or ``None`` when it could
            not be built.
        line_number: 1-based line number in the old file.

    Returns:
        ``(top_level_name, member_name)``.  ``member_name`` is ``None`` for a
        module-level or class-scope line, and both names are ``None`` when the
        map is unavailable or the line belongs to no symbol.
    """
    if symbol_map is None:
        return None, None
    for start_line, end_line, symbol_name in symbol_map.top_level:
        if start_line <= line_number <= end_line:
            class_info = symbol_map.class_members.get(symbol_name)
            if class_info is not None:
                for member_name, (member_start, member_end) in class_info.members.items():
                    if member_start <= line_number <= member_end:
                        return symbol_name, member_name
            return symbol_name, None
    return None, None


def _top_level_import_lines(module: ast.Module | None) -> set[int] | None:
    """Return 1-based line numbers covered by top-level import statements.

    Args:
        module: Parsed module, or ``None`` when the source is unavailable.

    Returns:
        Set of line numbers spanned by top-level ``ast.Import`` and
        ``ast.ImportFrom`` statements in ``module.body``, or ``None`` when
        ``module`` is ``None``.
    """
    if module is None:
        return None
    import_lines: set[int] = set()
    for stmt in module.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            end_line = stmt.end_lineno or stmt.lineno
            import_lines.update(range(stmt.lineno, end_line + 1))
    return import_lines


def _collect_removal_symbols(
    diff_content: str,
    body_modified_symbols: set[str],
    modified_members: dict[str, set[str]],
    get_old_symbol_map: Callable[[], SymbolMap | None],
    non_behavioral_members: dict[str, set[str]] | None = None,
    non_behavioral_symbols: set[str] | None = None,
    old_module_docstring_range: tuple[int, int] | None = None,
    old_import_lines: set[int] | None = None,
    new_import_lines: set[int] | None = None,
    old_blank_lines: set[int] | None = None,
    old_type_checking_lines: set[int] | None = None,
) -> tuple[set[str], bool, set[str]]:
    """Collect the symbols a diff removes and flag deletions it cannot attribute.

    Deleted functions/classes and the names a deleted import bound are removal
    symbols; deleted ``def``/``class`` headers inside a top-level symbol or
    class member proven behaviourally equal to its base version (e.g. a
    reformatted signature) are excluded from ``removal_symbols``.  A deleted
    import or a deleted definition is attributed through those removal symbols.
    Any other deleted line is attributed only when the same code is known to
    have changed on the new side: the line's class member must be in
    ``modified_members`` for a class-scope line, and its top-level symbol must
    be in ``body_modified_symbols`` otherwise.  A deletion of a line that
    belonged to another member, to module level, or to a symbol whose old
    enclosing range is unknown (the old file could not be fetched or parsed)
    maps to no changed new-file line and cannot be attributed, so it is reported
    as unattributed instead of looking like a clean change.  Deleted imports
    that cannot be parsed (star import, unbalanced parentheses) are unattributed
    for the same reason.

    Exemptions cover deletions that provably remove no behaviour: a line inside
    a class member or a top-level symbol whose old and new ASTs are equal (only
    a docstring or comment was removed), a line of the module's own leading
    docstring when docstrings are stripped for comparison, a line inside a safe
    top-level ``if TYPE_CHECKING:`` block without an ``else`` branch, and a
    verified non-token blank line outside any string literal.

    A removed blank line normally removes nothing, but inside a string literal
    (a docstring, for example) it changes the value, so it follows the same
    attribution rule unless verified as a non-token blank line via
    ``old_blank_lines``.  A blank line between definitions belongs to no symbol
    and is ignored.

    Args:
        diff_content: Unified diff text.
        body_modified_symbols: Symbols with changed lines on the new-file side.
        modified_members: Class name to the members with changed new-file lines.
            A class missing from this mapping has unknown member-level detail, so
            its deletions fall back to the class-level check.
        get_old_symbol_map: Lazily returns the old-file line→symbol map, or
            ``None`` when the old source is unavailable.
        non_behavioral_members: Class name to the members proven behaviourally
            equal to their base version.  A deleted line inside such a member is
            a docstring or comment removal, so it is attributed even though the
            member is not modified, and any deleted ``def``/``class`` header
            within it is excluded from ``removal_symbols``.
        non_behavioral_symbols: Top-level symbols proven behaviourally equal to
            their base version, used only when the shared definitions kept their
            relative order.  A deleted line inside one of them is a docstring,
            comment, or blank-line removal, so it is attributed even when the
            symbol is not in ``body_modified_symbols`` and another symbol in the
            same file was edited, and any deleted ``def``/``class`` header
            within it is excluded from ``removal_symbols``.
        old_module_docstring_range: ``(lineno, end_lineno)`` of the base
            version's leading module docstring when docstrings are stripped for
            comparison.  Its lines belong to no symbol, but removing them is
            still non-behavioural.
        old_import_lines: Optional set of 1-based line numbers covered by
            top-level ``import`` / ``from ... import`` statements in the base
            AST.  When provided, deleted column-zero lines starting with
            ``import `` or ``from `` are parsed as deleted imports only when
            their old line number is in this set (preventing docstring prose
            from being misread as a deleted import).
        new_import_lines: Optional set of 1-based line numbers covered by
            top-level ``import`` / ``from ... import`` statements in the new
            AST.  When provided, added column-zero lines starting with
            ``import `` or ``from `` are parsed as added imports only when
            their new line number is in this set (preventing added docstring
            prose from being misread as an unparsable import).
        old_blank_lines: Optional set of 1-based verified non-token blank line
            numbers in the base source (guaranteed outside multi-line string
            literals).
        old_type_checking_lines: Optional set of 1-based line numbers covered
            by safe top-level ``if TYPE_CHECKING:`` blocks in the base AST.

    Returns:
        Tuple of (removal symbol names, has unattributed changes, classes whose
        member narrowing a class-scope deletion invalidates).  Once one deleted
        line is unattributed, the remaining deleted lines are not attributed,
        so ``classes_with_class_scope_deletions`` can be incomplete; that is
        safe because the caller discards all member narrowing when
        ``has_unattributed_deletions`` is True.
    """
    confirmed_non_behavioral = non_behavioral_members or {}
    confirmed_non_behavioral_symbols = non_behavioral_symbols or set()
    removal_symbols = _extract_deleted_symbols_from_diff(
        diff_content=diff_content,
        get_old_symbol_map=get_old_symbol_map,
        non_behavioral_symbols=confirmed_non_behavioral_symbols,
        non_behavioral_members=confirmed_non_behavioral,
        old_type_checking_lines=old_type_checking_lines,
    )

    has_unattributed = False
    classes_with_class_scope_deletions: set[str] = set()
    statements = list(_iter_diff_statements(diff_content=diff_content))

    def deletion_is_attributed(old_line_number: int) -> bool:
        """Whether the code that held this old line also changed on the new side."""
        old_symbol, old_member = _old_symbol_at_line(symbol_map=get_old_symbol_map(), line_number=old_line_number)
        if old_symbol is None:
            if old_type_checking_lines is not None and old_line_number in old_type_checking_lines:
                return True
            # A line before the first definition is the module docstring when the
            # caller proved it may be stripped.
            return old_module_docstring_range is not None and (
                old_module_docstring_range[0] <= old_line_number <= old_module_docstring_range[1]
            )
        if old_symbol in removal_symbols or (old_member is not None and old_member in removal_symbols):
            # The container itself is deleted or renamed, so its removal symbol
            # already accounts for every line it held.
            return True
        if old_symbol in confirmed_non_behavioral_symbols:
            # The symbol's old and new ASTs are equal, so the deleted line held
            # only a docstring, comment, or blank line.  This also covers every
            # member of a proven-equal class.
            return True
        if old_member is not None:
            if old_member in confirmed_non_behavioral.get(old_symbol, set()):
                # The member's old and new ASTs are equal, so deletions inside
                # it remove only docstrings or comments, never behaviour.
                return True
            modified_in_class = modified_members.get(old_symbol)
            if modified_in_class is not None:
                return old_member in modified_in_class
        elif old_symbol in modified_members:
            # The line sat at class scope (a decorator, a class attribute or the
            # class docstring), which every member depends on, so member
            # narrowing for this class is no longer trustworthy.
            classes_with_class_scope_deletions.add(old_symbol)
        return old_symbol in body_modified_symbols

    index = 0
    while index < len(statements):
        sign, first_statement, first_old_line, first_new_line = statements[index]
        index += 1
        if sign not in {"+", "-"}:
            continue
        run = [(first_statement, first_old_line, first_new_line)]
        while index < len(statements) and statements[index][0] == sign:
            run.append((statements[index][1], statements[index][2], statements[index][3]))
            index += 1
        deleted_definition_indent: int | None = None
        for statement, old_line, new_line in run:
            if not statement.strip():
                # A removed blank line removes no statement, but it changes the
                # value of a string literal it sits in.
                if (
                    sign == "-"
                    and (old_blank_lines is None or old_line not in old_blank_lines)
                    and _old_symbol_at_line(symbol_map=get_old_symbol_map(), line_number=old_line)[0] is not None
                    and not deletion_is_attributed(old_line_number=old_line)
                ):
                    has_unattributed = True
                continue
            if statement.startswith(("import ", "from ")) and (
                (sign == "-" and (old_import_lines is None or old_line in old_import_lines))
                or (sign == "+" and (new_import_lines is None or new_line in new_import_lines))
            ):
                # Only a module-level import (column 0) binds an API name here;
                # an indented line starting with "from " is prose in a docstring,
                # and when the corresponding AST is known, a column-0 line
                # outside top-level imports (e.g. docstring prose) is skipped
                # for additions or falls through to normal deletion attribution.
                if statement.count("(") != statement.count(")"):
                    # Incomplete multi-line import: its continuation lines are
                    # not in the diff, so the bound names are unknown.
                    has_unattributed = True
                    continue
                imported_names = _extract_imported_names(line=statement)
                if imported_names is None:
                    # Star import or unparsable import edit — cannot narrow
                    has_unattributed = True
                elif sign == "-":
                    # Any removed import unbinds its names in this module, whatever
                    # the source: dropping ``from pyhelper_utils.shell import
                    # run_command`` breaks ``ssp.run_command()`` for callers.
                    removal_symbols.update(imported_names)
                continue
            if sign != "-":
                continue
            # Grouping may have joined lines (unbalanced parenthesis), so each
            # line is attributed on its own: a deleted def is recognised wherever
            # it starts, and its body is skipped by indentation.
            for offset, line in enumerate(statement.split("\n")):
                indentation = len(line) - len(line.lstrip())
                if deleted_definition_indent is not None and (
                    not line.strip() or indentation > deleted_definition_indent
                ):
                    # Blank line or body line of the deleted definition above it.
                    continue
                deleted_definition_indent = None
                if not line.strip():
                    # A removed blank line changes nothing between definitions,
                    # but it changes the value of a string literal it sits in.
                    if old_blank_lines is not None and (old_line + offset) in old_blank_lines:
                        continue
                    if _old_symbol_at_line(symbol_map=get_old_symbol_map(), line_number=old_line + offset)[0] is None:
                        continue
                    if not deletion_is_attributed(old_line_number=old_line + offset):
                        has_unattributed = True
                    continue
                if _deleted_definition_name(statement=line.strip()) is not None:
                    deleted_definition_indent = indentation
                    continue
                has_any_attribution = bool(
                    body_modified_symbols
                    or removal_symbols
                    or confirmed_non_behavioral
                    or confirmed_non_behavioral_symbols
                    or old_module_docstring_range
                    or old_type_checking_lines
                )
                if has_unattributed or not has_any_attribution:
                    has_unattributed = True
                    continue
                if not deletion_is_attributed(old_line_number=old_line + offset):
                    has_unattributed = True

    return removal_symbols, has_unattributed, classes_with_class_scope_deletions


def _get_diff_content(
    file_path: Path,
    base_branch: str,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None,
    pr_diffs_cache: dict[str, str] | None = None,
    pr_head_ref: str | None = None,
    local_head_ref: str | None = None,
    previous_file_path: Path | None = None,
) -> str | None:
    """Retrieve unified diff content for a file.

    Uses a pre-fetched snapshot cache exclusively when supplied (returning
    ``None`` on cache misses instead of querying the live PR endpoint or local
    git so a missing large/binary snapshot patch cannot mix revisions).  Falls
    back to the GitHub API when ``pr_diffs_cache is None`` and
    ``github_pr_info`` is provided, or local ``git diff`` otherwise (using
    ``--find-renames`` across ``previous_file_path`` and ``file_path`` when a
    renamed file's previous path is supplied).

    Args:
        file_path: Absolute path to the file.
        base_branch: Base branch for the diff.
        repo_root: Repository root path.
        github_pr_info: Optional dict with ``repo``, ``pr_number``, and
            ``token`` keys for GitHub API access.
        pr_diffs_cache: Optional pre-fetched mapping of relative file paths
            to their unified diff content.  When non-``None``, acts as the sole
            diff source for this call.
        pr_head_ref: Optional PR head commit SHA used to verify GitHub API
            patch refs when falling back to ``get_pr_file_diff``.
        local_head_ref: Optional pinned local commit SHA; defaults to ``"HEAD"``.
        previous_file_path: Optional previous repository path for renamed files
            in local mode so ``git diff --find-renames`` produces the true edit
            diff between ``previous_file_path`` and ``file_path``.

    Returns:
        Diff content string, or ``None`` if retrieval fails or the file has no
        patch in the supplied snapshot cache.
    """
    # When a prefetched PR snapshot was provided, never fall through to live PR
    # endpoints or local git on a cache miss (e.g. omitted large/binary patch).
    if pr_diffs_cache is not None:
        try:
            relative_path = str(file_path.relative_to(other=repo_root))
        except ValueError:
            relative_path = str(file_path)
        return pr_diffs_cache.get(relative_path)

    if github_pr_info:
        repo = github_pr_info["repo"]
        pr_number = github_pr_info["pr_number"]
        token = github_pr_info.get("token")
        try:
            pr_relative_path = str(file_path.relative_to(other=repo_root))
        except ValueError:
            pr_relative_path = str(file_path)
        diff_content = get_pr_file_diff(
            repo=repo,
            pr_number=pr_number,
            file_path=pr_relative_path,
            token=token,
            expected_head_sha=pr_head_ref,
        )
        return diff_content or None

    target_ref = local_head_ref or "HEAD"
    diff_command = (
        [
            "git",
            "diff",
            "--find-renames",
            "-U0",
            f"{base_branch}...{target_ref}",
            "--",
            str(previous_file_path),
            str(file_path),
        ]
        if previous_file_path is not None
        else ["git", "diff", "-U0", f"{base_branch}...{target_ref}", "--", str(file_path)]
    )
    try:
        succeeded, stdout, _ = run_command(
            command=diff_command,
            verify_stderr=False,
            check=False,
            log_errors=False,
            cwd=repo_root,
            encoding="utf-8",
            timeout=10,
        )
        if succeeded and stdout:
            return stdout
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:  # fmt: skip
        logger.info(
            msg="Error getting diff content",
            extra={"file": str(file_path), "error": str(exc)},
        )

    return None


def _fetch_pr_head_and_base_shas(github_pr_info: dict[str, Any]) -> tuple[str | None, str | None]:
    """Fetch the HEAD and base commit SHAs of a pull request together.

    Args:
        github_pr_info: Dict with ``repo``, ``pr_number``, and optional ``token``.

    Returns:
        Tuple ``(head_sha, base_sha)`` when both are present and non-empty
        strings, or ``(None, None)`` if the API call or parsing fails.
    """
    repo = github_pr_info["repo"]
    token = github_pr_info.get("token")
    pr_number = github_pr_info["pr_number"]

    pr_url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}"
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "pytest-marker-analyzer",
    }
    if token:
        headers["Authorization"] = f"token {token}"

    try:
        request = urllib.request.Request(pr_url, headers=headers)
        with urllib.request.urlopen(request, timeout=GITHUB_API_TIMEOUT_SECONDS) as response:
            pr_data = json.loads(response.read().decode())
            head_sha = pr_data["head"]["sha"]
            base_sha = pr_data["base"]["sha"]
            if isinstance(head_sha, str) and head_sha and isinstance(base_sha, str) and base_sha:
                return head_sha, base_sha
    except (urllib.error.URLError, json.JSONDecodeError, KeyError, TypeError, OSError) as exc:
        logger.info(
            msg="Failed to get PR head and base refs",
            extra={"pr_number": pr_number, "error": str(exc)},
        )
    return None, None


def _fetch_pr_head_sha(github_pr_info: dict[str, Any]) -> str | None:
    """Fetch the HEAD commit SHA of a pull request.

    Args:
        github_pr_info: Dict with repo, pr_number, and optional token.

    Returns:
        HEAD SHA string, or None if fetch fails.
    """
    head_sha, _ = _fetch_pr_head_and_base_shas(github_pr_info=github_pr_info)
    return head_sha


def _fetch_file_at_ref_with_status(
    file_path: Path,
    repo_root: Path,
    repo: str,
    ref: str,
    token: str | None,
) -> tuple[str | None, bool]:
    """Fetch file content from GitHub at a specific git ref with 404 status.

    Rejects non-file GitHub Contents API entries (such as ``"symlink"``,
    ``"dir"``, or ``"submodule"``) by returning ``(None, False)`` so symlink
    target paths are never decoded and parsed as Python source.

    Args:
        file_path: Absolute path to the file.
        repo_root: Repository root path.
        repo: GitHub repository in owner/repo format.
        ref: Git ref (SHA, branch, tag) to fetch from.
        token: Optional GitHub API token.

    Returns:
        Tuple ``(content, is_not_found)`` where ``content`` is the decoded file
        string or ``None`` on error/non-file entry, and ``is_not_found`` is
        ``True`` only when GitHub returned HTTP 404.
    """
    relative_path = _format_repo_relative_path(file_path=file_path, repo_root=repo_root)

    encoded_path = urllib.parse.quote(string=relative_path, safe="/")
    url = f"https://api.github.com/repos/{repo}/contents/{encoded_path}?ref={ref}"

    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "pytest-marker-analyzer",
    }
    if token:
        headers["Authorization"] = f"token {token}"

    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=GITHUB_API_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode())
            if not isinstance(data, dict) or data.get("type") != "file":
                logger.info(
                    msg="Non-file entry from GitHub Contents API",
                    extra={
                        "file": relative_path,
                        "entry_type": data.get("type") if isinstance(data, dict) else type(data).__name__,
                    },
                )
                return None, False
            if not _is_github_regular_file_entry(
                repo=repo,
                ref=ref,
                relative_path=relative_path,
                token=token,
                repo_root=repo_root,
            ):
                logger.info(
                    msg="GitHub path at ref is not a regular file blob (e.g. symlink) — failing closed",
                    extra={"file": relative_path, "ref": ref},
                )
                return None, False
            if data.get("encoding") == "base64":
                return base64.b64decode(data["content"]).decode("utf-8"), False
            logger.info(
                msg="Unexpected encoding from GitHub Contents API",
                extra={"file": relative_path, "encoding": data.get("encoding")},
            )
    except urllib.error.HTTPError as exc:
        logger.info(
            msg="GitHub API error fetching file at ref",
            extra={"file": relative_path, "ref": ref, "http_code": exc.code},
        )
        return None, exc.code == 404
    except (urllib.error.URLError, json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        logger.info(
            msg="Error fetching file at ref from GitHub",
            extra={"file": relative_path, "ref": ref, "error": str(exc)},
        )
    return None, False


def _fetch_file_at_ref(
    file_path: Path,
    repo_root: Path,
    repo: str,
    ref: str,
    token: str | None,
) -> str | None:
    """Fetch file content from GitHub at a specific git ref.

    Args:
        file_path: Absolute path to the file.
        repo_root: Repository root path.
        repo: GitHub repository in owner/repo format.
        ref: Git ref (SHA, branch, tag) to fetch from.
        token: Optional GitHub API token.

    Returns:
        File content string, or None if fetch fails.
    """
    content, _ = _fetch_file_at_ref_with_status(
        file_path=file_path,
        repo_root=repo_root,
        repo=repo,
        ref=ref,
        token=token,
    )
    return content


def _read_new_file_source(
    file_path: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None,
    pr_head_ref: str | None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
) -> str | None:
    """Read the new-side revision of a file so it matches the diff revision.

    In PR mode (``github_pr_info is not None``) the file is fetched from GitHub
    at ``pr_head_ref``.  If ``pr_head_ref`` is unavailable or the fetch fails,
    ``None`` is returned even when ``is_checkout=True`` so uncommitted local
    edits cannot diverge from the PR diff (callers fall back conservatively to
    file-level handling).

    In local mode (``github_pr_info is None``) the file is read from
    ``local_head_ref or "HEAD"`` via ``git show <ref>:<relative_path>`` so
    uncommitted working-tree edits and concurrent local commits cannot diverge
    from ``git diff <base>...<ref>``.

    Args:
        file_path: Absolute path to the file in the repository.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API access.
        pr_head_ref: Optional PR head commit SHA used in PR mode.
        is_checkout: Whether the analyzer was invoked in checkout mode;
            retained for caller compatibility and diagnostic logging.
        local_head_ref: Optional pinned local commit SHA; defaults to ``"HEAD"``.

    Returns:
        File content of the diff's new-side revision, or ``None`` when that
        revision cannot be retrieved.
    """
    if github_pr_info is not None:
        source = None
        if pr_head_ref is not None:
            source = _fetch_file_at_ref(
                file_path=file_path,
                repo_root=repo_root,
                repo=github_pr_info["repo"],
                ref=pr_head_ref,
                token=github_pr_info.get("token"),
            )
        if source is not None:
            return source
        logger.info(
            msg="Failed to fetch PR file version, falling back to file-level analysis",
            extra={"file": str(file_path), "is_checkout": is_checkout},
        )
        return None

    repo_rel_path = _repo_relative_path(file_path=file_path, repo_root=repo_root)
    if repo_rel_path is None:
        logger.warning(
            msg="File path is outside repository root, cannot read HEAD version",
            extra={"file": str(file_path), "repo_root": str(repo_root)},
        )
        return None
    relative_path = repo_rel_path.as_posix()

    target_ref = local_head_ref or "HEAD"
    try:
        succeeded, stdout, stderr = run_command(
            command=["git", "show", f"{target_ref}:{relative_path}"],
            verify_stderr=False,
            timeout=10,
            check=False,
            log_errors=False,
            cwd=repo_root,
            encoding="utf-8",
        )
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:
        logger.warning(
            msg="Error running git show for HEAD file version",
            extra={"file": relative_path, "ref": target_ref, "error": str(exc)},
        )
        return None

    if not succeeded:
        logger.warning(
            msg="git show failed for HEAD file version",
            extra={"file": relative_path, "ref": target_ref, "stderr": stderr.strip()},
        )
        return None
    if not _is_git_regular_file_entry(
        repo_root=repo_root,
        ref=target_ref,
        relative_path=relative_path,
    ):
        logger.warning(
            msg="HEAD git path is not a regular file (e.g. symlink) — falling back conservatively",
            extra={"file": relative_path, "ref": target_ref},
        )
        return None
    return stdout


_DOCSTRING_INTROSPECTION_NAMES = frozenset({
    "__doc__",
    "__dict__",
    "getdoc",
    "get_docstring",
    "doctest",
    "pydoc",
    "wraps",
    "update_wrapper",
    "vars",
    "help",
})


def _uses_runtime_docstrings(tree: ast.AST) -> bool:
    """Return whether a tree reads docstrings at runtime.

    A docstring is inert unless the code reads it through ``__doc__``, an
    introspection/namespace helper (``inspect.getdoc``, ``ast.get_docstring``,
    ``doctest``, ``pydoc``, ``help``, ``vars``, ``__dict__``) or a decorator
    that copies it (``functools.wraps``, ``functools.update_wrapper``), so only
    then does editing a docstring change behaviour.  Aliases are covered too:
    any import of one of those modules or names counts, because the alias hides
    the name the call itself would reveal.

    Args:
        tree: Parsed module, class, or function node.

    Returns:
        True when the tree references one of
        ``_DOCSTRING_INTROSPECTION_NAMES`` — as an attribute, a bare name, a
        ``"__doc__"`` string constant, or through an ``import``/
        ``from ... import`` of the same name, aliased or not.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _DOCSTRING_INTROSPECTION_NAMES:
            return True
        if isinstance(node, ast.Name) and node.id in _DOCSTRING_INTROSPECTION_NAMES:
            return True
        if isinstance(node, ast.Constant) and node.value == "__doc__":
            return True
        if isinstance(node, ast.Import):
            for alias in node.names:
                if any(part in _DOCSTRING_INTROSPECTION_NAMES for part in alias.name.split(".")):
                    return True
        elif isinstance(node, ast.ImportFrom):
            imported = [part for part in (node.module or "").split(".") if part]
            imported.extend(alias.name for alias in node.names)
            if any(part in _DOCSTRING_INTROSPECTION_NAMES for part in imported):
                return True
    return False


def _module_level_strip_docstrings(
    old_module: ast.Module | None,
    new_module: ast.Module | None,
    allow_docstring_stripping: bool = True,
) -> bool:
    """Return whether docstrings may be stripped when comparing a module pair.

    Docstring stripping is decided once per file, not per symbol: when any part
    of the module (or a dependent module) reads a docstring, a symbol that
    never mentions ``__doc__`` can still have its docstring read elsewhere.

    Args:
        old_module: Parsed base version, or None when unavailable.
        new_module: Parsed new version, or None when unavailable.
        allow_docstring_stripping: Whether callers permit docstring stripping
            for this file (False when a dependent module may read docstrings at
            runtime).

    Returns:
        True only when stripping is allowed, both versions are available, and
        neither reads a docstring at runtime.
    """
    if not allow_docstring_stripping or old_module is None or new_module is None:
        return False
    return not (_uses_runtime_docstrings(tree=old_module) or _uses_runtime_docstrings(tree=new_module))


def _collect_scope_docstrings(tree: ast.AST) -> dict[tuple[str, ...], list[str | None]]:
    """Collect leading docstrings keyed by qualified scope path, preserving slot positions.

    Walks ``Module``, ``ClassDef``, ``FunctionDef``, and ``AsyncFunctionDef``
    nodes recursively, recording each scope's leading plain string constant or
    ``None`` in source order.  Scope paths where every occurrence is ``None``
    are omitted from the returned mapping so adding or deleting a distinct
    docstring-less definition never registers as a docstring change, while
    moving a docstring between repeated definitions or shadowing a documented
    definition with a docstring-less one changes the recorded sequence.

    Args:
        tree: Parsed AST node to inspect.

    Returns:
        Mapping from qualified scope path tuple to ordered list of leading
        docstring strings (or ``None`` for docstring-less occurrences) for
        every scope path containing at least one non-``None`` docstring.
    """
    docstrings: dict[tuple[str, ...], list[str | None]] = {}

    def visit_node(node: ast.AST, scope: tuple[str, ...]) -> None:
        current_scope = scope
        if isinstance(node, ast.Module):
            current_scope = (*scope, "<module>")
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            current_scope = (*scope, node.name)

        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            docstring: str | None = None
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring = node.body[0].value.value
            docstrings.setdefault(current_scope, []).append(docstring)

        for child in ast.iter_child_nodes(node=node):
            visit_node(node=child, scope=current_scope)

    visit_node(node=tree, scope=())
    return {path: entries for path, entries in docstrings.items() if any(entry is not None for entry in entries)}


def _resolve_strip_docstrings(
    old_module: ast.Module | None,
    new_module: ast.Module | None,
    allow_docstring_stripping: bool,
    check_external_docstring_readers: Callable[[], bool] | None = None,
) -> bool:
    """Decide whether docstrings may be stripped, lazily checking dependent readers.

    Checks local docstring safety first via ``_module_level_strip_docstrings``.
    Only when local stripping is allowed and the leading docstrings actually
    changed between ``old_module`` and ``new_module`` is
    ``check_external_docstring_readers`` invoked, avoiding unnecessary fetches
    of unchanged dependent modules.

    Args:
        old_module: Parsed base module, or ``None`` when unavailable.
        new_module: Parsed new module, or ``None`` when unavailable.
        allow_docstring_stripping: Whether callers permit docstring stripping
            for this file.
        check_external_docstring_readers: Optional lazy callback returning
            ``True`` when any dependent module reads docstrings at runtime.

    Returns:
        ``True`` when docstrings may safely be stripped for AST comparison,
        ``False`` otherwise.
    """
    if not _module_level_strip_docstrings(
        old_module=old_module,
        new_module=new_module,
        allow_docstring_stripping=allow_docstring_stripping,
    ):
        return False
    return not (
        check_external_docstring_readers is not None
        and old_module is not None
        and new_module is not None
        and _collect_scope_docstrings(tree=old_module) != _collect_scope_docstrings(tree=new_module)
        and check_external_docstring_readers()
    )


def _git_commit_exists(repo_root: Path, ref: str) -> bool:
    """Return whether ``ref`` resolves to a local commit object.

    Args:
        repo_root: Repository root path.
        ref: Git ref or commit SHA to verify.

    Returns:
        ``True`` if ``ref^{commit}`` exists locally, ``False`` otherwise.
    """
    try:
        succeeded, _, _ = run_command(
            command=["git", "cat-file", "-e", f"{ref}^{{commit}}"],
            verify_stderr=False,
            timeout=10,
            check=False,
            log_errors=False,
            cwd=repo_root,
        )
    except subprocess.SubprocessError, OSError:
        return False
    return bool(succeeded)


def _is_git_regular_file_entry(repo_root: Path, ref: str, relative_path: str) -> bool:
    """Return whether ``relative_path`` at ``ref`` is a regular git file blob.

    Inspects ``git ls-tree <ref> -- <relative_path>`` so committed symlinks
    (mode ``120000``), trees (``040000``), and gitlinks (``160000``) are never
    treated as Python source files.

    Args:
        repo_root: Repository root path.
        ref: Git ref or commit SHA.
        relative_path: POSIX path relative to ``repo_root``.

    Returns:
        ``True`` only when git confirms a single regular-file blob entry
        (mode ``100644`` or ``100755`` with object type ``blob``).
    """
    try:
        succeeded, stdout, stderr = run_command(
            command=["git", "ls-tree", ref, "--", relative_path],
            verify_stderr=False,
            timeout=10,
            check=False,
            log_errors=False,
            cwd=repo_root,
            encoding="utf-8",
        )
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:
        logger.warning(
            msg="Error running git ls-tree for pinned path type check — failing closed",
            extra={"file": relative_path, "ref": ref, "error": str(exc)},
        )
        return False
    if not succeeded:
        logger.info(
            msg="git ls-tree failed for pinned path type check — failing closed",
            extra={"file": relative_path, "ref": ref, "stderr": stderr.strip()},
        )
        return False
    entries = [entry for entry in stdout.splitlines() if entry.strip()]
    if len(entries) != 1:
        return False
    header_fields = entries[0].partition("\t")[0].split()
    return len(header_fields) >= 2 and header_fields[0] in {"100644", "100755"} and header_fields[1] == "blob"


def _fetch_github_tree_entries(
    repo: str,
    tree_ref: str,
    token: str | None,
    relative_path: str,
    ref: str,
) -> dict[str, tuple[str, str, str]] | None:
    """Fetch and cache a single GitHub Git Trees object by ref or tree SHA.

    Fails closed (returning ``None``) on HTTP/network/JSON errors, invalid
    payload shapes, or truncated tree responses.

    Args:
        repo: GitHub repository in ``owner/repo`` format.
        tree_ref: Root commit/ref or child tree SHA to query.
        token: Optional GitHub API token.
        relative_path: Target POSIX file path (for diagnostic logging).
        ref: Root pinned ref (for diagnostic logging).

    Returns:
        Mapping of entry name to ``(mode, entry_type, sha)``, or ``None`` on
        any error or truncated response.
    """
    cache_key = (repo, tree_ref)
    with _GITHUB_TREE_ENTRIES_LOCK:
        cached_entries = _GITHUB_TREE_ENTRIES_CACHE.get(cache_key)
    if cached_entries is not None:
        return cached_entries

    tree_spec = urllib.parse.quote(string=tree_ref, safe="")
    url = f"https://api.github.com/repos/{repo}/git/trees/{tree_spec}"
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "pytest-marker-analyzer",
    }
    if token:
        headers["Authorization"] = f"token {token}"

    request = urllib.request.Request(url=url, headers=headers)
    try:
        with urllib.request.urlopen(url=request, timeout=GITHUB_API_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode())
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        json.JSONDecodeError,
        OSError,
        UnicodeDecodeError,
    ) as exc:
        logger.warning(
            msg="GitHub Git Trees API error verifying file mode — failing closed",
            extra={"file": relative_path, "ref": ref, "tree_ref": tree_ref, "error": str(exc)},
        )
        return None

    if not isinstance(data, dict) or not isinstance(data.get("tree"), list):
        logger.warning(
            msg="Unexpected GitHub Git Trees API payload verifying file mode — failing closed",
            extra={"file": relative_path, "ref": ref, "tree_ref": tree_ref},
        )
        return None

    if data.get("truncated"):
        logger.warning(
            msg="Truncated GitHub Git Trees API response verifying file mode — failing closed",
            extra={"file": relative_path, "ref": ref, "tree_ref": tree_ref},
        )
        return None

    parsed_entries: dict[str, tuple[str, str, str]] = {}
    for entry in data["tree"]:
        if not isinstance(entry, dict):
            continue
        entry_path = entry.get("path")
        entry_mode = entry.get("mode")
        entry_type = entry.get("type")
        entry_sha = entry.get("sha")
        sha_str = entry_sha if isinstance(entry_sha, str) else ""
        if isinstance(entry_path, str) and isinstance(entry_mode, str) and isinstance(entry_type, str):
            parsed_entries[entry_path] = (entry_mode, entry_type, sha_str)

    with _GITHUB_TREE_ENTRIES_LOCK:
        _GITHUB_TREE_ENTRIES_CACHE[cache_key] = parsed_entries
    return parsed_entries


def _is_github_regular_file_entry(
    repo: str,
    ref: str,
    relative_path: str,
    token: str | None = None,
    repo_root: Path | None = None,
) -> bool:
    """Return whether ``relative_path`` at ``ref`` is a regular file blob on GitHub.

    GitHub's Contents API returns ``"type": "file"`` with the symlink target's
    content for in-repo symlinks pointing to regular files.  This helper checks
    every directory segment and the leaf git tree entry mode at the exact
    pinned ``ref`` so file symlinks (``120000``), directory symlinks, trees
    (``040000``), and gitlinks (``160000``) are rejected.

    Checks ``_GITHUB_TREE_ENTRIES_CACHE`` for ``(repo, ref)`` before probing
    local git.  When ``repo_root`` is provided, ``ref`` is a full 40- or
    64-character hex commit SHA, and that commit exists locally (cached in
    ``_GIT_COMMIT_EXISTS_CACHE``), delegates to ``_is_git_regular_file_entry``
    with zero GitHub API calls.  Otherwise walks GitHub's documented Git Trees
    API from root ``GET /repos/{repo}/git/trees/{ref}`` down each intermediate
    tree SHA, caching each tree object per ``(repo, tree_ref)`` and failing
    closed on truncated or invalid responses.

    Args:
        repo: GitHub repository in ``owner/repo`` format.
        ref: Pinned git ref or commit SHA matching the Contents request.
        relative_path: POSIX path relative to the repository root.
        token: Optional GitHub API token.
        repo_root: Optional local repository root path used for local git
            verification when ``ref`` is a full commit SHA present locally.

    Returns:
        ``True`` only when every parent segment is a ``"040000"`` ``"tree"``
        and the leaf tree entry for ``relative_path`` at ``ref`` has mode
        ``"100644"`` or ``"100755"`` and type ``"blob"``; ``False`` on
        symlinks, non-blobs, missing entries, invalid paths, truncated trees,
        or API errors.
    """
    normalized_posix = relative_path.replace("\\", "/").lstrip("/")
    parts = tuple(part for part in normalized_posix.split("/") if part and part != ".")
    if not parts or ".." in parts:
        return False
    basename = parts[-1]

    with _GITHUB_TREE_ENTRIES_LOCK:
        current_entries = _GITHUB_TREE_ENTRIES_CACHE.get((repo, ref))

    if current_entries is None:
        if repo_root is not None and re.fullmatch(pattern=r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", string=ref):
            commit_cache_key = (str(repo_root), ref)
            with _GIT_COMMIT_EXISTS_LOCK:
                commit_exists = _GIT_COMMIT_EXISTS_CACHE.get(commit_cache_key)
            if commit_exists is None:
                commit_exists = _git_commit_exists(repo_root=repo_root, ref=ref)
                with _GIT_COMMIT_EXISTS_LOCK:
                    _GIT_COMMIT_EXISTS_CACHE[commit_cache_key] = commit_exists
            if commit_exists:
                return _is_git_regular_file_entry(
                    repo_root=repo_root,
                    ref=ref,
                    relative_path="/".join(parts),
                )

        current_entries = _fetch_github_tree_entries(
            repo=repo,
            tree_ref=ref,
            token=token,
            relative_path=relative_path,
            ref=ref,
        )
        if current_entries is None:
            return False

    for segment in parts[:-1]:
        segment_info = current_entries.get(segment)
        if segment_info is None:
            return False
        segment_mode, segment_type, segment_sha = segment_info
        if segment_mode != "040000" or segment_type != "tree" or not segment_sha:
            return False
        child_entries = _fetch_github_tree_entries(
            repo=repo,
            tree_ref=segment_sha,
            token=token,
            relative_path=relative_path,
            ref=ref,
        )
        if child_entries is None:
            return False
        current_entries = child_entries

    entry_info = current_entries.get(basename)
    if entry_info is None:
        return False
    entry_mode, entry_type, _ = entry_info
    return entry_mode in {"100644", "100755"} and entry_type == "blob"


def _file_uses_runtime_docstrings(
    file_path: Path,
    cache: dict[Path, bool],
    changed_set: set[Path],
    repo_root: Path,
    github_pr_info: dict[str, Any] | None,
    pr_head_ref: str | None,
    is_checkout: bool = False,
    sources_by_file: dict[Path, SourcesCache] | None = None,
    local_head_ref: str | None = None,
) -> bool:
    """Return whether a Python file reads docstrings at runtime, with caching.

    Reads the file at the pinned analysis revision on demand when invoked lazily
    for dependent modules:

    - In PR mode with ``is_checkout=True`` for unchanged dependent files (where
      ``analyze_impact`` already verified local ``HEAD == pr_head_ref``), reads
      locally via ``git show <pr_head_ref>:<relative_path>`` to avoid HTTP
      fanout.
    - Otherwise in PR mode, fetches via ``_fetch_file_at_ref_with_status`` at
      ``pr_head_ref``.
    - In local mode, reads via ``git show <local_head_ref or "HEAD">:<path>``.

    When ``file_path`` is in ``changed_set`` and ``sources_by_file`` is
    provided, any cached non-``None`` new-side source is reused and fetched
    sources are stored for later analysis stages.  Files absent at the target
    revision (HTTP 404 or git missing-path error) return ``False`` because a
    nonexistent file cannot read docstrings; any other read, transport, git, or
    parse failure fails closed (returns ``True``).

    Args:
        file_path: Path to the Python module to inspect.
        cache: Per-run cache mapping resolved file paths to their computed
            result.
        changed_set: Pre-resolved set of changed file paths in the current
            analysis run.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API fetches.
        pr_head_ref: Optional pinned PR head commit SHA used for remote source
            reads.
        is_checkout: Whether the analyzer is running in checkout mode.
        sources_by_file: Optional per-file ``SourcesCache`` mapping populated
            when fetching a changed file's new-side source so later analysis
            stages reuse it without a second fetch.
        local_head_ref: Optional pinned local commit SHA; defaults to ``"HEAD"``.

    Returns:
        ``True`` if the file uses runtime docstrings or cannot be verified,
        ``False`` if it does not read docstrings or does not exist at the
        target revision.
    """
    resolved_path = file_path.resolve()
    if resolved_path in cache:
        return cache[resolved_path]

    cached_sources = (
        sources_by_file.get(resolved_path) if sources_by_file is not None and resolved_path in changed_set else None
    )
    source: str | None = cached_sources.get("new") if cached_sources is not None else None

    if source is None:
        target_ref: str | None = None
        if github_pr_info is not None:
            if pr_head_ref is None:
                logger.info(
                    msg="PR head ref unavailable for runtime docstring check — failing closed",
                    extra={"file": str(resolved_path), "is_checkout": is_checkout},
                )
                cache[resolved_path] = True
                return True
            if is_checkout and resolved_path not in changed_set:
                # analyze_impact already verified checkout HEAD == pr_head_ref, so
                # unchanged dependent files can be read locally without HTTP calls.
                target_ref = pr_head_ref
            else:
                source, not_found = _fetch_file_at_ref_with_status(
                    file_path=resolved_path,
                    repo_root=repo_root,
                    repo=github_pr_info["repo"],
                    ref=pr_head_ref,
                    token=github_pr_info.get("token"),
                )
                if not_found:
                    cache[resolved_path] = False
                    return False
                if source is None:
                    cache[resolved_path] = True
                    return True
        else:
            target_ref = local_head_ref or "HEAD"

        if target_ref is not None:
            repo_rel_path = _repo_relative_path(file_path=resolved_path, repo_root=repo_root)
            if repo_rel_path is None:
                logger.warning(
                    msg="File path is outside repository root for runtime docstring check — failing closed",
                    extra={"file": str(resolved_path), "repo_root": str(repo_root)},
                )
                cache[resolved_path] = True
                return True
            relative_path = repo_rel_path.as_posix()
            try:
                succeeded, stdout, stderr = run_command(
                    command=["git", "show", f"{target_ref}:{relative_path}"],
                    verify_stderr=False,
                    timeout=10,
                    check=False,
                    log_errors=False,
                    cwd=repo_root,
                    encoding="utf-8",
                )
            except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:
                logger.warning(
                    msg="Error running git show for runtime docstring check — failing closed",
                    extra={"file": relative_path, "ref": target_ref, "error": str(exc)},
                )
                cache[resolved_path] = True
                return True
            if not succeeded:
                if _is_git_missing_path_error(stderr=stderr) and _git_commit_exists(
                    repo_root=repo_root,
                    ref=target_ref,
                ):
                    cache[resolved_path] = False
                    return False
                logger.warning(
                    msg="git show failed for runtime docstring check — failing closed",
                    extra={"file": relative_path, "ref": target_ref, "stderr": stderr.strip()},
                )
                cache[resolved_path] = True
                return True
            if not _is_git_regular_file_entry(
                repo_root=repo_root,
                ref=target_ref,
                relative_path=relative_path,
            ):
                logger.warning(
                    msg="Git path is not a regular file for runtime docstring check — failing closed",
                    extra={"file": relative_path, "ref": target_ref},
                )
                cache[resolved_path] = True
                return True
            source = stdout

        if resolved_path in changed_set and sources_by_file is not None and source is not None:
            sources_by_file.setdefault(resolved_path, {})["new"] = source

    if source is None:
        cache[resolved_path] = True
        return True

    tree = _parse_module(source=source, file_path=resolved_path)
    if tree is None:
        cache[resolved_path] = True
        return True

    uses_docstrings = _uses_runtime_docstrings(tree=tree)
    cache[resolved_path] = uses_docstrings
    return uses_docstrings


def _dependent_modules_use_runtime_docstrings(
    changed_file: Path,
    marked_tests: dict[str, MarkedTest],
    cache: dict[Path, bool],
    changed_set: set[Path],
    repo_root: Path,
    github_pr_info: dict[str, Any] | None,
    pr_head_ref: str | None,
    is_checkout: bool = False,
    sources_by_file: dict[Path, SourcesCache] | None = None,
    local_head_ref: str | None = None,
) -> bool:
    """Return whether any dependent module of ``changed_file`` reads docstrings.

    Args:
        changed_file: Changed Python file being analyzed.
        marked_tests: Mapping of test node IDs to ``MarkedTest`` metadata.
        cache: Per-run cache mapping resolved file paths to runtime docstring
            usage.
        changed_set: Set of changed file paths in the current analysis run.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API fetches.
        pr_head_ref: Optional PR head commit SHA.
        is_checkout: Whether the analyzer is running in checkout mode.
        sources_by_file: Optional per-file ``SourcesCache`` mapping shared with
            symbol/conftest extraction to avoid duplicate fetches.
        local_head_ref: Optional pinned local commit SHA; defaults to ``"HEAD"``.

    Returns:
        ``True`` if any dependent ``.py`` module (excluding ``changed_file``)
        reads docstrings at runtime or cannot be inspected.
    """
    resolved_changed = changed_file.resolve()
    resolved_changed_set = {path.resolve() for path in changed_set}
    dependent_modules: set[Path] = set()
    for marked_test in marked_tests.values():
        resolved_test_path = marked_test.file_path.resolve()
        resolved_deps = {dep.resolve() for dep in marked_test.dependencies | marked_test.plugin_dependencies}
        if resolved_changed in resolved_deps or resolved_test_path == resolved_changed:
            for candidate in {resolved_test_path} | resolved_deps:
                if candidate != resolved_changed and candidate.suffix == ".py":
                    dependent_modules.add(candidate)

    for dependent_path in dependent_modules:
        if _file_uses_runtime_docstrings(
            file_path=dependent_path,
            cache=cache,
            changed_set=resolved_changed_set,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            sources_by_file=sources_by_file,
            local_head_ref=local_head_ref,
        ):
            return True
    return False


def _is_dunder_attr(attr_name: str) -> bool:
    """Return whether ``attr_name`` is a dunder attribute name (``__...__``).

    Args:
        attr_name: Attribute identifier to check.

    Returns:
        ``True`` if ``attr_name`` starts and ends with ``__``.
    """
    return attr_name.startswith("__") and attr_name.endswith("__")


def _source_comment_and_blank_lines(source: str, file_path: Path | None = None) -> tuple[set[int], set[int]]:
    """Return standalone comment lines and verified non-token blank lines.

    Uses a single ``tokenize.generate_tokens`` pass over ``io.StringIO(source)``
    so lines inside multi-line string literals, PEP 701 f-strings, or PEP 750
    t-strings (including blank lines and comments inside interpolated ``{...}``
    expressions) carry string tokens and are excluded from both sets, and
    newline splitting matches ``tokenize`` line numbering exactly.

    Args:
        source: Python source text.
        file_path: File the source belongs to, for logging.

    Returns:
        Tuple ``(comment_lines, non_token_blank_lines)`` of 1-based line
        numbers, or ``(set(), set())`` when the source cannot be tokenized
        (fail-closed).
    """
    ignored_types = {
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
    template_start_types = {tokenize.FSTRING_START, tokenize.TSTRING_START}
    template_end_types = {tokenize.FSTRING_END, tokenize.TSTRING_END}
    types_per_line: dict[int, set[int]] = {}
    template_depth = 0
    template_start_line: int | None = None
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type in template_start_types:
                if template_depth == 0:
                    template_start_line = token.start[0]
                template_depth += 1
            if token.type in ignored_types:
                continue
            # A multi-line token (a triple-quoted string) covers every line it
            # spans, so no line inside it can be mistaken for a comment or blank line.
            end_line = token.end[0] - 1 if token.end[1] == 0 and token.end[0] > token.start[0] else token.end[0]
            for line_number in range(token.start[0], end_line + 1):
                types_per_line.setdefault(line_number, set()).add(token.type)
            if token.type in template_end_types and template_depth > 0:
                template_depth -= 1
                if template_depth == 0 and template_start_line is not None:
                    # Mark every line spanned by the outermost f-string/t-string
                    # (including blank lines and comments inside {...} expressions)
                    # as non-blank and non-comment.
                    for line_number in range(template_start_line, end_line + 1):
                        types_per_line.setdefault(line_number, set()).add(tokenize.STRING)
                    template_start_line = None
    except (tokenize.TokenError, IndentationError) as exc:  # fmt: skip
        logger.warning(
            msg="Error tokenizing source for standalone comments",
            extra={"file": str(file_path), "error": str(exc)},
        )
        return set(), set()
    if template_depth > 0:
        return set(), set()
    comment_lines = {
        line_number for line_number, token_types in types_per_line.items() if token_types == {tokenize.COMMENT}
    }
    blank_lines = {
        line_number
        for line_number, line_text in enumerate(io.StringIO(source), start=1)
        if line_number not in types_per_line and not line_text.strip()
    }
    return comment_lines, blank_lines


def _safe_type_checking_stmt_indices(body: list[ast.stmt], allow_orelse: bool = False) -> set[int]:
    """Return indices of top-level ``if TYPE_CHECKING:`` blocks proven inert at runtime.

    A statement at index ``idx`` in ``body`` is considered inert only when:
    - ``ImportVisitor._is_type_checking_guard(node=stmt)`` is ``True``,
    - ``stmt.orelse`` is empty unless ``allow_orelse=True`` (used when a caller
      only skips ``stmt.body`` and still visits ``stmt.orelse``),
    - for ``if TYPE_CHECKING:``, ``TYPE_CHECKING`` was imported earlier in
      ``body`` via ``from typing import TYPE_CHECKING`` or
      ``from typing_extensions import TYPE_CHECKING`` without being rebound,
      deleted, star-imported, declared ``global``, or mutated via module
      namespace dicts (``globals()``, module-level 0-arg ``vars()``/``locals()``,
      namespace aliases via subscript/``update``/``|=``/``__ior__``/``__setitem__``/
      ``setdefault``/``pop``/``__delitem__``/``clear``/``popitem``), ``exec(...)``,
      qualified ``builtins`` namespace/exec calls, or escaped/aliased namespace
      dicts or bound mutators (while keeping read-only ``globals().get(...)``
      and ``globals()["K"]`` loads eligible), and without ``typing`` or
      ``typing_extensions`` being aliased, escaped, or mutated (including via
      ``sys.modules``, ``from sys import modules``, chained ``*.sys.modules``,
      private/dunder ``sys._*`` attribute access such as ``sys._getframe``, or
      an escaped ``sys`` alias from ``import sys`` or ``from ... import sys``;
      public non-``_`` read-only ``sys`` attribute loads outside ``modules``
      such as ``sys.platform`` and ``sys.version_info`` remain eligible);
    - for ``if typing.TYPE_CHECKING:``, ``typing`` was imported earlier in
      ``body`` via ``import typing`` without being rebound, deleted,
      star-imported, declared ``global``, aliased/escaped outside direct
      non-dunder ``ast.Attribute(value=Name("typing"), ctx=Load)`` reads (such
      as ``t = typing``, ``import typing as t``, or ``setattr(typing, ...)``),
      or mutated via module namespace dicts, ``exec(...)``, or ``sys``
      (allowing only public non-``_`` read-only ``sys`` attribute loads outside
      ``modules``) anywhere in ``body``.

    Args:
        body: Sequence of statements (typically ``module.body``).
        allow_orelse: When ``True``, include top-level ``if TYPE_CHECKING:``
            statements that have an ``else``/``elif`` branch (for callers that
            skip only ``stmt.body`` and still inspect ``stmt.orelse``).

    Returns:
        Set of 0-based indices into ``body`` for safe top-level
        ``if TYPE_CHECKING:`` blocks.
    """
    type_checking_rebound = False
    typing_rebound = False
    sys_aliases: set[str] = {"sys"}
    imported_sys_aliases: set[str] = set()
    sys_modules_aliases: set[str] = set()
    builtins_aliases: set[str] = {"builtins", "__builtins__"}
    aliased_builtin_funcs: set[str] = set()
    namespace_dict_aliases: set[str] = set()

    for stmt in body:
        for walked_node in ast.walk(node=stmt):
            if isinstance(walked_node, ast.Import):
                for alias in walked_node.names:
                    root_module = alias.name.split(".")[0]
                    bound_name = alias.asname or root_module
                    if root_module == "sys":
                        sys_aliases.add(bound_name)
                        imported_sys_aliases.add(bound_name)
                    elif root_module == "builtins":
                        builtins_aliases.add(bound_name)
            elif isinstance(walked_node, ast.ImportFrom):
                if walked_node.level == 0 and walked_node.module == "sys":
                    for alias in walked_node.names:
                        if alias.name == "modules":
                            sys_modules_aliases.add(alias.asname or alias.name)
                elif walked_node.level == 0 and walked_node.module == "builtins":
                    for alias in walked_node.names:
                        if alias.name in {"exec", "globals", "vars", "locals"}:
                            bound_name = alias.asname or alias.name
                            if alias.name == "exec" or alias.asname is not None:
                                aliased_builtin_funcs.add(bound_name)
                for alias in walked_node.names:
                    if alias.name == "sys":
                        bound_name = alias.asname or alias.name
                        sys_aliases.add(bound_name)
                        imported_sys_aliases.add(bound_name)
                    elif alias.name == "builtins":
                        builtins_aliases.add(alias.asname or alias.name)

    def is_sys_value_expr(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in sys_aliases
        return isinstance(expr, ast.Attribute) and expr.attr == "sys"

    def is_builtins_expr(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in builtins_aliases
        return isinstance(expr, ast.Attribute) and expr.attr in {"builtins", "__builtins__"}

    def is_module_namespace_call(expr: ast.expr, *, in_nested_scope: bool) -> bool:
        if isinstance(expr, ast.Name) and expr.id in namespace_dict_aliases:
            return True
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and not expr.args and not expr.keywords:
            if expr.func.id == "globals":
                return True
            if expr.func.id in {"vars", "locals"} and not in_nested_scope:
                return True
        return False

    def record_sys_and_namespace_aliases(
        target_names: set[str],
        value_expr: ast.expr,
        *,
        in_nested_scope: bool,
    ) -> None:
        if is_sys_value_expr(expr=value_expr):
            sys_aliases.update(target_names)
            imported_sys_aliases.update(target_names)
        if is_builtins_expr(expr=value_expr):
            builtins_aliases.update(target_names)
        if is_module_namespace_call(expr=value_expr, in_nested_scope=in_nested_scope):
            namespace_dict_aliases.update(target_names)

    def collect_sys_and_namespace_aliases(node: ast.AST, *, in_nested_scope: bool) -> None:
        if isinstance(node, ast.Assign):
            assigned_names: set[str] = set()
            for target in node.targets:
                assigned_names.update(_binding_target_names(target=target))
            record_sys_and_namespace_aliases(
                target_names=assigned_names,
                value_expr=node.value,
                in_nested_scope=in_nested_scope,
            )
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            record_sys_and_namespace_aliases(
                target_names=_binding_target_names(target=node.target),
                value_expr=node.value,
                in_nested_scope=in_nested_scope,
            )
        elif isinstance(node, ast.NamedExpr):
            record_sys_and_namespace_aliases(
                target_names={node.target.id},
                value_expr=node.value,
                in_nested_scope=in_nested_scope,
            )

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for header_node in _iter_function_header_nodes(node=node):
                collect_sys_and_namespace_aliases(node=header_node, in_nested_scope=in_nested_scope)
            for stmt_node in node.body:
                collect_sys_and_namespace_aliases(node=stmt_node, in_nested_scope=True)
            return
        if isinstance(node, ast.ClassDef):
            class_header_nodes: list[ast.AST] = [
                *node.decorator_list,
                *node.bases,
                *node.keywords,
                *node.type_params,
            ]
            for header_node in class_header_nodes:
                collect_sys_and_namespace_aliases(node=header_node, in_nested_scope=in_nested_scope)
            for stmt_node in node.body:
                collect_sys_and_namespace_aliases(node=stmt_node, in_nested_scope=True)
            return
        if isinstance(node, ast.Lambda):
            for expr_node in (
                *node.args.defaults,
                *[kw_default for kw_default in node.args.kw_defaults if kw_default is not None],
            ):
                collect_sys_and_namespace_aliases(node=expr_node, in_nested_scope=in_nested_scope)
            collect_sys_and_namespace_aliases(node=node.body, in_nested_scope=True)
            return
        for ast_node in ast.iter_child_nodes(node=node):
            collect_sys_and_namespace_aliases(node=ast_node, in_nested_scope=in_nested_scope)

    prev_alias_total = -1
    while len(sys_aliases) + len(builtins_aliases) + len(namespace_dict_aliases) != prev_alias_total:
        prev_alias_total = len(sys_aliases) + len(builtins_aliases) + len(namespace_dict_aliases)
        for stmt in body:
            collect_sys_and_namespace_aliases(node=stmt, in_nested_scope=False)

    def mark_guard_key_rebound(key_name: str | None) -> None:
        nonlocal type_checking_rebound, typing_rebound
        if key_name is None:
            type_checking_rebound = True
            typing_rebound = True
        elif key_name == "TYPE_CHECKING":
            type_checking_rebound = True
        elif key_name == "typing":
            typing_rebound = True

    def inspect_namespace_target(target: ast.AST, *, in_nested_scope: bool) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                inspect_namespace_target(target=element, in_nested_scope=in_nested_scope)
            return
        if isinstance(target, ast.Starred):
            inspect_namespace_target(target=target.value, in_nested_scope=in_nested_scope)
            return
        if isinstance(target, ast.Subscript) and is_module_namespace_call(
            expr=target.value,
            in_nested_scope=in_nested_scope,
        ):
            if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
                mark_guard_key_rebound(key_name=target.slice.value)
            else:
                mark_guard_key_rebound(key_name=None)

    def mark_dict_keys_rebound(dict_expr: ast.expr) -> None:
        if isinstance(dict_expr, ast.Dict) and all(
            isinstance(dict_key, ast.Constant) and isinstance(dict_key.value, str) for dict_key in dict_expr.keys
        ):
            for dict_key in dict_expr.keys:
                if isinstance(dict_key, ast.Constant) and isinstance(dict_key.value, str):
                    mark_guard_key_rebound(key_name=dict_key.value)
        else:
            mark_guard_key_rebound(key_name=None)

    read_only_namespace_methods = {
        "get",
        "keys",
        "values",
        "items",
        "copy",
        "__contains__",
        "__len__",
        "__iter__",
        "__getitem__",
    }
    read_only_namespace_attrs = {"get", "keys", "values", "items", "copy"}

    def inspect_namespace_writes(
        node: ast.AST,
        *,
        in_nested_scope: bool,
        call_by_func_id: dict[int, ast.Call],
    ) -> None:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                inspect_namespace_target(target=target, in_nested_scope=in_nested_scope)
                if not isinstance(target, ast.Name) and is_module_namespace_call(
                    expr=node.value,
                    in_nested_scope=in_nested_scope,
                ):
                    mark_guard_key_rebound(key_name=None)
        elif isinstance(node, ast.AugAssign):
            inspect_namespace_target(target=node.target, in_nested_scope=in_nested_scope)
            if isinstance(node.target, ast.Name) and node.target.id in namespace_dict_aliases:
                if isinstance(node.op, ast.BitOr):
                    mark_dict_keys_rebound(dict_expr=node.value)
                else:
                    mark_guard_key_rebound(key_name=None)
        elif isinstance(node, ast.AnnAssign):
            inspect_namespace_target(target=node.target, in_nested_scope=in_nested_scope)
            if (
                node.value is not None
                and not isinstance(node.target, ast.Name)
                and is_module_namespace_call(expr=node.value, in_nested_scope=in_nested_scope)
            ):
                mark_guard_key_rebound(key_name=None)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                inspect_namespace_target(target=target, in_nested_scope=in_nested_scope)
        elif isinstance(node, (ast.Return, ast.Yield)) and node.value is not None:
            if is_module_namespace_call(expr=node.value, in_nested_scope=in_nested_scope):
                mark_guard_key_rebound(key_name=None)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id == "globals":
                parent_call = call_by_func_id.get(id(node))
                if parent_call is None or parent_call.args or parent_call.keywords:
                    mark_guard_key_rebound(key_name=None)
            elif node.id in {"vars", "locals"} and not in_nested_scope:
                if id(node) not in call_by_func_id:
                    mark_guard_key_rebound(key_name=None)
            elif node.id in aliased_builtin_funcs:
                mark_guard_key_rebound(key_name=None)
        elif isinstance(node, ast.Attribute):
            if is_builtins_expr(expr=node.value) and node.attr in {"exec", "globals", "vars", "locals"}:
                mark_guard_key_rebound(key_name=None)
            elif is_module_namespace_call(expr=node.value, in_nested_scope=in_nested_scope):
                if id(node) not in call_by_func_id and node.attr not in read_only_namespace_attrs:
                    mark_guard_key_rebound(key_name=None)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and (node.func.id == "exec" or node.func.id in aliased_builtin_funcs):
                mark_guard_key_rebound(key_name=None)
            elif (
                isinstance(node.func, ast.Attribute)
                and is_builtins_expr(expr=node.func.value)
                and node.func.attr in {"exec", "globals", "vars", "locals"}
            ):
                mark_guard_key_rebound(key_name=None)
            elif isinstance(node.func, ast.Attribute) and is_module_namespace_call(
                expr=node.func.value,
                in_nested_scope=in_nested_scope,
            ):
                if node.func.attr in {"__setitem__", "setdefault", "pop", "__delitem__"}:
                    if (
                        node.args
                        and not isinstance(node.args[0], ast.Starred)
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                        and (node.func.attr in {"setdefault", "pop"} or not node.keywords)
                    ):
                        mark_guard_key_rebound(key_name=node.args[0].value)
                    else:
                        mark_guard_key_rebound(key_name=None)
                elif node.func.attr == "update":
                    for keyword in node.keywords:
                        if keyword.arg is None:
                            mark_guard_key_rebound(key_name=None)
                        else:
                            mark_guard_key_rebound(key_name=keyword.arg)
                    for arg in node.args:
                        mark_dict_keys_rebound(dict_expr=arg)
                elif node.func.attr == "__ior__":
                    if len(node.args) == 1 and not node.keywords:
                        mark_dict_keys_rebound(dict_expr=node.args[0])
                    else:
                        mark_guard_key_rebound(key_name=None)
                elif node.func.attr not in read_only_namespace_methods:
                    mark_guard_key_rebound(key_name=None)

            call_arg_exprs: list[ast.expr] = [arg.value if isinstance(arg, ast.Starred) else arg for arg in node.args]
            call_arg_exprs.extend(keyword.value for keyword in node.keywords)
            if any(
                is_module_namespace_call(expr=arg_expr, in_nested_scope=in_nested_scope) for arg_expr in call_arg_exprs
            ):
                mark_guard_key_rebound(key_name=None)

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for default_expr in (
                *node.args.defaults,
                *[kw_default for kw_default in node.args.kw_defaults if kw_default is not None],
            ):
                if is_module_namespace_call(expr=default_expr, in_nested_scope=in_nested_scope):
                    mark_guard_key_rebound(key_name=None)
            for header_node in _iter_function_header_nodes(node=node):
                inspect_namespace_writes(
                    node=header_node,
                    in_nested_scope=in_nested_scope,
                    call_by_func_id=call_by_func_id,
                )
            for stmt_node in node.body:
                inspect_namespace_writes(
                    node=stmt_node,
                    in_nested_scope=True,
                    call_by_func_id=call_by_func_id,
                )
            return
        if isinstance(node, ast.ClassDef):
            class_header_nodes: list[ast.AST] = [
                *node.decorator_list,
                *node.bases,
                *node.keywords,
                *node.type_params,
            ]
            for header_node in class_header_nodes:
                inspect_namespace_writes(
                    node=header_node,
                    in_nested_scope=in_nested_scope,
                    call_by_func_id=call_by_func_id,
                )
            for stmt_node in node.body:
                inspect_namespace_writes(
                    node=stmt_node,
                    in_nested_scope=True,
                    call_by_func_id=call_by_func_id,
                )
            return
        if isinstance(node, ast.Lambda):
            for expr_node in (
                *node.args.defaults,
                *[kw_default for kw_default in node.args.kw_defaults if kw_default is not None],
            ):
                if is_module_namespace_call(expr=expr_node, in_nested_scope=in_nested_scope):
                    mark_guard_key_rebound(key_name=None)
                inspect_namespace_writes(
                    node=expr_node,
                    in_nested_scope=in_nested_scope,
                    call_by_func_id=call_by_func_id,
                )
            inspect_namespace_writes(
                node=node.body,
                in_nested_scope=True,
                call_by_func_id=call_by_func_id,
            )
            return
        for ast_node in ast.iter_child_nodes(node=node):
            inspect_namespace_writes(
                node=ast_node,
                in_nested_scope=in_nested_scope,
                call_by_func_id=call_by_func_id,
            )

    for stmt in body:
        if isinstance(stmt, ast.ImportFrom):
            if any(alias.name == "*" for alias in stmt.names):
                type_checking_rebound = True
                typing_rebound = True
                continue
            for alias in stmt.names:
                bound_name = alias.asname or alias.name
                if bound_name == "TYPE_CHECKING" and not (
                    stmt.level == 0 and stmt.module in {"typing", "typing_extensions"} and alias.name == "TYPE_CHECKING"
                ):
                    type_checking_rebound = True
                if bound_name == "typing":
                    typing_rebound = True
            continue
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                root_module = alias.name.split(".")[0]
                bound_name = alias.asname or root_module
                if bound_name == "TYPE_CHECKING":
                    type_checking_rebound = True
                if (bound_name == "typing" or root_module in {"typing", "typing_extensions"}) and not (
                    alias.name == "typing" and alias.asname in (None, "typing")
                ):
                    typing_rebound = True
            continue

        stmt_call_by_func_id = {
            id(walk_node.func): walk_node for walk_node in ast.walk(node=stmt) if isinstance(walk_node, ast.Call)
        }
        inspect_namespace_writes(node=stmt, in_nested_scope=False, call_by_func_id=stmt_call_by_func_id)
        bound_names = _bound_names_in_scope(statement=stmt)
        if "*" in bound_names:
            type_checking_rebound = True
            typing_rebound = True
        if "TYPE_CHECKING" in bound_names:
            type_checking_rebound = True
        if "typing" in bound_names:
            typing_rebound = True
        safe_typing_name_ids: set[int] = set()
        safe_sys_name_ids: set[int] = set()
        safe_attr_sys_ids: set[int] = set()
        for walked_node in ast.walk(node=stmt):
            if isinstance(walked_node, ast.Attribute) and isinstance(walked_node.value, ast.Name):
                if (
                    walked_node.value.id == "typing"
                    and isinstance(walked_node.ctx, ast.Load)
                    and not _is_dunder_attr(attr_name=walked_node.attr)
                ):
                    safe_typing_name_ids.add(id(walked_node.value))
                elif walked_node.value.id in sys_aliases:
                    if walked_node.attr == "modules" or walked_node.attr.startswith("_"):
                        typing_rebound = True
                    elif walked_node.value.id in imported_sys_aliases and isinstance(walked_node.ctx, ast.Load):
                        safe_sys_name_ids.add(id(walked_node.value))
            elif (
                isinstance(walked_node, ast.Attribute)
                and isinstance(walked_node.value, ast.Attribute)
                and walked_node.value.attr == "sys"
            ):
                if walked_node.attr == "modules" or walked_node.attr.startswith("_"):
                    typing_rebound = True
                elif isinstance(walked_node.ctx, ast.Load):
                    safe_attr_sys_ids.add(id(walked_node.value))
        for walked_node in ast.walk(node=stmt):
            if isinstance(walked_node, ast.Global):
                if "TYPE_CHECKING" in walked_node.names:
                    type_checking_rebound = True
                if "typing" in walked_node.names:
                    typing_rebound = True
            elif isinstance(walked_node, ast.Import):
                for alias in walked_node.names:
                    root_module = alias.name.split(".")[0]
                    bound_name = alias.asname or root_module
                    if bound_name == "TYPE_CHECKING":
                        type_checking_rebound = True
                    if bound_name == "typing" or root_module in {"typing", "typing_extensions"}:
                        typing_rebound = True
            elif isinstance(walked_node, ast.ImportFrom):
                if any(alias.name == "*" for alias in walked_node.names):
                    type_checking_rebound = True
                    typing_rebound = True
                else:
                    for alias in walked_node.names:
                        bound_name = alias.asname or alias.name
                        if bound_name == "TYPE_CHECKING":
                            type_checking_rebound = True
                        if bound_name == "typing" or alias.name in {"typing", "typing_extensions"}:
                            typing_rebound = True
            elif (
                isinstance(walked_node, ast.Attribute)
                and walked_node.attr == "sys"
                and id(walked_node) not in safe_attr_sys_ids
            ):
                typing_rebound = True
            elif isinstance(walked_node, ast.Name):
                if walked_node.id == "typing" and id(walked_node) not in safe_typing_name_ids:
                    typing_rebound = True
                elif walked_node.id in sys_modules_aliases:
                    typing_rebound = True
                elif walked_node.id in imported_sys_aliases and id(walked_node) not in safe_sys_name_ids:
                    typing_rebound = True

    if typing_rebound:
        type_checking_rebound = True

    seen_type_checking_import = False
    seen_typing_import = False
    safe_indices: set[int] = set()
    for index, stmt in enumerate(body):
        if isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module in {"typing", "typing_extensions"}:
            for alias in stmt.names:
                if alias.name == "TYPE_CHECKING" and (alias.asname or alias.name) == "TYPE_CHECKING":
                    seen_type_checking_import = True
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name == "typing" and (alias.asname is None or alias.asname == "typing"):
                    seen_typing_import = True
        elif (
            isinstance(stmt, ast.If)
            and (allow_orelse or not stmt.orelse)
            and ImportVisitor._is_type_checking_guard(node=stmt)
        ):
            if isinstance(stmt.test, ast.Name):
                if seen_type_checking_import and not type_checking_rebound:
                    safe_indices.add(index)
            elif seen_typing_import and not typing_rebound:
                safe_indices.add(index)
    return safe_indices


def _unsafe_type_checking_guard_dumps(module: ast.Module) -> list[str]:
    """Return AST dumps of top-level ``if TYPE_CHECKING:`` guards not proven inert.

    Comparing this list between old and new module revisions detects when a diff
    toggles the runtime safety status of an existing ``if TYPE_CHECKING:`` block
    (for example by adding or removing ``TYPE_CHECKING = True``) without editing
    lines inside the block itself.

    Args:
        module: Parsed module AST.

    Returns:
        Ordered list of ``ast.dump`` strings for every top-level
        ``if TYPE_CHECKING:`` / ``if typing.TYPE_CHECKING:`` statement in
        ``module.body`` whose index is not in ``_safe_type_checking_stmt_indices``.
    """
    safe_indices = _safe_type_checking_stmt_indices(body=module.body)
    return [
        ast.dump(node=stmt)
        for index, stmt in enumerate(module.body)
        if index not in safe_indices and isinstance(stmt, ast.If) and ImportVisitor._is_type_checking_guard(node=stmt)
    ]


def _type_checking_only_lines(module: ast.Module) -> set[int]:
    """Return 1-based line numbers covered by safe top-level ``if TYPE_CHECKING:`` blocks.

    A top-level ``if TYPE_CHECKING:`` block is included only when it has no
    ``else``/``elif`` branch and ``TYPE_CHECKING`` is imported via
    ``from typing import TYPE_CHECKING`` or
    ``from typing_extensions import TYPE_CHECKING`` without being rebound,
    deleted, star-imported, or declared ``global``, and without ``typing`` or
    ``typing_extensions`` being aliased, escaped, or mutated (including via
    ``sys.modules``, ``from sys import modules``, chained ``*.sys.modules``, or
    an escaped ``sys`` alias from ``import sys`` or ``from ... import sys``)
    anywhere in ``module.body``.  A top-level ``if typing.TYPE_CHECKING:`` block
    is included only when ``typing`` is imported via ``import typing`` without
    being rebound, aliased/escaped outside direct non-dunder attribute reads,
    or mutated (including via ``sys.modules`` or escaped ``sys`` aliases)
    anywhere in ``module.body``.

    Args:
        module: Parsed module AST.

    Returns:
        Set of 1-based line numbers spanned by safe top-level
        ``if TYPE_CHECKING:`` blocks.
    """
    safe_indices = _safe_type_checking_stmt_indices(body=module.body)
    type_checking_lines: set[int] = set()
    for index in safe_indices:
        stmt = module.body[index]
        end_line = stmt.end_lineno or stmt.lineno
        type_checking_lines.update(range(stmt.lineno, end_line + 1))
    return type_checking_lines


def _has_runtime_docstring_change(
    old_module: ast.Module | None,
    new_module: ast.Module | None,
    strip_docstrings: bool,
    changed_lines: set[int] | None = None,
    file_status: str | None = None,
    has_deletions: bool = False,
) -> bool:
    """Return whether a runtime-observable leading docstring changed and needs file-level fallback.

    When both ``old_module`` and ``new_module`` are available and
    ``strip_docstrings`` is ``False``:

    - If the module itself reads docstrings at runtime (for example
      ``DOCS = helper.__doc__``), any module, class, or function docstring
      change returns ``True`` so callers importing derived constants are
      flagged.
    - If the module itself does not read docstrings (stripping was disabled
      externally by a dependent module or a fail-closed read), only a leading
      module docstring change returns ``True``; modified function and class
      docstrings already remain in ``modified_symbols``, and brand-new unused
      definitions stay in ``new_symbols``.

    Returns ``False`` for comment-only, formatting-only, or non-docstring logic
    edits.

    Args:
        old_module: Parsed base module, or ``None`` when unavailable.
        new_module: Parsed new module, or ``None`` when unavailable.
        strip_docstrings: Whether docstrings may be ignored for this module pair.
        changed_lines: Optional 1-based changed line numbers on the new side,
            used when ``old_module`` is unavailable.
        file_status: Optional file status (e.g. ``"added"``, ``"removed"``).
        has_deletions: Whether the diff contains deleted lines, used when
            ``old_module`` is unavailable.

    Returns:
        ``True`` when ``strip_docstrings`` is ``False`` and a leading docstring
        changed (or may have been deleted) in a way requiring file-level
        fallback.
    """
    if strip_docstrings or file_status == "added":
        return False
    if old_module is not None and new_module is not None:
        old_docstrings = _collect_scope_docstrings(tree=old_module)
        new_docstrings = _collect_scope_docstrings(tree=new_module)
        if _uses_runtime_docstrings(tree=old_module) or _uses_runtime_docstrings(tree=new_module):
            return old_docstrings != new_docstrings
        return old_docstrings.get(("<module>",)) != new_docstrings.get(("<module>",))
    if old_module is not None and new_module is None:
        return bool(_collect_scope_docstrings(tree=old_module))
    if old_module is None and new_module is not None:
        if has_deletions:
            return True
        if changed_lines:
            for node in ast.walk(new_module):
                if (
                    isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    first_stmt = node.body[0]
                    doc_start = first_stmt.lineno
                    doc_end = first_stmt.end_lineno or first_stmt.lineno
                    if any(doc_start <= line_num <= doc_end for line_num in changed_lines):
                        return True
    return False


def _module_docstring_range(module: ast.Module | None) -> tuple[int, int] | None:
    """Return the line range of a module's leading docstring.

    Args:
        module: Parsed module, or None when the source is unavailable.

    Returns:
        ``(lineno, end_lineno)`` of the first statement when it is a plain
        string constant, otherwise None.  A docstring sharing its line with
        further statements is not pure.
    """
    if module is None or not module.body:
        return None
    first_statement = module.body[0]
    if not (
        isinstance(first_statement, ast.Expr)
        and isinstance(first_statement.value, ast.Constant)
        and isinstance(first_statement.value.value, str)
    ):
        return None
    end_lineno = first_statement.end_lineno or first_statement.lineno
    if len(module.body) > 1:
        end_lineno = min(end_lineno, module.body[1].lineno - 1)
    if end_lineno < first_statement.lineno:
        return None
    return first_statement.lineno, end_lineno


def _strip_leading_docstrings(tree: ast.AST) -> ast.AST:
    """Return a deep copy of a tree without genuine leading docstrings.

    Only the first statement of a module, class, function, or async function is
    stripped, and only when it is a plain string constant.  Later string
    expressions, assignments of a long SQL literal and returns keep their
    value.

    Args:
        tree: Parsed node to copy and normalize.

    Returns:
        The normalized copy; the input tree is never mutated.
    """
    normalized = copy.deepcopy(tree)
    for node in ast.walk(normalized):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.body:
            continue
        first_statement = node.body[0]
        if (
            isinstance(first_statement, ast.Expr)
            and isinstance(first_statement.value, ast.Constant)
            and isinstance(first_statement.value.value, str)
        ):
            del node.body[0]
    return normalized


def _behavioral_ast_dump(tree: ast.AST, strip_docstrings: bool) -> str:
    """Return an attribute-free AST dump for behavioural comparison.

    Dropping attributes removes line and column numbers, so comments, blank
    lines and formatting cannot make two otherwise equal trees look different.
    For an ``ast.Module``, safe top-level ``if TYPE_CHECKING:`` blocks (with no
    ``else`` branch and an un-rebound ``typing``/``typing_extensions`` guard)
    are also omitted because they never execute at runtime.

    Args:
        tree: Parsed node to dump.
        strip_docstrings: Whether to compare without leading docstrings.

    Returns:
        Normalized AST dump string.
    """
    normalized = _strip_leading_docstrings(tree=tree) if strip_docstrings else tree
    if isinstance(normalized, ast.Module):
        safe_tc_indices = _safe_type_checking_stmt_indices(body=normalized.body)
        if safe_tc_indices:
            if normalized is tree:
                normalized = copy.copy(normalized)
            normalized.body = [stmt for index, stmt in enumerate(normalized.body) if index not in safe_tc_indices]
    return ast.dump(node=normalized, include_attributes=False)


def _nodes_behaviorally_equal(old_node: ast.AST, new_node: ast.AST, strip_docstrings: bool) -> bool:
    """Return whether two parsed nodes behave the same.

    Args:
        old_node: Node from the base version.
        new_node: Node from the new version.
        strip_docstrings: Whether to compare without leading docstrings.  The
            caller decides this per module, because a docstring read anywhere
            in the module makes every docstring behavioural.

    Returns:
        True when the nodes differ only in comments, blank lines, formatting,
        or docstrings.
    """
    return _behavioral_ast_dump(tree=old_node, strip_docstrings=strip_docstrings) == _behavioral_ast_dump(
        tree=new_node,
        strip_docstrings=strip_docstrings,
    )


def _top_level_definition_name(node: ast.stmt) -> str | None:
    """Return the single name a statement binds as a definition, if any.

    Only statements that bind exactly one name and can be matched one-to-one
    between two versions qualify: function/class definitions, single-target
    ``Assign`` and ``AnnAssign``.  ``AnnAssign`` is included although a bare
    ``x: int`` annotation binds no runtime name, so that an annotation edit
    stays behavioural instead of looking inert.  Every other statement —
    imports, tuple/list/starred unpacking, augmented assignment, ``del``, and
    compound statements — yields ``None`` and is tracked through
    ``_bound_names_in_scope`` instead.

    Args:
        node: Top-level statement.

    Returns:
        The defined name for function/class definitions and single-target
        assignments or annotated assignments, otherwise None.
    """
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name
    if isinstance(node, ast.Assign):
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            return node.targets[0].id
        return None
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    return None


def _target_names(target: ast.AST) -> set[str]:
    """Return every name an assignment, mutation, or deletion target touches.

    Args:
        target: Assignment target or deletion target expression.

    Returns:
        The names the target binds or mutates.  Attribute and subscript targets
        yield their base variable names — ``obj.attr`` yields ``obj`` and
        ``items[idx]`` yields ``items`` without descending into ``idx`` —
        because the statement mutates the container rather than its index.
    """
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for element in target.elts:
            names.update(_target_names(target=element))
        return names
    if isinstance(target, (ast.Starred, ast.Attribute, ast.Subscript)):
        return _target_names(target=target.value)
    return set()


def _iter_scope_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Iterate a node and the nodes nested in it that share its scope.

    A nested function, class, or lambda is yielded itself — its name binds in
    this scope — but its body is not entered, because the names it binds are
    local to it.  Its decorators, defaults, annotations, and base classes still
    run where it is defined, so those are walked.  Comprehension targets are
    local to the comprehension, yet a ``:=`` inside one binds in the enclosing
    scope, so expression children are always walked.  ``except`` handlers and
    ``match`` cases are not ``ast.stmt`` nodes although they hold statements of
    this scope, and are walked like any other child.

    Args:
        node: Node to iterate.

    Yields:
        The node itself and every node nested in it in the same scope, except
        the body of a nested function, class, or lambda.
    """
    yield node
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        # Decorators, defaults, annotations, and bases run in this scope; the body does not.
        for field_name, value in ast.iter_fields(node):
            if field_name == "body":
                continue
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST):
                    yield from _iter_scope_nodes(node=child)
        return
    for child in ast.iter_child_nodes(node):
        yield from _iter_scope_nodes(node=child)


def _iter_scope_statements(statement: ast.stmt) -> Iterator[ast.stmt]:
    """Iterate a statement and the statements nested in it, staying in scope.

    ``except`` handlers and ``match`` cases are not ``ast.stmt`` nodes, so
    looking only at statement children would skip their bodies entirely; their
    statements are yielded here as well.  A nested function or class body is
    skipped: the names it binds are local to it and cannot shadow a binding of
    the enclosing scope.

    Args:
        statement: Statement to iterate.

    Yields:
        The statement itself and every statement nested in it in the same
        scope, except those inside a nested function, class, or lambda.
    """
    for node in _iter_scope_nodes(node=statement):
        if isinstance(node, ast.stmt):
            yield node


def _bound_names_in_scope(statement: ast.stmt) -> set[str]:
    """Return every name a statement binds, mutates, or deletes in its scope.

    More than assignment binds a name: a ``for``/``with`` target, an
    ``except ... as name``, a capture in a ``case`` pattern, and a ``:=``
    expression all bind it.  A ``:=`` binds in this scope even inside a
    comprehension, whose own targets stay local to it.

    Args:
        statement: Statement to inspect.

    Returns:
        The bound/mutated/deleted names, including those of statements nested in
        a compound statement but never those inside a nested function or class.
        A star import returns ``{"*"}`` because it binds names that cannot be
        determined statically.
    """
    names: set[str] = set()
    for node in _iter_scope_statements(statement=statement):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            names.update(_target_names(target=node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    names.update(_target_names(target=item.optional_vars))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    return {"*"}
                names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_target_names(target=target))
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            names.update(_target_names(target=node.target))
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                names.update(_target_names(target=target))
        elif isinstance(node, ast.TypeAlias):
            names.update(_target_names(target=node.name))
    # Handlers, ``case`` captures, and ``:=`` targets bind names too but are not
    # statements, so they are collected from the node walk.
    for scope_node in _iter_scope_nodes(node=statement):
        if isinstance(scope_node, ast.ExceptHandler):
            if isinstance(scope_node.name, str):
                names.add(scope_node.name)
        elif isinstance(scope_node, (ast.MatchAs, ast.MatchStar)):
            if scope_node.name is not None:
                names.add(scope_node.name)
        elif isinstance(scope_node, ast.MatchMapping):
            if scope_node.rest is not None:
                names.add(scope_node.rest)
        elif isinstance(scope_node, ast.NamedExpr):
            names.add(scope_node.target.id)
    return names


def _build_unambiguous_definition_nodes(body: list[ast.stmt]) -> dict[str, ast.AST]:
    """Map definition names to nodes, keeping only names bound exactly once.

    Every statement of the body is inspected, not only plain definitions: an
    import, an augmented assignment, a ``del``, a destructuring or multi-target
    assignment, a ``for``/``with`` target, an ``except ... as name``, a ``case``
    capture, a ``:=`` expression, or any binding inside a compound statement
    (``if``/``for``/``while``/``with``/``try``/``match``) also owns the names it
    binds.  A name bound, mutated, or deleted by more than one statement stays
    out of the map, as does one touched by a statement that is not a single
    definition: the analyzer cannot prove which binding a change reached, so
    callers keep that name conservatively flagged.  A star import anywhere in
    the body makes the whole body ambiguous.  Safe top-level
    ``if TYPE_CHECKING:`` blocks (as proven by
    ``_safe_type_checking_stmt_indices``) are omitted because they do not
    execute or bind names at runtime.

    Args:
        body: Module or class body statements.

    Returns:
        Name to definition node for every name bound by exactly one definition
        statement; empty when the body contains a star import.
    """
    nodes: dict[str, ast.AST] = {}
    binding_counts: dict[str, int] = {}
    safe_tc_indices = _safe_type_checking_stmt_indices(body=body)
    for index, statement in enumerate(body):
        if index in safe_tc_indices:
            continue
        definition_name = _top_level_definition_name(node=statement)
        # The value of a single-target assignment can still bind another name
        # through ``:=``, so every binding of the statement counts.
        bound_names = _bound_names_in_scope(statement=statement)
        if definition_name is not None:
            bound_names.add(definition_name)
        if "*" in bound_names:
            # A star import rebinds arbitrary names in this scope.
            return {}
        for bound_name in bound_names:
            binding_counts[bound_name] = binding_counts.get(bound_name, 0) + 1
        if definition_name is not None:
            # A duplicate definition overwrites the earlier one, as Python does.
            nodes[definition_name] = statement
    return {name: node for name, node in nodes.items() if binding_counts.get(name) == 1}


def _build_class_nodes(module: ast.Module | None) -> dict[str, ast.ClassDef]:
    """Map unambiguous top-level class names to their class nodes.

    Args:
        module: Parsed module, or None when the source is unavailable.

    Returns:
        Class name to class node for every class bound once.  Empty when
        ``module`` is None, so no member can be proven unchanged.
    """
    if module is None:
        return {}
    return {
        name: node
        for name, node in _build_unambiguous_definition_nodes(body=module.body).items()
        if isinstance(node, ast.ClassDef)
    }


def _is_bare_string_statement(statement: ast.stmt) -> bool:
    """Return whether ``statement`` is a standalone string-constant expression.

    In Python only ``body[0]`` of a module, class, or function sets ``__doc__``;
    any standalone string-constant expression at index ``>= 1`` compiles to zero
    bytecode and has zero runtime effect.

    Args:
        statement: AST statement to inspect.

    Returns:
        ``True`` when ``statement`` is ``ast.Expr(value=ast.Constant(value=str))``.
    """
    return (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str)
    )


def _statement_skeleton(
    body: list[ast.stmt],
    definition_nodes: dict[str, ast.AST],
    strip_docstrings: bool = False,
) -> list[tuple[str, str]]:
    """Return the ordered identity of a body's statements.

    A statement is identified by the name it defines when it is the unambiguous
    definition of that name, and by its normalized AST otherwise, so moving any
    statement relative to another is visible.  Safe top-level
    ``if TYPE_CHECKING:`` blocks (as proven by
    ``_safe_type_checking_stmt_indices``) and non-leading bare string-constant
    expressions (index ``>= 1``) execute no runtime code and are always
    omitted; the leading docstring at index ``0`` is omitted only when
    ``strip_docstrings`` is ``True``.

    Args:
        body: Body statements in source order.
        definition_nodes: Name to unambiguous definition node, as returned for
            the same body by ``_build_unambiguous_definition_nodes``.
        strip_docstrings: When ``True`` and ``body`` begins with a leading
            string-literal docstring, omit that leading statement so editing,
            adding, or removing a strippable docstring does not look like an
            unmatched executable statement.

    Returns:
        One ``("def", name)`` or ``("other", dump)`` item per statement.
    """
    safe_tc_indices = _safe_type_checking_stmt_indices(body=body)
    skeleton: list[tuple[str, str]] = []
    for index, statement in enumerate(body):
        if index in safe_tc_indices:
            continue
        if _is_bare_string_statement(statement=statement) and (index > 0 or strip_docstrings):
            continue
        name = _top_level_definition_name(node=statement)
        if name is not None and definition_nodes.get(name) is statement:
            skeleton.append(("def", name))
        else:
            skeleton.append(("other", ast.dump(node=statement, include_attributes=False)))
    return skeleton


def _is_hash_pure_constant(expr: ast.expr) -> bool:
    """Return whether an expression can be hashed without user-defined side effects.

    Args:
        expr: AST expression used as a set element or dict key.

    Returns:
        ``True`` only for ``ast.Constant`` or ``ast.Tuple`` of hash-pure
        constant elements.
    """
    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.Tuple):
        return all(_is_hash_pure_constant(expr=element) for element in expr.elts)
    return False


def _is_pure_definition_expr(expr: ast.expr) -> bool:
    """Return whether a function default or annotation expression is side-effect-free.

    Args:
        expr: Default value or type annotation AST expression.

    Returns:
        ``True`` only for literal constants, bare names, tuple/list literals of
        pure expressions, set literals of hash-pure constants, and dict
        literals with hash-pure constant keys and pure values.
    """
    if isinstance(expr, (ast.Constant, ast.Name)):
        return True
    if isinstance(expr, (ast.Tuple, ast.List)):
        return all(_is_pure_definition_expr(expr=element) for element in expr.elts)
    if isinstance(expr, ast.Set):
        return all(_is_hash_pure_constant(expr=element) for element in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(key is not None and _is_hash_pure_constant(expr=key) for key in expr.keys) and all(
            _is_pure_definition_expr(expr=value) for value in expr.values
        )
    return False


def _is_effect_free_unmatched_definition(node: ast.AST) -> bool:
    """Return whether an unmatched definition has no definition-time side effects.

    Only undecorated, non-generic function definitions whose name does not
    shadow a Python builtin and whose defaults and annotations consist solely
    of literal constants, bare names, or container literals (tuple/list
    literals of pure expressions, set literals of hash-pure constants, and
    dict literals with hash-pure constant keys and pure values) qualify.
    Assignments, classes, decorated functions, functions with generic
    ``type_params``, and defaults or annotations containing calls, subscripts,
    attribute chains, or ``|`` operators return ``False``.

    Args:
        node: Unmatched top-level or class-body definition AST node.

    Returns:
        ``True`` when defining or removing ``node`` cannot execute arbitrary
        definition-time side effects or shadow a builtin for sibling code.
    """
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    if node.decorator_list or node.type_params or node.name in _BUILTIN_NAMES:
        return False

    expressions: list[ast.expr] = list(node.args.defaults)
    expressions.extend(default for default in node.args.kw_defaults if default is not None)
    for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
        if arg.annotation is not None:
            expressions.append(arg.annotation)
    if node.args.vararg is not None and node.args.vararg.annotation is not None:
        expressions.append(node.args.vararg.annotation)
    if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
        expressions.append(node.args.kwarg.annotation)
    if node.returns is not None:
        expressions.append(node.returns)

    return all(_is_pure_definition_expr(expr=expr) for expr in expressions)


def _definition_order_preserved(
    old_body: list[ast.stmt],
    new_body: list[ast.stmt],
    old_nodes: dict[str, ast.AST],
    new_nodes: dict[str, ast.AST],
    strip_docstrings: bool = False,
) -> bool:
    """Return whether the statements shared by two bodies keep their order.

    Reordering statements can change behaviour without changing any individual
    AST, so a name whose definition moved relative to another definition or to
    any executable statement must not be filtered out.  Any unmatched
    non-definition statement (such as an edited, added, or deleted import,
    call, control-flow block, or ambiguous rebinding) or any unmatched
    definition that may have definition-time side effects also makes execution
    order uncertain and returns ``False``.

    Args:
        old_body: Base version body statements.
        new_body: New version body statements.
        old_nodes: Name to unambiguous definition node of ``old_body``.
        new_nodes: Name to unambiguous definition node of ``new_body``.
        strip_docstrings: Whether a leading module/class docstring may be
            ignored when building statement skeletons.

    Returns:
        True when every shared statement appears in the same relative order,
        the sequence of non-definition statements is unchanged, and every
        unmatched definition is effect-free.
    """
    old_skeleton = _statement_skeleton(body=old_body, definition_nodes=old_nodes, strip_docstrings=strip_docstrings)
    new_skeleton = _statement_skeleton(body=new_body, definition_nodes=new_nodes, strip_docstrings=strip_docstrings)
    shared = Counter(old_skeleton) & Counter(new_skeleton)
    # ``Counter.elements()`` groups duplicates, so the shared items are taken
    # from each skeleton in source order instead: ``[tick(), TIMEOUT = 30,
    # tick()]`` must not look like ``[tick(), tick(), TIMEOUT = 30]``.
    if _shared_in_source_order(skeleton=old_skeleton, shared=shared) != _shared_in_source_order(
        skeleton=new_skeleton, shared=shared
    ):
        return False
    old_other = [item for item in old_skeleton if item[0] == "other"]
    new_other = [item for item in new_skeleton if item[0] == "other"]
    if old_other != new_other:
        return False
    for name in old_nodes.keys() - new_nodes.keys():
        if not _is_effect_free_unmatched_definition(node=old_nodes[name]):
            return False
    for name in new_nodes.keys() - old_nodes.keys():
        if not _is_effect_free_unmatched_definition(node=new_nodes[name]):
            return False
    return True


def _shared_in_source_order(
    skeleton: list[tuple[str, str]],
    shared: Counter[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Return the items of a skeleton that are also in ``shared``, in source order.

    Args:
        skeleton: Ordered statement identity, as returned by
            ``_statement_skeleton``.
        shared: Item counts present in both skeletons.

    Returns:
        The shared items in the order they appear in ``skeleton``.
    """
    remaining = shared.copy()
    ordered: list[tuple[str, str]] = []
    for item in skeleton:
        if remaining[item] > 0:
            ordered.append(item)
            remaining[item] -= 1
    return ordered


def _collect_loaded_names(node: ast.AST) -> set[str]:
    """Collect identifiers referenced by ``ast.Name`` load nodes within ``node``.

    Args:
        node: AST node to walk.

    Returns:
        Set of ``ast.Name.id`` values with ``ast.Load`` context.
    """
    return {
        child.id for child in ast.walk(node=node) if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
    }


def _definition_time_referenced_names(node: ast.AST) -> set[str]:
    """Return loaded variable names evaluated when ``node`` is defined.

    Args:
        node: Definition AST node (function, class, or assignment).

    Returns:
        Set of loaded ``ast.Name`` identifiers referenced by definition-time
        expressions of ``node``.  Function bodies are excluded because they
        execute on call rather than at definition time.  Class-body references
        are expanded transitively through class-local helpers.
    """
    referenced: set[str] = set()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        expressions: list[ast.AST] = list(node.decorator_list)
        expressions.extend(node.args.defaults)
        expressions.extend(default for default in node.args.kw_defaults if default is not None)
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.annotation is not None:
                expressions.append(arg.annotation)
        if node.args.vararg is not None and node.args.vararg.annotation is not None:
            expressions.append(node.args.vararg.annotation)
        if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
            expressions.append(node.args.kwarg.annotation)
        if node.returns is not None:
            expressions.append(node.returns)
        expressions.extend(node.type_params)
        for expr in expressions:
            referenced.update(_collect_loaded_names(node=expr))
    elif isinstance(node, ast.ClassDef):
        class_expressions: list[ast.AST] = list(node.decorator_list)
        class_expressions.extend(node.bases)
        class_expressions.extend(keyword.value for keyword in node.keywords)
        class_expressions.extend(node.type_params)
        for expr in class_expressions:
            referenced.update(_collect_loaded_names(node=expr))
        body_referenced: set[str] = set()
        for body_stmt in node.body:
            if isinstance(body_stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                body_referenced.update(_definition_time_referenced_names(node=body_stmt))
            else:
                body_referenced.update(_collect_referenced_and_mutated_names(node=body_stmt))
        referenced.update(
            _transitive_referenced_names(
                seed_names=body_referenced,
                refs_by_name=_build_body_refs_by_name(body=node.body),
            )
        )
    elif isinstance(node, ast.Assign):
        referenced.update(_collect_loaded_names(node=node.value))
    elif isinstance(node, ast.AnnAssign):
        referenced.update(_collect_loaded_names(node=node.annotation))
        if node.value is not None:
            referenced.update(_collect_loaded_names(node=node.value))
    return referenced


def _definition_time_side_effect_names(node: ast.AST) -> set[str]:
    """Return loaded variable names from expressions that may have definition-time side effects.

    Unlike ``_definition_time_referenced_names``, omits pure side-effect-free
    defaults, pure assignment values, pure type annotations, and pure function
    type parameter expressions so editing a binding does not poison shared
    unmutated names for subsequent definitions.  Class-body side-effect
    references are expanded transitively through class-local helpers.

    Args:
        node: Definition AST node (function, class, or assignment).

    Returns:
        Set of loaded ``ast.Name`` identifiers referenced by definition-time
        expressions of ``node`` that can execute side effects.
    """
    referenced: set[str] = set()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for decorator in node.decorator_list:
            referenced.update(_collect_loaded_names(node=decorator))
        default_expressions: list[ast.expr] = list(node.args.defaults)
        default_expressions.extend(default for default in node.args.kw_defaults if default is not None)
        for default_expr in default_expressions:
            if not _is_pure_definition_expr(expr=default_expr):
                referenced.update(_collect_loaded_names(node=default_expr))
        annotation_expressions: list[ast.expr] = [
            arg.annotation
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            if arg.annotation is not None
        ]
        if node.args.vararg is not None and node.args.vararg.annotation is not None:
            annotation_expressions.append(node.args.vararg.annotation)
        if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
            annotation_expressions.append(node.args.kwarg.annotation)
        if node.returns is not None:
            annotation_expressions.append(node.returns)
        for annotation_expr in annotation_expressions:
            if not _is_pure_definition_expr(expr=annotation_expr):
                referenced.update(_collect_loaded_names(node=annotation_expr))
        for type_param in node.type_params:
            for child_node in ast.iter_child_nodes(type_param):
                if isinstance(child_node, ast.expr) and not _is_pure_definition_expr(expr=child_node):
                    referenced.update(_collect_loaded_names(node=child_node))
    elif isinstance(node, ast.ClassDef):
        class_expressions: list[ast.AST] = list(node.decorator_list)
        class_expressions.extend(node.bases)
        class_expressions.extend(keyword.value for keyword in node.keywords)
        class_expressions.extend(node.type_params)
        for expr in class_expressions:
            referenced.update(_collect_loaded_names(node=expr))
        body_referenced: set[str] = set()
        for body_stmt in node.body:
            if (
                isinstance(body_stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                or _top_level_definition_name(node=body_stmt) is not None
            ):
                body_referenced.update(_definition_time_side_effect_names(node=body_stmt))
            else:
                body_referenced.update(_collect_referenced_and_mutated_names(node=body_stmt))
        referenced.update(
            _transitive_referenced_names(
                seed_names=body_referenced,
                refs_by_name=_build_body_refs_by_name(body=node.body),
            )
        )
    elif isinstance(node, ast.Assign):
        if not _is_pure_definition_expr(expr=node.value):
            referenced.update(_collect_loaded_names(node=node.value))
    elif isinstance(node, ast.AnnAssign):
        if not _is_pure_definition_expr(expr=node.annotation):
            referenced.update(_collect_loaded_names(node=node.annotation))
        if node.value is not None and not _is_pure_definition_expr(expr=node.value):
            referenced.update(_collect_loaded_names(node=node.value))
    return referenced


def _function_definition_time_header_changed(old_node: ast.AST | None, new_node: ast.AST) -> bool:
    """Return whether a function's definition-time header differs between revisions.

    Compares decorators, defaults, keyword-only defaults, parameter and return
    annotations, and type parameters via attribute-free AST dumps while
    ignoring the function body.

    Args:
        old_node: Base revision AST node, or ``None`` when newly added.
        new_node: New revision AST node.

    Returns:
        ``True`` if ``old_node`` is missing, has a different AST node type than
        ``new_node``, or any definition-time header expression differs.
    """
    if not isinstance(new_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return True
    if not isinstance(old_node, (ast.FunctionDef, ast.AsyncFunctionDef)) or type(old_node) is not type(new_node):
        return True

    def _header_key(
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> tuple[
        list[str],
        list[str],
        list[tuple[str, str]],
        list[tuple[str, str]],
        str | None,
        list[str],
    ]:
        annotations: list[tuple[str, str]] = [
            (arg.arg, _behavioral_ast_dump(tree=arg.annotation, strip_docstrings=False))
            for arg in (*func_node.args.posonlyargs, *func_node.args.args, *func_node.args.kwonlyargs)
            if arg.annotation is not None
        ]
        if func_node.args.vararg is not None and func_node.args.vararg.annotation is not None:
            annotations.append((
                f"*{func_node.args.vararg.arg}",
                _behavioral_ast_dump(tree=func_node.args.vararg.annotation, strip_docstrings=False),
            ))
        if func_node.args.kwarg is not None and func_node.args.kwarg.annotation is not None:
            annotations.append((
                f"**{func_node.args.kwarg.arg}",
                _behavioral_ast_dump(tree=func_node.args.kwarg.annotation, strip_docstrings=False),
            ))
        return (
            [_behavioral_ast_dump(tree=expr, strip_docstrings=False) for expr in func_node.decorator_list],
            [_behavioral_ast_dump(tree=expr, strip_docstrings=False) for expr in func_node.args.defaults],
            [
                (arg.arg, _behavioral_ast_dump(tree=default, strip_docstrings=False))
                for arg, default in zip(func_node.args.kwonlyargs, func_node.args.kw_defaults, strict=True)
                if default is not None
            ],
            annotations,
            _behavioral_ast_dump(tree=func_node.returns, strip_docstrings=False)
            if func_node.returns is not None
            else None,
            [_behavioral_ast_dump(tree=param, strip_docstrings=False) for param in func_node.type_params],
        )

    return _header_key(func_node=old_node) != _header_key(func_node=new_node)


def _transitive_referenced_names(seed_names: set[str], refs_by_name: dict[str, set[str]]) -> set[str]:
    """Return all identifier names transitively reachable from ``seed_names``.

    Performs a worklist traversal from ``seed_names`` through ``refs_by_name``,
    handling cycles cleanly so definition-time calls into local helpers follow
    indirect references to earlier bindings.

    Args:
        seed_names: Initial identifier names directly referenced.
        refs_by_name: Mapping from defined symbol name to identifier names
            loaded within that symbol's statement.

    Returns:
        Set containing ``seed_names`` and every identifier transitively
        referenced through ``refs_by_name``.
    """
    visited: set[str] = set()
    worklist = list(seed_names)
    while worklist:
        current_name = worklist.pop()
        if current_name in visited:
            continue
        visited.add(current_name)
        worklist.extend(refs_by_name.get(current_name, set()) - visited)
    return visited


def _collect_referenced_and_mutated_names(node: ast.AST) -> set[str]:
    """Collect loaded, ``global``/``nonlocal``-declared, and augmented-assigned names.

    Args:
        node: AST node to walk.

    Returns:
        Set of identifier names loaded by ``node``, declared via ``global`` or
        ``nonlocal`` inside ``node``, or mutated via plain-name ``AugAssign``
        inside ``node``.
    """
    names = _collect_loaded_names(node=node)
    for child in ast.walk(node=node):
        if isinstance(child, (ast.Global, ast.Nonlocal)):
            names.update(child.names)
        elif isinstance(child, ast.AugAssign) and isinstance(child.target, ast.Name):
            names.add(child.target.id)
    return names


def _collect_local_non_import_bound_names(body: Sequence[ast.stmt]) -> set[str]:
    """Collect non-star names bound in ``body`` by non-import statements.

    Args:
        body: Sequence of AST statements from a module or class body.

    Returns:
        Set of bound names from all non-``Import``/non-``ImportFrom``
        statements and compound headers in ``body``, excluding ``"*"``.
    """
    names: set[str] = set()
    for item in _iter_module_scope_statements(body=body):
        if not isinstance(item, ast.stmt):
            header_bound_names, _ = item
            names.update(header_bound_names - {"*"})
        elif not isinstance(item, (ast.Import, ast.ImportFrom)):
            names.update(_bound_names_in_scope(statement=item) - {"*"})
    return names


def _build_body_refs_by_name(body: Sequence[ast.stmt]) -> dict[str, set[str]]:
    """Map each bound symbol name in ``body`` to the identifier names its statement references.

    Walks ``body`` in execution order via ``_iter_module_scope_statements``,
    covering compound headers, definitions, and non-import binding statements
    (including unpacking assignments, augmented assignments, and annotated
    assignments).

    Args:
        body: Sequence of AST statements from a module or class body.

    Returns:
        Mapping from bound symbol name to identifier names referenced or
        mutated within that symbol's statement or compound header.
    """
    refs_by_name: dict[str, set[str]] = {}
    for item in _iter_module_scope_statements(body=body):
        if not isinstance(item, ast.stmt):
            header_bound_names, header_exprs = item
            header_refs: set[str] = set()
            for header_expr in header_exprs:
                header_refs.update(_collect_referenced_and_mutated_names(node=header_expr))
            for bound_name in header_bound_names - {"*"}:
                refs_by_name.setdefault(bound_name, set()).update(header_refs)
            continue
        stmt = item
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stmt_refs = _collect_referenced_and_mutated_names(node=stmt)
            bound_names = (_bound_names_in_scope(statement=stmt) | {stmt.name}) - {"*"}
            for bound_name in bound_names:
                refs_by_name.setdefault(bound_name, set()).update(stmt_refs)
        elif not isinstance(stmt, (ast.Import, ast.ImportFrom)):
            stmt_refs = _collect_referenced_and_mutated_names(node=stmt)
            for bound_name in _bound_names_in_scope(statement=stmt) - {"*"}:
                refs_by_name.setdefault(bound_name, set()).update(stmt_refs)
    return refs_by_name


def _definition_side_effect_taint_names(
    stmt: ast.stmt | None,
    old_node: ast.AST | None,
    invalidated_by_prior: bool,
    new_refs_by_name: dict[str, set[str]],
    old_refs_by_name: dict[str, set[str]],
    local_defined_names: set[str],
    unshadowed_builtins: frozenset[str],
) -> set[str]:
    """Return names tainted by definition-time side effects of a changed or deleted definition.

    When ``stmt`` is ``None`` (a deleted definition), is not a function
    definition, was invalidated by a prior changed binding, or had its
    definition-time header changed relative to ``old_node``, propagates all
    side-effect-reachable names from both ``stmt`` and ``old_node`` (excluding
    unshadowed Python builtins).  For a body-only edit on a decorated function
    whose header is unchanged, traversal is seeded only with locally defined
    names loaded in ``stmt.decorator_list`` and propagates all names
    transitively reachable from those seeds (excluding unshadowed Python
    builtins), so local decorators mutating local or imported state are tainted
    while direct external framework decorators are ignored.

    Args:
        stmt: New-revision unambiguous definition statement, or ``None`` for a
            deleted unambiguous definition.
        old_node: Base-revision unambiguous definition node, or ``None`` when
            newly added.
        invalidated_by_prior: Whether ``stmt`` was invalidated by an earlier
            changed binding in the same scope.
        new_refs_by_name: Mapping from defined names to loaded names in the new
            scope (including enclosing-scope refs when applicable).
        old_refs_by_name: Mapping from defined names to loaded names in the
            base scope (including enclosing-scope refs when applicable).
        local_defined_names: Names defined in the current or enclosing scope
            (excluding external imports).
        unshadowed_builtins: Python builtin names not shadowed by
            ``local_defined_names``.

    Returns:
        Set of identifier names to taint in ``changed_prior_names``.
    """
    if (
        not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        or invalidated_by_prior
        or _function_definition_time_header_changed(old_node=old_node, new_node=stmt)
    ):
        new_side_effect_reachable = (
            _transitive_referenced_names(
                seed_names=_definition_time_side_effect_names(node=stmt),
                refs_by_name=new_refs_by_name,
            )
            if stmt is not None
            else set()
        )
        old_side_effect_reachable = (
            _transitive_referenced_names(
                seed_names=_definition_time_side_effect_names(node=old_node),
                refs_by_name=old_refs_by_name,
            )
            if old_node is not None
            else set()
        )
        return (new_side_effect_reachable | old_side_effect_reachable) - unshadowed_builtins
    if stmt.decorator_list:
        decorator_seed: set[str] = set()
        for decorator in stmt.decorator_list:
            decorator_seed.update(_collect_loaded_names(node=decorator))
        local_seeds = decorator_seed & local_defined_names
        return (
            _transitive_referenced_names(
                seed_names=local_seeds,
                refs_by_name=new_refs_by_name,
            )
            - unshadowed_builtins
        )
    return set()


def _filter_definition_time_dependents(
    equal_names: set[str],
    old_body: list[ast.stmt],
    new_body: list[ast.stmt],
    old_nodes: dict[str, ast.AST],
    new_nodes: dict[str, ast.AST],
    strip_docstrings: bool = False,
    initial_changed_names: set[str] | None = None,
    enclosing_refs_by_name: dict[str, set[str]] | None = None,
) -> set[str]:
    """Remove names whose definition-time expressions depend on changed prior bindings.

    Walks ``new_body`` in source order tracking names whose earlier bindings
    changed (directly or transitively), seeded with deleted unambiguous
    definitions and their definition-time side-effect targets.  When an
    otherwise AST-equal definition references any changed prior binding in its
    definition-time expressions (directly or transitively through local or
    enclosing-scope helper definitions invoked while evaluating decorators,
    default arguments, annotations, bases, or class-body / assignment values),
    it is removed from ``equal_names`` and marked changed for subsequent
    definitions.

    Args:
        equal_names: Names whose individual old and new ASTs are behaviourally
            equal.
        old_body: Base version body statements.
        new_body: New version body statements.
        old_nodes: Name to unambiguous definition node of ``old_body``.
        new_nodes: Name to unambiguous definition node of ``new_body``.
        strip_docstrings: Whether leading docstrings may be stripped when
            comparing non-definition statements.
        initial_changed_names: Optional set of enclosing-scope names already
            known to have changed before ``new_body`` executes.
        enclosing_refs_by_name: Optional mapping of enclosing-scope defined
            symbol names to their loaded identifier names so transitive calls
            from ``new_body`` into module-level helpers are followed.

    Returns:
        Subset of ``equal_names`` whose definition-time expressions do not
        depend on any earlier changed binding.
    """
    filtered_equal = set(equal_names)
    old_unambiguous_ids = {id(node) for node in old_nodes.values()}
    new_unambiguous_by_id = {id(node): name for name, node in new_nodes.items()}
    old_safe_tc_indices = _safe_type_checking_stmt_indices(body=old_body)
    new_safe_tc_indices = _safe_type_checking_stmt_indices(body=new_body)
    old_other_dumps = Counter(
        _behavioral_ast_dump(tree=stmt, strip_docstrings=strip_docstrings)
        for index, stmt in enumerate(old_body)
        if index not in old_safe_tc_indices and id(stmt) not in old_unambiguous_ids
    )
    body_refs_by_name: dict[str, set[str]] = (
        {name: set(refs) for name, refs in enclosing_refs_by_name.items()} if enclosing_refs_by_name else {}
    )
    for name, refs in _build_body_refs_by_name(body=new_body).items():
        body_refs_by_name.setdefault(name, set()).update(refs)

    old_body_refs_by_name: dict[str, set[str]] = (
        {name: set(refs) for name, refs in enclosing_refs_by_name.items()} if enclosing_refs_by_name else {}
    )
    for name, refs in _build_body_refs_by_name(body=old_body).items():
        old_body_refs_by_name.setdefault(name, set()).update(refs)

    local_defined_names = (
        set(new_nodes.keys())
        | set(old_nodes.keys())
        | set(body_refs_by_name.keys())
        | set(old_body_refs_by_name.keys())
        | _collect_local_non_import_bound_names(body=new_body)
        | _collect_local_non_import_bound_names(body=old_body)
    )
    unshadowed_builtins = _BUILTIN_NAMES - local_defined_names

    deleted_names = old_nodes.keys() - new_nodes.keys()
    changed_prior_names: set[str] = set(deleted_names)
    for deleted_name in deleted_names:
        changed_prior_names.update(
            _definition_side_effect_taint_names(
                stmt=None,
                old_node=old_nodes[deleted_name],
                invalidated_by_prior=False,
                new_refs_by_name=body_refs_by_name,
                old_refs_by_name=old_body_refs_by_name,
                local_defined_names=local_defined_names,
                unshadowed_builtins=unshadowed_builtins,
            )
        )
    if initial_changed_names:
        changed_prior_names.update(initial_changed_names)

    for index, stmt in enumerate(new_body):
        if index in new_safe_tc_indices:
            continue
        defined_name = new_unambiguous_by_id.get(id(stmt))
        if defined_name is not None:
            new_def_reachable = _transitive_referenced_names(
                seed_names=_definition_time_referenced_names(node=stmt),
                refs_by_name=body_refs_by_name,
            )
            invalidated_by_prior = bool(new_def_reachable) and (
                "*" in changed_prior_names or bool(new_def_reachable & changed_prior_names)
            )
            if defined_name in filtered_equal and invalidated_by_prior:
                filtered_equal.discard(defined_name)
            if defined_name not in filtered_equal:
                changed_prior_names.add(defined_name)
                changed_prior_names.update(
                    _definition_side_effect_taint_names(
                        stmt=stmt,
                        old_node=old_nodes.get(defined_name),
                        invalidated_by_prior=invalidated_by_prior,
                        new_refs_by_name=body_refs_by_name,
                        old_refs_by_name=old_body_refs_by_name,
                        local_defined_names=local_defined_names,
                        unshadowed_builtins=unshadowed_builtins,
                    )
                )
            continue

        stmt_dump = _behavioral_ast_dump(tree=stmt, strip_docstrings=strip_docstrings)
        stmt_refs = _collect_referenced_and_mutated_names(node=stmt)
        reachable_stmt_refs = _transitive_referenced_names(
            seed_names=stmt_refs,
            refs_by_name=body_refs_by_name,
        )
        if old_other_dumps[stmt_dump] > 0 and not (
            reachable_stmt_refs and ("*" in changed_prior_names or bool(reachable_stmt_refs & changed_prior_names))
        ):
            old_other_dumps[stmt_dump] -= 1
        else:
            changed_prior_names.update(_bound_names_in_scope(statement=stmt) | reachable_stmt_refs)

    return filtered_equal


def _behaviorally_equal_names(
    old_nodes: dict[str, ast.AST],
    new_nodes: dict[str, ast.AST],
    strip_docstrings: bool,
    old_body: list[ast.stmt] | None = None,
    new_body: list[ast.stmt] | None = None,
    initial_changed_names: set[str] | None = None,
    enclosing_refs_by_name: dict[str, set[str]] | None = None,
) -> set[str]:
    """Return the names whose old and new definitions behave identically.

    Args:
        old_nodes: Name to old definition node.
        new_nodes: Name to new definition node.
        strip_docstrings: Whether to compare without leading docstrings.
        old_body: Optional base version body statements; when provided with
            ``new_body``, definitions whose definition-time expressions depend
            on earlier changed bindings are excluded.
        new_body: Optional new version body statements paired with ``old_body``.
        initial_changed_names: Optional set of enclosing-scope names already
            known to have changed before ``new_body`` executes.
        enclosing_refs_by_name: Optional mapping of enclosing-scope defined
            symbol names to their loaded identifier names forwarded to
            ``_filter_definition_time_dependents``.

    Returns:
        The names present in both maps with an equal normalized AST and no
        definition-time dependency on an earlier changed binding.
    """
    equal_names = {
        name
        for name in old_nodes.keys() & new_nodes.keys()
        if _nodes_behaviorally_equal(
            old_node=old_nodes[name], new_node=new_nodes[name], strip_docstrings=strip_docstrings
        )
    }
    if old_body is not None and new_body is not None:
        return _filter_definition_time_dependents(
            equal_names=equal_names,
            old_body=old_body,
            new_body=new_body,
            old_nodes=old_nodes,
            new_nodes=new_nodes,
            strip_docstrings=strip_docstrings,
            initial_changed_names=initial_changed_names,
            enclosing_refs_by_name=enclosing_refs_by_name,
        )
    return equal_names


def _drop_behaviorally_equal_names(
    names: set[str],
    old_nodes: dict[str, ast.AST],
    new_nodes: dict[str, ast.AST],
    strip_docstrings: bool,
    order_preserved: bool,
    old_body: list[ast.stmt] | None = None,
    new_body: list[ast.stmt] | None = None,
) -> set[str]:
    """Return the names whose old and new definitions behave differently.

    A name missing from either map is kept: without both versions the analyzer
    cannot prove it unchanged, so it stays flagged.  When the two versions
    reordered their shared statements, nothing is dropped: a moved definition
    can change behaviour even though its own AST is identical.

    Args:
        names: Candidate names.
        old_nodes: Name to old definition node.
        new_nodes: Name to new definition node.
        strip_docstrings: Whether to compare without leading docstrings.
        order_preserved: Whether the shared statements of both bodies keep their
            relative order; when False, every name stays flagged.
        old_body: Optional base version body statements forwarded to
            ``_behaviorally_equal_names``.
        new_body: Optional new version body statements forwarded to
            ``_behaviorally_equal_names``.

    Returns:
        The subset of ``names`` that must remain flagged.
    """
    if not order_preserved:
        return set(names)
    return set(names) - _behaviorally_equal_names(
        old_nodes=old_nodes,
        new_nodes=new_nodes,
        strip_docstrings=strip_docstrings,
        old_body=old_body,
        new_body=new_body,
    )


def _parse_module(source: str | None, file_path: Path | None = None) -> ast.Module | None:
    """Parse Python source into a module, or None when it is unavailable.

    Args:
        source: Source text, or None when the version could not be read.
        file_path: Optional file the source belongs to, logged when the source
            is not valid Python.

    Returns:
        The parsed module, or None when ``source`` is None or not valid Python.
    """
    if source is None:
        return None
    try:
        return ast.parse(source=source)
    except (SyntaxError, ValueError) as exc:  # fmt: skip
        logger.warning(
            msg="Failed to parse file version for behavioural comparison",
            extra={"file": str(file_path) if file_path else "<unknown>", "error": str(exc)},
        )
        return None


def _parse_module_pair(
    old_source: str | None,
    new_source: str | None,
    file_path: Path,
    allow_docstring_stripping: bool = True,
) -> tuple[ast.Module, ast.Module, bool] | None:
    """Parse both file versions and decide whether docstrings are behavioural.

    Args:
        old_source: Base version text, or None when unavailable.
        new_source: New version text, or None when unavailable.
        file_path: File the sources belong to, for logging.
        allow_docstring_stripping: Whether docstring stripping is permitted for
            this file (False when a dependent module may inspect docstrings).

    Returns:
        ``(old_module, new_module, strip_docstrings)``, where
        ``strip_docstrings`` is decided once per file, or ``None`` when either
        side is unavailable or unparsable — the caller must stay conservative.
    """
    old_module = _parse_module(source=old_source, file_path=file_path)
    new_module = _parse_module(source=new_source, file_path=file_path)
    if old_module is None or new_module is None:
        return None
    return (
        old_module,
        new_module,
        _module_level_strip_docstrings(
            old_module=old_module,
            new_module=new_module,
            allow_docstring_stripping=allow_docstring_stripping,
        ),
    )


def _drop_non_behavioral_conftest_items(
    names: set[str],
    old_source: str | None,
    new_source: str | None,
    file_path: Path,
    allow_docstring_stripping: bool = True,
) -> set[str]:
    """Drop conftest functions and fixtures whose definitions did not change behaviour.

    Args:
        names: Modified function/fixture names from the diff.
        old_source: Base version text, or None when unavailable.
        new_source: New version text, or None when unavailable.
        file_path: conftest.py the sources belong to, for logging.
        allow_docstring_stripping: Whether docstring stripping is permitted for
            this conftest.

    Returns:
        The names whose old and new definitions differ behaviourally.  An
        unavailable or unparsable side keeps every name.
    """
    if not names:
        return names
    parsed = _parse_module_pair(
        old_source=old_source,
        new_source=new_source,
        file_path=file_path,
        allow_docstring_stripping=allow_docstring_stripping,
    )
    if parsed is None:
        return names
    old_module, new_module, strip_docstrings = parsed
    if _nodes_behaviorally_equal(old_node=old_module, new_node=new_module, strip_docstrings=strip_docstrings):
        return set()
    old_nodes = _build_unambiguous_definition_nodes(body=old_module.body)
    new_nodes = _build_unambiguous_definition_nodes(body=new_module.body)
    return _drop_behaviorally_equal_names(
        names=names,
        old_nodes=old_nodes,
        new_nodes=new_nodes,
        strip_docstrings=strip_docstrings,
        order_preserved=_definition_order_preserved(
            old_body=old_module.body,
            new_body=new_module.body,
            old_nodes=old_nodes,
            new_nodes=new_nodes,
            strip_docstrings=strip_docstrings,
        ),
        old_body=old_module.body,
        new_body=new_module.body,
    )


def _classify_modified_members(
    symbol_map: SymbolMap,
    changed_lines: set[int],
    class_symbols: set[str],
    non_behavioral_members: dict[str, set[str]],
) -> dict[str, set[str]]:
    """Return the class members that changed on the new side of the diff.

    A class only gets a member entry when every changed line inside it maps to
    a specific member, so callers can treat a missing entry as "member-level
    information unknown".  Members whose old and new ASTs are behaviourally
    equal are dropped *before* transitive expansion, so a docstring-only edit
    does not taint the methods that call it.

    Args:
        symbol_map: Line→symbol map of the new-file version.
        changed_lines: Changed line numbers in the new file.
        class_symbols: Names that may be classes.
        non_behavioral_members: Class name to members proven behaviourally
            equal, computed once per module by the caller.

    Returns:
        Class name to the set of modified member names, expanded transitively
        through the class's internal call graph.
    """
    modified_members: dict[str, set[str]] = {}
    for symbol_name in class_symbols:
        class_info = symbol_map.class_members.get(symbol_name)
        if class_info is None or not class_info.members or class_info.has_unresolved_staticmethod_forwarding:
            continue

        class_start, class_end = None, None
        for start, end, name in symbol_map.top_level:
            if name == symbol_name:
                class_start, class_end = start, end
                break
        if class_start is None or class_end is None:
            continue

        member_modified: set[str] = set()
        has_unmapped_line = False
        for line_number in changed_lines:
            if not (class_start <= line_number <= class_end):
                continue
            mapped = False
            for member_name, (member_start, member_end) in class_info.members.items():
                if member_start <= line_number <= member_end:
                    member_modified.add(member_name)
                    mapped = True
                    break
            if not mapped:
                has_unmapped_line = True
                break
        if has_unmapped_line:
            continue
        member_modified -= non_behavioral_members.get(symbol_name, set())
        if member_modified:
            modified_members[symbol_name] = _expand_modified_members_transitively(
                directly_modified=member_modified,
                internal_calls=class_info.internal_calls,
            )

    return modified_members


def _non_behavioral_class_members(
    old_module: ast.Module | None,
    new_module: ast.Module | None,
    strip_docstrings: bool,
) -> dict[str, set[str]]:
    """Return class name to members whose old and new definitions behave the same.

    Tracks module-level bindings changed before each top-level ``ClassDef`` in
    ``new_module.body`` and seeds them into member-level definition-time
    dependency filtering so class members whose decorators, defaults,
    annotations, or values reference an earlier modified module-level binding
    are never treated as behaviourally equal.

    Args:
        old_module: Parsed base version, or None when unavailable.
        new_module: Parsed new version, or None when unavailable.
        strip_docstrings: Whether to compare without leading docstrings.

    Returns:
        Class name to its behaviourally equal unambiguous members.  A class
        missing from the mapping has unknown or reordered member detail.
    """
    if old_module is None or new_module is None:
        return {}
    old_top_nodes = _build_unambiguous_definition_nodes(body=old_module.body)
    new_top_nodes = _build_unambiguous_definition_nodes(body=new_module.body)
    equal_top_names = _behaviorally_equal_names(
        old_nodes=old_top_nodes,
        new_nodes=new_top_nodes,
        strip_docstrings=strip_docstrings,
        old_body=old_module.body,
        new_body=new_module.body,
    )
    old_unambiguous_ids = {id(node) for node in old_top_nodes.values()}
    new_unambiguous_by_id = {id(node): name for name, node in new_top_nodes.items()}
    old_safe_tc_indices = _safe_type_checking_stmt_indices(body=old_module.body)
    new_safe_tc_indices = _safe_type_checking_stmt_indices(body=new_module.body)
    old_other_dumps = Counter(
        _behavioral_ast_dump(tree=stmt, strip_docstrings=strip_docstrings)
        for index, stmt in enumerate(old_module.body)
        if index not in old_safe_tc_indices and id(stmt) not in old_unambiguous_ids
    )
    new_other_dumps = Counter(
        _behavioral_ast_dump(tree=stmt, strip_docstrings=strip_docstrings)
        for index, stmt in enumerate(new_module.body)
        if index not in new_safe_tc_indices and id(stmt) not in new_unambiguous_by_id
    )
    old_module_refs_by_name = _build_body_refs_by_name(body=old_module.body)
    module_refs_by_name = _build_body_refs_by_name(body=new_module.body)
    combined_module_refs_by_name: dict[str, set[str]] = {
        name: set(refs) for name, refs in old_module_refs_by_name.items()
    }
    for name, refs in module_refs_by_name.items():
        combined_module_refs_by_name.setdefault(name, set()).update(refs)

    local_defined_names = (
        set(new_top_nodes.keys())
        | set(old_top_nodes.keys())
        | set(module_refs_by_name.keys())
        | set(old_module_refs_by_name.keys())
        | _collect_local_non_import_bound_names(body=new_module.body)
        | _collect_local_non_import_bound_names(body=old_module.body)
    )
    unshadowed_builtins = _BUILTIN_NAMES - local_defined_names

    deleted_top_names = old_top_nodes.keys() - new_top_nodes.keys()
    changed_prior_names: set[str] = set(deleted_top_names)
    for deleted_name in deleted_top_names:
        changed_prior_names.update(
            _definition_side_effect_taint_names(
                stmt=None,
                old_node=old_top_nodes[deleted_name],
                invalidated_by_prior=False,
                new_refs_by_name=module_refs_by_name,
                old_refs_by_name=old_module_refs_by_name,
                local_defined_names=local_defined_names,
                unshadowed_builtins=unshadowed_builtins,
            )
        )
    for index, old_stmt in enumerate(old_module.body):
        if index in old_safe_tc_indices or id(old_stmt) in old_unambiguous_ids:
            continue
        old_dump = _behavioral_ast_dump(tree=old_stmt, strip_docstrings=strip_docstrings)
        if new_other_dumps[old_dump] > 0:
            new_other_dumps[old_dump] -= 1
        else:
            changed_prior_names.update(
                _bound_names_in_scope(statement=old_stmt)
                | _transitive_referenced_names(
                    seed_names=_collect_referenced_and_mutated_names(node=old_stmt),
                    refs_by_name=old_module_refs_by_name,
                )
            )

    new_class_nodes = _build_class_nodes(module=new_module)
    changed_before_class: dict[str, set[str]] = {}
    for index, stmt in enumerate(new_module.body):
        if index in new_safe_tc_indices:
            continue
        defined_name = new_unambiguous_by_id.get(id(stmt))
        if isinstance(stmt, ast.ClassDef) and defined_name in new_class_nodes:
            changed_before_class[stmt.name] = set(changed_prior_names)
        if defined_name is not None:
            new_def_reachable = _transitive_referenced_names(
                seed_names=_definition_time_referenced_names(node=stmt),
                refs_by_name=module_refs_by_name,
            )
            invalidated_by_prior = bool(new_def_reachable) and (
                "*" in changed_prior_names or bool(new_def_reachable & changed_prior_names)
            )
            if defined_name not in equal_top_names or invalidated_by_prior:
                changed_prior_names.add(defined_name)
                changed_prior_names.update(
                    _definition_side_effect_taint_names(
                        stmt=stmt,
                        old_node=old_top_nodes.get(defined_name),
                        invalidated_by_prior=invalidated_by_prior,
                        new_refs_by_name=module_refs_by_name,
                        old_refs_by_name=old_module_refs_by_name,
                        local_defined_names=local_defined_names,
                        unshadowed_builtins=unshadowed_builtins,
                    )
                )
            continue
        stmt_dump = _behavioral_ast_dump(tree=stmt, strip_docstrings=strip_docstrings)
        stmt_refs = _collect_referenced_and_mutated_names(node=stmt)
        reachable_stmt_refs = _transitive_referenced_names(
            seed_names=stmt_refs,
            refs_by_name=module_refs_by_name,
        )
        if old_other_dumps[stmt_dump] > 0 and not (
            reachable_stmt_refs and ("*" in changed_prior_names or bool(reachable_stmt_refs & changed_prior_names))
        ):
            old_other_dumps[stmt_dump] -= 1
        else:
            changed_prior_names.update(_bound_names_in_scope(statement=stmt) | reachable_stmt_refs)

    equal_members_by_class: dict[str, set[str]] = {}
    for class_name, old_class in _build_class_nodes(module=old_module).items():
        new_class = new_class_nodes.get(class_name)
        if new_class is None:
            continue
        old_member_nodes = _build_unambiguous_definition_nodes(body=old_class.body)
        new_member_nodes = _build_unambiguous_definition_nodes(body=new_class.body)
        if not _definition_order_preserved(
            old_body=old_class.body,
            new_body=new_class.body,
            old_nodes=old_member_nodes,
            new_nodes=new_member_nodes,
            strip_docstrings=strip_docstrings,
        ):
            continue
        equal_members = _behaviorally_equal_names(
            old_nodes=old_member_nodes,
            new_nodes=new_member_nodes,
            strip_docstrings=strip_docstrings,
            old_body=old_class.body,
            new_body=new_class.body,
            initial_changed_names=changed_before_class.get(class_name),
            enclosing_refs_by_name=combined_module_refs_by_name,
        )
        if equal_members:
            equal_members_by_class[class_name] = equal_members
    return equal_members_by_class


def _collect_docstring_modified_symbols(
    old_definition_nodes: dict[str, ast.AST],
    new_definition_nodes: dict[str, ast.AST],
    strip_docstrings: bool,
) -> set[str]:
    """Return unambiguous top-level symbols whose scope docstrings changed.

    Args:
        old_definition_nodes: Base unambiguous top-level definition nodes.
        new_definition_nodes: New unambiguous top-level definition nodes.
        strip_docstrings: Whether docstrings are stripped for this module pair.

    Returns:
        Set of shared symbol names whose ``_collect_scope_docstrings`` mapping
        differs between revisions when ``strip_docstrings`` is ``False``,
        otherwise an empty set.
    """
    if strip_docstrings:
        return set()
    return {
        symbol_name
        for symbol_name in old_definition_nodes.keys() & new_definition_nodes.keys()
        if _collect_scope_docstrings(tree=old_definition_nodes[symbol_name])
        != _collect_scope_docstrings(tree=new_definition_nodes[symbol_name])
    }


def _has_unattributed_scope_docstring_change(
    old_module: ast.Module | None,
    new_module: ast.Module | None,
    attributed_symbols: set[str],
    strip_docstrings: bool,
) -> bool:
    """Return whether any scope docstring changed outside ``attributed_symbols``.

    Args:
        old_module: Parsed base module, or ``None`` when unavailable.
        new_module: Parsed new module, or ``None`` when unavailable.
        attributed_symbols: Top-level symbol names already attributed in the
            current classification.
        strip_docstrings: Whether docstrings are stripped for this module pair.

    Returns:
        ``True`` when ``strip_docstrings`` is ``False``, both modules are
        available, and any qualified scope path has differing docstrings while
        not attributed to a top-level symbol in ``attributed_symbols``.
    """
    if strip_docstrings or old_module is None or new_module is None:
        return False
    old_docstrings = _collect_scope_docstrings(tree=old_module)
    new_docstrings = _collect_scope_docstrings(tree=new_module)
    return any(
        old_docstrings.get(scope_path) != new_docstrings.get(scope_path)
        and (len(scope_path) < 2 or scope_path[1] not in attributed_symbols)
        for scope_path in old_docstrings.keys() | new_docstrings.keys()
    )


def _infer_file_status_from_diff(diff_content: str) -> str | None:
    """Infer file status (``"added"`` or ``"removed"``) from pre-hunk diff headers.

    Inspects only pre-hunk header lines strictly before each ``@@ `` hunk
    header (resetting on ``diff --git ``) so hunk content lines cannot spoof
    file status.

    Args:
        diff_content: Unified diff text for a single file.

    Returns:
        ``"added"`` when pre-hunk headers indicate a newly created file
        (``new file mode `` or ``--- /dev/null`` without ``+++ /dev/null``),
        ``"removed"`` when pre-hunk headers indicate a deleted file
        (``deleted file mode `` or ``+++ /dev/null`` without ``--- /dev/null``),
        or ``None`` otherwise.
    """
    in_hunk = False
    saw_old_dev_null = False
    saw_new_dev_null = False
    saw_new_file_mode = False
    saw_deleted_file_mode = False

    for diff_line in _split_lines_lf(text=diff_content):
        if diff_line.startswith("diff --git "):
            in_hunk = False
            continue
        if diff_line.startswith("@@ "):
            in_hunk = True
            continue
        if in_hunk:
            continue
        if diff_line.startswith("new file mode "):
            saw_new_file_mode = True
        elif diff_line.startswith("deleted file mode "):
            saw_deleted_file_mode = True
        elif diff_line == "--- /dev/null":
            saw_old_dev_null = True
        elif diff_line == "+++ /dev/null":
            saw_new_dev_null = True

    if (saw_new_file_mode or (saw_old_dev_null and not saw_new_dev_null)) and not saw_deleted_file_mode:
        return "added"
    if (saw_deleted_file_mode or (saw_new_dev_null and not saw_old_dev_null)) and not saw_new_file_mode:
        return "removed"
    return None


def _binding_target_names(target: ast.AST) -> set[str]:
    """Return local variable names directly bound by an assignment target.

    Unlike ``_target_names``, attribute and subscript targets (``obj.attr = ...``
    and ``items[idx] = ...``) do not bind a local variable in Python and therefore
    do not shadow module-level symbols.

    Args:
        target: Assignment, loop, context-manager, or deletion target node.

    Returns:
        Set of variable names bound directly by ``target``.
    """
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for element in target.elts:
            names.update(_binding_target_names(target=element))
        return names
    if isinstance(target, ast.Starred):
        return _binding_target_names(target=target.value)
    return set()


def _function_local_bound_names(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Return variable names bound locally within ``func_node`` (shadowing globals).

    Collects parameters and local bindings inside ``func_node.body`` while
    excluding names declared ``global`` or ``nonlocal`` in ``func_node``'s own
    scope and without descending into nested function/class/lambda bodies.

    Args:
        func_node: Function or async function AST node.

    Returns:
        Set of locally bound names that shadow enclosing/module-level bindings.
    """
    local_names: set[str] = {
        arg.arg for arg in (*func_node.args.posonlyargs, *func_node.args.args, *func_node.args.kwonlyargs)
    }
    if func_node.args.vararg is not None:
        local_names.add(func_node.args.vararg.arg)
    if func_node.args.kwarg is not None:
        local_names.add(func_node.args.kwarg.arg)

    declared_non_local: set[str] = set()
    for stmt in func_node.body:
        for scope_node in _iter_scope_nodes(node=stmt):
            if isinstance(scope_node, (ast.Global, ast.Nonlocal)):
                declared_non_local.update(scope_node.names)
            elif isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                local_names.add(scope_node.name)
            elif isinstance(scope_node, (ast.For, ast.AsyncFor)):
                local_names.update(_binding_target_names(target=scope_node.target))
            elif isinstance(scope_node, (ast.With, ast.AsyncWith)):
                for item in scope_node.items:
                    if item.optional_vars is not None:
                        local_names.update(_binding_target_names(target=item.optional_vars))
            elif isinstance(scope_node, ast.Import):
                for alias in scope_node.names:
                    local_names.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(scope_node, ast.ImportFrom):
                for alias in scope_node.names:
                    if alias.name != "*":
                        local_names.add(alias.asname or alias.name)
            elif isinstance(scope_node, ast.Assign):
                for target in scope_node.targets:
                    local_names.update(_binding_target_names(target=target))
            elif isinstance(scope_node, (ast.AugAssign, ast.AnnAssign)):
                local_names.update(_binding_target_names(target=scope_node.target))
            elif isinstance(scope_node, ast.Delete):
                for target in scope_node.targets:
                    local_names.update(_binding_target_names(target=target))
            elif isinstance(scope_node, ast.TypeAlias):
                local_names.update(_binding_target_names(target=scope_node.name))
            elif isinstance(scope_node, ast.ExceptHandler):
                if isinstance(scope_node.name, str):
                    local_names.add(scope_node.name)
            elif isinstance(scope_node, (ast.MatchAs, ast.MatchStar)):
                if scope_node.name is not None:
                    local_names.add(scope_node.name)
            elif isinstance(scope_node, ast.MatchMapping):
                if scope_node.rest is not None:
                    local_names.add(scope_node.rest)
            elif isinstance(scope_node, ast.NamedExpr):
                local_names.add(scope_node.target.id)

    return local_names - declared_non_local


def _collect_free_name_references(node: ast.AST, shadowed: frozenset[str] = frozenset()) -> set[str]:
    """Collect module-level ``ast.Name`` references from ``node`` respecting local shadowing.

    Evaluates function decorators, defaults, and annotations in the enclosing
    scope, and function/lambda/comprehension bodies with their local bindings
    added to ``shadowed`` (while unmasking any names declared ``global`` in a
    function's own scope and visiting comprehension target load sub-expressions
    before binding target names).

    Args:
        node: AST node to inspect.
        shadowed: Names already shadowed by enclosing local scopes.

    Returns:
        Set of referenced unshadowed name identifiers.
    """
    references: set[str] = set()

    def walk(current: ast.AST, current_shadowed: frozenset[str]) -> None:
        if isinstance(current, ast.Name):
            if isinstance(current.ctx, ast.Load) and current.id not in current_shadowed:
                references.add(current.id)
            return

        if isinstance(current, ast.AugAssign):
            if isinstance(current.target, ast.Name) and current.target.id not in current_shadowed:
                references.add(current.target.id)
            walk(current=current.target, current_shadowed=current_shadowed)
            walk(current=current.value, current_shadowed=current_shadowed)
            return

        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in current.decorator_list:
                walk(current=decorator, current_shadowed=current_shadowed)
            for default_expr in current.args.defaults:
                walk(current=default_expr, current_shadowed=current_shadowed)
            for kw_default in current.args.kw_defaults:
                if kw_default is not None:
                    walk(current=kw_default, current_shadowed=current_shadowed)
            for arg in (*current.args.posonlyargs, *current.args.args, *current.args.kwonlyargs):
                if arg.annotation is not None:
                    walk(current=arg.annotation, current_shadowed=current_shadowed)
            if current.args.vararg is not None and current.args.vararg.annotation is not None:
                walk(current=current.args.vararg.annotation, current_shadowed=current_shadowed)
            if current.args.kwarg is not None and current.args.kwarg.annotation is not None:
                walk(current=current.args.kwarg.annotation, current_shadowed=current_shadowed)
            if current.returns is not None:
                walk(current=current.returns, current_shadowed=current_shadowed)
            global_names: set[str] = set()
            for body_stmt in current.body:
                for scope_node in _iter_scope_nodes(node=body_stmt):
                    if isinstance(scope_node, ast.Global):
                        global_names.update(scope_node.names)
            local_names = _function_local_bound_names(func_node=current)
            inner_shadowed = (current_shadowed - global_names) | local_names
            for body_stmt in current.body:
                walk(current=body_stmt, current_shadowed=inner_shadowed)
            return

        if isinstance(current, ast.Lambda):
            for default_expr in current.args.defaults:
                walk(current=default_expr, current_shadowed=current_shadowed)
            for kw_default in current.args.kw_defaults:
                if kw_default is not None:
                    walk(current=kw_default, current_shadowed=current_shadowed)
            lambda_params = {
                arg.arg for arg in (*current.args.posonlyargs, *current.args.args, *current.args.kwonlyargs)
            }
            if current.args.vararg is not None:
                lambda_params.add(current.args.vararg.arg)
            if current.args.kwarg is not None:
                lambda_params.add(current.args.kwarg.arg)
            walk(current=current.body, current_shadowed=current_shadowed | lambda_params)
            return

        if isinstance(current, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_shadowed = set(current_shadowed)
            for generator in current.generators:
                walk(current=generator.iter, current_shadowed=frozenset(comp_shadowed))
                walk(current=generator.target, current_shadowed=frozenset(comp_shadowed))
                comp_shadowed.update(_binding_target_names(target=generator.target))
                for if_clause in generator.ifs:
                    walk(current=if_clause, current_shadowed=frozenset(comp_shadowed))
            frozen_comp_shadowed = frozenset(comp_shadowed)
            if isinstance(current, ast.DictComp):
                walk(current=current.key, current_shadowed=frozen_comp_shadowed)
                walk(current=current.value, current_shadowed=frozen_comp_shadowed)
            else:
                walk(current=current.elt, current_shadowed=frozen_comp_shadowed)
            return

        for child in ast.iter_child_nodes(node=current):
            walk(current=child, current_shadowed=current_shadowed)

    walk(current=node, current_shadowed=shadowed)
    return references


def _unchanged_import_binding_names(
    old_module: ast.Module | None,
    new_module: ast.Module | None,
) -> set[str]:
    """Return top-level import names whose binding and position are identical across revisions.

    Used to avoid treating unchanged imports on reformatted multi-line import
    statements (e.g. ``from pkg import (A, B)`` -> ``from pkg import A, C``) as
    modified symbols or seeds for intra-module caller expansion, while refusing
    to drop an import moved across any non-import top-level statement.

    Args:
        old_module: Parsed base module, or ``None`` when unavailable.
        new_module: Parsed new module, or ``None`` when unavailable.

    Returns:
        Set of bound names whose only top-level bindings in both revisions are
        identical non-star import statements with an identical surrounding
        non-import top-level statement partition (empty if either module is
        missing or contains a star import).
    """
    if old_module is None or new_module is None:
        return set()

    for module in (old_module, new_module):
        if any("*" in _bound_names_in_scope(statement=stmt) for stmt in module.body):
            return set()

    old_bindings = _collect_top_level_bindings(tree=old_module, strip_docstrings=True)
    new_bindings = _collect_top_level_bindings(tree=new_module, strip_docstrings=True)

    non_import_bound: set[str] = set()
    for module in (old_module, new_module):
        for stmt in module.body:
            if not isinstance(stmt, (ast.Import, ast.ImportFrom)):
                non_import_bound.update(_bound_names_in_scope(statement=stmt))

    def collect_import_partitions(
        module: ast.Module,
    ) -> dict[str, list[tuple[tuple[str, ...], tuple[str, ...]]]]:
        non_import_tokens: list[tuple[int, str]] = []
        import_positions: list[tuple[int, list[str]]] = []
        for stmt_index, stmt in enumerate(module.body):
            if _is_bare_string_statement(statement=stmt):
                continue
            if isinstance(stmt, ast.Import):
                import_positions.append((
                    stmt_index,
                    [alias.asname or alias.name.split(".")[0] for alias in stmt.names],
                ))
            elif isinstance(stmt, ast.ImportFrom):
                import_positions.append((
                    stmt_index,
                    [alias.asname or alias.name for alias in stmt.names if alias.name != "*"],
                ))
            else:
                definition_name = _top_level_definition_name(node=stmt)
                token = (
                    f"def:{definition_name}"
                    if definition_name is not None
                    else ast.dump(node=stmt, include_attributes=False)
                )
                non_import_tokens.append((stmt_index, token))

        partitions: dict[str, list[tuple[tuple[str, ...], tuple[str, ...]]]] = {}
        for import_index, bound_names in import_positions:
            before = tuple(token for token_index, token in non_import_tokens if token_index < import_index)
            after = tuple(token for token_index, token in non_import_tokens if token_index > import_index)
            for bound_name in bound_names:
                partitions.setdefault(bound_name, []).append((before, after))
        return partitions

    old_partitions = collect_import_partitions(module=old_module)
    new_partitions = collect_import_partitions(module=new_module)

    return {
        name
        for name, old_entries in old_bindings.items()
        if old_entries
        and name not in non_import_bound
        and all(kind in ("from_import", "plain_import") for kind, _ in old_entries)
        and new_bindings.get(name) == old_entries
        and old_partitions.get(name) == new_partitions.get(name)
    }


def _collect_unsafe_function_header_references(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Collect free name references from function/method header expressions executed at definition time.

    Decorators and PEP 695 type parameters are always included because they
    execute or construct objects at function/class definition time.  Defaults
    and annotations are included only when not proven pure via
    ``_is_pure_definition_expr`` (so a pure bare-name default such as
    ``def method_a(self, value=DEFAULT)`` stays scoped to ``method_a`` in
    ``modified_members`` and does not invalidate import-time safety for
    unrelated symbols).

    Args:
        func_node: Function, async function, method, or async method AST node.

    Returns:
        Set of free name identifiers referenced by definition-time non-pure
        function/method header expressions.
    """
    header_refs: set[str] = set()
    for decorator in func_node.decorator_list:
        header_refs.update(_collect_free_name_references(node=decorator))
    for default_expr in func_node.args.defaults:
        if not _is_pure_definition_expr(expr=default_expr):
            header_refs.update(_collect_free_name_references(node=default_expr))
    for kw_default in func_node.args.kw_defaults:
        if kw_default is not None and not _is_pure_definition_expr(expr=kw_default):
            header_refs.update(_collect_free_name_references(node=kw_default))
    for arg in (*func_node.args.posonlyargs, *func_node.args.args, *func_node.args.kwonlyargs):
        if arg.annotation is not None and not _is_pure_definition_expr(expr=arg.annotation):
            header_refs.update(_collect_free_name_references(node=arg.annotation))
    if (
        func_node.args.vararg is not None
        and func_node.args.vararg.annotation is not None
        and not _is_pure_definition_expr(expr=func_node.args.vararg.annotation)
    ):
        header_refs.update(_collect_free_name_references(node=func_node.args.vararg.annotation))
    if (
        func_node.args.kwarg is not None
        and func_node.args.kwarg.annotation is not None
        and not _is_pure_definition_expr(expr=func_node.args.kwarg.annotation)
    ):
        header_refs.update(_collect_free_name_references(node=func_node.args.kwarg.annotation))
    if func_node.returns is not None and not _is_pure_definition_expr(expr=func_node.returns):
        header_refs.update(_collect_free_name_references(node=func_node.returns))
    for type_param in func_node.type_params:
        header_refs.update(_collect_free_name_references(node=type_param))
    return header_refs


def _expand_intra_module_callers(
    new_module: ast.Module,
    modified_symbols: set[str],
    excluded_symbols: set[str],
    modified_members: dict[str, set[str]],
    class_members_map: dict[str, ClassMemberInfo],
    allow_member_narrowing: bool,
) -> tuple[set[str], dict[str, set[str]]]:
    """Transitively expand modified symbols to same-module callers and references.

    Builds a reverse reference graph across top-level functions, classes,
    assignments (including unpacking targets), annotated assignments, augmented
    assignments, PEP 695 ``type`` aliases, and definitions nested inside
    top-level ``if``/``try``/``with``/``for`` compound blocks in ``new_module``
    (respecting local shadowing) so modifying helper ``A`` also marks
    same-module caller ``B`` as modified.  Symbols in ``excluded_symbols``
    (such as newly added symbols) are never promoted into the modified set.
    Class-level expressions, method decorators/non-pure defaults/non-pure
    annotations, and dunder methods (``__...__``) route to whole-class impact
    so instantiating or invoking a class is never narrowed away by
    attribute-name filtering; when a class is reached only through non-dunder
    method bodies or pure defaults/annotations and ``allow_member_narrowing``
    is ``True``, ``modified_members`` is updated with those methods and their
    internal class callers.

    Args:
        new_module: Parsed AST of the new file revision.
        modified_symbols: Seed set of genuinely modified/removed symbol names.
        excluded_symbols: Symbol names excluded from expansion (e.g. new symbols).
        modified_members: Existing class-to-modified-members mapping.
        class_members_map: Class member metadata from ``SymbolMap``.
        allow_member_narrowing: Whether per-method member narrowing is safe
            (``False`` when unattributed deletions invalidated narrowing).

    Returns:
        Tuple ``(expanded_modified_symbols, updated_modified_members)``.
    """
    if not modified_symbols:
        return set(modified_symbols), {class_name: set(members) for class_name, members in modified_members.items()}

    symbol_callers: dict[str, set[str]] = {}
    class_whole_callers: dict[str, set[str]] = {}
    class_method_callers: dict[str, list[tuple[str, str]]] = {}

    def register_statement(stmt: ast.stmt, enclosing_refs: frozenset[str] = frozenset()) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name in excluded_symbols:
                return
            for ref_name in _collect_free_name_references(node=stmt) | enclosing_refs:
                if ref_name != stmt.name:
                    symbol_callers.setdefault(ref_name, set()).add(stmt.name)
            return

        if isinstance(stmt, ast.ClassDef):
            if stmt.name in excluded_symbols:
                return
            class_level_refs: set[str] = set(enclosing_refs)
            for decorator in stmt.decorator_list:
                class_level_refs.update(_collect_free_name_references(node=decorator))
            for base_expr in stmt.bases:
                class_level_refs.update(_collect_free_name_references(node=base_expr))
            for keyword in stmt.keywords:
                class_level_refs.update(_collect_free_name_references(node=keyword.value))
            for type_param in stmt.type_params:
                class_level_refs.update(_collect_free_name_references(node=type_param))
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    method_header_refs = _collect_unsafe_function_header_references(func_node=member)
                    class_level_refs.update(method_header_refs)
                    is_dunder_method = member.name.startswith("__") and member.name.endswith("__")
                    member_refs = _collect_free_name_references(node=member)
                    if is_dunder_method:
                        class_level_refs.update(member_refs)
                    else:
                        for ref_name in member_refs:
                            if ref_name != stmt.name:
                                symbol_callers.setdefault(ref_name, set()).add(stmt.name)
                                if ref_name not in method_header_refs:
                                    class_method_callers.setdefault(ref_name, []).append((stmt.name, member.name))
                else:
                    class_level_refs.update(_collect_free_name_references(node=member))
            for ref_name in class_level_refs:
                if ref_name != stmt.name:
                    symbol_callers.setdefault(ref_name, set()).add(stmt.name)
                    class_whole_callers.setdefault(ref_name, set()).add(stmt.name)
            return

        if isinstance(stmt, ast.Assign):
            target_names: set[str] = set()
            target_refs: set[str] = set()
            for target in stmt.targets:
                target_names.update(_target_names(target=target))
                target_refs.update(_collect_free_name_references(node=target))
            target_names -= excluded_symbols
            if target_names:
                value_refs = _collect_free_name_references(node=stmt.value) | target_refs | enclosing_refs
                for target_name in target_names:
                    for ref_name in value_refs:
                        if ref_name != target_name:
                            symbol_callers.setdefault(ref_name, set()).add(target_name)
            return

        if isinstance(stmt, ast.AnnAssign):
            target_names = _target_names(target=stmt.target) - excluded_symbols
            if target_names:
                ann_refs = (
                    _collect_free_name_references(node=stmt.annotation)
                    | _collect_free_name_references(node=stmt.target)
                    | enclosing_refs
                )
                if stmt.value is not None:
                    ann_refs.update(_collect_free_name_references(node=stmt.value))
                for target_name in target_names:
                    for ref_name in ann_refs:
                        if ref_name != target_name:
                            symbol_callers.setdefault(ref_name, set()).add(target_name)
            return

        if isinstance(stmt, ast.AugAssign):
            target_names = _target_names(target=stmt.target) - excluded_symbols
            if target_names:
                aug_refs = (
                    _collect_free_name_references(node=stmt.value)
                    | _collect_free_name_references(node=stmt.target)
                    | enclosing_refs
                )
                for target_name in target_names:
                    for ref_name in aug_refs:
                        if ref_name != target_name:
                            symbol_callers.setdefault(ref_name, set()).add(target_name)
            return

        if isinstance(stmt, ast.TypeAlias):
            target_names = _binding_target_names(target=stmt.name) - excluded_symbols
            if target_names:
                alias_refs = _collect_free_name_references(node=stmt.value) | enclosing_refs
                for type_param in stmt.type_params:
                    alias_refs.update(_collect_free_name_references(node=type_param))
                for target_name in target_names:
                    for ref_name in alias_refs:
                        if ref_name != target_name:
                            symbol_callers.setdefault(ref_name, set()).add(target_name)
            return

        if isinstance(stmt, ast.If):
            branch_refs = enclosing_refs | _collect_free_name_references(node=stmt.test)
            for child_stmt in stmt.body:
                register_statement(stmt=child_stmt, enclosing_refs=branch_refs)
            for else_stmt in stmt.orelse:
                register_statement(stmt=else_stmt, enclosing_refs=branch_refs)
            return

        if isinstance(stmt, (ast.Try, ast.TryStar)):
            for child_stmt in stmt.body:
                register_statement(stmt=child_stmt, enclosing_refs=enclosing_refs)
            for handler in stmt.handlers:
                handler_refs = (
                    enclosing_refs | _collect_free_name_references(node=handler.type)
                    if handler.type is not None
                    else enclosing_refs
                )
                for child_stmt in handler.body:
                    register_statement(stmt=child_stmt, enclosing_refs=handler_refs)
            for else_stmt in stmt.orelse:
                register_statement(stmt=else_stmt, enclosing_refs=enclosing_refs)
            for final_stmt in stmt.finalbody:
                register_statement(stmt=final_stmt, enclosing_refs=enclosing_refs)
            return

        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            with_refs = set(enclosing_refs)
            for with_item in stmt.items:
                with_refs.update(_collect_free_name_references(node=with_item.context_expr))
                if with_item.optional_vars is not None:
                    with_refs.update(_collect_free_name_references(node=with_item.optional_vars))
            frozen_with_refs = frozenset(with_refs)
            for child_stmt in stmt.body:
                register_statement(stmt=child_stmt, enclosing_refs=frozen_with_refs)
            return

        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            loop_refs = (
                enclosing_refs
                | _collect_free_name_references(node=stmt.iter)
                | _collect_free_name_references(node=stmt.target)
            )
            for child_stmt in stmt.body:
                register_statement(stmt=child_stmt, enclosing_refs=loop_refs)
            for else_stmt in stmt.orelse:
                register_statement(stmt=else_stmt, enclosing_refs=loop_refs)

    safe_tc_indices = _safe_type_checking_stmt_indices(body=new_module.body, allow_orelse=True)
    for index, top_stmt in enumerate(new_module.body):
        if index in safe_tc_indices and isinstance(top_stmt, ast.If):
            for else_stmt in top_stmt.orelse:
                register_statement(stmt=else_stmt)
            continue
        register_statement(stmt=top_stmt)

    preexisting_modified = set(modified_symbols)
    expanded_symbols = set(modified_symbols)
    pending = list(modified_symbols)
    whole_affected_classes: set[str] = set()
    method_affected_by_class: dict[str, set[str]] = {}

    while pending:
        current_symbol = pending.pop()
        whole_affected_classes.update(class_whole_callers.get(current_symbol, set()))
        for class_name, method_name in class_method_callers.get(current_symbol, []):
            method_affected_by_class.setdefault(class_name, set()).add(method_name)
        for caller_name in symbol_callers.get(current_symbol, set()):
            if caller_name not in expanded_symbols:
                expanded_symbols.add(caller_name)
                pending.append(caller_name)

    updated_members: dict[str, set[str]] = {
        class_name: set(members) for class_name, members in modified_members.items()
    }
    for class_name in whole_affected_classes:
        updated_members.pop(class_name, None)

    for class_name in list(updated_members):
        class_info = class_members_map.get(class_name)
        if class_info is not None and class_info.has_unresolved_staticmethod_forwarding:
            updated_members.pop(class_name, None)

    for class_name, affected_methods in method_affected_by_class.items():
        if class_name in whole_affected_classes or not allow_member_narrowing:
            continue
        class_info = class_members_map.get(class_name)
        if class_info is None:
            continue
        if class_info.has_unresolved_staticmethod_forwarding:
            updated_members.pop(class_name, None)
            continue
        transitively_affected = _expand_modified_members_transitively(
            directly_modified=affected_methods,
            internal_calls=class_info.internal_calls,
        )
        if any(member.startswith("__") and member.endswith("__") for member in transitively_affected):
            updated_members.pop(class_name, None)
            continue
        if class_name in updated_members:
            updated_members[class_name].update(transitively_affected)
        elif class_name not in preexisting_modified:
            updated_members[class_name] = transitively_affected

    return expanded_symbols, updated_members


def _is_safe_added_statement(statement: ast.stmt, allow_pass: bool = False) -> bool:
    """Return whether a statement in a newly added module has no import-time side effects.

    Args:
        statement: Top-level (or ``if TYPE_CHECKING:`` child) AST statement from
            a newly added Python module.
        allow_pass: Whether ``ast.Pass`` is permitted (enabled inside
            ``if TYPE_CHECKING:`` blocks).

    Returns:
        ``True`` if ``statement`` is a plain ``import``, a non-star
        ``from ... import``, a bare string literal, ``pass`` (when
        ``allow_pass`` is ``True``), or an ``if TYPE_CHECKING:`` block without
        an ``else`` branch whose body contains only safe statements.
    """
    if isinstance(statement, ast.Import):
        return True
    if isinstance(statement, ast.ImportFrom):
        return not any(alias.name == "*" for alias in statement.names)
    if _is_bare_string_statement(statement=statement):
        return True
    if allow_pass and isinstance(statement, ast.Pass):
        return True
    if isinstance(statement, ast.If) and ImportVisitor._is_type_checking_guard(node=statement) and not statement.orelse:
        return all(_is_safe_added_statement(statement=child, allow_pass=True) for child in statement.body)
    return False


def _added_file_safe_and_unsafe_lines(module: ast.Module) -> tuple[set[int], set[int]]:
    """Return safe non-executable lines and unsafe lines for a newly added module.

    Safe statements are non-star imports, bare string literals (leading module
    docstrings and non-leading bare strings), and ``if TYPE_CHECKING:`` blocks
    with no ``else`` branch whose body contains only safe statements or ``pass``.
    Lines shared with any unsafe top-level statement are excluded from the safe
    set so semicolon-separated executable code (e.g. ``import os; run()``) stays
    conservative.

    Args:
        module: Parsed AST of the newly added module.

    Returns:
        Tuple of ``(safe_lines, unsafe_lines)`` as 1-based line number sets.
    """
    safe_lines: set[int] = set()
    unsafe_lines: set[int] = set()
    for stmt in module.body:
        stmt_lines = range(stmt.lineno, (stmt.end_lineno or stmt.lineno) + 1)
        if _is_safe_added_statement(statement=stmt):
            safe_lines.update(stmt_lines)
        elif not (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            or (isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets))
            or (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name))
        ):
            unsafe_lines.update(stmt_lines)
    return safe_lines - unsafe_lines, unsafe_lines


def _is_test_module_path(file_path: Path) -> bool:
    """Return whether ``file_path`` follows pytest test-file naming conventions.

    Args:
        file_path: Repository file path to inspect.

    Returns:
        ``True`` if ``file_path`` is a Python test module (``test_*.py`` or
        ``*_test.py``), ``False`` otherwise.
    """
    return file_path.suffix == ".py" and (file_path.name.startswith("test_") or file_path.stem.endswith("_test"))


def _detect_local_renamed_test_files(
    base_ref: str,
    head_ref: str,
    repo_root: Path,
) -> tuple[dict[str, str], dict[str, str]]:
    """Detect statuses and renames for changed Python test files via git.

    Args:
        base_ref: Base commit SHA or branch ref.
        head_ref: Pinned local head commit SHA or ref.
        repo_root: Repository root directory.

    Returns:
        Tuple ``(file_statuses, previous_filenames)`` mapping every changed
        Python test file's repo-relative path to its git status
        (``"added"``, ``"removed"``, ``"modified"``, or ``"renamed"``) and
        mapping each renamed test file's new path to its previous repo-relative
        path.  Returns empty dicts if refs are invalid or git fails.
    """
    if not base_ref or not head_ref or base_ref.startswith("-") or head_ref.startswith("-"):
        logger.warning(
            msg="Invalid git ref for local test file status detection",
            extra={"base_ref": base_ref, "head_ref": head_ref},
        )
        return {}, {}
    try:
        succeeded, stdout, _ = run_command(
            command=["git", "diff", "--find-renames", "-z", "--name-status", f"{base_ref}...{head_ref}", "--"],
            cwd=repo_root,
            verify_stderr=False,
            check=False,
            log_errors=False,
            encoding="utf-8",
            timeout=30,
        )
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:
        logger.warning(
            msg="Failed to detect local test file statuses via git diff",
            extra={"base_ref": base_ref, "head_ref": head_ref, "error": str(exc)},
        )
        return {}, {}
    if not succeeded or not stdout:
        return {}, {}

    tokens = stdout.split("\0")
    statuses: dict[str, str] = {}
    previous_filenames: dict[str, str] = {}
    index = 0
    while index < len(tokens):
        status_token = tokens[index]
        if not status_token:
            index += 1
            continue
        if status_token.startswith(("R", "C")):
            if index + 2 >= len(tokens):
                break
            old_rel_path = tokens[index + 1]
            new_rel_path = tokens[index + 2]
            index += 3
            if status_token.startswith("R") and (
                _is_test_module_path(file_path=Path(new_rel_path)) or _is_test_module_path(file_path=Path(old_rel_path))
            ):
                statuses[new_rel_path] = "renamed"
                previous_filenames[new_rel_path] = old_rel_path
            elif status_token.startswith("C") and _is_test_module_path(file_path=Path(new_rel_path)):
                statuses[new_rel_path] = "added"
        else:
            if index + 1 >= len(tokens):
                break
            rel_path = tokens[index + 1]
            index += 2
            if _is_test_module_path(file_path=Path(rel_path)):
                if status_token.startswith("A"):
                    statuses[rel_path] = "added"
                elif status_token.startswith("D"):
                    statuses[rel_path] = "removed"
                elif status_token.startswith(("M", "T")):
                    statuses[rel_path] = "modified"
    return statuses, previous_filenames


def _collect_deletion_modified_symbols(
    old_module: ast.Module | None,
    new_module: ast.Module | None,
    old_definition_nodes: dict[str, ast.AST],
    new_definition_nodes: dict[str, ast.AST],
    strip_docstrings: bool,
) -> set[str]:
    """Return top-level symbols deleted or behaviorally changed across a diff with deletions.

    Used when a module defines ``__getattr__`` and a pure or mixed deletion edit
    removes or alters a same-module helper definition or constant so
    ``_expand_intra_module_callers`` can propagate the modification to
    ``"__getattr__"``.  Comment- or strippable docstring-only deletions compare
    AST-equal and are excluded.

    Args:
        old_module: Parsed AST of the base file revision, or ``None``.
        new_module: Parsed AST of the new file revision, or ``None``.
        old_definition_nodes: Unambiguous top-level definition map for ``old_module``.
        new_definition_nodes: Unambiguous top-level definition map for ``new_module``.
        strip_docstrings: Whether docstrings are stripped for AST comparison.

    Returns:
        Set of top-level symbol names that were deleted or differ behaviorally
        between revisions.
    """
    if old_module is None or new_module is None:
        return set()
    modified_names: set[str] = set(old_definition_nodes.keys() - new_definition_nodes.keys())
    for name in old_definition_nodes.keys() & new_definition_nodes.keys():
        if not _nodes_behaviorally_equal(
            old_node=old_definition_nodes[name],
            new_node=new_definition_nodes[name],
            strip_docstrings=strip_docstrings,
        ):
            modified_names.add(name)

    old_defs_by_name: dict[str, list[ast.stmt]] = {}
    for stmt in old_module.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            old_defs_by_name.setdefault(stmt.name, []).append(stmt)
    new_defs_by_name: dict[str, list[ast.stmt]] = {}
    for stmt in new_module.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            new_defs_by_name.setdefault(stmt.name, []).append(stmt)

    modified_names.update(old_defs_by_name.keys() - new_defs_by_name.keys())
    for name in old_defs_by_name.keys() & new_defs_by_name.keys():
        old_stmts = old_defs_by_name[name]
        new_stmts = new_defs_by_name[name]
        if len(old_stmts) != len(new_stmts) or any(
            not _nodes_behaviorally_equal(
                old_node=old_stmt,
                new_node=new_stmt,
                strip_docstrings=strip_docstrings,
            )
            for old_stmt, new_stmt in zip(old_stmts, new_stmts, strict=True)
        ):
            modified_names.add(name)

    return modified_names


def _module_getattr_behaviorally_changed(
    old_module: ast.Module | None,
    new_module: ast.Module | None,
    old_definition_nodes: dict[str, ast.AST],
    new_definition_nodes: dict[str, ast.AST],
    strip_docstrings: bool,
) -> bool:
    """Return whether module-level ``__getattr__`` changed behaviorally between revisions.

    Used to preserve ``"__getattr__"`` in ``modified_symbols`` when a diff has
    deletion-only edits inside ``__getattr__`` (leaving no added lines and no
    deleted top-level ``def`` header) while keeping comment- or strippable
    docstring-only deletions excluded.

    Args:
        old_module: Parsed AST of the base file revision, or ``None``.
        new_module: Parsed AST of the new file revision, or ``None``.
        old_definition_nodes: Unambiguous top-level definition map for ``old_module``.
        new_definition_nodes: Unambiguous top-level definition map for ``new_module``.
        strip_docstrings: Whether docstrings are stripped for AST comparison.

    Returns:
        ``True`` if ``__getattr__`` exists in ``old_module`` and ``new_module``
        (or differs in its top-level binding statements) and is not behaviorally
        equal; ``False`` otherwise.
    """
    if old_module is None or new_module is None:
        return False
    if "__getattr__" in old_definition_nodes and "__getattr__" in new_definition_nodes:
        return not _nodes_behaviorally_equal(
            old_node=old_definition_nodes["__getattr__"],
            new_node=new_definition_nodes["__getattr__"],
            strip_docstrings=strip_docstrings,
        )
    old_getattr_stmts = [stmt for stmt in old_module.body if "__getattr__" in _bound_names_in_scope(statement=stmt)]
    new_getattr_stmts = [stmt for stmt in new_module.body if "__getattr__" in _bound_names_in_scope(statement=stmt)]
    if not old_getattr_stmts and not new_getattr_stmts:
        return False
    if len(old_getattr_stmts) != len(new_getattr_stmts):
        return True
    return any(
        not _nodes_behaviorally_equal(
            old_node=old_stmt,
            new_node=new_stmt,
            strip_docstrings=strip_docstrings,
        )
        for old_stmt, new_stmt in zip(old_getattr_stmts, new_getattr_stmts, strict=True)
    )


def _extract_modified_symbols(
    file_path: Path,
    base_branch: str,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None,
    pr_diffs_cache: dict[str, str] | None = None,
    file_status: str | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    sources_cache: SourcesCache | None = None,
    allow_docstring_stripping: bool = True,
    check_external_docstring_readers: Callable[[], bool] | None = None,
    local_head_ref: str | None = None,
    pr_base_ref: str | None = None,
    previous_file_path: Path | None = None,
) -> SymbolClassification | None:
    """Determine which top-level symbols were modified or added in a file.

    Orchestrates diff retrieval, line-number parsing, AST line-to-symbol
    mapping, and classifies each changed symbol as either **modified**
    (existed in the base version) or **new** (entirely added by the PR).
    New symbols cannot break existing tests and are excluded from impact
    analysis.

    Changed symbols are then filtered through an AST behavioural comparison: a
    symbol whose normalized base and new trees are equal had only docstring,
    comment, blank-line, or formatting edits, so it is not modified.  The
    filter is deliberately conservative.  It needs a parsable base and new
    version; it never drops a name bound more than once (including names bound
    by an import, an augmented assignment, a ``del``, a destructuring target, or
    a compound statement); it retains any definition whose definition-time
    expressions (decorators, defaults, annotations, bases, class bodies, or
    assignment values) reference an earlier changed binding (including
    module-level bindings changed before a class definition when filtering
    class members); and it drops nothing at all when the two versions
    reordered their shared statements or have unmatched non-definition
    statements (such as an edited, added, or deleted import, call, or
    control-flow block — excluding safe top-level ``if TYPE_CHECKING:`` blocks,
    non-leading bare string literals, and strippable leading docstrings), since
    a moved definition or changed surrounding executable statement can change
    behaviour even though its own AST is identical.  Names that the diff removes are reported regardless — except
    deleted ``def``/``class`` headers inside a symbol or class member proven
    behaviourally equal to its base version (such as a reformatted signature),
    which are excluded — because a name removed here and re-bound by an import
    from a different module can change behaviour.

    Args:
        file_path: Absolute path to the changed Python file.
        base_branch: Base branch for the diff.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API-based diffs.
        pr_diffs_cache: Optional pre-fetched mapping of relative file paths
            to their unified diff content.
        file_status: Optional file status from GitHub PR files API
            (``"added"``, ``"modified"``, ``"removed"``, ``"renamed"``).
        pr_head_ref: Optional pinned PR HEAD commit SHA. When provided in PR
            mode, both the merge-base lookup (``_fetch_old_file_source``) and
            new-side source reads use this pinned revision so line numbers
            align with the diff.
        is_checkout: Whether the analyzer is running in checkout mode; passed
            through for diagnostic logging.  New-side source reads always match
            the diff revision (``pr_head_ref`` in PR mode or ``HEAD`` via
            ``git show`` in local mode) without falling back to the local
            working tree.
        sources_cache: Optional ``{"old": text, "new": text}`` cache of
            already-fetched file versions, reused (and filled in) so a caller
            that read them can avoid a second fetch per version.
        allow_docstring_stripping: Whether docstring stripping is permitted
            for this file (``False`` when a dependent module may inspect
            docstrings at runtime).
        check_external_docstring_readers: Optional lazy callback returning
            ``True`` when any dependent module reads docstrings at runtime.
            Invoked only when local docstring stripping is allowed and a
            leading docstring actually changed between revisions, avoiding
            unnecessary reads of unchanged dependent modules.
        local_head_ref: Optional pinned local commit SHA; when omitted in
            local mode, ``HEAD`` is resolved once at entry so diff,
            merge-base, and ``git show`` read the same commit.
        pr_base_ref: Optional pinned PR base commit SHA used in PR mode to
            resolve the exact merge-base commit when fetching old file
            revisions.
        previous_file_path: Optional previous repository path for renamed files
            used to verify exact content identity against the base revision
            when no diff patch is present and to detect cross-directory test
            file renames (failing closed when a renamed test file moved
            directories or lacks ``previous_file_path``).

    Returns:
        ``SymbolClassification`` with modified and new symbol sets, or
        ``None`` when symbol-level analysis is not possible (diff failure,
        parse errors, or a cross-directory / unverified test-file rename).
        A ``None`` return signals the caller to fall back to file-level
        dependency tracking.  When module-level ``__getattr__`` is in
        ``modified_symbols``, ``static_defined_symbols`` is populated with the
        intersection of static top-level defined names across ``old_module``
        and ``new_module`` (or ``frozenset()`` when ``old_module`` is
        unavailable) so dynamic attribute accesses fail closed.

        When ``strip_docstrings`` is ``False``,
        ``has_runtime_docstring_change=True`` is set on the returned
        ``SymbolClassification`` to trigger conservative file-level fallback
        for any module/class/function docstring change when the changed module
        itself reads docstrings at runtime; otherwise only leading module
        docstring changes or unattributed changed docstring scopes set
        ``has_runtime_docstring_change=True``, while unambiguous top-level
        class/function docstring changes remain in ``modified_symbols``.

        When some changed lines fall outside any named symbol (e.g. blank
        lines or comments when the base version is unavailable, or deleted
        module-scope comments), the returned ``SymbolClassification`` will have
        ``has_unattributed_changes=True`` but still contain any symbols that
        *were* identified from other changed lines.  Import-line edits are
        attributed to the imported names instead (with unchanged top-level
        imports whose surrounding non-import statement partition is preserved
        filtered out) and do not set ``has_unattributed_changes``; a deleted
        line that is neither an import, a verified non-token blank line, a line
        inside a safe top-level ``if TYPE_CHECKING:`` block, nor part of a
        deleted definition does, unless the symbol enclosing it in the old file
        is itself modified or provably unchanged (an equal AST holds only a
        docstring, comment, or blank line there), because it otherwise maps to
        no changed new-file line and cannot be attributed.  A deleted line of
        the base version's leading module docstring is also attributed when
        docstrings may be stripped.  A changed new-file line that maps to no
        symbol is not unattributed when the base version is known and the line
        is a standalone comment, a verified non-token blank line (outside
        multi-line string/f-string/t-string literals), or inside a safe
        top-level ``if TYPE_CHECKING:`` block (so additions or deletions inside
        safe top-level ``if TYPE_CHECKING:`` blocks remain non-behavioral); when
        docstring stripping is enabled (``strip_docstrings`` is True) on a
        modified file and the line is part of the new leading module docstring;
        or on a newly added file when the line belongs only to safe
        non-executable statements (non-star imports, bare strings/docstrings,
        standalone comments, blank lines, or ``if TYPE_CHECKING:`` blocks
        without ``else``).  When a diff toggles the runtime safety status of any
        top-level ``if TYPE_CHECKING:`` guard between ``old_module`` and
        ``new_module`` (for example adding or removing ``TYPE_CHECKING = True``
        without editing lines inside the block), analysis fails closed (returns
        ``None``).  Any newly added file containing an unsafe executable
        top-level statement (including one sharing a line with a docstring or
        import via ``;``) fails closed (returns ``None``).  Finally, genuinely
        modified/removed symbols are transitively expanded to same-module
        callers via ``_expand_intra_module_callers``.
    """
    if github_pr_info is None and local_head_ref is None:
        local_head_ref = _resolve_local_head_sha(repo_root=repo_root)

    diff_content = _get_diff_content(
        file_path=file_path,
        base_branch=base_branch,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_diffs_cache=pr_diffs_cache,
        pr_head_ref=pr_head_ref,
        local_head_ref=local_head_ref,
        previous_file_path=previous_file_path,
    )

    effective_file_status = (
        file_status
        if diff_content is None
        else (file_status or _infer_file_status_from_diff(diff_content=diff_content))
    )
    cached_sources: SourcesCache = sources_cache if sources_cache is not None else {}

    def get_old_source() -> str | None:
        """Return the old-file source, fetching it at most once."""
        if "old" not in cached_sources:
            # A file added by the PR has no base version to fetch, and a renamed
            # file without previous_file_path must not fall back to file_path at
            # the base ref (which could be an unrelated replaced file).
            if effective_file_status == "added" or (effective_file_status == "renamed" and previous_file_path is None):
                cached_sources["old"] = None
            else:
                old_target_path = (
                    previous_file_path
                    if effective_file_status == "renamed" and previous_file_path is not None
                    else file_path
                )
                cached_sources["old"] = _fetch_old_file_source(
                    file_path=old_target_path,
                    base_branch=base_branch,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    local_head_ref=local_head_ref,
                    pr_base_ref=pr_base_ref,
                )
        return cached_sources["old"]

    def get_new_source() -> str | None:
        """Return the new-file source, fetching it at most once."""
        if "new" not in cached_sources:
            # A file removed by the PR has no new version to fetch.
            cached_sources["new"] = (
                None
                if effective_file_status == "removed"
                else _read_new_file_source(
                    file_path=file_path,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                )
            )
        return cached_sources["new"]

    # A test file moved across directories (or renamed without previous_file_path
    # to prove its directory did not change) may change its ancestor conftest.py
    # fixture scope even when byte-identical; fail closed so its tests run.
    if (
        effective_file_status == "renamed"
        and (file_path.name.startswith("test_") or file_path.stem.endswith("_test"))
        and (previous_file_path is None or previous_file_path.parent.resolve() != file_path.parent.resolve())
    ):
        return None

    if diff_content is None:
        if effective_file_status == "renamed" and previous_file_path is not None:
            old_source = get_old_source()
            new_source = get_new_source()
            if old_source is not None and new_source is not None and old_source == new_source:
                return SymbolClassification(modified_symbols=set(), new_symbols=set())
        return None

    has_deletions = _diff_has_deletions(diff_content=diff_content)
    old_symbol_map_state: dict[str, SymbolMap | None] = {}

    def get_old_symbol_map() -> SymbolMap | None:
        """Return the old-file line→symbol map, building it from the fetched source."""
        if "map" not in old_symbol_map_state:
            old_source = get_old_source()
            if old_source is None:
                old_symbol_map_state["map"] = None
            else:
                try:
                    old_symbol_map_state["map"] = _build_line_to_symbol_map(source=old_source)
                except (SyntaxError, ValueError) as exc:
                    logger.warning(
                        msg="Failed to parse base version of file",
                        extra={"file": str(file_path), "error": str(exc)},
                    )
                    old_symbol_map_state["map"] = None
        return old_symbol_map_state["map"]

    changed_lines = _parse_diff_for_changed_lines(diff_content=diff_content)
    if not changed_lines:
        if has_deletions:
            new_source = get_new_source()
            new_parsed = _parse_module(source=new_source, file_path=file_path)
            if new_source is not None and effective_file_status != "removed" and new_parsed is None:
                return None
            old_parsed = _parse_module(source=get_old_source(), file_path=file_path)
            strip_docstrings = _resolve_strip_docstrings(
                old_module=old_parsed,
                new_module=new_parsed,
                allow_docstring_stripping=allow_docstring_stripping,
                check_external_docstring_readers=check_external_docstring_readers,
            )
            module_pair_equal = (
                old_parsed is not None
                and new_parsed is not None
                and _nodes_behaviorally_equal(
                    old_node=old_parsed,
                    new_node=new_parsed,
                    strip_docstrings=strip_docstrings,
                )
            )
            if module_pair_equal:
                # Deleting a docstring, comment, or blank line removes nothing
                # executable, so nothing can break.
                return SymbolClassification(
                    modified_symbols=set(),
                    new_symbols=set(),
                    modified_members={},
                    has_unattributed_changes=False,
                )
            # Pure deletion — the removal symbols extracted from the diff enable
            # symbol-level narrowing instead of a conservative fallback.  The
            # parsed pair lets a docstring or comment removal inside an
            # unchanged symbol stay attributed.
            old_definition_nodes = _build_unambiguous_definition_nodes(body=old_parsed.body) if old_parsed else {}
            new_definition_nodes = _build_unambiguous_definition_nodes(body=new_parsed.body) if new_parsed else {}
            order_preserved = (
                old_parsed is not None
                and new_parsed is not None
                and _definition_order_preserved(
                    old_body=old_parsed.body,
                    new_body=new_parsed.body,
                    old_nodes=old_definition_nodes,
                    new_nodes=new_definition_nodes,
                    strip_docstrings=strip_docstrings,
                )
            )
            docstring_modified_symbols = _collect_docstring_modified_symbols(
                old_definition_nodes=old_definition_nodes,
                new_definition_nodes=new_definition_nodes,
                strip_docstrings=strip_docstrings,
            )
            getattr_modified_symbols = (
                {"__getattr__"}
                if _module_getattr_behaviorally_changed(
                    old_module=old_parsed,
                    new_module=new_parsed,
                    old_definition_nodes=old_definition_nodes,
                    new_definition_nodes=new_definition_nodes,
                    strip_docstrings=strip_docstrings,
                )
                else set()
            )
            module_defines_getattr = (
                old_parsed is not None
                and any("__getattr__" in _bound_names_in_scope(statement=stmt) for stmt in old_parsed.body)
            ) or (
                new_parsed is not None
                and any("__getattr__" in _bound_names_in_scope(statement=stmt) for stmt in new_parsed.body)
            )
            deletion_helper_modified_symbols = (
                _collect_deletion_modified_symbols(
                    old_module=old_parsed,
                    new_module=new_parsed,
                    old_definition_nodes=old_definition_nodes,
                    new_definition_nodes=new_definition_nodes,
                    strip_docstrings=strip_docstrings,
                )
                if module_defines_getattr
                else set()
            )
            old_source_for_deletions = get_old_source()
            old_blank_lines_del = (
                _source_comment_and_blank_lines(source=old_source_for_deletions, file_path=file_path)[1]
                if old_parsed is not None and old_source_for_deletions is not None
                else None
            )
            removal_symbols, has_unattributed, _ = _collect_removal_symbols(
                diff_content=diff_content,
                body_modified_symbols=(
                    docstring_modified_symbols | getattr_modified_symbols | deletion_helper_modified_symbols
                ),
                modified_members={},
                get_old_symbol_map=get_old_symbol_map,
                non_behavioral_members=(
                    _non_behavioral_class_members(
                        old_module=old_parsed,
                        new_module=new_parsed,
                        strip_docstrings=strip_docstrings,
                    )
                    if order_preserved
                    else {}
                ),
                non_behavioral_symbols=(
                    _behaviorally_equal_names(
                        old_nodes=old_definition_nodes,
                        new_nodes=new_definition_nodes,
                        strip_docstrings=strip_docstrings,
                        old_body=old_parsed.body,
                        new_body=new_parsed.body,
                    )
                    if order_preserved and old_parsed is not None and new_parsed is not None
                    else set()
                ),
                old_module_docstring_range=_module_docstring_range(module=old_parsed) if strip_docstrings else None,
                old_import_lines=_top_level_import_lines(module=old_parsed),
                new_import_lines=_top_level_import_lines(module=new_parsed),
                old_blank_lines=old_blank_lines_del,
                old_type_checking_lines=_type_checking_only_lines(module=old_parsed)
                if old_parsed is not None
                else None,
            )
            if (
                old_parsed is not None
                and new_parsed is not None
                and _unsafe_type_checking_guard_dumps(module=old_parsed)
                != _unsafe_type_checking_guard_dumps(module=new_parsed)
            ):
                return None
            unchanged_import_names = _unchanged_import_binding_names(
                old_module=old_parsed,
                new_module=new_parsed,
            )
            removal_symbols = (
                (removal_symbols - unchanged_import_names)
                | docstring_modified_symbols
                | getattr_modified_symbols
                | deletion_helper_modified_symbols
            )
            has_runtime_docstring_change = _has_runtime_docstring_change(
                old_module=old_parsed,
                new_module=new_parsed,
                strip_docstrings=strip_docstrings,
                file_status=effective_file_status,
                has_deletions=has_deletions,
            )
            if not has_runtime_docstring_change and _has_unattributed_scope_docstring_change(
                old_module=old_parsed,
                new_module=new_parsed,
                attributed_symbols=removal_symbols,
                strip_docstrings=strip_docstrings,
            ):
                has_runtime_docstring_change = True
            expanded_removal_members: dict[str, set[str]] = {}
            if new_parsed is not None and new_source is not None and removal_symbols:
                new_class_members_map = _build_line_to_symbol_map(source=new_source).class_members
                removal_symbols, expanded_removal_members = _expand_intra_module_callers(
                    new_module=new_parsed,
                    modified_symbols=removal_symbols,
                    excluded_symbols=set(),
                    modified_members={},
                    class_members_map=new_class_members_map,
                    allow_member_narrowing=not has_unattributed,
                )
            removal_static_defined_symbols: frozenset[str] | None = None
            if "__getattr__" in removal_symbols:
                if old_parsed is not None and new_parsed is not None:
                    removal_static_defined_symbols = _static_top_level_defined_names(
                        module=old_parsed
                    ) & _static_top_level_defined_names(module=new_parsed)
                elif old_parsed is None and new_parsed is not None:
                    removal_static_defined_symbols = frozenset()
            return SymbolClassification(
                modified_symbols=removal_symbols,
                new_symbols=set(),
                modified_members=expanded_removal_members,
                has_unattributed_changes=has_unattributed,
                has_runtime_docstring_change=has_runtime_docstring_change,
                static_defined_symbols=removal_static_defined_symbols,
            )
        return SymbolClassification(modified_symbols=set(), new_symbols=set())

    # In remote mode the PR head version is fetched so symbol map line numbers
    # align with the diff.
    source = get_new_source()
    if source is None:
        return None

    try:
        new_module = ast.parse(source=source)
    except (SyntaxError, ValueError) as exc:  # fmt: skip
        logger.warning(
            msg="Error parsing new file version",
            extra={"file": str(file_path), "error": str(exc)},
        )
        return None

    old_module = _parse_module(source=get_old_source(), file_path=file_path)
    strip_docstrings = _resolve_strip_docstrings(
        old_module=old_module,
        new_module=new_module,
        allow_docstring_stripping=allow_docstring_stripping,
        check_external_docstring_readers=check_external_docstring_readers,
    )
    if old_module is not None and _nodes_behaviorally_equal(
        old_node=old_module,
        new_node=new_module,
        strip_docstrings=strip_docstrings,
    ):
        # The whole file differs only in comments, blank lines, formatting, or
        # docstrings: every changed line is non-behavioural.
        return SymbolClassification(
            modified_symbols=set(),
            new_symbols=set(),
            modified_members={},
            has_unattributed_changes=False,
        )

    # The symbol map is only needed once the whole-file fast path is ruled out.
    try:
        symbol_map = _build_line_to_symbol_map(source=source)
    except SyntaxError as exc:
        logger.warning(
            msg="Error building symbol map",
            extra={"file": str(file_path), "error": str(exc)},
        )
        return None

    source_lines = _split_lines_lf(text=source)
    is_added_file = effective_file_status == "added"
    new_module_docstring_range = (
        _module_docstring_range(module=new_module) if (strip_docstrings and not is_added_file) else None
    )
    standalone_comment_lines, non_token_blank_lines = (
        _source_comment_and_blank_lines(source=source, file_path=file_path)
        if (old_module is not None or is_added_file)
        else (set(), set())
    )
    new_type_checking_lines = _type_checking_only_lines(module=new_module) if old_module is not None else set()
    safe_added_lines, unsafe_added_lines = (
        _added_file_safe_and_unsafe_lines(module=new_module) if is_added_file else (set(), set())
    )

    has_unattributed = False
    if old_module is not None and (
        _unsafe_type_checking_guard_dumps(module=old_module) != _unsafe_type_checking_guard_dumps(module=new_module)
    ):
        return None
    body_modified_symbols: set[str] = set()
    for line_number in changed_lines:
        if is_added_file and line_number in unsafe_added_lines:
            # Executable or unsafe module-level statement on a newly added file
            # (including semicolon-joined statements such as `"""doc"""; run()`)
            # — conservative fallback.
            return None
        found = False
        for start_line, end_line, symbol_name in symbol_map.top_level:
            if start_line <= line_number <= end_line:
                body_modified_symbols.add(symbol_name)
                found = True
                break
        if not found:
            # Changed line is outside any top-level symbol.  Check whether
            # the line is "safe" (import, comment, blank, or string literal)
            # or potentially impactful executable code.
            if line_number <= len(source_lines):
                line_content = source_lines[line_number - 1].strip()
                if (old_module is not None or is_added_file) and (
                    line_number in standalone_comment_lines
                    or (old_module is not None and line_number in non_token_blank_lines)
                    or (old_module is not None and line_number in new_type_checking_lines)
                    or (
                        new_module_docstring_range is not None
                        and new_module_docstring_range[0] <= line_number <= new_module_docstring_range[1]
                    )
                ):
                    # A comment, verified non-token blank line, safe TYPE_CHECKING
                    # block line, or leading module docstring line reaches no
                    # runtime AST once a base version or added-file status rules
                    # out hidden edits.
                    continue
                if is_added_file and (line_number in safe_added_lines or not line_content):
                    continue
                if not line_content:
                    has_unattributed = True
                elif line_content.startswith(("import ", "from ")):
                    # Import edits are attributed to the imported names (via
                    # removal_symbols), so they are not unattributed changes.
                    if _extract_imported_names(line=line_content) is None:
                        has_unattributed = True
                elif line_content.startswith((
                    "#",
                    "@",
                    '"""',
                    "'''",
                    '"',
                    "'",
                    "if TYPE_CHECKING:",
                    "if typing.TYPE_CHECKING:",
                    ")",  # Closing paren of multi-line import/expression.
                    # If the opening line (e.g. "setup(") is also changed,
                    # it triggers fallback before we reach ")".  A standalone
                    # ")" diff without its opener is rare but possible (e.g.
                    # reformatting); accepted as low-risk over-narrowing.
                    "__all__",
                )):
                    has_unattributed = True
                elif re.match(pattern=r"^[A-Za-z_]\w*(?:\s+as\s+\w+)?\s*,\s*$", string=line_content):
                    # Import continuation line (e.g. "TIMEOUT_2MIN," inside
                    # a multi-line "from ... import (...)" block).
                    # Trailing comma is required to avoid matching bare identifiers.
                    # NOTE: This also matches identifiers inside module-level tuples/lists
                    # (e.g. "HandlerA," in a registry tuple).  In practice, such
                    # constructs are ast.Assign nodes whose line ranges are tracked
                    # in the symbol map, so their inner lines are attributed before
                    # reaching this branch.  The regex only fires for truly
                    # unattributed lines (outside all symbol ranges).
                    has_unattributed = True
                else:
                    # Executable module-level code — conservative fallback
                    return None
            else:
                return None

    # Definition nodes and the relative-order check are computed once per call and
    # shared by the member classification, the behavioural filter, and deletion
    # attribution.
    old_definition_nodes = _build_unambiguous_definition_nodes(body=old_module.body) if old_module else {}
    new_definition_nodes = _build_unambiguous_definition_nodes(body=new_module.body)
    order_preserved = old_module is not None and _definition_order_preserved(
        old_body=old_module.body,
        new_body=new_module.body,
        old_nodes=old_definition_nodes,
        new_nodes=new_definition_nodes,
        strip_docstrings=strip_docstrings,
    )

    non_behavioral_members = (
        _non_behavioral_class_members(
            old_module=old_module,
            new_module=new_module,
            strip_docstrings=strip_docstrings,
        )
        if order_preserved
        else {}
    )
    modified_members = _classify_modified_members(
        symbol_map=symbol_map,
        changed_lines=changed_lines,
        class_symbols=body_modified_symbols,
        non_behavioral_members=non_behavioral_members,
    )
    non_behavioral_symbols = (
        _behaviorally_equal_names(
            old_nodes=old_definition_nodes,
            new_nodes=new_definition_nodes,
            strip_docstrings=strip_docstrings,
            old_body=old_module.body,
            new_body=new_module.body,
        )
        if order_preserved and old_module is not None
        else set()
    )
    docstring_modified_symbols = _collect_docstring_modified_symbols(
        old_definition_nodes=old_definition_nodes,
        new_definition_nodes=new_definition_nodes,
        strip_docstrings=strip_docstrings,
    )
    getattr_modified_symbols = (
        {"__getattr__"}
        if has_deletions
        and effective_file_status != "added"
        and _module_getattr_behaviorally_changed(
            old_module=old_module,
            new_module=new_module,
            old_definition_nodes=old_definition_nodes,
            new_definition_nodes=new_definition_nodes,
            strip_docstrings=strip_docstrings,
        )
        else set()
    )
    module_defines_getattr = (
        old_module is not None
        and any("__getattr__" in _bound_names_in_scope(statement=stmt) for stmt in old_module.body)
    ) or any("__getattr__" in _bound_names_in_scope(statement=stmt) for stmt in new_module.body)
    deletion_helper_modified_symbols = (
        _collect_deletion_modified_symbols(
            old_module=old_module,
            new_module=new_module,
            old_definition_nodes=old_definition_nodes,
            new_definition_nodes=new_definition_nodes,
            strip_docstrings=strip_docstrings,
        )
        if has_deletions and effective_file_status != "added" and module_defines_getattr
        else set()
    )
    old_source_text = get_old_source()
    old_blank_lines = (
        _source_comment_and_blank_lines(source=old_source_text, file_path=file_path)[1]
        if old_module is not None and old_source_text is not None
        else None
    )
    removal_symbols, has_unattributed_deletions, class_scope_deletions = _collect_removal_symbols(
        diff_content=diff_content,
        body_modified_symbols=(
            body_modified_symbols
            | docstring_modified_symbols
            | getattr_modified_symbols
            | deletion_helper_modified_symbols
        ),
        modified_members=modified_members,
        get_old_symbol_map=get_old_symbol_map,
        non_behavioral_members=non_behavioral_members,
        non_behavioral_symbols=non_behavioral_symbols,
        old_module_docstring_range=_module_docstring_range(module=old_module) if strip_docstrings else None,
        old_import_lines=_top_level_import_lines(module=old_module),
        new_import_lines=_top_level_import_lines(module=new_module),
        old_blank_lines=old_blank_lines,
        old_type_checking_lines=_type_checking_only_lines(module=old_module) if old_module is not None else None,
    )
    has_unattributed = has_unattributed or has_unattributed_deletions
    has_runtime_docstring_change = _has_runtime_docstring_change(
        old_module=old_module,
        new_module=new_module,
        strip_docstrings=strip_docstrings,
        changed_lines=changed_lines,
        file_status=effective_file_status,
        has_deletions=has_deletions,
    )

    if has_unattributed_deletions:
        # An unattributed deletion may have removed something at class scope in a
        # class we cannot name, so no member narrowing is trustworthy either.
        modified_members = {}
    for class_name in class_scope_deletions:
        modified_members.pop(class_name, None)

    unchanged_import_names = _unchanged_import_binding_names(
        old_module=old_module,
        new_module=new_module,
    )
    removal_symbols = removal_symbols - unchanged_import_names

    # Non-behavioural edits (docstrings, comments, formatting) never reach the
    # AST, so a symbol that only saw such edits is not modified.  Class members
    # were filtered before transitive expansion; a dropped class takes its member
    # narrowing with it.  Removal-derived names always stay reported (unless the
    # exact same top-level import binding survived unchanged across revisions):
    # a name removed here and re-bound by an import from a different module can
    # still change behaviour.
    modified_symbols = (
        (body_modified_symbols - non_behavioral_symbols)
        | removal_symbols
        | docstring_modified_symbols
        | getattr_modified_symbols
        | deletion_helper_modified_symbols
    )
    if not has_runtime_docstring_change and _has_unattributed_scope_docstring_change(
        old_module=old_module,
        new_module=new_module,
        attributed_symbols=modified_symbols,
        strip_docstrings=strip_docstrings,
    ):
        has_runtime_docstring_change = True
    modified_members = {
        class_name: members for class_name, members in modified_members.items() if class_name in modified_symbols
    }

    # --- Additive-change classification ---

    # If the entire file is new, all symbols are new additions.
    if effective_file_status == "added":
        return SymbolClassification(
            modified_symbols=set(),
            new_symbols=modified_symbols,
            modified_members=modified_members,
            has_unattributed_changes=has_unattributed,
        )

    # Identify candidate new symbols: symbols where EVERY top-level occurrence's
    # entire line range falls within the changed lines (i.e. every line is an addition).
    # Requiring every occurrence prevents a newly-added rebinding of an existing
    # symbol (e.g. `my_fixture = wrap(my_fixture)`) from misclassifying it as new.
    symbol_ranges: dict[str, list[tuple[int, int]]] = {}
    for start_line, end_line, symbol_name in symbol_map.top_level:
        if symbol_name not in modified_symbols:
            continue
        symbol_ranges.setdefault(symbol_name, []).append((start_line, end_line))

    unchanged_binding_names: set[str] = set()
    for stmt in new_module.body:
        bound_names = _bound_names_in_scope(statement=stmt)
        overlapping_names = bound_names & modified_symbols
        if "*" not in bound_names and not overlapping_names:
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.decorator_list:
            stmt_start = min(decorator.lineno for decorator in stmt.decorator_list)
        else:
            stmt_start = stmt.lineno
        stmt_end = stmt.end_lineno or stmt.lineno
        if not all(line_num in changed_lines for line_num in range(stmt_start, stmt_end + 1)):
            if "*" in bound_names:
                unchanged_binding_names.update(modified_symbols)
            else:
                unchanged_binding_names.update(overlapping_names)

    old_defines_getattr = (
        any("__getattr__" in _bound_names_in_scope(statement=stmt) for stmt in old_module.body)
        if old_module is not None
        else (has_deletions or any("__getattr__" in _bound_names_in_scope(statement=stmt) for stmt in new_module.body))
    )
    candidate_new: set[str] = (
        set()
        if old_defines_getattr
        else {
            symbol_name
            for symbol_name, ranges in symbol_ranges.items()
            if symbol_name != "__getattr__"
            and symbol_name not in unchanged_binding_names
            and all(
                line_num in changed_lines
                for start_line, end_line in ranges
                for line_num in range(start_line, end_line + 1)
            )
        }
    )

    truly_new: set[str] = set()
    truly_modified: set[str] = modified_symbols

    if candidate_new:
        if not has_deletions and effective_file_status != "renamed":
            # Optimization: if the diff has no deletions and the file was not
            # renamed, existing code was not removed, so fully-added symbols
            # are confirmed as new.
            truly_new = candidate_new
            truly_modified = modified_symbols - truly_new
        else:
            # Deletions exist — need to check old file to distinguish rewrites
            # from genuine additions.
            old_symbol_map = get_old_symbol_map()
            if old_symbol_map is not None:
                old_symbols = {symbol_name for _, _, symbol_name in old_symbol_map.top_level}
                old_has_star_import = False
                if old_module is not None:
                    old_bound_names = {
                        name for stmt in old_module.body for name in _bound_names_in_scope(statement=stmt)
                    }
                    if "*" in old_bound_names:
                        old_has_star_import = True
                    else:
                        old_symbols |= old_bound_names

                if not old_has_star_import:
                    old_class_members = {
                        class_name: set(class_info.members)
                        for class_name, class_info in old_symbol_map.class_members.items()
                    }
                    truly_new = {symbol_name for symbol_name in candidate_new if symbol_name not in old_symbols}
                    truly_modified = modified_symbols - truly_new

                    # Enhance modified_members: exclude newly-added class members
                    for class_name, members in list(modified_members.items()):
                        old_members_for_class = old_class_members.get(class_name)
                        if old_members_for_class is not None:
                            # Remove members that didn't exist in old version (they're new)
                            filtered_members = members & old_members_for_class
                            if filtered_members:
                                modified_members[class_name] = filtered_members
                            else:
                                # All members are new — remove class from modified_members
                                del modified_members[class_name]

    truly_modified, modified_members = _expand_intra_module_callers(
        new_module=new_module,
        modified_symbols=truly_modified,
        excluded_symbols=truly_new,
        modified_members=modified_members,
        class_members_map=symbol_map.class_members,
        allow_member_narrowing=not has_unattributed_deletions,
    )
    for class_name in class_scope_deletions:
        modified_members.pop(class_name, None)

    static_defined_symbols: frozenset[str] | None = None
    if "__getattr__" in truly_modified:
        static_defined_symbols = (
            _static_top_level_defined_names(module=old_module) & _static_top_level_defined_names(module=new_module)
            if old_module is not None
            else frozenset()
        )
    return SymbolClassification(
        modified_symbols=truly_modified,
        new_symbols=truly_new,
        modified_members=modified_members,
        has_unattributed_changes=has_unattributed,
        has_runtime_docstring_change=has_runtime_docstring_change,
        static_defined_symbols=static_defined_symbols,
    )


def _find_relevant_conftests_helper(test_file: Path, repo_root: Path) -> set[Path]:
    """Find in-repo ``conftest.py`` files in the test's directory hierarchy.

    Resolves discovered ``conftest.py`` paths and skips any symlink resolving
    outside ``repo_root`` so paths align with ``conftest_plugin_map`` keys.

    Args:
        test_file: Test file path.
        repo_root: Repository root path.

    Returns:
        Set of resolved in-repo ``conftest.py`` file paths.
    """
    relevant: set[Path] = set()
    current = test_file.parent.resolve()
    repo_root_resolved = repo_root.resolve()

    # Safety limit to prevent infinite loops
    max_iterations = MAX_CONFTEST_SEARCH_ITERATIONS
    iteration = 0

    while iteration < max_iterations:
        iteration += 1
        conftest = current / "conftest.py"
        if conftest.exists():
            resolved_conftest = conftest.resolve()
            if resolved_conftest.is_relative_to(repo_root_resolved):
                relevant.add(resolved_conftest)

        if current == repo_root_resolved:
            break

        # Safety check to prevent infinite loop
        parent = current.parent.resolve()
        if parent == current:  # Reached filesystem root
            break
        current = parent

    return relevant


def _discover_static_pytest_plugin_paths(
    conftest_path: Path,
    repo_root: Path,
    unresolved_modules_out: set[str] | None = None,
) -> set[Path]:
    """Transitively discover static in-repo ``pytest_plugins`` file paths from a conftest.

    Parses ``conftest_path`` and any statically referenced in-repo
    ``pytest_plugins`` modules recursively, matching Python's package-over-module
    precedence (``<pkg>/__init__.py`` before ``<pkg>.py``) and enforcing both
    lexical and resolved containment inside ``repo_root``.  Whenever neither
    ``<module>/__init__.py`` nor ``<module>.py`` exists on disk (whether a
    deleted dotted plugin whose directory still contains non-Python files, a
    deleted single-segment plugin, or an external plugin), records the module
    name in ``unresolved_modules_out`` when provided so callers can match both
    candidate paths (``<module>.py`` and ``<module>/__init__.py``) against
    changed or renamed repository paths without guessing a single layout.

    Args:
        conftest_path: Path to a ``conftest.py`` file.
        repo_root: Repository root path.
        unresolved_modules_out: Optional set populated in place with static
            valid-identifier ``pytest_plugins`` module names where neither
            ``<module>/__init__.py`` nor ``<module>.py`` exists on disk.

    Returns:
        Set of resolved in-repo ``pytest_plugins`` module file paths.
    """
    resolved_root = repo_root.resolve()
    try:
        source = conftest_path.read_text(encoding="utf-8")
        root_tree = ast.parse(source=source, filename=str(conftest_path))
    except (SyntaxError, UnicodeDecodeError, OSError) as exc:
        logger.info(
            msg="Failed to parse conftest for static pytest_plugins",
            extra={"file": str(conftest_path), "error": str(exc)},
        )
        return set()

    plugin_modules, is_dynamic = _extract_static_pytest_plugins(tree=root_tree)
    if is_dynamic or not plugin_modules:
        return set()

    discovered_paths: set[Path] = set()
    visited_modules: set[str] = set()
    pending_modules = list(plugin_modules)

    while pending_modules:
        module_name = pending_modules.pop()
        if module_name in visited_modules:
            continue
        visited_modules.add(module_name)
        module_parts = module_name.split(".")
        if not module_parts or not all(part.isidentifier() for part in module_parts):
            continue
        module_base = resolved_root.joinpath(*module_parts)
        package_candidate = module_base / "__init__.py"
        module_candidate = module_base.with_suffix(".py")
        if package_candidate.is_file():
            candidate_path = package_candidate
        elif module_candidate.is_file():
            candidate_path = module_candidate
        else:
            if unresolved_modules_out is not None:
                unresolved_modules_out.add(module_name)
            continue

        if not candidate_path.is_relative_to(resolved_root):
            continue
        resolved_candidate = candidate_path.resolve()
        if not resolved_candidate.is_relative_to(resolved_root):
            continue
        discovered_paths.add(resolved_candidate)
        try:
            plugin_source = resolved_candidate.read_text(encoding="utf-8")
            plugin_tree = ast.parse(source=plugin_source, filename=str(resolved_candidate))
        except (SyntaxError, UnicodeDecodeError, OSError) as exc:
            logger.info(
                msg="Failed to parse static pytest_plugins module",
                extra={"file": str(resolved_candidate), "error": str(exc)},
            )
            continue
        nested_modules, nested_is_dynamic = _extract_static_pytest_plugins(tree=plugin_tree)
        if not nested_is_dynamic:
            pending_modules.extend(nested_modules)

    return discovered_paths


def _expand_transitive_imports(
    initial_paths: set[Path],
    seed_to_visit: set[Path],
    repo_root: Path,
    initial_visited: set[Path] | None = None,
    star_imports_out: set[Path] | None = None,
    package_submodule_imports_out: dict[Path, set[str]] | None = None,
    transitive_deps_out: set[Path] | None = None,
    max_depth: int = MAX_TRANSITIVE_IMPORT_DEPTH,
) -> set[Path]:
    """Expand direct imports up to ``max_depth`` hops.

    Args:
        initial_paths: Paths already included in the returned closure.
        seed_to_visit: Initial frontier of paths whose imports are walked.
        repo_root: Repository root path for resolving imports.
        initial_visited: Optional paths already processed that should not be
            re-parsed.
        star_imports_out: Optional set populated in place with resolved file
            paths imported via ``from mod import *`` by visited modules.
        package_submodule_imports_out: Optional mapping populated in place from
            resolved package ``__init__.py`` paths to submodule names imported
            via ``from pkg import submod`` by visited modules.
        transitive_deps_out: Optional set populated in place with every resolved
            file path imported by a visited module (excluding paths only present
            in ``initial_paths`` unless also imported by a visited module).
        max_depth: Maximum number of expansion levels to walk from
            ``seed_to_visit`` (defaults to ``MAX_TRANSITIVE_IMPORT_DEPTH``).

    Returns:
        Set containing ``initial_paths`` plus all transitively resolved Python
        dependencies within ``max_depth`` hops.
    """
    discovered = set(initial_paths)
    visited: set[Path] = set(initial_visited) if initial_visited is not None else set()
    to_visit = list(seed_to_visit)
    current_depth = 0
    collect_opaque_details = star_imports_out is not None or package_submodule_imports_out is not None

    while to_visit and current_depth < max_depth:
        current_level = to_visit[:]
        to_visit = []

        for dep_file in current_level:
            if dep_file in visited or dep_file.suffix != ".py" or not dep_file.is_file():
                continue

            visited.add(dep_file)
            if collect_opaque_details:
                dep_imports: set[str] = set()
                try:
                    dep_source = dep_file.read_text(encoding="utf-8")
                    dep_tree = ast.parse(source=dep_source, filename=str(dep_file))
                    dep_visitor = ImportVisitor()
                    dep_visitor.visit(node=dep_tree)
                    dep_imports = dep_visitor.imports
                    dep_star_imports, dep_pkg_submod_imports = _resolve_visitor_opaque_import_details(
                        visitor=dep_visitor,
                        repo_root=repo_root,
                    )
                    if star_imports_out is not None:
                        star_imports_out.update(dep_star_imports)
                    if package_submodule_imports_out is not None:
                        for package_path, submodule_names in dep_pkg_submod_imports.items():
                            package_submodule_imports_out.setdefault(package_path, set()).update(submodule_names)
                except (SyntaxError, UnicodeDecodeError, OSError) as exc:
                    logger.info(
                        msg="Error extracting imports from file",
                        extra={"file": str(dep_file), "error": str(exc)},
                    )
            else:
                dep_imports = _extract_imports_from_file(file_path=dep_file)
            resolved = _resolve_imports_helper(imports=dep_imports, repo_root=repo_root)

            for resolved_file in resolved:
                if transitive_deps_out is not None:
                    transitive_deps_out.add(resolved_file)
                if resolved_file not in discovered:
                    discovered.add(resolved_file)
                    to_visit.append(resolved_file)

        current_depth += 1

    return discovered


def _analyze_single_test_dependencies(
    marked_test: MarkedTest,
    repo_root: Path,
    marker_names: set[str],
    conftest_plugin_map: dict[Path, set[Path]] | None = None,
) -> tuple[
    set[Path],
    set[Path],
    set[Path],
    frozenset[Path],
    set[Path],
    set[str],
    dict[Path, set[str]],
    set[Path],
    set[Path],
    dict[Path, set[str]],
    set[Path],
    dict[Path, set[str]],
    bool | None,
]:
    """Analyze dependencies for a single marked test (static method for parallel execution).

    Keeps static ``pytest_plugins`` module paths in ``plugin_dependencies``
    separate from Python-import ``dependencies``, and tracks the test file's
    own transitive Python-import closure in ``test_file_dependencies``
    separately from the conftest/plugin transitive closure in
    ``conftest_dependencies`` (keeping
    ``dependencies = test_file_dependencies | conftest_and_plugin_closure``
    for backward compatibility).

    Args:
        marked_test: Test to analyze.
        repo_root: Repository root path.
        marker_names: Set of marker names.
        conftest_plugin_map: Optional mapping from each resolved ``conftest.py``
            path to its statically resolved in-repo ``pytest_plugins`` module
            paths.

    Returns:
        Tuple of ``(dependencies, test_file_dependencies,
        transitive_test_file_dependencies, conftest_dependencies,
        plugin_dependencies, fixtures, symbol_imports, direct_opaque_imports,
        direct_star_imports, direct_package_submodule_imports,
        transitive_star_imports, transitive_package_submodule_imports,
        has_relative_imports)``.
    """
    dependencies: set[Path] = set()
    test_file_dependencies: set[Path] = set()
    transitive_test_file_dependencies: set[Path] = set()
    conftest_dependencies: frozenset[Path] = frozenset()
    plugin_dependencies: set[Path] = set()
    fixtures: set[str] = set()
    symbol_imports: dict[Path, set[str]] = {}
    direct_opaque_imports: set[Path] = set()
    direct_star_imports: set[Path] = set()
    direct_package_submodule_imports: dict[Path, set[str]] = {}
    transitive_star_imports: set[Path] = set()
    transitive_package_submodule_imports: dict[Path, set[str]] = {}
    has_relative_imports: bool | None = None

    try:
        # Extract direct imports from test file
        imports = _extract_imports_from_file(file_path=marked_test.file_path)
        direct_test_deps = _resolve_imports_helper(imports=imports, repo_root=repo_root)

        # Extract symbol-level, direct opaque, star, and package submodule imports
        # for the test file itself
        test_source = _read_intermediate_source(
            file_path=marked_test.file_path,
            repo_root=repo_root,
        )
        if test_source is not None:
            try:
                test_tree = ast.parse(source=test_source, filename=str(marked_test.file_path))
                test_visitor = ImportVisitor()
                test_visitor.visit(node=test_tree)
                has_relative_imports = test_visitor.has_relative_imports
                symbol_imports, direct_opaque_imports = _resolve_visitor_symbol_imports(
                    visitor=test_visitor,
                    repo_root=repo_root,
                )
                direct_star_imports, direct_package_submodule_imports = _resolve_visitor_opaque_import_details(
                    visitor=test_visitor,
                    repo_root=repo_root,
                )
            except SyntaxError as exc:
                logger.info(
                    msg="Error extracting imports from file",
                    extra={"file": str(marked_test.file_path), "error": str(exc)},
                )

        # Extract fixtures used by the test
        fixtures = _extract_fixtures_from_file(file_path=marked_test.file_path, marker_names=marker_names)

        # Add conftest files in the test's directory hierarchy and track their
        # static pytest_plugins separately from Python-import dependencies
        conftest_deps = _find_relevant_conftests_helper(test_file=marked_test.file_path, repo_root=repo_root)
        if conftest_plugin_map:
            for conftest_dep in conftest_deps:
                plugin_dependencies.update(conftest_plugin_map.get(conftest_dep, set()))

        # Analyze transitive imports separately for test-originated imports vs
        # conftest/plugin imports so conftest narrowing cannot clear the test's
        # own transitive non-conftest dependencies
        test_file_dependencies = _expand_transitive_imports(
            initial_paths={marked_test.file_path} | direct_test_deps,
            seed_to_visit=direct_test_deps,
            repo_root=repo_root,
            initial_visited={marked_test.file_path},
            star_imports_out=transitive_star_imports,
            package_submodule_imports_out=transitive_package_submodule_imports,
            transitive_deps_out=transitive_test_file_dependencies,
        )
        # Seed from conftest/plugin files with max_depth=MAX_TRANSITIVE_IMPORT_DEPTH + 1
        # so depth 0 discovers direct conftest/plugin imports and the remaining
        # MAX_TRANSITIVE_IMPORT_DEPTH levels match test_file_dependencies
        # (covering conftest -> inter -> hop2 -> changed_file).
        conftest_and_plugin_closure = _expand_transitive_imports(
            initial_paths=conftest_deps,
            seed_to_visit=conftest_deps | plugin_dependencies,
            repo_root=repo_root,
            max_depth=MAX_TRANSITIVE_IMPORT_DEPTH + 1,
        )
        conftest_dependencies = frozenset(conftest_and_plugin_closure)
        dependencies = test_file_dependencies | conftest_and_plugin_closure

    except (SyntaxError, UnicodeDecodeError, OSError) as exc:  # fmt: skip
        logger.info(
            msg="Error analyzing test dependencies", extra={"file": str(marked_test.file_path), "error": str(exc)}
        )

    return (
        dependencies,
        test_file_dependencies,
        transitive_test_file_dependencies,
        conftest_dependencies,
        plugin_dependencies,
        fixtures,
        symbol_imports,
        direct_opaque_imports,
        direct_star_imports,
        direct_package_submodule_imports,
        transitive_star_imports,
        transitive_package_submodule_imports,
        has_relative_imports,
    )


def _expand_used_fixtures(
    direct_fixtures: set[str],
    fixtures_dict: dict[str, Fixture],
) -> set[str]:
    """Expand direct fixture names to include transitive fixture dependencies.

    Follows ``Fixture.fixture_deps`` to build the full closure of fixtures
    that will execute when the test runs, ensuring fixture narrowing
    considers indirect fixture chains.

    Args:
        direct_fixtures: Fixture names directly used by the test.
        fixtures_dict: Dictionary of all known fixtures.

    Returns:
        Set of all fixture names reachable from direct_fixtures.
    """
    used_fixtures = set(direct_fixtures)
    pending = list(direct_fixtures)

    while pending:
        fixture_name = pending.pop()
        fixture = fixtures_dict.get(fixture_name)
        if fixture is None:
            continue

        for dependency_name in fixture.fixture_deps:
            if dependency_name not in used_fixtures:
                used_fixtures.add(dependency_name)
                pending.append(dependency_name)

    return used_fixtures


def _iter_runtime_ast_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Yield AST nodes conservatively for nested statements.

    Nested ``if TYPE_CHECKING:`` blocks are traversed along both branches
    because ``TYPE_CHECKING`` or ``typing`` may be rebound or locally
    shadowed; provably inert top-level guards are skipped separately via
    ``_safe_type_checking_stmt_indices``.

    Args:
        node: Root AST node to traverse.

    Yields:
        Every AST node rooted at ``node``.
    """
    yield from ast.walk(node=node)


@dataclass(frozen=True)
class _BareModuleAttrAccesses:
    """Attribute accesses made against a bare-imported module in an intermediate file.

    Attributes:
        accessed_attrs: Every attribute name read via ``<alias>.<attr>`` across
            runtime code in the intermediate module.
        import_time_attrs: Attribute names read at module import time (top-level
            statements, decorators, class bases/body, function/method header
            defaults/annotations/decorators, and top-level assignments).
        attrs_by_top_level_symbol: Mapping of top-level symbol name in the
            intermediate module to the attribute names of the target module
            read within that symbol.
        alias_root_names: Top-level root identifier names bound by the bare
            module import(s) (never treated as proven-safe exports).
        sibling_attr_chains: Full attribute-name chains rooted at an
            ``alias_root_names`` identifier that diverged onto a sibling
            submodule/attribute rather than matching the target module chain
            (used to detect sibling-module access via a shared ancestor package
            without re-parsing).
    """

    accessed_attrs: frozenset[str]
    import_time_attrs: frozenset[str]
    attrs_by_top_level_symbol: dict[str, frozenset[str]]
    alias_root_names: frozenset[str]
    sibling_attr_chains: frozenset[tuple[str, ...]] = frozenset()


@dataclass(frozen=True)
class _ResolvedIntermediateAccess:
    """Resolved symbol accesses and bare-import alias root names for an intermediate module.

    Attributes:
        accessed_symbols: Symbol names in ``changed_file`` accessed by the
            intermediate module (combining clean bare-module ``<alias>.<attr>``
            reads and explicit ``from changed_file import name`` imports).
        alias_root_names: Top-level root identifier names bound by the bare
            module import(s) of ``changed_file`` in the intermediate module.
        sibling_attr_chains: Full attribute-name chains rooted at an
            ``alias_root_names`` identifier that diverged onto a sibling
            submodule/attribute rather than matching ``changed_file``.
        explicit_from_symbols: Symbol names explicitly imported at runtime via
            ``from changed_file import name`` in the intermediate module.
    """

    accessed_symbols: frozenset[str]
    alias_root_names: frozenset[str]
    sibling_attr_chains: frozenset[tuple[str, ...]] = frozenset()
    explicit_from_symbols: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Hop2EvaluationResult:
    """Outcome of evaluating bounded hop-2 paths ``intermediate -> hop2 -> changed_file``.

    Attributes:
        found_path: ``True`` if at least one hop-2 candidate reached ``changed_file``.
        fail_closed: ``True`` if any hop-2 path could not be proven safe (unreadable,
            opaque/escaped, import-time execution, alias re-export, or depth > 2).
        fail_reason: Human-readable dependency description when ``fail_closed`` is ``True``.
        affected_caller_symbols: Symbols in the caller's imports from
            ``intermediate`` affected via a clean hop-2 path (empty when
            ``fail_closed`` is ``True``).
    """

    found_path: bool
    fail_closed: bool
    fail_reason: str | None = None
    affected_caller_symbols: frozenset[str] = frozenset()


def _unwrap_attribute_chain(attr_node: ast.Attribute) -> tuple[ast.expr, list[str], list[ast.Attribute]]:
    """Unwrap nested ``ast.Attribute`` nodes into base expression and attribute path.

    Args:
        attr_node: Outermost ``ast.Attribute`` node.

    Returns:
        Tuple ``(base_expr, attr_names, attr_nodes)`` ordered left-to-right
        from ``base_expr`` outward.
    """
    attr_names: list[str] = []
    attr_nodes: list[ast.Attribute] = []
    current: ast.expr = attr_node
    while isinstance(current, ast.Attribute):
        attr_names.append(current.attr)
        attr_nodes.append(current)
        current = current.value
    attr_names.reverse()
    attr_nodes.reverse()
    return current, attr_names, attr_nodes


def _literal_string_sequence(expr: ast.expr) -> set[str] | None:
    """Return literal string elements of a list/tuple/set expression, or ``None`` if dynamic.

    Args:
        expr: AST expression assigned or appended to ``__all__``.

    Returns:
        Set of string values when ``expr`` is a list, tuple, or set containing
        only string constants; ``None`` otherwise (fail-closed).
    """
    if not isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return None
    names: set[str] = set()
    for element in expr.elts:
        if isinstance(element, ast.Constant) and isinstance(element.value, str):
            names.add(element.value)
        else:
            return None
    return names


def _stmt_may_export_names_in_all(stmt: ast.stmt, names: frozenset[str]) -> bool:
    """Return whether ``stmt`` may export any identifier in ``names`` via ``__all__``.

    Fails closed (returns ``True``) for any dynamic or non-literal construction
    or mutation of ``__all__``.

    Args:
        stmt: Top-level statement in a module body.
        names: Identifier names that must not be re-exported via ``__all__``.

    Returns:
        ``True`` if ``stmt`` exports any name in ``names`` via ``__all__`` or
        references/mutates ``__all__`` in a way that cannot be statically proven
        disjoint from ``names``.
    """
    if (
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == "__all__"
    ):
        literal_names = _literal_string_sequence(expr=stmt.value)
        return literal_names is None or bool(literal_names & names)
    if (
        isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
        and stmt.target.id == "__all__"
        and stmt.value is not None
    ):
        literal_names = _literal_string_sequence(expr=stmt.value)
        return literal_names is None or bool(literal_names & names)
    if (
        isinstance(stmt, ast.AugAssign)
        and isinstance(stmt.target, ast.Name)
        and stmt.target.id == "__all__"
        and isinstance(stmt.op, ast.Add)
    ):
        literal_names = _literal_string_sequence(expr=stmt.value)
        return literal_names is None or bool(literal_names & names)
    return any(isinstance(child, ast.Name) and child.id == "__all__" for child in ast.walk(node=stmt))


def _ancestor_package_init_paths(changed_file: Path, repo_root: Path) -> frozenset[Path]:
    """Return ancestor package ``__init__.py`` paths between ``changed_file.parent`` and ``repo_root``.

    Args:
        changed_file: Target module path.
        repo_root: Repository root path.

    Returns:
        Frozenset of lexical and resolved ``__init__.py`` paths for every
        enclosing directory strictly below ``repo_root``.
    """
    resolved_root = repo_root.resolve()
    ancestors: set[Path] = set()
    current_dir = changed_file.parent
    while current_dir != repo_root and current_dir.resolve() != resolved_root:
        resolved_dir = current_dir.resolve()
        if not resolved_dir.is_relative_to(resolved_root):
            break
        ancestors.add(current_dir / "__init__.py")
        ancestors.add(resolved_dir / "__init__.py")
        if current_dir.parent == current_dir:
            break
        current_dir = current_dir.parent
    return frozenset(ancestors)


def _collect_bare_module_import_chains(
    tree: ast.Module,
    changed_file: Path,
    repo_root: Path,
    safe_tc_indices: set[int],
    ancestor_inits: frozenset[Path],
) -> set[tuple[str, ...]] | None:
    """Collect clean top-level bare-module import chains targeting ``changed_file``.

    Fails closed (returns ``None``) on relative imports, star imports, prefix
    imports of ``changed_file``, or nested imports targeting ``changed_file``
    or any ancestor package in ``ancestor_inits``.

    Args:
        tree: Parsed AST of the intermediate module.
        changed_file: Target changed module file path.
        repo_root: Repository root path for resolving imports.
        safe_tc_indices: Indices of safe top-level ``if TYPE_CHECKING:`` blocks.
        ancestor_inits: Ancestor package ``__init__.py`` paths for ``changed_file``.

    Returns:
        Set of dotted/aliased import chains targeting ``changed_file``, or
        ``None`` on any fail-closed condition or when no bare import exists.
    """
    bare_chains: set[tuple[str, ...]] = set()
    for index, stmt in enumerate(tree.body):
        if index in safe_tc_indices:
            continue
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                module_parts = alias.name.split(".")
                for prefix_len in range(1, len(module_parts)):
                    prefix = ".".join(module_parts[:prefix_len])
                    if _resolve_module_to_path(module=prefix, repo_root=repo_root) == changed_file:
                        return None
                if _resolve_module_to_path(module=alias.name, repo_root=repo_root) == changed_file:
                    bare_chains.add((alias.asname,) if alias.asname else tuple(module_parts))
            continue
        if isinstance(stmt, ast.ImportFrom):
            if stmt.level > 0:
                return None
            if any(alias.name == "*" for alias in stmt.names):
                return None
            if stmt.module:
                for alias in stmt.names:
                    if (
                        _resolve_module_to_path(module=f"{stmt.module}.{alias.name}", repo_root=repo_root)
                        == changed_file
                    ):
                        bare_chains.add((alias.asname or alias.name,))
            continue

        for nested_node in ast.walk(node=stmt):
            if isinstance(nested_node, ast.Import):
                for alias in nested_node.names:
                    module_parts = alias.name.split(".")
                    for prefix_len in range(1, len(module_parts) + 1):
                        prefix = ".".join(module_parts[:prefix_len])
                        if _resolve_module_to_path(module=prefix, repo_root=repo_root) == changed_file:
                            return None
                    bound_module = alias.name if alias.asname else module_parts[0]
                    resolved_bound = _resolve_module_to_path(module=bound_module, repo_root=repo_root)
                    if resolved_bound is not None and (
                        resolved_bound in ancestor_inits or resolved_bound.resolve() in ancestor_inits
                    ):
                        return None
            elif isinstance(nested_node, ast.ImportFrom):
                if nested_node.level > 0:
                    return None
                if nested_node.module:
                    resolved_target = _resolve_module_to_path(module=nested_node.module, repo_root=repo_root)
                    if resolved_target == changed_file and any(alias.name == "*" for alias in nested_node.names):
                        return None
                    for alias in nested_node.names:
                        if alias.name == "*":
                            continue
                        resolved_sub = _resolve_module_to_path(
                            module=f"{nested_node.module}.{alias.name}",
                            repo_root=repo_root,
                        )
                        if resolved_sub == changed_file or (
                            resolved_sub is not None
                            and (resolved_sub in ancestor_inits or resolved_sub.resolve() in ancestor_inits)
                        ):
                            return None

    if not bare_chains:
        return None

    # If top-level unaliased dotted sibling imports (e.g. ``import utilities.artifactory``
    # alongside ``import utilities.virt as virt_util``) bind an ancestor package root
    # (``utilities``), track that ancestor chain (``("utilities", "virt")``) as well so
    # ``utilities.virt.<attr>`` is inspected and any escape/re-export of ``utilities``
    # fails closed. Direct ancestor imports (``import utilities`` / ``import pkg as p`` /
    # ``from pkg import sub``) are intentionally NOT added here so immutability validation
    # fails closed on them.
    resolved_changed = changed_file.resolve()
    for index, stmt in enumerate(tree.body):
        if index in safe_tc_indices or not isinstance(stmt, ast.Import):
            continue
        for alias in stmt.names:
            if alias.asname is not None:
                continue
            module_parts = alias.name.split(".")
            if len(module_parts) <= 1:
                continue
            resolved_full = _resolve_module_to_path(module=alias.name, repo_root=repo_root)
            if resolved_full == changed_file or (
                resolved_full is not None
                and (resolved_full in ancestor_inits or resolved_full.resolve() in ancestor_inits)
            ):
                continue
            root_name = module_parts[0]
            resolved_root = _resolve_module_to_path(module=root_name, repo_root=repo_root)
            if resolved_root is not None and (
                resolved_root in ancestor_inits or resolved_root.resolve() in ancestor_inits
            ):
                resolved_pkg_dir = resolved_root.parent.resolve()
                if resolved_changed.is_relative_to(resolved_pkg_dir):
                    rel_path = resolved_changed.relative_to(resolved_pkg_dir)
                    bare_chains.add((root_name, *rel_path.parent.parts, rel_path.stem))

    return bare_chains


def _validate_bare_module_alias_immutability(
    tree: ast.Module,
    changed_file: Path,
    repo_root: Path,
    safe_tc_indices: set[int],
    chains_by_root: dict[str, list[tuple[str, ...]]],
    alias_root_names: frozenset[str],
    ancestor_inits: frozenset[Path],
) -> bool:
    """Validate that bare-module aliases are never rebound, re-exported, or bypassed via ancestor packages.

    Args:
        tree: Parsed AST of the intermediate module.
        changed_file: Target changed module file path.
        repo_root: Repository root path for resolving imports.
        safe_tc_indices: Indices of safe top-level ``if TYPE_CHECKING:`` blocks.
        chains_by_root: Mapping of root identifier to tracked bare-import chains.
        alias_root_names: Root identifier names bound by tracked bare imports.
        ancestor_inits: Ancestor package ``__init__.py`` paths for ``changed_file``.

    Returns:
        ``True`` if every tracked alias root is immutable, not exported via
        ``__all__``, and no untracked ancestor-package import exposes
        ``changed_file``; ``False`` otherwise (fail-closed).
    """
    for index, stmt in enumerate(tree.body):
        if index in safe_tc_indices:
            continue
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                resolved_full = _resolve_module_to_path(module=alias.name, repo_root=repo_root)
                if alias.asname is not None:
                    if resolved_full is not None and (
                        resolved_full in ancestor_inits or resolved_full.resolve() in ancestor_inits
                    ):
                        return False
                    if alias.asname in alias_root_names and resolved_full != changed_file:
                        return False
                    continue

                root_name = alias.name.split(".")[0]
                if resolved_full == changed_file:
                    continue
                resolved_root = _resolve_module_to_path(module=root_name, repo_root=repo_root)
                is_ancestor_pkg = resolved_root is not None and (
                    resolved_root in ancestor_inits or resolved_root.resolve() in ancestor_inits
                )
                is_tracked_prefix_root = root_name in alias_root_names and all(
                    len(chain) > 1 for chain in chains_by_root[root_name]
                )
                if is_ancestor_pkg and not is_tracked_prefix_root:
                    return False
                if root_name in alias_root_names and not is_tracked_prefix_root:
                    return False
            continue
        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                resolved_from_target = (
                    _resolve_module_to_path(module=f"{stmt.module}.{alias.name}", repo_root=repo_root)
                    if stmt.module
                    else None
                )
                if resolved_from_target is not None and (
                    resolved_from_target in ancestor_inits or resolved_from_target.resolve() in ancestor_inits
                ):
                    return False
                bound_name = alias.asname or alias.name
                if bound_name in alias_root_names and resolved_from_target != changed_file:
                    return False
            continue

        bound_names = _bound_names_in_scope(statement=stmt)
        if "*" in bound_names or bool(bound_names & alias_root_names):
            return False
        if _stmt_may_export_names_in_all(stmt=stmt, names=alias_root_names):
            return False
        for child in ast.walk(node=stmt):
            if isinstance(child, ast.Global) and bool(set(child.names) & alias_root_names):
                return False

    return True


def _inspect_bare_module_usages(
    tree: ast.Module,
    safe_tc_indices: set[int],
    chains_by_root: dict[str, list[tuple[str, ...]]],
    alias_root_names: frozenset[str],
    allow_empty_accesses: bool = False,
) -> _BareModuleAttrAccesses | None:
    """Walk non-import runtime statements to extract ``<alias>.<attr>`` reads and reject escapes.

    Fails closed (returns ``None``) if any bare module or package prefix escapes
    outside a direct non-dunder attribute load, or if zero attribute accesses
    are recorded (possible import-time side-effect import) unless
    ``allow_empty_accesses=True``.

    Args:
        tree: Parsed AST of the intermediate module.
        safe_tc_indices: Indices of safe top-level ``if TYPE_CHECKING:`` blocks.
        chains_by_root: Mapping of root identifier to tracked bare-import chains.
        alias_root_names: Root identifier names bound by tracked bare imports.
        allow_empty_accesses: When ``True``, allow a clean bare import with zero
            ``<alias>.<attr>`` references instead of failing closed.

    Returns:
        ``_BareModuleAttrAccesses`` on clean direct attribute reads only, or
        ``None`` on any escape, dunder access, mutation, or (when
        ``allow_empty_accesses=False``) zero accesses.
    """
    all_accessed_attrs: set[str] = set()
    import_time_attrs: set[str] = set()
    symbol_attrs: dict[str, set[str]] = {}
    sibling_attr_chains: set[tuple[str, ...]] = set()

    def record_attr(attr_name: str, target_set: set[str] | None, also_import_time: bool) -> None:
        all_accessed_attrs.add(attr_name)
        if target_set is not None:
            target_set.add(attr_name)
        if also_import_time:
            import_time_attrs.add(attr_name)

    def inspect_function_header(
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        shadowed: frozenset[str],
        target_set: set[str] | None,
        also_import_time: bool,
    ) -> bool:
        header_exprs: list[ast.AST] = list(func_node.decorator_list)
        header_exprs.extend(func_node.args.defaults)
        header_exprs.extend(default_expr for default_expr in func_node.args.kw_defaults if default_expr is not None)
        for arg in (*func_node.args.posonlyargs, *func_node.args.args, *func_node.args.kwonlyargs):
            if arg.annotation is not None:
                header_exprs.append(arg.annotation)
        if func_node.args.vararg is not None and func_node.args.vararg.annotation is not None:
            header_exprs.append(func_node.args.vararg.annotation)
        if func_node.args.kwarg is not None and func_node.args.kwarg.annotation is not None:
            header_exprs.append(func_node.args.kwarg.annotation)
        if func_node.returns is not None:
            header_exprs.append(func_node.returns)
        header_exprs.extend(func_node.type_params)
        for expr in header_exprs:
            if not inspect_node(
                node=expr,
                shadowed=shadowed,
                target_set=target_set,
                also_import_time=also_import_time,
            ):
                return False
        return True

    def inspect_node(
        node: ast.AST,
        shadowed: frozenset[str],
        target_set: set[str] | None,
        also_import_time: bool,
    ) -> bool:
        if isinstance(node, ast.Attribute):
            base_expr, attr_names, attr_nodes = _unwrap_attribute_chain(attr_node=node)
            if isinstance(base_expr, ast.Name) and base_expr.id in alias_root_names and base_expr.id not in shadowed:
                full_names = (base_expr.id, *attr_names)
                for chain in chains_by_root[base_expr.id]:
                    if len(full_names) <= len(chain):
                        if chain[: len(full_names)] == full_names:
                            # Escaped reference to the module (or package prefix without accessing an attribute).
                            return False
                        for attr_item in attr_nodes:
                            if not isinstance(attr_item.ctx, ast.Load) or _is_dunder_attr(attr_name=attr_item.attr):
                                return False
                        sibling_attr_chains.add(full_names)
                    elif full_names[: len(chain)] == chain:
                        for prefix_item in attr_nodes[: len(chain) - 1]:
                            if not isinstance(prefix_item.ctx, ast.Load) or _is_dunder_attr(attr_name=prefix_item.attr):
                                return False
                        access_node = attr_nodes[len(chain) - 1]
                        accessed_attr = full_names[len(chain)]
                        if not isinstance(access_node.ctx, ast.Load) or _is_dunder_attr(attr_name=accessed_attr):
                            return False
                        record_attr(
                            attr_name=accessed_attr,
                            target_set=target_set,
                            also_import_time=also_import_time,
                        )
                    else:
                        divergence_index = 0
                        while (
                            divergence_index < len(chain) - 1
                            and full_names[divergence_index + 1] == chain[divergence_index + 1]
                        ):
                            divergence_index += 1
                        for prefix_item in attr_nodes[: divergence_index + 1]:
                            if not isinstance(prefix_item.ctx, ast.Load) or _is_dunder_attr(attr_name=prefix_item.attr):
                                return False
                        sibling_attr_chains.add(full_names)
                return True
            return inspect_node(
                node=base_expr,
                shadowed=shadowed,
                target_set=target_set,
                also_import_time=also_import_time,
            )

        if isinstance(node, ast.Name):
            return not (node.id in alias_root_names and node.id not in shadowed)

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not inspect_function_header(
                func_node=node,
                shadowed=shadowed,
                target_set=target_set,
                also_import_time=also_import_time,
            ):
                return False
            local_names = _function_local_bound_names(func_node=node)
            inner_shadowed = shadowed | local_names
            for body_stmt in node.body:
                if not inspect_node(
                    node=body_stmt,
                    shadowed=inner_shadowed,
                    target_set=target_set,
                    also_import_time=also_import_time,
                ):
                    return False
            return True

        if isinstance(node, ast.Lambda):
            for default_expr in node.args.defaults:
                if not inspect_node(
                    node=default_expr,
                    shadowed=shadowed,
                    target_set=target_set,
                    also_import_time=also_import_time,
                ):
                    return False
            for kw_default in node.args.kw_defaults:
                if kw_default is not None and not inspect_node(
                    node=kw_default,
                    shadowed=shadowed,
                    target_set=target_set,
                    also_import_time=also_import_time,
                ):
                    return False
            lambda_params = {arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
            if node.args.vararg is not None:
                lambda_params.add(node.args.vararg.arg)
            if node.args.kwarg is not None:
                lambda_params.add(node.args.kwarg.arg)
            return inspect_node(
                node=node.body,
                shadowed=shadowed | lambda_params,
                target_set=target_set,
                also_import_time=also_import_time,
            )

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_shadowed = set(shadowed)
            for generator in node.generators:
                if not inspect_node(
                    node=generator.iter,
                    shadowed=frozenset(comp_shadowed),
                    target_set=target_set,
                    also_import_time=also_import_time,
                ):
                    return False
                comp_shadowed.update(_binding_target_names(target=generator.target))
                if not inspect_node(
                    node=generator.target,
                    shadowed=frozenset(comp_shadowed),
                    target_set=target_set,
                    also_import_time=also_import_time,
                ):
                    return False
                for if_clause in generator.ifs:
                    if not inspect_node(
                        node=if_clause,
                        shadowed=frozenset(comp_shadowed),
                        target_set=target_set,
                        also_import_time=also_import_time,
                    ):
                        return False
            frozen_comp_shadowed = frozenset(comp_shadowed)
            if isinstance(node, ast.DictComp):
                return inspect_node(
                    node=node.key,
                    shadowed=frozen_comp_shadowed,
                    target_set=target_set,
                    also_import_time=also_import_time,
                ) and inspect_node(
                    node=node.value,
                    shadowed=frozen_comp_shadowed,
                    target_set=target_set,
                    also_import_time=also_import_time,
                )
            return inspect_node(
                node=node.elt,
                shadowed=frozen_comp_shadowed,
                target_set=target_set,
                also_import_time=also_import_time,
            )

        for child in ast.iter_child_nodes(node=node):
            if not inspect_node(
                node=child,
                shadowed=shadowed,
                target_set=target_set,
                also_import_time=also_import_time,
            ):
                return False
        return True

    def inspect_class(class_node: ast.ClassDef, target_set: set[str]) -> bool:
        class_header_nodes: list[ast.AST] = [
            *class_node.decorator_list,
            *class_node.bases,
            *(keyword.value for keyword in class_node.keywords),
            *class_node.type_params,
        ]
        for header_node in class_header_nodes:
            if not inspect_node(
                node=header_node,
                shadowed=frozenset(),
                target_set=target_set,
                also_import_time=True,
            ):
                return False
        for member in class_node.body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not inspect_function_header(
                    func_node=member,
                    shadowed=frozenset(),
                    target_set=target_set,
                    also_import_time=True,
                ):
                    return False
                member_shadowed = frozenset(_function_local_bound_names(func_node=member))
                for body_stmt in member.body:
                    if not inspect_node(
                        node=body_stmt,
                        shadowed=member_shadowed,
                        target_set=target_set,
                        also_import_time=False,
                    ):
                        return False
            elif isinstance(member, ast.ClassDef):
                if not inspect_class(class_node=member, target_set=target_set):
                    return False
            elif not inspect_node(
                node=member,
                shadowed=frozenset(),
                target_set=target_set,
                also_import_time=True,
            ):
                return False
        return True

    for index, stmt in enumerate(tree.body):
        if index in safe_tc_indices or isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            target_set = symbol_attrs.setdefault(stmt.name, set())
            if not inspect_function_header(
                func_node=stmt,
                shadowed=frozenset(),
                target_set=target_set,
                also_import_time=True,
            ):
                return None
            func_shadowed = frozenset(_function_local_bound_names(func_node=stmt))
            for body_stmt in stmt.body:
                if not inspect_node(
                    node=body_stmt,
                    shadowed=func_shadowed,
                    target_set=target_set,
                    also_import_time=False,
                ):
                    return None
        elif isinstance(stmt, ast.ClassDef):
            target_set = symbol_attrs.setdefault(stmt.name, set())
            if not inspect_class(class_node=stmt, target_set=target_set):
                return None
        elif isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets):
            assigned_attrs: set[str] = set()
            if not inspect_node(
                node=stmt.value,
                shadowed=frozenset(),
                target_set=assigned_attrs,
                also_import_time=True,
            ):
                return None
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    symbol_attrs.setdefault(target.id, set()).update(assigned_attrs)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target_set = symbol_attrs.setdefault(stmt.target.id, set())
            if not inspect_node(
                node=stmt.annotation,
                shadowed=frozenset(),
                target_set=target_set,
                also_import_time=True,
            ):
                return None
            if stmt.value is not None and not inspect_node(
                node=stmt.value,
                shadowed=frozenset(),
                target_set=target_set,
                also_import_time=True,
            ):
                return None
        elif not inspect_node(
            node=stmt,
            shadowed=frozenset(),
            target_set=None,
            also_import_time=True,
        ):
            return None

    if not all_accessed_attrs and not allow_empty_accesses:
        # A bare module import with zero <alias>.<attr> accesses may exist solely
        # for import-time side effects — fail closed to opaque.
        return None

    return _BareModuleAttrAccesses(
        accessed_attrs=frozenset(all_accessed_attrs),
        import_time_attrs=frozenset(import_time_attrs),
        attrs_by_top_level_symbol={
            symbol_name: frozenset(attrs) for symbol_name, attrs in symbol_attrs.items() if attrs
        },
        alias_root_names=alias_root_names,
        sibling_attr_chains=frozenset(sibling_attr_chains),
    )


def _extract_intermediate_bare_module_accesses(
    tree: ast.Module,
    changed_file: Path,
    repo_root: Path,
    allow_empty_accesses: bool = False,
) -> _BareModuleAttrAccesses | None:
    """Extract clean ``<alias>.<attr>`` accesses for bare-module imports of ``changed_file``.

    Supports top-level bare imports of non-package modules:
    ``import pkg.mod``, ``import pkg.mod as alias``, ``from pkg import mod``,
    and ``from pkg import mod as alias``.  Fails closed (returns ``None``) for
    package ``__init__.py`` targets, star imports, relative imports, nested
    bare or ancestor-package imports, untracked ancestor-package imports that
    could expose ``changed_file`` (such as ``import utilities`` alongside
    ``from utilities import infra`` or ``from pkg import sub`` for
    ``pkg/sub/mod.py``), rebound/mutated/global-declared aliases, ``__all__``
    re-exports, any dunder attribute access (``__...__``) on a bare module or
    package prefix, any escaped reference where the module object itself is
    used outside a direct ``<alias>.<attr>`` load, or zero ``<alias>.<attr>``
    accesses (possible side-effect-only import) unless
    ``allow_empty_accesses=True``.

    Args:
        tree: Parsed AST of the intermediate module.
        changed_file: Target changed module file path.
        repo_root: Repository root path for resolving imports.
        allow_empty_accesses: When ``True``, allow a clean bare import with zero
            ``<alias>.<attr>`` references instead of returning ``None``.

    Returns:
        ``_BareModuleAttrAccesses`` when ``tree`` imports ``changed_file`` via
        one or more clean top-level bare module imports and every reference to
        the module alias is a direct non-dunder attribute load; ``None``
        otherwise.
    """
    if changed_file.name == "__init__.py":
        return None

    safe_tc_indices = _safe_type_checking_stmt_indices(body=tree.body)
    ancestor_inits = _ancestor_package_init_paths(changed_file=changed_file, repo_root=repo_root)
    bare_chains = _collect_bare_module_import_chains(
        tree=tree,
        changed_file=changed_file,
        repo_root=repo_root,
        safe_tc_indices=safe_tc_indices,
        ancestor_inits=ancestor_inits,
    )
    if bare_chains is None:
        return None

    alias_root_names = frozenset(chain[0] for chain in bare_chains)
    chains_by_root: dict[str, list[tuple[str, ...]]] = {}
    for chain in bare_chains:
        chains_by_root.setdefault(chain[0], []).append(chain)

    if not _validate_bare_module_alias_immutability(
        tree=tree,
        changed_file=changed_file,
        repo_root=repo_root,
        safe_tc_indices=safe_tc_indices,
        chains_by_root=chains_by_root,
        alias_root_names=alias_root_names,
        ancestor_inits=ancestor_inits,
    ):
        return None

    return _inspect_bare_module_usages(
        tree=tree,
        safe_tc_indices=safe_tc_indices,
        chains_by_root=chains_by_root,
        alias_root_names=alias_root_names,
        allow_empty_accesses=allow_empty_accesses,
    )


def _collect_explicit_runtime_from_imports(
    tree: ast.Module,
    target_file: Path,
    repo_root: Path,
) -> frozenset[str]:
    """Collect symbol names explicitly imported at runtime via ``from <target> import ...``.

    Skips only provably inert top-level ``if TYPE_CHECKING:`` bodies while
    still inspecting their ``else``/``elif`` branches (which execute at
    runtime) and all nested statements.

    Args:
        tree: Parsed AST of the importing module.
        target_file: Resolved path of the target module.
        repo_root: Repository root path for module resolution.

    Returns:
        Frozenset of imported symbol names from ``target_file`` (excluding
        wildcard ``"*"``).
    """
    safe_tc_indices = _safe_type_checking_stmt_indices(body=tree.body, allow_orelse=True)
    explicit_symbols: set[str] = set()
    for index, stmt in enumerate(tree.body):
        stmts_to_walk = stmt.orelse if index in safe_tc_indices and isinstance(stmt, ast.If) else [stmt]
        for runtime_stmt in stmts_to_walk:
            for node in ast.walk(node=runtime_stmt):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.level == 0
                    and node.module
                    and _resolve_module_to_path(module=node.module, repo_root=repo_root) == target_file
                ):
                    for alias in node.names:
                        if alias.name != "*":
                            explicit_symbols.add(alias.name)
    return frozenset(explicit_symbols)


def _resolve_intermediate_accessed_symbols(
    intermediate_path: Path,
    changed_file: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    bare_module_access_cache: dict[tuple[Path, Path, str], _ResolvedIntermediateAccess | None] | None = None,
    bare_module_access_lock: threading.Lock | None = None,
) -> _ResolvedIntermediateAccess | None:
    """Resolve exact accessed symbols and bare-alias roots of ``changed_file`` in an intermediate.

    Combines clean bare-module ``<alias>.<attr>`` reads with any explicit
    ``from changed_file import name`` imports present in the same intermediate
    module, while preserving ``alias_root_names`` so callers fail closed when
    an importer re-imports or accesses a bare-module alias directly.  Caches
    results per ``(intermediate_path, changed_file, ref_key)`` when
    ``bare_module_access_cache`` is provided.

    Args:
        intermediate_path: Path to the intermediate module.
        changed_file: Path to the changed target module.
        repo_root: Repository root path for resolving imports.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        bare_module_access_cache: Optional per-run cache mapping
            ``(intermediate_path, changed_file, ref_key)`` to
            ``_ResolvedIntermediateAccess`` or ``None`` (opaque/fail-closed).
        bare_module_access_lock: Optional lock synchronizing
            ``bare_module_access_cache``.

    Returns:
        ``_ResolvedIntermediateAccess`` containing accessed symbol names in
        ``changed_file`` and bare-import alias root names when every
        bare-module reference in ``intermediate_path`` is a clean direct
        non-dunder attribute read, or ``None`` when the hop must remain opaque.
    """
    if changed_file.name == "__init__.py":
        return None

    ref_key = _pinned_read_cache_key(
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
    )
    if ref_key is None:
        logger.warning(
            msg="Cannot resolve pinned ref for intermediate bare-module access — failing closed",
            extra={"intermediate": str(intermediate_path), "changed_file": str(changed_file)},
        )
        return None

    cache_key = (intermediate_path, changed_file, ref_key)
    if bare_module_access_cache is not None:
        if bare_module_access_lock is not None:
            with bare_module_access_lock:
                if cache_key in bare_module_access_cache:
                    return bare_module_access_cache[cache_key]
        elif cache_key in bare_module_access_cache:
            return bare_module_access_cache[cache_key]

    source = _read_intermediate_source(
        file_path=intermediate_path,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    resolved_access: _ResolvedIntermediateAccess | None = None
    if source is not None:
        try:
            tree = ast.parse(source=source, filename=str(intermediate_path))
        except SyntaxError as exc:
            logger.info(
                msg="Failed to parse intermediate module for bare-module access resolution",
                extra={"file": str(intermediate_path), "error": str(exc)},
            )
            tree = None
        if tree is not None:
            bare_accesses = _extract_intermediate_bare_module_accesses(
                tree=tree,
                changed_file=changed_file,
                repo_root=repo_root,
            )
            if bare_accesses is not None:
                explicit_symbols = _collect_explicit_runtime_from_imports(
                    tree=tree,
                    target_file=changed_file,
                    repo_root=repo_root,
                )
                resolved_access = _ResolvedIntermediateAccess(
                    accessed_symbols=bare_accesses.accessed_attrs | explicit_symbols,
                    alias_root_names=bare_accesses.alias_root_names,
                    sibling_attr_chains=bare_accesses.sibling_attr_chains,
                    explicit_from_symbols=explicit_symbols,
                )

    if bare_module_access_cache is not None:
        if bare_module_access_lock is not None:
            with bare_module_access_lock:
                bare_module_access_cache[cache_key] = resolved_access
        else:
            bare_module_access_cache[cache_key] = resolved_access

    return resolved_access


def _analyze_intermediate_narrowing(
    intermediate_path: Path,
    changed_file: Path,
    overlapping: set[str],
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
) -> tuple[bool, frozenset[str]]:
    """Analyze an intermediate module for import-time safety and proven-safe exports.

    Used by both conftest/plugin and test-file transitive narrowing pathways
    (including bounded hop-2 chains).  Reads ``intermediate_path`` at the pinned
    revision via ``_read_intermediate_source`` (failing closed when
    ``github_pr_info`` is set without ``pr_head_ref``, using local ``git show``
    in verified ``--checkout`` mode, and falling back to disk only when neither
    PR nor local pinned context is supplied), handles both explicit
    ``from changed_file import ...`` and clean bare-module ``<alias>.<attr>``
    reads (always excluding bare-import ``alias_root_names`` from
    ``proven_safe_names``), checks whether any modified symbol in
    ``overlapping`` can execute at import time, and computes top-level names
    proven unaffected by ``overlapping``.

    Args:
        intermediate_path: Path to the intermediate module imported by a
            conftest, plugin, test file, or outer intermediate module.
        changed_file: Path to the changed module (or hop-2 module) imported by
            ``intermediate_path``.
        overlapping: Modified or affected symbol names from ``changed_file``
            imported or accessed via ``<alias>.<attr>`` by
            ``intermediate_path``.
        repo_root: Repository root path for resolving imports.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether the analyzer is running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache mapping
            ``(cache_key, file_path)`` to ``(source, is_not_found)``.
        pinned_file_lock: Optional lock synchronizing access to
            ``pinned_file_cache`` across worker threads.

    Returns:
        Tuple ``(import_time_clean, proven_safe_names)`` where
        ``import_time_clean`` is ``True`` only when no fail-closed condition or
        import-time reference to ``overlapping`` was found, and
        ``proven_safe_names`` is the frozenset of top-level names proven
        unaffected by ``overlapping`` (empty whenever ``import_time_clean`` is
        ``False``, and never containing bare-module alias root names).
    """
    source = _read_intermediate_source(
        file_path=intermediate_path,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    if source is None:
        return False, frozenset()
    try:
        intermediate_tree = ast.parse(source=source, filename=str(intermediate_path))
    except SyntaxError as exc:
        logger.info(
            msg="Failed to parse intermediate module for transitive symbol narrowing",
            extra={"file": str(intermediate_path), "error": str(exc)},
        )
        return False, frozenset()

    bare_accesses = _extract_intermediate_bare_module_accesses(
        tree=intermediate_tree,
        changed_file=changed_file,
        repo_root=repo_root,
    )
    if bare_accesses is not None and bool(overlapping & bare_accesses.import_time_attrs):
        return False, frozenset()

    local_overlapping: set[str] = set()
    matched_overlapping: set[str] = set()
    if bare_accesses is not None:
        for symbol_name, sym_attrs in bare_accesses.attrs_by_top_level_symbol.items():
            matched_attrs = sym_attrs & overlapping
            if matched_attrs:
                local_overlapping.add(symbol_name)
                matched_overlapping.update(matched_attrs)
    defined_names: set[str] = set()
    safe_import_names: set[str] = set()
    structural_bound_names: set[str] = set()
    structural_statements: list[ast.stmt] = []

    def has_opaque_changed_import(statement: ast.stmt) -> bool:
        for runtime_node in _iter_runtime_ast_nodes(node=statement):
            if isinstance(runtime_node, ast.Import):
                for alias in runtime_node.names:
                    module_parts = alias.name.split(".")
                    for prefix_len in range(1, len(module_parts) + 1):
                        prefix = ".".join(module_parts[:prefix_len])
                        if _resolve_module_to_path(module=prefix, repo_root=repo_root) == changed_file:
                            return True
            elif isinstance(runtime_node, ast.ImportFrom):
                if runtime_node.level > 0:
                    return True
                if runtime_node.module:
                    if changed_file.name == "__init__.py":
                        module_parts = runtime_node.module.split(".")
                        for prefix_len in range(1, len(module_parts)):
                            prefix = ".".join(module_parts[:prefix_len])
                            if _resolve_module_to_path(module=prefix, repo_root=repo_root) == changed_file:
                                return True
                    resolved_target = _resolve_module_to_path(module=runtime_node.module, repo_root=repo_root)
                    if resolved_target == changed_file:
                        if any(alias.name == "*" for alias in runtime_node.names):
                            return True
                    else:
                        for alias in runtime_node.names:
                            if (
                                alias.name != "*"
                                and _resolve_module_to_path(
                                    module=f"{runtime_node.module}.{alias.name}",
                                    repo_root=repo_root,
                                )
                                == changed_file
                            ):
                                return True
        return False

    def has_changed_from_import(statement: ast.stmt) -> bool:
        for runtime_node in _iter_runtime_ast_nodes(node=statement):
            if (
                isinstance(runtime_node, ast.ImportFrom)
                and runtime_node.level == 0
                and runtime_node.module
                and _resolve_module_to_path(module=runtime_node.module, repo_root=repo_root) == changed_file
            ):
                return True
        return False

    safe_tc_indices = _safe_type_checking_stmt_indices(body=intermediate_tree.body)
    for index, stmt in enumerate(intermediate_tree.body):
        if _is_bare_string_statement(statement=stmt):
            continue

        if index in safe_tc_indices:
            continue

        if bare_accesses is None and has_opaque_changed_import(statement=stmt):
            return False, frozenset()

        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local_name = alias.asname or alias.name.split(".")[0]
                if bare_accesses is None or local_name not in bare_accesses.alias_root_names:
                    safe_import_names.add(local_name)
            continue

        if isinstance(stmt, ast.ImportFrom):
            if any(alias.name == "*" for alias in stmt.names):
                # Non-changed_file star import can shadow earlier top-level bindings.
                defined_names.clear()
                safe_import_names.clear()
                continue
            if stmt.level == 0 and stmt.module:
                resolved_target = _resolve_module_to_path(module=stmt.module, repo_root=repo_root)
                if resolved_target == changed_file:
                    for alias in stmt.names:
                        local_name = alias.asname or alias.name
                        if alias.name in overlapping:
                            local_overlapping.add(local_name)
                            matched_overlapping.add(alias.name)
                        else:
                            safe_import_names.add(local_name)
                else:
                    for alias in stmt.names:
                        local_name = alias.asname or alias.name
                        if bare_accesses is None or local_name not in bare_accesses.alias_root_names:
                            safe_import_names.add(local_name)
            else:
                return False, frozenset()
            continue

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined_names.add(stmt.name)
            if isinstance(stmt, ast.ClassDef):
                for member in stmt.body:
                    if not isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and has_changed_from_import(
                        statement=member
                    ):
                        return False, frozenset()
            for runtime_node in _iter_runtime_ast_nodes(node=stmt):
                if (
                    isinstance(runtime_node, ast.ImportFrom)
                    and runtime_node.level == 0
                    and runtime_node.module
                    and _resolve_module_to_path(module=runtime_node.module, repo_root=repo_root) == changed_file
                ):
                    for alias in runtime_node.names:
                        if alias.name in overlapping:
                            local_overlapping.add(stmt.name)
                            matched_overlapping.add(alias.name)
            continue

        if isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets):
            target_names = {target.id for target in stmt.targets if isinstance(target, ast.Name)}
            defined_names.update(target_names)
            structural_bound_names.update(_bound_names_in_scope(statement=stmt) - target_names)
            continue

        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            defined_names.add(stmt.target.id)
            structural_bound_names.update(_bound_names_in_scope(statement=stmt) - {stmt.target.id})
            continue

        if has_changed_from_import(statement=stmt):
            return False, frozenset()
        structural_statements.append(stmt)
        bound_in_stmt = _bound_names_in_scope(statement=stmt)
        if "*" in bound_in_stmt:
            return False, frozenset()
        structural_bound_names.update(bound_in_stmt)

    if not local_overlapping or matched_overlapping != overlapping:
        return False, frozenset()

    expanded_symbols, _ = _expand_intra_module_callers(
        new_module=intermediate_tree,
        modified_symbols=local_overlapping,
        excluded_symbols=set(),
        modified_members={},
        class_members_map={},
        allow_member_narrowing=False,
    )

    for structural_stmt in structural_statements:
        if _collect_free_name_references(node=structural_stmt) & expanded_symbols:
            return False, frozenset()

    def expr_has_non_pure_affected_ref(expr: ast.expr) -> bool:
        return not _is_pure_definition_expr(expr=expr) and bool(
            _collect_free_name_references(node=expr) & expanded_symbols
        )

    def class_has_unsafe_import_time_ref(class_node: ast.ClassDef) -> bool:
        for decorator in class_node.decorator_list:
            if _collect_free_name_references(node=decorator) & expanded_symbols:
                return True
        for base_expr in class_node.bases:
            if _collect_free_name_references(node=base_expr) & expanded_symbols:
                return True
        for keyword in class_node.keywords:
            if _collect_free_name_references(node=keyword.value) & expanded_symbols:
                return True
        for type_param in class_node.type_params:
            if _collect_free_name_references(node=type_param) & expanded_symbols:
                return True
        for member in class_node.body:
            if _is_bare_string_statement(statement=member):
                continue
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if bool(_collect_unsafe_function_header_references(func_node=member) & expanded_symbols):
                    return True
            elif isinstance(member, ast.ClassDef):
                if class_has_unsafe_import_time_ref(class_node=member):
                    return True
            elif isinstance(member, ast.Assign) and all(isinstance(target, ast.Name) for target in member.targets):
                if expr_has_non_pure_affected_ref(expr=member.value):
                    return True
            elif isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name):
                if expr_has_non_pure_affected_ref(expr=member.annotation):
                    return True
                if member.value is not None and expr_has_non_pure_affected_ref(expr=member.value):
                    return True
            elif _collect_free_name_references(node=member) & expanded_symbols:
                return True
        return False

    for stmt in intermediate_tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if bool(_collect_unsafe_function_header_references(func_node=stmt) & expanded_symbols):
                return False, frozenset()
        elif isinstance(stmt, ast.ClassDef):
            if class_has_unsafe_import_time_ref(class_node=stmt):
                return False, frozenset()
        elif isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets):
            if expr_has_non_pure_affected_ref(expr=stmt.value):
                return False, frozenset()
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if expr_has_non_pure_affected_ref(expr=stmt.annotation):
                return False, frozenset()
            if stmt.value is not None and expr_has_non_pure_affected_ref(expr=stmt.value):
                return False, frozenset()

    bare_alias_roots = bare_accesses.alias_root_names if bare_accesses is not None else frozenset()
    return True, frozenset(
        (defined_names | safe_import_names) - expanded_symbols - structural_bound_names - bare_alias_roots
    )


def _compute_intermediate_proven_safe_names(
    intermediate_path: Path,
    changed_file: Path,
    overlapping: set[str],
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
) -> frozenset[str]:
    """Compute top-level names in an intermediate module proven unaffected by ``overlapping``.

    Delegates to ``_analyze_intermediate_narrowing`` (reading ``intermediate_path``
    at the pinned revision via ``_read_intermediate_source``).

    Args:
        intermediate_path: Path to the intermediate module imported by a conftest.
        changed_file: Path to the changed module imported by ``intermediate_path``.
        overlapping: Modified symbol names from ``changed_file`` imported by
            ``intermediate_path``.
        repo_root: Repository root path for resolving imports.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether the analyzer is running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache mapping
            ``(cache_key, file_path)`` to ``(source, is_not_found)``.
        pinned_file_lock: Optional lock synchronizing access to
            ``pinned_file_cache`` across worker threads.

    Returns:
        Frozenset of top-level names in ``intermediate_path`` proven unaffected
        by ``overlapping``.  Empty when analysis must fail closed.
    """
    _, proven_safe_names = _analyze_intermediate_narrowing(
        intermediate_path=intermediate_path,
        changed_file=changed_file,
        overlapping=overlapping,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    return proven_safe_names


def _narrow_intermediate_with_import_safety(
    intermediate_path: Path,
    changed_file: Path,
    overlapping: set[str],
    conftest_imported: set[str],
    repo_root: Path,
    narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] | None = None,
    narrowing_cache_lock: threading.Lock | None = None,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
) -> tuple[bool, set[str]]:
    """Evaluate intermediate import-time safety and narrow affected imported symbols.

    Uses per-run caching keyed by ``(intermediate_path, changed_file, frozenset(overlapping))``
    storing ``(import_time_clean, proven_safe_names)`` (protected by
    ``narrowing_cache_lock`` when provided) so both symbol-imported and opaque
    intermediate pathways share one analysis per intermediate module across
    worker threads.

    Args:
        intermediate_path: Intermediate module imported by a ``conftest.py``.
        changed_file: Changed module imported by ``intermediate_path``.
        overlapping: Modified symbols from ``changed_file`` imported by
            ``intermediate_path``.
        conftest_imported: Symbols imported by ``conftest.py`` from
            ``intermediate_path`` as well as module-scope ``pytest_*`` hook
            names defined in the conftest.
        repo_root: Repository root path for resolving module imports.
        narrowing_cache: Optional per-run cache mapping
            ``(intermediate_path, changed_file, frozenset(overlapping))`` to
            ``(import_time_clean, proven_safe_names)``.
        narrowing_cache_lock: Optional lock synchronizing reads and writes to
            ``narrowing_cache`` across worker threads.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether the analyzer is running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache mapping
            ``(cache_key, file_path)`` to ``(source, is_not_found)``.
        pinned_file_lock: Optional lock synchronizing access to
            ``pinned_file_cache`` across worker threads.

    Returns:
        Tuple ``(import_time_clean, affected_symbols)`` where
        ``import_time_clean`` is ``True`` only when importing
        ``intermediate_path`` cannot execute modified symbols in
        ``overlapping``, and ``affected_symbols`` is the subset of
        ``conftest_imported`` that may be affected.
    """
    cache_key = (intermediate_path, changed_file, frozenset(overlapping))
    if narrowing_cache is not None:
        if narrowing_cache_lock is not None:
            with narrowing_cache_lock:
                cached_entry = narrowing_cache.get(cache_key)
        else:
            cached_entry = narrowing_cache.get(cache_key)
        if cached_entry is not None:
            import_time_clean, proven_safe_names = cached_entry
            return import_time_clean, conftest_imported - proven_safe_names

    import_time_clean, proven_safe_names = _analyze_intermediate_narrowing(
        intermediate_path=intermediate_path,
        changed_file=changed_file,
        overlapping=overlapping,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    if narrowing_cache is not None:
        if narrowing_cache_lock is not None:
            with narrowing_cache_lock:
                narrowing_cache[cache_key] = (import_time_clean, proven_safe_names)
        else:
            narrowing_cache[cache_key] = (import_time_clean, proven_safe_names)

    return import_time_clean, conftest_imported - proven_safe_names


def _narrow_intermediate_affected_symbols(
    intermediate_path: Path,
    changed_file: Path,
    overlapping: set[str],
    conftest_imported: set[str],
    repo_root: Path,
    narrowing_cache: dict[tuple[Path, Path, frozenset[str]], frozenset[str]] | None = None,
    narrowing_cache_lock: threading.Lock | None = None,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
) -> set[str]:
    """Narrow ``conftest_imported`` to symbols in ``intermediate_path`` affected by ``overlapping``.

    Uses per-run caching keyed by ``(intermediate_path, changed_file, frozenset(overlapping))``
    (protected by ``narrowing_cache_lock`` when provided) so each intermediate
    module is parsed and analyzed once across worker threads.

    Args:
        intermediate_path: Intermediate module imported by a ``conftest.py``.
        changed_file: Changed module imported by ``intermediate_path``.
        overlapping: Modified symbols from ``changed_file`` imported by
            ``intermediate_path``.
        conftest_imported: Symbols imported by ``conftest.py`` from
            ``intermediate_path``.
        repo_root: Repository root path for resolving module imports.
        narrowing_cache: Optional per-run cache mapping
            ``(intermediate_path, changed_file, frozenset(overlapping))`` to
            proven-safe top-level names in ``intermediate_path``.
        narrowing_cache_lock: Optional lock synchronizing reads and writes to
            ``narrowing_cache`` across threads.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether the analyzer is running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache mapping
            ``(cache_key, file_path)`` to ``(source, is_not_found)``.
        pinned_file_lock: Optional lock synchronizing access to
            ``pinned_file_cache`` across worker threads.

    Returns:
        Subset of ``conftest_imported`` that may be affected by ``overlapping``
        in ``changed_file`` (or all of ``conftest_imported`` on fail-closed
        conditions).
    """
    cache_key = (intermediate_path, changed_file, frozenset(overlapping))
    if narrowing_cache is not None:
        if narrowing_cache_lock is not None:
            with narrowing_cache_lock:
                cached_safe_names = narrowing_cache.get(cache_key)
        else:
            cached_safe_names = narrowing_cache.get(cache_key)
        if cached_safe_names is not None:
            return conftest_imported - cached_safe_names

    proven_safe_names = _compute_intermediate_proven_safe_names(
        intermediate_path=intermediate_path,
        changed_file=changed_file,
        overlapping=overlapping,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    if narrowing_cache is not None:
        if narrowing_cache_lock is not None:
            with narrowing_cache_lock:
                narrowing_cache[cache_key] = proven_safe_names
        else:
            narrowing_cache[cache_key] = proven_safe_names

    return conftest_imported - proven_safe_names


def _has_sibling_ancestor_access(
    resolved_access: _ResolvedIntermediateAccess,
    target_file: Path,
    repo_root: Path,
) -> bool:
    """Return whether ``resolved_access`` accesses ``target_file`` via a shared ancestor root.

    When a module binds an ancestor package of ``target_file`` (for example
    ``import utilities.hco`` binds ``utilities`` while ``target_file`` is
    ``utilities/infra.py``), ``target_file`` becomes an attribute on that
    package once imported anywhere in the process.  Checks the cached
    ``sibling_attr_chains`` collected during bare-module inspection in O(1)
    without re-reading or re-parsing the file, including ``__init__.py`` targets
    and strict-prefix subpackage escapes (such as ``sub = pkg.sub``).

    Args:
        resolved_access: Cached bare-module access summary for the caller module.
        target_file: Target changed module file path.
        repo_root: Repository root path for resolving imports.

    Returns:
        ``True`` if any sibling attribute chain in ``resolved_access`` shares a
        prefix with an ancestor-package path to ``target_file``; ``False``
        otherwise.
    """
    if not resolved_access.sibling_attr_chains:
        return False

    ancestor_inits = _ancestor_package_init_paths(changed_file=target_file, repo_root=repo_root)
    resolved_target = target_file.resolve()
    forbidden_chains: set[tuple[str, ...]] = set()
    for root_name in resolved_access.alias_root_names:
        resolved_root = _resolve_module_to_path(module=root_name, repo_root=repo_root)
        if resolved_root is not None and (resolved_root in ancestor_inits or resolved_root.resolve() in ancestor_inits):
            resolved_pkg_dir = resolved_root.parent.resolve()
            if resolved_target.is_relative_to(resolved_pkg_dir):
                if target_file.name == "__init__.py":
                    rel_path = resolved_target.parent.relative_to(resolved_pkg_dir)
                    forbidden_chains.add((root_name, *rel_path.parts))
                else:
                    rel_path = resolved_target.relative_to(resolved_pkg_dir)
                    forbidden_chains.add((root_name, *rel_path.parent.parts, rel_path.stem))

    if not forbidden_chains:
        return False

    for accessed_chain in resolved_access.sibling_attr_chains:
        for forbidden_chain in forbidden_chains:
            min_len = min(len(accessed_chain), len(forbidden_chain))
            if min_len > 0 and accessed_chain[:min_len] == forbidden_chain[:min_len]:
                return True
    return False


def _is_ancestor_init_path(resolved_path: Path | None, ancestor_inits: frozenset[Path]) -> bool:
    """Return whether ``resolved_path`` matches any ancestor package ``__init__.py`` path.

    Args:
        resolved_path: Resolved module path, or ``None`` if unresolved.
        ancestor_inits: Lexical and resolved ``__init__.py`` paths for ancestor packages.

    Returns:
        ``True`` if ``resolved_path`` matches an entry in ``ancestor_inits``;
        ``False`` otherwise.
    """
    return resolved_path is not None and (resolved_path in ancestor_inits or resolved_path.resolve() in ancestor_inits)


def _ancestor_roots_have_unsafe_access(
    tree: ast.Module,
    safe_tc_indices: set[int],
    bound_ancestor_roots: frozenset[str],
    forbidden_chains: frozenset[tuple[str, ...]],
) -> bool:
    """Return whether any usage of ``bound_ancestor_roots`` can escape or reach ``forbidden_chains``.

    Validates that no tracked ancestor package root is rebound, mutated,
    declared ``global``, exported via ``__all__``, escaped outside a clean
    attribute chain, or traversed along any prefix matching ``forbidden_chains``.

    Args:
        tree: Parsed AST of the caller module.
        safe_tc_indices: Indices of safe top-level ``if TYPE_CHECKING:`` blocks.
        bound_ancestor_roots: Ancestor package root names bound via top-level
            unaliased dotted sibling imports.
        forbidden_chains: Dotted attribute paths from each bound root to the
            target ``changed_file`` (or package ``__init__.py``).

    Returns:
        ``True`` if any tracked root may unsafely reach the target module or
        escape; ``False`` otherwise.
    """
    forbidden_by_root: dict[str, list[tuple[str, ...]]] = {}
    for chain in forbidden_chains:
        forbidden_by_root.setdefault(chain[0], []).append(chain)

    def node_has_unsafe_access(node: ast.AST, shadowed: frozenset[str]) -> bool:
        if isinstance(node, ast.Attribute):
            base_expr, attr_names, attr_nodes = _unwrap_attribute_chain(attr_node=node)
            if (
                isinstance(base_expr, ast.Name)
                and base_expr.id in bound_ancestor_roots
                and base_expr.id not in shadowed
            ):
                full_names = (base_expr.id, *attr_names)
                for forbidden_chain in forbidden_by_root.get(base_expr.id, []):
                    min_len = min(len(full_names), len(forbidden_chain))
                    if min_len > 0 and full_names[:min_len] == forbidden_chain[:min_len]:
                        return True
                    divergence_index = 0
                    while (
                        divergence_index < len(forbidden_chain) - 1
                        and divergence_index < len(attr_names)
                        and full_names[divergence_index + 1] == forbidden_chain[divergence_index + 1]
                    ):
                        divergence_index += 1
                    for prefix_item in attr_nodes[: divergence_index + 1]:
                        if not isinstance(prefix_item.ctx, ast.Load) or _is_dunder_attr(attr_name=prefix_item.attr):
                            return True
                return False
            return node_has_unsafe_access(node=base_expr, shadowed=shadowed)

        if isinstance(node, ast.Name):
            return node.id in bound_ancestor_roots and node.id not in shadowed

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            header_exprs: list[ast.AST] = list(node.decorator_list)
            header_exprs.extend(node.args.defaults)
            header_exprs.extend(default_expr for default_expr in node.args.kw_defaults if default_expr is not None)
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                if arg.annotation is not None:
                    header_exprs.append(arg.annotation)
            if node.args.vararg is not None and node.args.vararg.annotation is not None:
                header_exprs.append(node.args.vararg.annotation)
            if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
                header_exprs.append(node.args.kwarg.annotation)
            if node.returns is not None:
                header_exprs.append(node.returns)
            header_exprs.extend(node.type_params)
            if any(node_has_unsafe_access(node=expr, shadowed=shadowed) for expr in header_exprs):
                return True
            inner_shadowed = shadowed | _function_local_bound_names(func_node=node)
            return any(node_has_unsafe_access(node=body_stmt, shadowed=inner_shadowed) for body_stmt in node.body)

        if isinstance(node, ast.Lambda):
            for default_expr in node.args.defaults:
                if node_has_unsafe_access(node=default_expr, shadowed=shadowed):
                    return True
            for kw_default in node.args.kw_defaults:
                if kw_default is not None and node_has_unsafe_access(node=kw_default, shadowed=shadowed):
                    return True
            lambda_params = {arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
            if node.args.vararg is not None:
                lambda_params.add(node.args.vararg.arg)
            if node.args.kwarg is not None:
                lambda_params.add(node.args.kwarg.arg)
            return node_has_unsafe_access(node=node.body, shadowed=shadowed | lambda_params)

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_shadowed = set(shadowed)
            for generator in node.generators:
                if node_has_unsafe_access(node=generator.iter, shadowed=frozenset(comp_shadowed)):
                    return True
                comp_shadowed.update(_binding_target_names(target=generator.target))
                if node_has_unsafe_access(node=generator.target, shadowed=frozenset(comp_shadowed)):
                    return True
                for if_clause in generator.ifs:
                    if node_has_unsafe_access(node=if_clause, shadowed=frozenset(comp_shadowed)):
                        return True
            frozen_comp_shadowed = frozenset(comp_shadowed)
            if isinstance(node, ast.DictComp):
                return node_has_unsafe_access(
                    node=node.key,
                    shadowed=frozen_comp_shadowed,
                ) or node_has_unsafe_access(
                    node=node.value,
                    shadowed=frozen_comp_shadowed,
                )
            return node_has_unsafe_access(node=node.elt, shadowed=frozen_comp_shadowed)

        return any(node_has_unsafe_access(node=child, shadowed=shadowed) for child in ast.iter_child_nodes(node=node))

    for index, stmt in enumerate(tree.body):
        if index in safe_tc_indices or isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue
        bound_names = _bound_names_in_scope(statement=stmt)
        if "*" in bound_names or bool(bound_names & bound_ancestor_roots):
            return True
        if _stmt_may_export_names_in_all(stmt=stmt, names=bound_ancestor_roots):
            return True
        if any(
            isinstance(child, ast.Global) and bool(set(child.names) & bound_ancestor_roots)
            for child in ast.walk(node=stmt)
        ):
            return True
        if node_has_unsafe_access(node=stmt, shadowed=frozenset()):
            return True

    return False


def _inspect_caller_ancestor_access(
    caller_path: Path,
    changed_file: Path,
    ancestor_inits: frozenset[Path],
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
) -> bool:
    """Parse ``caller_path`` at the pinned revision and check for unsafe ancestor bindings.

    Args:
        caller_path: Calling module path.
        changed_file: Target changed module path.
        ancestor_inits: Ancestor package ``__init__.py`` paths for ``changed_file``.
        repo_root: Repository root path for resolving imports.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.

    Returns:
        ``True`` if ``caller_path`` cannot be read/parsed or can unsafely reach
        ``changed_file`` via an ancestor package binding; ``False`` otherwise.
    """
    source = _read_intermediate_source(
        file_path=caller_path,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    if source is None:
        return True
    try:
        tree = ast.parse(source=source, filename=str(caller_path))
    except SyntaxError as exc:
        logger.info(
            msg="Failed to parse caller module for ancestor package access check",
            extra={"file": str(caller_path), "error": str(exc)},
        )
        return True

    safe_tc_indices = _safe_type_checking_stmt_indices(body=tree.body)
    bound_ancestor_roots: set[str] = set()
    other_bound_import_names: set[str] = set()

    for index, stmt in enumerate(tree.body):
        if index in safe_tc_indices:
            continue
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                resolved_full = _resolve_module_to_path(module=alias.name, repo_root=repo_root)
                if alias.asname is not None:
                    if _is_ancestor_init_path(resolved_path=resolved_full, ancestor_inits=ancestor_inits):
                        return True
                    other_bound_import_names.add(alias.asname)
                    continue
                if _is_ancestor_init_path(resolved_path=resolved_full, ancestor_inits=ancestor_inits):
                    return True
                root_name = alias.name.split(".")[0]
                resolved_root = _resolve_module_to_path(module=root_name, repo_root=repo_root)
                if _is_ancestor_init_path(resolved_path=resolved_root, ancestor_inits=ancestor_inits):
                    if resolved_full == changed_file:
                        continue
                    bound_ancestor_roots.add(root_name)
                else:
                    other_bound_import_names.add(root_name)
            continue

        if isinstance(stmt, ast.ImportFrom):
            if stmt.level > 0:
                return True
            if not stmt.module:
                continue
            if any(alias.name == "*" for alias in stmt.names):
                return True
            for alias in stmt.names:
                resolved_sub = _resolve_module_to_path(module=f"{stmt.module}.{alias.name}", repo_root=repo_root)
                if _is_ancestor_init_path(resolved_path=resolved_sub, ancestor_inits=ancestor_inits):
                    return True
                other_bound_import_names.add(alias.asname or alias.name)
            continue

        for nested_node in ast.walk(node=stmt):
            if isinstance(nested_node, ast.Import):
                for alias in nested_node.names:
                    bound_module = alias.name if alias.asname else alias.name.split(".")[0]
                    resolved_bound = _resolve_module_to_path(module=bound_module, repo_root=repo_root)
                    resolved_full = _resolve_module_to_path(module=alias.name, repo_root=repo_root)
                    if _is_ancestor_init_path(
                        resolved_path=resolved_bound,
                        ancestor_inits=ancestor_inits,
                    ) or _is_ancestor_init_path(
                        resolved_path=resolved_full,
                        ancestor_inits=ancestor_inits,
                    ):
                        return True
            elif isinstance(nested_node, ast.ImportFrom):
                if nested_node.level > 0:
                    return True
                if not nested_node.module:
                    continue
                if any(alias.name == "*" for alias in nested_node.names):
                    return True
                for alias in nested_node.names:
                    resolved_sub = _resolve_module_to_path(
                        module=f"{nested_node.module}.{alias.name}",
                        repo_root=repo_root,
                    )
                    if _is_ancestor_init_path(resolved_path=resolved_sub, ancestor_inits=ancestor_inits):
                        return True

    if not bound_ancestor_roots:
        return False
    if bound_ancestor_roots & other_bound_import_names:
        return True

    resolved_target = changed_file.resolve()
    forbidden_chains: set[tuple[str, ...]] = set()
    for root_name in bound_ancestor_roots:
        resolved_root = _resolve_module_to_path(module=root_name, repo_root=repo_root)
        if resolved_root is None:
            return True
        resolved_pkg_dir = resolved_root.parent.resolve()
        if not resolved_target.is_relative_to(resolved_pkg_dir):
            return True
        if changed_file.name == "__init__.py":
            rel_path = resolved_target.parent.relative_to(resolved_pkg_dir)
            forbidden_chains.add((root_name, *rel_path.parts))
        else:
            rel_path = resolved_target.relative_to(resolved_pkg_dir)
            forbidden_chains.add((root_name, *rel_path.parent.parts, rel_path.stem))

    return _ancestor_roots_have_unsafe_access(
        tree=tree,
        safe_tc_indices=safe_tc_indices,
        bound_ancestor_roots=frozenset(bound_ancestor_roots),
        forbidden_chains=frozenset(forbidden_chains),
    )


def _caller_has_unsafe_ancestor_access(
    caller_path: Path,
    caller_opaque_deps: set[Path] | frozenset[Path],
    changed_file: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    ancestor_access_cache: dict[tuple[Path, Path, str], bool] | None = None,
    ancestor_access_lock: threading.Lock | None = None,
    skip_when_direct_opaque: bool = True,
    caller_star_deps: set[Path] | frozenset[Path] | None = None,
    caller_has_relative_imports: bool | None = None,
) -> bool:
    """Return whether any direct import of ``caller_path`` exposes ``changed_file`` via an ancestor package.

    Distinguishes imports that actually bind an ancestor package of
    ``changed_file`` (``import pkg``, ``import pkg as alias``,
    ``from parent import pkg``, ``from pkg import *``, relative imports, nested
    ancestor imports, or unaliased dotted sibling imports such as
    ``import pkg.other`` which bind ``pkg``) from submodule imports that do NOT
    bind the ancestor package name (``from pkg import other`` or
    ``import pkg.other as alias``).  Only fails closed when an ancestor package
    is bound directly, a direct star import or relative import is present, or
    an unaliased dotted sibling import's bound ancestor root escapes or
    accesses a prefix matching ``changed_file``.

    Args:
        caller_path: Calling module path (test file, conftest/plugin, or intermediate).
        caller_opaque_deps: Direct opaque import paths of ``caller_path``.
        changed_file: Target changed module file path.
        repo_root: Repository root path for resolving imports.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        ancestor_access_cache: Optional per-run cache mapping
            ``(caller_path, changed_file, ref_key)`` to the unsafe-ancestor result.
        ancestor_access_lock: Optional lock synchronizing ``ancestor_access_cache``.
        skip_when_direct_opaque: When ``True``, return ``False`` immediately if
            ``changed_file in caller_opaque_deps`` (for callers that already
            handle direct opaque imports separately).  Set to ``False`` when the
            caller narrows direct opaque imports instead of failing closed.
        caller_star_deps: Optional direct star-import paths (``from mod import *``)
            of ``caller_path``.  When non-empty, fail closed (return ``True``)
            before the ancestor-related opaque short-circuit because a star
            import can introduce an ancestor package binding into
            ``caller_path``'s namespace.
        caller_has_relative_imports: Optional pre-computed flag indicating
            whether ``caller_path`` contains any runtime relative import.
            ``True`` fails closed immediately; ``False`` preserves the zero-I/O
            short-circuit when no ancestor-related opaque imports exist.

    Returns:
        ``True`` if ``caller_path`` can unsafely reach ``changed_file`` through
        an ancestor package binding; ``False`` otherwise.
    """
    if skip_when_direct_opaque and changed_file in caller_opaque_deps:
        return False

    ref_key = _pinned_read_cache_key(
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
    )
    cache_key: tuple[Path, Path, str] | None = (caller_path, changed_file, ref_key) if ref_key is not None else None
    if (
        ancestor_access_cache is not None
        and cache_key is not None
        and not caller_star_deps
        and caller_has_relative_imports is not True
    ):
        if ancestor_access_lock is not None:
            with ancestor_access_lock:
                if cache_key in ancestor_access_cache:
                    return ancestor_access_cache[cache_key]
        elif cache_key in ancestor_access_cache:
            return ancestor_access_cache[cache_key]

    ancestor_inits = _ancestor_package_init_paths(changed_file=changed_file, repo_root=repo_root)
    if not ancestor_inits:
        return False

    if caller_star_deps or caller_has_relative_imports is True:
        return True

    has_ancestor_related_opaque = any(
        opaque_dep != changed_file
        and opaque_dep != caller_path
        and opaque_dep.suffix == ".py"
        and (
            _is_ancestor_init_path(resolved_path=opaque_dep, ancestor_inits=ancestor_inits)
            or bool(_ancestor_package_init_paths(changed_file=opaque_dep, repo_root=repo_root) & ancestor_inits)
        )
        for opaque_dep in caller_opaque_deps
    )
    if (
        not has_ancestor_related_opaque
        and caller_has_relative_imports is False
        and (caller_star_deps is not None or not caller_opaque_deps)
    ):
        return False

    if ref_key is None or cache_key is None:
        logger.warning(
            msg="Cannot resolve pinned ref for ancestor package access check — failing closed",
            extra={"caller": str(caller_path), "changed_file": str(changed_file)},
        )
        return True

    if not has_ancestor_related_opaque and caller_has_relative_imports is False:
        inferred_star_deps = _extract_file_star_imports(
            file_path=caller_path,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
        )
        has_unsafe_access = inferred_star_deps is None or bool(inferred_star_deps)
    else:
        has_unsafe_access = _inspect_caller_ancestor_access(
            caller_path=caller_path,
            changed_file=changed_file,
            ancestor_inits=ancestor_inits,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
        )
    if ancestor_access_cache is not None:
        if ancestor_access_lock is not None:
            with ancestor_access_lock:
                ancestor_access_cache[cache_key] = has_unsafe_access
        else:
            ancestor_access_cache[cache_key] = has_unsafe_access

    return has_unsafe_access


def _hop2_has_unsafe_depth3_path(
    hop2_path: Path,
    hop2_syms: dict[Path, set[str]],
    hop2_opaque_deps: set[Path],
    hop3_candidates: set[Path],
    changed_file: Path,
    classification: SymbolClassification | None,
    repo_root: Path,
    intermediate_narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] | None = None,
    intermediate_narrowing_lock: threading.Lock | None = None,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
    bare_module_access_cache: dict[tuple[Path, Path, str], _ResolvedIntermediateAccess | None] | None = None,
    bare_module_access_lock: threading.Lock | None = None,
    intermediate_accessed_hop2: set[str] | frozenset[str] | None = None,
    ancestor_access_cache: dict[tuple[Path, Path, str], bool] | None = None,
    ancestor_access_lock: threading.Lock | None = None,
    depth3_path_cache: dict[tuple[Any, ...], bool | frozenset[Path] | None] | None = None,
    depth3_path_lock: threading.Lock | None = None,
) -> bool:
    """Return whether any reachable depth >= 3 path from ``hop2_path`` exposes modified or opaque symbols of ``changed_file``.

    Runs a cycle-safe BFS starting from ``hop3_candidates`` across all reachable
    downstream modules at depth >= 3 (``hop2_path -> hop3 -> ... -> changed_file``).
    Fails closed (returns ``True``) when any visited downstream module is
    unreadable/unparsable, unsafely exposes ``changed_file`` via an ancestor
    package binding, has a missing/unattributed/docstring-changed
    ``classification``, has an opaque or escaped bare import of ``changed_file``,
    imports a dynamic ``__getattr__`` symbol explicitly via ``from``, exposes a
    bare alias root of ``changed_file`` or an ancestor package root to its
    parent, or has modified-symbol overlap that cannot be narrowed away from its
    parent's accessed symbols (or executes at import time).

    Args:
        hop2_path: Hop-2 intermediate module path.
        hop2_syms: Direct symbol imports of ``hop2_path``.
        hop2_opaque_deps: Direct opaque imports of ``hop2_path``.
        hop3_candidates: Direct import paths of ``hop2_path`` seeding the
            reachable downstream BFS at depth >= 3.
        changed_file: Target changed module path.
        classification: Symbol classification for ``changed_file`` (or ``None``).
        repo_root: Repository root path.
        intermediate_narrowing_cache: Optional per-run cache for intermediate
            narrowing results.
        intermediate_narrowing_lock: Optional lock synchronizing
            ``intermediate_narrowing_cache``.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        file_imports_cache: Optional per-run cache for extracted file imports.
        file_imports_lock: Optional lock synchronizing ``file_imports_cache``.
        bare_module_access_cache: Optional per-run cache for resolved bare-module
            accesses.
        bare_module_access_lock: Optional lock synchronizing
            ``bare_module_access_cache``.
        intermediate_accessed_hop2: Symbols imported by the hop-1 intermediate
            from ``hop2_path``, or ``None`` when the hop-1 intermediate imported
            ``hop2_path`` opaquely.
        ancestor_access_cache: Optional per-run cache mapping
            ``(caller_path, changed_file, ref_key)`` to the unsafe-ancestor result.
        ancestor_access_lock: Optional lock synchronizing ``ancestor_access_cache``.
        depth3_path_cache: Optional per-run cache storing both hop-2 depth >= 3
            safety (and deep additive-risk) booleans and per-seed reachable
            import closures (``frozenset[Path] | None``, where ``None`` marks
            fail-closed closures) across callers sharing the same pinned
            revision and inputs.
        depth3_path_lock: Optional lock synchronizing ``depth3_path_cache``.

    Returns:
        ``True`` if any reachable depth >= 3 downstream path from ``hop2_path``
        has an unsafe dependency on ``changed_file``; ``False`` if every
        reachable downstream path is proven safe.
    """
    is_clean_additive_change = (
        classification is not None
        and not classification.has_runtime_docstring_change
        and not classification.has_unattributed_changes
        and not classification.modified_symbols
    )
    ancestor_inits = _ancestor_package_init_paths(changed_file=changed_file, repo_root=repo_root)
    initial_caller_access = frozenset(intermediate_accessed_hop2) if intermediate_accessed_hop2 is not None else None
    depth3_cache_key: tuple[Any, ...] | None = None
    if depth3_path_cache is not None:
        ref_key = _pinned_read_cache_key(
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
        )
        if ref_key is not None:
            cls_key = (
                None
                if classification is None
                else (
                    frozenset(classification.modified_symbols),
                    classification.has_unattributed_changes,
                    classification.has_runtime_docstring_change,
                    classification.static_defined_symbols,
                )
            )
            hop2_syms_key = frozenset((dep_path, frozenset(syms)) for dep_path, syms in hop2_syms.items())
            depth3_cache_key = (
                repo_root,
                hop2_path,
                hop2_syms_key,
                frozenset(hop2_opaque_deps),
                changed_file,
                frozenset(hop3_candidates),
                initial_caller_access,
                ref_key,
                cls_key,
            )
            if depth3_path_lock is not None:
                with depth3_path_lock:
                    if depth3_cache_key in depth3_path_cache:
                        return bool(depth3_path_cache[depth3_cache_key])
            elif depth3_cache_key in depth3_path_cache:
                return bool(depth3_path_cache[depth3_cache_key])

    def cache_and_return(result: bool) -> bool:
        if depth3_path_cache is not None and depth3_cache_key is not None:
            if depth3_path_lock is not None:
                with depth3_path_lock:
                    depth3_path_cache[depth3_cache_key] = result
            else:
                depth3_path_cache[depth3_cache_key] = result
        return result

    queue: deque[tuple[Path, dict[Path, set[str]], set[Path], frozenset[str] | None, Path]] = deque(
        (hop2_path, hop2_syms, hop2_opaque_deps, initial_caller_access, hop3_path)
        for hop3_path in sorted(hop3_candidates)
    )
    checked_node_imports: dict[Path, tuple[dict[Path, set[str]], set[Path]]] = {}
    checked_edge_caller_syms: dict[tuple[Path, Path], set[str] | None] = {}
    expanded_access: dict[Path, set[str] | None] = {}

    while queue:
        parent_path, parent_syms, parent_opaque_deps, caller_accessed_parent, child_path = queue.popleft()
        if child_path.suffix != ".py":
            continue

        edge_key = (parent_path, child_path)
        if edge_key in checked_edge_caller_syms:
            prev_caller_syms = checked_edge_caller_syms[edge_key]
            if prev_caller_syms is None:
                continue
            if caller_accessed_parent is not None and caller_accessed_parent.issubset(prev_caller_syms):
                continue
            checked_edge_caller_syms[edge_key] = (
                None if caller_accessed_parent is None else (prev_caller_syms | set(caller_accessed_parent))
            )
        else:
            checked_edge_caller_syms[edge_key] = None if caller_accessed_parent is None else set(caller_accessed_parent)

        if child_path in checked_node_imports:
            child_syms, child_opaque_deps = checked_node_imports[child_path]
        else:
            extracted_child = _extract_file_imports(
                file_path=child_path,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
            )
            if extracted_child is None:
                return cache_and_return(result=True)
            child_syms, child_opaque_deps = extracted_child
            checked_node_imports[child_path] = extracted_child
            if not is_clean_additive_change and _caller_has_unsafe_ancestor_access(
                caller_path=child_path,
                caller_opaque_deps=child_opaque_deps,
                changed_file=changed_file,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                ancestor_access_cache=ancestor_access_cache,
                ancestor_access_lock=ancestor_access_lock,
            ):
                return cache_and_return(result=True)

        child_is_opaque_on_changed = changed_file in child_opaque_deps
        child_has_sym_on_changed = changed_file in child_syms

        parent_resolved_child: _ResolvedIntermediateAccess | None = None
        parent_accessed_child: frozenset[str] | None
        if child_path in parent_opaque_deps:
            if not is_clean_additive_change:
                parent_resolved_child = _resolve_intermediate_accessed_symbols(
                    intermediate_path=parent_path,
                    changed_file=child_path,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    bare_module_access_cache=bare_module_access_cache,
                    bare_module_access_lock=bare_module_access_lock,
                )
                if parent_resolved_child is not None:
                    if changed_file not in parent_opaque_deps and _has_sibling_ancestor_access(
                        resolved_access=parent_resolved_child,
                        target_file=changed_file,
                        repo_root=repo_root,
                    ):
                        return cache_and_return(result=True)
                    parent_ancestor_roots = {
                        root_name
                        for root_name in parent_resolved_child.alias_root_names
                        if _is_ancestor_init_path(
                            resolved_path=_resolve_module_to_path(module=root_name, repo_root=repo_root),
                            ancestor_inits=ancestor_inits,
                        )
                    }
                    if parent_ancestor_roots and (
                        caller_accessed_parent is None or bool(caller_accessed_parent & parent_ancestor_roots)
                    ):
                        return cache_and_return(result=True)
                    reexports_child_alias = bool(parent_resolved_child.alias_root_names) and (
                        caller_accessed_parent is None
                        or bool(caller_accessed_parent & parent_resolved_child.alias_root_names)
                    )
                    parent_accessed_child = None if reexports_child_alias else parent_resolved_child.accessed_symbols
                else:
                    parent_accessed_child = None
            else:
                parent_accessed_child = frozenset()
        else:
            parent_accessed_child = frozenset(parent_syms.get(child_path, set()))

        if child_is_opaque_on_changed or child_has_sym_on_changed:
            if (
                classification is None
                or classification.has_runtime_docstring_change
                or classification.has_unattributed_changes
            ):
                return cache_and_return(result=True)

            if child_is_opaque_on_changed:
                child_resolved = _resolve_intermediate_accessed_symbols(
                    intermediate_path=child_path,
                    changed_file=changed_file,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    bare_module_access_cache=bare_module_access_cache,
                    bare_module_access_lock=bare_module_access_lock,
                )
                if child_resolved is None:
                    return cache_and_return(result=True)
                child_accessed_changed = child_resolved.accessed_symbols
                child_alias_roots = child_resolved.alias_root_names
                child_explicit_from_symbols = child_resolved.explicit_from_symbols | frozenset(
                    child_syms.get(changed_file, set())
                )
            else:
                child_accessed_changed = frozenset(child_syms[changed_file])
                child_alias_roots = frozenset()
                child_explicit_from_symbols = frozenset(child_syms[changed_file])

            if not is_clean_additive_change and child_path in parent_opaque_deps and parent_resolved_child is None:
                return cache_and_return(result=True)

            child_overlapping = _overlapping_modified_symbols(
                accessed_symbols=child_accessed_changed,
                classification=classification,
            )
            if _dynamic_getattr_overlapping(
                accessed_symbols=child_explicit_from_symbols,
                classification=classification,
            ):
                return cache_and_return(result=True)
            if child_alias_roots and (parent_accessed_child is None or bool(parent_accessed_child & child_alias_roots)):
                return cache_and_return(result=True)
            if child_overlapping:
                if parent_accessed_child is None:
                    return cache_and_return(result=True)
                child_import_time_clean, child_affected_in_parent = _narrow_intermediate_with_import_safety(
                    intermediate_path=child_path,
                    changed_file=changed_file,
                    overlapping=child_overlapping,
                    conftest_imported=set(parent_accessed_child),
                    repo_root=repo_root,
                    narrowing_cache=intermediate_narrowing_cache,
                    narrowing_cache_lock=intermediate_narrowing_lock,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                )
                if not child_import_time_clean or child_affected_in_parent:
                    return cache_and_return(result=True)

        if is_clean_additive_change:
            continue

        should_expand = False
        if child_path not in expanded_access:
            expanded_access[child_path] = None if parent_accessed_child is None else set(parent_accessed_child)
            should_expand = True
        else:
            prev_expanded = expanded_access[child_path]
            if prev_expanded is not None:
                if parent_accessed_child is None:
                    expanded_access[child_path] = None
                    should_expand = True
                elif not parent_accessed_child.issubset(prev_expanded):
                    prev_expanded.update(parent_accessed_child)
                    should_expand = True

        if should_expand:
            next_candidates = (set(child_syms.keys()) | child_opaque_deps) - {changed_file, child_path}
            for next_path in sorted(next_candidates):
                if next_path.suffix == ".py":
                    queue.append((child_path, child_syms, child_opaque_deps, parent_accessed_child, next_path))

    return cache_and_return(result=False)


def _evaluate_hop2_candidates(
    caller_path: Path,
    caller_imported_syms: set[str] | None,
    intermediate_path: Path,
    intermediate_syms: dict[Path, set[str]],
    intermediate_opaque_deps: set[Path],
    changed_file: Path,
    classification: SymbolClassification | None,
    repo_root: Path,
    intermediate_narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] | None = None,
    intermediate_narrowing_lock: threading.Lock | None = None,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
    bare_module_access_cache: dict[tuple[Path, Path, str], _ResolvedIntermediateAccess | None] | None = None,
    bare_module_access_lock: threading.Lock | None = None,
    ancestor_access_cache: dict[tuple[Path, Path, str], bool] | None = None,
    ancestor_access_lock: threading.Lock | None = None,
    depth3_path_cache: dict[tuple[Any, ...], bool | frozenset[Path] | None] | None = None,
    depth3_path_lock: threading.Lock | None = None,
    resolve_safe_depth3_path: bool = False,
) -> _Hop2EvaluationResult:
    """Evaluate bounded hop-2 paths ``caller -> intermediate_path -> hop2 -> changed_file``.

    First checks ``_caller_has_unsafe_ancestor_access`` across all direct opaque
    imports of ``intermediate_path`` (even those not reaching ``changed_file``)
    unless ``classification`` proves a clean additive/non-behavioral change.
    Then, for every direct import ``hop2_path`` of ``intermediate_path``
    (excluding ``changed_file``, ``intermediate_path``, and ``caller_path``):
    - fails closed if ``hop2_path`` is unreadable/unparsable or, for
      non-additive changes, reaches modified or opaque symbols of
      ``changed_file`` via any reachable downstream route at depth >= 3
      (``caller -> intermediate_path -> hop2 -> hop3 -> ... -> changed_file``),
    - skips ``hop2_path`` when it does not import ``changed_file`` directly,
    - resolves ``hop2_path``'s accessed symbols (explicit ``from ... import`` or
      clean bare-module ``<alias>.<attr>`` reads), always resolves
      ``intermediate_path``'s bare-module accesses on ``hop2_path`` when
      ``hop2_path`` is opaquely imported (even when ``caller_imported_syms`` is
      ``None``) to catch escapes and sibling ancestor accesses, and checks for
      bare-alias re-export across both ``intermediate_path -> hop2_path`` and
      ``caller_path -> intermediate_path``,
    - skips ``hop2_path`` when it accesses no modified symbol of ``changed_file``
      and no alias re-export bypass exists,
    - otherwise runs ``_narrow_intermediate_with_import_safety`` on ``hop2_path``
      and then on ``intermediate_path`` against ``caller_imported_syms``, failing
      closed on import-time execution or opaque caller access.

    Args:
        caller_path: Originating test file or ``conftest.py``/plugin path.
        caller_imported_syms: Explicit symbols imported by ``caller_path`` from
            ``intermediate_path``, or ``None`` when ``caller_path`` imported
            ``intermediate_path`` opaquely.
        intermediate_path: Hop-1 intermediate module imported by ``caller_path``.
        intermediate_syms: Direct symbol imports of ``intermediate_path``.
        intermediate_opaque_deps: Direct opaque imports of ``intermediate_path``.
        changed_file: Target changed module path.
        classification: Symbol classification for ``changed_file`` (or ``None``).
        repo_root: Repository root path.
        intermediate_narrowing_cache: Optional per-run cache for intermediate
            narrowing results.
        intermediate_narrowing_lock: Optional lock synchronizing
            ``intermediate_narrowing_cache``.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        file_imports_cache: Optional per-run cache for extracted file imports.
        file_imports_lock: Optional lock synchronizing ``file_imports_cache``.
        bare_module_access_cache: Optional per-run cache for resolved bare-module
            accesses.
        bare_module_access_lock: Optional lock synchronizing
            ``bare_module_access_cache``.
        ancestor_access_cache: Optional per-run cache mapping
            ``(caller_path, changed_file, ref_key)`` to the unsafe-ancestor result.
        ancestor_access_lock: Optional lock synchronizing ``ancestor_access_cache``.
        depth3_path_cache: Optional per-run cache storing both hop-2 depth >= 3
            safety (and deep additive-risk) booleans and per-seed reachable
            import closures (``frozenset[Path] | None``, where ``None`` marks
            fail-closed closures) across callers sharing the same pinned
            revision and inputs.
        depth3_path_lock: Optional lock synchronizing ``depth3_path_cache``.
        resolve_safe_depth3_path: When ``True``, mark ``found_path=True`` when
            ``_hop2_has_unsafe_depth3_path`` proves ``hop3_candidates`` safe and
            ``changed_file`` is reachable from ``hop3_candidates`` (preventing
            proven-safe deep conftest chains from tripping unresolved fallbacks).

    Returns:
        ``_Hop2EvaluationResult`` describing whether any hop-2 path reached
        ``changed_file``, whether any hop-2 path failed closed, and which
        symbols in ``caller_imported_syms`` are affected.
    """
    formatted_changed = _format_repo_relative_path(file_path=changed_file, repo_root=repo_root)
    is_clean_additive_change = (
        classification is not None
        and not classification.has_runtime_docstring_change
        and not classification.has_unattributed_changes
        and not classification.modified_symbols
    )
    if not is_clean_additive_change and _caller_has_unsafe_ancestor_access(
        caller_path=intermediate_path,
        caller_opaque_deps=intermediate_opaque_deps,
        changed_file=changed_file,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
        ancestor_access_cache=ancestor_access_cache,
        ancestor_access_lock=ancestor_access_lock,
    ):
        return _Hop2EvaluationResult(
            found_path=True,
            fail_closed=True,
            fail_reason=(
                f"{formatted_changed} (ancestor package access via {intermediate_path.relative_to(repo_root)})"
            ),
        )

    hop2_candidates = (set(intermediate_syms.keys()) | intermediate_opaque_deps) - {
        changed_file,
        intermediate_path,
        caller_path,
    }
    if not hop2_candidates:
        return _Hop2EvaluationResult(found_path=False, fail_closed=False)

    found_path = False
    affected_caller_syms: set[str] = set()

    for hop2_path in sorted(hop2_candidates):
        if hop2_path.suffix != ".py":
            continue
        extracted_hop2 = _extract_file_imports(
            file_path=hop2_path,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
        )
        if extracted_hop2 is None:
            return _Hop2EvaluationResult(
                found_path=True,
                fail_closed=True,
                fail_reason=(
                    f"{formatted_changed} (unreadable hop-2 intermediate "
                    f"{hop2_path.relative_to(repo_root)} via {intermediate_path.relative_to(repo_root)})"
                ),
            )
        hop2_syms, hop2_opaque_deps = extracted_hop2

        if not is_clean_additive_change and _caller_has_unsafe_ancestor_access(
            caller_path=hop2_path,
            caller_opaque_deps=hop2_opaque_deps,
            changed_file=changed_file,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            ancestor_access_cache=ancestor_access_cache,
            ancestor_access_lock=ancestor_access_lock,
        ):
            return _Hop2EvaluationResult(
                found_path=True,
                fail_closed=True,
                fail_reason=(
                    f"{formatted_changed} (ancestor package access via "
                    f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                ),
            )

        inter_is_opaque_on_hop2 = hop2_path in intermediate_opaque_deps
        inter_resolved_hop2: _ResolvedIntermediateAccess | None = None
        inter_resolved_hop2_checked = False

        if not is_clean_additive_change:
            hop3_candidates = (set(hop2_syms.keys()) | hop2_opaque_deps) - {
                changed_file,
                hop2_path,
                intermediate_path,
                caller_path,
            }
            if hop3_candidates:
                inter_accessed_hop2_for_depth3: set[str] | frozenset[str] | None
                if inter_is_opaque_on_hop2:
                    inter_resolved_hop2 = _resolve_intermediate_accessed_symbols(
                        intermediate_path=intermediate_path,
                        changed_file=hop2_path,
                        repo_root=repo_root,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                        bare_module_access_cache=bare_module_access_cache,
                        bare_module_access_lock=bare_module_access_lock,
                    )
                    inter_resolved_hop2_checked = True
                    # Only narrow depth-3 alias re-export when caller cannot reach
                    # hop2's module object via intermediate's bare-module alias root.
                    if (
                        inter_resolved_hop2 is not None
                        and caller_imported_syms is not None
                        and not (caller_imported_syms & inter_resolved_hop2.alias_root_names)
                    ):
                        inter_accessed_hop2_for_depth3 = inter_resolved_hop2.accessed_symbols
                    else:
                        inter_accessed_hop2_for_depth3 = None
                else:
                    inter_accessed_hop2_for_depth3 = intermediate_syms.get(hop2_path, set())
                if _hop2_has_unsafe_depth3_path(
                    hop2_path=hop2_path,
                    hop2_syms=hop2_syms,
                    hop2_opaque_deps=hop2_opaque_deps,
                    hop3_candidates=hop3_candidates,
                    changed_file=changed_file,
                    classification=classification,
                    repo_root=repo_root,
                    intermediate_narrowing_cache=intermediate_narrowing_cache,
                    intermediate_narrowing_lock=intermediate_narrowing_lock,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    file_imports_cache=file_imports_cache,
                    file_imports_lock=file_imports_lock,
                    bare_module_access_cache=bare_module_access_cache,
                    bare_module_access_lock=bare_module_access_lock,
                    intermediate_accessed_hop2=inter_accessed_hop2_for_depth3,
                    ancestor_access_cache=ancestor_access_cache,
                    ancestor_access_lock=ancestor_access_lock,
                    depth3_path_cache=depth3_path_cache,
                    depth3_path_lock=depth3_path_lock,
                ):
                    return _Hop2EvaluationResult(
                        found_path=True,
                        fail_closed=True,
                        fail_reason=(
                            f"{formatted_changed} (depth > 2 transitive via "
                            f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                        ),
                    )
                if (
                    resolve_safe_depth3_path
                    and not found_path
                    and _is_target_reachable_from_seeds(
                        seed_paths=hop3_candidates,
                        target_file=changed_file,
                        repo_root=repo_root,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                        file_imports_cache=file_imports_cache,
                        file_imports_lock=file_imports_lock,
                        depth3_path_cache=depth3_path_cache,
                        depth3_path_lock=depth3_path_lock,
                    )
                ):
                    found_path = True

        hop2_is_opaque_on_changed = changed_file in hop2_opaque_deps
        hop2_has_sym_on_changed = changed_file in hop2_syms
        if not hop2_is_opaque_on_changed and not hop2_has_sym_on_changed:
            continue

        found_path = True
        if (
            classification is None
            or classification.has_runtime_docstring_change
            or classification.has_unattributed_changes
        ):
            return _Hop2EvaluationResult(
                found_path=True,
                fail_closed=True,
                fail_reason=(
                    f"{formatted_changed} (hop-2 transitive via "
                    f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                ),
            )
        if not classification.modified_symbols:
            continue

        if hop2_is_opaque_on_changed:
            hop2_resolved = _resolve_intermediate_accessed_symbols(
                intermediate_path=hop2_path,
                changed_file=changed_file,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                bare_module_access_cache=bare_module_access_cache,
                bare_module_access_lock=bare_module_access_lock,
            )
            if hop2_resolved is None:
                return _Hop2EvaluationResult(
                    found_path=True,
                    fail_closed=True,
                    fail_reason=(
                        f"{formatted_changed} (opaque hop-2 via "
                        f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                    ),
                )
            hop2_accessed_changed = hop2_resolved.accessed_symbols
            hop2_alias_roots = hop2_resolved.alias_root_names
            hop2_explicit_from_symbols = hop2_resolved.explicit_from_symbols | frozenset(
                hop2_syms.get(changed_file, set())
            )
        else:
            hop2_accessed_changed = frozenset(hop2_syms[changed_file])
            hop2_alias_roots = frozenset()
            hop2_explicit_from_symbols = frozenset(hop2_syms[changed_file])

        hop2_overlapping = _overlapping_modified_symbols(
            accessed_symbols=hop2_accessed_changed,
            classification=classification,
        )
        if _dynamic_getattr_overlapping(
            accessed_symbols=hop2_explicit_from_symbols,
            classification=classification,
        ):
            return _Hop2EvaluationResult(
                found_path=True,
                fail_closed=True,
                fail_reason=(
                    f"{formatted_changed} (dynamic __getattr__ hop-2 via "
                    f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                ),
            )

        if inter_is_opaque_on_hop2:
            if not inter_resolved_hop2_checked:
                inter_resolved_hop2 = _resolve_intermediate_accessed_symbols(
                    intermediate_path=intermediate_path,
                    changed_file=hop2_path,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    bare_module_access_cache=bare_module_access_cache,
                    bare_module_access_lock=bare_module_access_lock,
                )
            if inter_resolved_hop2 is None:
                return _Hop2EvaluationResult(
                    found_path=True,
                    fail_closed=True,
                    fail_reason=(
                        f"{formatted_changed} (opaque hop-2 import via "
                        f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                    ),
                )
            if changed_file not in intermediate_opaque_deps and _has_sibling_ancestor_access(
                resolved_access=inter_resolved_hop2,
                target_file=changed_file,
                repo_root=repo_root,
            ):
                return _Hop2EvaluationResult(
                    found_path=True,
                    fail_closed=True,
                    fail_reason=(
                        f"{formatted_changed} (sibling ancestor access via "
                        f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                    ),
                )
            ancestor_inits = _ancestor_package_init_paths(changed_file=changed_file, repo_root=repo_root)
            inter_ancestor_roots = {
                root_name
                for root_name in inter_resolved_hop2.alias_root_names
                if _is_ancestor_init_path(
                    resolved_path=_resolve_module_to_path(module=root_name, repo_root=repo_root),
                    ancestor_inits=ancestor_inits,
                )
            }
            if caller_imported_syms is None:
                if hop2_alias_roots or hop2_overlapping or (not is_clean_additive_change and inter_ancestor_roots):
                    return _Hop2EvaluationResult(
                        found_path=True,
                        fail_closed=True,
                        fail_reason=(
                            f"{formatted_changed} (opaque hop-2 via "
                            f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                        ),
                    )
                continue
            if (hop2_alias_roots or hop2_overlapping) and (caller_imported_syms & inter_resolved_hop2.alias_root_names):
                return _Hop2EvaluationResult(
                    found_path=True,
                    fail_closed=True,
                    fail_reason=(
                        f"{formatted_changed} (re-exported hop-2 alias via "
                        f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                    ),
                )
            if not is_clean_additive_change and (caller_imported_syms & inter_ancestor_roots):
                return _Hop2EvaluationResult(
                    found_path=True,
                    fail_closed=True,
                    fail_reason=(
                        f"{formatted_changed} (re-exported ancestor package root via "
                        f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                    ),
                )
            if inter_resolved_hop2.accessed_symbols & hop2_alias_roots:
                return _Hop2EvaluationResult(
                    found_path=True,
                    fail_closed=True,
                    fail_reason=(
                        f"{formatted_changed} (hop-2 bare alias access via "
                        f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                    ),
                )
            inter_accessed_hop2 = inter_resolved_hop2.accessed_symbols
        else:
            inter_syms_from_hop2 = intermediate_syms.get(hop2_path, set())
            if inter_syms_from_hop2 & hop2_alias_roots:
                return _Hop2EvaluationResult(
                    found_path=True,
                    fail_closed=True,
                    fail_reason=(
                        f"{formatted_changed} (re-exported hop-2 bare alias via "
                        f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                    ),
                )
            inter_accessed_hop2 = frozenset(inter_syms_from_hop2)

        if not hop2_overlapping:
            continue

        hop2_import_time_clean, hop2_affected_in_inter = _narrow_intermediate_with_import_safety(
            intermediate_path=hop2_path,
            changed_file=changed_file,
            overlapping=hop2_overlapping,
            conftest_imported=set(inter_accessed_hop2),
            repo_root=repo_root,
            narrowing_cache=intermediate_narrowing_cache,
            narrowing_cache_lock=intermediate_narrowing_lock,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
        )
        if not hop2_import_time_clean:
            return _Hop2EvaluationResult(
                found_path=True,
                fail_closed=True,
                fail_reason=(
                    f"{formatted_changed} (import-time hop-2 via "
                    f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                ),
            )
        if not hop2_affected_in_inter:
            continue

        if caller_imported_syms is None:
            return _Hop2EvaluationResult(
                found_path=True,
                fail_closed=True,
                fail_reason=(
                    f"{formatted_changed} (opaque hop-2 affected via "
                    f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                ),
            )

        inter_import_time_clean, inter_affected_in_caller = _narrow_intermediate_with_import_safety(
            intermediate_path=intermediate_path,
            changed_file=hop2_path,
            overlapping=hop2_affected_in_inter,
            conftest_imported=caller_imported_syms,
            repo_root=repo_root,
            narrowing_cache=intermediate_narrowing_cache,
            narrowing_cache_lock=intermediate_narrowing_lock,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
        )
        if not inter_import_time_clean:
            return _Hop2EvaluationResult(
                found_path=True,
                fail_closed=True,
                fail_reason=(
                    f"{formatted_changed} (import-time hop-2 propagation via "
                    f"{intermediate_path.relative_to(repo_root)} -> {hop2_path.relative_to(repo_root)})"
                ),
            )
        if inter_affected_in_caller:
            affected_caller_syms.update(inter_affected_in_caller)

    return _Hop2EvaluationResult(
        found_path=found_path,
        fail_closed=False,
        affected_caller_symbols=frozenset(affected_caller_syms),
    )


def _parse_pinned_conftest_module(
    conftest_path: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
) -> ast.Module | None:
    """Read and parse ``conftest_path`` at the pinned revision, returning ``None`` on failure.

    Args:
        conftest_path: Path to the ``conftest.py`` or plugin module.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.

    Returns:
        Parsed ``ast.Module`` for ``conftest_path``, or ``None`` if the file
        cannot be read or parsed.
    """
    source = _read_intermediate_source(
        file_path=conftest_path,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    if source is None:
        return None
    try:
        return ast.parse(source=source, filename=str(conftest_path))
    except SyntaxError as exc:
        logger.info(
            msg="Failed to parse conftest module for import-time safety check",
            extra={"file": str(conftest_path), "error": str(exc)},
        )
        return None


def _collect_conftest_hook_names(tree: ast.Module) -> set[str]:
    """Collect module-scope ``pytest_*`` hook names from a conftest/plugin AST.

    Finds top-level ``def`` / ``async def pytest_*``, assigned ``pytest_* = ...``
    (including ``AnnAssign`` with a value), ``from ... import pytest_*``
    re-exports, and hooks conditionally defined, assigned, or re-exported inside
    module-level control-flow blocks (``if``, ``for``, ``while``, ``with``,
    ``try``, ``match``) while skipping safe ``if TYPE_CHECKING:`` bodies and
    never traversing inside nested function or class bodies.

    Args:
        tree: Parsed ``conftest.py`` or plugin module AST.

    Returns:
        Set of ``pytest_*`` hook names defined at module scope.
    """
    hook_names: set[str] = set()
    safe_tc_indices = _safe_type_checking_stmt_indices(body=tree.body, allow_orelse=True)

    def collect_from_stmts(stmts: list[ast.stmt]) -> None:
        for stmt_node in stmts:
            if isinstance(stmt_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if stmt_node.name.startswith("pytest_"):
                    hook_names.add(stmt_node.name)
            elif isinstance(stmt_node, ast.ClassDef):
                continue
            elif isinstance(stmt_node, ast.ImportFrom):
                for alias in stmt_node.names:
                    if alias.name == "*":
                        continue
                    bound_name = alias.asname or alias.name
                    if bound_name.startswith("pytest_"):
                        hook_names.add(bound_name)
            elif isinstance(stmt_node, ast.Assign):
                for target in stmt_node.targets:
                    for bound_name in _binding_target_names(target=target):
                        if bound_name.startswith("pytest_"):
                            hook_names.add(bound_name)
            elif isinstance(stmt_node, ast.AnnAssign) and stmt_node.value is not None:
                for bound_name in _binding_target_names(target=stmt_node.target):
                    if bound_name.startswith("pytest_"):
                        hook_names.add(bound_name)
            elif isinstance(stmt_node, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                collect_from_stmts(stmts=stmt_node.body)
                collect_from_stmts(stmts=stmt_node.orelse)
            elif isinstance(stmt_node, (ast.With, ast.AsyncWith)):
                collect_from_stmts(stmts=stmt_node.body)
            elif isinstance(stmt_node, (ast.Try, ast.TryStar)):
                collect_from_stmts(stmts=stmt_node.body)
                for handler in stmt_node.handlers:
                    collect_from_stmts(stmts=handler.body)
                collect_from_stmts(stmts=stmt_node.orelse)
                collect_from_stmts(stmts=stmt_node.finalbody)
            elif isinstance(stmt_node, ast.Match):
                for match_case in stmt_node.cases:
                    collect_from_stmts(stmts=match_case.body)

    for index, top_stmt in enumerate(tree.body):
        if index in safe_tc_indices and isinstance(top_stmt, ast.If):
            collect_from_stmts(stmts=top_stmt.orelse)
        else:
            collect_from_stmts(stmts=[top_stmt])
    return hook_names


def _is_conftest_symbol_import_time_clean(
    conftest_path: Path,
    target_file: Path,
    overlapping: set[str],
    repo_root: Path,
    intermediate_narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] | None = None,
    intermediate_narrowing_lock: threading.Lock | None = None,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    conftest_hook_funcs: set[str] | None = None,
) -> bool:
    """Return whether ``conftest_path`` avoids executing ``overlapping`` at import time or in hooks.

    Returns ``True`` for an empty ``conftest_path`` module (which cannot execute
    anything at import time or define hooks), ``False`` on read/parse failure,
    and otherwise delegates to ``_narrow_intermediate_with_import_safety`` with
    ``conftest_hook_funcs`` (or collected module-scope ``pytest_*`` hooks when
    not supplied) so pytest hooks referencing ``overlapping`` flag even
    fixtureless tests.

    Args:
        conftest_path: Path to the ``conftest.py`` or plugin module.
        target_file: Directly imported module (changed file or intermediate).
        overlapping: Affected symbol names imported by ``conftest_path`` from
            ``target_file``.
        repo_root: Repository root path.
        intermediate_narrowing_cache: Optional per-run cache for intermediate
            narrowing results.
        intermediate_narrowing_lock: Optional lock synchronizing
            ``intermediate_narrowing_cache``.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        conftest_hook_funcs: Optional pre-collected set of ``pytest_*`` hook
            names defined in ``conftest_path``.

    Returns:
        ``True`` if importing ``conftest_path`` and running its ``pytest_*``
        hooks cannot execute ``overlapping``; ``False`` otherwise (fail-closed).
    """
    conftest_tree: ast.Module | None = None
    hook_names = conftest_hook_funcs
    if hook_names is None:
        conftest_tree = _parse_pinned_conftest_module(
            conftest_path=conftest_path,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
        )
        if conftest_tree is None:
            return False
        hook_names = _collect_conftest_hook_names(tree=conftest_tree)

    cache_key = (conftest_path, target_file, frozenset(overlapping))
    if intermediate_narrowing_cache is not None:
        if intermediate_narrowing_lock is not None:
            with intermediate_narrowing_lock:
                cached_entry = intermediate_narrowing_cache.get(cache_key)
        else:
            cached_entry = intermediate_narrowing_cache.get(cache_key)
        if cached_entry is not None:
            import_time_clean, proven_safe_names = cached_entry
            return import_time_clean and not (hook_names - proven_safe_names)

    if conftest_tree is None:
        conftest_tree = _parse_pinned_conftest_module(
            conftest_path=conftest_path,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
        )
    if conftest_tree is None:
        return False
    if not conftest_tree.body:
        if intermediate_narrowing_cache is not None:
            if intermediate_narrowing_lock is not None:
                with intermediate_narrowing_lock:
                    intermediate_narrowing_cache[cache_key] = (True, frozenset())
            else:
                intermediate_narrowing_cache[cache_key] = (True, frozenset())
        return True
    conftest_import_clean, affected_hooks = _narrow_intermediate_with_import_safety(
        intermediate_path=conftest_path,
        changed_file=target_file,
        overlapping=overlapping,
        conftest_imported=hook_names,
        repo_root=repo_root,
        narrowing_cache=intermediate_narrowing_cache,
        narrowing_cache_lock=intermediate_narrowing_lock,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
    )
    return conftest_import_clean and not affected_hooks


def _check_conftest_pathway(
    changed_file: Path,
    marked_test: MarkedTest,
    conftest_symbol_imports: dict[Path, dict[Path, set[str]]],
    conftest_opaque_deps: dict[Path, set[Path]],
    modified_symbols_cache: dict[Path, SymbolClassification | None],
    fixtures_dict: dict[str, Fixture],
    repo_root: Path,
    intermediate_narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] | None = None,
    intermediate_narrowing_lock: threading.Lock | None = None,
    fallback_if_unresolved: bool = True,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
    bare_module_access_cache: dict[tuple[Path, Path, str], _ResolvedIntermediateAccess | None] | None = None,
    bare_module_access_lock: threading.Lock | None = None,
    ancestor_access_cache: dict[tuple[Path, Path, str], bool] | None = None,
    ancestor_access_lock: threading.Lock | None = None,
    conftest_has_relative_imports: dict[Path, bool | None] | None = None,
    depth3_path_cache: dict[tuple[Any, ...], bool | frozenset[Path] | None] | None = None,
    depth3_path_lock: threading.Lock | None = None,
) -> tuple[bool, list[str]]:
    """Check if a changed file affects a test via conftest or plugin imports.

    Inspects every ``conftest.py`` and static ``pytest_plugins`` module in
    ``marked_test.dependencies | marked_test.plugin_dependencies`` to check
    whether any fixture used (directly or transitively) by ``marked_test`` or
    any module-scope ``pytest_*`` hook (including top-level ``def``/``async def``,
    assigned ``pytest_* = ...`` / ``AnnAssign``, and conditionally defined
    hooks) is affected by ``changed_file`` via opaque imports (honoring
    ``has_unattributed_changes``, ``has_runtime_docstring_change``, and
    ancestor-package sibling accesses across all opaque deps of the conftest),
    direct symbol imports, or bounded 1-hop and 2-hop transitive intermediate
    module imports (plus depth >= 3 safety verification).  Intermediate modules
    and hop-2 conftest imports are read at the pinned revision (failing closed
    on missing PR head refs, read errors, or parse errors) and checked for
    import-time and ``pytest_*`` hook safety via
    ``_narrow_intermediate_with_import_safety`` so import-time execution or hook
    references to modified or unattributed code flag even fixtureless tests,
    while fixtureless tests remain excluded when neither hooks, fixtures, nor
    import-time code reference the modified symbols.

    Args:
        changed_file: The changed file to check.
        marked_test: The test being checked for impact.
        conftest_symbol_imports: Mapping of conftest/plugin paths to their
            resolved symbol imports.
        conftest_opaque_deps: Mapping of conftest/plugin paths to file paths
            they import opaquely.
        modified_symbols_cache: Pre-computed mapping of changed file paths
            to their symbol classifications.
        fixtures_dict: Dictionary of all fixtures.
        repo_root: Repository root path.
        intermediate_narrowing_cache: Optional per-run cache mapping
            ``(intermediate_path, changed_file, frozenset(overlapping))`` to
            ``(import_time_clean, proven_safe_names)``.
        intermediate_narrowing_lock: Optional lock synchronizing access to
            ``intermediate_narrowing_cache`` across worker threads.
        fallback_if_unresolved: When ``True``, fall back conservatively to
            file-level flagging if no conftest/plugin pathway mentions
            ``changed_file``.  When ``False`` (used when ``marked_test``
            already has an explicit non-overlapping ``symbol_imports`` entry
            for ``changed_file``), return ``(False, [])`` instead.
        github_pr_info: Optional GitHub PR info for API-based pinned reads of
            intermediate modules.
        pr_head_ref: Optional pinned PR head commit SHA used in PR mode for
            pinned intermediate module reads.
        is_checkout: Whether the analyzer is running in verified ``--checkout``
            mode where local ``git show`` reads ``pr_head_ref`` without GitHub
            API calls.
        local_head_ref: Optional pinned local commit SHA for local ``git show``
            reads of intermediate modules.
        pinned_file_cache: Optional per-run cache mapping
            ``(cache_key, file_path)`` to ``(source, is_not_found)``.
        pinned_file_lock: Optional lock synchronizing access to
            ``pinned_file_cache`` across worker threads.
        file_imports_cache: Optional per-run cache mapping
            ``(file_path, ref_key)`` to extracted intermediate imports or
            ``None`` on read/parse failure.
        file_imports_lock: Optional lock synchronizing access to
            ``file_imports_cache`` across worker threads.
        bare_module_access_cache: Optional per-run cache mapping
            ``(intermediate_path, changed_file, ref_key)`` to
            ``_ResolvedIntermediateAccess | None`` (``None`` when opaque).
        bare_module_access_lock: Optional lock synchronizing access to
            ``bare_module_access_cache`` across worker threads.
        ancestor_access_cache: Optional per-run cache mapping
            ``(caller_path, changed_file, ref_key)`` to the unsafe-ancestor result.
        ancestor_access_lock: Optional lock synchronizing ``ancestor_access_cache``
            across worker threads.
        conftest_has_relative_imports: Optional mapping of conftest/plugin paths
            to whether they contain runtime relative imports, or ``None`` if
            read/parse failed.
        depth3_path_cache: Optional per-run cache storing both hop-2 depth >= 3
            safety (and deep additive-risk) booleans and per-seed reachable
            import closures (``frozenset[Path] | None``, where ``None`` marks
            fail-closed closures) across callers sharing the same pinned
            revision and inputs.
        depth3_path_lock: Optional lock synchronizing ``depth3_path_cache``
            across worker threads.

    Returns:
        Tuple of ``(is_affected, matching_deps)`` where ``is_affected`` is
        ``True`` if the test is affected via a conftest/plugin pathway (or
        file-level fallback when ``fallback_if_unresolved`` is ``True``), and
        ``matching_deps`` is the list of dependency description strings.
    """
    matching_deps: list[str] = []
    conftest_resolved = False
    used_fixtures = _expand_used_fixtures(direct_fixtures=marked_test.fixtures, fixtures_dict=fixtures_dict)

    for conftest_path in marked_test.dependencies | marked_test.plugin_dependencies:
        if (
            conftest_path.name != "conftest.py"
            and conftest_path not in marked_test.plugin_dependencies
            and conftest_path not in conftest_symbol_imports
            and conftest_path not in conftest_opaque_deps
        ):
            continue

        # Check if conftest opaquely imports the changed file or reaches it via an ancestor package
        opaque_set = conftest_opaque_deps.get(conftest_path, set())
        conftest_tree_loaded = False
        cached_conftest_tree: ast.Module | None = None
        cached_conftest_hook_funcs: set[str] | None = None

        def get_conftest_tree() -> ast.Module | None:
            nonlocal conftest_tree_loaded, cached_conftest_tree
            if not conftest_tree_loaded:
                cached_conftest_tree = _parse_pinned_conftest_module(
                    conftest_path=conftest_path,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                )
                conftest_tree_loaded = True
            return cached_conftest_tree

        def get_conftest_hook_funcs() -> set[str] | None:
            nonlocal cached_conftest_hook_funcs
            if cached_conftest_hook_funcs is None:
                parsed_conftest_tree = get_conftest_tree()
                if parsed_conftest_tree is None:
                    return None
                cached_conftest_hook_funcs = _collect_conftest_hook_names(tree=parsed_conftest_tree)
            return cached_conftest_hook_funcs

        classification = modified_symbols_cache.get(changed_file)
        is_clean_additive_change = (
            classification is not None
            and not classification.has_runtime_docstring_change
            and not classification.has_unattributed_changes
            and not classification.modified_symbols
        )
        if not is_clean_additive_change and _caller_has_unsafe_ancestor_access(
            caller_path=conftest_path,
            caller_opaque_deps=opaque_set,
            changed_file=changed_file,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            ancestor_access_cache=ancestor_access_cache,
            ancestor_access_lock=ancestor_access_lock,
            skip_when_direct_opaque=False,
            caller_has_relative_imports=(
                conftest_has_relative_imports.get(conftest_path) if conftest_has_relative_imports is not None else None
            ),
        ):
            matching_deps.append(
                f"{changed_file.relative_to(repo_root)} (ancestor package access via "
                f"{conftest_path.relative_to(repo_root)})"
            )
            return True, matching_deps
        if changed_file in opaque_set:
            # Try symbol-level narrowing before falling back to file-level
            if classification is None or classification.has_runtime_docstring_change:
                matching_deps.append(
                    f"{changed_file.relative_to(repo_root)} (opaque import via {conftest_path.relative_to(repo_root)})"
                )
                return True, matching_deps
            if not classification.modified_symbols and not classification.has_unattributed_changes:
                # Only new symbols added, or nothing observable changed —
                # cannot break existing tests
                conftest_resolved = True
                continue
            if not classification.modified_symbols:
                # Empty modified_symbols with unattributed changes — module-level
                # edits we could not attribute; fall back to conservative behavior
                matching_deps.append(
                    f"{changed_file.relative_to(repo_root)} (opaque import via {conftest_path.relative_to(repo_root)})"
                )
                return True, matching_deps
            if classification.has_unattributed_changes:
                # Module-level changes with opaque import — conservative fallback
                matching_deps.append(
                    f"{changed_file.relative_to(repo_root)} (opaque import via {conftest_path.relative_to(repo_root)})"
                )
                return True, matching_deps
            for fixture_name, fixture in fixtures_dict.items():
                if (
                    fixture.file_path == conftest_path
                    and fixture_name in used_fixtures
                    and fixture.function_calls & classification.modified_symbols
                ):
                    symbols_str = ", ".join(sorted(fixture.function_calls & classification.modified_symbols))
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (via fixture {fixture_name}: {symbols_str})"
                    )
                    return True, matching_deps
            # No fixture directly calls modified symbols — verify conftest does not
            # execute modified symbols at import time before resolving the direct
            # opaque pathway (still evaluate transitive intermediates on this conftest).
            empty_direct_key: tuple[Path, Path, frozenset[str]] = (conftest_path, changed_file, frozenset())
            cached_empty_direct: tuple[bool, frozenset[str]] | None = None
            if intermediate_narrowing_cache is not None:
                if intermediate_narrowing_lock is not None:
                    with intermediate_narrowing_lock:
                        cached_empty_direct = intermediate_narrowing_cache.get(empty_direct_key)
                else:
                    cached_empty_direct = intermediate_narrowing_cache.get(empty_direct_key)
            if cached_empty_direct is None or not cached_empty_direct[0]:
                conftest_tree = get_conftest_tree()
                if conftest_tree is None:
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} "
                        f"(opaque import via {conftest_path.relative_to(repo_root)})"
                    )
                    return True, matching_deps
                if not conftest_tree.body:
                    if intermediate_narrowing_cache is not None:
                        if intermediate_narrowing_lock is not None:
                            with intermediate_narrowing_lock:
                                intermediate_narrowing_cache[empty_direct_key] = (True, frozenset())
                        else:
                            intermediate_narrowing_cache[empty_direct_key] = (True, frozenset())
                else:
                    conftest_bare_accesses = _extract_intermediate_bare_module_accesses(
                        tree=conftest_tree,
                        changed_file=changed_file,
                        repo_root=repo_root,
                        allow_empty_accesses=True,
                    )
                    if conftest_bare_accesses is None:
                        matching_deps.append(
                            f"{changed_file.relative_to(repo_root)} "
                            f"(opaque import via {conftest_path.relative_to(repo_root)})"
                        )
                        return True, matching_deps
                    conftest_explicit_direct = _collect_explicit_runtime_from_imports(
                        tree=conftest_tree,
                        target_file=changed_file,
                        repo_root=repo_root,
                    )
                    if _dynamic_getattr_overlapping(
                        accessed_symbols=conftest_explicit_direct
                        | frozenset(conftest_symbol_imports.get(conftest_path, {}).get(changed_file, set())),
                        classification=classification,
                    ):
                        matching_deps.append(
                            f"{changed_file.relative_to(repo_root)} "
                            f"(dynamic __getattr__ via {conftest_path.relative_to(repo_root)})"
                        )
                        return True, matching_deps
                    conftest_direct_accessed = conftest_bare_accesses.accessed_attrs | conftest_explicit_direct
                    if not conftest_direct_accessed and intermediate_narrowing_cache is not None:
                        if intermediate_narrowing_lock is not None:
                            with intermediate_narrowing_lock:
                                intermediate_narrowing_cache[empty_direct_key] = (True, frozenset())
                        else:
                            intermediate_narrowing_cache[empty_direct_key] = (True, frozenset())
                    conftest_opaque_overlapping = _overlapping_modified_symbols(
                        accessed_symbols=conftest_direct_accessed,
                        classification=classification,
                    )
                    if conftest_opaque_overlapping:
                        if "__getattr__" in classification.modified_symbols:
                            for fixture_name, fixture in fixtures_dict.items():
                                if (
                                    fixture.file_path == conftest_path
                                    and fixture_name in used_fixtures
                                    and fixture.function_calls & conftest_opaque_overlapping
                                ):
                                    symbols_str = ", ".join(
                                        sorted(fixture.function_calls & conftest_opaque_overlapping)
                                    )
                                    matching_deps.append(
                                        f"{changed_file.relative_to(repo_root)} "
                                        f"(via fixture {fixture_name}: {symbols_str})"
                                    )
                                    return True, matching_deps
                        defined_fixture_funcs = {
                            registered_name: stmt.name
                            for stmt in conftest_tree.body
                            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                            and (registered_name := _registered_fixture_name(node=stmt)[0]) is not None
                        }
                        used_conftest_fixture_funcs = {
                            defined_fixture_funcs.get(fixture_name, fixture_name)
                            for fixture_name, fixture in fixtures_dict.items()
                            if fixture.file_path == conftest_path and fixture_name in used_fixtures
                        }
                        conftest_hook_funcs = _collect_conftest_hook_names(tree=conftest_tree)
                        conftest_import_clean, affected_fixtures = _narrow_intermediate_with_import_safety(
                            intermediate_path=conftest_path,
                            changed_file=changed_file,
                            overlapping=conftest_opaque_overlapping,
                            conftest_imported=used_conftest_fixture_funcs | conftest_hook_funcs,
                            repo_root=repo_root,
                            narrowing_cache=intermediate_narrowing_cache,
                            narrowing_cache_lock=intermediate_narrowing_lock,
                            github_pr_info=github_pr_info,
                            pr_head_ref=pr_head_ref,
                            is_checkout=is_checkout,
                            local_head_ref=local_head_ref,
                            pinned_file_cache=pinned_file_cache,
                            pinned_file_lock=pinned_file_lock,
                        )
                        if not conftest_import_clean or affected_fixtures:
                            if not conftest_import_clean:
                                matching_deps.append(
                                    f"{changed_file.relative_to(repo_root)} "
                                    f"(import-time opaque via {conftest_path.relative_to(repo_root)})"
                                )
                            else:
                                affected_only_fixtures = affected_fixtures - conftest_hook_funcs
                                if affected_only_fixtures:
                                    fixtures_str = ", ".join(sorted(affected_only_fixtures))
                                    matching_deps.append(
                                        f"{changed_file.relative_to(repo_root)} "
                                        f"(via fixture {fixtures_str} in {conftest_path.relative_to(repo_root)})"
                                    )
                                else:
                                    hooks_str = ", ".join(sorted(affected_fixtures))
                                    matching_deps.append(
                                        f"{changed_file.relative_to(repo_root)} "
                                        f"(via hook {hooks_str} in {conftest_path.relative_to(repo_root)})"
                                    )
                            return True, matching_deps
            conftest_resolved = True

        # Check if conftest directly imports specific symbols from the changed file
        conftest_syms = conftest_symbol_imports.get(conftest_path, {})
        if changed_file in conftest_syms:
            conftest_imported = conftest_syms[changed_file]
            if classification is not None and classification.has_runtime_docstring_change:
                matching_deps.append(str(changed_file.relative_to(repo_root)))
                return True, matching_deps

            symbols_to_check = (
                conftest_imported
                if classification is None
                else _overlapping_modified_symbols(
                    accessed_symbols=conftest_imported,
                    classification=classification,
                )
            )
            if classification is not None and _dynamic_getattr_overlapping(
                accessed_symbols=conftest_imported,
                classification=classification,
            ):
                matching_deps.append(
                    f"{changed_file.relative_to(repo_root)} (dynamic __getattr__ via {conftest_path.relative_to(repo_root)})"
                )
                return True, matching_deps
            if symbols_to_check:
                for fixture_name, fixture in fixtures_dict.items():
                    if (
                        fixture.file_path == conftest_path
                        and fixture_name in used_fixtures
                        and fixture.function_calls & symbols_to_check
                    ):
                        symbols_str = ", ".join(sorted(fixture.function_calls & symbols_to_check))
                        matching_deps.append(
                            f"{changed_file.relative_to(repo_root)} (via fixture {fixture_name}: {symbols_str})"
                        )
                        return True, matching_deps
                direct_hook_funcs = get_conftest_hook_funcs()
                if direct_hook_funcs is None or not _is_conftest_symbol_import_time_clean(
                    conftest_path=conftest_path,
                    target_file=changed_file,
                    overlapping=symbols_to_check,
                    repo_root=repo_root,
                    intermediate_narrowing_cache=intermediate_narrowing_cache,
                    intermediate_narrowing_lock=intermediate_narrowing_lock,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    conftest_hook_funcs=direct_hook_funcs,
                ):
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (import-time via {conftest_path.relative_to(repo_root)})"
                    )
                    return True, matching_deps
            conftest_resolved = True

        # Check transitive path: conftest -> intermediate (symbol import) -> changed_file
        for intermediate_path, conftest_imported_from_intermediate in conftest_syms.items():
            if intermediate_path == changed_file:
                continue
            extracted_imports = _extract_file_imports(
                file_path=intermediate_path,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
            )
            if extracted_imports is None:
                matching_deps.append(
                    f"{changed_file.relative_to(repo_root)} (unreadable intermediate "
                    f"{intermediate_path.relative_to(repo_root)} via {conftest_path.relative_to(repo_root)})"
                )
                return True, matching_deps
            intermediate_syms, intermediate_opaque_deps = extracted_imports
            hop2_result = _evaluate_hop2_candidates(
                caller_path=conftest_path,
                caller_imported_syms=conftest_imported_from_intermediate,
                intermediate_path=intermediate_path,
                intermediate_syms=intermediate_syms,
                intermediate_opaque_deps=intermediate_opaque_deps,
                changed_file=changed_file,
                classification=classification,
                repo_root=repo_root,
                intermediate_narrowing_cache=intermediate_narrowing_cache,
                intermediate_narrowing_lock=intermediate_narrowing_lock,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
                bare_module_access_cache=bare_module_access_cache,
                bare_module_access_lock=bare_module_access_lock,
                ancestor_access_cache=ancestor_access_cache,
                ancestor_access_lock=ancestor_access_lock,
                depth3_path_cache=depth3_path_cache,
                depth3_path_lock=depth3_path_lock,
                resolve_safe_depth3_path=True,
            )
            if hop2_result.fail_closed:
                matching_deps.append(
                    hop2_result.fail_reason
                    or f"{changed_file.relative_to(repo_root)} (hop-2 transitive via "
                    f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                )
                return True, matching_deps
            if hop2_result.found_path:
                if hop2_result.affected_caller_symbols:
                    for fixture_name, fixture in fixtures_dict.items():
                        if (
                            fixture.file_path == conftest_path
                            and fixture_name in used_fixtures
                            and fixture.function_calls & hop2_result.affected_caller_symbols
                        ):
                            symbols_str = ", ".join(
                                sorted(fixture.function_calls & hop2_result.affected_caller_symbols)
                            )
                            matching_deps.append(
                                f"{changed_file.relative_to(repo_root)} (via hop-2 "
                                f"{intermediate_path.relative_to(repo_root)} -> fixture {fixture_name}: {symbols_str})"
                            )
                            return True, matching_deps
                    hop2_hook_funcs = get_conftest_hook_funcs()
                    if hop2_hook_funcs is None:
                        matching_deps.append(
                            f"{changed_file.relative_to(repo_root)} (import-time hop-2 via "
                            f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                        )
                        return True, matching_deps
                    conftest_import_clean, affected_hop2_hooks = _narrow_intermediate_with_import_safety(
                        intermediate_path=conftest_path,
                        changed_file=intermediate_path,
                        overlapping=set(hop2_result.affected_caller_symbols),
                        conftest_imported=hop2_hook_funcs,
                        repo_root=repo_root,
                        narrowing_cache=intermediate_narrowing_cache,
                        narrowing_cache_lock=intermediate_narrowing_lock,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                    )
                    if not conftest_import_clean or affected_hop2_hooks:
                        matching_deps.append(
                            f"{changed_file.relative_to(repo_root)} (import-time hop-2 via "
                            f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                        )
                        return True, matching_deps
                conftest_resolved = True

            is_opaque_hop = changed_file in intermediate_opaque_deps
            if not is_opaque_hop and changed_file not in intermediate_syms:
                continue

            # Transitive path found — apply symbol narrowing if diff available
            if classification is not None and classification.has_runtime_docstring_change:
                matching_deps.append(str(changed_file.relative_to(repo_root)))
                return True, matching_deps

            symbols_to_check = conftest_imported_from_intermediate
            resolved_bare_access: _ResolvedIntermediateAccess | None = None
            if (
                is_opaque_hop
                and classification is not None
                and not classification.has_unattributed_changes
                and classification.modified_symbols
            ):
                resolved_bare_access = _resolve_intermediate_accessed_symbols(
                    intermediate_path=intermediate_path,
                    changed_file=changed_file,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    bare_module_access_cache=bare_module_access_cache,
                    bare_module_access_lock=bare_module_access_lock,
                )
                if resolved_bare_access is not None and not (
                    conftest_imported_from_intermediate & resolved_bare_access.alias_root_names
                ):
                    is_opaque_hop = False

            if is_opaque_hop:
                if classification is None or classification.has_unattributed_changes:
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (opaque transitive via "
                        f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                    )
                    return True, matching_deps
                if not classification.modified_symbols:
                    conftest_resolved = True
                    continue
            elif classification is not None:
                if classification.has_unattributed_changes:
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (unattributed transitive via "
                        f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                    )
                    return True, matching_deps
                intermediate_imported = (
                    resolved_bare_access.accessed_symbols
                    if resolved_bare_access is not None
                    else intermediate_syms[changed_file]
                )
                intermediate_explicit_from_symbols = (
                    resolved_bare_access.explicit_from_symbols | frozenset(intermediate_syms.get(changed_file, set()))
                    if resolved_bare_access is not None
                    else frozenset(intermediate_syms[changed_file])
                )
                overlapping = _overlapping_modified_symbols(
                    accessed_symbols=intermediate_imported,
                    classification=classification,
                )
                if _dynamic_getattr_overlapping(
                    accessed_symbols=intermediate_explicit_from_symbols,
                    classification=classification,
                ):
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (dynamic __getattr__ transitive via "
                        f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                    )
                    return True, matching_deps
                if not overlapping:
                    conftest_resolved = True
                    continue
                import_time_clean, symbols_to_check = _narrow_intermediate_with_import_safety(
                    intermediate_path=intermediate_path,
                    changed_file=changed_file,
                    overlapping=overlapping,
                    conftest_imported=conftest_imported_from_intermediate,
                    repo_root=repo_root,
                    narrowing_cache=intermediate_narrowing_cache,
                    narrowing_cache_lock=intermediate_narrowing_lock,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                )
                if not import_time_clean:
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (import-time transitive via "
                        f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                    )
                    return True, matching_deps
                if not symbols_to_check:
                    conftest_resolved = True
                    continue
            else:
                import_time_clean, _ = _narrow_intermediate_with_import_safety(
                    intermediate_path=intermediate_path,
                    changed_file=changed_file,
                    overlapping=intermediate_syms[changed_file],
                    conftest_imported=set(),
                    repo_root=repo_root,
                    narrowing_cache=intermediate_narrowing_cache,
                    narrowing_cache_lock=intermediate_narrowing_lock,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                )
                if not import_time_clean:
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (import-time risk via "
                        f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                    )
                    return True, matching_deps

            # Diff unavailable, opaque hop, or modified symbols overlap — apply fixture narrowing
            for fixture_name, fixture in fixtures_dict.items():
                if (
                    fixture.file_path == conftest_path
                    and fixture_name in used_fixtures
                    and fixture.function_calls & symbols_to_check
                ):
                    symbols_str = ", ".join(sorted(fixture.function_calls & symbols_to_check))
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (via "
                        f"{intermediate_path.relative_to(repo_root)} -> fixture {fixture_name}: {symbols_str})"
                    )
                    return True, matching_deps

            if is_opaque_hop:
                # Opaque intermediate->changed_file hop with modified symbols may execute
                # modified code at import time even when no used fixture calls it.
                matching_deps.append(
                    f"{changed_file.relative_to(repo_root)} (opaque transitive via "
                    f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                )
                return True, matching_deps

            if symbols_to_check:
                hop1_hook_funcs = get_conftest_hook_funcs()
                if hop1_hook_funcs is None or not _is_conftest_symbol_import_time_clean(
                    conftest_path=conftest_path,
                    target_file=intermediate_path,
                    overlapping=symbols_to_check,
                    repo_root=repo_root,
                    intermediate_narrowing_cache=intermediate_narrowing_cache,
                    intermediate_narrowing_lock=intermediate_narrowing_lock,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    conftest_hook_funcs=hop1_hook_funcs,
                ):
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (import-time transitive via "
                        f"{conftest_path.relative_to(repo_root)} -> {intermediate_path.relative_to(repo_root)})"
                    )
                    return True, matching_deps

            conftest_resolved = True

        # Check transitive path: conftest -> opaque_intermediate -> changed_file
        for opaque_intermediate in opaque_set:
            if opaque_intermediate == changed_file:
                continue
            extracted_opaque_imports = _extract_file_imports(
                file_path=opaque_intermediate,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
            )
            if extracted_opaque_imports is None:
                matching_deps.append(
                    f"{changed_file.relative_to(repo_root)} (unreadable intermediate "
                    f"{opaque_intermediate.relative_to(repo_root)} via {conftest_path.relative_to(repo_root)})"
                )
                return True, matching_deps
            opaque_intermediate_syms, opaque_intermediate_opaque_deps = extracted_opaque_imports
            can_narrow_conftest_inter = (
                classification is not None
                and not classification.has_runtime_docstring_change
                and not classification.has_unattributed_changes
                and bool(classification.modified_symbols)
            )
            opaque_hop2_candidates = (set(opaque_intermediate_syms.keys()) | opaque_intermediate_opaque_deps) - {
                changed_file,
                opaque_intermediate,
                conftest_path,
            }
            conftest_resolved_inter: _ResolvedIntermediateAccess | None = None
            conftest_resolved_inter_checked = False
            conftest_hop2_caller_syms: set[str] | None = None
            if can_narrow_conftest_inter and opaque_hop2_candidates:
                conftest_resolved_inter = _resolve_intermediate_accessed_symbols(
                    intermediate_path=conftest_path,
                    changed_file=opaque_intermediate,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    bare_module_access_cache=bare_module_access_cache,
                    bare_module_access_lock=bare_module_access_lock,
                )
                conftest_resolved_inter_checked = True
                if conftest_resolved_inter is not None:
                    conftest_hop2_caller_syms = set(conftest_resolved_inter.accessed_symbols)
                else:
                    # Allow clean zero-access bare imports (e.g. root conftest.py
                    # ``import utilities.infra``) into hop-2 evaluation with
                    # caller_imported_syms=set() without mutating the 1-hop cache.
                    conftest_hop2_tree = _parse_pinned_conftest_module(
                        conftest_path=conftest_path,
                        repo_root=repo_root,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                    )
                    if conftest_hop2_tree is not None:
                        conftest_hop2_bare = _extract_intermediate_bare_module_accesses(
                            tree=conftest_hop2_tree,
                            changed_file=opaque_intermediate,
                            repo_root=repo_root,
                            allow_empty_accesses=True,
                        )
                        if conftest_hop2_bare is not None:
                            conftest_hop2_explicit = _collect_explicit_runtime_from_imports(
                                tree=conftest_hop2_tree,
                                target_file=opaque_intermediate,
                                repo_root=repo_root,
                            )
                            combined_accessed_syms = conftest_hop2_bare.accessed_attrs | conftest_hop2_explicit
                            if not (
                                changed_file not in opaque_set
                                and _has_sibling_ancestor_access(
                                    resolved_access=_ResolvedIntermediateAccess(
                                        accessed_symbols=combined_accessed_syms,
                                        alias_root_names=conftest_hop2_bare.alias_root_names,
                                        sibling_attr_chains=conftest_hop2_bare.sibling_attr_chains,
                                    ),
                                    target_file=changed_file,
                                    repo_root=repo_root,
                                )
                            ):
                                conftest_hop2_caller_syms = set(combined_accessed_syms)
            opaque_hop2_result = _evaluate_hop2_candidates(
                caller_path=conftest_path,
                caller_imported_syms=conftest_hop2_caller_syms,
                intermediate_path=opaque_intermediate,
                intermediate_syms=opaque_intermediate_syms,
                intermediate_opaque_deps=opaque_intermediate_opaque_deps,
                changed_file=changed_file,
                classification=classification,
                repo_root=repo_root,
                intermediate_narrowing_cache=intermediate_narrowing_cache,
                intermediate_narrowing_lock=intermediate_narrowing_lock,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
                bare_module_access_cache=bare_module_access_cache,
                bare_module_access_lock=bare_module_access_lock,
                ancestor_access_cache=ancestor_access_cache,
                ancestor_access_lock=ancestor_access_lock,
                depth3_path_cache=depth3_path_cache,
                depth3_path_lock=depth3_path_lock,
                resolve_safe_depth3_path=True,
            )
            if opaque_hop2_result.fail_closed:
                matching_deps.append(
                    opaque_hop2_result.fail_reason
                    or f"{changed_file.relative_to(repo_root)} (opaque hop-2 transitive via "
                    f"{conftest_path.relative_to(repo_root)} -> {opaque_intermediate.relative_to(repo_root)})"
                )
                return True, matching_deps
            if opaque_hop2_result.found_path:
                if opaque_hop2_result.affected_caller_symbols:
                    uses_conftest_fixture = any(
                        fixture.file_path == conftest_path and fixture_name in used_fixtures
                        for fixture_name, fixture in fixtures_dict.items()
                    )
                    conftest_import_clean = False
                    if not uses_conftest_fixture:
                        opaque_hop2_hook_funcs = get_conftest_hook_funcs()
                        if opaque_hop2_hook_funcs is not None:
                            conftest_import_clean, affected_opaque_hop2_hooks = _narrow_intermediate_with_import_safety(
                                intermediate_path=conftest_path,
                                changed_file=opaque_intermediate,
                                overlapping=set(opaque_hop2_result.affected_caller_symbols),
                                conftest_imported=opaque_hop2_hook_funcs,
                                repo_root=repo_root,
                                narrowing_cache=intermediate_narrowing_cache,
                                narrowing_cache_lock=intermediate_narrowing_lock,
                                github_pr_info=github_pr_info,
                                pr_head_ref=pr_head_ref,
                                is_checkout=is_checkout,
                                local_head_ref=local_head_ref,
                                pinned_file_cache=pinned_file_cache,
                                pinned_file_lock=pinned_file_lock,
                            )
                            if affected_opaque_hop2_hooks:
                                conftest_import_clean = False
                    if uses_conftest_fixture or not conftest_import_clean:
                        matching_deps.append(
                            f"{changed_file.relative_to(repo_root)} (opaque hop-2 transitive via "
                            f"{conftest_path.relative_to(repo_root)} -> {opaque_intermediate.relative_to(repo_root)})"
                        )
                        return True, matching_deps
                conftest_resolved = True

            if changed_file not in opaque_intermediate_syms and changed_file not in opaque_intermediate_opaque_deps:
                continue
            if (
                classification is not None
                and not classification.has_runtime_docstring_change
                and not classification.has_unattributed_changes
                and not classification.modified_symbols
            ):
                conftest_resolved = True
                continue
            # An opaque conftest -> bare-importing intermediate hop can access
            # opaque_intermediate.<alias>.<modified_func>() directly. Only allow
            # narrowing when BOTH hops have proven-clean bare-module attribute
            # accesses, conftest never accesses opaque_intermediate's alias root
            # for changed_file, and conftest never reaches changed_file via a
            # shared ancestor package root.
            if changed_file in opaque_intermediate_opaque_deps:
                if not conftest_resolved_inter_checked and can_narrow_conftest_inter:
                    conftest_resolved_inter = _resolve_intermediate_accessed_symbols(
                        intermediate_path=conftest_path,
                        changed_file=opaque_intermediate,
                        repo_root=repo_root,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                        bare_module_access_cache=bare_module_access_cache,
                        bare_module_access_lock=bare_module_access_lock,
                    )
                conftest_on_inter = conftest_resolved_inter
                inter_on_changed = (
                    _resolve_intermediate_accessed_symbols(
                        intermediate_path=opaque_intermediate,
                        changed_file=changed_file,
                        repo_root=repo_root,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                        bare_module_access_cache=bare_module_access_cache,
                        bare_module_access_lock=bare_module_access_lock,
                    )
                    if conftest_on_inter is not None
                    else None
                )
                if (
                    conftest_on_inter is None
                    or inter_on_changed is None
                    or classification is None
                    or bool(conftest_on_inter.accessed_symbols & inter_on_changed.alias_root_names)
                    or (
                        changed_file not in opaque_set
                        and _has_sibling_ancestor_access(
                            resolved_access=conftest_on_inter,
                            target_file=changed_file,
                            repo_root=repo_root,
                        )
                    )
                ):
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (opaque transitive via "
                        f"{conftest_path.relative_to(repo_root)} -> {opaque_intermediate.relative_to(repo_root)})"
                    )
                    return True, matching_deps
                if _dynamic_getattr_overlapping(
                    accessed_symbols=inter_on_changed.explicit_from_symbols
                    | frozenset(opaque_intermediate_syms.get(changed_file, set())),
                    classification=classification,
                ):
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (dynamic __getattr__ opaque transitive via "
                        f"{conftest_path.relative_to(repo_root)} -> {opaque_intermediate.relative_to(repo_root)})"
                    )
                    return True, matching_deps
                overlapping = _overlapping_modified_symbols(
                    accessed_symbols=inter_on_changed.accessed_symbols,
                    classification=classification,
                )
                if not overlapping:
                    conftest_resolved = True
                    continue
                import_time_clean, affected_in_conftest = _narrow_intermediate_with_import_safety(
                    intermediate_path=opaque_intermediate,
                    changed_file=changed_file,
                    overlapping=overlapping,
                    conftest_imported=set(conftest_on_inter.accessed_symbols),
                    repo_root=repo_root,
                    narrowing_cache=intermediate_narrowing_cache,
                    narrowing_cache_lock=intermediate_narrowing_lock,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                )
                if not import_time_clean:
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (import-time opaque transitive via "
                        f"{conftest_path.relative_to(repo_root)} -> {opaque_intermediate.relative_to(repo_root)})"
                    )
                    return True, matching_deps
                if not affected_in_conftest:
                    conftest_resolved = True
                    continue
                uses_conftest_fixture = any(
                    fixture.file_path == conftest_path and fixture_name in used_fixtures
                    for fixture_name, fixture in fixtures_dict.items()
                )
                conftest_import_clean = False
                if not uses_conftest_fixture:
                    opaque_bare_hook_funcs = get_conftest_hook_funcs()
                    if opaque_bare_hook_funcs is not None:
                        conftest_import_clean, affected_opaque_bare_hooks = _narrow_intermediate_with_import_safety(
                            intermediate_path=conftest_path,
                            changed_file=opaque_intermediate,
                            overlapping=affected_in_conftest,
                            conftest_imported=opaque_bare_hook_funcs,
                            repo_root=repo_root,
                            narrowing_cache=intermediate_narrowing_cache,
                            narrowing_cache_lock=intermediate_narrowing_lock,
                            github_pr_info=github_pr_info,
                            pr_head_ref=pr_head_ref,
                            is_checkout=is_checkout,
                            local_head_ref=local_head_ref,
                            pinned_file_cache=pinned_file_cache,
                            pinned_file_lock=pinned_file_lock,
                        )
                        if affected_opaque_bare_hooks:
                            conftest_import_clean = False
                if uses_conftest_fixture or not conftest_import_clean:
                    matching_deps.append(
                        f"{changed_file.relative_to(repo_root)} (opaque transitive via "
                        f"{conftest_path.relative_to(repo_root)} -> {opaque_intermediate.relative_to(repo_root)})"
                    )
                    return True, matching_deps
                conftest_resolved = True
                continue
            if classification is not None and _dynamic_getattr_overlapping(
                accessed_symbols=opaque_intermediate_syms[changed_file],
                classification=classification,
            ):
                matching_deps.append(
                    f"{changed_file.relative_to(repo_root)} (dynamic __getattr__ opaque transitive via "
                    f"{conftest_path.relative_to(repo_root)} -> {opaque_intermediate.relative_to(repo_root)})"
                )
                return True, matching_deps
            if (
                classification is not None
                and not classification.has_runtime_docstring_change
                and not classification.has_unattributed_changes
                and not _overlapping_modified_symbols(
                    accessed_symbols=opaque_intermediate_syms[changed_file],
                    classification=classification,
                )
            ):
                conftest_resolved = True
                continue
            uses_conftest_fixture = any(
                fixture.file_path == conftest_path and fixture_name in used_fixtures
                for fixture_name, fixture in fixtures_dict.items()
            )
            has_import_time_risk = False
            if (
                not uses_conftest_fixture
                and classification is not None
                and not classification.has_runtime_docstring_change
                and not classification.has_unattributed_changes
            ):
                overlapping = _overlapping_modified_symbols(
                    accessed_symbols=opaque_intermediate_syms[changed_file],
                    classification=classification,
                )
                empty_conftest_key: tuple[Path, Path, frozenset[str]] = (
                    conftest_path,
                    opaque_intermediate,
                    frozenset(),
                )
                cached_empty_conftest: tuple[bool, frozenset[str]] | None = None
                if intermediate_narrowing_cache is not None:
                    if intermediate_narrowing_lock is not None:
                        with intermediate_narrowing_lock:
                            cached_empty_conftest = intermediate_narrowing_cache.get(empty_conftest_key)
                    else:
                        cached_empty_conftest = intermediate_narrowing_cache.get(empty_conftest_key)

                if cached_empty_conftest is not None and cached_empty_conftest[0]:
                    import_time_clean, _ = _narrow_intermediate_with_import_safety(
                        intermediate_path=opaque_intermediate,
                        changed_file=changed_file,
                        overlapping=overlapping,
                        conftest_imported=set(),
                        repo_root=repo_root,
                        narrowing_cache=intermediate_narrowing_cache,
                        narrowing_cache_lock=intermediate_narrowing_lock,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                    )
                    has_import_time_risk = not import_time_clean
                else:
                    conftest_tree = _parse_pinned_conftest_module(
                        conftest_path=conftest_path,
                        repo_root=repo_root,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                    )
                    if conftest_tree is None:
                        has_import_time_risk = True
                    elif not conftest_tree.body:
                        if intermediate_narrowing_cache is not None:
                            if intermediate_narrowing_lock is not None:
                                with intermediate_narrowing_lock:
                                    intermediate_narrowing_cache[empty_conftest_key] = (True, frozenset())
                            else:
                                intermediate_narrowing_cache[empty_conftest_key] = (True, frozenset())
                        import_time_clean, _ = _narrow_intermediate_with_import_safety(
                            intermediate_path=opaque_intermediate,
                            changed_file=changed_file,
                            overlapping=overlapping,
                            conftest_imported=set(),
                            repo_root=repo_root,
                            narrowing_cache=intermediate_narrowing_cache,
                            narrowing_cache_lock=intermediate_narrowing_lock,
                            github_pr_info=github_pr_info,
                            pr_head_ref=pr_head_ref,
                            is_checkout=is_checkout,
                            local_head_ref=local_head_ref,
                            pinned_file_cache=pinned_file_cache,
                            pinned_file_lock=pinned_file_lock,
                        )
                        has_import_time_risk = not import_time_clean
                    else:
                        conftest_bare_on_inter = _extract_intermediate_bare_module_accesses(
                            tree=conftest_tree,
                            changed_file=opaque_intermediate,
                            repo_root=repo_root,
                            allow_empty_accesses=True,
                        )
                        if conftest_bare_on_inter is None:
                            has_import_time_risk = True
                        else:
                            conftest_explicit_on_inter = _collect_explicit_runtime_from_imports(
                                tree=conftest_tree,
                                target_file=opaque_intermediate,
                                repo_root=repo_root,
                            )
                            conftest_accessed_on_inter = (
                                conftest_bare_on_inter.accessed_attrs | conftest_explicit_on_inter
                            )
                            if changed_file not in opaque_set and _has_sibling_ancestor_access(
                                resolved_access=_ResolvedIntermediateAccess(
                                    accessed_symbols=conftest_accessed_on_inter,
                                    alias_root_names=conftest_bare_on_inter.alias_root_names,
                                    sibling_attr_chains=conftest_bare_on_inter.sibling_attr_chains,
                                ),
                                target_file=changed_file,
                                repo_root=repo_root,
                            ):
                                has_import_time_risk = True
                            else:
                                if (
                                    not conftest_accessed_on_inter
                                    and not conftest_bare_on_inter.sibling_attr_chains
                                    and intermediate_narrowing_cache is not None
                                ):
                                    if intermediate_narrowing_lock is not None:
                                        with intermediate_narrowing_lock:
                                            intermediate_narrowing_cache[empty_conftest_key] = (True, frozenset())
                                    else:
                                        intermediate_narrowing_cache[empty_conftest_key] = (True, frozenset())
                                import_time_clean, affected_in_conftest = _narrow_intermediate_with_import_safety(
                                    intermediate_path=opaque_intermediate,
                                    changed_file=changed_file,
                                    overlapping=overlapping,
                                    conftest_imported=set(conftest_accessed_on_inter),
                                    repo_root=repo_root,
                                    narrowing_cache=intermediate_narrowing_cache,
                                    narrowing_cache_lock=intermediate_narrowing_lock,
                                    github_pr_info=github_pr_info,
                                    pr_head_ref=pr_head_ref,
                                    is_checkout=is_checkout,
                                    local_head_ref=local_head_ref,
                                    pinned_file_cache=pinned_file_cache,
                                    pinned_file_lock=pinned_file_lock,
                                )
                                if not import_time_clean:
                                    has_import_time_risk = True
                                elif affected_in_conftest:
                                    opaque_sym_hook_funcs = _collect_conftest_hook_names(tree=conftest_tree)
                                    conftest_import_clean, affected_opaque_sym_hooks = (
                                        _narrow_intermediate_with_import_safety(
                                            intermediate_path=conftest_path,
                                            changed_file=opaque_intermediate,
                                            overlapping=affected_in_conftest,
                                            conftest_imported=opaque_sym_hook_funcs,
                                            repo_root=repo_root,
                                            narrowing_cache=intermediate_narrowing_cache,
                                            narrowing_cache_lock=intermediate_narrowing_lock,
                                            github_pr_info=github_pr_info,
                                            pr_head_ref=pr_head_ref,
                                            is_checkout=is_checkout,
                                            local_head_ref=local_head_ref,
                                            pinned_file_cache=pinned_file_cache,
                                            pinned_file_lock=pinned_file_lock,
                                        )
                                    )
                                    has_import_time_risk = not conftest_import_clean or bool(affected_opaque_sym_hooks)
            if (
                uses_conftest_fixture
                or has_import_time_risk
                or classification is None
                or classification.has_runtime_docstring_change
                or classification.has_unattributed_changes
            ):
                matching_deps.append(
                    f"{changed_file.relative_to(repo_root)} (opaque transitive via "
                    f"{conftest_path.relative_to(repo_root)} -> {opaque_intermediate.relative_to(repo_root)})"
                )
                return True, matching_deps
            conftest_resolved = True

    if not conftest_resolved:
        if not fallback_if_unresolved:
            return False, []
        # No conftest pathway found — file-level fallback (conservative)
        matching_deps.append(str(changed_file.relative_to(repo_root)))
        return True, matching_deps

    return bool(matching_deps), matching_deps


def _is_file_reachable_via_imports(
    start_paths: set[Path],
    target_file: Path,
    max_depth: int | None,
    repo_root: Path,
    initial_visited: set[Path] | None = None,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
) -> bool:
    """Return whether ``target_file`` is reachable from ``start_paths`` via imports.

    Walks up to ``max_depth`` import expansion levels when ``max_depth`` is an
    integer, or performs cycle-safe unbounded traversal when ``max_depth`` is
    ``None``.  Fails closed (returns ``True``) if any visited Python module
    cannot be read or parsed via ``_extract_file_imports``.

    Args:
        start_paths: Initial modules whose imports are searched.
        target_file: Target file path to search for.
        max_depth: Maximum number of import expansion levels to walk, or
            ``None`` for cycle-safe unbounded traversal.
        repo_root: Repository root path for module resolution.
        initial_visited: Optional paths already visited (excluded from expansion).
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        file_imports_cache: Optional per-run cache for extracted file imports.
        file_imports_lock: Optional lock synchronizing ``file_imports_cache``.

    Returns:
        ``True`` if ``target_file`` is reached or any visited module fails to
        read/parse; ``False`` otherwise.
    """
    visited: set[Path] = set(initial_visited) if initial_visited is not None else set()
    frontier = list(start_paths)
    current_depth = 0
    while frontier and (max_depth is None or current_depth < max_depth):
        next_frontier: list[Path] = []
        for module_path in frontier:
            if module_path in visited or module_path.suffix != ".py":
                continue
            visited.add(module_path)
            extracted = _extract_file_imports(
                file_path=module_path,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
            )
            if extracted is None:
                return True
            module_syms, module_opaque = extracted
            direct_deps = set(module_syms.keys()) | module_opaque
            if target_file in direct_deps:
                return True
            for next_dep in direct_deps:
                if next_dep not in visited:
                    next_frontier.append(next_dep)
        frontier = next_frontier
        current_depth += 1
    return False


def _has_unsafe_transitive_ancestor_access(
    seed_paths: list[Path],
    caller_path: Path,
    changed_file: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
    ancestor_access_cache: dict[tuple[Path, Path, str], bool] | None = None,
    ancestor_access_lock: threading.Lock | None = None,
) -> tuple[bool, list[str]]:
    """Run bounded hop 1-3 BFS checking intermediates for unsafe ancestor access to ``changed_file``.

    Args:
        seed_paths: Direct ``.py`` import paths of ``caller_path`` to inspect at hop 1.
        caller_path: Calling module path excluded from BFS expansion.
        changed_file: Target changed module path.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        file_imports_cache: Optional per-run cache for extracted file imports.
        file_imports_lock: Optional lock synchronizing ``file_imports_cache``.
        ancestor_access_cache: Optional per-run cache mapping
            ``(caller_path, changed_file, ref_key)`` to the unsafe-ancestor result.
        ancestor_access_lock: Optional lock synchronizing ``ancestor_access_cache``.

    Returns:
        Tuple ``(is_unsafe, matching_deps)`` where ``is_unsafe`` is ``True`` if any
        hop 1-3 intermediate is unreadable/unparsable or has unsafe ancestor package
        access to ``changed_file``.
    """
    formatted_changed = _format_repo_relative_path(file_path=changed_file, repo_root=repo_root)
    visited: set[Path] = {caller_path, changed_file, *seed_paths}
    frontier: list[Path] = list(seed_paths)
    for depth in range(MAX_TRANSITIVE_IMPORT_DEPTH + 1):
        if not frontier:
            break
        next_frontier: list[Path] = []
        for module_path in frontier:
            extracted_module = _extract_file_imports(
                file_path=module_path,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
            )
            if extracted_module is None:
                formatted_module = _format_repo_relative_path(
                    file_path=module_path,
                    repo_root=repo_root,
                )
                return True, [f"{formatted_changed} (unreadable intermediate {formatted_module})"]
            module_syms, module_opaque = extracted_module
            if _caller_has_unsafe_ancestor_access(
                caller_path=module_path,
                caller_opaque_deps=module_opaque,
                changed_file=changed_file,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                ancestor_access_cache=ancestor_access_cache,
                ancestor_access_lock=ancestor_access_lock,
                skip_when_direct_opaque=False,
            ):
                formatted_module = _format_repo_relative_path(
                    file_path=module_path,
                    repo_root=repo_root,
                )
                return True, [f"{formatted_changed} (ancestor package access via {formatted_module})"]
            if depth < MAX_TRANSITIVE_IMPORT_DEPTH:
                for next_dep in sorted(set(module_syms.keys()) | module_opaque):
                    if next_dep not in visited and next_dep.suffix == ".py":
                        visited.add(next_dep)
                        next_frontier.append(next_dep)
        frontier = next_frontier
    return False, []


def _compute_reachable_import_closure(
    seed_path: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
) -> frozenset[Path] | None:
    """Compute the full transitive Python import closure starting from ``seed_path``.

    Walks all reachable ``.py`` modules once via cycle-safe BFS using
    ``_extract_file_imports``.  Returns ``None`` (fail-closed) if any visited
    Python module cannot be read or parsed.

    Args:
        seed_path: Initial Python module path to expand.
        repo_root: Repository root path for module resolution.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        file_imports_cache: Optional per-run cache for extracted file imports.
        file_imports_lock: Optional lock synchronizing ``file_imports_cache``.

    Returns:
        Frozenset of all module paths transitively imported by ``seed_path``,
        or ``None`` if any visited module fails to read or parse.
    """
    visited: set[Path] = set()
    reachable: set[Path] = set()
    frontier: deque[Path] = deque([seed_path])
    while frontier:
        module_path = frontier.popleft()
        if module_path in visited or module_path.suffix != ".py":
            continue
        visited.add(module_path)
        extracted = _extract_file_imports(
            file_path=module_path,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
        )
        if extracted is None:
            return None
        module_syms, module_opaque = extracted
        direct_deps = set(module_syms.keys()) | module_opaque
        reachable.update(direct_deps)
        for next_dep in direct_deps:
            if next_dep not in visited and next_dep.suffix == ".py":
                frontier.append(next_dep)
    return frozenset(reachable)


def _is_target_reachable_from_seeds(
    seed_paths: set[Path],
    target_file: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
    depth3_path_cache: dict[tuple[Any, ...], bool | frozenset[Path] | None] | None = None,
    depth3_path_lock: threading.Lock | None = None,
) -> bool:
    """Return whether ``target_file`` is transitively reachable from any module in ``seed_paths``.

    Memoizes each seed module's full reachable import closure in
    ``depth3_path_cache`` keyed by ``("deep_closure", repo_root, seed_path, ref_key)``
    (protected by ``depth3_path_lock`` when provided) so each unique seed runs
    BFS once and subsequent queries across all targets and tests run in O(1).

    Args:
        seed_paths: Initial Python module paths to search from.
        target_file: Target changed Python module path.
        repo_root: Repository root path for module resolution.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        file_imports_cache: Optional per-run cache for extracted file imports.
        file_imports_lock: Optional lock synchronizing ``file_imports_cache``.
        depth3_path_cache: Optional per-run cache shared across worker threads.
        depth3_path_lock: Optional lock synchronizing ``depth3_path_cache``.

    Returns:
        ``True`` if ``target_file`` is reachable via imports from at least one
        module in ``seed_paths`` (or if a visited module fails to read/parse in
        a pinned revision); ``False`` otherwise.
    """
    if not seed_paths or target_file.suffix != ".py":
        return False
    ref_key = _pinned_read_cache_key(
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
    )
    is_unpinned_disk_mode = github_pr_info is None and local_head_ref is None
    for seed_path in sorted(seed_paths):
        if seed_path == target_file:
            return True
        if seed_path.suffix != ".py":
            continue
        if is_unpinned_disk_mode and not seed_path.is_file():
            continue
        cache_key: tuple[Any, ...] | None = (
            ("deep_closure", repo_root, seed_path, ref_key)
            if depth3_path_cache is not None and ref_key is not None
            else None
        )
        if cache_key is not None and depth3_path_cache is not None:
            cache_hit = False
            cached_closure: bool | frozenset[Path] | None = None
            if depth3_path_lock is not None:
                with depth3_path_lock:
                    if cache_key in depth3_path_cache:
                        cache_hit = True
                        cached_closure = depth3_path_cache[cache_key]
            elif cache_key in depth3_path_cache:
                cache_hit = True
                cached_closure = depth3_path_cache[cache_key]
            if cache_hit:
                if cached_closure is None:
                    return True
                if isinstance(cached_closure, frozenset) and target_file in cached_closure:
                    return True
                continue
            closure = _compute_reachable_import_closure(
                seed_path=seed_path,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
            )
            if depth3_path_lock is not None:
                with depth3_path_lock:
                    depth3_path_cache[cache_key] = closure
            else:
                depth3_path_cache[cache_key] = closure
            if closure is None or target_file in closure:
                return True
            continue
        if _is_file_reachable_via_imports(
            start_paths={seed_path},
            target_file=target_file,
            max_depth=None,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
        ):
            return True
    return False


def _has_deep_additive_risk_from_seeds(
    seed_paths: set[Path],
    changed_file: Path,
    new_symbols: set[str],
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
    depth3_path_cache: dict[tuple[Any, ...], bool | frozenset[Path] | None] | None = None,
    depth3_path_lock: threading.Lock | None = None,
) -> bool:
    """Return whether any module reachable from ``seed_paths`` has additive risk on ``changed_file``.

    Reuses cached per-seed reachable import closures in ``depth3_path_cache``
    and cached file imports in ``file_imports_cache`` to check whether any
    reachable module star-imports ``changed_file`` (``from <changed_file>
    import *``) or, when ``changed_file`` is a package ``__init__.py``, imports
    a submodule matching ``new_symbols`` from that package.  Memoizes per-seed
    and per-module boolean results in ``depth3_path_cache`` and fails closed
    (returns ``True``) when a reachable module cannot be read or parsed.

    Args:
        seed_paths: Initial Python module paths to inspect.
        changed_file: Target changed Python module path.
        new_symbols: Newly added top-level symbol names in ``changed_file``.
        repo_root: Repository root path for module resolution.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        file_imports_cache: Optional per-run cache for extracted file imports.
        file_imports_lock: Optional lock synchronizing ``file_imports_cache``.
        depth3_path_cache: Optional per-run cache storing both hop-2 depth >= 3
            safety (and deep additive-risk) booleans and per-seed reachable
            import closures (``frozenset[Path] | None``, where ``None`` marks
            fail-closed closures).
        depth3_path_lock: Optional lock synchronizing ``depth3_path_cache``.

    Returns:
        ``True`` if any reachable module star-imports ``changed_file``, imports
        a package submodule shadowed by ``new_symbols``, or fails to read/parse;
        ``False`` otherwise.
    """
    if not seed_paths or not new_symbols or changed_file.suffix != ".py":
        return False
    ref_key = _pinned_read_cache_key(
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
    )
    if ref_key is None:
        return True

    is_package_init = changed_file.name == "__init__.py"
    submod_key: frozenset[str] = frozenset(new_symbols) if is_package_init else frozenset()
    is_unpinned_disk_mode = github_pr_info is None and local_head_ref is None

    def cache_get(key: tuple[Any, ...]) -> tuple[bool, bool | frozenset[Path] | None]:
        if depth3_path_cache is None:
            return False, None
        if depth3_path_lock is not None:
            with depth3_path_lock:
                if key in depth3_path_cache:
                    return True, depth3_path_cache[key]
            return False, None
        if key in depth3_path_cache:
            return True, depth3_path_cache[key]
        return False, None

    def cache_set(key: tuple[Any, ...], value: bool | frozenset[Path] | None) -> None:
        if depth3_path_cache is None:
            return
        if depth3_path_lock is not None:
            with depth3_path_lock:
                depth3_path_cache[key] = value
        else:
            depth3_path_cache[key] = value

    for seed_path in sorted(seed_paths):
        if seed_path == changed_file or seed_path.suffix != ".py":
            continue
        if is_unpinned_disk_mode and not seed_path.is_file():
            continue

        risk_cache_key = ("deep_additive_risk", repo_root, seed_path, changed_file, submod_key, ref_key)
        hit, cached_risk = cache_get(key=risk_cache_key)
        if hit and isinstance(cached_risk, bool):
            if cached_risk:
                return True
            continue

        closure_cache_key = ("deep_closure", repo_root, seed_path, ref_key)
        closure_hit, cached_closure = cache_get(key=closure_cache_key)
        if closure_hit:
            closure = cached_closure if isinstance(cached_closure, frozenset) else None
        else:
            closure = _compute_reachable_import_closure(
                seed_path=seed_path,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
            )
            cache_set(key=closure_cache_key, value=closure)

        if closure is None:
            cache_set(key=risk_cache_key, value=True)
            return True
        if changed_file not in closure:
            cache_set(key=risk_cache_key, value=False)
            continue

        seed_has_risk = False
        for mod_path in sorted(({seed_path} | closure) - {changed_file}):
            if mod_path.suffix != ".py":
                continue
            extracted = _extract_file_imports(
                file_path=mod_path,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
            )
            if extracted is None:
                seed_has_risk = True
                break
            _, mod_opaque = extracted
            if changed_file not in mod_opaque:
                continue

            mod_risk_key = ("mod_additive_risk", repo_root, mod_path, changed_file, submod_key, ref_key)
            mod_hit, cached_mod_risk = cache_get(key=mod_risk_key)
            if mod_hit and isinstance(cached_mod_risk, bool):
                mod_has_risk = cached_mod_risk
            else:
                source = _read_intermediate_source(
                    file_path=mod_path,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                )
                if source is None:
                    mod_has_risk = True
                else:
                    try:
                        tree = ast.parse(source=source, filename=str(mod_path))
                    except SyntaxError as exc:
                        logger.info(
                            msg="Error parsing file for deep additive-risk check",
                            extra={"file": str(mod_path), "error": str(exc)},
                        )
                        mod_has_risk = True
                    else:
                        visitor = ImportVisitor()
                        visitor.visit(node=tree)
                        mod_star_imports, mod_pkg_submodules = _resolve_visitor_opaque_import_details(
                            visitor=visitor,
                            repo_root=repo_root,
                        )
                        mod_has_risk = changed_file in mod_star_imports or (
                            is_package_init and bool(new_symbols & mod_pkg_submodules.get(changed_file, set()))
                        )
                cache_set(key=mod_risk_key, value=mod_has_risk)

            if mod_has_risk:
                seed_has_risk = True
                break

        cache_set(key=risk_cache_key, value=seed_has_risk)
        if seed_has_risk:
            return True

    return False


def _check_test_transitive_pathway(
    changed_file: Path,
    marked_test: MarkedTest,
    classification: SymbolClassification,
    repo_root: Path,
    intermediate_narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] | None = None,
    intermediate_narrowing_lock: threading.Lock | None = None,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
    bare_module_access_cache: dict[tuple[Path, Path, str], _ResolvedIntermediateAccess | None] | None = None,
    bare_module_access_lock: threading.Lock | None = None,
    ancestor_access_cache: dict[tuple[Path, Path, str], bool] | None = None,
    ancestor_access_lock: threading.Lock | None = None,
    depth3_path_cache: dict[tuple[Any, ...], bool | frozenset[Path] | None] | None = None,
    depth3_path_lock: threading.Lock | None = None,
    require_shallow_path: bool = True,
) -> tuple[bool, list[str]]:
    """Narrow a test's transitive Python-import dependency on ``changed_file`` across up to 2 hops.

    Traces every direct dependency of ``marked_test.file_path`` to determine
    whether ``changed_file`` is reached solely via clean 1-hop or bounded 2-hop
    symbol-imported intermediates (whose import of the next module is either an
    explicit ``from ... import`` or a clean bare-module import with direct
    non-dunder attribute reads only and no bare-alias re-export).  Fails closed
    whenever ``changed_file`` is reachable through:
    - an unnarrowable direct opaque import of ``marked_test.file_path``
      (including any direct ancestor-package import or unsafe sibling-ancestor
      access across all direct opaque imports of ``marked_test.file_path``, or
      any direct opaque import reaching ``changed_file`` that does not resolve
      to clean bare-module ``<alias>.<attr>`` reads),
    - a transitive path deeper than ``MAX_TRANSITIVE_IMPORT_DEPTH``,
    - a re-exported bare-module alias imported by the caller,
    - an opaque/dynamic/escaped bare import or star/``__init__.py`` hop,
    - an unreadable/unparsable module, or
    - an unresolvable transitive pathway where no direct or hop-2 intermediate
      accounts for ``changed_file``.

    Args:
        changed_file: The changed dependency file.
        marked_test: The test being checked for impact.
        classification: Non-``None`` symbol classification for ``changed_file``
            with ``has_unattributed_changes=False`` and
            ``has_runtime_docstring_change=False``.
        repo_root: Repository root path.
        intermediate_narrowing_cache: Optional per-run cache for intermediate
            narrowing results.
        intermediate_narrowing_lock: Optional lock synchronizing
            ``intermediate_narrowing_cache``.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        file_imports_cache: Optional per-run cache for extracted file imports.
        file_imports_lock: Optional lock synchronizing ``file_imports_cache``.
        bare_module_access_cache: Optional per-run cache for resolved bare-module
            accesses.
        bare_module_access_lock: Optional lock synchronizing
            ``bare_module_access_cache``.
        ancestor_access_cache: Optional per-run cache mapping
            ``(caller_path, changed_file, ref_key)`` to the unsafe-ancestor result.
        ancestor_access_lock: Optional lock synchronizing ``ancestor_access_cache``.
        depth3_path_cache: Optional per-run cache storing both hop-2 depth >= 3
            safety (and deep additive-risk) booleans and per-seed reachable
            import closures (``frozenset[Path] | None``, where ``None`` marks
            fail-closed closures) across callers sharing the same pinned
            revision and inputs.
        depth3_path_lock: Optional lock synchronizing ``depth3_path_cache``.
        require_shallow_path: When ``True`` (default), fail closed if no direct
            or hop-2 intermediate accounts for ``changed_file``.  Set to
            ``False`` when entered solely via depth >= 3 reachability so safe
            deep routes are not spuriously flagged.

    Returns:
        Tuple ``(is_affected, matching_deps)`` for the test's own transitive
        Python-import pathway.
    """
    formatted_changed = _format_repo_relative_path(file_path=changed_file, repo_root=repo_root)
    is_clean_additive_change = (
        not classification.has_runtime_docstring_change
        and not classification.has_unattributed_changes
        and not classification.modified_symbols
    )

    if _caller_has_unsafe_ancestor_access(
        caller_path=marked_test.file_path,
        caller_opaque_deps=marked_test.direct_opaque_imports,
        changed_file=changed_file,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        pinned_file_cache=pinned_file_cache,
        pinned_file_lock=pinned_file_lock,
        ancestor_access_cache=ancestor_access_cache,
        ancestor_access_lock=ancestor_access_lock,
        caller_star_deps=marked_test.direct_star_imports or None,
        caller_has_relative_imports=marked_test.has_relative_imports,
    ):
        return True, [formatted_changed]

    # Any direct opaque import of the test file that reaches changed_file fails
    # closed unless the test file accesses that direct dependency purely through
    # clean bare-module <alias>.<attr> reads (e.g. `from utilities import console`)
    # without accessing changed_file via a shared ancestor package root.
    intermediates_to_check: list[tuple[Path, set[str]]] = [
        (dep_path, syms)
        for dep_path, syms in marked_test.symbol_imports.items()
        if dep_path != changed_file and dep_path != marked_test.file_path
    ]
    opaque_direct_candidates = {
        dep_path
        for dep_path in marked_test.direct_opaque_imports
        if dep_path != changed_file and dep_path != marked_test.file_path
    }
    for opaque_dep in sorted(opaque_direct_candidates):
        if not _is_file_reachable_via_imports(
            start_paths={opaque_dep},
            target_file=changed_file,
            max_depth=None,
            repo_root=repo_root,
            initial_visited={marked_test.file_path},
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
        ):
            if not is_clean_additive_change and opaque_dep.suffix == ".py":
                opaque_unsafe, opaque_deps = _has_unsafe_transitive_ancestor_access(
                    seed_paths=[opaque_dep],
                    caller_path=marked_test.file_path,
                    changed_file=changed_file,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    file_imports_cache=file_imports_cache,
                    file_imports_lock=file_imports_lock,
                    ancestor_access_cache=ancestor_access_cache,
                    ancestor_access_lock=ancestor_access_lock,
                )
                if opaque_unsafe:
                    return True, opaque_deps
            continue
        resolved_direct_opaque = _resolve_intermediate_accessed_symbols(
            intermediate_path=marked_test.file_path,
            changed_file=opaque_dep,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            bare_module_access_cache=bare_module_access_cache,
            bare_module_access_lock=bare_module_access_lock,
        )
        if resolved_direct_opaque is None or (
            changed_file not in marked_test.direct_opaque_imports
            and _has_sibling_ancestor_access(
                resolved_access=resolved_direct_opaque,
                target_file=changed_file,
                repo_root=repo_root,
            )
        ):
            return True, [formatted_changed]
        intermediates_to_check.append((opaque_dep, set(resolved_direct_opaque.accessed_symbols)))

    found_resolved_path = False
    for intermediate_path, test_imported_syms in intermediates_to_check:
        extracted_imports = _extract_file_imports(
            file_path=intermediate_path,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
        )
        if extracted_imports is None:
            return True, [f"{formatted_changed} (unreadable intermediate {intermediate_path.relative_to(repo_root)})"]
        intermediate_syms, intermediate_opaque_deps = extracted_imports

        hop2_result = _evaluate_hop2_candidates(
            caller_path=marked_test.file_path,
            caller_imported_syms=test_imported_syms,
            intermediate_path=intermediate_path,
            intermediate_syms=intermediate_syms,
            intermediate_opaque_deps=intermediate_opaque_deps,
            changed_file=changed_file,
            classification=classification,
            repo_root=repo_root,
            intermediate_narrowing_cache=intermediate_narrowing_cache,
            intermediate_narrowing_lock=intermediate_narrowing_lock,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
            bare_module_access_cache=bare_module_access_cache,
            bare_module_access_lock=bare_module_access_lock,
            ancestor_access_cache=ancestor_access_cache,
            ancestor_access_lock=ancestor_access_lock,
            depth3_path_cache=depth3_path_cache,
            depth3_path_lock=depth3_path_lock,
        )
        if hop2_result.fail_closed:
            return True, [hop2_result.fail_reason or formatted_changed]
        if hop2_result.found_path:
            found_resolved_path = True
        if hop2_result.affected_caller_symbols:
            symbols_str = ", ".join(sorted(hop2_result.affected_caller_symbols))
            return True, [f"{formatted_changed} (via hop-2 {intermediate_path.relative_to(repo_root)}: {symbols_str})"]

        is_opaque_hop = changed_file in intermediate_opaque_deps
        if not is_opaque_hop and changed_file not in intermediate_syms:
            continue

        found_resolved_path = True
        if is_opaque_hop:
            resolved_bare_access = _resolve_intermediate_accessed_symbols(
                intermediate_path=intermediate_path,
                changed_file=changed_file,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                bare_module_access_cache=bare_module_access_cache,
                bare_module_access_lock=bare_module_access_lock,
            )
            if resolved_bare_access is None:
                return True, [f"{formatted_changed} (opaque transitive via {intermediate_path.relative_to(repo_root)})"]
            if test_imported_syms & resolved_bare_access.alias_root_names:
                return True, [
                    f"{formatted_changed} (re-exported bare alias via {intermediate_path.relative_to(repo_root)})"
                ]
            intermediate_imported: set[str] | frozenset[str] = resolved_bare_access.accessed_symbols
            intermediate_explicit_from_symbols: frozenset[str] = resolved_bare_access.explicit_from_symbols | frozenset(
                intermediate_syms.get(changed_file, set())
            )
        else:
            intermediate_imported = intermediate_syms[changed_file]
            intermediate_explicit_from_symbols = frozenset(intermediate_syms[changed_file])

        overlapping = _overlapping_modified_symbols(
            accessed_symbols=intermediate_imported,
            classification=classification,
        )
        if _dynamic_getattr_overlapping(
            accessed_symbols=intermediate_explicit_from_symbols,
            classification=classification,
        ):
            return True, [
                f"{formatted_changed} (dynamic __getattr__ transitive via {intermediate_path.relative_to(repo_root)})"
            ]
        if not overlapping:
            continue

        import_time_clean, affected_symbols = _narrow_intermediate_with_import_safety(
            intermediate_path=intermediate_path,
            changed_file=changed_file,
            overlapping=overlapping,
            conftest_imported=test_imported_syms,
            repo_root=repo_root,
            narrowing_cache=intermediate_narrowing_cache,
            narrowing_cache_lock=intermediate_narrowing_lock,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
        )
        if not import_time_clean:
            return True, [
                f"{formatted_changed} (import-time transitive via {intermediate_path.relative_to(repo_root)})"
            ]
        if affected_symbols:
            symbols_str = ", ".join(sorted(affected_symbols))
            return True, [f"{formatted_changed} (via {intermediate_path.relative_to(repo_root)}: {symbols_str})"]

    if not found_resolved_path and require_shallow_path:
        # No direct or hop-2 intermediate accounted for changed_file — fail closed.
        return True, [formatted_changed]

    return False, []


def _check_transitive_and_conftest_fallback(
    changed_file: Path,
    marked_test: MarkedTest,
    classification: SymbolClassification,
    conftest_symbol_imports: dict[Path, dict[Path, set[str]]],
    conftest_opaque_deps: dict[Path, set[Path]],
    modified_symbols_cache: dict[Path, SymbolClassification | None],
    fixtures_dict: dict[str, Fixture],
    repo_root: Path,
    intermediate_narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] | None = None,
    intermediate_narrowing_lock: threading.Lock | None = None,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
    bare_module_access_cache: dict[tuple[Path, Path, str], _ResolvedIntermediateAccess | None] | None = None,
    bare_module_access_lock: threading.Lock | None = None,
    ancestor_access_cache: dict[tuple[Path, Path, str], bool] | None = None,
    ancestor_access_lock: threading.Lock | None = None,
    conftest_has_relative_imports: dict[Path, bool | None] | None = None,
    depth3_path_cache: dict[tuple[Any, ...], bool | frozenset[Path] | None] | None = None,
    depth3_path_lock: threading.Lock | None = None,
    deep_test_reachable: bool | None = None,
    deep_conftest_reachable: bool | None = None,
) -> tuple[bool, list[str]]:
    """Run test-file transitive narrowing followed by conftest/plugin fallback when applicable.

    First narrows the test file's own transitive Python-import pathway (when
    ``changed_file`` is in ``marked_test.transitive_test_file_dependencies`` and
    ``classification.modified_symbols`` is non-empty).  When ``changed_file`` is
    not in ``marked_test.transitive_test_file_dependencies`` and
    ``classification.modified_symbols`` is non-empty (not a clean additive
    change), still checks ``marked_test``'s other direct imports up to hop 3 for
    unsafe ancestor-package access without triggering the unresolved-path
    fallback.  If the test's own transitive pathway is clear, delegates to
    ``_check_conftest_pathway`` when ``changed_file`` is in
    ``marked_test.conftest_dependencies`` (with ``fallback_if_unresolved=True``),
    when ``marked_test.conftest_dependencies`` is empty (backward-compatible
    manual ``MarkedTest`` construction, with ``fallback_if_unresolved=False``),
    or when modified symbols carry conftest ancestor-package or relative/unparsed
    import risk (with ``fallback_if_unresolved=False``).

    Args:
        changed_file: The changed dependency file.
        marked_test: The test being checked for impact.
        classification: Non-``None`` symbol classification for ``changed_file``.
        conftest_symbol_imports: Mapping of conftest/plugin paths to their
            resolved symbol imports.
        conftest_opaque_deps: Mapping of conftest/plugin paths to opaque imports.
        modified_symbols_cache: Pre-computed symbol classifications.
        fixtures_dict: Dictionary of all fixtures.
        repo_root: Repository root path.
        intermediate_narrowing_cache: Optional per-run cache for intermediate
            narrowing results.
        intermediate_narrowing_lock: Optional lock synchronizing
            ``intermediate_narrowing_cache``.
        github_pr_info: Optional GitHub PR info for API-based pinned reads.
        pr_head_ref: Optional pinned PR head commit SHA.
        is_checkout: Whether running in verified ``--checkout`` mode.
        local_head_ref: Optional pinned local commit SHA.
        pinned_file_cache: Optional per-run cache for pinned file reads.
        pinned_file_lock: Optional lock synchronizing ``pinned_file_cache``.
        file_imports_cache: Optional per-run cache for extracted file imports.
        file_imports_lock: Optional lock synchronizing ``file_imports_cache``.
        bare_module_access_cache: Optional per-run cache for resolved bare-module
            accesses.
        bare_module_access_lock: Optional lock synchronizing
            ``bare_module_access_cache``.
        ancestor_access_cache: Optional per-run cache mapping
            ``(caller_path, changed_file, ref_key)`` to the unsafe-ancestor result.
        ancestor_access_lock: Optional lock synchronizing ``ancestor_access_cache``.
        conftest_has_relative_imports: Optional mapping of conftest/plugin paths
            to whether they contain runtime relative imports, or ``None`` if
            read/parse failed.
        depth3_path_cache: Optional per-run cache storing both hop-2 depth >= 3
            safety (and deep additive-risk) booleans and per-seed reachable
            import closures (``frozenset[Path] | None``, where ``None`` marks
            fail-closed closures) across callers sharing the same pinned
            revision and inputs.
        depth3_path_lock: Optional lock synchronizing ``depth3_path_cache``.
        deep_test_reachable: Optional precomputed flag indicating whether
            ``changed_file`` is reachable beyond depth 2 from the test's direct
            imports.
        deep_conftest_reachable: Optional precomputed flag indicating whether
            ``changed_file`` is reachable beyond depth 2 from the test's
            in-scope ``conftest.py``/plugin modules.

    Returns:
        Tuple ``(is_affected, matching_deps)`` from the transitive or conftest
        pathway check.
    """
    is_clean_additive_change = (
        not classification.has_runtime_docstring_change
        and not classification.has_unattributed_changes
        and not classification.modified_symbols
    )
    has_modified_symbols = bool(classification.modified_symbols) and not is_clean_additive_change
    ancestor_inits = (
        _ancestor_package_init_paths(changed_file=changed_file, repo_root=repo_root)
        if has_modified_symbols
        else frozenset()
    )

    in_shallow_test_transitive = changed_file in marked_test.transitive_test_file_dependencies
    if deep_test_reachable is None and not in_shallow_test_transitive and has_modified_symbols:
        direct_test_seeds = {
            dep_path
            for dep_path in (set(marked_test.symbol_imports.keys()) | set(marked_test.direct_opaque_imports))
            if dep_path != changed_file and dep_path != marked_test.file_path and dep_path.suffix == ".py"
        }
        deep_test_reachable = _is_target_reachable_from_seeds(
            seed_paths=direct_test_seeds,
            target_file=changed_file,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
            depth3_path_cache=depth3_path_cache,
            depth3_path_lock=depth3_path_lock,
        )

    if (in_shallow_test_transitive or bool(deep_test_reachable)) and classification.modified_symbols:
        transitive_affected, transitive_deps = _check_test_transitive_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            classification=classification,
            repo_root=repo_root,
            intermediate_narrowing_cache=intermediate_narrowing_cache,
            intermediate_narrowing_lock=intermediate_narrowing_lock,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
            bare_module_access_cache=bare_module_access_cache,
            bare_module_access_lock=bare_module_access_lock,
            ancestor_access_cache=ancestor_access_cache,
            ancestor_access_lock=ancestor_access_lock,
            depth3_path_cache=depth3_path_cache,
            depth3_path_lock=depth3_path_lock,
            require_shallow_path=in_shallow_test_transitive,
        )
        if transitive_affected:
            return True, transitive_deps
    elif has_modified_symbols and ancestor_inits:
        direct_other_imports = sorted(
            dep_path
            for dep_path in (set(marked_test.symbol_imports.keys()) | set(marked_test.direct_opaque_imports))
            if dep_path != changed_file and dep_path != marked_test.file_path and dep_path.suffix == ".py"
        )
        if direct_other_imports:
            ancestor_affected, ancestor_deps = _has_unsafe_transitive_ancestor_access(
                seed_paths=direct_other_imports,
                caller_path=marked_test.file_path,
                changed_file=changed_file,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                file_imports_cache=file_imports_cache,
                file_imports_lock=file_imports_lock,
                ancestor_access_cache=ancestor_access_cache,
                ancestor_access_lock=ancestor_access_lock,
            )
            if ancestor_affected:
                return True, ancestor_deps

    in_conftest_closure = changed_file in marked_test.conftest_dependencies
    if deep_conftest_reachable is None and not in_conftest_closure and has_modified_symbols:
        conftest_seeds = {
            dep_path
            for dep_path in (marked_test.dependencies | marked_test.plugin_dependencies)
            if dep_path != changed_file
            and dep_path.suffix == ".py"
            and (
                dep_path.name == "conftest.py"
                or dep_path in marked_test.plugin_dependencies
                or dep_path in conftest_symbol_imports
                or dep_path in conftest_opaque_deps
            )
        }
        deep_conftest_reachable = _is_target_reachable_from_seeds(
            seed_paths=conftest_seeds,
            target_file=changed_file,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
            depth3_path_cache=depth3_path_cache,
            depth3_path_lock=depth3_path_lock,
        )
    has_conftest_ancestor_or_relative_risk = has_modified_symbols and (
        bool(ancestor_inits & marked_test.conftest_dependencies)
        or any(
            conftest_has_relative_imports is None or conftest_has_relative_imports.get(conftest_path) in (True, None)
            for conftest_path in marked_test.dependencies | marked_test.plugin_dependencies
            if (
                conftest_path.name == "conftest.py"
                or conftest_path in marked_test.plugin_dependencies
                or conftest_path in conftest_symbol_imports
                or conftest_path in conftest_opaque_deps
            )
        )
    )
    if (
        in_conftest_closure
        or not marked_test.conftest_dependencies
        or has_conftest_ancestor_or_relative_risk
        or bool(deep_conftest_reachable)
    ):
        return _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps=conftest_opaque_deps,
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
            intermediate_narrowing_cache=intermediate_narrowing_cache,
            intermediate_narrowing_lock=intermediate_narrowing_lock,
            fallback_if_unresolved=in_conftest_closure or bool(deep_conftest_reachable),
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            pinned_file_cache=pinned_file_cache,
            pinned_file_lock=pinned_file_lock,
            file_imports_cache=file_imports_cache,
            file_imports_lock=file_imports_lock,
            bare_module_access_cache=bare_module_access_cache,
            bare_module_access_lock=bare_module_access_lock,
            ancestor_access_cache=ancestor_access_cache,
            ancestor_access_lock=ancestor_access_lock,
            conftest_has_relative_imports=conftest_has_relative_imports,
            depth3_path_cache=depth3_path_cache,
            depth3_path_lock=depth3_path_lock,
        )
    return False, []


def _is_conftest_in_test_scope(conftest_path: Path, test_file: Path) -> bool:
    """Return whether a ``conftest.py`` directory encloses ``test_file``.

    Checks both lexical and resolved parent chains so deleted, added, and
    renamed ``conftest.py`` files still match tests in their directory scope.

    Args:
        conftest_path: Path to the ``conftest.py`` file.
        test_file: Path to the test file.

    Returns:
        ``True`` if ``conftest_path`` resides in ``test_file``'s directory or
        any ancestor directory.
    """
    return conftest_path.parent in test_file.parents or conftest_path.parent.resolve() in test_file.resolve().parents


def _check_test_impact(
    node_id: str,
    marked_test: MarkedTest,
    changed_set: set[Path],
    repo_root: Path,
    fixtures_dict: dict[str, Fixture],
    base_branch: str,
    github_pr_info: dict[str, Any] | None,
    modified_symbols_cache: dict[Path, SymbolClassification | None] | None = None,
    conftest_modified_items_cache: dict[Path, tuple[set[str] | None, set[str] | None]] | None = None,
    conftest_symbol_imports: dict[Path, dict[Path, set[str]]] | None = None,
    conftest_opaque_deps: dict[Path, set[Path]] | None = None,
    pr_diffs_cache: dict[str, str] | None = None,
    pr_file_statuses: dict[str, str] | None = None,
    is_checkout: bool = False,
    pr_head_ref: str | None = None,
    local_head_ref: str | None = None,
    force_file_level: bool = False,
    intermediate_narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] | None = None,
    intermediate_narrowing_lock: threading.Lock | None = None,
    plugin_declaring_conftests: dict[Path, list[Path]] | None = None,
    pr_base_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    pinned_file_lock: threading.Lock | None = None,
    file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] | None = None,
    file_imports_lock: threading.Lock | None = None,
    bare_module_access_cache: dict[tuple[Path, Path, str], _ResolvedIntermediateAccess | None] | None = None,
    bare_module_access_lock: threading.Lock | None = None,
    ancestor_access_cache: dict[tuple[Path, Path, str], bool] | None = None,
    ancestor_access_lock: threading.Lock | None = None,
    conftest_has_relative_imports: dict[Path, bool | None] | None = None,
    pr_previous_filenames: dict[str, str] | None = None,
    depth3_path_cache: dict[tuple[Any, ...], bool | frozenset[Path] | None] | None = None,
    depth3_path_lock: threading.Lock | None = None,
) -> dict[str, Any] | None:
    """Check if a single test is affected by changed files (for parallel execution).

    Uses fixture-level analysis for ``conftest.py`` files and in-scope static
    ``pytest_plugins`` modules (including flagging tests in a declaring
    conftest's scope when a declared plugin module is missing/removed).  For
    non-``conftest.py`` static ``pytest_plugins`` modules that are ALSO
    imported via Python imports (``changed_file in marked_test.dependencies``),
    falls through after the fixture check to normal symbol-level, opaque, and
    conftest-pathway analysis so non-fixture consumers are never missed.

    Uses symbol-level analysis for non-conftest dependencies when
    ``modified_symbols_cache`` is provided and the test has symbol-level or
    bounded transitive (up to 2 hops, including clean bare-module
    ``<alias>.<attr>`` reads) import information, delegating via
    ``_check_transitive_and_conftest_fallback`` so test-file transitive
    narrowing and conftest/plugin pathway checks stay strictly separated via
    ``marked_test.conftest_dependencies``.  For changed Python files outside
    the shallow 2-hop closure, checks deep transitive reachability from both
    test imports and in-scope ``conftest.py``/plugin seeds using cached
    per-seed closures in ``depth3_path_cache`` (skipping clean additive-only
    changes with no star-import or package-submodule shadowing risk).  Falls
    back to file-level dependency tracking when symbol-level data is
    unavailable (opaque imports, diff failures, or module-level changes).

    Args:
        node_id: Test node ID.
        marked_test: Test to check.
        changed_set: Set of changed file paths.
        repo_root: Repository root path.
        fixtures_dict: Dictionary of all fixtures.
        base_branch: Base branch name.
        github_pr_info: GitHub PR info for API calls.
        modified_symbols_cache: Pre-computed mapping of changed file paths
            to their symbol classifications, or ``None`` for file-level
            fallback.
        conftest_modified_items_cache: Pre-computed mapping of changed
            conftest.py and static ``pytest_plugins`` paths to their
            ``(modified_fixtures, modified_functions)``, so each file is
            analysed once instead of once per test.
        conftest_symbol_imports: Mapping of conftest/plugin path to its
            resolved symbol imports (file path -> symbol names).
        conftest_opaque_deps: Mapping of conftest/plugin path to file paths it
            imports opaquely (bare import / star import).
        pr_diffs_cache: Optional pre-fetched mapping of relative file paths
            to their unified diff content.
        pr_file_statuses: Optional mapping of relative file paths to their
            file status strings (populated from GitHub in PR mode and from
            ``git diff --find-renames --name-status`` for changed test files
            in local mode).
        is_checkout: Whether the analyzer is running in checkout mode; passed
            through for diff retrieval and diagnostic logging.
        pr_head_ref: Optional PR head commit SHA used in PR mode (including
            ``--checkout``) to fetch the diff-matching revision of files from
            GitHub.
        local_head_ref: Optional pinned local commit SHA; defaults to ``"HEAD"``.
        force_file_level: When ``True`` (e.g. after a PR head SHA mismatch),
            skip all symbol and conftest narrowing and flag the test whenever
            any changed file matches the test file, its dependencies, its
            ``plugin_dependencies``, an in-scope ``conftest.py``, or a plugin
            whose declaring ``conftest.py`` encloses the test.
        intermediate_narrowing_cache: Optional per-run cache mapping
            ``(intermediate_path, changed_file, frozenset(overlapping))`` to
            ``(import_time_clean, proven_safe_names)``.
        intermediate_narrowing_lock: Optional lock synchronizing access to
            ``intermediate_narrowing_cache`` across worker threads.
        plugin_declaring_conftests: Optional mapping from each static
            ``pytest_plugins`` module path to the ``conftest.py`` path(s)
            declaring it.
        pr_base_ref: Optional pinned PR base commit SHA used in PR mode when
            resolving merge-base revisions for conftest fallback checks.
        pinned_file_cache: Optional per-run cache mapping
            ``(cache_key, file_path)`` to ``(source, is_not_found)`` for pinned
            intermediate module reads.
        pinned_file_lock: Optional lock synchronizing access to
            ``pinned_file_cache`` across worker threads.
        file_imports_cache: Optional per-run cache mapping
            ``(file_path, ref_key)`` to extracted intermediate imports or
            ``None`` on read/parse failure.
        file_imports_lock: Optional lock synchronizing access to
            ``file_imports_cache`` across worker threads.
        bare_module_access_cache: Optional per-run cache mapping
            ``(intermediate_path, changed_file, ref_key)`` to
            ``_ResolvedIntermediateAccess | None`` (``None`` when opaque).
        bare_module_access_lock: Optional lock synchronizing access to
            ``bare_module_access_cache`` across worker threads.
        ancestor_access_cache: Optional per-run cache mapping
            ``(caller_path, changed_file, ref_key)`` to the unsafe-ancestor result.
        ancestor_access_lock: Optional lock synchronizing ``ancestor_access_cache``
            across worker threads.
        conftest_has_relative_imports: Optional mapping of conftest/plugin paths
            to whether they contain runtime relative imports, or ``None`` if
            read/parse failed.
        pr_previous_filenames: Optional mapping of renamed relative file paths
            to their previous repository paths, used to detect cross-directory
            test-file renames (and fail closed when a renamed test file has no
            recorded previous path).
        depth3_path_cache: Optional per-run cache storing both hop-2 depth >= 3
            safety (and deep additive-risk) booleans and per-seed reachable
            import closures (``frozenset[Path] | None``, where ``None`` marks
            fail-closed closures) across callers sharing the same pinned
            revision and inputs.
        depth3_path_lock: Optional lock synchronizing ``depth3_path_cache``
            across worker threads.

    Returns:
        Dictionary with test info if affected, ``None`` otherwise.
    """
    if modified_symbols_cache is None:
        modified_symbols_cache = {}
    if conftest_modified_items_cache is None:
        conftest_modified_items_cache = {}
    if conftest_symbol_imports is None:
        conftest_symbol_imports = {}
    if conftest_opaque_deps is None:
        conftest_opaque_deps = {}
    if plugin_declaring_conftests is None:
        plugin_declaring_conftests = {}
    if ancestor_access_cache is None:
        ancestor_access_cache = {}

    test_affected = False
    matching_deps: list[str] = []
    all_star_imports = marked_test.direct_star_imports | marked_test.transitive_star_imports

    for changed_file in changed_set:
        declaring_conftests = plugin_declaring_conftests.get(changed_file, [])
        if force_file_level:
            if (
                changed_file == marked_test.file_path
                or changed_file in marked_test.dependencies
                or changed_file in marked_test.test_file_dependencies
                or changed_file in marked_test.transitive_test_file_dependencies
                or changed_file in marked_test.conftest_dependencies
                or changed_file in marked_test.direct_opaque_imports
                or changed_file in marked_test.plugin_dependencies
                or (
                    changed_file.name == "conftest.py"
                    and _is_conftest_in_test_scope(conftest_path=changed_file, test_file=marked_test.file_path)
                )
                or any(
                    _is_conftest_in_test_scope(conftest_path=declaring_conftest, test_file=marked_test.file_path)
                    for declaring_conftest in declaring_conftests
                )
            ):
                test_affected = True
                matching_deps.append(
                    f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                    "(PR head mismatch — conservative)"
                )
            continue

        # Self-modification check: test's own file is changed
        if changed_file == marked_test.file_path:
            rel_test_path = _format_repo_relative_path(file_path=changed_file, repo_root=repo_root)
            if pr_file_statuses and pr_file_statuses.get(rel_test_path) == "renamed":
                if not pr_previous_filenames or rel_test_path not in pr_previous_filenames:
                    test_affected = True
                    matching_deps.append(f"{rel_test_path} (renamed test file without previous path)")
                    continue
                prev_test_path = _normalize_repo_path(
                    file_path=repo_root / pr_previous_filenames[rel_test_path],
                    repo_root=repo_root,
                )
                if prev_test_path.parent.resolve() != changed_file.parent.resolve():
                    test_affected = True
                    matching_deps.append(f"{rel_test_path} (test file moved across directories)")
                    continue
            classification = modified_symbols_cache.get(changed_file)
            if classification is None or classification.has_runtime_docstring_change:
                # Can't determine what changed or a runtime-observable module docstring changed — flag test
                test_affected = True
                matching_deps.append(
                    f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} (test file modified)"
                )
                continue

            # Determine which symbols represent this test
            test_symbols_to_check: set[str] = set()
            class_name, method_name = _parse_test_name(test_name=marked_test.test_name)
            if class_name is not None:
                test_symbols_to_check.add(class_name)
            else:
                test_symbols_to_check.add(method_name)

            # Check if any of the test's own symbols were modified
            if test_symbols_to_check & classification.modified_symbols:
                modified_test_syms = test_symbols_to_check & classification.modified_symbols

                # For class-based tests, apply member-level narrowing
                narrowed_away = True
                for sym in modified_test_syms:
                    if sym in classification.modified_members:
                        # Check if the specific test method was modified
                        if class_name is not None:
                            if method_name in classification.modified_members[sym]:
                                narrowed_away = False
                                break
                            # Test method not in modified members — narrowed away
                        else:
                            # Top-level test function with member info shouldn't happen
                            narrowed_away = False
                            break
                    else:
                        # No member-level info — conservative
                        narrowed_away = False
                        break

                if not narrowed_away:
                    test_affected = True
                    symbols_str = ", ".join(sorted(modified_test_syms))
                    matching_deps.append(
                        f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                        f"(test modified: {symbols_str})"
                    )
            elif test_symbols_to_check & classification.new_symbols and (
                not pr_file_statuses or pr_file_statuses.get(rel_test_path) == "added"
            ):
                changed_parent_resolved = changed_file.parent.resolve()
                for other_changed in changed_set:
                    if other_changed == changed_file or not _is_test_module_path(file_path=other_changed):
                        continue
                    if other_changed.parent.resolve() == changed_parent_resolved:
                        continue
                    other_rel_path = _format_repo_relative_path(file_path=other_changed, repo_root=repo_root)
                    is_deleted_other = not other_changed.exists() or (
                        pr_file_statuses is not None and pr_file_statuses.get(other_rel_path) == "removed"
                    )
                    if not is_deleted_other:
                        continue
                    other_classification = modified_symbols_cache.get(other_changed)
                    if (
                        other_changed.name == changed_file.name
                        or other_classification is None
                        or bool(test_symbols_to_check & other_classification.modified_symbols)
                    ):
                        test_affected = True
                        matching_deps.append(f"{rel_test_path} (test file moved across directories)")
                        break
            # else: test's own symbols are not in modified_symbols (only other
            # functions changed in the same file) — don't flag this test
            continue

        combined_package_submodules = marked_test.direct_package_submodule_imports.get(
            changed_file,
            set(),
        ) | marked_test.transitive_package_submodule_imports.get(
            changed_file,
            set(),
        )

        # Special handling for conftest.py and static pytest_plugins fixture modules:
        # use fixture-level analysis for tests in fixture scope, while allowing
        # non-conftest.py plugin modules to fall through to Python-import analysis
        # for direct, opaque, or transitive Python-import consumers.
        is_conftest_file = changed_file.name == "conftest.py"
        is_fixture_provider = (
            is_conftest_file
            or changed_file in marked_test.plugin_dependencies
            or bool(declaring_conftests)
            or changed_file in conftest_modified_items_cache
            or changed_file in conftest_symbol_imports
            or changed_file in conftest_opaque_deps
        )
        if is_fixture_provider:
            # Resolve file status for the conftest/plugin file
            file_status_conftest: str | None = None
            if pr_file_statuses:
                rel = _format_repo_relative_path(file_path=changed_file, repo_root=repo_root)
                file_status_conftest = pr_file_statuses.get(rel)

            is_missing_or_lifecycle_change = not changed_file.exists() or file_status_conftest in (
                "removed",
                "added",
                "renamed",
            )
            if is_conftest_file:
                in_fixture_scope = (
                    changed_file in marked_test.dependencies
                    or changed_file in marked_test.test_file_dependencies
                    or changed_file in marked_test.transitive_test_file_dependencies
                    or changed_file in marked_test.direct_opaque_imports
                    or changed_file in all_star_imports
                    or changed_file in marked_test.direct_package_submodule_imports
                    or changed_file in marked_test.transitive_package_submodule_imports
                    or (
                        is_missing_or_lifecycle_change
                        and _is_conftest_in_test_scope(conftest_path=changed_file, test_file=marked_test.file_path)
                    )
                )
            else:
                in_fixture_scope = changed_file in marked_test.plugin_dependencies or any(
                    _is_conftest_in_test_scope(conftest_path=declaring_conftest, test_file=marked_test.file_path)
                    for declaring_conftest in declaring_conftests
                )

            if in_fixture_scope:
                if not is_conftest_file and (not changed_file.exists() or file_status_conftest == "removed"):
                    # A deleted plugin still listed in an in-scope conftest's
                    # pytest_plugins fails collection for every test in scope.
                    test_affected = True
                    matching_deps.append(
                        f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                        "(missing pytest_plugins module — conservative)"
                    )
                    continue

                if changed_file in conftest_modified_items_cache:
                    modified_fixtures, modified_functions = conftest_modified_items_cache[changed_file]
                else:
                    modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                        changed_file=changed_file,
                        base_branch=base_branch,
                        repo_root=repo_root,
                        github_pr_info=github_pr_info,
                        pr_diffs_cache=pr_diffs_cache,
                        file_status=file_status_conftest,
                        is_checkout=is_checkout,
                        pr_head_ref=pr_head_ref,
                        local_head_ref=local_head_ref,
                        declaring_conftests=declaring_conftests,
                        pr_base_ref=pr_base_ref,
                    )

                # None signals a structural or unclassifiable conftest/plugin change
                # (pytest_plugins modified, or no parsable revision) — flag the test
                # unconditionally since fixture loading may change
                if modified_fixtures is None or modified_functions is None:
                    test_affected = True
                    matching_deps.append(
                        f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                        "(structural or unclassifiable conftest change — conservative)"
                    )
                    continue

                # Get all transitively affected fixtures
                affected_fixtures = _get_affected_fixtures_helper(
                    modified_fixtures=modified_fixtures,
                    modified_functions=modified_functions,
                    fixtures_dict=fixtures_dict,
                )

                # Check if test uses any affected fixture
                test_fixtures = marked_test.fixtures
                common_fixtures = test_fixtures & affected_fixtures

                if common_fixtures:
                    test_affected = True
                    fixtures_str = ", ".join(sorted(common_fixtures))
                    matching_deps.append(
                        f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                        f"(fixtures: {fixtures_str})"
                    )
                    continue
                if is_conftest_file and changed_file in marked_test.symbol_imports:
                    direct_modified = marked_test.symbol_imports[changed_file] & (
                        modified_fixtures | modified_functions
                    )
                    if direct_modified:
                        test_affected = True
                        symbols_str = ", ".join(sorted(direct_modified))
                        matching_deps.append(
                            f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                            f"(symbols: {symbols_str})"
                        )
                        continue
                if is_conftest_file and changed_file in marked_test.direct_opaque_imports:
                    if modified_fixtures | modified_functions:
                        test_affected = True
                        matching_deps.append(
                            f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                            "(direct opaque import)"
                        )
                        continue
                if (
                    is_conftest_file
                    and (
                        changed_file in marked_test.transitive_test_file_dependencies
                        or (
                            changed_file in marked_test.test_file_dependencies
                            and changed_file not in marked_test.symbol_imports
                            and changed_file not in marked_test.direct_opaque_imports
                        )
                    )
                    and (modified_fixtures | modified_functions)
                ):
                    test_affected = True
                    matching_deps.append(
                        f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} (transitive import)"
                    )
                    continue
                if is_conftest_file:
                    is_conftest_star_import = changed_file in all_star_imports
                    if is_conftest_star_import or combined_package_submodules:
                        classification = modified_symbols_cache.get(changed_file)
                        has_conftest_additive_risk = (
                            classification is not None
                            and bool(classification.new_symbols)
                            and (
                                is_conftest_star_import
                                or bool(classification.new_symbols & combined_package_submodules)
                            )
                        )
                        if (
                            classification is None
                            or classification.modified_symbols
                            or classification.has_unattributed_changes
                            or classification.has_runtime_docstring_change
                            or has_conftest_additive_risk
                        ):
                            test_affected = True
                            matching_deps.append(
                                f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                                "(star/opaque import)"
                            )
                            continue

            if is_conftest_file:
                continue

        # Symbol-level dependency check for non-conftest files (including
        # non-conftest.py static pytest_plugins modules imported via Python imports)
        in_shallow_closure = (
            changed_file in marked_test.dependencies
            or changed_file in marked_test.test_file_dependencies
            or changed_file in marked_test.transitive_test_file_dependencies
            or changed_file in marked_test.conftest_dependencies
            or changed_file in marked_test.direct_opaque_imports
        )
        if not in_shallow_closure and changed_file.suffix == ".py":
            deep_classification = modified_symbols_cache.get(changed_file)
            is_deep_no_op = (
                deep_classification is not None
                and not deep_classification.has_runtime_docstring_change
                and not deep_classification.has_unattributed_changes
                and not deep_classification.modified_symbols
                and not deep_classification.new_symbols
            )
            if not is_deep_no_op:
                direct_test_seeds = {
                    dep_path
                    for dep_path in (set(marked_test.symbol_imports.keys()) | set(marked_test.direct_opaque_imports))
                    if dep_path != marked_test.file_path and dep_path != changed_file and dep_path.suffix == ".py"
                }
                conftest_seeds = {
                    dep_path
                    for dep_path in (marked_test.dependencies | marked_test.plugin_dependencies)
                    if dep_path != changed_file
                    and dep_path.suffix == ".py"
                    and (
                        dep_path.name == "conftest.py"
                        or dep_path in marked_test.plugin_dependencies
                        or dep_path in conftest_symbol_imports
                        or dep_path in conftest_opaque_deps
                    )
                }
                deep_test_reachable = _is_target_reachable_from_seeds(
                    seed_paths=direct_test_seeds,
                    target_file=changed_file,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    file_imports_cache=file_imports_cache,
                    file_imports_lock=file_imports_lock,
                    depth3_path_cache=depth3_path_cache,
                    depth3_path_lock=depth3_path_lock,
                )
                deep_conftest_reachable = _is_target_reachable_from_seeds(
                    seed_paths=conftest_seeds,
                    target_file=changed_file,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    file_imports_cache=file_imports_cache,
                    file_imports_lock=file_imports_lock,
                    depth3_path_cache=depth3_path_cache,
                    depth3_path_lock=depth3_path_lock,
                )
                if deep_test_reachable or deep_conftest_reachable:
                    if (
                        deep_classification is None
                        or deep_classification.has_unattributed_changes
                        or deep_classification.has_runtime_docstring_change
                    ):
                        test_affected = True
                        matching_deps.append(
                            f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                            "(deep transitive import)"
                        )
                    else:
                        reachable_seeds: set[Path] = set()
                        if deep_test_reachable:
                            reachable_seeds.update(direct_test_seeds)
                        if deep_conftest_reachable:
                            reachable_seeds.update(conftest_seeds)
                        has_deep_additive_risk = bool(deep_classification.new_symbols) and (
                            changed_file in all_star_imports
                            or bool(deep_classification.new_symbols & combined_package_submodules)
                            or _has_deep_additive_risk_from_seeds(
                                seed_paths=reachable_seeds,
                                changed_file=changed_file,
                                new_symbols=deep_classification.new_symbols,
                                repo_root=repo_root,
                                github_pr_info=github_pr_info,
                                pr_head_ref=pr_head_ref,
                                is_checkout=is_checkout,
                                local_head_ref=local_head_ref,
                                pinned_file_cache=pinned_file_cache,
                                pinned_file_lock=pinned_file_lock,
                                file_imports_cache=file_imports_cache,
                                file_imports_lock=file_imports_lock,
                                depth3_path_cache=depth3_path_cache,
                                depth3_path_lock=depth3_path_lock,
                            )
                        )
                        if has_deep_additive_risk:
                            test_affected = True
                            matching_deps.append(
                                f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                                "(deep transitive import)"
                            )
                        elif deep_classification.modified_symbols:
                            is_affected, deps = _check_transitive_and_conftest_fallback(
                                changed_file=changed_file,
                                marked_test=marked_test,
                                classification=deep_classification,
                                conftest_symbol_imports=conftest_symbol_imports,
                                conftest_opaque_deps=conftest_opaque_deps,
                                modified_symbols_cache=modified_symbols_cache,
                                fixtures_dict=fixtures_dict,
                                repo_root=repo_root,
                                intermediate_narrowing_cache=intermediate_narrowing_cache,
                                intermediate_narrowing_lock=intermediate_narrowing_lock,
                                github_pr_info=github_pr_info,
                                pr_head_ref=pr_head_ref,
                                is_checkout=is_checkout,
                                local_head_ref=local_head_ref,
                                pinned_file_cache=pinned_file_cache,
                                pinned_file_lock=pinned_file_lock,
                                file_imports_cache=file_imports_cache,
                                file_imports_lock=file_imports_lock,
                                bare_module_access_cache=bare_module_access_cache,
                                bare_module_access_lock=bare_module_access_lock,
                                ancestor_access_cache=ancestor_access_cache,
                                ancestor_access_lock=ancestor_access_lock,
                                conftest_has_relative_imports=conftest_has_relative_imports,
                                depth3_path_cache=depth3_path_cache,
                                depth3_path_lock=depth3_path_lock,
                                deep_test_reachable=deep_test_reachable,
                                deep_conftest_reachable=deep_conftest_reachable,
                            )
                            if is_affected:
                                test_affected = True
                                matching_deps.extend(deps)
            continue

        if in_shallow_closure:
            closure_classification = modified_symbols_cache.get(changed_file)
            is_clean_additive_change = (
                closure_classification is not None
                and not closure_classification.has_runtime_docstring_change
                and not closure_classification.has_unattributed_changes
                and not closure_classification.modified_symbols
            )
            if not is_clean_additive_change and _caller_has_unsafe_ancestor_access(
                caller_path=marked_test.file_path,
                caller_opaque_deps=marked_test.direct_opaque_imports,
                changed_file=changed_file,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                pinned_file_cache=pinned_file_cache,
                pinned_file_lock=pinned_file_lock,
                ancestor_access_cache=ancestor_access_cache,
                ancestor_access_lock=ancestor_access_lock,
                caller_star_deps=marked_test.direct_star_imports or None,
                caller_has_relative_imports=marked_test.has_relative_imports,
            ):
                test_affected = True
                matching_deps.append(
                    f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                    "(ancestor package access)"
                )
                continue
            if changed_file in marked_test.direct_opaque_imports:
                classification = modified_symbols_cache.get(changed_file)
                has_opaque_additive_risk = (
                    classification is not None
                    and bool(classification.new_symbols)
                    and (
                        changed_file in all_star_imports
                        or bool(classification.new_symbols & combined_package_submodules)
                    )
                )
                if (
                    classification is None
                    or classification.modified_symbols
                    or classification.has_unattributed_changes
                    or classification.has_runtime_docstring_change
                    or has_opaque_additive_risk
                ):
                    test_affected = True
                    matching_deps.append(
                        f"{_format_repo_relative_path(file_path=changed_file, repo_root=repo_root)} "
                        "(direct opaque import)"
                    )
                else:
                    # Clean additive-only/empty change on direct opaque import;
                    # still check conftest pathway without file-level fallback.
                    is_affected, deps = _check_conftest_pathway(
                        changed_file=changed_file,
                        marked_test=marked_test,
                        conftest_symbol_imports=conftest_symbol_imports,
                        conftest_opaque_deps=conftest_opaque_deps,
                        modified_symbols_cache=modified_symbols_cache,
                        fixtures_dict=fixtures_dict,
                        repo_root=repo_root,
                        intermediate_narrowing_cache=intermediate_narrowing_cache,
                        intermediate_narrowing_lock=intermediate_narrowing_lock,
                        fallback_if_unresolved=False,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                        file_imports_cache=file_imports_cache,
                        file_imports_lock=file_imports_lock,
                        bare_module_access_cache=bare_module_access_cache,
                        bare_module_access_lock=bare_module_access_lock,
                        ancestor_access_cache=ancestor_access_cache,
                        ancestor_access_lock=ancestor_access_lock,
                        conftest_has_relative_imports=conftest_has_relative_imports,
                        depth3_path_cache=depth3_path_cache,
                        depth3_path_lock=depth3_path_lock,
                    )
                    if is_affected:
                        test_affected = True
                        matching_deps.extend(deps)
            elif changed_file in marked_test.symbol_imports:
                # We have symbol-level import information for this dependency
                classification = modified_symbols_cache.get(changed_file)
                if classification is None or classification.has_runtime_docstring_change:
                    # Diff parsing failed, runtime-observable module docstring changed,
                    # or module-level changes — file-level fallback
                    test_affected = True
                    matching_deps.append(str(changed_file.relative_to(repo_root)))
                else:
                    test_imported_symbols = marked_test.symbol_imports[changed_file]
                    dynamic_getattr_symbols = _dynamic_getattr_overlapping(
                        accessed_symbols=test_imported_symbols,
                        classification=classification,
                    )
                    common_symbols = _overlapping_modified_symbols(
                        accessed_symbols=test_imported_symbols,
                        classification=classification,
                    )

                    # --- Member-level narrowing ---
                    if common_symbols and classification.modified_members:
                        test_attrs = _collect_test_attribute_accesses(
                            test_file=marked_test.file_path,
                            test_name=marked_test.test_name,
                        )
                        narrowed_symbols: set[str] = set()
                        for sym in common_symbols:
                            if sym in dynamic_getattr_symbols or sym not in classification.modified_members:
                                narrowed_symbols.add(sym)
                                continue
                            if test_attrs is None:
                                narrowed_symbols.add(sym)
                                continue
                            if test_attrs & classification.modified_members[sym]:
                                narrowed_symbols.add(sym)
                        common_symbols = narrowed_symbols

                    # --- Function-call narrowing ---
                    # Check if the test actually calls the modified top-level
                    # functions (not just file-level imports shared with siblings)
                    if common_symbols:
                        test_calls = _collect_test_function_calls(
                            test_file=marked_test.file_path,
                            test_name=marked_test.test_name,
                        )
                        if test_calls is not None:
                            narrowed_func_symbols: set[str] = set()
                            for sym in common_symbols:
                                # Keep class symbols (already handled by member narrowing above)
                                if sym in classification.modified_members:
                                    narrowed_func_symbols.add(sym)
                                elif sym in dynamic_getattr_symbols:
                                    # Dynamic __getattr__ import executes at test module import time
                                    narrowed_func_symbols.add(sym)
                                elif sym in test_calls:
                                    narrowed_func_symbols.add(sym)
                                elif sym[0].isupper():
                                    # Uppercase = likely a class name — keep conservatively
                                    narrowed_func_symbols.add(sym)
                                # else: top-level function not called by this test — narrow away
                            common_symbols = narrowed_func_symbols

                    if common_symbols:
                        test_affected = True
                        symbols_str = ", ".join(sorted(common_symbols))
                        matching_deps.append(f"{changed_file.relative_to(repo_root)} (symbols: {symbols_str})")
                    else:
                        has_opaque_pathway = (
                            changed_file in all_star_imports
                            or changed_file in marked_test.direct_package_submodule_imports
                            or changed_file in marked_test.transitive_package_submodule_imports
                        )
                        has_transitive_or_opaque_pathway = (
                            changed_file in marked_test.transitive_test_file_dependencies or has_opaque_pathway
                        )
                        has_opaque_additive_risk = bool(classification.new_symbols) and (
                            changed_file in all_star_imports
                            or bool(classification.new_symbols & combined_package_submodules)
                        )
                        if has_transitive_or_opaque_pathway and (
                            classification.has_unattributed_changes
                            or classification.has_runtime_docstring_change
                            or has_opaque_additive_risk
                            or (has_opaque_pathway and classification.modified_symbols)
                        ):
                            test_affected = True
                            matching_deps.append(
                                _format_repo_relative_path(file_path=changed_file, repo_root=repo_root)
                            )
                        else:
                            is_affected, deps = _check_transitive_and_conftest_fallback(
                                changed_file=changed_file,
                                marked_test=marked_test,
                                classification=classification,
                                conftest_symbol_imports=conftest_symbol_imports,
                                conftest_opaque_deps=conftest_opaque_deps,
                                modified_symbols_cache=modified_symbols_cache,
                                fixtures_dict=fixtures_dict,
                                repo_root=repo_root,
                                intermediate_narrowing_cache=intermediate_narrowing_cache,
                                intermediate_narrowing_lock=intermediate_narrowing_lock,
                                github_pr_info=github_pr_info,
                                pr_head_ref=pr_head_ref,
                                is_checkout=is_checkout,
                                local_head_ref=local_head_ref,
                                pinned_file_cache=pinned_file_cache,
                                pinned_file_lock=pinned_file_lock,
                                file_imports_cache=file_imports_cache,
                                file_imports_lock=file_imports_lock,
                                bare_module_access_cache=bare_module_access_cache,
                                bare_module_access_lock=bare_module_access_lock,
                                ancestor_access_cache=ancestor_access_cache,
                                ancestor_access_lock=ancestor_access_lock,
                                conftest_has_relative_imports=conftest_has_relative_imports,
                                depth3_path_cache=depth3_path_cache,
                                depth3_path_lock=depth3_path_lock,
                            )
                            if is_affected:
                                test_affected = True
                                matching_deps.extend(deps)
            elif (
                changed_file in marked_test.test_file_dependencies
                or changed_file in marked_test.transitive_test_file_dependencies
            ):
                classification = modified_symbols_cache.get(changed_file)
                has_opaque_pathway = (
                    changed_file in all_star_imports
                    or changed_file in marked_test.direct_package_submodule_imports
                    or changed_file in marked_test.transitive_package_submodule_imports
                )
                has_transitive_additive_risk = bool(
                    classification is not None
                    and classification.new_symbols
                    and (
                        changed_file in all_star_imports
                        or bool(classification.new_symbols & combined_package_submodules)
                    )
                )
                if (
                    classification is None
                    or classification.has_unattributed_changes
                    or classification.has_runtime_docstring_change
                    or has_transitive_additive_risk
                    or (
                        classification.modified_symbols
                        and (has_opaque_pathway or changed_file not in marked_test.transitive_test_file_dependencies)
                    )
                ):
                    test_affected = True
                    matching_deps.append(_format_repo_relative_path(file_path=changed_file, repo_root=repo_root))
                else:
                    is_affected, deps = _check_transitive_and_conftest_fallback(
                        changed_file=changed_file,
                        marked_test=marked_test,
                        classification=classification,
                        conftest_symbol_imports=conftest_symbol_imports,
                        conftest_opaque_deps=conftest_opaque_deps,
                        modified_symbols_cache=modified_symbols_cache,
                        fixtures_dict=fixtures_dict,
                        repo_root=repo_root,
                        intermediate_narrowing_cache=intermediate_narrowing_cache,
                        intermediate_narrowing_lock=intermediate_narrowing_lock,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                        file_imports_cache=file_imports_cache,
                        file_imports_lock=file_imports_lock,
                        bare_module_access_cache=bare_module_access_cache,
                        bare_module_access_lock=bare_module_access_lock,
                        ancestor_access_cache=ancestor_access_cache,
                        ancestor_access_lock=ancestor_access_lock,
                        conftest_has_relative_imports=conftest_has_relative_imports,
                        depth3_path_cache=depth3_path_cache,
                        depth3_path_lock=depth3_path_lock,
                    )
                    if is_affected:
                        test_affected = True
                        matching_deps.extend(deps)
            else:
                is_affected, deps = _check_conftest_pathway(
                    changed_file=changed_file,
                    marked_test=marked_test,
                    conftest_symbol_imports=conftest_symbol_imports,
                    conftest_opaque_deps=conftest_opaque_deps,
                    modified_symbols_cache=modified_symbols_cache,
                    fixtures_dict=fixtures_dict,
                    repo_root=repo_root,
                    intermediate_narrowing_cache=intermediate_narrowing_cache,
                    intermediate_narrowing_lock=intermediate_narrowing_lock,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    pinned_file_lock=pinned_file_lock,
                    file_imports_cache=file_imports_cache,
                    file_imports_lock=file_imports_lock,
                    bare_module_access_cache=bare_module_access_cache,
                    bare_module_access_lock=bare_module_access_lock,
                    ancestor_access_cache=ancestor_access_cache,
                    ancestor_access_lock=ancestor_access_lock,
                    conftest_has_relative_imports=conftest_has_relative_imports,
                    depth3_path_cache=depth3_path_cache,
                    depth3_path_lock=depth3_path_lock,
                )
                if is_affected:
                    test_affected = True
                    matching_deps.extend(deps)

    if test_affected:
        return {
            "node_id": node_id,
            "test_name": marked_test.test_name,
            "test_file": str(marked_test.file_path.relative_to(repo_root)),
            "dependencies": matching_deps,
        }
    return None


def _get_affected_fixtures_helper(
    modified_fixtures: set[str], modified_functions: set[str], fixtures_dict: dict[str, Fixture]
) -> set[str]:
    """Get all fixtures affected by modifications (transitive) - helper for parallelization.

    Args:
        modified_fixtures: Set of directly modified fixture names
        modified_functions: Set of directly modified function names
        fixtures_dict: Dictionary of all fixtures

    Returns:
        Set of all fixture names that are affected
    """
    affected = modified_fixtures.copy()
    to_check = list(modified_fixtures)

    # Also check fixtures that call modified functions
    for fixture_name, fixture in fixtures_dict.items():
        if fixture.function_calls & modified_functions:
            affected.add(fixture_name)
            to_check.append(fixture_name)

    # Transitive closure
    visited = set()
    while to_check:
        fixture_name = to_check.pop()
        if fixture_name in visited:
            continue
        visited.add(fixture_name)

        # Find fixtures that depend on this one
        for other_name, other_fixture in fixtures_dict.items():
            if fixture_name in other_fixture.fixture_deps and other_name not in affected:
                affected.add(other_name)
                to_check.append(other_name)

    return affected


def _pytest_plugins_changed(old_tree: ast.Module | None, new_tree: ast.Module | None) -> bool:
    """Return whether top-level ``pytest_plugins`` bindings differ between revisions.

    Args:
        old_tree: Parsed base conftest module, or ``None`` when unavailable.
        new_tree: Parsed new conftest module, or ``None`` when unavailable.

    Returns:
        ``True`` if ``pytest_plugins`` was added, deleted, or modified at top
        level between ``old_tree`` and ``new_tree``.
    """
    old_stmts = (
        [stmt for stmt in old_tree.body if "pytest_plugins" in _bound_names_in_scope(statement=stmt)]
        if old_tree is not None
        else None
    )
    new_stmts = (
        [stmt for stmt in new_tree.body if "pytest_plugins" in _bound_names_in_scope(statement=stmt)]
        if new_tree is not None
        else None
    )
    if old_stmts is None and new_stmts is None:
        return False
    if old_stmts is None:
        return bool(new_stmts)
    if new_stmts is None:
        return bool(old_stmts)
    return [ast.dump(node=stmt, include_attributes=False) for stmt in old_stmts] != [
        ast.dump(node=stmt, include_attributes=False) for stmt in new_stmts
    ]


def _has_structural_module_level_change(
    old_tree: ast.Module | None,
    new_tree: ast.Module | None,
    strip_docstrings: bool,
) -> bool:
    """Return whether structural module-level statements differ between revisions.

    Non-leading bare string literals are always ignored (and the leading module
    docstring is ignored when ``strip_docstrings`` is ``True``), as are
    top-level ``if TYPE_CHECKING:`` blocks proven inert by
    ``_safe_type_checking_stmt_indices``.  All other top-level statements
    outside function/class definitions, plain-name assignments or annotated
    assignments, and plain non-star imports are treated as structural (e.g.,
    star imports, module-level calls, control-flow blocks including unsafe or
    ``else``-bearing ``if TYPE_CHECKING:`` guards, attribute/subscript
    mutations, unpacking assignments, ``del``, augmented assignments, PEP 695
    ``type`` aliases, or a leading module docstring when ``strip_docstrings``
    is ``False``).

    Args:
        old_tree: Parsed base conftest or static ``pytest_plugins`` module, or
            ``None`` when unavailable.
        new_tree: Parsed new conftest or static ``pytest_plugins`` module, or
            ``None`` when unavailable.
        strip_docstrings: Whether a leading module docstring may be ignored.

    Returns:
        ``True`` when both trees are parsed and their sequences of structural
        top-level statements differ, or when only one tree is parsed and it
        contains any structural top-level statement; ``False`` otherwise.
    """
    if old_tree is None and new_tree is None:
        return False

    def collect_structural(body: list[ast.stmt]) -> list[str]:
        safe_type_checking_indices = _safe_type_checking_stmt_indices(body=body)
        structural: list[str] = []
        for index, stmt in enumerate(body):
            if index in safe_type_checking_indices:
                continue
            if _is_bare_string_statement(statement=stmt) and (index > 0 or strip_docstrings):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets):
                continue
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                continue
            if isinstance(stmt, ast.Import):
                continue
            if isinstance(stmt, ast.ImportFrom) and not any(alias.name == "*" for alias in stmt.names):
                continue
            structural.append(ast.dump(node=stmt, include_attributes=False))
        return structural

    if old_tree is None:
        if new_tree is not None:
            return bool(collect_structural(body=new_tree.body))
        return False
    if new_tree is None:
        return bool(collect_structural(body=old_tree.body))
    return collect_structural(body=old_tree.body) != collect_structural(body=new_tree.body)


def _cross_symbol_order_changed(
    old_tree: ast.Module,
    new_tree: ast.Module,
    strip_docstrings: bool,
) -> bool:
    """Return whether shared top-level statements changed relative source order.

    Safe top-level ``if TYPE_CHECKING:`` blocks and non-leading bare string
    literals are always ignored (and the leading module docstring is ignored
    when ``strip_docstrings`` is ``True``).  Statements
    tracked by ``_collect_top_level_bindings`` (functions, classes, plain-name
    assignments/annotated assignments, non-star ``from ... import``, and
    ``import``) emit ``("name", name)`` tokens in sorted bound-name order so
    body edits keep their position identity, in-place alias reordering is
    ignored, and same-name cross-kind rebindings remain scoped to the per-name
    binding timeline.  All other statements are represented by their
    attribute-free AST dump, and the shared token multisets are compared in
    source order.

    Args:
        old_tree: Parsed base conftest or static ``pytest_plugins`` module.
        new_tree: Parsed new conftest or static ``pytest_plugins`` module.
        strip_docstrings: Whether a leading module docstring may be ignored.

    Returns:
        ``True`` when the statements shared between ``old_tree`` and
        ``new_tree`` appear in a different relative order, ``False`` otherwise.
    """

    def build_tokens(body: list[ast.stmt]) -> list[tuple[str, str]]:
        safe_type_checking_indices = _safe_type_checking_stmt_indices(body=body)
        tokens: list[tuple[str, str]] = []
        for index, stmt in enumerate(body):
            if index in safe_type_checking_indices:
                continue
            if _is_bare_string_statement(statement=stmt) and (index > 0 or strip_docstrings):
                continue
            tracked_names: set[str] = set()
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                tracked_names.add(stmt.name)
            elif isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets):
                tracked_names.update(target.id for target in stmt.targets if isinstance(target, ast.Name))
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                tracked_names.add(stmt.target.id)
            elif isinstance(stmt, ast.ImportFrom) and not any(alias.name == "*" for alias in stmt.names):
                tracked_names.update(alias.asname or alias.name for alias in stmt.names)
            elif isinstance(stmt, ast.Import):
                tracked_names.update(alias.asname or alias.name.split(".")[0] for alias in stmt.names)

            if tracked_names:
                for name in sorted(tracked_names):
                    tokens.append(("name", name))
            else:
                tokens.append(("other", ast.dump(node=stmt, include_attributes=False)))
        return tokens

    old_tokens = build_tokens(body=old_tree.body)
    new_tokens = build_tokens(body=new_tree.body)
    shared = Counter(old_tokens) & Counter(new_tokens)
    return _shared_in_source_order(skeleton=old_tokens, shared=shared) != _shared_in_source_order(
        skeleton=new_tokens, shared=shared
    )


def _collect_top_level_bindings(
    tree: ast.Module | None,
    strip_docstrings: bool,
) -> dict[str, list[tuple[str, str]]]:
    """Collect an ordered per-name timeline of top-level bindings in a module.

    Walks ``tree.body`` in source order and records every top-level function,
    class, plain-name assignment/annotated assignment, non-star
    ``from ... import``, and ``import`` binding under the name it binds.

    Args:
        tree: Parsed module AST, or ``None`` when unavailable.
        strip_docstrings: Whether leading docstrings should be stripped before
            dumping function and class definitions.

    Returns:
        Mapping from bound symbol name to its ordered list of
        ``(kind, signature)`` tuples in source order, where ``kind`` is one of
        ``"func"``, ``"non_func"``, ``"from_import"``, or ``"plain_import"``.
    """
    bindings: dict[str, list[tuple[str, str]]] = {}
    if tree is None:
        return bindings

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bindings.setdefault(stmt.name, []).append((
                "func",
                _behavioral_ast_dump(tree=stmt, strip_docstrings=strip_docstrings),
            ))
        elif isinstance(stmt, ast.ClassDef):
            bindings.setdefault(stmt.name, []).append((
                "non_func",
                _behavioral_ast_dump(tree=stmt, strip_docstrings=strip_docstrings),
            ))
        elif isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets):
            dump = ast.dump(node=stmt, include_attributes=False)
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    bindings.setdefault(target.id, []).append(("non_func", dump))
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            bindings.setdefault(stmt.target.id, []).append(("non_func", ast.dump(node=stmt, include_attributes=False)))
        elif isinstance(stmt, ast.ImportFrom) and not any(alias.name == "*" for alias in stmt.names):
            for alias in stmt.names:
                bound_name = alias.asname or alias.name
                bindings.setdefault(bound_name, []).append((
                    "from_import",
                    f"{stmt.level}:{stmt.module}:{alias.name}:{alias.asname}",
                ))
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound_name = alias.asname or alias.name.split(".")[0]
                bindings.setdefault(bound_name, []).append(("plain_import", f"{alias.name}:{alias.asname}"))

    return bindings


def _scan_deleted_conftest_diff(diff_content: str) -> tuple[bool, set[int], set[str]]:
    """Scan a unified diff for file removal, deleted old lines, and deleted from-imports.

    Tracks ``in_hunk`` explicitly so ``---`` content lines inside hunks are
    counted as deletions while ``+++ /dev/null`` is only recognized in pre-hunk
    file headers.

    Args:
        diff_content: Unified diff text for a conftest.py file.

    Returns:
        Tuple ``(is_file_removed, deleted_old_lines, deleted_from_imports)``
        where ``is_file_removed`` is ``True`` when a pre-hunk header line is
        ``+++ /dev/null``, ``deleted_old_lines`` contains 1-based old-file line
        numbers of non-blank deleted lines inside hunks, and
        ``deleted_from_imports`` contains names bound by deleted top-level
        ``from ... import`` statements inside hunks.
    """
    is_file_removed = False
    deleted_old_lines: set[int] = set()
    deleted_from_imports: set[str] = set()
    pending_from_import: list[str] = []
    old_line_number = 0
    in_hunk = False

    for diff_line in _split_lines_lf(text=diff_content):
        if diff_line.startswith("diff --git "):
            in_hunk = False
            pending_from_import.clear()
            continue
        hunk_header = re.match(pattern=r"^@@ -(\d+)", string=diff_line)
        if hunk_header:
            old_line_number = int(hunk_header.group(1))
            in_hunk = True
            pending_from_import.clear()
            continue
        if not in_hunk:
            if diff_line == "+++ /dev/null":
                is_file_removed = True
            continue
        if diff_line.startswith("\\"):
            continue
        if diff_line.startswith("+"):
            pending_from_import.clear()
            continue
        if diff_line.startswith("-"):
            deleted_text = diff_line[1:]
            if deleted_text.strip():
                deleted_old_lines.add(old_line_number)
            if pending_from_import:
                if deleted_text.startswith("from "):
                    pending_from_import.clear()
                else:
                    pending_from_import.append(deleted_text)
                    if ")" in deleted_text.split("#")[0]:
                        imported_names = _extract_imported_names(line="\n".join(pending_from_import))
                        if imported_names:
                            deleted_from_imports.update(imported_names)
                        pending_from_import.clear()
            if not pending_from_import and deleted_text.startswith("from "):
                code_part = deleted_text.split("#")[0]
                if "(" in code_part and ")" not in code_part:
                    pending_from_import.append(deleted_text)
                else:
                    imported_names = _extract_imported_names(line=deleted_text)
                    if imported_names:
                        deleted_from_imports.update(imported_names)
            old_line_number += 1
        elif old_line_number > 0:
            pending_from_import.clear()
            old_line_number += 1

    return is_file_removed, deleted_old_lines, deleted_from_imports


def _is_pytest_hook_name(name: str) -> bool:
    """Return whether ``name`` is a pytest hook binding name.

    Args:
        name: Module-scope identifier to inspect.

    Returns:
        ``True`` for ``pytest_*`` hook names excluding ``pytest_plugins``.
    """
    return name.startswith("pytest_") and name != "pytest_plugins"


def _pytest_hooks_changed(
    old_tree: ast.Module | None,
    new_tree: ast.Module | None,
    strip_docstrings: bool,
) -> bool:
    """Return whether top-level ``pytest_*`` hook bindings differ between revisions.

    Compares all effective top-level bindings (function definitions, imports,
    classes, and plain-name assignments) whose bound name starts with
    ``"pytest_"`` (excluding ``pytest_plugins``, which is handled separately by
    ``_pytest_plugins_changed``).  Docstring-only edits on ``def pytest_*``
    functions are still filtered when ``strip_docstrings`` is ``True``.

    Args:
        old_tree: Parsed base conftest module, or ``None`` when unavailable.
        new_tree: Parsed new conftest module, or ``None`` when unavailable.
        strip_docstrings: Whether leading docstrings may be stripped when
            comparing hook definitions.

    Returns:
        ``True`` if any top-level ``pytest_*`` hook binding was added,
        removed, or behaviourally modified between ``old_tree`` and
        ``new_tree``.
    """

    def collect_hooks(tree: ast.Module) -> dict[str, list[tuple[str, str]]]:
        bindings = _collect_top_level_bindings(tree=tree, strip_docstrings=strip_docstrings)
        return {name: entries for name, entries in bindings.items() if _is_pytest_hook_name(name=name)}

    if old_tree is None and new_tree is None:
        return False
    if old_tree is None:
        return bool(collect_hooks(tree=new_tree)) if new_tree is not None else False
    if new_tree is None:
        return bool(collect_hooks(tree=old_tree))
    return collect_hooks(tree=old_tree) != collect_hooks(tree=new_tree)


def _extract_modified_items_from_conftest(
    changed_file: Path,
    base_branch: str,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None,
    pr_diffs_cache: dict[str, str] | None = None,
    file_status: str | None = None,
    is_checkout: bool = False,
    pr_head_ref: str | None = None,
    allow_docstring_stripping: bool = True,
    sources_cache: SourcesCache | None = None,
    check_external_docstring_readers: Callable[[], bool] | None = None,
    local_head_ref: str | None = None,
    pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    commit_exists_cache: dict[str, bool] | None = None,
    parsed_tree_cache: dict[tuple[Path, str], ast.Module | None] | None = None,
    declaring_conftests: Sequence[Path] | None = None,
    pr_base_ref: str | None = None,
) -> tuple[set[str] | None, set[str] | None]:
    """Extract modified fixtures and functions from a ``conftest.py`` or static plugin module.

    Filters out purely new functions and fixtures that did not exist in
    the base version of the file (while keeping functions that shadow an
    existing base top-level binding and child-conftest/plugin definitions that
    override an ancestor conftest or static plugin fixture), since
    non-overriding new additions cannot break existing tests.  It then drops
    the ones whose base and new ASTs are behaviourally equal, so a docstring,
    comment, or formatting edit to a fixture flags nothing; the filter is
    skipped when either version is unavailable or unparsable, when shared
    statements were reordered, or when there are unmatched non-definition
    statements (such as an added, edited, or deleted import, call, or
    control-flow block).

    Ancestor ``conftest.py`` files up to ``repo_root`` (including any
    non-ancestor declaring ``conftest.py`` files passed via
    ``declaring_conftests`` and their ancestors) and any statically declared
    in-repo ``pytest_plugins`` modules (recursively resolved for both ancestor
    conftests and, when ``pytest_plugins`` itself is unchanged, the modified
    file, while excluding ``changed_file`` itself so a modified plugin never
    indexes itself at HEAD as its own ancestor) are inspected at the pinned
    revision: via local ``git show <pr_head_ref>:<rel>`` in verified
    ``--checkout`` PR mode, via the GitHub API at ``pr_head_ref`` in remote PR
    mode, via ``git show`` at ``local_head_ref`` in local git mode, or from
    disk when ``local_head_ref`` is ``None``.  Collected names include
    registered fixtures (including ``@pytest.fixture(name=...)`` aliases),
    non-star ``from ... import`` bindings, and plain-name
    ``Assign``/``AnnAssign`` bindings.  Unreadable/unparsable or unreachable
    ancestors, dynamic/external/unreadable ``pytest_plugins``, star imports,
    and dynamic ``name=`` fixtures mark parent scope as opaque so potentially
    overriding child fixtures/imports are retained.  Modified non-fixture
    functions are also transitively expanded to same-module non-fixture callers
    via ``_expand_intra_module_callers`` (so modifying internal helper ``_a``
    called by helper ``b`` propagates ``b`` into ``modified_functions`` and
    therefore to any fixture calling ``b``) before checking scope-entry
    dependencies.  Whenever overridden or modified
    items are non-empty, ``_scope_entry_depends_on_items`` traverses a
    separated local-symbol vs cross-module fixture graph across ancestor/plugin
    trees and local base/new trees from every ``autouse`` fixture, ``pytest_*``
    hook, and dynamic-named fixture (including literal and dynamic
    ``request.getfixturevalue(...)`` calls), returning ``(None, None)`` on any
    match or unresolved opaque/imported fixture dependency.

    When ``file_status == "added"``, the new revision is still inspected for
    ``pytest_plugins``, ``autouse`` fixtures (including ``**kwargs``
    unpacking), ``pytest_*`` hooks, dynamic ``name=`` fixtures, and structural
    module-level statements, returning ``(None, None)`` if any are present or
    if the added file is unreadable/unparsable so dependent tests are flagged;
    otherwise any fixtures, ``from ... import`` bindings, or plain-name
    assignments overriding an ancestor fixture are returned (or ``(None, None)``
    if an ancestor autouse fixture, hook, or dynamic-named fixture depends on
    them).  When ``file_status == "renamed"``, returns ``(None, None)`` because
    moving a ``conftest.py`` or plugin changes fixture/hook/plugin scope.

    When diff retrieval fails (``_get_modified_function_names`` returns
    ``None``), the fallback still checks ``pytest_plugins``, ``autouse``
    fixtures, ``pytest_*`` hooks, dynamic ``name=`` fixtures, structural
    module-level changes, cross-symbol reordering, intra-module caller
    expansion, and local/ancestor/plugin scope entry dependencies before
    returning ``all_fixtures | from_import_names`` alongside any changed
    non-fixture bindings (when both revisions parse).

    On the main path, ``@pytest.fixture(name=...)`` aliases are tracked under
    their registered fixture names (while keeping the Python function name in
    ``modified_functions`` when it differs), and any modified, added, or
    removed fixture with a dynamic ``name=`` (or any dynamic-named fixture that
    transitively depends on a modified item) returns ``(None, None)``.  Changes
    to ``pytest_*`` hooks are checked on all paths.  When both revisions are
    parsed, an ordered per-name top-level binding timeline (functions, classes,
    plain-name assignments/annotated assignments, non-star ``from ... import``,
    and ``import`` statements) catches modified, deleted, shadowed, ancestor-
    overriding, and cross-kind reordered bindings: fixture names,
    ``from ... import`` bindings, and ancestor-overriding plain assignments are
    routed to ``modified_fixtures``, and non-fixture function/class/assignment
    bindings or referenced imports are routed to ``modified_functions``.  When
    the new revision is parsed, ``_expand_intra_module_callers`` transitively
    expands ``modified_functions`` to same-module non-fixture callers
    (excluding ``@pytest.fixture`` definitions so fixture impact flows through
    ``_get_affected_fixtures_helper`` and ``_scope_entry_depends_on_items``).
    If any top-level ``autouse`` fixture,
    ``pytest_*`` hook, or dynamic-named fixture in either local revision, an
    ancestor conftest, or a resolved ``pytest_plugins`` module directly or
    transitively requests or references a modified item (including literal or
    dynamic ``getfixturevalue`` calls), ``(None, None)`` is returned.  When
    only the base revision is parsed, full file removals
    (``file_status == "removed"`` or ``+++ /dev/null`` in the diff header)
    propagate every base binding, while partial pure-deletion diffs map
    non-blank deleted old-file lines onto ``old_tree.body`` statement ranges,
    propagate overlapping non-function bindings, and return ``(None, None)``
    when unattributed changes remain with missing diff content, uncovered
    deleted lines, or no attributed items.  When only the new revision is
    parsed, deleted ``from ... import`` names from the diff are combined with
    new-revision bindings when routing ``classification.modified_symbols``,
    ancestor-overriding fixtures/imports/plain assignments are added to
    ``modified_fixtures``, and unattributed changes return ``(None, None)``.
    Structural module-level changes (``pytest_plugins``, ``autouse`` fixtures,
    ``pytest_*`` hooks, star imports, module-level calls, control-flow blocks,
    attribute/subscript or unpacking assignments, cross-symbol top-level
    statement reordering, etc.) and a new revision that exists (not removed)
    but fails to parse always return ``(None, None)``.

    Both file versions are fetched once here (or reused from ``sources_cache``)
    at the pinned merge-base and head revisions and shared across fixture
    discovery, structural checks, the new-symbol filter, and the behavioural
    filter, so a conftest/plugin is analysed with at most one read per version.

    Args:
        changed_file: Path to ``conftest.py`` or static ``pytest_plugins`` module.
        base_branch: Base branch name.
        repo_root: Repository root.
        github_pr_info: GitHub PR info for API calls.
        pr_diffs_cache: Optional pre-fetched mapping of relative file paths
            to their unified diff content.
        file_status: Optional file status from GitHub PR files API
            (``"added"``, ``"modified"``, ``"removed"``, ``"renamed"``).
        is_checkout: Whether the analyzer is running in checkout mode; used for
            diff retrieval, local ``git show`` pinned ancestor/plugin reads in
            verified checkout PR mode, and diagnostic logging.  New-side source
            reads always match the diff revision (``pr_head_ref`` in PR mode or
            ``local_head_ref or "HEAD"`` via ``git show`` in local mode)
            without falling back to the local working tree.
        pr_head_ref: Optional pinned PR head commit SHA used in PR mode for
            both merge-base resolution (``_fetch_old_file_source``) and
            new-side source reads from GitHub.
        allow_docstring_stripping: Whether docstring stripping is permitted for
            this conftest/plugin (``False`` when a dependent module may inspect
            docstrings at runtime).
        sources_cache: Optional ``{"old": text, "new": text}`` cache of
            already-fetched file versions, reused and populated so callers do
            not fetch the same file twice.
        check_external_docstring_readers: Optional lazy callback returning
            ``True`` when any dependent module reads docstrings at runtime.
            Invoked only when local docstring stripping is allowed and a
            leading docstring actually changed between revisions.
        local_head_ref: Optional pinned local commit SHA; when omitted in local
            mode, ``HEAD`` is resolved once at entry so diff, merge-base, and
            ``git show`` read the same commit.
        pinned_file_cache: Optional per-run cache for
            ``_read_pinned_repo_file_with_status`` shared across conftest files
            so ancestor conftests and ``pytest_plugins`` are read at most once.
        commit_exists_cache: Optional per-run cache for ``_git_commit_exists``.
        parsed_tree_cache: Optional per-run cache of parsed AST modules for
            ancestor conftests and ``pytest_plugins`` modules.
        declaring_conftests: Optional sequence of ``conftest.py`` paths that
            declare ``changed_file`` via ``pytest_plugins`` so plugins living
            outside their declaring conftest's directory subtree still inspect
            those conftests and their ancestors.
        pr_base_ref: Optional pinned PR base commit SHA used in PR mode to
            resolve the exact merge-base commit when fetching old conftest or
            plugin revisions.

    Returns:
        Tuple of (modified_fixtures, modified_functions) containing only
        symbols that existed in the base version and were modified (plus child
        conftest/plugin bindings overriding ancestor fixtures and transitively
        reached same-module callers), or ``(None, None)``, which flags every
        depending test.  The three outcomes are:

        * the named fixtures/functions (and referenced non-function symbols,
          transitively expanded intra-module callers, or ancestor-overriding
          fixture bindings) the diff modified;
        * every fixture and ``from ... import`` name of either revision plus
          any changed non-fixture bindings (and their intra-module callers),
          when the diff failed but the new revision is readable and parsable
          and no structural/autouse/hook/dynamic-name change or dependency
          occurred;
        * ``(None, None)``, when the change is structural (``pytest_plugins``,
          ``autouse`` fixtures, ``pytest_*`` hooks, dynamic ``name=`` fixtures,
          local or ancestor scope-entry transitive or dynamic
          ``getfixturevalue`` dependencies on modified/overridden items,
          module-level calls/star imports/control-flow changes, cross-symbol
          top-level statement reordering, or other unclassifiable module-level
          changes), when a conftest/plugin is renamed (directory scope change),
          when an added conftest/plugin is unreadable/unparsable or introduces
          structural/autouse/``pytest_plugins``/``pytest_*`` hook/dynamic
          ``name=`` definitions or overrides a fixture used by an ancestor
          autouse/hook, when a new revision exists (not removed) but fails to
          parse, when unattributed changes occur with an unavailable/unparsable
          base revision or with an unavailable new revision on a partial diff
          with missing diff content, uncovered deleted lines, or no attributed
          items remaining, when the new revision is unreadable/unparsable on diff
          failure, or when neither revision can be parsed.
    """
    if github_pr_info is None and local_head_ref is None:
        local_head_ref = _resolve_local_head_sha(repo_root=repo_root)

    normalized_changed_file = _normalize_repo_path(file_path=changed_file, repo_root=repo_root)
    effective_file_status = file_status
    effective_diffs_cache = pr_diffs_cache
    if effective_file_status is None:
        inferred_diff: str | None = None
        if pr_diffs_cache is not None:
            try:
                cached_rel_path = str(changed_file.relative_to(other=repo_root))
            except ValueError:
                cached_rel_path = str(changed_file)
            inferred_diff = pr_diffs_cache.get(cached_rel_path)
        elif github_pr_info is None:
            inferred_diff = _get_diff_content(
                file_path=changed_file,
                base_branch=base_branch,
                repo_root=repo_root,
                github_pr_info=None,
                pr_diffs_cache=None,
                pr_head_ref=pr_head_ref,
                local_head_ref=local_head_ref,
            )
            if inferred_diff is not None:
                try:
                    cached_rel_path = str(changed_file.relative_to(other=repo_root))
                except ValueError:
                    cached_rel_path = str(changed_file)
                effective_diffs_cache = {cached_rel_path: inferred_diff}
        if inferred_diff is not None:
            effective_file_status = _infer_file_status_from_diff(diff_content=inferred_diff)

    if effective_file_status == "renamed":
        logger.info(
            msg="conftest.py renamed — scope changed, flagging all dependent tests",
            extra={"file": str(changed_file)},
        )
        return None, None

    ancestor_resolved_plugins: dict[str, dict[str, str]] = {}
    ancestor_fixtures, has_opaque_parent, ancestor_trees = _collect_ancestor_conftest_fixtures(
        conftest_path=changed_file,
        repo_root=repo_root,
        github_pr_info=github_pr_info,
        pr_head_ref=pr_head_ref,
        is_checkout=is_checkout,
        local_head_ref=local_head_ref,
        file_cache=pinned_file_cache,
        commit_exists_cache=commit_exists_cache,
        parsed_tree_cache=parsed_tree_cache,
        resolved_plugin_fixtures=ancestor_resolved_plugins,
        declaring_conftests=declaring_conftests,
    )

    if effective_file_status == "added":
        added_sources: SourcesCache = sources_cache if sources_cache is not None else {}
        if "new" not in added_sources:
            added_sources["new"] = _read_new_file_source(
                file_path=changed_file,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
            )
        added_tree = _parse_module(source=added_sources["new"], file_path=changed_file)
        if added_tree is None:
            logger.warning(
                msg="Added conftest is unreadable or unparsable — flagging all dependent tests",
                extra={"file": str(changed_file)},
            )
            return None, None
        if (
            _pytest_plugins_changed(old_tree=None, new_tree=added_tree)
            or _autouse_fixtures_changed(old_tree=None, new_tree=added_tree, strip_docstrings=False)
            or _pytest_hooks_changed(old_tree=None, new_tree=added_tree, strip_docstrings=False)
            or _has_structural_module_level_change(old_tree=None, new_tree=added_tree, strip_docstrings=False)
        ):
            logger.info(
                msg=(
                    "Added conftest has structural, autouse, pytest_plugins, or pytest hook "
                    "definition — flagging all dependent tests"
                ),
                extra={"file": str(changed_file)},
            )
            return None, None
        added_fixture_names: set[str] = set()
        for node in ast.walk(node=added_tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                registered_name, has_dynamic_name = _registered_fixture_name(node=node)
                if has_dynamic_name:
                    logger.info(
                        msg="Added conftest has fixture with dynamic name= — flagging all dependent tests",
                        extra={"file": str(changed_file)},
                    )
                    return None, None
                if registered_name is not None:
                    added_fixture_names.add(registered_name)
        for stmt in added_tree.body:
            if isinstance(stmt, ast.ImportFrom) and not any(alias.name == "*" for alias in stmt.names):
                for alias in stmt.names:
                    added_fixture_names.add(alias.asname or alias.name)
        added_plain_assigns = _collect_plain_assign_names(tree=added_tree)
        overridable_parent_fixtures = ancestor_fixtures | (_PYTEST_BUILTIN_FIXTURES - {"self"})
        overridden_parent_fixtures = (
            added_fixture_names | (added_plain_assigns & overridable_parent_fixtures)
            if has_opaque_parent
            else (added_fixture_names | added_plain_assigns) & overridable_parent_fixtures
        )
        if overridden_parent_fixtures:
            if _scope_entry_depends_on_items(
                ancestor_trees=ancestor_trees,
                local_trees=[added_tree],
                modified_fixtures=overridden_parent_fixtures,
                modified_functions=set(),
                has_opaque_parent=has_opaque_parent,
                resolved_plugin_fixtures=ancestor_resolved_plugins,
            ):
                logger.info(
                    msg=(
                        "Ancestor autouse fixture, pytest hook, or dynamic fixture depends on "
                        "overridden conftest fixture — flagging all dependent tests"
                    ),
                    extra={"file": str(changed_file)},
                )
                return None, None
            return overridden_parent_fixtures, set()
        return set(), set()

    modified_fixtures: set[str] = set()
    modified_functions: set[str] = set()

    try:
        # One read per version, reused by every filter below.  A version that
        # cannot exist for this file status is not fetched at all.
        sources: SourcesCache = sources_cache if sources_cache is not None else {}
        if "old" not in sources:
            sources["old"] = (
                None
                if effective_file_status == "added"
                else _fetch_old_file_source(
                    file_path=changed_file,
                    base_branch=base_branch,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    local_head_ref=local_head_ref,
                    pr_base_ref=pr_base_ref,
                )
            )
        if "new" not in sources:
            sources["new"] = (
                None
                if effective_file_status == "removed"
                else _read_new_file_source(
                    file_path=changed_file,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                )
            )

        # Collect fixtures from both versions: a deleted fixture, or one whose
        # ``@pytest.fixture`` decorator was removed, would otherwise classify as
        # a plain function or vanish from ``all_fixtures``.
        new_tree = _parse_module(source=sources["new"], file_path=changed_file)
        old_tree = _parse_module(source=sources["old"], file_path=changed_file)
        parsed_new_source = new_tree is not None
        parsed_any_source = parsed_new_source or old_tree is not None

        all_fixtures: set[str] = set()
        fixture_name_by_func: dict[str, set[str]] = {}
        dynamic_fixture_funcs: set[str] = set()
        for tree in (new_tree, old_tree):
            if tree is None:
                continue
            for node in ast.walk(node=tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    registered_name, has_dynamic_name = _registered_fixture_name(node=node)
                    if has_dynamic_name:
                        dynamic_fixture_funcs.add(node.name)
                    if registered_name is not None:
                        all_fixtures.add(registered_name)
                        fixture_name_by_func.setdefault(node.name, set()).add(registered_name)

        # Get modified function names
        modified_function_names = _get_modified_function_names(
            file_path=changed_file,
            base_branch=base_branch,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_diffs_cache=effective_diffs_cache,
            is_checkout=is_checkout,
            new_tree=new_tree,
            old_tree=old_tree,
            pr_head_ref=pr_head_ref,
            local_head_ref=local_head_ref,
        )

        strip_docstrings = _resolve_strip_docstrings(
            old_module=old_tree,
            new_module=new_tree,
            allow_docstring_stripping=allow_docstring_stripping,
            check_external_docstring_readers=check_external_docstring_readers,
        )

        # None means diff retrieval failed — fall back conservatively
        if modified_function_names is None:
            if not parsed_new_source:
                # Without a parsable new revision the diff failure cannot be
                # recovered from: signal a structural change instead of
                # pretending nothing was modified.
                logger.info(
                    msg="No conftest diff or unparsable new revision — flagging all dependent tests",
                    extra={"file": str(changed_file)},
                )
                return None, None
            fallback_old_bindings = _collect_top_level_bindings(tree=old_tree, strip_docstrings=strip_docstrings)
            fallback_new_bindings = _collect_top_level_bindings(tree=new_tree, strip_docstrings=strip_docstrings)
            changed_bindings: set[str] = set()
            fallback_changed_plain_imports: set[str] = set()
            if old_tree is not None and new_tree is not None:
                for binding_name in set(fallback_old_bindings) | set(fallback_new_bindings):
                    old_entries = fallback_old_bindings.get(binding_name, [])
                    new_entries = fallback_new_bindings.get(binding_name, [])
                    if old_entries != new_entries:
                        changed_bindings.add(binding_name)
                        old_plain_entries = [entry for entry in old_entries if entry[0] == "plain_import"]
                        new_plain_entries = [entry for entry in new_entries if entry[0] == "plain_import"]
                        if old_plain_entries != new_plain_entries:
                            fallback_changed_plain_imports.add(binding_name)
            else:
                fallback_changed_plain_imports = {
                    binding_name
                    for binding_name, entries in fallback_new_bindings.items()
                    if any(kind == "plain_import" for kind, _ in entries)
                }
            fallback_from_imports = {
                binding_name
                for bindings in (fallback_old_bindings, fallback_new_bindings)
                for binding_name, entries in bindings.items()
                if any(kind == "from_import" for kind, _ in entries)
            }
            fallback_fixtures = all_fixtures | fallback_from_imports
            fallback_functions = {name for name in changed_bindings if name not in all_fixtures}
            has_fallback_structural_change = (
                _pytest_plugins_changed(old_tree=old_tree, new_tree=new_tree)
                or _autouse_fixtures_changed(
                    old_tree=old_tree,
                    new_tree=new_tree,
                    strip_docstrings=strip_docstrings,
                )
                or _pytest_hooks_changed(
                    old_tree=old_tree,
                    new_tree=new_tree,
                    strip_docstrings=strip_docstrings,
                )
                or _has_structural_module_level_change(
                    old_tree=old_tree,
                    new_tree=new_tree,
                    strip_docstrings=strip_docstrings,
                )
                or (
                    old_tree is not None
                    and new_tree is not None
                    and _cross_symbol_order_changed(
                        old_tree=old_tree,
                        new_tree=new_tree,
                        strip_docstrings=strip_docstrings,
                    )
                )
                or bool(dynamic_fixture_funcs)
                or (not fallback_fixtures and not fallback_functions)
            )
            if not has_fallback_structural_change:
                fixture_func_names = set(fixture_name_by_func) | all_fixtures
                fallback_plain_import_seeds = fallback_changed_plain_imports - fixture_func_names
                expansion_seeds = (
                    fallback_functions | (fallback_fixtures - fixture_func_names) | fallback_plain_import_seeds
                )
                if new_tree is not None and expansion_seeds:
                    expanded_fallback, _ = _expand_intra_module_callers(
                        new_module=new_tree,
                        modified_symbols=expansion_seeds,
                        excluded_symbols=fixture_func_names - expansion_seeds,
                        modified_members={},
                        class_members_map={},
                        allow_member_narrowing=False,
                    )
                    fallback_functions.update(
                        expanded_fallback
                        - fixture_func_names
                        - (fallback_fixtures - fallback_functions)
                        - (fallback_plain_import_seeds - fallback_functions)
                    )
                self_plugin_trees, _, has_opaque_self_plugins, self_resolved_plugins = (
                    _resolve_static_pytest_plugins_from_trees(
                        trees=[old_tree, new_tree],
                        repo_root=repo_root,
                        github_pr_info=github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=is_checkout,
                        local_head_ref=local_head_ref,
                        file_cache=pinned_file_cache,
                        commit_exists_cache=commit_exists_cache,
                        parsed_tree_cache=parsed_tree_cache,
                        exclude_paths={normalized_changed_file},
                    )
                )
                fallback_resolved_plugins: dict[str, dict[str, str]] = {
                    module_name: dict(fixture_attr_map)
                    for module_name, fixture_attr_map in ancestor_resolved_plugins.items()
                }
                for module_name, fixture_attr_map in self_resolved_plugins.items():
                    fallback_resolved_plugins.setdefault(module_name, {}).update(fixture_attr_map)
                has_fallback_structural_change = _scope_entry_depends_on_items(
                    ancestor_trees=[*ancestor_trees, *self_plugin_trees],
                    local_trees=[old_tree, new_tree],
                    modified_fixtures=fallback_fixtures,
                    modified_functions=fallback_functions,
                    has_opaque_parent=has_opaque_parent or has_opaque_self_plugins,
                    resolved_plugin_fixtures=fallback_resolved_plugins,
                )
            if has_fallback_structural_change:
                logger.info(
                    msg=(
                        "Structural or non-fixture conftest change with unavailable diff — flagging all dependent tests"
                    ),
                    extra={"file": str(changed_file)},
                )
                return None, None
            return fallback_fixtures, fallback_functions

        if not parsed_any_source:
            # Without a parsed revision a modified name cannot be told apart
            # from a plain function — and an empty name set (module-level edit,
            # or a pure deletion) says nothing either.  Either way, flag every
            # dependent test.
            logger.info(
                msg="No parsable conftest revision — flagging all dependent tests",
                extra={"file": str(changed_file)},
            )
            return None, None
        if sources["new"] is not None and new_tree is None and effective_file_status != "removed":
            logger.info(
                msg="New conftest revision failed to parse — flagging all dependent tests",
                extra={"file": str(changed_file)},
            )
            return None, None

        # Check for critical module-level variables (e.g., pytest_plugins)
        # that affect pytest's fixture/plugin loading and are invisible
        # to function-level diff tracking.
        classification = _extract_modified_symbols(
            file_path=changed_file,
            base_branch=base_branch,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_diffs_cache=effective_diffs_cache,
            file_status=effective_file_status,
            is_checkout=is_checkout,
            pr_head_ref=pr_head_ref,
            sources_cache=sources,
            allow_docstring_stripping=strip_docstrings,
            local_head_ref=local_head_ref,
            pr_base_ref=pr_base_ref,
        )
        if classification is None:
            # Symbol classification failed (unmapped module-level edit, unreadable/unparsable
            # new revision, or missing diff), so a structural change cannot be excluded.
            logger.info(
                msg="Conftest symbols unclassifiable (structural or unparsable change) — flagging all dependent tests",
                extra={"file": str(changed_file)},
            )
            return None, None
        if "pytest_plugins" in (
            classification.modified_symbols | classification.new_symbols
        ) or _pytest_plugins_changed(
            old_tree=old_tree,
            new_tree=new_tree,
        ):
            # pytest_plugins controls plugin/fixture loading — signal to caller
            # that ALL tests depending on this conftest should be flagged.
            # Return None to indicate structural change (distinct from empty set
            # which means "no impact").
            logger.info(
                msg="pytest_plugins modified in conftest — structural change",
                extra={"file": str(changed_file)},
            )
            return None, None
        if _autouse_fixtures_changed(
            old_tree=old_tree,
            new_tree=new_tree,
            strip_docstrings=strip_docstrings,
        ):
            logger.info(
                msg="Autouse fixture added, removed, or modified in conftest — flagging all dependent tests",
                extra={"file": str(changed_file)},
            )
            return None, None
        if _pytest_hooks_changed(
            old_tree=old_tree,
            new_tree=new_tree,
            strip_docstrings=strip_docstrings,
        ):
            logger.info(
                msg="Pytest hook added, removed, or modified in conftest — flagging all dependent tests",
                extra={"file": str(changed_file)},
            )
            return None, None
        if _has_structural_module_level_change(
            old_tree=old_tree,
            new_tree=new_tree,
            strip_docstrings=strip_docstrings,
        ):
            logger.info(
                msg="Structural module-level change in conftest — flagging all dependent tests",
                extra={"file": str(changed_file)},
            )
            return None, None
        if (
            old_tree is not None
            and new_tree is not None
            and _cross_symbol_order_changed(
                old_tree=old_tree,
                new_tree=new_tree,
                strip_docstrings=strip_docstrings,
            )
        ):
            logger.info(
                msg="Top-level statement order changed in conftest — flagging all dependent tests",
                extra={"file": str(changed_file)},
            )
            return None, None

        self_plugin_trees, self_plugin_fixtures, has_opaque_self_plugins, self_resolved_plugins = (
            _resolve_static_pytest_plugins_from_trees(
                trees=[old_tree, new_tree],
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                file_cache=pinned_file_cache,
                commit_exists_cache=commit_exists_cache,
                parsed_tree_cache=parsed_tree_cache,
                exclude_paths={normalized_changed_file},
            )
        )
        scope_ancestor_trees = [*ancestor_trees, *self_plugin_trees]
        scope_resolved_plugins: dict[str, dict[str, str]] = {
            module_name: dict(fixture_attr_map) for module_name, fixture_attr_map in ancestor_resolved_plugins.items()
        }
        for module_name, fixture_attr_map in self_resolved_plugins.items():
            scope_resolved_plugins.setdefault(module_name, {}).update(fixture_attr_map)
        ancestor_fixtures = ancestor_fixtures | self_plugin_fixtures
        has_opaque_parent = has_opaque_parent or has_opaque_self_plugins
        overridable_parent_fixtures = ancestor_fixtures | (_PYTEST_BUILTIN_FIXTURES - {"self"})

        old_bindings = _collect_top_level_bindings(tree=old_tree, strip_docstrings=strip_docstrings)
        new_bindings = _collect_top_level_bindings(tree=new_tree, strip_docstrings=strip_docstrings)
        old_bound_names = (
            {name for stmt in old_tree.body for name in _bound_names_in_scope(statement=stmt)}
            if old_tree is not None
            else set()
        )
        old_has_star_import = "*" in old_bound_names
        old_from_imports = {
            name for name, entries in old_bindings.items() if any(kind == "from_import" for kind, _ in entries)
        }
        new_from_imports = {
            name for name, entries in new_bindings.items() if any(kind == "from_import" for kind, _ in entries)
        }
        new_plain_imports = {
            name for name, entries in new_bindings.items() if any(kind == "plain_import" for kind, _ in entries)
        }
        local_non_function_defs = {
            name
            for bindings in (old_bindings, new_bindings)
            for name, entries in bindings.items()
            if any(kind == "non_func" for kind, _ in entries)
        }

        overriding_fixture_funcs = (
            set(fixture_name_by_func)
            if has_opaque_parent
            else {
                func_name
                for func_name, registered_names in fixture_name_by_func.items()
                if registered_names & overridable_parent_fixtures
            }
        )
        overriding_from_imports = (
            new_from_imports if has_opaque_parent else (new_from_imports & overridable_parent_fixtures)
        )
        overriding_non_func_names = _collect_plain_assign_names(tree=new_tree) & overridable_parent_fixtures

        # Filter out purely new functions/fixtures (additive-change detection),
        # then drop the ones whose only changes are non-behavioural
        # (docstrings, comments, formatting): neither can affect depending tests.
        # Newly added fixtures overriding an ancestor conftest fixture are kept.
        if modified_function_names:
            old_source = sources["old"]
            old_symbol_map = None
            if old_source is not None:
                try:
                    old_symbol_map = _build_line_to_symbol_map(source=old_source)
                except (SyntaxError, ValueError) as exc:
                    logger.warning(
                        msg="Failed to parse base version of conftest",
                        extra={"file": str(changed_file), "error": str(exc)},
                    )
            if old_symbol_map is not None and not old_has_star_import:
                old_symbols = (
                    {symbol_name for _, _, symbol_name in old_symbol_map.top_level}
                    | set(old_bindings)
                    | old_bound_names
                    | overriding_fixture_funcs
                    | overriding_from_imports
                    | overriding_non_func_names
                )
                modified_function_names = {name for name in modified_function_names if name in old_symbols}

            modified_function_names = _drop_non_behavioral_conftest_items(
                names=modified_function_names,
                old_source=old_source,
                new_source=sources["new"],
                file_path=changed_file,
                allow_docstring_stripping=strip_docstrings,
            )

        if dynamic_fixture_funcs and (
            bool(modified_function_names & dynamic_fixture_funcs)
            or bool((classification.modified_symbols | classification.new_symbols) & dynamic_fixture_funcs)
            or (
                old_tree is not None
                and new_tree is not None
                and any(
                    old_bindings.get(func_name, []) != new_bindings.get(func_name, [])
                    for func_name in dynamic_fixture_funcs
                )
            )
        ):
            logger.info(
                msg="Modified or added fixture has dynamic name= argument — flagging all dependent tests",
                extra={"file": str(changed_file)},
            )
            return None, None

        # Classify modified functions and fixtures
        for func_name in modified_function_names:
            if func_name in fixture_name_by_func:
                registered_names = fixture_name_by_func[func_name]
                modified_fixtures.update(registered_names)
                if any(registered_name != func_name for registered_name in registered_names):
                    modified_functions.add(func_name)
                continue
            if (
                func_name in all_fixtures
                or func_name in old_from_imports
                or old_has_star_import
                or (old_tree is None and func_name in new_from_imports)
            ):
                modified_fixtures.add(func_name)
            if func_name not in all_fixtures:
                modified_functions.add(func_name)

        # Propagate top-level binding modifications, deletions, and cross-kind
        # reorderings (functions, classes, plain-name assignments, and imports)
        # so dependent tests and fixtures are flagged.
        all_function_names: set[str] = set()
        referenced_in_functions: set[str] = set()
        for tree in (old_tree, new_tree):
            if tree is None:
                continue
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    all_function_names.add(node.name)
                    referenced_in_functions.update(_collect_function_symbol_references(func_node=node))

        changed_plain_imports: set[str] = set()
        if old_tree is not None and new_tree is not None:
            for name in set(old_bindings) | set(new_bindings):
                is_parent_fixture_override = (
                    name in overriding_fixture_funcs
                    or name in overriding_from_imports
                    or name in overriding_non_func_names
                )
                if not old_has_star_import and name not in old_bound_names and not is_parent_fixture_override:
                    continue
                old_entries = old_bindings.get(name, [])
                new_entries = new_bindings.get(name, [])
                if old_entries != new_entries:
                    kinds = {kind for kind, _ in old_entries} | {kind for kind, _ in new_entries}
                    old_plain_entries = [entry for entry in old_entries if entry[0] == "plain_import"]
                    new_plain_entries = [entry for entry in new_entries if entry[0] == "plain_import"]
                    if (
                        old_plain_entries != new_plain_entries
                        and name not in fixture_name_by_func
                        and name not in all_fixtures
                    ):
                        changed_plain_imports.add(name)
                    if name in fixture_name_by_func:
                        registered_names = fixture_name_by_func[name]
                        modified_fixtures.update(registered_names)
                        if any(registered_name != name for registered_name in registered_names):
                            modified_functions.add(name)
                    elif (
                        name in all_fixtures
                        or "from_import" in kinds
                        or old_has_star_import
                        or name in overriding_non_func_names
                    ):
                        modified_fixtures.add(name)
                    if (
                        name not in fixture_name_by_func
                        and name not in all_fixtures
                        and (
                            (bool(kinds & {"non_func", "func"}) and bool(old_entries))
                            or name in referenced_in_functions
                            or old_has_star_import
                            or (not old_entries and not is_parent_fixture_override)
                        )
                    ):
                        modified_functions.add(name)
        elif old_tree is not None and new_tree is None:
            diff_content = _get_diff_content(
                file_path=changed_file,
                base_branch=base_branch,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_diffs_cache=effective_diffs_cache,
                pr_head_ref=pr_head_ref,
                local_head_ref=local_head_ref,
            )
            is_file_removed, deleted_old_lines, _ = (
                _scan_deleted_conftest_diff(diff_content=diff_content)
                if diff_content is not None
                else (False, set(), set())
            )
            is_removed_conftest = effective_file_status == "removed" or is_file_removed

            if is_removed_conftest:
                if dynamic_fixture_funcs:
                    logger.info(
                        msg="Removed conftest contains fixture with dynamic name= — flagging all dependent tests",
                        extra={"file": str(changed_file)},
                    )
                    return None, None
                for name, entries in old_bindings.items():
                    kinds = {kind for kind, _ in entries}
                    if name in fixture_name_by_func:
                        registered_names = fixture_name_by_func[name]
                        modified_fixtures.update(registered_names)
                        if any(registered_name != name for registered_name in registered_names):
                            modified_functions.add(name)
                    elif name in all_fixtures or "from_import" in kinds:
                        modified_fixtures.add(name)
                    if (
                        name not in fixture_name_by_func
                        and name not in all_fixtures
                        and (bool(kinds & {"non_func", "func"}) or name in referenced_in_functions)
                    ):
                        modified_functions.add(name)
            else:
                covered_lines: set[int] = set()
                for stmt_index, stmt in enumerate(old_tree.body):
                    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.decorator_list:
                        start_line = min(decorator.lineno for decorator in stmt.decorator_list)
                    else:
                        start_line = stmt.lineno
                    end_line = stmt.end_lineno or stmt.lineno
                    if not any(start_line <= line_number <= end_line for line_number in deleted_old_lines):
                        continue

                    if _is_bare_string_statement(statement=stmt) and (stmt_index > 0 or strip_docstrings):
                        covered_lines.update(range(start_line, end_line + 1))
                    elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        covered_lines.update(range(start_line, end_line + 1))
                    elif isinstance(stmt, ast.ClassDef):
                        covered_lines.update(range(start_line, end_line + 1))
                        if stmt.name in all_fixtures or stmt.name in old_from_imports:
                            modified_fixtures.add(stmt.name)
                        if stmt.name not in all_fixtures:
                            modified_functions.add(stmt.name)
                    elif isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets):
                        covered_lines.update(range(start_line, end_line + 1))
                        for target in stmt.targets:
                            if isinstance(target, ast.Name):
                                if target.id in all_fixtures or target.id in old_from_imports:
                                    modified_fixtures.add(target.id)
                                if target.id not in all_fixtures:
                                    modified_functions.add(target.id)
                    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                        covered_lines.update(range(start_line, end_line + 1))
                        if stmt.target.id in all_fixtures or stmt.target.id in old_from_imports:
                            modified_fixtures.add(stmt.target.id)
                        if stmt.target.id not in all_fixtures:
                            modified_functions.add(stmt.target.id)
                    elif isinstance(stmt, ast.ImportFrom) and not any(alias.name == "*" for alias in stmt.names):
                        covered_lines.update(range(start_line, end_line + 1))
                        for alias in stmt.names:
                            bound_name = alias.asname or alias.name
                            modified_fixtures.add(bound_name)
                            if bound_name not in all_fixtures and bound_name in referenced_in_functions:
                                modified_functions.add(bound_name)
                    elif isinstance(stmt, ast.Import):
                        covered_lines.update(range(start_line, end_line + 1))
                        for alias in stmt.names:
                            bound_name = alias.asname or alias.name.split(".")[0]
                            if bound_name in all_fixtures or bound_name in old_from_imports:
                                modified_fixtures.add(bound_name)
                            if bound_name not in all_fixtures and bound_name in referenced_in_functions:
                                modified_functions.add(bound_name)

                if classification.has_unattributed_changes and (
                    diff_content is None
                    or bool(deleted_old_lines - covered_lines)
                    or (not modified_fixtures and not modified_functions)
                ):
                    logger.info(
                        msg="Unattributed structural change in conftest — flagging all dependent tests",
                        extra={"file": str(changed_file)},
                    )
                    return None, None
        else:
            diff_content = _get_diff_content(
                file_path=changed_file,
                base_branch=base_branch,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_diffs_cache=effective_diffs_cache,
                pr_head_ref=pr_head_ref,
                local_head_ref=local_head_ref,
            )
            _, _, deleted_from_imports = (
                _scan_deleted_conftest_diff(diff_content=diff_content)
                if diff_content is not None
                else (False, set(), set())
            )
            from_imported_names = old_from_imports | new_from_imports | deleted_from_imports

            for symbol in classification.modified_symbols:
                if (
                    symbol in all_function_names
                    and symbol not in local_non_function_defs
                    and symbol not in from_imported_names
                ):
                    continue
                if (
                    symbol in all_fixtures
                    or symbol in from_imported_names
                    or (symbol not in local_non_function_defs and symbol not in new_plain_imports)
                ):
                    modified_fixtures.add(symbol)
                if symbol not in all_fixtures and (
                    symbol in local_non_function_defs or symbol in referenced_in_functions
                ):
                    modified_functions.add(symbol)
                if symbol in new_plain_imports and symbol not in fixture_name_by_func and symbol not in all_fixtures:
                    changed_plain_imports.add(symbol)

            for func_name in overriding_fixture_funcs:
                modified_fixtures.update(fixture_name_by_func.get(func_name, set()))
            modified_fixtures.update(overriding_from_imports)
            modified_fixtures.update(overriding_non_func_names)

            if classification.has_unattributed_changes:
                logger.info(
                    msg="Unattributed change in conftest without base revision — flagging all dependent tests",
                    extra={"file": str(changed_file)},
                )
                return None, None

        fixture_func_names = set(fixture_name_by_func) | all_fixtures
        plain_import_seeds = changed_plain_imports - fixture_func_names
        expansion_seeds = modified_functions | (modified_fixtures - fixture_func_names) | plain_import_seeds
        if new_tree is not None and expansion_seeds:
            excluded_expansion_symbols = (classification.new_symbols | fixture_func_names) - expansion_seeds
            expanded_function_callers, _ = _expand_intra_module_callers(
                new_module=new_tree,
                modified_symbols=expansion_seeds,
                excluded_symbols=excluded_expansion_symbols,
                modified_members={},
                class_members_map={},
                allow_member_narrowing=False,
            )
            modified_functions.update(
                expanded_function_callers
                - fixture_func_names
                - (modified_fixtures - modified_functions)
                - (plain_import_seeds - modified_functions)
            )

        if _scope_entry_depends_on_items(
            ancestor_trees=scope_ancestor_trees,
            local_trees=[old_tree, new_tree],
            modified_fixtures=modified_fixtures,
            modified_functions=modified_functions,
            has_opaque_parent=has_opaque_parent,
            resolved_plugin_fixtures=scope_resolved_plugins,
        ):
            logger.info(
                msg=(
                    "Autouse fixture, pytest hook, or dynamic fixture depends on modified conftest "
                    "item — flagging all dependent tests"
                ),
                extra={"file": str(changed_file)},
            )
            return None, None

    except (SyntaxError, UnicodeDecodeError, OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        logger.info(
            msg="Error extracting modified items from conftest", extra={"file": str(changed_file), "error": str(exc)}
        )

    return modified_fixtures, modified_functions


def _is_fixture_decorator_standalone(decorator: ast.AST) -> bool:
    """Check if an AST decorator node represents @pytest.fixture."""
    if isinstance(decorator, ast.Name):
        return decorator.id == "fixture"
    elif isinstance(decorator, ast.Attribute):
        return isinstance(decorator.value, ast.Name) and decorator.value.id == "pytest" and decorator.attr == "fixture"
    elif isinstance(decorator, ast.Call):
        return _is_fixture_decorator_standalone(decorator=decorator.func)
    return False


def _is_pytest_hookimpl_decorator(decorator: ast.AST) -> bool:
    """Check if an AST decorator node represents ``@pytest.hookimpl`` or ``@hookimpl``."""
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(target, ast.Name):
        return target.id == "hookimpl"
    if isinstance(target, ast.Attribute):
        return isinstance(target.value, ast.Name) and target.value.id == "pytest" and target.attr == "hookimpl"
    return False


def _is_autouse_fixture_decorator(decorator: ast.AST) -> bool:
    """Return whether a decorator configures an autouse ``@pytest.fixture``.

    Treats ``autouse=True``, non-constant expressions (e.g. ``autouse=FLAG``),
    and ``**kwargs`` unpacking (``keyword.arg is None``, e.g.
    ``@pytest.fixture(**OPTS)``) conservatively as potentially autouse, while
    an explicit falsy constant such as ``autouse=False`` is not.

    Args:
        decorator: AST decorator node attached to a function definition.

    Returns:
        ``True`` if the decorator is (or may be) an autouse pytest fixture
        decorator.
    """
    if not isinstance(decorator, ast.Call) or not _is_fixture_decorator_standalone(decorator=decorator):
        return False
    return any(
        keyword.arg is None
        or (keyword.arg == "autouse" and not (isinstance(keyword.value, ast.Constant) and not keyword.value.value))
        for keyword in decorator.keywords
    )


def _registered_fixture_name(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str | None, bool]:
    """Return the pytest-registered fixture name and whether ``name=`` is dynamic.

    Inspects ``node.decorator_list`` for ``@pytest.fixture`` / ``@fixture``.
    Returns ``(explicit_name, False)`` when a string constant ``name="..."`` is
    passed, ``(node.name, False)`` when no explicit name (or ``name=None``) is
    passed, ``(explicit_name or node.name, True)`` when ``name=`` is a
    non-constant expression or ``**kwargs`` unpacking is present, and
    ``(None, False)`` when ``node`` is not a fixture.

    Args:
        node: Function or async function AST node.

    Returns:
        Tuple ``(registered_name, has_dynamic_name)``.
    """
    for decorator in node.decorator_list:
        if not _is_fixture_decorator_standalone(decorator=decorator):
            continue
        if isinstance(decorator, ast.Call):
            has_dynamic_name = False
            explicit_name: str | None = None
            for keyword in decorator.keywords:
                if keyword.arg is None:
                    has_dynamic_name = True
                elif keyword.arg == "name":
                    if isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                        explicit_name = keyword.value.value
                    elif isinstance(keyword.value, ast.Constant) and keyword.value.value is None:
                        explicit_name = None
                    else:
                        has_dynamic_name = True
            if has_dynamic_name:
                return explicit_name or node.name, True
            return explicit_name if explicit_name is not None else node.name, False
        return node.name, False
    return None, False


def _collect_getfixturevalue_requests(node: ast.AST) -> tuple[set[str], bool]:
    """Collect fixture names requested via ``*.getfixturevalue(...)`` calls.

    Args:
        node: AST node to walk.

    Returns:
        Tuple ``(literal_names, has_dynamic)`` where ``literal_names`` holds
        string constants passed as ``args[0]`` or ``argname=...``, and
        ``has_dynamic`` is ``True`` if any call uses a non-literal, starred, or
        missing fixture name.
    """
    literal_names: set[str] = set()
    has_dynamic = False
    for child in ast.walk(node=node):
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == "getfixturevalue"
        ):
            target_arg: ast.expr | None = None
            if child.args:
                if isinstance(child.args[0], ast.Starred):
                    has_dynamic = True
                    continue
                target_arg = child.args[0]
            else:
                for keyword in child.keywords:
                    if keyword.arg is None:
                        has_dynamic = True
                        break
                    if keyword.arg == "argname":
                        target_arg = keyword.value
                        break
            if target_arg is not None and isinstance(target_arg, ast.Constant) and isinstance(target_arg.value, str):
                literal_names.add(target_arg.value)
            else:
                has_dynamic = True
    return literal_names, has_dynamic


def _collect_plain_assign_names(tree: ast.Module | None) -> set[str]:
    """Collect top-level plain-name ``Assign`` and ``AnnAssign`` target names.

    Args:
        tree: Parsed module AST, or ``None`` when unavailable.

    Returns:
        Set of target identifier names bound by plain-name top-level
        assignments or annotated assignments.
    """
    names: set[str] = set()
    if tree is None:
        return names
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    return names


def _is_git_missing_path_error(stderr: str) -> bool:
    """Return whether ``git show`` stderr indicates the path is absent in the revision.

    Args:
        stderr: Captured stderr text from ``git show``.

    Returns:
        ``True`` when git reports the path does not exist in the target revision.
    """
    lowered = stderr.lower()
    return "does not exist in" in lowered or "exists on disk, but not in" in lowered


def _extract_static_pytest_plugins(tree: ast.Module) -> tuple[list[str], bool]:
    """Extract statically declared ``pytest_plugins`` module names from a module AST.

    Inspects top-level statements whose bound/mutated names include
    ``pytest_plugins`` as well as in-scope method calls on ``pytest_plugins``
    (such as ``pytest_plugins.append(...)``).  Static declarations are plain
    single-target ``Assign`` or valued ``AnnAssign`` statements whose value is
    a string constant or a list/tuple of string constants.

    Args:
        tree: Parsed module AST to inspect.

    Returns:
        Tuple ``(plugin_modules, is_dynamic)``.  Returns the collected module
        strings and ``False`` when every ``pytest_plugins`` statement is
        static; otherwise returns ``([], True)``.
    """
    plugin_modules: list[str] = []
    for stmt in tree.body:
        if "pytest_plugins" in _bound_names_in_scope(statement=stmt):
            value: ast.expr | None = None
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id == "pytest_plugins"
            ):
                value = stmt.value
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id == "pytest_plugins"
                and stmt.value is not None
            ):
                value = stmt.value
            else:
                return [], True

            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                plugin_modules.append(value.value)
            elif isinstance(value, (ast.List, ast.Tuple)):
                for element in value.elts:
                    if isinstance(element, ast.Constant) and isinstance(element.value, str):
                        plugin_modules.append(element.value)
                    else:
                        return [], True
            else:
                return [], True
        else:
            for scope_node in _iter_scope_nodes(node=stmt):
                if (
                    isinstance(scope_node, ast.Call)
                    and isinstance(scope_node.func, ast.Attribute)
                    and isinstance(scope_node.func.value, ast.Name)
                    and scope_node.func.value.id == "pytest_plugins"
                ):
                    return [], True
    return plugin_modules, False


def _read_pinned_repo_file_with_status(
    file_path: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    commit_exists_cache: dict[str, bool] | None = None,
    file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
) -> tuple[str | None, bool]:
    """Read a repository file at the pinned revision and distinguish absence from errors.

    Uses local ``git show <pr_head_ref>:<rel>`` in verified ``--checkout`` PR
    mode (avoiding GitHub API calls), GitHub API in remote PR mode, local
    ``git show <local_head_ref>:<rel>`` in local git mode, and direct disk read
    in non-git mode.  Verifies across all three backends that the target is a
    regular file (rejecting committed git symlinks via ``git ls-tree``,
    non-``"file"`` GitHub Contents API entries, and disk symlinks) by returning
    ``(None, False)`` so symlink target text is never parsed as Python source.
    Before classifying a ``git show`` failure matching
    ``_is_git_missing_path_error`` as absent, verifies via
    ``_git_commit_exists`` that the target commit exists locally; if not,
    fails closed by returning ``(None, False)``.

    Args:
        file_path: Repository file path to read.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API-based reads.
        pr_head_ref: Optional pinned PR head commit SHA used in PR mode.
        is_checkout: Whether the analyzer is running in verified ``--checkout``
            mode where local git contains ``pr_head_ref``.
        local_head_ref: Optional pinned local commit SHA for ``git show`` reads.
        commit_exists_cache: Optional per-run cache mapping git ref strings to
            ``_git_commit_exists`` results.
        file_cache: Optional per-run cache mapping ``(cache_key, file_path)`` to
            ``(source, is_not_found)`` results.

    Returns:
        Tuple ``(source, is_not_found)``.  ``source`` is the file text on
        success, or ``None`` when absent or unreadable.  ``is_not_found`` is
        ``True`` only when the file was confirmed absent at the pinned revision.
    """
    git_ref: str | None = None
    use_github_api = False
    if github_pr_info is not None:
        if pr_head_ref is None:
            logger.warning(
                msg="PR head ref unavailable for pinned repo read — treating parent fixture scope as opaque",
                extra={"file": str(file_path), "is_checkout": is_checkout},
            )
            return None, False
        if is_checkout:
            git_ref = pr_head_ref
            cache_key = f"git:{git_ref}"
        else:
            use_github_api = True
            cache_key = f"github:{github_pr_info['repo']}:{pr_head_ref}"
    elif local_head_ref is not None:
        git_ref = local_head_ref
        cache_key = f"git:{git_ref}"
    else:
        cache_key = "disk"

    cache_entry = (cache_key, file_path)
    if file_cache is not None and cache_entry in file_cache:
        return file_cache[cache_entry]

    result: tuple[str | None, bool]
    if use_github_api and github_pr_info is not None and pr_head_ref is not None:
        source, is_not_found = _fetch_file_at_ref_with_status(
            file_path=file_path,
            repo_root=repo_root,
            repo=github_pr_info["repo"],
            ref=pr_head_ref,
            token=github_pr_info.get("token"),
        )
        if source is None and not is_not_found:
            logger.warning(
                msg="Failed to fetch pinned repo file from GitHub — treating parent fixture scope as opaque",
                extra={"file": str(file_path), "ref": pr_head_ref, "is_checkout": is_checkout},
            )
        result = (source, is_not_found)
    elif git_ref is not None:
        relative_path = _format_repo_relative_path(file_path=file_path, repo_root=repo_root)
        try:
            succeeded, stdout, stderr = run_command(
                command=["git", "show", f"{git_ref}:{relative_path}"],
                verify_stderr=False,
                timeout=10,
                check=False,
                log_errors=False,
                cwd=repo_root,
                encoding="utf-8",
            )
        except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:
            logger.warning(
                msg="Error running git show for pinned repo file — treating parent fixture scope as opaque",
                extra={"file": relative_path, "ref": git_ref, "error": str(exc)},
            )
            result = (None, False)
        else:
            if succeeded:
                if _is_git_regular_file_entry(
                    repo_root=repo_root,
                    ref=git_ref,
                    relative_path=relative_path,
                ):
                    result = (stdout, False)
                else:
                    logger.warning(
                        msg="Pinned git path is not a regular file (e.g. symlink) — treating parent fixture scope as opaque",
                        extra={"file": relative_path, "ref": git_ref},
                    )
                    result = (None, False)
            elif _is_git_missing_path_error(stderr=stderr):
                if commit_exists_cache is not None and git_ref in commit_exists_cache:
                    commit_exists = commit_exists_cache[git_ref]
                else:
                    commit_exists = _git_commit_exists(repo_root=repo_root, ref=git_ref)
                    if commit_exists_cache is not None:
                        commit_exists_cache[git_ref] = commit_exists
                if commit_exists:
                    result = (None, True)
                else:
                    logger.warning(
                        msg="Pinned git commit does not exist locally — treating parent fixture scope as opaque",
                        extra={"file": relative_path, "ref": git_ref, "stderr": stderr.strip()},
                    )
                    result = (None, False)
            else:
                logger.warning(
                    msg="git show failed for pinned repo file — treating parent fixture scope as opaque",
                    extra={"file": relative_path, "ref": git_ref, "stderr": stderr.strip()},
                )
                result = (None, False)
    else:
        try:
            resolved_root = repo_root.resolve()
            resolved_file = file_path.resolve()
            abs_repo_root = repo_root if repo_root.is_absolute() else Path.cwd() / repo_root
            abs_file_path = file_path if file_path.is_absolute() else Path.cwd() / file_path
            norm_repo_root = Path(os.path.normpath(abs_repo_root))
            relative_parts: tuple[str, ...] | None = None
            for candidate_root in (abs_repo_root, norm_repo_root, resolved_root):
                if abs_file_path.is_relative_to(candidate_root):
                    relative_parts = abs_file_path.relative_to(candidate_root).parts
                    break

            if not resolved_file.is_relative_to(resolved_root) or relative_parts is None or ".." in relative_parts:
                logger.warning(
                    msg="Pinned repo file escapes repository root — treating parent fixture scope as opaque",
                    extra={"file": str(file_path), "repo_root": str(repo_root)},
                )
                result = (None, False)
            else:
                has_symlink = file_path.is_symlink()
                if not has_symlink:
                    current_path = resolved_root
                    for part in relative_parts:
                        current_path = current_path / part
                        if current_path.is_symlink():
                            has_symlink = True
                            break
                if has_symlink:
                    logger.warning(
                        msg="Pinned repo file or ancestor directory is a symlink — treating parent fixture scope as opaque",
                        extra={"file": str(file_path)},
                    )
                    result = (None, False)
                elif not resolved_file.exists():
                    result = (None, True)
                elif not resolved_file.is_file():
                    logger.warning(
                        msg="Pinned repo file is not a regular file — treating parent fixture scope as opaque",
                        extra={"file": str(file_path)},
                    )
                    result = (None, False)
                else:
                    result = (resolved_file.read_text(encoding="utf-8"), False)
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning(
                msg="Failed to read pinned repo file — treating parent fixture scope as opaque",
                extra={"file": str(file_path), "error": str(exc)},
            )
            result = (None, False)

    if file_cache is not None:
        file_cache[cache_entry] = result
    return result


def _collect_scope_fixtures_from_tree(tree: ast.Module) -> tuple[set[str], bool]:
    """Collect fixture/re-export names and opacity flags from a parsed module AST.

    Args:
        tree: Parsed ``conftest.py`` or ``pytest_plugins`` module AST.

    Returns:
        Tuple ``(fixtures, is_opaque)`` where ``fixtures`` contains registered
        fixture names, non-star ``from ... import`` names, and module-scope
        binding target names (including compound blocks, compound headers, and
        unpacking assignments), and ``is_opaque`` is ``True`` if the module
        contains a star import or a fixture with a dynamic ``name=`` argument.
    """
    fixtures: set[str] = set()
    is_opaque = False
    for item in _iter_module_scope_statements(body=tree.body):
        if not isinstance(item, ast.stmt):
            header_bound_names, _ = item
            fixtures.update(header_bound_names - {"*"})
            continue
        stmt = item
        bound_names = _bound_names_in_scope(statement=stmt)
        if "*" in bound_names:
            is_opaque = True
        if isinstance(stmt, ast.ImportFrom):
            if not any(alias.name == "*" for alias in stmt.names):
                for alias in stmt.names:
                    fixtures.add(alias.asname or alias.name)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            registered_name, has_dynamic_name = _registered_fixture_name(node=stmt)
            if has_dynamic_name:
                is_opaque = True
            if registered_name is not None:
                fixtures.add(registered_name)
            fixtures.update(bound_names - {stmt.name, "*"})
        elif isinstance(stmt, ast.ClassDef):
            fixtures.update(bound_names - {stmt.name, "*"})
        elif not isinstance(stmt, (ast.Import, ast.Delete)):
            fixtures.update(bound_names - {"*"})
    for node in ast.walk(node=tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            registered_name, has_dynamic_name = _registered_fixture_name(node=node)
            if has_dynamic_name:
                is_opaque = True
            if registered_name is not None:
                fixtures.add(registered_name)
    return fixtures, is_opaque


def _parse_pinned_module(
    source: str,
    file_path: Path,
    parsed_tree_cache: dict[tuple[Path, str], ast.Module | None] | None = None,
    log_msg: str = "Failed to parse pinned module — treating parent fixture scope as opaque",
    log_context: dict[str, Any] | None = None,
) -> ast.Module | None:
    """Parse Python source with optional per-run AST memoization.

    Args:
        source: Python source text.
        file_path: File path associated with ``source``, used for cache keying
            and error reporting.
        parsed_tree_cache: Optional per-run cache mapping ``(file_path, source)``
            to parsed ``ast.Module`` (or ``None`` on syntax error).
        log_msg: Warning message logged if parsing fails.
        log_context: Optional extra fields merged into the warning log record.

    Returns:
        Parsed ``ast.Module`` on success, or ``None`` if parsing failed.
    """
    cache_key = (file_path, source)
    if parsed_tree_cache is not None and cache_key in parsed_tree_cache:
        return parsed_tree_cache[cache_key]
    try:
        parsed_tree: ast.Module | None = ast.parse(source=source, filename=str(file_path))
    except (SyntaxError, ValueError) as exc:
        extra = dict(log_context) if log_context else {}
        extra["file"] = str(file_path)
        extra["error"] = str(exc)
        logger.warning(msg=log_msg, extra=extra)
        parsed_tree = None
    if parsed_tree_cache is not None:
        parsed_tree_cache[cache_key] = parsed_tree
    return parsed_tree


def _walrus_bound_names_in_expr(expr: ast.AST) -> set[str]:
    """Return ``NamedExpr`` target names bound in ``expr`` within the current scope.

    Args:
        expr: Expression AST node to inspect.

    Returns:
        Set of identifier names bound by ``:=`` targets in ``expr`` without
        entering nested function, class, or lambda bodies.
    """
    return {
        scope_node.target.id for scope_node in _iter_scope_nodes(node=expr) if isinstance(scope_node, ast.NamedExpr)
    }


def _match_pattern_bound_names(pattern: ast.pattern) -> set[str]:
    """Return capture names bound by a ``match`` ``case`` pattern.

    Args:
        pattern: AST pattern node from a ``match_case`` clause.

    Returns:
        Set of identifier names bound by ``MatchAs``, ``MatchStar``, and
        ``MatchMapping`` rest captures in ``pattern``.
    """
    names: set[str] = set()
    for pattern_node in ast.walk(node=pattern):
        if isinstance(pattern_node, (ast.MatchAs, ast.MatchStar)) and pattern_node.name is not None:
            names.add(pattern_node.name)
        elif isinstance(pattern_node, ast.MatchMapping) and pattern_node.rest is not None:
            names.add(pattern_node.rest)
    return names


def _iter_module_scope_statements(
    body: Sequence[ast.stmt],
) -> Iterator[ast.stmt | tuple[set[str], list[ast.AST]]]:
    """Yield module-scope statements and compound headers in execution order.

    Descends into ``if``, ``for``/``async for``, ``while``, ``with``/``async
    with``, ``try``/``try*``, and ``match`` blocks without entering nested
    ``FunctionDef``, ``AsyncFunctionDef``, ``ClassDef``, or ``Lambda`` bodies.
    Before descending into each compound block, handler, or match case body,
    yields a ``(header_bound_names, header_exprs)`` tuple for the corresponding
    header clause.

    Args:
        body: Sequence of module-scope AST statements.

    Yields:
        Non-compound ``ast.stmt`` nodes and ``(header_bound_names, header_exprs)``
        compound header tuples in source execution order across ``body``.
    """
    for stmt in body:
        if isinstance(stmt, (ast.If, ast.While)):
            yield (_walrus_bound_names_in_expr(expr=stmt.test), [stmt.test])
            yield from _iter_module_scope_statements(body=stmt.body)
            yield from _iter_module_scope_statements(body=stmt.orelse)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            header_bound = (
                _target_names(target=stmt.target)
                | _walrus_bound_names_in_expr(expr=stmt.target)
                | _walrus_bound_names_in_expr(expr=stmt.iter)
            )
            yield (header_bound, [stmt.iter])
            yield from _iter_module_scope_statements(body=stmt.body)
            yield from _iter_module_scope_statements(body=stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            with_bound: set[str] = set()
            with_exprs: list[ast.AST] = []
            for with_item in stmt.items:
                with_exprs.append(with_item.context_expr)
                with_bound.update(_walrus_bound_names_in_expr(expr=with_item.context_expr))
                if with_item.optional_vars is not None:
                    with_bound.update(_target_names(target=with_item.optional_vars))
                    with_bound.update(_walrus_bound_names_in_expr(expr=with_item.optional_vars))
            yield (with_bound, with_exprs)
            yield from _iter_module_scope_statements(body=stmt.body)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            yield from _iter_module_scope_statements(body=stmt.body)
            for handler in stmt.handlers:
                handler_bound: set[str] = set()
                handler_exprs: list[ast.AST] = []
                if handler.type is not None:
                    handler_exprs.append(handler.type)
                    handler_bound.update(_walrus_bound_names_in_expr(expr=handler.type))
                if handler.name is not None:
                    handler_bound.add(handler.name)
                if handler_bound or handler_exprs:
                    yield (handler_bound, handler_exprs)
                yield from _iter_module_scope_statements(body=handler.body)
            yield from _iter_module_scope_statements(body=stmt.orelse)
            yield from _iter_module_scope_statements(body=stmt.finalbody)
        elif isinstance(stmt, ast.Match):
            yield (_walrus_bound_names_in_expr(expr=stmt.subject), [stmt.subject])
            for match_case in stmt.cases:
                case_bound = _match_pattern_bound_names(pattern=match_case.pattern)
                case_exprs: list[ast.AST] = []
                if match_case.guard is not None:
                    case_exprs.append(match_case.guard)
                    case_bound.update(_walrus_bound_names_in_expr(expr=match_case.guard))
                if case_bound or case_exprs:
                    yield (case_bound, case_exprs)
                yield from _iter_module_scope_statements(body=match_case.body)
        else:
            yield stmt


def _resolve_static_pytest_plugins_from_trees(
    trees: Sequence[ast.Module | None],
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    commit_exists_cache: dict[str, bool] | None = None,
    parsed_tree_cache: dict[tuple[Path, str], ast.Module | None] | None = None,
    exclude_paths: set[Path] | None = None,
) -> tuple[list[ast.Module], set[str], bool, dict[str, dict[str, str]]]:
    """Transitively resolve static in-repo ``pytest_plugins`` modules from ``trees``.

    Extracts static ``pytest_plugins`` declarations from every non-``None``
    tree in ``trees`` and recursively reads/parses each in-repo module
    (checking package ``<module>/__init__.py`` before module ``<module>.py`` to
    match Python import precedence) at the pinned revision, skipping any path
    listed in ``exclude_paths`` so a modified plugin never indexes itself as
    its own ancestor.  Dynamic ``pytest_plugins``, invalid module names,
    external/unreadable/unparsable plugin modules, star imports, and dynamic
    ``name=`` fixtures inside resolved plugin modules set ``has_opaque_plugin``
    to ``True``.

    Args:
        trees: Parsed module ASTs whose ``pytest_plugins`` declarations should
            be resolved; ``None`` entries are ignored.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API-based reads.
        pr_head_ref: Optional pinned PR head commit SHA used in PR mode.
        is_checkout: Whether the analyzer is running in verified ``--checkout``
            mode where local git contains ``pr_head_ref``.
        local_head_ref: Optional pinned local commit SHA for ``git show`` reads.
        file_cache: Optional per-run cache for
            ``_read_pinned_repo_file_with_status``.
        commit_exists_cache: Optional per-run cache for ``_git_commit_exists``.
        parsed_tree_cache: Optional per-run cache of parsed AST modules.
        exclude_paths: Optional set of repository paths to skip (without
            marking ``has_opaque_plugin``) when resolving plugin targets.

    Returns:
        Tuple ``(plugin_trees, plugin_fixtures, has_opaque_plugin,
        resolved_plugin_fixtures)`` where ``resolved_plugin_fixtures`` maps
        each statically resolved dotted module name to a statement-order
        ``{python_attr_name: registered_fixture_name}`` mapping for
        ``@pytest.fixture`` definitions not subsequently overwritten by a
        non-fixture statement in that module.
    """
    plugin_trees: list[ast.Module] = []
    plugin_fixtures: set[str] = set()
    resolved_plugin_fixtures: dict[str, dict[str, str]] = {}
    has_opaque_plugin = False
    pending_plugins: list[str] = []
    visited_plugins: set[str] = set()
    resolved_root = repo_root.resolve()
    normalized_exclude = (
        {_normalize_repo_path(file_path=path, repo_root=repo_root) for path in exclude_paths}
        if exclude_paths
        else set()
    )

    for tree in trees:
        if tree is None:
            continue
        plugin_modules, is_dynamic_plugins = _extract_static_pytest_plugins(tree=tree)
        if is_dynamic_plugins:
            has_opaque_plugin = True
        else:
            pending_plugins.extend(plugin_modules)

    while pending_plugins:
        module_name = pending_plugins.pop()
        if module_name in visited_plugins:
            continue
        visited_plugins.add(module_name)
        module_parts = module_name.split(".")
        if not module_parts or not all(part.isidentifier() for part in module_parts):
            has_opaque_plugin = True
            continue
        module_base = resolved_root.joinpath(*module_parts)
        package_path = module_base / "__init__.py"
        module_path = module_base.with_suffix(".py")
        normalized_package = _normalize_repo_path(file_path=package_path, repo_root=repo_root)
        normalized_module = _normalize_repo_path(file_path=module_path, repo_root=repo_root)
        if normalized_package in normalized_exclude:
            continue
        plugin_path = package_path
        plugin_source, is_not_found = _read_pinned_repo_file_with_status(
            file_path=plugin_path,
            repo_root=repo_root,
            github_pr_info=github_pr_info,
            pr_head_ref=pr_head_ref,
            is_checkout=is_checkout,
            local_head_ref=local_head_ref,
            commit_exists_cache=commit_exists_cache,
            file_cache=file_cache,
        )
        if plugin_source is None and is_not_found:
            if normalized_module in normalized_exclude:
                continue
            plugin_path = module_path
            plugin_source, _ = _read_pinned_repo_file_with_status(
                file_path=plugin_path,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                commit_exists_cache=commit_exists_cache,
                file_cache=file_cache,
            )
        if plugin_source is None:
            has_opaque_plugin = True
            continue
        plugin_tree = _parse_pinned_module(
            source=plugin_source,
            file_path=plugin_path,
            parsed_tree_cache=parsed_tree_cache,
            log_msg="Failed to parse pytest_plugins module — treating parent fixture scope as opaque",
            log_context={"plugin_module": module_name},
        )
        if plugin_tree is None:
            has_opaque_plugin = True
            continue
        plugin_trees.append(plugin_tree)
        top_level_stmt_ids = {id(stmt) for stmt in plugin_tree.body}
        module_fixture_attrs: dict[str, str] = {}
        module_opaque_attrs: set[str] = set()
        has_prior_star_import = False
        for item in _iter_module_scope_statements(body=plugin_tree.body):
            if not isinstance(item, ast.stmt):
                header_bound_names, _ = item
                for bound_name in header_bound_names:
                    module_fixture_attrs.pop(bound_name, None)
                    module_opaque_attrs.add(bound_name)
                continue
            stmt = item
            is_unconditional = id(stmt) in top_level_stmt_ids
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                registered_name, has_dynamic_name = _registered_fixture_name(node=stmt)
                if registered_name is not None and not has_dynamic_name:
                    extra_bound = _bound_names_in_scope(statement=stmt) - {stmt.name, "*"}
                    for bound_name in extra_bound:
                        module_fixture_attrs.pop(bound_name, None)
                        module_opaque_attrs.add(bound_name)
                    if is_unconditional:
                        module_opaque_attrs.discard(stmt.name)
                        module_fixture_attrs[stmt.name] = registered_name
                    elif not has_prior_star_import and stmt.name not in module_opaque_attrs:
                        existing_name = module_fixture_attrs.get(stmt.name)
                        if existing_name is not None and existing_name != registered_name:
                            module_fixture_attrs.pop(stmt.name, None)
                            module_opaque_attrs.add(stmt.name)
                        else:
                            module_fixture_attrs[stmt.name] = registered_name
                    continue
            bound_names = _bound_names_in_scope(statement=stmt)
            if "*" in bound_names:
                module_fixture_attrs.clear()
                module_opaque_attrs.clear()
                has_prior_star_import = True
                continue
            for bound_name in bound_names:
                module_fixture_attrs.pop(bound_name, None)
                module_opaque_attrs.add(bound_name)
        resolved_plugin_fixtures[module_name] = module_fixture_attrs
        tree_fixtures, tree_is_opaque = _collect_scope_fixtures_from_tree(tree=plugin_tree)
        plugin_fixtures.update(tree_fixtures)
        if tree_is_opaque:
            has_opaque_plugin = True
        nested_plugins, nested_is_dynamic = _extract_static_pytest_plugins(tree=plugin_tree)
        if nested_is_dynamic:
            has_opaque_plugin = True
        else:
            pending_plugins.extend(nested_plugins)

    return plugin_trees, plugin_fixtures, has_opaque_plugin, resolved_plugin_fixtures


def _collect_ancestor_conftest_fixtures(
    conftest_path: Path,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None = None,
    pr_head_ref: str | None = None,
    is_checkout: bool = False,
    local_head_ref: str | None = None,
    file_cache: dict[tuple[str, Path], tuple[str | None, bool]] | None = None,
    commit_exists_cache: dict[str, bool] | None = None,
    parsed_tree_cache: dict[tuple[Path, str], ast.Module | None] | None = None,
    resolved_plugin_fixtures: dict[str, dict[str, str]] | None = None,
    declaring_conftests: Sequence[Path] | None = None,
) -> tuple[set[str], bool, list[ast.Module]]:
    """Collect fixture names and parsed ASTs from ancestor and declaring ``conftest.py`` files.

    Walks parent directories lexically from ``conftest_path``'s grandparent (for
    a ``conftest.py``) or parent (for a static ``pytest_plugins`` module) up to
    ``repo_root`` (inclusive), plus each declaring ``conftest.py`` in
    ``declaring_conftests`` and its ancestors (so plugins living outside their
    declaring conftest's directory subtree still inspect the declaring conftest
    and its ancestors), staying within ``repo_root.resolve()`` without
    dereferencing symlink escapes.  Reads each ancestor ``conftest.py`` and any
    statically declared in-repo ``pytest_plugins`` modules at the pinned
    revision (excluding ``conftest_path`` itself so a modified plugin never
    indexes itself at HEAD as its own ancestor): via local
    ``git show <pr_head_ref>:<rel>`` in verified ``--checkout`` PR mode, via
    GitHub API at ``pr_head_ref`` in remote PR mode, via
    ``git show <local_head_ref>:<rel>`` in local git mode, or from disk when
    ``local_head_ref`` is ``None``.  Collects registered fixture names,
    non-star ``from ... import`` names, and plain-name ``Assign``/``AnnAssign``
    target names.  Marks ``has_opaque_parent`` as ``True`` if ``pr_head_ref``
    is ``None`` in PR mode, any ancestor or plugin fails to fetch/read/parse,
    search depth reaches ``MAX_CONFTEST_SEARCH_ITERATIONS`` before
    ``repo_root``, or any ancestor/plugin has dynamic or external
    ``pytest_plugins``, contains a star import, or declares a fixture with a
    dynamic ``name=`` argument.

    Args:
        conftest_path: Path to the child ``conftest.py`` or static
            ``pytest_plugins`` module.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API-based reads.
        pr_head_ref: Optional pinned PR head commit SHA used in PR mode.
        is_checkout: Whether the analyzer is running in verified ``--checkout``
            mode where local git contains ``pr_head_ref``.
        local_head_ref: Optional pinned local commit SHA for ``git show`` reads.
        file_cache: Optional per-run cache for
            ``_read_pinned_repo_file_with_status``.
        commit_exists_cache: Optional per-run cache for ``_git_commit_exists``.
        parsed_tree_cache: Optional per-run cache of parsed AST modules.
        resolved_plugin_fixtures: Optional dict populated in-place mapping each
            statically resolved in-repo ``pytest_plugins`` dotted module name
            to a ``{python_attr_name: registered_fixture_name}`` mapping for
            ``@pytest.fixture`` definitions in that module.
        declaring_conftests: Optional sequence of ``conftest.py`` paths that
            declare ``conftest_path`` via ``pytest_plugins``.

    Returns:
        Tuple ``(ancestor_fixtures, has_opaque_parent, ancestor_trees)``.
    """
    ancestor_fixtures: set[str] = set()
    ancestor_trees: list[ast.Module] = []
    has_opaque_parent = False
    resolved_root = repo_root.resolve()
    normalized_conftest = _normalize_repo_path(file_path=conftest_path, repo_root=repo_root)
    start_dirs: list[Path] = [
        normalized_conftest.parent.parent if conftest_path.name == "conftest.py" else normalized_conftest.parent
    ]
    if declaring_conftests:
        for declaring_conftest in declaring_conftests:
            normalized_declaring = _normalize_repo_path(file_path=declaring_conftest, repo_root=repo_root)
            if normalized_declaring.parent not in start_dirs:
                start_dirs.append(normalized_declaring.parent)

    visited_conftests: set[Path] = set()
    for start_dir in start_dirs:
        current_dir = start_dir
        reached_root = not current_dir.is_relative_to(resolved_root)
        iterations = 0
        while current_dir.is_relative_to(resolved_root) and iterations < MAX_CONFTEST_SEARCH_ITERATIONS:
            iterations += 1
            ancestor_conftest = current_dir / "conftest.py"
            normalized_ancestor = _normalize_repo_path(file_path=ancestor_conftest, repo_root=repo_root)
            if normalized_ancestor != normalized_conftest and normalized_ancestor not in visited_conftests:
                visited_conftests.add(normalized_ancestor)
                if github_pr_info is not None and pr_head_ref is None:
                    logger.warning(
                        msg="PR head ref unavailable for ancestor conftest — treating parent fixture scope as opaque",
                        extra={"file": str(ancestor_conftest), "is_checkout": is_checkout},
                    )
                    has_opaque_parent = True
                    break
                ancestor_source, is_not_found = _read_pinned_repo_file_with_status(
                    file_path=ancestor_conftest,
                    repo_root=repo_root,
                    github_pr_info=github_pr_info,
                    pr_head_ref=pr_head_ref,
                    is_checkout=is_checkout,
                    local_head_ref=local_head_ref,
                    commit_exists_cache=commit_exists_cache,
                    file_cache=file_cache,
                )
                if ancestor_source is None and not is_not_found:
                    has_opaque_parent = True
                elif ancestor_source is not None:
                    ancestor_tree = _parse_pinned_module(
                        source=ancestor_source,
                        file_path=ancestor_conftest,
                        parsed_tree_cache=parsed_tree_cache,
                        log_msg="Failed to parse ancestor conftest.py — treating parent fixture scope as opaque",
                    )
                    if ancestor_tree is None:
                        has_opaque_parent = True
                    else:
                        ancestor_trees.append(ancestor_tree)
                        tree_fixtures, tree_is_opaque = _collect_scope_fixtures_from_tree(tree=ancestor_tree)
                        ancestor_fixtures.update(tree_fixtures)
                        if tree_is_opaque:
                            has_opaque_parent = True

            if current_dir == resolved_root or current_dir == current_dir.parent:
                reached_root = True
                break
            current_dir = current_dir.parent

        if not reached_root and iterations >= MAX_CONFTEST_SEARCH_ITERATIONS:
            logger.warning(
                msg="Reached max ancestor conftest search depth before repo root — treating parent fixture scope as opaque",
                extra={"file": str(conftest_path), "max_iterations": MAX_CONFTEST_SEARCH_ITERATIONS},
            )
            has_opaque_parent = True

    if ancestor_trees:
        plugin_trees, plugin_fixtures, has_opaque_plugin, plugin_module_fixtures = (
            _resolve_static_pytest_plugins_from_trees(
                trees=ancestor_trees,
                repo_root=repo_root,
                github_pr_info=github_pr_info,
                pr_head_ref=pr_head_ref,
                is_checkout=is_checkout,
                local_head_ref=local_head_ref,
                file_cache=file_cache,
                commit_exists_cache=commit_exists_cache,
                parsed_tree_cache=parsed_tree_cache,
                exclude_paths={normalized_conftest},
            )
        )
        ancestor_trees.extend(plugin_trees)
        ancestor_fixtures.update(plugin_fixtures)
        has_opaque_parent = has_opaque_parent or has_opaque_plugin
        if resolved_plugin_fixtures is not None:
            for module_name, fixture_attr_map in plugin_module_fixtures.items():
                resolved_plugin_fixtures.setdefault(module_name, {}).update(fixture_attr_map)

    return ancestor_fixtures, has_opaque_parent, ancestor_trees


def _scope_entry_depends_on_items(
    ancestor_trees: Sequence[ast.Module | None],
    local_trees: Sequence[ast.Module | None],
    modified_fixtures: set[str],
    modified_functions: set[str] | None = None,
    has_opaque_parent: bool = False,
    resolved_plugin_fixtures: dict[str, dict[str, str]] | None = None,
) -> bool:
    """Return whether any autouse fixture, pytest hook, or dynamic fixture depends on modified items.

    Builds a graph with separated node namespaces across ``ancestor_trees``
    (ancestor ``conftest.py`` modules and resolved static in-repo
    ``pytest_plugins`` modules) and ``local_trees`` (the modified conftest's
    base/new ASTs), walking module-scope statements in execution order
    (descending into compound blocks via ``_iter_module_scope_statements``):

    - ``("local", tree_index, name)`` nodes track module-local Python symbol
      references (functions, classes, plain-name assignments/annotated
      assignments, and complex/unpacking assignments), preventing an ancestor
      helper from falsely colliding with a same-named helper in the local
      conftest.  For ``@pytest.fixture`` definitions in ``local_trees``, a
      reverse edge from the local symbol node to ``("fixture", registered_name)``
      is also added, and local nodes for ``modified_fixtures`` are included in
      ``target_nodes``, so local hooks, autouse fixtures, and helpers
      referencing modified local fixtures or re-exports by Python symbol name
      reach ``target_nodes`` without leaking into ancestor namespaces.
    - ``("fixture", fixture_name)`` nodes track cross-module pytest fixture
      dependencies (``@pytest.fixture`` parameters and literal
      ``getfixturevalue(...)`` requests), including built-in names in
      ``_PYTEST_BUILTIN_FIXTURES`` so overrides or modifications of built-in
      fixtures (or leaf fixtures requested by those overrides) are traversed.
      ``_PYTEST_BUILTIN_FIXTURES`` is exempted only from the undefined-fixture
      check under ``has_opaque_scope``; explicit unparsed imports or opaque
      factory assignments overriding a built-in fixture still fail closed.
      Non-fixture ``pytest_*`` hooks do not treat hook parameters as fixture
      dependencies — only local symbol references and ``getfixturevalue(...)``
      calls.
    - Plain-name ``Assign`` and ``AnnAssign`` statements link
      ``("fixture", target_name)`` to their local symbol node (without adding
      ``target_name`` to ``defined_fixtures``) so fixture aliases traverse into
      referenced symbols.  When the assigned value is a bare ``ast.Name``, a
      cross-namespace edge is also added in statement order from
      ``("fixture", target_name)`` to ``("fixture", registered_name)`` (when
      the RHS currently names a ``@pytest.fixture`` function in the same tree)
      or ``("fixture", rhs_name)`` otherwise, so aliases to unparsed
      ``ImportFrom`` fixtures, factory-assigned fixtures, or resolved plugin
      fixtures traverse into the target fixture node.  Non-``ast.Name``
      assignments (such as factory calls), unpacking/non-plain assignments,
      augmented assignments, and other complex binding statements record their
      bound names in ``tree_opaque_assigns`` unless subsequently overwritten in
      statement order by an unconditional top-level ``@pytest.fixture`` in that
      same tree.

    Only unconditional top-level ``@pytest.fixture`` definitions that survive
    in statement order (not later overwritten, deleted, cleared by a star
    import, or conflicted by a dynamic-name or conditional redefinition)
    populate ``defined_fixtures``.
    Any star import in ``ancestor_trees`` or ``local_trees`` (including inside
    module-scope compound blocks) marks the scope opaque
    (``has_opaque_scope = True``).  Per-tree non-star ``from ... import``
    statements are exempted only when ``level == 0``, the imported module is in
    ``resolved_plugin_fixtures``, and the original imported attribute name maps
    to a registered ``@pytest.fixture`` name in that module (adding an edge
    from ``("fixture", alias_name)`` to ``("fixture", registered_name)`` when
    they differ); otherwise the alias name is recorded in
    ``tree_opaque_imports`` unless subsequently overwritten in statement order
    by an unconditional top-level ``@pytest.fixture`` in that same tree.
    During traversal, reaching any fixture node in
    ``opaque_imported_fixtures`` or ``opaque_assigned_fixtures``, or any
    non-builtin fixture node absent from ``defined_fixtures`` while
    ``has_opaque_scope`` is ``True``, fails closed.

    Module-scope ``pytest_*`` hook bindings (excluding ``pytest_plugins``)
    start dependency traversal whether defined as ``def pytest_*`` or
    assigned/aliased via ``ast.Assign`` / valued ``ast.AnnAssign`` (e.g.,
    ``pytest_configure = configure``).  Clean aliases to locally defined
    functions/classes/aliases traverse through their RHS references into the
    bound target; opaque or unresolvable ``pytest_*`` hook bindings (such as
    factory calls, imported hooks, attributes, lambdas, unpacking/header
    bindings, or aliases to unresolved/opaque names) fail closed unless
    unconditionally overwritten or deleted later in the same module.

    Args:
        ancestor_trees: Parsed ancestor ``conftest.py`` and statically resolved
            in-repo ``pytest_plugins`` module ASTs; ``None`` entries are
            ignored.
        local_trees: Parsed local ``conftest.py`` module ASTs (such as base and
            new revisions); ``None`` entries are ignored.
        modified_fixtures: Cross-module fixture names modified or overridden by
            the change.
        modified_functions: Optional local non-fixture symbol names modified in
            ``local_trees``.
        has_opaque_parent: Whether an unreadable/unparsable ancestor conftest,
            star import, dynamic fixture name, or dynamic/external/unreadable
            ``pytest_plugins`` makes part of the scope opaque.
        resolved_plugin_fixtures: Optional mapping of statically resolved
            in-repo dotted plugin module names to
            ``{python_attr_name: registered_fixture_name}`` dictionaries;
            absolute ``from <module> import <orig> [as <alias>]`` statements
            targeting these modules with ``orig`` in the module's attribute map
            are exempted from ``opaque_imported_fixtures`` and linked into
            ``("fixture", registered_name)`` when ``alias != registered_name``.

    Returns:
        ``True`` when any module-scope autouse fixture, ``pytest_*`` hook, or
        fixture with a dynamic ``name=`` across ``ancestor_trees`` and
        ``local_trees`` matches or directly/transitively depends on
        ``modified_fixtures`` or local ``modified_functions``, reaches a
        dynamic ``getfixturevalue`` call, reaches an opaque unparsed
        ``ImportFrom`` override or factory-assigned fixture, or reaches a
        non-builtin fixture node undefined under an opaque scope.
    """
    effective_modified_functions = modified_functions or set()
    if not modified_fixtures and not effective_modified_functions:
        return False

    all_trees = [*ancestor_trees, *local_trees]
    local_tree_indices = set(range(len(ancestor_trees), len(all_trees)))
    effective_resolved_plugins = resolved_plugin_fixtures or {}

    edges: dict[ScopeGraphNode, set[ScopeGraphNode]] = {}
    defined_fixtures: set[str] = set()
    opaque_assigned_fixtures: set[str] = set()
    opaque_imported_fixtures: set[str] = set()
    dynamic_gfv_nodes: set[ScopeGraphNode] = set()
    entry_nodes: set[ScopeGraphNode] = set()
    has_opaque_scope = has_opaque_parent

    for tree_index, tree in enumerate(all_trees):
        if tree is None:
            continue
        top_level_stmt_ids = {id(stmt) for stmt in tree.body}
        tree_func_to_registered_fixture: dict[str, str] = {}
        tree_defined_fixture_attrs: dict[str, str] = {}
        tree_clean_local_defs: set[str] = set()
        tree_opaque_assigns: set[str] = set()
        tree_opaque_imports: set[str] = set()
        tree_non_local_names: set[str] = set()
        tree_opaque_hooks: set[str] = set()
        for item in _iter_module_scope_statements(body=tree.body):
            if not isinstance(item, ast.stmt):
                header_bound_names, header_exprs = item
                header_gfv_names: set[str] = set()
                header_has_dynamic_gfv = False
                header_local_refs: set[str] = set()
                for header_expr in header_exprs:
                    call_visitor = FunctionCallVisitor()
                    call_visitor.visit(node=header_expr)
                    header_local_refs.update(call_visitor.function_calls | call_visitor.referenced_symbols)
                    expr_gfv_names, expr_has_dynamic_gfv = _collect_getfixturevalue_requests(node=header_expr)
                    header_gfv_names.update(expr_gfv_names)
                    header_has_dynamic_gfv = header_has_dynamic_gfv or expr_has_dynamic_gfv
                if header_bound_names:
                    for bound_name in header_bound_names:
                        tree_func_to_registered_fixture.pop(bound_name, None)
                        tree_defined_fixture_attrs.pop(bound_name, None)
                        tree_clean_local_defs.discard(bound_name)
                        tree_opaque_assigns.add(bound_name)
                        local_node: ScopeGraphNode = ("local", tree_index, bound_name)
                        local_edges = edges.setdefault(local_node, set())
                        local_edges.update(("local", tree_index, ref) for ref in header_local_refs)
                        local_edges.update(("fixture", fixture_name) for fixture_name in header_gfv_names)
                        edges.setdefault(("fixture", bound_name), set()).add(local_node)
                        if header_has_dynamic_gfv:
                            dynamic_gfv_nodes.add(local_node)
                        if _is_pytest_hook_name(name=bound_name):
                            entry_nodes.add(local_node)
                            tree_opaque_hooks.add(bound_name)
                if header_exprs and (header_gfv_names or header_has_dynamic_gfv):
                    header_node: ScopeGraphNode = ("local", tree_index, f"<header:{id(header_exprs[0])}>")
                    entry_nodes.add(header_node)
                    header_edges = edges.setdefault(header_node, set())
                    header_edges.update(("local", tree_index, ref) for ref in header_local_refs)
                    header_edges.update(("fixture", fixture_name) for fixture_name in header_gfv_names)
                    if header_has_dynamic_gfv:
                        dynamic_gfv_nodes.add(header_node)
                continue
            stmt = item
            is_unconditional = id(stmt) in top_level_stmt_ids
            bound_names = _bound_names_in_scope(statement=stmt)
            if "*" in bound_names:
                has_opaque_scope = True
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                registered_name, has_dynamic_name = _registered_fixture_name(node=stmt)
                is_autouse = any(
                    _is_autouse_fixture_decorator(decorator=decorator) for decorator in stmt.decorator_list
                )
                is_hook = _is_pytest_hook_name(name=stmt.name)
                literal_gfv_names, has_dynamic_gfv = _collect_getfixturevalue_requests(node=stmt)

                local_node = ("local", tree_index, stmt.name)
                local_edges = edges.setdefault(local_node, set())
                local_edges.update(
                    ("local", tree_index, ref) for ref in _collect_function_symbol_references(func_node=stmt)
                )
                local_edges.update(("fixture", fixture_name) for fixture_name in literal_gfv_names)
                has_non_hookimpl_decorator = any(
                    not _is_pytest_hookimpl_decorator(decorator=decorator) for decorator in stmt.decorator_list
                )
                if has_non_hookimpl_decorator:
                    tree_clean_local_defs.discard(stmt.name)
                    if is_hook:
                        tree_opaque_hooks.add(stmt.name)
                elif is_unconditional:
                    tree_clean_local_defs.add(stmt.name)
                    tree_opaque_hooks.discard(stmt.name)

                for extra_bound in bound_names - {stmt.name, "*"}:
                    tree_func_to_registered_fixture.pop(extra_bound, None)
                    tree_defined_fixture_attrs.pop(extra_bound, None)
                    tree_clean_local_defs.discard(extra_bound)
                    tree_opaque_assigns.add(extra_bound)
                    if _is_pytest_hook_name(name=extra_bound):
                        tree_opaque_hooks.add(extra_bound)

                if registered_name is not None:
                    if not has_dynamic_name:
                        tree_func_to_registered_fixture[stmt.name] = registered_name
                        if is_unconditional:
                            tree_defined_fixture_attrs[stmt.name] = registered_name
                            tree_opaque_assigns.discard(stmt.name)
                            tree_opaque_imports.discard(stmt.name)
                        elif tree_defined_fixture_attrs.get(stmt.name) != registered_name:
                            tree_defined_fixture_attrs.pop(stmt.name, None)
                    else:
                        tree_func_to_registered_fixture.pop(stmt.name, None)
                        tree_defined_fixture_attrs.pop(stmt.name, None)
                    param_names = {arg.arg for arg in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs)}
                    local_edges.update(("fixture", param_name) for param_name in param_names)
                    fixture_node: ScopeGraphNode = ("fixture", registered_name)
                    edges.setdefault(fixture_node, set()).add(local_node)
                    if tree_index in local_tree_indices:
                        local_edges.add(fixture_node)
                else:
                    tree_func_to_registered_fixture.pop(stmt.name, None)
                    tree_defined_fixture_attrs.pop(stmt.name, None)

                if has_dynamic_gfv:
                    dynamic_gfv_nodes.add(local_node)
                    if registered_name is not None:
                        dynamic_gfv_nodes.add(("fixture", registered_name))

                if has_dynamic_name or is_autouse or is_hook:
                    entry_nodes.add(local_node)
                    if registered_name is not None:
                        entry_nodes.add(("fixture", registered_name))
            elif isinstance(stmt, ast.ClassDef):
                tree_func_to_registered_fixture.pop(stmt.name, None)
                tree_defined_fixture_attrs.pop(stmt.name, None)
                if stmt.bases or stmt.keywords or stmt.decorator_list:
                    tree_clean_local_defs.discard(stmt.name)
                elif is_unconditional:
                    tree_clean_local_defs.add(stmt.name)
                for extra_bound in bound_names - {stmt.name, "*"}:
                    tree_func_to_registered_fixture.pop(extra_bound, None)
                    tree_defined_fixture_attrs.pop(extra_bound, None)
                    tree_clean_local_defs.discard(extra_bound)
                    tree_opaque_assigns.add(extra_bound)
                    if _is_pytest_hook_name(name=extra_bound):
                        tree_opaque_hooks.add(extra_bound)
                call_visitor = FunctionCallVisitor()
                call_visitor.visit(node=stmt)
                class_gfv_names, class_has_dynamic_gfv = _collect_getfixturevalue_requests(node=stmt)
                local_node = ("local", tree_index, stmt.name)
                local_edges = edges.setdefault(local_node, set())
                local_edges.update(
                    ("local", tree_index, ref)
                    for ref in (call_visitor.function_calls | call_visitor.referenced_symbols)
                )
                local_edges.update(("fixture", fixture_name) for fixture_name in class_gfv_names)
                if class_has_dynamic_gfv:
                    dynamic_gfv_nodes.add(local_node)
                if _is_pytest_hook_name(name=stmt.name):
                    entry_nodes.add(local_node)
                    tree_opaque_hooks.add(stmt.name)
            elif isinstance(stmt, ast.Assign) and all(isinstance(target, ast.Name) for target in stmt.targets):
                call_visitor = FunctionCallVisitor()
                call_visitor.visit(node=stmt.value)
                assign_gfv_names, assign_has_dynamic_gfv = _collect_getfixturevalue_requests(node=stmt.value)
                assign_local_refs = call_visitor.function_calls | call_visitor.referenced_symbols
                rhs_registered = (
                    tree_func_to_registered_fixture.get(stmt.value.id) if isinstance(stmt.value, ast.Name) else None
                )
                rhs_is_opaque_assign = isinstance(stmt.value, ast.Name) and stmt.value.id in tree_opaque_assigns
                rhs_is_opaque_import = isinstance(stmt.value, ast.Name) and stmt.value.id in tree_opaque_imports
                rhs_is_non_local = isinstance(stmt.value, ast.Name) and stmt.value.id in tree_non_local_names
                rhs_is_clean_local_alias = (
                    isinstance(stmt.value, ast.Name)
                    and stmt.value.id in tree_clean_local_defs
                    and not rhs_is_opaque_assign
                    and not rhs_is_opaque_import
                    and not rhs_is_non_local
                    and stmt.value.id not in tree_opaque_hooks
                )
                plain_target_names: set[str] = set()
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        plain_target_names.add(target.id)
                        tree_func_to_registered_fixture.pop(target.id, None)
                        tree_defined_fixture_attrs.pop(target.id, None)
                        local_node = ("local", tree_index, target.id)
                        local_edges = edges.setdefault(local_node, set())
                        local_edges.update(("local", tree_index, ref) for ref in assign_local_refs)
                        local_edges.update(("fixture", fixture_name) for fixture_name in assign_gfv_names)
                        edges.setdefault(("fixture", target.id), set()).add(local_node)
                        if isinstance(stmt.value, ast.Name):
                            if rhs_registered is not None:
                                edges.setdefault(("fixture", target.id), set()).add(("fixture", rhs_registered))
                            else:
                                edges.setdefault(("fixture", target.id), set()).add(("fixture", stmt.value.id))
                            if rhs_is_opaque_assign:
                                tree_opaque_assigns.add(target.id)
                            if rhs_is_opaque_import:
                                tree_opaque_imports.add(target.id)
                            if rhs_is_non_local:
                                tree_non_local_names.add(target.id)
                        else:
                            tree_opaque_assigns.add(target.id)
                        if rhs_is_clean_local_alias:
                            if is_unconditional:
                                tree_clean_local_defs.add(target.id)
                        else:
                            tree_clean_local_defs.discard(target.id)
                        if _is_pytest_hook_name(name=target.id):
                            entry_nodes.add(local_node)
                            if rhs_is_clean_local_alias:
                                if is_unconditional:
                                    tree_opaque_hooks.discard(target.id)
                            else:
                                tree_opaque_hooks.add(target.id)
                        if assign_has_dynamic_gfv:
                            dynamic_gfv_nodes.add(local_node)
                for extra_bound in bound_names - plain_target_names - {"*"}:
                    tree_func_to_registered_fixture.pop(extra_bound, None)
                    tree_defined_fixture_attrs.pop(extra_bound, None)
                    tree_clean_local_defs.discard(extra_bound)
                    tree_opaque_assigns.add(extra_bound)
                    if _is_pytest_hook_name(name=extra_bound):
                        tree_opaque_hooks.add(extra_bound)
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                call_visitor = FunctionCallVisitor()
                call_visitor.visit(node=stmt.annotation)
                ann_gfv_names: set[str] = set()
                ann_has_dynamic_gfv = False
                if stmt.value is not None:
                    call_visitor.visit(node=stmt.value)
                    ann_gfv_names, ann_has_dynamic_gfv = _collect_getfixturevalue_requests(node=stmt.value)
                local_node = ("local", tree_index, stmt.target.id)
                local_edges = edges.setdefault(local_node, set())
                local_edges.update(
                    ("local", tree_index, ref)
                    for ref in (call_visitor.function_calls | call_visitor.referenced_symbols)
                )
                local_edges.update(("fixture", fixture_name) for fixture_name in ann_gfv_names)
                edges.setdefault(("fixture", stmt.target.id), set()).add(local_node)
                if stmt.value is not None:
                    rhs_registered = (
                        tree_func_to_registered_fixture.get(stmt.value.id) if isinstance(stmt.value, ast.Name) else None
                    )
                    rhs_is_opaque_assign = isinstance(stmt.value, ast.Name) and stmt.value.id in tree_opaque_assigns
                    rhs_is_opaque_import = isinstance(stmt.value, ast.Name) and stmt.value.id in tree_opaque_imports
                    rhs_is_non_local = isinstance(stmt.value, ast.Name) and stmt.value.id in tree_non_local_names
                    rhs_is_clean_local_alias = (
                        isinstance(stmt.value, ast.Name)
                        and stmt.value.id in tree_clean_local_defs
                        and not rhs_is_opaque_assign
                        and not rhs_is_opaque_import
                        and not rhs_is_non_local
                        and stmt.value.id not in tree_opaque_hooks
                    )
                    tree_func_to_registered_fixture.pop(stmt.target.id, None)
                    tree_defined_fixture_attrs.pop(stmt.target.id, None)
                    if isinstance(stmt.value, ast.Name):
                        if rhs_registered is not None:
                            edges.setdefault(("fixture", stmt.target.id), set()).add(("fixture", rhs_registered))
                        else:
                            edges.setdefault(("fixture", stmt.target.id), set()).add(("fixture", stmt.value.id))
                        if rhs_is_opaque_assign:
                            tree_opaque_assigns.add(stmt.target.id)
                        if rhs_is_opaque_import:
                            tree_opaque_imports.add(stmt.target.id)
                        if rhs_is_non_local:
                            tree_non_local_names.add(stmt.target.id)
                    else:
                        tree_opaque_assigns.add(stmt.target.id)
                    if rhs_is_clean_local_alias:
                        if is_unconditional:
                            tree_clean_local_defs.add(stmt.target.id)
                    else:
                        tree_clean_local_defs.discard(stmt.target.id)
                    if _is_pytest_hook_name(name=stmt.target.id):
                        entry_nodes.add(local_node)
                        if rhs_is_clean_local_alias:
                            if is_unconditional:
                                tree_opaque_hooks.discard(stmt.target.id)
                        else:
                            tree_opaque_hooks.add(stmt.target.id)
                if ann_has_dynamic_gfv:
                    dynamic_gfv_nodes.add(local_node)
                extra_bound_names = (
                    bound_names - {stmt.target.id, "*"}
                    if stmt.value is not None
                    else _walrus_bound_names_in_expr(expr=stmt.annotation)
                )
                for extra_bound in extra_bound_names:
                    tree_func_to_registered_fixture.pop(extra_bound, None)
                    tree_defined_fixture_attrs.pop(extra_bound, None)
                    tree_clean_local_defs.discard(extra_bound)
                    tree_opaque_assigns.add(extra_bound)
                    if _is_pytest_hook_name(name=extra_bound):
                        tree_opaque_hooks.add(extra_bound)
            elif isinstance(stmt, ast.ImportFrom):
                if any(alias.name == "*" for alias in stmt.names):
                    has_opaque_scope = True
                    tree_defined_fixture_attrs.clear()
                    tree_func_to_registered_fixture.clear()
                    tree_clean_local_defs.clear()
                else:
                    for alias in stmt.names:
                        orig_name = alias.name
                        alias_name = alias.asname or orig_name
                        tree_func_to_registered_fixture.pop(alias_name, None)
                        tree_defined_fixture_attrs.pop(alias_name, None)
                        tree_clean_local_defs.discard(alias_name)
                        tree_non_local_names.add(alias_name)
                        if _is_pytest_hook_name(name=alias_name):
                            tree_opaque_hooks.add(alias_name)
                        registered_name = (
                            effective_resolved_plugins[stmt.module].get(orig_name)
                            if stmt.level == 0 and stmt.module in effective_resolved_plugins
                            else None
                        )
                        if registered_name is not None:
                            if alias_name != registered_name:
                                edges.setdefault(("fixture", alias_name), set()).add(("fixture", registered_name))
                        else:
                            tree_opaque_imports.add(alias_name)
            elif isinstance(stmt, ast.Import):
                for bound_name in bound_names:
                    tree_func_to_registered_fixture.pop(bound_name, None)
                    tree_defined_fixture_attrs.pop(bound_name, None)
                    tree_clean_local_defs.discard(bound_name)
                    tree_opaque_imports.add(bound_name)
                    tree_non_local_names.add(bound_name)
                    if _is_pytest_hook_name(name=bound_name):
                        tree_opaque_hooks.add(bound_name)
            elif isinstance(stmt, ast.Delete):
                direct_deleted_names: set[str] = set()
                opaque_delete_names: set[str] = set()
                delete_targets: list[ast.expr] = list(stmt.targets)
                while delete_targets:
                    delete_target = delete_targets.pop()
                    if isinstance(delete_target, ast.Name):
                        direct_deleted_names.add(delete_target.id)
                    elif isinstance(delete_target, (ast.Tuple, ast.List)):
                        delete_targets.extend(delete_target.elts)
                    else:
                        opaque_delete_names.update(_target_names(target=delete_target))
                        opaque_delete_names.update(_walrus_bound_names_in_expr(expr=delete_target))
                for bound_name in direct_deleted_names - opaque_delete_names:
                    tree_func_to_registered_fixture.pop(bound_name, None)
                    tree_defined_fixture_attrs.pop(bound_name, None)
                    tree_clean_local_defs.discard(bound_name)
                    if is_unconditional:
                        tree_opaque_hooks.discard(bound_name)
                if opaque_delete_names:
                    call_visitor = FunctionCallVisitor()
                    call_visitor.visit(node=stmt)
                    stmt_gfv_names, stmt_has_dynamic_gfv = _collect_getfixturevalue_requests(node=stmt)
                    stmt_local_refs = call_visitor.function_calls | call_visitor.referenced_symbols
                    for bound_name in opaque_delete_names:
                        tree_func_to_registered_fixture.pop(bound_name, None)
                        tree_defined_fixture_attrs.pop(bound_name, None)
                        tree_clean_local_defs.discard(bound_name)
                        tree_opaque_assigns.add(bound_name)
                        local_node = ("local", tree_index, bound_name)
                        local_edges = edges.setdefault(local_node, set())
                        local_edges.update(("local", tree_index, ref) for ref in stmt_local_refs)
                        local_edges.update(("fixture", fixture_name) for fixture_name in stmt_gfv_names)
                        edges.setdefault(("fixture", bound_name), set()).add(local_node)
                        if stmt_has_dynamic_gfv:
                            dynamic_gfv_nodes.add(local_node)
                        if _is_pytest_hook_name(name=bound_name):
                            entry_nodes.add(local_node)
                            tree_opaque_hooks.add(bound_name)
            else:
                non_star_bound_names = bound_names - {"*"}
                if non_star_bound_names:
                    call_visitor = FunctionCallVisitor()
                    call_visitor.visit(node=stmt)
                    stmt_gfv_names, stmt_has_dynamic_gfv = _collect_getfixturevalue_requests(node=stmt)
                    stmt_local_refs = call_visitor.function_calls | call_visitor.referenced_symbols
                    for bound_name in non_star_bound_names:
                        tree_func_to_registered_fixture.pop(bound_name, None)
                        tree_defined_fixture_attrs.pop(bound_name, None)
                        tree_clean_local_defs.discard(bound_name)
                        tree_opaque_assigns.add(bound_name)
                        local_node = ("local", tree_index, bound_name)
                        local_edges = edges.setdefault(local_node, set())
                        local_edges.update(("local", tree_index, ref) for ref in stmt_local_refs)
                        local_edges.update(("fixture", fixture_name) for fixture_name in stmt_gfv_names)
                        edges.setdefault(("fixture", bound_name), set()).add(local_node)
                        if stmt_has_dynamic_gfv:
                            dynamic_gfv_nodes.add(local_node)
                        if _is_pytest_hook_name(name=bound_name):
                            entry_nodes.add(local_node)
                            tree_opaque_hooks.add(bound_name)
        if tree_opaque_hooks:
            return True
        defined_fixtures.update(tree_defined_fixture_attrs.values())
        opaque_assigned_fixtures.update(tree_opaque_assigns)
        opaque_imported_fixtures.update(tree_opaque_imports)

    target_nodes: set[ScopeGraphNode] = {("fixture", fixture_name) for fixture_name in modified_fixtures} | {
        ("local", tree_index, name)
        for tree_index in local_tree_indices
        for name in (effective_modified_functions | modified_fixtures)
    }

    worklist = list(entry_nodes)
    visited: set[ScopeGraphNode] = set()
    while worklist:
        current = worklist.pop()
        if current in visited:
            continue
        visited.add(current)
        if current in target_nodes or current in dynamic_gfv_nodes:
            return True
        if current[0] == "fixture":
            fixture_name = current[1]
            if (
                fixture_name in opaque_imported_fixtures
                or fixture_name in opaque_assigned_fixtures
                or (
                    has_opaque_scope
                    and fixture_name not in defined_fixtures
                    and fixture_name not in _PYTEST_BUILTIN_FIXTURES
                )
            ):
                return True
        worklist.extend(edges.get(current, set()) - visited)
    return False


def _autouse_fixtures_changed(
    old_tree: ast.Module | None,
    new_tree: ast.Module | None,
    strip_docstrings: bool,
) -> bool:
    """Return whether top-level autouse fixtures differ between revisions.

    Args:
        old_tree: Parsed base conftest module, or ``None`` when unavailable.
        new_tree: Parsed new conftest module, or ``None`` when unavailable.
        strip_docstrings: Whether leading docstrings may be stripped when
            comparing autouse fixture definitions.

    Returns:
        ``True`` if any top-level autouse fixture was added, removed, or
        behaviourally modified between ``old_tree`` and ``new_tree``.
    """

    def collect_autouse(tree: ast.Module) -> dict[str, list[str]]:
        autouse_by_name: dict[str, list[str]] = {}
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                _is_autouse_fixture_decorator(decorator=decorator) for decorator in stmt.decorator_list
            ):
                autouse_by_name.setdefault(stmt.name, []).append(
                    _behavioral_ast_dump(tree=stmt, strip_docstrings=strip_docstrings)
                )
        return autouse_by_name

    if old_tree is None and new_tree is None:
        return False
    if old_tree is None:
        return bool(collect_autouse(tree=new_tree)) if new_tree is not None else False
    if new_tree is None:
        return bool(collect_autouse(tree=old_tree))
    return collect_autouse(tree=old_tree) != collect_autouse(tree=new_tree)


def _get_modified_function_names(
    file_path: Path,
    base_branch: str,
    repo_root: Path,
    github_pr_info: dict[str, Any] | None,
    pr_diffs_cache: dict[str, str] | None = None,
    is_checkout: bool = False,
    new_source: str | None = None,
    old_source: str | None = None,
    new_tree: ast.Module | None = None,
    old_tree: ast.Module | None = None,
    pr_head_ref: str | None = None,
    local_head_ref: str | None = None,
) -> set[str] | None:
    """Get names of functions modified in a file based on diff analysis.

    Args:
        file_path: Path to the Python file.
        base_branch: Base branch name for local diffs.
        repo_root: Repository root path.
        github_pr_info: Optional GitHub PR info for API calls.
        pr_diffs_cache: Optional pre-fetched diff snapshot cache.  When
            non-``None``, acts as the sole diff source (returning ``None`` on a
            cache miss instead of querying ``get_pr_file_diff`` or local git).
        is_checkout: Whether local git diff fallback is allowed in PR mode when
            ``pr_diffs_cache is None`` and the GitHub API patch is
            empty/unavailable.  A ``contents_url`` ref mismatch
            (``get_pr_file_diff`` returning ``None``) returns ``None``
            immediately without falling back to local ``git diff``.
        new_source: Optional new-revision source for AST line mapping.
        old_source: Optional base-revision source for AST line mapping.
        new_tree: Optional pre-parsed new-revision AST module.
        old_tree: Optional pre-parsed base-revision AST module.
        pr_head_ref: Optional pinned PR head commit SHA forwarded to
            ``get_pr_file_diff`` to verify patch ``contents_url`` refs.
        local_head_ref: Optional pinned local commit SHA; defaults to ``"HEAD"``.

    Returns:
        Set of modified function names, or ``None`` if diff retrieval failed,
        the file is missing from ``pr_diffs_cache``, or a PR head ref mismatch
        was detected.  An empty set means the diff was successfully obtained
        but no functions were in the changed lines (e.g., only module-level
        import changes).
    """
    # When a prefetched PR snapshot was provided, never fall through to live PR
    # endpoints or local git on a cache miss (e.g. omitted large/binary patch).
    if pr_diffs_cache is not None:
        try:
            relative_path = str(file_path.relative_to(other=repo_root))
        except ValueError:
            relative_path = str(file_path)
        cached = pr_diffs_cache.get(relative_path)
        if cached is None:
            return None
        return _parse_diff_for_functions(
            diff_content=cached,
            new_source=new_source,
            old_source=old_source,
            new_tree=new_tree,
            old_tree=old_tree,
            file_path=file_path,
        )

    # Use GitHub API if available
    if github_pr_info:
        repo = github_pr_info["repo"]
        pr_number = github_pr_info["pr_number"]
        token = github_pr_info.get("token")

        try:
            relative_path = file_path.relative_to(other=repo_root)
        except ValueError:
            relative_path = file_path

        diff_content = get_pr_file_diff(
            repo=repo,
            pr_number=pr_number,
            file_path=str(relative_path),
            token=token,
            expected_head_sha=pr_head_ref,
        )
        if diff_content is None:
            return None  # Ref mismatch — do not fall back to local git diff
        if diff_content:
            return _parse_diff_for_functions(
                diff_content=diff_content,
                new_source=new_source,
                old_source=old_source,
                new_tree=new_tree,
                old_tree=old_tree,
                file_path=file_path,
            )
        if not is_checkout:
            return None  # Remote mode: no local fallback
        # Checkout mode: fall through to local git diff

    # Use local git
    target_ref = local_head_ref or "HEAD"
    try:
        succeeded, stdout, _ = run_command(
            command=["git", "diff", "-U3", f"{base_branch}...{target_ref}", "--", str(file_path)],
            verify_stderr=False,
            check=False,
            log_errors=False,
            cwd=repo_root,
            encoding="utf-8",
            timeout=10,
        )
        if succeeded:
            return _parse_diff_for_functions(
                diff_content=stdout,
                new_source=new_source,
                old_source=old_source,
                new_tree=new_tree,
                old_tree=old_tree,
                file_path=file_path,
            )
        return None  # git diff failed
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:  # fmt: skip
        logger.info(msg="Error getting modified function names", extra={"file": str(file_path), "error": str(exc)})
        return None  # Diff retrieval failed


def _collect_function_line_ranges(
    source: str | None = None,
    tree: ast.Module | None = None,
    file_path: Path | None = None,
) -> list[tuple[int, int, str]] | None:
    """Return ``(start_line, end_line, name)`` ranges for top-level functions.

    ``start_line`` includes decorator lines so decorator edits map directly to
    their decorated function.

    Args:
        source: Python source text, or ``None`` when unavailable.
        tree: Optional pre-parsed module AST; used directly without re-parsing
            ``source`` when provided.
        file_path: Optional file path for logging parse errors.

    Returns:
        List of ``(start_line, end_line, name)`` tuples for each top-level
        ``def`` / ``async def`` in the module, or ``None`` when neither
        ``tree`` nor parsable ``source`` is available.
    """
    parsed_tree = tree if tree is not None else _parse_module(source=source, file_path=file_path)
    if parsed_tree is None:
        return None
    ranges: list[tuple[int, int, str]] = []
    for node in parsed_tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start_line = (
                min(decorator.lineno for decorator in node.decorator_list) if node.decorator_list else node.lineno
            )
            end_line = node.end_lineno or node.lineno
            ranges.append((start_line, end_line, node.name))
    return ranges


def _parse_diff_for_functions_from_hunks(diff_content: str) -> set[str]:
    """Parse unified diff hunks heuristically to extract modified function names.

    Args:
        diff_content: Unified diff text.

    Returns:
        Set of modified function names inferred from diff hunk headers and
        changed/context lines.
    """
    modified: set[str] = set()
    current_function: str | None = None
    has_changes_in_function = False
    pending_decorator_change = False
    in_hunk = False

    for line in _split_lines_lf(text=diff_content):
        if line.startswith("diff --git "):
            if current_function and (has_changes_in_function or pending_decorator_change):
                modified.add(current_function)
            current_function = None
            has_changes_in_function = False
            pending_decorator_change = False
            in_hunk = False
            continue

        if line.startswith("@@"):
            if current_function and (has_changes_in_function or pending_decorator_change):
                modified.add(current_function)

            in_hunk = True
            match = re.search(pattern=r"@@.*@@\s*(?:async\s+)?def\s+(\w+)", string=line)
            if match:
                current_function = match.group(1)
                has_changes_in_function = False
                pending_decorator_change = False
            else:
                current_function = None
                pending_decorator_change = False
            continue

        if not in_hunk and line.startswith(("+++", "---")):
            continue

        if line.startswith(("+", "-")):
            stripped = line[1:].strip()
            if stripped and not stripped.startswith("#"):
                # Check if this line defines a new function — reset tracking
                func_match = re.match(pattern=r"(?:async\s+)?def\s+(\w+)\s*\(", string=stripped)
                if func_match:
                    # Save previous function if it had real (non-decorator) changes
                    if current_function and has_changes_in_function:
                        modified.add(current_function)
                    # Pending decorator belongs to the NEW function, not the old one
                    current_function = func_match.group(1)
                    has_changes_in_function = True
                    pending_decorator_change = False
                elif stripped.startswith("@"):
                    # Decorator line — defer until we know if it belongs to
                    # the current function or a newly appended one
                    pending_decorator_change = True
                else:
                    # Regular code change — commit any pending decorator
                    if pending_decorator_change:
                        has_changes_in_function = True
                        pending_decorator_change = False
                    has_changes_in_function = True
        elif line.startswith(" "):
            context_content = line[1:]
            context_func = re.match(pattern=r"^(?:async\s+)?def\s+(\w+)\s*\(", string=context_content)
            if context_func is None and pending_decorator_change:
                context_func = re.match(pattern=r"(?:async\s+)?def\s+(\w+)\s*\(", string=context_content.strip())
            if context_func:
                if current_function and has_changes_in_function:
                    modified.add(current_function)
                current_function = context_func.group(1)
                has_changes_in_function = pending_decorator_change
                pending_decorator_change = False

    if current_function and (has_changes_in_function or pending_decorator_change):
        modified.add(current_function)

    return modified


def _parse_diff_for_functions(
    diff_content: str,
    new_source: str | None = None,
    old_source: str | None = None,
    new_tree: ast.Module | None = None,
    old_tree: ast.Module | None = None,
    file_path: Path | None = None,
) -> set[str]:
    """Parse unified diff to extract modified top-level function names.

    Uses AST function line ranges from ``new_tree``/``new_source`` and
    ``old_tree``/``old_source`` when available so diff lines map accurately to
    their enclosing top-level definitions.  Falls back to (or unions with)
    hunk-based scanning whenever the relevant side's source is unavailable or
    unparsable.

    Args:
        diff_content: Unified diff text.
        new_source: Optional new-revision source for mapping ``+`` lines.
        old_source: Optional base-revision source for mapping ``-`` lines.
        new_tree: Optional pre-parsed new-revision AST module.
        old_tree: Optional pre-parsed base-revision AST module.
        file_path: Optional file path for logging parse errors.

    Returns:
        Set of modified top-level function names.
    """
    new_ranges = _collect_function_line_ranges(source=new_source, tree=new_tree, file_path=file_path)
    old_ranges = _collect_function_line_ranges(source=old_source, tree=old_tree, file_path=file_path)
    if new_ranges is None and old_ranges is None:
        return _parse_diff_for_functions_from_hunks(diff_content=diff_content)

    modified: set[str] = set()
    old_line_number = 0
    new_line_number = 0
    in_hunk = False
    has_unmapped_additions = False
    has_unmapped_deletions = False
    hunk_pattern = re.compile(pattern=r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

    for line in _split_lines_lf(text=diff_content):
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if line.startswith("@@"):
            hunk_match = hunk_pattern.match(string=line)
            if hunk_match:
                old_line_number = int(hunk_match.group(1))
                new_line_number = int(hunk_match.group(2))
                in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith("\\"):
            continue
        if line.startswith("+"):
            if new_ranges is None:
                has_unmapped_additions = True
            else:
                for start_line, end_line, func_name in new_ranges:
                    if start_line <= new_line_number <= end_line:
                        modified.add(func_name)
            new_line_number += 1
        elif line.startswith("-"):
            if old_ranges is None:
                has_unmapped_deletions = True
            else:
                for start_line, end_line, func_name in old_ranges:
                    if start_line <= old_line_number <= end_line:
                        modified.add(func_name)
            old_line_number += 1
        else:
            old_line_number += 1
            new_line_number += 1

    if has_unmapped_additions or has_unmapped_deletions:
        modified |= _parse_diff_for_functions_from_hunks(diff_content=diff_content)

    return modified


def _is_staticmethod_decorator(decorator: ast.expr) -> bool:
    """Return whether ``decorator`` represents ``@staticmethod`` or ``@builtins.staticmethod``.

    Args:
        decorator: Decorator AST expression on a class method.

    Returns:
        ``True`` if the decorator is ``staticmethod`` or ``builtins.staticmethod``.
    """
    if isinstance(decorator, ast.Name):
        return decorator.id == "staticmethod"
    if isinstance(decorator, ast.Attribute):
        return (
            isinstance(decorator.value, ast.Name)
            and decorator.value.id == "builtins"
            and decorator.attr == "staticmethod"
        )
    return False


def _annotation_references_class_or_self(
    annotation: ast.expr | None,
    class_name: str,
    allow_string_parse: bool = True,
) -> bool:
    """Return whether a parameter type annotation refers to ``class_name`` or ``Self``.

    Handles direct names (``Reader``, ``Self``), qualified attributes
    (``typing.Self``, ``typing_extensions.Self``), string forward references
    (``"Reader"``, ``"Self"``, ``"typing.Self"``), PEP 604 unions
    (``Reader | None``), and wrapper subscripts (``Optional[Reader]``,
    ``Union[Reader, None]``, ``Annotated[Reader, ...]``, ``type[Reader]``).

    Args:
        annotation: Parameter type annotation AST expression, or ``None``.
        class_name: Name of the enclosing class.
        allow_string_parse: Whether string literal forward references may be
            parsed once via ``ast.parse``.

    Returns:
        ``True`` if ``annotation`` references ``class_name`` or ``Self``.
    """
    if annotation is None:
        return False
    if isinstance(annotation, ast.Name):
        return annotation.id in {class_name, "Self"}
    if isinstance(annotation, ast.Attribute):
        if annotation.attr == class_name:
            return True
        return (
            annotation.attr == "Self"
            and isinstance(annotation.value, ast.Name)
            and annotation.value.id in {"typing", "typing_extensions"}
        )
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        raw_annotation = annotation.value.strip()
        if raw_annotation in {class_name, "Self", "typing.Self", "typing_extensions.Self"}:
            return True
        if not allow_string_parse:
            return False
        try:
            parsed_expr = ast.parse(source=raw_annotation, mode="eval").body
        except SyntaxError as exc:
            logger.info(
                msg="Ignoring unparsable string annotation during receiver detection",
                extra={"class_name": class_name, "annotation": raw_annotation, "error": str(exc)},
            )
            return False
        return _annotation_references_class_or_self(
            annotation=parsed_expr,
            class_name=class_name,
            allow_string_parse=False,
        )
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _annotation_references_class_or_self(
            annotation=annotation.left,
            class_name=class_name,
            allow_string_parse=allow_string_parse,
        ) or _annotation_references_class_or_self(
            annotation=annotation.right,
            class_name=class_name,
            allow_string_parse=allow_string_parse,
        )
    if isinstance(annotation, ast.Subscript):
        if _annotation_references_class_or_self(
            annotation=annotation.value,
            class_name=class_name,
            allow_string_parse=allow_string_parse,
        ):
            return True
        wrapper_name: str | None = None
        if isinstance(annotation.value, ast.Name):
            wrapper_name = annotation.value.id
        elif isinstance(annotation.value, ast.Attribute):
            wrapper_name = annotation.value.attr
        if wrapper_name in {"Optional", "Union", "type", "Type"}:
            if isinstance(annotation.slice, ast.Tuple):
                return any(
                    _annotation_references_class_or_self(
                        annotation=element,
                        class_name=class_name,
                        allow_string_parse=allow_string_parse,
                    )
                    for element in annotation.slice.elts
                )
            return _annotation_references_class_or_self(
                annotation=annotation.slice,
                class_name=class_name,
                allow_string_parse=allow_string_parse,
            )
        if wrapper_name == "Annotated":
            if isinstance(annotation.slice, ast.Tuple) and annotation.slice.elts:
                return _annotation_references_class_or_self(
                    annotation=annotation.slice.elts[0],
                    class_name=class_name,
                    allow_string_parse=allow_string_parse,
                )
            return _annotation_references_class_or_self(
                annotation=annotation.slice,
                class_name=class_name,
                allow_string_parse=allow_string_parse,
            )
    return False


def _is_known_receiver_expr(expr: ast.expr, current_receivers: set[str]) -> bool:
    """Return whether an argument expression passes a known class/instance receiver.

    Args:
        expr: Call argument AST expression.
        current_receivers: Known receiver variable names in the enclosing scope
            (including ``class_node.name`` and bound receiver parameters).

    Returns:
        ``True`` if ``expr`` is a known receiver name (e.g. ``self``, ``cls``,
        custom receiver parameter) or direct instantiation (``ClassName(...)``
        or ``cls(...)``).
    """
    if isinstance(expr, ast.Name):
        return expr.id in current_receivers
    return isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in current_receivers


def _expr_contains_receiver_name(expr: ast.expr, receiver_names: set[str]) -> bool:
    """Return whether ``expr`` references any variable name in ``receiver_names``.

    Args:
        expr: AST expression to inspect.
        receiver_names: Known receiver variable names and local aliases.

    Returns:
        ``True`` if any ``ast.Name`` node in ``expr`` matches ``receiver_names``.
    """
    return any(isinstance(node, ast.Name) and node.id in receiver_names for node in ast.walk(expr))


def _is_super_target_expr(expr: ast.expr, super_aliases: set[str]) -> bool:
    """Return whether ``expr`` evaluates to a ``super(...)`` proxy targeting base classes.

    Args:
        expr: Target AST expression (e.g. ``attr.value``).
        super_aliases: Local variable names aliased to ``super(...)``.

    Returns:
        ``True`` if ``expr`` is ``super(...)`` or a local alias of ``super(...)``.
    """
    if isinstance(expr, ast.Name):
        return expr.id in super_aliases
    return isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "super"


def _collect_local_super_aliases(
    method_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> set[str]:
    """Return local variable names aliased to ``super(...)`` inside ``method_node``.

    Args:
        method_node: Method AST node to inspect.

    Returns:
        Set of local variable names bound to ``super(...)`` or aliases thereof.
    """
    super_aliases: set[str] = set()
    assignments: list[tuple[str, ast.expr]] = []
    for walked_node in ast.walk(method_node):
        if isinstance(walked_node, ast.Assign):
            for target in walked_node.targets:
                if isinstance(target, ast.Name):
                    assignments.append((target.id, walked_node.value))
        elif (
            isinstance(walked_node, ast.AnnAssign)
            and isinstance(walked_node.target, ast.Name)
            and walked_node.value is not None
        ):
            assignments.append((walked_node.target.id, walked_node.value))
        elif isinstance(walked_node, ast.NamedExpr):
            assignments.append((walked_node.target.id, walked_node.value))

    def expr_may_be_super(expr: ast.expr) -> bool:
        if _is_super_target_expr(expr=expr, super_aliases=super_aliases):
            return True
        if isinstance(expr, ast.BoolOp):
            return any(expr_may_be_super(expr=operand) for operand in expr.values)
        if isinstance(expr, ast.IfExp):
            return expr_may_be_super(expr=expr.body) or expr_may_be_super(expr=expr.orelse)
        return False

    changed = True
    while changed:
        changed = False
        for target_name, value_expr in assignments:
            if target_name not in super_aliases and expr_may_be_super(expr=value_expr):
                super_aliases.add(target_name)
                changed = True

    return super_aliases


def _is_receiver_target_expr(expr: ast.expr, current_receivers: set[str]) -> bool:
    """Return whether ``expr`` targets this class or an instance of it.

    Recognizes direct receivers and instantiations (``_is_known_receiver_expr``),
    ``type(<receiver>)``, and nested calls whose callable is a receiver target
    (e.g. ``type(<receiver>)()``).  Does not match ``super(...)`` proxies, which
    dispatch to base classes rather than the current class.

    Args:
        expr: Receiver target AST expression (e.g. ``attr.value``).
        current_receivers: Known receiver names and local aliases in scope.

    Returns:
        ``True`` if ``expr`` targets this class or an instance of it.
    """
    if _is_known_receiver_expr(expr=expr, current_receivers=current_receivers):
        return True
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Name):
            if (
                expr.func.id == "type"
                and len(expr.args) == 1
                and not expr.keywords
                and (
                    _is_known_receiver_expr(expr=expr.args[0], current_receivers=current_receivers)
                    or _expr_contains_receiver_name(expr=expr.args[0], receiver_names=current_receivers)
                )
            ):
                return True
        if _is_receiver_target_expr(expr=expr.func, current_receivers=current_receivers):
            return True
    return False


def _is_simple_receiver_arg_expr(expr: ast.expr, current_receivers: set[str]) -> bool:
    """Return whether ``expr`` is a simple expression that may evaluate to a receiver.

    Handles direct receivers/instantiations and receiver targets
    (``type(self)``, ``super()``, ``ClassName()``, ``type(self)()``), receiver
    attribute accesses (``self.parent``), method calls on receiver targets
    (``self.clone()``, ``cls.create()``), boolean fallbacks (``other or self``),
    and conditional expressions (``self if flag else Reader()``) whose
    receiver-containing operands are themselves simple receiver expressions.

    Args:
        expr: Call argument AST expression.
        current_receivers: Known receiver names and local aliases in scope.

    Returns:
        ``True`` when ``expr`` can be bound directly to a ``@staticmethod``
        parameter as a receiver.
    """
    if _is_receiver_target_expr(expr=expr, current_receivers=current_receivers):
        return True
    if isinstance(expr, ast.Attribute):
        return _is_receiver_target_expr(
            expr=expr.value,
            current_receivers=current_receivers,
        ) or _is_simple_receiver_arg_expr(
            expr=expr.value,
            current_receivers=current_receivers,
        )
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        return _is_receiver_target_expr(
            expr=expr.func.value,
            current_receivers=current_receivers,
        ) or _is_simple_receiver_arg_expr(
            expr=expr.func.value,
            current_receivers=current_receivers,
        )
    if isinstance(expr, ast.BoolOp):
        receiver_operands = [
            operand
            for operand in expr.values
            if _is_receiver_target_expr(expr=operand, current_receivers=current_receivers)
            or _expr_contains_receiver_name(expr=operand, receiver_names=current_receivers)
        ]
        return bool(receiver_operands) and all(
            _is_simple_receiver_arg_expr(expr=operand, current_receivers=current_receivers)
            for operand in receiver_operands
        )
    if isinstance(expr, ast.IfExp):
        receiver_branches = [
            branch
            for branch in (expr.body, expr.orelse)
            if _is_receiver_target_expr(expr=branch, current_receivers=current_receivers)
            or _expr_contains_receiver_name(expr=branch, receiver_names=current_receivers)
        ]
        return bool(receiver_branches) and all(
            _is_simple_receiver_arg_expr(expr=branch, current_receivers=current_receivers)
            for branch in receiver_branches
        )
    return False


def _collect_local_receiver_aliases(
    method_node: ast.FunctionDef | ast.AsyncFunctionDef,
    base_receivers: set[str],
) -> set[str]:
    """Return ``base_receivers`` extended with simple local receiver aliases.

    Propagates simple receiver assignments (``target = self``,
    ``target = cls()``, ``target = ClassName()``, ``target = type(self)``,
    ``target = super()``, ``target = self.clone()``, ``target = other or self``,
    annotated assignments, walrus bindings, and chains through local aliases)
    to fixed point.

    Args:
        method_node: Method AST node to inspect.
        base_receivers: Known receiver variable names in scope.

    Returns:
        Set of known receiver names including derived local aliases.
    """
    known_receivers = set(base_receivers)
    assignments: list[tuple[str, ast.expr]] = []
    for child in ast.walk(method_node):
        if isinstance(child, ast.Assign):
            for target in child.targets:
                if isinstance(target, ast.Name):
                    assignments.append((target.id, child.value))
        elif isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name) and child.value is not None:
            assignments.append((child.target.id, child.value))
        elif isinstance(child, ast.NamedExpr):
            assignments.append((child.target.id, child.value))

    changed = True
    while changed:
        changed = False
        for target_name, value_expr in assignments:
            if target_name not in known_receivers and _is_simple_receiver_arg_expr(
                expr=value_expr,
                current_receivers=known_receivers,
            ):
                known_receivers.add(target_name)
                changed = True

    return known_receivers


def _resolve_same_module_base_classes(
    class_node: ast.ClassDef,
    module_classes: dict[str, ast.ClassDef] | None,
) -> tuple[list[ast.ClassDef], bool]:
    """Resolve same-module base classes of ``class_node`` in inheritance order.

    Args:
        class_node: Class definition whose base classes should be resolved.
        module_classes: Optional mapping of unambiguous top-level class names
            to ``ast.ClassDef`` nodes in the same module.

    Returns:
        Tuple ``(resolved_bases, has_unresolved_base)`` where ``resolved_bases``
        lists same-module ancestor ``ClassDef`` nodes and
        ``has_unresolved_base`` is ``True`` if any base expression could not be
        resolved to a same-module class (excluding ``object``).
    """
    resolved_bases: list[ast.ClassDef] = []
    has_unresolved_base = False
    visited: set[str] = {class_node.name}

    def collect_bases(current_class: ast.ClassDef) -> None:
        nonlocal has_unresolved_base
        for base_expr in current_class.bases:
            if isinstance(base_expr, ast.Name):
                if base_expr.id == "object":
                    continue
                if module_classes is not None and base_expr.id in module_classes:
                    if base_expr.id not in visited:
                        visited.add(base_expr.id)
                        base_class_node = module_classes[base_expr.id]
                        resolved_bases.append(base_class_node)
                        collect_bases(current_class=base_class_node)
                else:
                    has_unresolved_base = True
            else:
                has_unresolved_base = True

    collect_bases(current_class=class_node)
    return resolved_bases, has_unresolved_base


def _resolve_base_super_call_members(
    class_node: ast.ClassDef,
    super_call: ast.Call,
    caller_receivers: set[str],
    declared_members: set[str],
    search_bases: list[ast.ClassDef],
    has_unresolved_base: bool,
    module_classes: dict[str, ast.ClassDef] | None,
    visited_base_methods: frozenset[tuple[str, str]] = frozenset(),
) -> set[str] | None:
    """Resolve receiver member accesses triggered by a ``super().<method>(...)`` call.

    Searches same-module base classes in ``search_bases`` for ``super_call.func.attr``
    and inspects which receiver attributes/members the base method reads on the
    forwarded receiver (handling ``@staticmethod``, ``@classmethod``, and
    instance methods as well as chained base calls).  Returns ``None`` to signal
    fail-closed behavior when the base method or receiver forwarding cannot be
    statically resolved.

    Args:
        class_node: Subclass AST node being analyzed.
        super_call: Call AST node whose ``func`` is an ``ast.Attribute`` on a
            ``super(...)`` target or base class reference.
        caller_receivers: Known receiver names in the calling method's scope.
        declared_members: Declared member names on ``class_node``.
        search_bases: Ordered same-module base ``ClassDef`` nodes to search.
        has_unresolved_base: Whether any base class in the hierarchy could not
            be statically resolved in the same module.
        module_classes: Mapping of unambiguous top-level class names in the module.
        visited_base_methods: Cycle guard of ``(base_class_name, method_name)`` pairs.

    Returns:
        Set of accessed receiver member names when statically resolved, or
        ``None`` when resolution must fail closed.
    """
    if not isinstance(super_call.func, ast.Attribute):
        return None
    target_attr = super_call.func.attr
    has_unpacking = any(isinstance(arg, ast.Starred) for arg in super_call.args) or any(
        keyword.arg is None for keyword in super_call.keywords
    )
    forwards_receiver_arg = any(
        _is_simple_receiver_arg_expr(expr=arg, current_receivers=caller_receivers)
        or _expr_contains_receiver_name(expr=arg, receiver_names=caller_receivers)
        for arg in super_call.args
    ) or any(
        _is_simple_receiver_arg_expr(expr=keyword.value, current_receivers=caller_receivers)
        or _expr_contains_receiver_name(expr=keyword.value, receiver_names=caller_receivers)
        for keyword in super_call.keywords
    )

    owner_base: ast.ClassDef | None = None
    base_method_nodes: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    has_non_method_binding = False
    for base_class in search_bases:
        matched_methods: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        matched_non_method = False
        for base_stmt in ast.iter_child_nodes(base_class):
            if isinstance(base_stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and base_stmt.name == target_attr:
                matched_methods.append(base_stmt)
            elif isinstance(base_stmt, ast.Assign):
                if any(isinstance(target, ast.Name) and target.id == target_attr for target in base_stmt.targets):
                    matched_non_method = True
            elif (
                isinstance(base_stmt, ast.AnnAssign)
                and isinstance(base_stmt.target, ast.Name)
                and base_stmt.target.id == target_attr
            ):
                matched_non_method = True
        if matched_methods or matched_non_method:
            owner_base = base_class
            base_method_nodes = matched_methods
            has_non_method_binding = matched_non_method
            break

    if owner_base is None:
        if has_unresolved_base:
            return None
        for base_class in search_bases:
            if any(
                isinstance(base_stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and base_stmt.name == "__getattr__"
                for base_stmt in ast.iter_child_nodes(base_class)
            ):
                return None
        return set()

    if has_non_method_binding or not base_method_nodes:
        return None

    visit_key = (owner_base.name, target_attr)
    if visit_key in visited_base_methods:
        return set()
    next_visited = visited_base_methods | {visit_key}

    owner_bases, owner_has_unresolved_base = _resolve_same_module_base_classes(
        class_node=owner_base,
        module_classes=module_classes,
    )
    class_bases, class_has_unresolved_base = _resolve_same_module_base_classes(
        class_node=class_node,
        module_classes=module_classes,
    )
    receiver_search_bases: list[ast.ClassDef] = list(class_bases)
    seen_receiver_base_names = {base.name for base in receiver_search_bases}
    for base in search_bases:
        if base.name not in seen_receiver_base_names:
            receiver_search_bases.append(base)
            seen_receiver_base_names.add(base.name)
    receiver_has_unresolved_base = class_has_unresolved_base or has_unresolved_base
    accessed_members: set[str] = set()
    for base_method in base_method_nodes:
        is_static = any(_is_staticmethod_decorator(decorator=decorator) for decorator in base_method.decorator_list)
        pos_params = [*base_method.args.posonlyargs, *base_method.args.args]
        kw_params = {param.arg for param in [*base_method.args.args, *base_method.args.kwonlyargs]}
        bound_receivers: set[str] = set()

        if is_static:
            if has_unpacking:
                return None
            for param in [*pos_params, *base_method.args.kwonlyargs]:
                if (
                    param.arg == "self"
                    or _annotation_references_class_or_self(
                        annotation=param.annotation,
                        class_name=class_node.name,
                    )
                    or _annotation_references_class_or_self(
                        annotation=param.annotation,
                        class_name=owner_base.name,
                    )
                ):
                    bound_receivers.add(param.arg)
            for var_param in (base_method.args.vararg, base_method.args.kwarg):
                if var_param is not None and (
                    _annotation_references_class_or_self(
                        annotation=var_param.annotation,
                        class_name=class_node.name,
                    )
                    or _annotation_references_class_or_self(
                        annotation=var_param.annotation,
                        class_name=owner_base.name,
                    )
                ):
                    return None
            pos_offset = 0
        else:
            if pos_params:
                bound_receivers.add(pos_params[0].arg)
            if has_unpacking and forwards_receiver_arg:
                return None
            pos_offset = 1

        if not has_unpacking:
            for arg_index, arg_expr in enumerate(super_call.args):
                if _is_simple_receiver_arg_expr(expr=arg_expr, current_receivers=caller_receivers):
                    param_index = arg_index + pos_offset
                    if param_index < len(pos_params):
                        bound_receivers.add(pos_params[param_index].arg)
                    elif base_method.args.vararg is not None:
                        return None
                elif _expr_contains_receiver_name(expr=arg_expr, receiver_names=caller_receivers):
                    return None
            for keyword in super_call.keywords:
                if keyword.arg is None:
                    continue
                if _is_simple_receiver_arg_expr(expr=keyword.value, current_receivers=caller_receivers):
                    if keyword.arg in kw_params:
                        bound_receivers.add(keyword.arg)
                    elif base_method.args.kwarg is not None:
                        return None
                elif _expr_contains_receiver_name(expr=keyword.value, receiver_names=caller_receivers):
                    return None

        base_local_receivers = _collect_local_receiver_aliases(
            method_node=base_method,
            base_receivers=bound_receivers,
        )
        base_super_aliases = _collect_local_super_aliases(method_node=base_method)
        for walked_node in ast.walk(base_method):
            if (
                isinstance(walked_node, ast.Call)
                and isinstance(walked_node.func, ast.Attribute)
                and _is_super_target_expr(expr=walked_node.func.value, super_aliases=base_super_aliases)
            ):
                nested_members = _resolve_base_super_call_members(
                    class_node=class_node,
                    super_call=walked_node,
                    caller_receivers=base_local_receivers,
                    declared_members=declared_members,
                    search_bases=owner_bases,
                    has_unresolved_base=owner_has_unresolved_base,
                    module_classes=module_classes,
                    visited_base_methods=next_visited,
                )
                if nested_members is None:
                    return None
                accessed_members.update(nested_members)
            elif (
                isinstance(walked_node, ast.Call)
                and isinstance(walked_node.func, ast.Attribute)
                and isinstance(walked_node.func.value, ast.Name)
                and walked_node.func.value.id == owner_base.name
            ):
                nested_members = _resolve_base_super_call_members(
                    class_node=class_node,
                    super_call=walked_node,
                    caller_receivers=base_local_receivers,
                    declared_members=declared_members,
                    search_bases=[owner_base],
                    has_unresolved_base=False,
                    module_classes=module_classes,
                    visited_base_methods=next_visited,
                )
                if nested_members is None:
                    return None
                accessed_members.update(nested_members)
            elif (
                isinstance(walked_node, ast.Call)
                and isinstance(walked_node.func, ast.Attribute)
                and _is_receiver_target_expr(expr=walked_node.func.value, current_receivers=base_local_receivers)
            ):
                accessed_members.add(walked_node.func.attr)
                if walked_node.func.attr not in declared_members:
                    nested_members = _resolve_base_super_call_members(
                        class_node=class_node,
                        super_call=walked_node,
                        caller_receivers=base_local_receivers,
                        declared_members=declared_members,
                        search_bases=receiver_search_bases,
                        has_unresolved_base=receiver_has_unresolved_base,
                        module_classes=module_classes,
                        visited_base_methods=next_visited,
                    )
                    if nested_members is None:
                        return None
                    accessed_members.update(nested_members)
            elif (
                isinstance(walked_node, ast.Attribute)
                and _is_receiver_target_expr(expr=walked_node.value, current_receivers=base_local_receivers)
                and (isinstance(walked_node.ctx, ast.Load) or walked_node.attr in declared_members)
            ):
                accessed_members.add(walked_node.attr)

    return accessed_members


def _analyze_intra_class_call_graph(
    class_node: ast.ClassDef,
    module_classes: dict[str, ast.ClassDef] | None = None,
) -> tuple[dict[str, set[str]], bool]:
    """Build intra-class call graph and detect unresolved ``@staticmethod`` forwarding.

    Tracks calls and attribute accesses through:
    - Each non-``@staticmethod`` method's first positional parameter (handling
      custom receiver names as well as ``self`` and ``cls``) and simple local
      receiver aliases.
    - ``<ClassName>.<attr>``, ``<ClassName>().<attr>``, ``cls().<attr>``, and
      ``type(<receiver>).<attr>``.
    - ``super().<attr>`` (and local aliases of ``super()``), resolved against
      same-module base classes in ``module_classes`` (checking which members of
      the forwarded receiver the base method reads, and failing closed for the
      calling method if the base class or forwarding cannot be statically
      resolved).
    - ``@staticmethod`` parameters explicitly named ``"self"``, annotated as
      ``class_node.name`` / ``Self`` / ``typing.Self`` (including generic
      subscripts and module-qualified names), or bound to a known receiver
      argument at an intra-class call site (iterated to fixed point when
      staticmethods forward receivers to other staticmethods).

    When an intra-class call to a ``@staticmethod`` uses ``*args``/``**kwargs``
    unpacking, forwards a receiver into a staticmethod's ``*args``/``**kwargs``
    parameter or an annotated ``*vararg``/``**kwarg``, passes an unresolvable
    expression containing a receiver, or references a ``@staticmethod`` as a
    first-class value (including in class statements, method decorators, or
    default parameter expressions), returns
    ``has_unresolved_staticmethod_forwarding=True`` so member narrowing falls
    back to whole-class impact.  Unannotated ``@staticmethod`` parameters that
    are not named ``"self"`` and never receive an instance from an intra-class
    call site remain excluded.

    Args:
        class_node: AST ``ClassDef`` node.
        module_classes: Optional mapping of unambiguous top-level class names
            to ``ast.ClassDef`` nodes in the same module for ``super()``
            base-class resolution.

    Returns:
        Tuple ``(call_graph, has_unresolved_staticmethod_forwarding)`` where
        ``call_graph`` maps each method name to its referenced member names.
    """
    declared_members: set[str] = set()
    method_nodes: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    static_methods: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    receiver_params_by_method_id: dict[int, set[str]] = {}
    non_method_statements: list[ast.stmt] = []
    has_unresolved_staticmethod_forwarding = False

    for child in ast.iter_child_nodes(class_node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            declared_members.add(child.name)
            method_nodes.append(child)
            is_staticmethod = any(_is_staticmethod_decorator(decorator=decorator) for decorator in child.decorator_list)
            initial_receivers: set[str] = set()
            if is_staticmethod:
                static_methods.setdefault(child.name, []).append(child)
                all_static_params = [*child.args.posonlyargs, *child.args.args, *child.args.kwonlyargs]
                for param in all_static_params:
                    if param.arg == "self" or _annotation_references_class_or_self(
                        annotation=param.annotation,
                        class_name=class_node.name,
                    ):
                        initial_receivers.add(param.arg)
                for var_param in (child.args.vararg, child.args.kwarg):
                    if var_param is not None and _annotation_references_class_or_self(
                        annotation=var_param.annotation,
                        class_name=class_node.name,
                    ):
                        has_unresolved_staticmethod_forwarding = True
            else:
                positional_args = [*child.args.posonlyargs, *child.args.args]
                if positional_args:
                    initial_receivers.add(positional_args[0].arg)
            receiver_params_by_method_id[id(child)] = initial_receivers
        elif isinstance(child, ast.Assign):
            non_method_statements.append(child)
            for target in child.targets:
                if isinstance(target, ast.Name):
                    declared_members.add(target.id)
        elif isinstance(child, ast.AnnAssign):
            non_method_statements.append(child)
            if isinstance(child.target, ast.Name):
                declared_members.add(child.target.id)
        elif isinstance(child, ast.stmt):
            non_method_statements.append(child)

    if static_methods:
        class_scope_roots: list[ast.AST] = list(non_method_statements)
        for method_node in method_nodes:
            class_scope_roots.extend(method_node.decorator_list)
            class_scope_roots.extend(method_node.args.defaults)
            class_scope_roots.extend(
                default_expr for default_expr in method_node.args.kw_defaults if default_expr is not None
            )

        for root_node in class_scope_roots:
            for expr_node in ast.walk(root_node):
                if (
                    isinstance(expr_node, ast.Name)
                    and isinstance(expr_node.ctx, ast.Load)
                    and expr_node.id in static_methods
                ):
                    has_unresolved_staticmethod_forwarding = True
                    break
                if (
                    isinstance(expr_node, ast.Attribute)
                    and isinstance(expr_node.value, ast.Name)
                    and expr_node.value.id == class_node.name
                    and expr_node.attr in static_methods
                ):
                    has_unresolved_staticmethod_forwarding = True
                    break
            if has_unresolved_staticmethod_forwarding:
                break

        changed = True
        while changed:
            changed = False
            for method_node in method_nodes:
                current_receivers = _collect_local_receiver_aliases(
                    method_node=method_node,
                    base_receivers={class_node.name} | receiver_params_by_method_id[id(method_node)],
                )
                call_func_ids: set[int] = set()
                for child in ast.walk(method_node):
                    if isinstance(child, ast.Call):
                        call_func_ids.add(id(child.func))
                        if isinstance(child.func, ast.Attribute) and child.func.attr in static_methods:
                            if _is_receiver_target_expr(
                                expr=child.func.value,
                                current_receivers=current_receivers,
                            ):
                                has_unpacking = any(isinstance(arg, ast.Starred) for arg in child.args) or any(
                                    keyword.arg is None for keyword in child.keywords
                                )
                                if has_unpacking:
                                    has_unresolved_staticmethod_forwarding = True
                                    continue
                                for static_node in static_methods[child.func.attr]:
                                    static_receivers = receiver_params_by_method_id[id(static_node)]
                                    pos_params = [*static_node.args.posonlyargs, *static_node.args.args]
                                    kw_params = {
                                        param.arg for param in [*static_node.args.args, *static_node.args.kwonlyargs]
                                    }
                                    for arg_index, arg_expr in enumerate(child.args):
                                        if _is_simple_receiver_arg_expr(
                                            expr=arg_expr,
                                            current_receivers=current_receivers,
                                        ):
                                            if arg_index < len(pos_params):
                                                param_name = pos_params[arg_index].arg
                                                if param_name not in static_receivers:
                                                    static_receivers.add(param_name)
                                                    changed = True
                                            elif static_node.args.vararg is not None:
                                                has_unresolved_staticmethod_forwarding = True
                                        elif _expr_contains_receiver_name(
                                            expr=arg_expr,
                                            receiver_names=current_receivers,
                                        ):
                                            has_unresolved_staticmethod_forwarding = True
                                    for keyword in child.keywords:
                                        if keyword.arg is None:
                                            continue
                                        if _is_simple_receiver_arg_expr(
                                            expr=keyword.value,
                                            current_receivers=current_receivers,
                                        ):
                                            if keyword.arg in kw_params:
                                                if keyword.arg not in static_receivers:
                                                    static_receivers.add(keyword.arg)
                                                    changed = True
                                            elif static_node.args.kwarg is not None:
                                                has_unresolved_staticmethod_forwarding = True
                                        elif _expr_contains_receiver_name(
                                            expr=keyword.value,
                                            receiver_names=current_receivers,
                                        ):
                                            has_unresolved_staticmethod_forwarding = True
                            elif _expr_contains_receiver_name(
                                expr=child.func.value,
                                receiver_names=current_receivers,
                            ):
                                has_unresolved_staticmethod_forwarding = True
                for child in ast.walk(method_node):
                    if (
                        isinstance(child, ast.Attribute)
                        and id(child) not in call_func_ids
                        and child.attr in static_methods
                        and (
                            _is_receiver_target_expr(expr=child.value, current_receivers=current_receivers)
                            or _expr_contains_receiver_name(expr=child.value, receiver_names=current_receivers)
                        )
                    ):
                        has_unresolved_staticmethod_forwarding = True

    resolved_bases, has_unresolved_base = _resolve_same_module_base_classes(
        class_node=class_node,
        module_classes=module_classes,
    )
    call_graph: dict[str, set[str]] = {}
    for method_node in method_nodes:
        receiver_names = _collect_local_receiver_aliases(
            method_node=method_node,
            base_receivers={class_node.name} | receiver_params_by_method_id[id(method_node)],
        )
        super_aliases = _collect_local_super_aliases(method_node=method_node)
        super_call_func_ids: set[int] = set()
        callees: set[str] = set()
        for child in ast.walk(method_node):
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and _is_super_target_expr(expr=child.func.value, super_aliases=super_aliases)
            ):
                super_call_func_ids.add(id(child.func))
                call_bases = resolved_bases
                call_has_unresolved_base = has_unresolved_base
                if (
                    isinstance(child.func.value, ast.Call)
                    and isinstance(child.func.value.func, ast.Name)
                    and child.func.value.func.id == "super"
                    and child.func.value.args
                ):
                    first_super_arg = child.func.value.args[0]
                    if isinstance(first_super_arg, ast.Name) and first_super_arg.id == class_node.name:
                        call_bases = resolved_bases
                        call_has_unresolved_base = has_unresolved_base
                    elif (
                        isinstance(first_super_arg, ast.Name)
                        and module_classes is not None
                        and first_super_arg.id in module_classes
                    ):
                        call_bases, call_has_unresolved_base = _resolve_same_module_base_classes(
                            class_node=module_classes[first_super_arg.id],
                            module_classes=module_classes,
                        )
                    else:
                        call_bases = []
                        call_has_unresolved_base = True
                resolved_base_members = _resolve_base_super_call_members(
                    class_node=class_node,
                    super_call=child,
                    caller_receivers=receiver_names,
                    declared_members=declared_members,
                    search_bases=call_bases,
                    has_unresolved_base=call_has_unresolved_base,
                    module_classes=module_classes,
                )
                if resolved_base_members is None:
                    callees.update(declared_members)
                else:
                    callees.update(resolved_base_members)
            elif (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and _is_receiver_target_expr(expr=child.func.value, current_receivers=receiver_names)
            ):
                callees.add(child.func.attr)
            elif (
                isinstance(child, ast.Attribute)
                and _is_receiver_target_expr(expr=child.value, current_receivers=receiver_names)
                and (isinstance(child.ctx, ast.Load) or child.attr in declared_members)
            ):
                callees.add(child.attr)
        for child in ast.walk(method_node):
            if (
                isinstance(child, ast.Attribute)
                and id(child) not in super_call_func_ids
                and _is_super_target_expr(expr=child.value, super_aliases=super_aliases)
            ):
                if has_unresolved_base:
                    callees.update(declared_members)
                else:
                    matched_base_static = False
                    for base_class in resolved_bases:
                        for base_stmt in ast.iter_child_nodes(base_class):
                            if isinstance(base_stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                                base_stmt.name == child.attr
                            ):
                                if any(
                                    _is_staticmethod_decorator(decorator=decorator)
                                    for decorator in base_stmt.decorator_list
                                ):
                                    matched_base_static = True
                                break
                        if matched_base_static:
                            break
                    if matched_base_static:
                        callees.update(declared_members)
                    else:
                        callees.add(child.attr)
        call_graph.setdefault(method_node.name, set()).update(callees)
    return call_graph, has_unresolved_staticmethod_forwarding


def _build_intra_class_call_graph(class_node: ast.ClassDef) -> dict[str, set[str]]:
    """Build intra-class dependency graph of member calls and attribute accesses.

    Tracks calls and attribute accesses through each method's actual first
    positional parameter (for non-``@staticmethod`` methods, handling custom
    receiver names such as ``instance`` or ``klass`` as well as ``self`` and
    ``cls``), through ``<ClassName>.<attr>``, and through ``@staticmethod``
    parameters explicitly named ``"self"``, annotated as ``class_node.name`` /
    ``Self``, or forwarded a known receiver at an intra-class call site.
    Unannotated ``@staticmethod`` parameters not receiving an instance remain
    excluded.

    Args:
        class_node: AST ClassDef node.

    Returns:
        Mapping of method name to set of referenced member names.
    """
    call_graph, _ = _analyze_intra_class_call_graph(class_node=class_node)
    return call_graph


def _expand_modified_members_transitively(
    directly_modified: set[str],
    internal_calls: dict[str, set[str]],
) -> set[str]:
    """Expand modified members to include transitive callers.

    If method A calls self.B() and B is modified, A is transitively affected.
    Uses fixed-point iteration.

    Args:
        directly_modified: Set of directly modified member names.
        internal_calls: Mapping of method -> set of self.X() callees.

    Returns:
        Expanded set including transitive callers.
    """
    expanded = set(directly_modified)
    changed = True
    while changed:
        changed = False
        for caller, callees in internal_calls.items():
            if caller not in expanded and callees & expanded:
                expanded.add(caller)
                changed = True
    return expanded


def _parse_test_name(test_name: str) -> tuple[str | None, str]:
    """Parse pytest test name into class name and method name.

    Handles ClassName::test_method[param] format, stripping
    parametrization suffixes.

    Args:
        test_name: Pytest test name, possibly with class prefix and params.

    Returns:
        Tuple of (class_name, method_name) where class_name is None
        for function-level tests.
    """
    class_name: str | None = None
    method_name = test_name
    if "::" in test_name:
        parts = test_name.split("::")
        class_name = parts[0]
        method_name = parts[1]
    if "[" in method_name:
        method_name = method_name.split("[")[0]
    return class_name, method_name


def _find_test_function_node(
    tree: ast.AST,
    actual_test_name: str,
    class_name_prefix: str | None,
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """Find a test function node in an AST by name.

    Args:
        tree: Parsed AST of the test file.
        actual_test_name: Function name (without parametrization suffix).
        class_name_prefix: Class name if test is inside a class, None otherwise.

    Returns:
        The function/async function AST node, or None if not found.
    """
    parent_map: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_map[child] = parent

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == actual_test_name:
            if class_name_prefix is not None:
                parent = parent_map.get(node)
                if isinstance(parent, ast.ClassDef) and parent.name == class_name_prefix:
                    return node
            else:
                return node
    return None


def _collect_test_attribute_accesses(
    test_file: Path,
    test_name: str,
) -> set[str] | None:
    """Collect attribute accesses from a test function body.

    Args:
        test_file: Path to the test file.
        test_name: Test name, possibly in ClassName::test_name format.

    Returns:
        Set of accessed attribute names, or None if dynamic access detected
        (conservative fallback). Always includes __init__ when the class
        name appears as a constructor call.
    """
    try:
        source = test_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(test_file))
    except (SyntaxError, UnicodeDecodeError, OSError):  # fmt: skip
        return None

    class_name_prefix, actual_test_name = _parse_test_name(test_name=test_name)
    target_node = _find_test_function_node(
        tree=tree,
        actual_test_name=actual_test_name,
        class_name_prefix=class_name_prefix,
    )

    if target_node is None:
        return None

    collector = AttributeAccessCollector()
    collector.visit(node=target_node)

    if collector.has_dynamic_access:
        return None

    # Include __init__ if any class name appears as a constructor call in the function
    call_visitor = FunctionCallVisitor()
    call_visitor.visit(node=target_node)
    for call_name in call_visitor.function_calls:
        if call_name and call_name[0].isupper():
            collector.accessed_attrs.add("__init__")
            break

    return collector.accessed_attrs


def _collect_test_function_calls(
    test_file: Path,
    test_name: str,
) -> set[str] | None:
    """Collect function call and symbol reference names from a test function.

    Used to determine if a test actually calls or references specific imported
    symbols, enabling narrowing away file-level imports that only sibling tests
    use.

    Args:
        test_file: Path to the test file.
        test_name: Test name, possibly in ClassName::test_name format.

    Returns:
        Set of called or referenced symbol names, or None if the test function
        cannot be found (conservative fallback).
    """
    try:
        source = test_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(test_file))
    except (SyntaxError, UnicodeDecodeError, OSError):  # fmt: skip
        return None

    class_name_prefix, actual_test_name = _parse_test_name(test_name=test_name)
    target_node = _find_test_function_node(
        tree=tree,
        actual_test_name=actual_test_name,
        class_name_prefix=class_name_prefix,
    )

    if target_node is None:
        return None

    call_visitor = FunctionCallVisitor()
    call_visitor.visit(node=target_node)
    return call_visitor.function_calls | call_visitor.referenced_symbols


class MarkerTestAnalyzer:
    """Analyzes tests with specific markers and their dependencies to determine if tests should run."""

    def __init__(
        self,
        marker_expression: str,
        repo_root: Path | None = None,
        base_branch: str = "main",
        github_pr_info: dict[str, Any] | None = None,
        is_checkout: bool = False,
    ) -> None:
        self.marker_expression = marker_expression
        self.marker_names = extract_marker_names(marker_expression=marker_expression)
        self.repo_root = (repo_root or Path.cwd()).resolve()
        self.base_branch = base_branch
        self.github_pr_info = github_pr_info  # Contains repo, pr_number, token for GitHub API calls
        self.is_checkout = is_checkout
        self.marked_tests: dict[str, MarkedTest] = {}
        self.conftest_files: list[Path] = []
        self.conftest_plugin_map: dict[Path, set[Path]] = {}
        self.conftest_unresolved_plugins: dict[Path, set[str]] = {}
        self.plugin_files: set[Path] = set()
        self.fixtures: dict[str, Fixture] = {}  # name -> Fixture
        self.autouse_fixtures_by_file: dict[Path, set[str]] = {}
        self.conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {}
        # conftest_path -> {imported_file_path -> {symbol_names}}
        self.conftest_opaque_deps: dict[Path, set[Path]] = {}
        # conftest_path -> {file_paths imported opaquely (bare import / star import)}
        self.conftest_has_relative_imports: dict[Path, bool | None] = {}
        self.fixture_usage: dict[str, set[str]] = {}  # test_node_id -> set of fixture names
        self.infrastructure_dirs = {
            self.repo_root / "utilities",
            self.repo_root / "libs",
        }

    def _run_pytest_command(self, args: list[str]) -> subprocess.CompletedProcess | None:
        """Run pytest with different command strategies.

        Tries pytest commands in this order:
        1. Direct 'pytest' (if in venv or system PATH)
        2. 'uv run pytest' (if uv is available)

        Returns:
            CompletedProcess if successful, None if all attempts failed
        """
        # Validate arguments to prevent command injection
        for arg in args:
            if not isinstance(arg, str):
                logger.error(msg="Invalid argument type", extra={"arg_type": str(type(arg))})
                return None
            # Reject shell metacharacters that could enable command injection
            if any(char in arg for char in [";", "|", "&", "`", "$", "\n", "\r"]):
                logger.warning(msg="Suspicious argument rejected", extra={"arg": arg})
                return None

        # Verify repository root exists
        if not self.repo_root.exists():
            logger.error(msg="Repository root does not exist", extra={"repo_root": str(self.repo_root)})
            return None

        # Get current environment and add the required variable
        env = os.environ.copy()
        env["OPENSHIFT_VIRTUALIZATION_TEST_IMAGES_ARCH"] = "amd64"

        logger.info(msg="Executing pytest command", extra={"cmd_args": " ".join(args)})

        # Try direct pytest first (works in containers with venv)
        try:
            result = subprocess.run(
                ["pytest"] + args,
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                timeout=PYTEST_COLLECTION_TIMEOUT_SECONDS,
                env=env,
            )
            # If pytest ran (even with errors), return the result
            logger.info(msg="pytest completed", extra={"exit_code": result.returncode})
            return result
        except FileNotFoundError:
            logger.info(msg="Direct 'pytest' not found, trying 'uv run pytest'")
        except subprocess.TimeoutExpired:
            logger.warning(
                msg="Command timed out",
                extra={"timeout_seconds": PYTEST_COLLECTION_TIMEOUT_SECONDS, "command": f"pytest {' '.join(args)}"},
            )
            return None

        # Try uv run pytest as fallback
        try:
            result = subprocess.run(
                ["uv", "run", "pytest"] + args,
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                timeout=PYTEST_COLLECTION_TIMEOUT_SECONDS,
                env=env,
            )
            logger.info(msg="pytest completed", extra={"exit_code": result.returncode})
            return result
        except FileNotFoundError:
            logger.info(msg="'uv run pytest' not found")
            return None
        except subprocess.TimeoutExpired:
            logger.warning(
                msg="Command timed out",
                extra={
                    "timeout_seconds": PYTEST_COLLECTION_TIMEOUT_SECONDS,
                    "command": f"uv run pytest {' '.join(args)}",
                },
            )
            return None

    def discover_marked_tests(self) -> None:
        """Discover all tests with specified marker expression using pytest collection."""
        logger.info(msg="Discovering tests with marker expression", extra={"marker_expression": self.marker_expression})

        # Use pytest --collect-only to discover ALL tests with the marker
        result = self._run_pytest_command(args=["--collect-only", "-q", "-m", self.marker_expression])

        if result is None:
            # No pytest available, use AST fallback
            logger.info(msg="pytest not available, using AST-based fallback")
            self._fallback_discover_marked_tests()
            logger.info(
                msg="Found tests with marker expression",
                extra={"test_count": len(self.marked_tests), "marker_expression": self.marker_expression},
            )
            return

        if result.returncode not in (0, 5):  # 5 = no tests collected
            logger.warning(msg="pytest collection had issues", extra={"return_code": result.returncode})
            logger.info(msg="pytest stderr output", extra={"stderr": result.stderr})

        # Parse pytest output to extract test node IDs
        for line in result.stdout.splitlines():
            line = line.strip()
            if "::" in line and not line.startswith(" "):
                # Format: tests/path/to/test_file.py::TestClass::test_method
                node_id = line
                parts = node_id.split("::")
                file_path = self.repo_root / parts[0]

                if file_path.exists():
                    test_name = parts[-1] if len(parts) > 1 else "unknown"
                    marked_test = MarkedTest(
                        file_path=file_path,
                        test_name=test_name,
                        node_id=node_id,
                    )
                    self.marked_tests[node_id] = marked_test

        if not self.marked_tests:
            logger.info(
                msg="Pytest collection found no tests, expected in offline environments, using fallback",
                extra={"marker_expression": self.marker_expression},
            )
            # Fallback: scan known test files directly
            self._fallback_discover_marked_tests()

        logger.info(
            msg="Found tests with marker expression",
            extra={"test_count": len(self.marked_tests), "marker_expression": self.marker_expression},
        )

        # After discovering all tests, try to get fixture usage with --setup-plan
        # This is optional and will add fixture information if available
        self._try_pytest_setup_plan()

    def _try_pytest_setup_plan(self) -> bool:
        """Try to use pytest --setup-plan to get fixture usage for already-discovered tests.

        This is called AFTER discover_marked_tests() to add fixture information.
        It does NOT discover tests - only adds fixture metadata to existing tests.

        Returns:
            True if successful, False if pytest not available or failed
        """
        result = self._run_pytest_command(args=["--setup-plan", "-m", self.marker_expression, "-q"])

        if result is None or result.returncode not in (0, 5):
            if result:
                logger.info(msg="pytest --setup-plan failed", extra={"return_code": result.returncode})
            return False

        # Parse output to extract fixture usage for already-discovered tests
        # Note: SETUP lines appear BEFORE the test line, so we collect them first
        current_fixtures = set()
        fixture_count = 0

        for line in result.stdout.splitlines():
            line = line.strip()

            # Fixture setup line (SETUP F/S/M/C/P fixture_name) - collect before test
            if line.startswith("SETUP"):
                match = re.search(pattern=r"SETUP\s+[FSMCP]\s+(\w+)", string=line)
                if match:
                    fixture_name = match.group(1)
                    current_fixtures.add(fixture_name)

            # WARNING lines from pytest-dependency (tests with @pytest.mark.dependency)
            elif line.startswith("WARNING:") and "::" in line:
                # Extract test ID from "WARNING: cannot execute test relative to others: tests/..."
                match = re.search(pattern=r":\s+(tests/[^\s]+::[^\s]+)", string=line)
                if match:
                    node_id = match.group(1)
                    # Only add fixture info if test was already discovered
                    if node_id in self.marked_tests:
                        self.fixture_usage[node_id] = current_fixtures.copy()
                        fixture_count += 1
                    # Reset fixture collection for next test
                    current_fixtures = set()

            # Test node ID line - assign collected fixtures
            elif "::" in line and not line.startswith(" "):
                # Extract node_id (remove any trailing info like "(fixtures used: ...)")
                node_id = line.split("(")[0].strip()
                # Only add fixture info if test was already discovered
                if node_id in self.marked_tests:
                    self.fixture_usage[node_id] = current_fixtures.copy()
                    fixture_count += 1
                # Reset fixture collection for next test
                current_fixtures = set()

        logger.info(msg="Added fixture information via --setup-plan", extra={"test_count": fixture_count})
        return fixture_count > 0

    def _fallback_discover_marked_tests(self) -> None:
        """Fallback method to discover marked tests by scanning all test files (parallelized)."""
        logger.info(msg="Using AST-based fallback discovery (normal for containerized/offline environments)...")

        # Scan tests directory for test files
        tests_dir = self.repo_root / "tests"
        if not tests_dir.exists():
            logger.warning(msg="Tests directory not found", extra={"tests_dir": str(tests_dir)})
            return

        # Collect all test files to process
        test_files = []
        # Scan test_*.py pattern
        test_files.extend(tests_dir.rglob("test_*.py"))
        # Also scan *_test.py pattern
        test_files.extend(tests_dir.rglob("*_test.py"))
        # Remove duplicates
        test_files = list(set(test_files))

        logger.info(msg="Found test files to scan", extra={"file_count": len(test_files)})

        # Process files in parallel using ThreadPoolExecutor (I/O-bound: file reading and AST parsing)
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            # Submit all tasks
            future_to_file = {
                executor.submit(
                    _process_test_file_for_markers,
                    test_file=test_file,
                    marker_names=self.marker_names,
                    repo_root=self.repo_root,
                ): test_file
                for test_file in test_files
            }

            # Collect results as they complete
            for future in as_completed(future_to_file):
                test_file = future_to_file[future]
                try:
                    results = future.result()
                    for node_id, test_name, file_path in results:
                        if node_id not in self.marked_tests:  # Avoid duplicates
                            self.marked_tests[node_id] = MarkedTest(
                                file_path=file_path,
                                test_name=test_name,
                                node_id=node_id,
                            )
                except (SyntaxError, UnicodeDecodeError, OSError) as e:  # fmt: skip
                    logger.info(msg="Error processing test file", extra={"file": str(test_file), "error": str(e)})

        logger.info(
            msg="Fallback discovered tests with marker expression",
            extra={"test_count": len(self.marked_tests), "marker_expression": self.marker_expression},
        )

    def _extract_marked_tests_from_file(self, file_path: Path) -> list[str]:
        """Extract test names with specified markers from a file.

        Checks for markers in this priority:
        1. Module-level pytestmark - if present, ALL tests in file match
        2. Class-level decorators - if present, ALL test methods in class match
        3. Individual function/method decorators - only marked tests match
        """
        tests = []
        try:
            source = file_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(file_path))

            # STEP 1: Check for module-level pytestmark assignment
            # If found, ALL test functions/methods in the file should be included
            module_has_marker = False
            for node in tree.body:
                if isinstance(node, ast.Assign) and check_pytestmark_assignment(
                    node=node, marker_names=self.marker_names
                ):
                    module_has_marker = True
                    logger.info(msg="Module-level marker found", extra={"file_path": str(file_path)})
                    break

            if module_has_marker:
                # Use proper tree traversal, not ast.walk() which loses context
                for node in tree.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if node.name.startswith("test_"):
                            tests.append(node.name)
                    elif isinstance(node, ast.ClassDef):
                        for item in node.body:
                            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                if item.name.startswith("test_"):
                                    tests.append(f"{node.name}::{item.name}")
                return tests

            # STEP 2: No module-level marker, check class-level and method-level markers
            # Iterate through module body to properly handle classes vs functions
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    # Module-level function with marker
                    if node.name.startswith("test_"):
                        for decorator in node.decorator_list:
                            if is_marker(decorator=decorator, marker_names=self.marker_names):
                                tests.append(node.name)
                                break
                            # Also check for markers in parametrize pytest.param(..., marks=...)
                            elif check_parametrize_marks(decorator=decorator, marker_names=self.marker_names):
                                tests.append(node.name)
                                break

                elif isinstance(node, ast.ClassDef):
                    # Check if class has marker (applies to all test methods)
                    class_has_marker = False
                    for decorator in node.decorator_list:
                        if is_marker(decorator=decorator, marker_names=self.marker_names):
                            class_has_marker = True
                            break

                    if class_has_marker:
                        # Class-level marker: add ALL test methods
                        for item in node.body:
                            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                if item.name.startswith("test_"):
                                    tests.append(f"{node.name}::{item.name}")
                    else:
                        # No class-level marker: check individual methods
                        for item in node.body:
                            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                if item.name.startswith("test_"):
                                    # Check method-level markers
                                    for decorator in item.decorator_list:
                                        if is_marker(decorator=decorator, marker_names=self.marker_names):
                                            tests.append(f"{node.name}::{item.name}")
                                            break
                                        # Also check parametrize marks
                                        elif check_parametrize_marks(
                                            decorator=decorator, marker_names=self.marker_names
                                        ):
                                            tests.append(f"{node.name}::{item.name}")
                                            break

        except SyntaxError as e:
            logger.warning(msg="Syntax error in file", extra={"file_path": str(file_path), "error": str(e)})
        except UnicodeDecodeError as e:
            logger.warning(msg="Encoding error in file", extra={"file_path": str(file_path), "error": str(e)})
        except OSError as e:
            logger.info(msg="Unexpected error parsing file", extra={"file_path": str(file_path), "error": str(e)})

        return tests

    def build_fixture_dependency_graph(self) -> None:
        """Build a graph of fixture dependencies from all conftest and plugin files (parallelized)."""
        logger.info(msg="Building fixture dependency graph...")

        # Index existing static pytest_plugins modules before conftest.py files so
        # conftest overrides take precedence in self.fixtures.
        plugin_list = sorted(path for path in self.plugin_files if path.is_file())
        fixture_source_files = list(dict.fromkeys([*plugin_list, *self.conftest_files]))

        # Process conftest and plugin files in parallel using ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            # Submit all tasks
            future_to_source = {
                executor.submit(
                    _process_conftest_with_imports,
                    conftest=source_path,
                    repo_root=self.repo_root,
                ): source_path
                for source_path in fixture_source_files
            }

            # Collect results first, then merge in deterministic order after parallel execution completes
            results_by_path: dict[Path, tuple[dict[str, Fixture], dict[Path, set[str]], set[Path], bool | None]] = {}
            for future in as_completed(future_to_source):
                source_path = future_to_source[future]
                try:
                    results_by_path[source_path] = future.result()
                except (SyntaxError, UnicodeDecodeError, OSError) as exc:  # fmt: skip
                    logger.info(msg="Error processing conftest", extra={"file": str(source_path), "error": str(exc)})

            # Merge after parallel execution completes (thread-safe, plugins before conftests)
            for source_path in fixture_source_files:
                source_result = results_by_path.get(source_path)
                if source_result is None:
                    continue
                fixtures, sym_imports, opaque_deps, has_relative_imports = source_result
                self.fixtures.update(fixtures)
                self.conftest_symbol_imports[source_path] = sym_imports
                self.conftest_opaque_deps[source_path] = opaque_deps
                self.conftest_has_relative_imports[source_path] = has_relative_imports
                autouse_names = {fixture_name for fixture_name, fixture in fixtures.items() if fixture.is_autouse}
                if autouse_names:
                    self.autouse_fixtures_by_file[source_path] = autouse_names

        logger.info(
            msg="Found fixtures across conftest and plugin files",
            extra={
                "fixture_count": len(self.fixtures),
                "conftest_count": len(self.conftest_files),
                "plugin_count": len(self.plugin_files),
            },
        )

    def get_affected_fixtures(self, modified_fixtures: set[str], modified_functions: set[str]) -> set[str]:
        """Get all fixtures affected by modifications (transitive).

        Args:
            modified_fixtures: Set of directly modified fixture names
            modified_functions: Set of directly modified function names

        Returns:
            Set of all fixture names that are affected (directly or transitively)
        """
        affected = modified_fixtures.copy()
        to_check = list(modified_fixtures)

        # Also check fixtures that call modified functions
        for fixture_name, fixture in self.fixtures.items():
            if fixture.function_calls & modified_functions:
                affected.add(fixture_name)
                to_check.append(fixture_name)

        # Transitive closure: find all fixtures that depend on affected fixtures
        visited = set()
        while to_check:
            fixture_name = to_check.pop()
            if fixture_name in visited:
                continue
            visited.add(fixture_name)

            # Find fixtures that depend on this one
            for other_name, other_fixture in self.fixtures.items():
                if fixture_name in other_fixture.fixture_deps and other_name not in affected:
                    affected.add(other_name)
                    to_check.append(other_name)

        return affected

    def analyze_dependencies(self) -> None:
        """Analyze dependencies for all marked tests (parallelized)."""
        logger.info(msg="Analyzing test dependencies...")

        # Find all conftest.py files
        self._find_conftest_files()

        # Build fixture dependency graph (already parallelized)
        self.build_fixture_dependency_graph()

        # Analyze each marked test in parallel using ThreadPoolExecutor
        # (I/O-bound: file reading and AST parsing)
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            # Create a list of tests to process
            tests_to_process = list(self.marked_tests.values())

            # Submit all test dependency analysis tasks
            # Use node_id (hashable string) as dict key instead of MarkedTest object (unhashable)
            future_to_node_id = {
                executor.submit(
                    _analyze_single_test_dependencies,
                    marked_test=marked_test,
                    repo_root=self.repo_root,
                    marker_names=self.marker_names,
                    conftest_plugin_map=self.conftest_plugin_map,
                ): marked_test.node_id
                for marked_test in tests_to_process
            }

            # Collect results first, then update sequentially after parallel execution completes
            results: dict[
                str,
                tuple[
                    set[Path],
                    set[Path],
                    set[Path],
                    frozenset[Path],
                    set[Path],
                    set[str],
                    dict[Path, set[str]],
                    set[Path],
                    set[Path],
                    dict[Path, set[str]],
                    set[Path],
                    dict[Path, set[str]],
                    bool | None,
                ],
            ] = {}
            for future in as_completed(future_to_node_id):
                node_id = future_to_node_id[future]
                try:
                    (
                        deps,
                        test_file_deps,
                        transitive_test_file_deps,
                        conftest_deps_closure,
                        plugin_deps,
                        fixtures,
                        sym_imports,
                        direct_opaque_deps,
                        direct_star_deps,
                        direct_pkg_submod_imports,
                        transitive_star_deps,
                        transitive_pkg_submod_imports,
                        has_relative_imports,
                    ) = future.result()
                    results[node_id] = (
                        deps,
                        test_file_deps,
                        transitive_test_file_deps,
                        conftest_deps_closure,
                        plugin_deps,
                        fixtures,
                        sym_imports,
                        direct_opaque_deps,
                        direct_star_deps,
                        direct_pkg_submod_imports,
                        transitive_star_deps,
                        transitive_pkg_submod_imports,
                        has_relative_imports,
                    )
                except (SyntaxError, UnicodeDecodeError, OSError) as exc:  # fmt: skip
                    logger.info(msg="Error analyzing dependencies", extra={"node_id": node_id, "error": str(exc)})

            # Update sequentially after all parallel work completes (thread-safe)
            for node_id, (
                deps,
                test_file_deps,
                transitive_test_file_deps,
                conftest_deps_closure,
                plugin_deps,
                fixtures,
                sym_imports,
                direct_opaque_deps,
                direct_star_deps,
                direct_pkg_submod_imports,
                transitive_star_deps,
                transitive_pkg_submod_imports,
                has_relative_imports,
            ) in results.items():
                marked_test = self.marked_tests[node_id]
                marked_test.dependencies.update(deps)
                marked_test.test_file_dependencies.update(test_file_deps)
                marked_test.transitive_test_file_dependencies.update(transitive_test_file_deps)
                marked_test.conftest_dependencies = marked_test.conftest_dependencies | conftest_deps_closure
                marked_test.plugin_dependencies.update(plugin_deps)
                marked_test.fixtures.update(fixtures)
                marked_test.direct_opaque_imports.update(direct_opaque_deps)
                marked_test.direct_star_imports.update(direct_star_deps)
                marked_test.has_relative_imports = has_relative_imports
                for package_path, submodule_names in direct_pkg_submod_imports.items():
                    marked_test.direct_package_submodule_imports.setdefault(package_path, set()).update(submodule_names)
                marked_test.transitive_star_imports.update(transitive_star_deps)
                for package_path, submodule_names in transitive_pkg_submod_imports.items():
                    marked_test.transitive_package_submodule_imports.setdefault(package_path, set()).update(
                        submodule_names
                    )
                for dep_path in marked_test.dependencies | marked_test.plugin_dependencies:
                    autouse_names = self.autouse_fixtures_by_file.get(dep_path)
                    if autouse_names:
                        marked_test.fixtures.update(autouse_names)
                for resolved_path, symbols in sym_imports.items():
                    if resolved_path in marked_test.symbol_imports:
                        marked_test.symbol_imports[resolved_path].update(symbols)
                    else:
                        marked_test.symbol_imports[resolved_path] = set(symbols)

                # If we got fixture usage from pytest --setup-plan, use it
                if node_id in self.fixture_usage:
                    marked_test.fixtures.update(self.fixture_usage[node_id])

        logger.info(msg="Dependency analysis complete")

    def _find_conftest_files(self) -> None:
        """Find all in-repo conftest.py files and their static in-repo pytest_plugins modules."""
        resolved_root = self.repo_root.resolve()
        candidate_conftests: list[Path] = []
        tests_dir = self.repo_root / "tests"
        if tests_dir.exists():
            candidate_conftests.extend(tests_dir.rglob("conftest.py"))
        root_conftest = self.repo_root / "conftest.py"
        if root_conftest.exists():
            candidate_conftests.append(root_conftest)

        self.conftest_files = []
        seen_conftests: set[Path] = set()
        for conftest_path in candidate_conftests:
            resolved_conftest = conftest_path.resolve()
            if not resolved_conftest.is_relative_to(resolved_root):
                logger.warning(
                    msg="Skipping conftest.py outside repository root",
                    extra={"file": str(conftest_path), "resolved": str(resolved_conftest)},
                )
                continue
            if resolved_conftest not in seen_conftests:
                seen_conftests.add(resolved_conftest)
                self.conftest_files.append(resolved_conftest)

        self.conftest_plugin_map = {}
        self.conftest_unresolved_plugins = {}
        self.plugin_files = set()
        for resolved_conftest in self.conftest_files:
            unresolved_modules: set[str] = set()
            plugin_paths = _discover_static_pytest_plugin_paths(
                conftest_path=resolved_conftest,
                repo_root=resolved_root,
                unresolved_modules_out=unresolved_modules,
            )
            if plugin_paths:
                self.conftest_plugin_map[resolved_conftest] = plugin_paths
                self.plugin_files.update(plugin_paths)
            if unresolved_modules:
                self.conftest_unresolved_plugins[resolved_conftest] = unresolved_modules

        logger.info(
            msg="Found conftest.py and static pytest_plugins files",
            extra={"file_count": len(self.conftest_files), "plugin_count": len(self.plugin_files)},
        )

    def get_changed_files(
        self,
        base_branch: str | None = None,
        files: list[str] | None = None,
        local_head_ref: str | None = None,
    ) -> list[Path]:
        """Get list of changed files either from git or from provided list.

        Args:
            base_branch: Branch to diff against. Required when ``files`` is not provided;
                there is no default because diffing against the wrong branch reports
                unrelated changes as affected test dependencies.
            files: Explicit files to analyze instead of running a git diff.
            local_head_ref: Optional pinned local commit SHA; defaults to ``"HEAD"``.

        Raises:
            ValueError: If ``files`` is not provided and ``base_branch`` is empty.
            AnalyzerGitError: If the branch name is invalid, the base ref cannot
                be resolved, or ``git diff`` fails. Returning an empty change set
                in these cases would silently skip every test.
        """
        if files:
            # Use provided files with validation
            validated_files = []
            for file_path_str in files:
                file_path = Path(file_path_str)
                # Security: Skip symlinks to prevent path traversal attacks
                if file_path.is_symlink():
                    logger.warning(msg="Skipping symlink for security", extra={"file": file_path_str})
                    continue
                file_path = file_path.resolve()
                if not file_path.exists():
                    logger.warning(msg="File does not exist", extra={"file": file_path_str})
                    continue
                # Verify it's within repo
                try:
                    file_path.relative_to(other=self.repo_root.resolve())
                    validated_files.append(file_path)
                except ValueError:
                    logger.warning(msg="File is outside repository", extra={"file": file_path_str})
            return validated_files

        if not base_branch:
            raise ValueError("base_branch is required when files is not provided")

        # Validate branch name (alphanumeric, dash, underscore, slash, dot)
        if not re.match(pattern=r"^[a-zA-Z0-9/_.-]+$", string=base_branch):
            raise AnalyzerGitError(f"invalid base branch name '{base_branch}'; pass a valid --base")

        # Verify the base ref resolves before diffing: an unresolvable base
        # (typo, unfetched remote branch) would otherwise produce an empty diff.
        try:
            resolved, _, _ = run_command(
                command=["git", "rev-parse", "--verify", "--quiet", f"{base_branch}^{{commit}}"],
                cwd=self.repo_root,
                check=False,
                verify_stderr=False,
                log_errors=False,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise AnalyzerGitError(f"could not run git in {self.repo_root}: {exc}") from exc
        if not resolved:
            raise AnalyzerGitError(f"base branch '{base_branch}' could not be resolved; pass a valid --base")

        # Get changed files from git
        target_ref = local_head_ref or "HEAD"
        effective_base_branch = (
            _resolve_git_merge_base(
                base_branch=base_branch,
                repo_root=self.repo_root,
                local_head_ref=local_head_ref,
            )
            or base_branch
            if local_head_ref is not None
            else base_branch
        )
        try:
            succeeded, stdout, stderr = run_command(
                command=["git", "diff", "--no-renames", "--name-only", f"{effective_base_branch}...{target_ref}"],
                verify_stderr=False,
                check=False,
                log_errors=False,
                cwd=self.repo_root,
                encoding="utf-8",
                timeout=30,
            )
        except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:
            raise AnalyzerGitError(f"git diff against base '{base_branch}' failed in {self.repo_root}: {exc}") from exc
        if not succeeded:
            raise AnalyzerGitError(
                f"git diff against base '{base_branch}' failed in {self.repo_root}: {stderr.strip()}"
            )

        changed = [self.repo_root / line.strip() for line in stdout.splitlines() if line.strip()]
        logger.info(msg="Found changed files from git", extra={"file_count": len(changed)})
        return changed

    def analyze_impact(
        self,
        changed_files: list[Path],
        local_head_ref: str | None = None,
    ) -> AnalysisResult:
        """Analyze if changed files impact marked tests (parallelized).

        Only triggers tests when changed files are actually in the dependency
        tree or fixture/plugin scope of at least one marked test.  For
        ``conftest.py`` changes, uses fixture-level dependency tracking.  For
        static in-repo ``pytest_plugins`` modules, pre-computes BOTH
        fixture-level changes (passing declaring conftest paths so non-ancestor
        declaring conftests and their ancestors are inspected) and symbol-level
        changes (sharing per-file source caches) so fixture consumers and
        direct/opaque/transitive Python-import consumers are both tracked.  For
        all other Python files, uses symbol-level dependency tracking (with
        thread-safe cached 1-hop intermediate narrowing for conftest pathways)
        to minimize false positives.

        New symbols (functions, constants, fixtures) added by the PR are
        excluded from impact analysis since they cannot break existing tests
        (unless a new conftest/plugin fixture overrides an ancestor fixture or
        introduces structural/autouse/hook/plugin-loading changes).

        Args:
            changed_files: List of repository file paths modified in the
                change set being analyzed.
            local_head_ref: Optional pinned local commit SHA; when omitted in
                local mode, ``HEAD`` is resolved once at start of analysis so
                merge-base, diff, and ``git show`` read the same commit.

        Returns:
            ``AnalysisResult`` indicating whether tests should run, the
            reason summary, marker expression, affected test entries, changed
            files list, and total marked test count.

        Raises:
            AnalyzerGitError: In checkout mode (``is_checkout=True``), when
                local ``HEAD`` cannot be resolved or does not match the pinned
                PR head SHA.
        """
        affected_tests: list[dict[str, Any]] = []
        should_run = False
        reasons: list[str] = []

        # Convert changed files to set for faster lookup while preserving lexical symlink paths
        changed_set = {_normalize_repo_path(file_path=path, repo_root=self.repo_root) for path in changed_files}

        if not self.github_pr_info and local_head_ref is None:
            local_head_ref = _resolve_local_head_sha(repo_root=self.repo_root)

        effective_base_branch = self.base_branch
        if not self.github_pr_info and self.base_branch:
            effective_base_branch = (
                _resolve_git_merge_base(
                    base_branch=self.base_branch,
                    repo_root=self.repo_root,
                    local_head_ref=local_head_ref,
                )
                or self.base_branch
            )

        # Fetch PR head and base SHAs before and after pre-fetching PR diffs so
        # patches are guaranteed to match the commit revisions used for source
        # reads. Retry once if the PR head or base drifts mid-prefetch,
        # preserving rename mappings from any completed prefetch attempt
        # (failed or mismatched prefetch attempts clear their rename map).
        pr_diffs_cache: dict[str, str] | None = None
        pr_file_statuses: dict[str, str] | None = None
        pr_previous_filenames: dict[str, str] | None = None
        observed_rename_pairs: set[tuple[str, str]] = set()
        pr_head_ref: str | None = None
        pr_base_ref: str | None = None
        pr_head_mismatch = False
        pr_head_mismatch_persistent = False
        force_all_tests = False
        if self.github_pr_info:
            next_refs: tuple[str, str] | None = None
            last_failure_reason = "prefetch_failed"
            for _attempt in range(2):
                if next_refs is not None:
                    attempt_head_before, attempt_base_before = next_refs
                    next_refs = None
                else:
                    attempt_head_before, attempt_base_before = _fetch_pr_head_and_base_shas(
                        github_pr_info=self.github_pr_info,
                    )
                if attempt_head_before is None or attempt_base_before is None:
                    last_failure_reason = "head_fetch_failed"
                    continue
                attempt_previous_filenames: dict[str, str] = {}
                attempt_diffs, attempt_statuses = _prefetch_pr_diffs(
                    repo=self.github_pr_info["repo"],
                    pr_number=self.github_pr_info["pr_number"],
                    token=self.github_pr_info.get("token"),
                    expected_head_sha=attempt_head_before,
                    previous_filenames_out=attempt_previous_filenames,
                )
                observed_rename_pairs.update(attempt_previous_filenames.items())
                if attempt_diffs is None:
                    last_failure_reason = "prefetch_failed"
                    logger.warning(
                        msg="PR diff prefetch failed (API/pagination error or patch ref mismatch)",
                        extra={
                            "pr_number": self.github_pr_info["pr_number"],
                            "head_sha_before": attempt_head_before,
                            "base_sha_before": attempt_base_before,
                        },
                    )
                    continue
                attempt_head_after, attempt_base_after = _fetch_pr_head_and_base_shas(
                    github_pr_info=self.github_pr_info,
                )
                if attempt_head_after == attempt_head_before and attempt_base_after == attempt_base_before:
                    pr_head_ref = attempt_head_before
                    pr_base_ref = attempt_base_before
                    pr_diffs_cache = attempt_diffs
                    pr_file_statuses = attempt_statuses
                    pr_previous_filenames = attempt_previous_filenames
                    break
                last_failure_reason = "head_mismatch"
                logger.warning(
                    msg="PR head or base SHA mismatch during diff prefetch",
                    extra={
                        "pr_number": self.github_pr_info["pr_number"],
                        "head_sha_before": attempt_head_before,
                        "head_sha_after": attempt_head_after,
                        "base_sha_before": attempt_base_before,
                        "base_sha_after": attempt_base_after,
                    },
                )
                if attempt_head_after is not None and attempt_base_after is not None:
                    next_refs = (attempt_head_after, attempt_base_after)
            else:
                failure_msg = (
                    "PR head or base SHA mismatch persisted after retry — flagging all marked tests conservatively"
                    if last_failure_reason == "head_mismatch"
                    else "PR diff prefetch or head/base verification failed after retry — "
                    "flagging all marked tests conservatively"
                )
                logger.warning(
                    msg=failure_msg,
                    extra={
                        "pr_number": self.github_pr_info["pr_number"],
                        "failure_reason": last_failure_reason,
                    },
                )
                pr_head_mismatch = True
                pr_head_mismatch_persistent = True
                force_all_tests = True
                pr_head_ref = None
                pr_base_ref = None
                pr_diffs_cache = None
                pr_file_statuses = None
                pr_previous_filenames = None

            if self.is_checkout and pr_head_ref is not None:
                checkout_head_sha = _resolve_local_head_sha(repo_root=self.repo_root)
                if checkout_head_sha != pr_head_ref:
                    resolved_checkout_sha = checkout_head_sha or "<unresolved>"
                    error_message = (
                        f"Checkout HEAD ({resolved_checkout_sha}) does not match PR head SHA ({pr_head_ref})"
                    )
                    logger.error(
                        msg=error_message,
                        extra={
                            "pr_number": self.github_pr_info["pr_number"],
                            "checkout_head_sha": resolved_checkout_sha,
                            "pr_head_ref": pr_head_ref,
                        },
                    )
                    raise AnalyzerGitError(error_message)

        if (
            not self.github_pr_info
            and effective_base_branch
            and local_head_ref is not None
            and any(_is_test_module_path(file_path=changed_file) for changed_file in changed_set)
        ):
            local_test_statuses, local_previous_filenames = _detect_local_renamed_test_files(
                base_ref=effective_base_branch,
                head_ref=local_head_ref,
                repo_root=self.repo_root,
            )
            if local_test_statuses:
                pr_file_statuses = local_test_statuses
            if local_previous_filenames:
                pr_previous_filenames = local_previous_filenames

        # Pre-compute modified symbols for each changed non-conftest Python file
        # and modified items for each changed conftest.  These caches are shared
        # across all test impact checks to avoid redundant diff parsing and AST
        # analysis (O(N_tests) -> O(1) per changed file).
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {}
        conftest_modified_items_cache: dict[Path, tuple[set[str] | None, set[str] | None]] = {}

        if self.github_pr_info and pr_file_statuses is not None:
            input_rel_paths = {
                _format_repo_relative_path(file_path=changed_file, repo_root=self.repo_root)
                for changed_file in changed_files
            }
            prefetched_rel_paths = set(pr_file_statuses.keys())
            for rel_filename in prefetched_rel_paths:
                changed_set.add(_normalize_repo_path(file_path=self.repo_root / rel_filename, repo_root=self.repo_root))
            if prefetched_rel_paths != input_rel_paths:
                logger.warning(
                    msg="PR changed files differ from pinned PR head — falling back to file-level analysis",
                    extra={
                        "pr_number": self.github_pr_info["pr_number"],
                        "input_file_count": len(input_rel_paths),
                        "prefetched_file_count": len(prefetched_rel_paths),
                    },
                )
                pr_head_mismatch = True

        resolved_root = self.repo_root.resolve()
        unresolved_plugin_candidates: dict[Path, list[Path]] = {}
        for conftest_path, unresolved_modules in self.conftest_unresolved_plugins.items():
            for module_name in unresolved_modules:
                module_base = resolved_root.joinpath(*module_name.split("."))
                for candidate in (module_base.with_suffix(".py"), module_base / "__init__.py"):
                    normalized_candidate = _normalize_repo_path(file_path=candidate, repo_root=self.repo_root)
                    unresolved_plugin_candidates.setdefault(normalized_candidate, []).append(conftest_path)

        if self.github_pr_info and observed_rename_pairs:
            for new_filename, previous_filename in observed_rename_pairs:
                dest_path = _normalize_repo_path(file_path=self.repo_root / new_filename, repo_root=self.repo_root)
                prev_path = _normalize_repo_path(file_path=self.repo_root / previous_filename, repo_root=self.repo_root)
                new_is_conftest = (
                    Path(new_filename).name == "conftest.py"
                    or dest_path in self.plugin_files
                    or dest_path in unresolved_plugin_candidates
                )
                prev_is_conftest = (
                    Path(previous_filename).name == "conftest.py"
                    or prev_path in self.plugin_files
                    or prev_path in unresolved_plugin_candidates
                )
                if pr_head_mismatch_persistent or new_is_conftest or prev_is_conftest:
                    changed_set.add(dest_path)
                    changed_set.add(prev_path)
                    if new_is_conftest:
                        conftest_modified_items_cache[dest_path] = (None, None)
                        if dest_path.name != "conftest.py":
                            modified_symbols_cache[dest_path] = None
                    if prev_is_conftest:
                        if pr_file_statuses is not None:
                            pr_file_statuses.setdefault(previous_filename, "renamed")
                        conftest_modified_items_cache[prev_path] = (None, None)
                        if prev_path.name != "conftest.py":
                            modified_symbols_cache[prev_path] = None

        plugin_declaring_conftests: dict[Path, list[Path]] = {}
        for conftest_path, plugin_paths in self.conftest_plugin_map.items():
            for plugin_path in plugin_paths:
                plugin_declaring_conftests.setdefault(plugin_path, []).append(conftest_path)
        for candidate_path, declaring_list in unresolved_plugin_candidates.items():
            if candidate_path in changed_set:
                plugin_declaring_conftests.setdefault(candidate_path, []).extend(declaring_list)

        conftest_opaque_symbol_check_files: set[Path] = set()
        for marked_test in self.marked_tests.values():
            for candidate_path in (
                marked_test.direct_star_imports
                | marked_test.transitive_star_imports
                | marked_test.direct_package_submodule_imports.keys()
                | marked_test.transitive_package_submodule_imports.keys()
            ):
                if candidate_path.name == "conftest.py":
                    conftest_opaque_symbol_check_files.add(candidate_path)

        runtime_docstring_cache: dict[Path, bool] = {}
        sources_by_file: dict[Path, SourcesCache] = {}
        pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] = {}
        commit_exists_cache: dict[str, bool] = {}
        parsed_tree_cache: dict[tuple[Path, str], ast.Module | None] = {}
        for changed_file in changed_set:
            if changed_file.suffix != ".py":
                continue
            is_conftest_file = changed_file.name == "conftest.py"
            is_fixture_provider = (
                is_conftest_file or changed_file in self.plugin_files or changed_file in plugin_declaring_conftests
            )
            if pr_head_mismatch:
                if is_fixture_provider:
                    conftest_modified_items_cache[changed_file] = (None, None)
                if not is_conftest_file or changed_file in conftest_opaque_symbol_check_files:
                    modified_symbols_cache[changed_file] = None
                continue
            need_fixture_analysis = is_fixture_provider and changed_file not in conftest_modified_items_cache
            need_symbol_analysis = (
                not is_conftest_file or changed_file in conftest_opaque_symbol_check_files
            ) and changed_file not in modified_symbols_cache
            if not need_fixture_analysis and not need_symbol_analysis:
                continue
            file_status: str | None = None
            previous_file_path: Path | None = None
            if pr_file_statuses:
                rel = _format_repo_relative_path(file_path=changed_file, repo_root=self.repo_root)
                file_status = pr_file_statuses.get(rel)
                if pr_previous_filenames and rel in pr_previous_filenames:
                    previous_file_path = _normalize_repo_path(
                        file_path=self.repo_root / pr_previous_filenames[rel],
                        repo_root=self.repo_root,
                    )

            def make_docstring_reader_checker(target_file: Path) -> Callable[[], bool]:
                def check_readers() -> bool:
                    return _dependent_modules_use_runtime_docstrings(
                        changed_file=target_file,
                        marked_tests=self.marked_tests,
                        cache=runtime_docstring_cache,
                        changed_set=changed_set,
                        repo_root=self.repo_root,
                        github_pr_info=self.github_pr_info,
                        pr_head_ref=pr_head_ref,
                        is_checkout=self.is_checkout,
                        sources_by_file=sources_by_file,
                        local_head_ref=local_head_ref,
                    )

                return check_readers

            check_external_docstring_readers = make_docstring_reader_checker(target_file=changed_file)
            file_sources = sources_by_file.setdefault(changed_file, {})
            if need_fixture_analysis:
                conftest_modified_items_cache[changed_file] = _extract_modified_items_from_conftest(
                    changed_file=changed_file,
                    base_branch=effective_base_branch,
                    repo_root=self.repo_root,
                    github_pr_info=self.github_pr_info,
                    pr_diffs_cache=pr_diffs_cache,
                    file_status=file_status,
                    is_checkout=self.is_checkout,
                    pr_head_ref=pr_head_ref,
                    sources_cache=file_sources,
                    check_external_docstring_readers=check_external_docstring_readers,
                    local_head_ref=local_head_ref,
                    pinned_file_cache=pinned_file_cache,
                    commit_exists_cache=commit_exists_cache,
                    parsed_tree_cache=parsed_tree_cache,
                    declaring_conftests=plugin_declaring_conftests.get(changed_file),
                    pr_base_ref=pr_base_ref,
                )
            if need_symbol_analysis:
                modified_symbols_cache[changed_file] = _extract_modified_symbols(
                    file_path=changed_file,
                    base_branch=effective_base_branch,
                    repo_root=self.repo_root,
                    github_pr_info=self.github_pr_info,
                    pr_diffs_cache=pr_diffs_cache,
                    file_status=file_status,
                    pr_head_ref=pr_head_ref,
                    is_checkout=self.is_checkout,
                    sources_cache=file_sources,
                    check_external_docstring_readers=check_external_docstring_readers,
                    local_head_ref=local_head_ref,
                    pr_base_ref=pr_base_ref,
                    previous_file_path=previous_file_path,
                )

        if force_all_tests:
            sorted_changed = sorted({
                _format_repo_relative_path(file_path=changed_file, repo_root=self.repo_root)
                for changed_file in changed_set
            })
            fallback_deps = [f"{rel_path} (PR head mismatch — conservative)" for rel_path in sorted_changed] or [
                "PR head mismatch — conservative"
            ]
            for node_id, marked_test in self.marked_tests.items():
                affected_tests.append({
                    "node_id": node_id,
                    "test_name": marked_test.test_name,
                    "test_file": _format_repo_relative_path(file_path=marked_test.file_path, repo_root=self.repo_root),
                    "dependencies": list(fallback_deps),
                })
                should_run = True
        else:
            # Check each marked test for dependency matches in parallel using ThreadPoolExecutor
            # (I/O-bound: git operations and file reading)
            intermediate_narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] = {}
            intermediate_narrowing_lock = threading.Lock()
            pinned_file_lock = threading.Lock()
            file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] = {}
            file_imports_lock = threading.Lock()
            bare_module_access_cache: dict[tuple[Path, Path, str], _ResolvedIntermediateAccess | None] = {}
            bare_module_access_lock = threading.Lock()
            ancestor_access_cache: dict[tuple[Path, Path, str], bool] = {}
            ancestor_access_lock = threading.Lock()
            depth3_path_cache: dict[tuple[Any, ...], bool | frozenset[Path] | None] = {}
            depth3_path_lock = threading.Lock()
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                # Submit all test impact check tasks
                future_to_test = {
                    executor.submit(
                        _check_test_impact,
                        node_id=node_id,
                        marked_test=marked_test,
                        changed_set=changed_set,
                        repo_root=self.repo_root,
                        fixtures_dict=self.fixtures,
                        base_branch=effective_base_branch,
                        github_pr_info=self.github_pr_info,
                        modified_symbols_cache=modified_symbols_cache,
                        conftest_modified_items_cache=conftest_modified_items_cache,
                        conftest_symbol_imports=self.conftest_symbol_imports,
                        conftest_opaque_deps=self.conftest_opaque_deps,
                        pr_diffs_cache=pr_diffs_cache,
                        pr_file_statuses=pr_file_statuses,
                        is_checkout=self.is_checkout,
                        pr_head_ref=pr_head_ref,
                        local_head_ref=local_head_ref,
                        force_file_level=pr_head_mismatch,
                        intermediate_narrowing_cache=intermediate_narrowing_cache,
                        intermediate_narrowing_lock=intermediate_narrowing_lock,
                        plugin_declaring_conftests=plugin_declaring_conftests,
                        pr_base_ref=pr_base_ref,
                        pinned_file_cache=pinned_file_cache,
                        pinned_file_lock=pinned_file_lock,
                        file_imports_cache=file_imports_cache,
                        file_imports_lock=file_imports_lock,
                        bare_module_access_cache=bare_module_access_cache,
                        bare_module_access_lock=bare_module_access_lock,
                        ancestor_access_cache=ancestor_access_cache,
                        ancestor_access_lock=ancestor_access_lock,
                        conftest_has_relative_imports=self.conftest_has_relative_imports,
                        pr_previous_filenames=pr_previous_filenames,
                        depth3_path_cache=depth3_path_cache,
                        depth3_path_lock=depth3_path_lock,
                    ): node_id
                    for node_id, marked_test in self.marked_tests.items()
                }

                # Collect results as they complete
                for future in as_completed(future_to_test):
                    node_id = future_to_test[future]
                    try:
                        result = future.result()
                        if result is not None:
                            affected_tests.append(result)
                            should_run = True
                    except (SyntaxError, UnicodeDecodeError, OSError, subprocess.SubprocessError) as exc:  # fmt: skip
                        logger.info(msg="Error checking impact", extra={"node_id": node_id, "error": str(exc)})

        if affected_tests:
            reasons.append(
                f"Changes affect {len(affected_tests)} test(s) with marker expression: {self.marker_expression}"
            )

        # Build final reason
        if not should_run:
            reason = "No changes affect test dependencies"
        else:
            reason = "; ".join(reasons)

        return AnalysisResult(
            should_run_tests=should_run,
            reason=reason,
            marker_expression=self.marker_expression,
            affected_tests=affected_tests,
            changed_files=sorted({
                _format_repo_relative_path(file_path=changed_file, repo_root=self.repo_root)
                for changed_file in changed_set
            }),
            total_tests=len(self.marked_tests),
        )


def format_markdown_output(result: AnalysisResult) -> str:
    """Format analysis result as Markdown."""
    output = ["## Test Execution Plan", ""]
    output.append(f"**Run tests with marker expression `{result.marker_expression}`: {result.should_run_tests}**")
    output.append("")
    output.append(f"**Reason:** {result.reason}")
    output.append("")

    if result.affected_tests:
        output.append(f"### Affected tests with marker expression `{result.marker_expression}`:")
        for test in result.affected_tests:
            output.append(f"- `{test['node_id']}`")
            output.append(f"  - Test file: `{test['test_file']}`")
            output.append(f"  - Dependencies affected: {len(test['dependencies'])}")
            for dep in test["dependencies"][:3]:  # Show first 3 dependencies
                output.append(f"    - `{dep}`")
            if len(test["dependencies"]) > 3:
                output.append(f"    - ... and {len(test['dependencies']) - 3} more")
        output.append("")

    output.append(f"**Total tests with marker expression `{result.marker_expression}`:** {result.total_tests}")
    output.append(f"**Changed files:** {len(result.changed_files)}")

    return "\n".join(output)


def format_json_output(result: AnalysisResult) -> str:
    """Format analysis result as JSON."""
    return json.dumps(
        {
            "should_run_tests": result.should_run_tests,
            "reason": result.reason,
            "marker_expression": result.marker_expression,
            "changed_files": result.changed_files,
            "affected_tests": result.affected_tests,
            "total_tests": result.total_tests,
        },
        indent=2,
    )


def report_to_external_system(
    result: AnalysisResult,
    url: str,
    format_type: str = "json",
    token: str | None = None,
    headers: list[str] | None = None,
    repo: str | None = None,
    pr_number: int | None = None,
) -> None:
    """Report the test decision to an external system.

    Args:
        result: Analysis result to report
        url: URL to send the report to
        format_type: Report format - 'json', 'form', or 'query'
        token: Optional auth token (sent as Bearer token)
        headers: Optional list of custom headers in "Name: Value" format
        repo: Optional repository name for context
        pr_number: Optional PR number for context
    """
    # Validate URL
    parsed = urllib.parse.urlparse(url=url)
    if parsed.scheme not in ("http", "https"):
        logger.warning(msg="Invalid URL scheme, skipping report", extra={"scheme": parsed.scheme})
        return
    if not parsed.netloc:
        logger.warning(msg="Invalid URL: missing hostname, skipping report")
        return

    try:
        # Build the payload data
        payload_data = {
            "should_run_tests": result.should_run_tests,
            "marker_expression": result.marker_expression,
            "reason": result.reason,
            "affected_tests_count": len(result.affected_tests),
            "total_tests": result.total_tests,
            "changed_files_count": len(result.changed_files),
        }

        # Add optional context fields
        if pr_number is not None:
            payload_data["pr_number"] = pr_number
        if repo is not None:
            payload_data["repo"] = repo

        # Prepare request based on format
        request_headers = {
            "User-Agent": "pytest-marker-analyzer",
        }

        # Add auth token if provided
        if token:
            request_headers["Authorization"] = f"Bearer {token}"

        # Add custom headers if provided
        if headers:
            for header_line in headers:
                if ":" in header_line:
                    name, value = header_line.split(":", 1)
                    request_headers[name.strip()] = value.strip()

        # Build request based on format type
        if format_type == "json":
            # JSON POST request
            request_headers["Content-Type"] = "application/json"
            request_body = json.dumps(obj=payload_data).encode("utf-8")
            request = urllib.request.Request(
                url,
                data=request_body,
                headers=request_headers,
                method="POST",
            )

        elif format_type == "form":
            # Form POST request
            request_headers["Content-Type"] = "application/x-www-form-urlencoded"
            form_data = urllib.parse.urlencode(query=payload_data).encode("utf-8")
            request = urllib.request.Request(
                url,
                data=form_data,
                headers=request_headers,
                method="POST",
            )

        elif format_type == "query":
            # GET request with query parameters
            query_string = urllib.parse.urlencode(query=payload_data)
            full_url = f"{url}?{query_string}"
            request = urllib.request.Request(
                full_url,
                headers=request_headers,
                method="GET",
            )

        else:
            logger.warning(msg="Unknown report format, skipping external reporting", extra={"format": format_type})
            return

        # Send the request
        logger.info(msg="Reporting test decision", extra={"url": url, "format": format_type})
        logger.info(msg="Report payload", extra={"payload": payload_data})

        with urllib.request.urlopen(request, timeout=REPORT_TIMEOUT_SECONDS) as response:
            status_code = response.getcode()
            logger.info(msg="Successfully reported to external system", extra={"http_status": status_code})

    except urllib.error.HTTPError as e:
        logger.warning(msg="Failed to report to external system", extra={"http_code": e.code, "reason": e.reason})
        try:
            error_body = e.read().decode()
            logger.info(msg="Error response from external system", extra={"body": error_body})
        except (OSError, UnicodeDecodeError):  # fmt: skip
            logger.info(msg="Failed to read external system error body")

    except urllib.error.URLError as e:
        logger.warning(msg="Failed to connect to external system", extra={"error": str(e)})

    except (json.JSONDecodeError, OSError) as e:  # fmt: skip
        logger.exception(msg="Unexpected error reporting to external system", extra={"error": str(e)})


def run_github_mode(args: argparse.Namespace) -> tuple[AnalysisResult | None, int]:
    """Handle GitHub PR analysis mode.

    Returns:
        Tuple of (AnalysisResult or None, exit_code)
    """
    original_dir = os.getcwd()  # Save original directory
    if not args.repo or not args.pr:
        logger.error(msg="Both --repo and --pr are required for GitHub mode")
        return None, 1

    token = args.github_token or os.environ.get("GITHUB_TOKEN")
    if not token:
        logger.warning(
            msg="No GitHub token provided. API rate limits will be lower. "
            "Consider providing token via --github-token or GITHUB_TOKEN env var"
        )

    temp_dir = None
    try:
        # Get PR info to determine base branch
        pr_info = get_pr_info(repo=args.repo, pr_number=args.pr, token=token)
        base_branch = pr_info["base_ref"]
        logger.info(
            msg="PR info",
            extra={"pr_number": args.pr, "head_ref": pr_info["head_ref"], "base_branch": base_branch},
        )

        changed_file_names = get_pr_changed_files(repo=args.repo, pr_number=args.pr, token=token)

        if not changed_file_names:
            logger.warning(msg="No files changed in PR", extra={"pr_number": args.pr})

        if args.checkout:
            if args.workdir:
                workdir = args.workdir
                workdir.mkdir(parents=True, exist_ok=True)
            else:
                # Use custom temp base if specified, otherwise system default
                temp_base = args.work_dir or None
                if temp_base:
                    temp_base.mkdir(parents=True, exist_ok=True)
                temp_dir = tempfile.mkdtemp(prefix="pytest_marker_analyzer_", dir=temp_base)
                workdir = Path(temp_dir)

            checkout_pr(repo=args.repo, pr_number=args.pr, workdir=workdir, token=token)
            repo_root = workdir.resolve()

            # Change to the cloned repository directory
            os.chdir(repo_root)
            logger.info(msg="Changed working directory", extra={"repo_root": str(repo_root)})

            # Fetch the base branch for comparison
            logger.info(msg="Fetching base branch", extra={"base_branch": base_branch})
            try:
                fetch_succeeded, _, fetch_stderr = run_command(
                    command=["git", "-C", str(repo_root), "fetch", "origin", f"{base_branch}:{base_branch}"],
                    verify_stderr=False,
                    timeout=60,
                    check=False,
                    log_errors=False,
                )
                if not fetch_succeeded:
                    logger.warning(
                        msg="Failed to fetch base branch",
                        extra={"base_branch": base_branch, "stderr": fetch_stderr.strip()},
                    )
                    # Continue anyway - the branch might already be available
            except (subprocess.SubprocessError, OSError) as exc:
                logger.warning(
                    msg="Failed to fetch base branch",
                    extra={"base_branch": base_branch, "error": str(exc)},
                )
                # Continue anyway - the branch might already be available

            # Pass github_pr_info even in checkout mode so the GitHub API
            # diffs cache is available when local git diff fails (e.g.,
            # base branch fetch failure or shallow clone limitations).
            github_pr_info: dict[str, Any] = {
                "repo": args.repo,
                "pr_number": args.pr,
                "token": token,
            }
        else:
            # Remote mode: use current directory and GitHub API for diffs
            repo_root = Path.cwd()
            github_pr_info = {
                "repo": args.repo,
                "pr_number": args.pr,
                "token": token,
            }
        if pr_info.get("base_sha"):
            github_pr_info["base_sha"] = pr_info["base_sha"]

        changed_files_list = [repo_root / fname for fname in changed_file_names]

        analyzer = MarkerTestAnalyzer(
            marker_expression=args.markers,
            repo_root=repo_root,
            base_branch=base_branch,
            github_pr_info=github_pr_info,
            is_checkout=args.checkout,
        )
        analyzer.discover_marked_tests()

        if not analyzer.marked_tests:
            logger.error(msg="No tests found with marker expression", extra={"marker_expression": args.markers})
            return None, 1

        analyzer.analyze_dependencies()
        result = analyzer.analyze_impact(changed_files=changed_files_list)
        return result, 0

    except AnalyzerGitError as exc:
        logger.error(msg=str(exc))
        return None, 1
    except (ValueError, RuntimeError) as e:  # fmt: skip
        logger.error(msg="GitHub API error", extra={"error": str(e)})
        return None, 1
    finally:
        os.chdir(original_dir)  # Restore original directory
        cleanup_temp_dir(temp_dir=temp_dir)


def _verify_local_head_unchanged(repo_root: Path, expected_head_ref: str) -> None:
    """Verify that repository ``HEAD`` still matches ``expected_head_ref``.

    Args:
        repo_root: Repository root path.
        expected_head_ref: Commit SHA pinned at the start of local analysis.

    Raises:
        AnalyzerGitError: If ``git rev-parse HEAD`` fails or resolves to a
            different commit than ``expected_head_ref``.
    """
    try:
        succeeded, stdout, stderr = run_command(
            command=["git", "rev-parse", "HEAD"],
            verify_stderr=False,
            check=False,
            log_errors=False,
            cwd=repo_root,
            encoding="utf-8",
            timeout=10,
        )
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError) as exc:
        raise AnalyzerGitError(f"Failed to verify local HEAD stability in '{repo_root}': {exc}") from exc

    current_head_ref = stdout.strip() if succeeded else ""
    if not succeeded or not current_head_ref:
        raise AnalyzerGitError(
            f"Failed to verify local HEAD stability in '{repo_root}': {stderr.strip() or 'empty rev-parse output'}"
        )
    if current_head_ref != expected_head_ref:
        raise AnalyzerGitError(
            f"Local HEAD drifted during analysis (pinned {expected_head_ref}, now {current_head_ref}); "
            "rerun against a stable checkout"
        )


def run_local_mode(args: argparse.Namespace) -> tuple[AnalysisResult | None, int]:
    """Handle local git analysis mode.

    Returns:
        Tuple of (AnalysisResult or None, exit_code)
    """
    repo_root = Path.cwd()
    local_head_ref = _resolve_local_head_sha(repo_root=repo_root)
    if local_head_ref is None:
        logger.error(
            msg="Failed to resolve local HEAD commit SHA — refusing to continue with unpinned HEAD",
            extra={"repo_root": str(repo_root)},
        )
        return None, 1

    resolved_base = (
        _resolve_git_merge_base(
            base_branch=args.base,
            repo_root=repo_root,
            local_head_ref=local_head_ref,
        )
        or args.base
        if args.base and not str(args.base).startswith("-")
        else args.base
    )

    analyzer = MarkerTestAnalyzer(marker_expression=args.markers, base_branch=resolved_base)  # keyword args used
    analyzer.discover_marked_tests()

    if not analyzer.marked_tests:
        logger.error(msg="No tests found with marker expression", extra={"marker_expression": args.markers})
        return None, 1

    analyzer.analyze_dependencies()

    try:
        changed_files = analyzer.get_changed_files(
            base_branch=resolved_base,
            files=args.files,
            local_head_ref=local_head_ref,
        )  # keyword args used
        if not changed_files:
            logger.warning(msg="No changed files found")

        result = analyzer.analyze_impact(changed_files=changed_files, local_head_ref=local_head_ref)
        _verify_local_head_unchanged(repo_root=repo_root, expected_head_ref=local_head_ref)
    except AnalyzerGitError as exc:
        logger.error(msg=str(exc))
        return None, 1

    return result, 0


def main() -> int:
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="Analyze PR changes to determine if tests with specific markers should run",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Marker specification
    parser.add_argument(
        "--markers",
        "-m",
        type=str,
        default="smoke",
        help=(
            "Pytest marker expression to analyze (default: smoke). "
            "Supports full pytest marker syntax:\n"
            "  - Single marker: --markers smoke\n"
            '  - AND logic: --markers "smoke and sanity"\n'
            '  - OR logic: --markers "smoke or sanity"\n'
            '  - NOT logic: --markers "smoke and not slow"\n'
            '  - Complex: --markers "(smoke or sanity) and not slow"\n'
        ),
    )

    # Local mode arguments
    parser.add_argument(
        "--files",
        nargs="+",
        help="Specific files to analyze (instead of using git diff)",
    )
    parser.add_argument(
        "--base",
        default=None,
        help=(
            "Base branch to compare against (required in local mode). "
            "Pass the branch the work targets, e.g. origin/main or origin/cnv-5.0. "
            "GitHub PR mode takes the base from the PR instead."
        ),
    )

    # GitHub mode arguments
    parser.add_argument(
        "--repo",
        help="GitHub repository in owner/repo format (e.g., kubevirt/kubevirt)",
    )
    parser.add_argument(
        "--pr",
        type=int,
        help="Pull request number",
    )
    parser.add_argument(
        "--github-token",
        help="GitHub token for API access (can also use GITHUB_TOKEN env var)",
    )
    parser.add_argument(
        "--checkout",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Clone and checkout the repository (default: enabled, use --no-checkout to disable)",
    )
    parser.add_argument(
        "--workdir",
        type=Path,
        help="Working directory for checkout (default: temporary directory)",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        help="Base directory for temporary files (default: system temp). Useful in Jenkins to use workspace directory.",
    )

    # Output arguments
    parser.add_argument(
        "--output",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format (default: markdown)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="Directory to write output files (creates marker_analysis.json or marker_analysis.md)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable verbose logging",
    )

    # External reporting arguments
    parser.add_argument(
        "--report-url",
        help="URL to POST/GET the test decision to (e.g., Jenkins input step, webhook)",
    )
    parser.add_argument(
        "--report-format",
        choices=["json", "form", "query"],
        default="json",
        help="Format for reporting: json (POST JSON), form (POST form data), query (GET with params). Default: json",
    )
    parser.add_argument(
        "--report-token",
        help="Optional auth token for reporting (sent as Bearer token in Authorization header)",
    )
    parser.add_argument(
        "--report-header",
        action="append",
        dest="report_headers",
        help="Optional custom header for reporting in 'Name: Value' format (can be repeated)",
    )

    args = parser.parse_args()

    if args.verbose:
        logger.setLevel(level=logging.DEBUG)

    # Determine mode and run
    github_mode = args.repo is not None or args.pr is not None

    if github_mode:
        result, exit_code = run_github_mode(args=args)
    else:
        if not args.base:
            parser.error(
                "--base is required in local mode: pass the branch this work targets, "
                "e.g. --base origin/main or --base origin/cnv-5.0"
            )
        result, exit_code = run_local_mode(args=args)

    if exit_code != 0 or result is None:
        return exit_code

    # Format output
    if args.output == "json":
        output_content = format_json_output(result=result)
    else:
        output_content = format_markdown_output(result=result)

    # Print to stdout (for backward compatibility)
    print(output_content)

    # Write to output directory if specified
    if args.output_dir:
        try:
            # Create directory if it doesn't exist
            args.output_dir.mkdir(parents=True, exist_ok=True)

            # Determine filename based on format
            if args.output == "json":
                output_file = args.output_dir / "marker_analysis.json"
            else:
                output_file = args.output_dir / "marker_analysis.md"

            # Write output to file
            output_file.write_text(data=output_content, encoding="utf-8")
            logger.info(msg="Analysis output written", extra={"output_file": str(output_file)})

        except OSError as e:
            logger.error(msg="Failed to write output", extra={"output_dir": str(args.output_dir), "error": str(e)})
            return 1

    # Report to external system if URL provided
    if args.report_url:
        report_to_external_system(
            result=result,
            url=args.report_url,
            format_type=args.report_format,
            token=args.report_token,
            headers=args.report_headers,
            repo=args.repo,
            pr_number=args.pr,
        )  # All keyword args already used

    return 0


if __name__ == "__main__":
    sys.exit(main())
