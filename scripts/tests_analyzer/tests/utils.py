"""Shared Git test utilities for pytest marker analyzer tests."""

from __future__ import annotations

from json import dumps
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from pyhelper_utils.shell import run_command

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from typing import Any


def init_git_repo(repo_path: Path) -> Path:
    """Initialize a clean git repository on branch ``main``.

    Args:
        repo_path: Directory path to initialize as a git repository.

    Returns:
        The initialized repository root path.
    """
    run_command(command=["git", "init", "-q", "-b", "main"], cwd=repo_path, check=True, verify_stderr=False)
    empty_hooks_dir = repo_path / ".git" / "empty-hooks"
    empty_hooks_dir.mkdir(exist_ok=True)
    run_command(
        command=["git", "config", "core.hooksPath", str(empty_hooks_dir)],
        cwd=repo_path,
        check=True,
        verify_stderr=False,
    )
    empty_excludes_file = repo_path / ".git" / "empty_excludes"
    empty_excludes_file.write_text(data="", encoding="utf-8")
    run_command(
        command=["git", "config", "core.excludesFile", str(empty_excludes_file)],
        cwd=repo_path,
        check=True,
        verify_stderr=False,
    )
    run_command(
        command=["git", "config", "commit.gpgsign", "false"],
        cwd=repo_path,
        check=True,
        verify_stderr=False,
    )
    run_command(
        command=["git", "config", "user.email", "test@example.com"],
        cwd=repo_path,
        check=True,
        verify_stderr=False,
    )
    run_command(
        command=["git", "config", "user.name", "Analyzer Test"],
        cwd=repo_path,
        check=True,
        verify_stderr=False,
    )
    return repo_path


def commit_repo_files(repo_path: Path, files: dict[str, str], message: str) -> dict[str, Path]:
    """Write, stage, and commit one or more files in a git repository.

    Args:
        repo_path: Root directory of the git repository.
        files: Mapping of repository-relative file paths to UTF-8 text contents.
        message: Git commit message.

    Returns:
        Mapping of each repository-relative file path to its written ``Path``.
    """
    written_paths: dict[str, Path] = {}
    for relative_path, content in files.items():
        file_path = repo_path / relative_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(data=content, encoding="utf-8")
        written_paths[relative_path] = file_path

    run_command(command=["git", "add", *files.keys()], cwd=repo_path, check=True, verify_stderr=False)
    run_command(command=["git", "commit", "-qm", message], cwd=repo_path, check=True, verify_stderr=False)
    return written_paths


def create_feature_commit(
    repo_path: Path,
    files: dict[str, str],
    message: str = "head",
    branch_name: str = "feature",
) -> dict[str, Path]:
    """Create a new branch from HEAD and commit updated files on it.

    Args:
        repo_path: Root directory of the git repository.
        files: Mapping of repository-relative file paths to UTF-8 text contents.
        message: Git commit message for the feature commit.
        branch_name: Name of the new git branch to create and check out.

    Returns:
        Mapping of each repository-relative file path to its written ``Path``.
    """
    run_command(command=["git", "checkout", "-qb", branch_name], cwd=repo_path, check=True, verify_stderr=False)
    return commit_repo_files(repo_path=repo_path, files=files, message=message)


def remove_repo_file_on_branch(
    repo_path: Path,
    relative_path: str,
    message: str = "remove file",
    branch_name: str = "feature",
) -> Path:
    """Create a new branch from HEAD, remove a tracked file, and commit the removal.

    Args:
        repo_path: Root directory of the git repository.
        relative_path: Repository-relative path of the file to remove.
        message: Git commit message for the removal commit.
        branch_name: Name of the new git branch to create and check out.

    Returns:
        Path to the removed file inside ``repo_path``.
    """
    run_command(command=["git", "checkout", "-qb", branch_name], cwd=repo_path, check=True, verify_stderr=False)
    run_command(command=["git", "rm", "-q", relative_path], cwd=repo_path, check=True, verify_stderr=False)
    run_command(command=["git", "commit", "-qm", message], cwd=repo_path, check=True, verify_stderr=False)
    return repo_path / relative_path


def build_json_response(payload: dict[str, Any]) -> MagicMock:
    """Build a mocked ``urlopen`` context-manager response returning JSON payload bytes.

    Args:
        payload: JSON-serializable dictionary to encode as the response body.

    Returns:
        ``MagicMock`` configured as a context manager yielding JSON-encoded payload bytes.
    """
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = dumps(payload).encode()
    return response


def build_pr_files_response(files_payload: list[dict[str, str]]) -> MagicMock:
    """Build a mocked ``urlopen`` context-manager response for GitHub PR files API.

    Args:
        files_payload: List of PR file-entry dictionaries to JSON-encode as the response body.

    Returns:
        ``MagicMock`` configured as a context manager yielding JSON-encoded payload bytes.
    """
    response = MagicMock()
    response.__enter__.return_value = response
    response.headers = {}
    response.read.return_value = dumps(files_payload).encode()
    return response


def extract_conftest_from_git_repo(
    git_repo: Path,
    old_source: str,
    new_source: str,
    extractor: Callable[..., tuple[set[str] | None, set[str] | None]],
) -> tuple[set[str] | None, set[str] | None]:
    """Commit base and head ``conftest.py`` revisions and extract modified items.

    Args:
        git_repo: Initialized git repository root path on branch ``main``.
        old_source: Base ``conftest.py`` source committed on ``main``.
        new_source: Updated ``conftest.py`` source committed on ``feature``.
        extractor: Callable with the ``_extract_modified_items_from_conftest`` signature.

    Returns:
        Tuple of ``(modified_fixtures, modified_functions)`` returned by ``extractor``.
    """
    commit_repo_files(repo_path=git_repo, files={"conftest.py": old_source}, message="base")
    feature_paths = create_feature_commit(repo_path=git_repo, files={"conftest.py": new_source}, message="head")
    return extractor(
        changed_file=feature_paths["conftest.py"],
        base_branch="main",
        repo_root=git_repo,
        github_pr_info=None,
    )


def build_analyzer_in_git_repo(
    git_repo: Path,
    old_utils_source: str,
    new_utils_source: str,
    test_source: str,
    analyzer_cls: type[Any],
    marked_test_cls: type[Any],
    extra_files: dict[str, str] | None = None,
    imported_symbols: set[str] | None = None,
) -> tuple[Any, Path]:
    """Create base/head ``utils.py`` commits and a configured marker test analyzer.

    Args:
        git_repo: Initialized git repository root path on branch ``main``.
        old_utils_source: Base ``utils.py`` source committed on ``main``.
        new_utils_source: Updated ``utils.py`` source committed on ``feature``.
        test_source: Marked test source committed at ``tests/test_sample.py``.
        analyzer_cls: Analyzer class to instantiate (e.g., ``MarkerTestAnalyzer``).
        marked_test_cls: Marked-test dataclass to instantiate (e.g., ``MarkedTest``).
        extra_files: Optional additional repository-relative files to commit on ``main``
            and register as dependencies of the marked test.
        imported_symbols: Optional symbol names imported from ``utils.py`` by the marked
            test; defaults to ``{"helper"}``.

    Returns:
        Tuple of ``(analyzer, utils_path)`` ready for ``analyzer.analyze_impact``.
    """
    base_files: dict[str, str] = {
        "utils.py": old_utils_source,
        "tests/test_sample.py": test_source,
    }
    if extra_files:
        base_files.update(extra_files)

    base_paths = commit_repo_files(repo_path=git_repo, files=base_files, message="base")
    feature_paths = create_feature_commit(repo_path=git_repo, files={"utils.py": new_utils_source}, message="head")
    utils_path = feature_paths["utils.py"]
    test_path = base_paths["tests/test_sample.py"]
    extra_paths = [base_paths[relative_path] for relative_path in (extra_files or {})]
    symbols = {"helper"} if imported_symbols is None else set(imported_symbols)

    analyzer = analyzer_cls(
        marker_expression="smoke",
        repo_root=git_repo,
        base_branch="main",
    )
    node_id = "tests/test_sample.py::test_helper"
    analyzer.marked_tests = {
        node_id: marked_test_cls(
            file_path=test_path.resolve(),
            test_name="test_helper",
            node_id=node_id,
            dependencies={utils_path.resolve(), *(path.resolve() for path in extra_paths)},
            fixtures=set(),
            symbol_imports={utils_path.resolve(): symbols},
        )
    }
    return analyzer, utils_path
