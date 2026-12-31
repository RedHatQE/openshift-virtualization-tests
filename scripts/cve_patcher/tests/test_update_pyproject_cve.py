"""Unit tests for scripts/cve_patcher/update_pyproject_cve.py."""

from __future__ import annotations

from subprocess import CalledProcessError, TimeoutExpired
from tomllib import loads
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, call, patch

from pytest import mark, raises

from scripts.cve_patcher.update_pyproject_cve import (
    SUBPROCESS_TIMEOUT_SECONDS,
    _find_toml_array_end,
    _has_constraint_dependency,
    build_updated_requirement,
    main,
    normalize_package_name,
    parse_requirement,
    update_constraint_dependencies_text,
    update_pyproject_cve,
)

if TYPE_CHECKING:
    from pathlib import Path

SUBPROCESS_RUN_TARGET = "scripts.cve_patcher.update_pyproject_cve.subprocess_run"


@mark.parametrize(
    argnames=("raw_name", "expected"),
    argvalues=[
        ("python_multipart", "python-multipart"),
        ("Python.Multipart", "python-multipart"),
        ("Foo___Bar--Baz", "foo-bar-baz"),
        ("urllib3", "urllib3"),
    ],
)
def test_normalize_package_name(raw_name: str, expected: str) -> None:
    """PEP 503 normalization collapses separators to hyphens and lowercases names."""
    assert normalize_package_name(name=raw_name) == expected, f"Unexpected normalized name for {raw_name!r}"


@mark.parametrize(
    argnames=("existing", "version", "expected_cmd_req", "expected_marker"),
    argvalues=[
        ("urllib3>=2.2.3", "2.6.0", "urllib3>=2.6.0", None),
        ("urllib3~=2.2.3", "2.6.0", "urllib3~=2.6.0", None),
        ("urllib3==2.2.3", "2.6.0", "urllib3==2.6.0", None),
        ("urllib3>=1.26,<3.0", "2.6.0", "urllib3>=2.6.0,<3.0", None),
        ("urllib3>=1.26, <=2.9, !=2.0", "2.6.0", "urllib3>=2.6.0,<=2.9,!=2.0", None),
        ("requests[socks]>=2.31.0", "2.32.4", "requests[socks]>=2.32.4", None),
        (
            "requests[socks]>=2.31.0,<3.0; sys_platform == 'linux'",
            "2.32.4",
            "requests[socks]>=2.32.4,<3.0",
            "sys_platform == 'linux'",
        ),
        ("certifi", "2026.1.4", "certifi>=2026.1.4", None),
    ],
)
def test_direct_project_dependency_runs_uv_add(
    tmp_path: Path,
    existing: str,
    version: str,
    expected_cmd_req: str,
    expected_marker: str | None,
) -> None:
    """Direct [project].dependencies entries run uv add --no-sync preserving operators, bounds, extras, and markers."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data=f'[project]\nname = "demo"\ndependencies = [\n  "{existing}",\n]\n',
        encoding="utf-8",
    )
    package = parse_requirement(requirement=existing).name

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package=package, version=version, pyproject_path=pyproject_path)

    expected_cmd = ["uv", "add", "--no-sync"]
    if expected_marker is not None:
        expected_cmd.extend(["--marker", expected_marker])
    expected_cmd.append(expected_cmd_req)

    mock_run.assert_called_once_with(
        args=expected_cmd,
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )


def test_direct_optional_dependency_passes_optional_flag(tmp_path: Path) -> None:
    """Direct [project.optional-dependencies] entries run uv add --no-sync --optional <extra>."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data=(
            '[project]\nname = "demo"\ndependencies = []\n\n'
            "[project.optional-dependencies]\n"
            'utilities-test = [\n  "pytest>=9.0.0",\n  "pytest-cov>=4.1.0",\n]\n'
        ),
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package="pytest-cov", version="6.0.0", pyproject_path=pyproject_path)

    mock_run.assert_called_once_with(
        args=["uv", "add", "--no-sync", "--optional", "utilities-test", "pytest-cov>=6.0.0"],
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )


def test_direct_dependency_group_passes_group_flag_and_skips_include_group(tmp_path: Path) -> None:
    """Direct [dependency-groups] entries run uv add --no-sync --group <group> and ignore dict include-group items."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data=(
            '[project]\nname = "demo"\ndependencies = []\n\n'
            "[dependency-groups]\n"
            'base = [\n  "packaging>=24.0",\n]\n'
            'cve-patcher = [\n  {include-group = "base"},\n  "cvss>=3.6",\n]\n'
        ),
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package="cvss", version="3.8", pyproject_path=pyproject_path)

    mock_run.assert_called_once_with(
        args=["uv", "add", "--no-sync", "--group", "cve-patcher", "cvss>=3.8"],
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )


def test_direct_dependency_also_updates_existing_constraint_and_locks(tmp_path: Path) -> None:
    """Direct dep that also exists in [tool.uv] constraint-dependencies updates both and runs uv lock."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data=(
            '[project]\nname = "demo"\ndependencies = [\n  "urllib3>=2.2.3",\n]\n\n'
            "[tool.uv]\n"
            "constraint-dependencies = [\n"
            '  "certifi>=2026.1.4",\n'
            '  "urllib3>=2.2.3,<3.0",\n'
            "]\n"
        ),
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package="urllib3", version="2.6.0", pyproject_path=pyproject_path)

    assert mock_run.call_args_list == [
        call(
            args=["uv", "add", "--no-sync", "urllib3>=2.6.0"],
            cwd=tmp_path,
            check=True,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
            shell=False,
        ),
        call(
            args=["uv", "lock"],
            cwd=tmp_path,
            check=True,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
            shell=False,
        ),
    ], f"Unexpected subprocess calls: {mock_run.call_args_list!r}"

    parsed = loads(pyproject_path.read_text(encoding="utf-8"))
    assert parsed["tool"]["uv"]["constraint-dependencies"] == [
        "certifi>=2026.1.4",
        "urllib3>=2.6.0,<3.0",
    ], f"Unexpected constraint-dependencies: {parsed['tool']['uv']['constraint-dependencies']!r}"


def test_transitive_dep_inserts_tool_uv_before_tool_uv_sources(tmp_path: Path) -> None:
    """When [tool.uv] is absent and [tool.uv.sources] exists, insert [tool.uv] immediately before [tool.uv.sources]."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data=(
            '[project]\nname = "demo"\ndependencies = [\n  "requests>=2.32.3",\n]\n\n'
            "[tool.uv.sources]\n\n"
            "# Keep this comment\n"
            "[tool.coverage.run]\n"
            'source = ["utilities"]\n'
        ),
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package="oauthlib", version="3.3.1", pyproject_path=pyproject_path)

    mock_run.assert_called_once_with(
        args=["uv", "lock"],
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )

    updated_text = pyproject_path.read_text(encoding="utf-8")
    expected_block = '[tool.uv]\nconstraint-dependencies = [\n  "oauthlib>=3.3.1",\n]\n\n[tool.uv.sources]\n'
    assert expected_block in updated_text, f"Expected [tool.uv] block before [tool.uv.sources]:\n{updated_text}"
    assert "# Keep this comment" in updated_text, "Existing comments must be preserved"
    parsed = loads(updated_text)
    assert parsed["tool"]["uv"]["constraint-dependencies"] == ["oauthlib>=3.3.1"], (
        f"Unexpected constraint-dependencies: {parsed['tool']['uv']['constraint-dependencies']!r}"
    )


def test_transitive_dep_adds_sorted_entry_preserving_surrounding_comments(tmp_path: Path) -> None:
    """Adding to constraint-dependencies sorts entries, preserves surrounding comments, and drops interior comments."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data=(
            '[project]\nname = "demo"\ndependencies = []\n\n'
            "# Security constraints section\n"
            "[tool.uv] # uv table comment\n"
            "# Keep comment above constraint-dependencies\n"
            "constraint-dependencies = [\n"
            '  # inline comment with [brackets] and "quotes"\n'
            '  "urllib3>=2.5.0",\n'
            '  "certifi>=2026.1.4",\n'
            "]\n"
            "# Keep comment below constraint-dependencies\n"
            "managed = true\n"
        ),
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package="idna", version="3.10", pyproject_path=pyproject_path)

    mock_run.assert_called_once_with(
        args=["uv", "lock"],
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )

    updated_text = pyproject_path.read_text(encoding="utf-8")
    assert "# Security constraints section" in updated_text, "Header comment lost"
    assert "[tool.uv] # uv table comment" in updated_text, "Inline table header comment lost"
    assert "# Keep comment above constraint-dependencies" in updated_text, "Pre-array comment lost"
    assert "# Keep comment below constraint-dependencies" in updated_text, "Post-array comment lost"
    assert '# inline comment with [brackets] and "quotes"' not in updated_text, (
        "Rewritten constraint-dependencies array should drop array-interior comments"
    )
    assert "managed = true" in updated_text, "Sibling [tool.uv] key lost"
    parsed = loads(updated_text)
    assert parsed["tool"]["uv"]["constraint-dependencies"] == [
        "certifi>=2026.1.4",
        "idna>=3.10",
        "urllib3>=2.5.0",
    ], f"Expected sorted constraints, got {parsed['tool']['uv']['constraint-dependencies']!r}"


def test_transitive_dep_updates_existing_normalized_constraint_in_place(tmp_path: Path) -> None:
    """Updating an existing constraint matches via PEP 503 normalization and preserves upper bounds and markers."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data=(
            '[project]\nname = "demo"\ndependencies = []\n\n'
            "[tool.uv]\n"
            "constraint-dependencies = [\n"
            '  "certifi>=2026.1.4",\n'
            """  'Python_Multipart>=0.0.18,<1.0; sys_platform == "linux"',\n"""
            "]\n"
        ),
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package="python-multipart", version="0.0.22", pyproject_path=pyproject_path)

    mock_run.assert_called_once_with(
        args=["uv", "lock"],
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )

    parsed = loads(pyproject_path.read_text(encoding="utf-8"))
    assert parsed["tool"]["uv"]["constraint-dependencies"] == [
        "certifi>=2026.1.4",
        'python-multipart>=0.0.22,<1.0; sys_platform == "linux"',
    ], f"Unexpected normalized constraint update: {parsed['tool']['uv']['constraint-dependencies']!r}"


def test_transitive_dep_inserts_into_existing_tool_uv_without_constraints(tmp_path: Path) -> None:
    """When [tool.uv] exists without constraint-dependencies, insert at end of [tool.uv] before next table."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data=('[project]\nname = "demo"\ndependencies = []\n\n[tool.uv]\nmanaged = true\n\n[tool.uv.sources]\n'),
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package="pygments", version="2.19.1", pyproject_path=pyproject_path)

    mock_run.assert_called_once_with(
        args=["uv", "lock"],
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )

    updated_text = pyproject_path.read_text(encoding="utf-8")
    parsed = loads(updated_text)
    assert parsed["tool"]["uv"]["managed"] is True, "Existing [tool.uv] settings must be preserved"
    assert parsed["tool"]["uv"]["constraint-dependencies"] == ["pygments>=2.19.1"], (
        f"Unexpected constraints: {parsed['tool']['uv']['constraint-dependencies']!r}"
    )
    assert updated_text.index("constraint-dependencies") < updated_text.index("[tool.uv.sources]"), (
        f"constraint-dependencies should appear before [tool.uv.sources]:\n{updated_text}"
    )


def test_transitive_dep_appends_tool_uv_at_eof_when_no_uv_tables_exist(tmp_path: Path) -> None:
    """When neither [tool.uv] nor [tool.uv.sources] exists, append [tool.uv] at EOF."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data='[project]\nname = "demo"\ndependencies = []\n',
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package="cryptography", version="44.0.1", pyproject_path=pyproject_path)

    mock_run.assert_called_once_with(
        args=["uv", "lock"],
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )

    updated_text = pyproject_path.read_text(encoding="utf-8")
    assert updated_text.endswith('\n[tool.uv]\nconstraint-dependencies = [\n  "cryptography>=44.0.1",\n]\n'), (
        f"Unexpected EOF formatting:\n{updated_text}"
    )
    parsed = loads(updated_text)
    assert parsed["tool"]["uv"]["constraint-dependencies"] == ["cryptography>=44.0.1"], (
        f"Unexpected constraints: {parsed['tool']['uv']['constraint-dependencies']!r}"
    )


def test_transitive_dep_handles_inline_single_line_constraint_array(tmp_path: Path) -> None:
    """Single-line inline constraint-dependencies array is parsed, merged, sorted, and rewritten."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data=(
            '[project]\nname = "demo"\ndependencies = []\n\n'
            "[tool.uv]\n"
            'constraint-dependencies = ["requests[socks]>=2.31.0", "urllib3>=2.2.0"]\n'
        ),
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        update_pyproject_cve(package="certifi", version="2026.1.4", pyproject_path=pyproject_path)

    mock_run.assert_called_once_with(
        args=["uv", "lock"],
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )

    updated_text = pyproject_path.read_text(encoding="utf-8")
    parsed = loads(updated_text)
    assert parsed["tool"]["uv"]["constraint-dependencies"] == [
        "certifi>=2026.1.4",
        "requests[socks]>=2.31.0",
        "urllib3>=2.2.0",
    ], f"Unexpected inline array update: {parsed['tool']['uv']['constraint-dependencies']!r}"


def test_toml_scanner_handles_multiline_strings_and_escapes() -> None:
    """TOML array scanner handles escaped quotes, multiline basic/literal strings, and trailing EOF."""
    content = '[tool.uv]\nconstraint-dependencies = [\n  """a\\"b[0]""",\n  \'\'\'c[1]\'\'\',\n  "pkg>=1.0",\n]'
    bracket_index = content.index("[", content.index("constraint-dependencies"))
    end_index = _find_toml_array_end(text=content, open_bracket_index=bracket_index)
    assert end_index == len(content), f"Expected array end at {len(content)}, got {end_index}"


def test_toml_scanner_raises_on_unterminated_array() -> None:
    """Unterminated TOML array raises ValueError."""
    with raises(ValueError, match="Unterminated TOML array"):
        _find_toml_array_end(text='["pkg>=1.0" # comment without newline', open_bracket_index=0)


def test_update_constraint_dependencies_text_eof_edge_cases() -> None:
    """Empty content and content without trailing newline still produce valid TOML."""
    empty_result = update_constraint_dependencies_text(content="", package="pkg", version="1.0.0")
    assert loads(empty_result)["tool"]["uv"]["constraint-dependencies"] == ["pkg>=1.0.0"], (
        f"Unexpected empty content result: {empty_result!r}"
    )

    no_newline_result = update_constraint_dependencies_text(
        content='[project]\nname = "demo"',
        package="pkg",
        version="1.0.0",
    )
    assert loads(no_newline_result)["tool"]["uv"]["constraint-dependencies"] == ["pkg>=1.0.0"], (
        f"Unexpected no-newline result: {no_newline_result!r}"
    )

    uv_at_eof = update_constraint_dependencies_text(
        content="[tool.uv]\nmanaged = true",
        package="pkg",
        version="1.0.0",
    )
    parsed_uv_at_eof = loads(uv_at_eof)
    assert parsed_uv_at_eof["tool"]["uv"]["managed"] is True, "managed key lost"
    assert parsed_uv_at_eof["tool"]["uv"]["constraint-dependencies"] == ["pkg>=1.0.0"], (
        f"Unexpected [tool.uv] at EOF result: {uv_at_eof!r}"
    )


def test_helper_edge_cases() -> None:
    """Verify parse_requirement error, build_updated_requirement marker inclusion, and _has_constraint_dependency."""
    with raises(ValueError, match="Invalid PEP 508 requirement"):
        parse_requirement(requirement="---invalid")

    parsed = parse_requirement(requirement="pkg>=1.0; os_name == 'posix'")
    assert build_updated_requirement(parsed=parsed, version="2.0", include_marker=True) == (
        "pkg>=2.0; os_name == 'posix'"
    ), "Expected marker to be included"

    assert _has_constraint_dependency(pyproject_data={"tool": "not-a-dict"}, normalized_package="pkg") is False, (
        "Expected False when [tool] is not a dict"
    )
    assert (
        _has_constraint_dependency(pyproject_data={"tool": {"uv": "not-a-dict"}}, normalized_package="pkg") is False
    ), "Expected False when [tool.uv] is not a dict"
    assert (
        _has_constraint_dependency(
            pyproject_data={"tool": {"uv": {"constraint-dependencies": "not-a-list"}}},
            normalized_package="pkg",
        )
        is False
    ), "Expected False when constraint-dependencies is not a list"


@mark.parametrize(
    argnames=("existing", "version", "expected"),
    argvalues=[
        ("pkg~=2.0", "3", "pkg>=3"),
        ("pkg~=2.0", "3+local.1", "pkg>=3"),
        ("pkg~=2.0", "3.1+local", "pkg~=3.1"),
        ("pkg==2.0", "3.1+local", "pkg==3.1+local"),
    ],
)
def test_build_updated_requirement_compatible_release_single_segment_fallback(
    existing: str,
    version: str,
    expected: str,
) -> None:
    """PEP 440 ~= falls back to >= without a dot, and local versions are stripped except for ==."""
    parsed = parse_requirement(requirement=existing)
    assert build_updated_requirement(parsed=parsed, version=version) == expected, (
        f"Expected {expected!r} for {existing!r} bumped to {version!r}"
    )


def test_transitive_constraint_strips_local_version() -> None:
    """Newly added transitive constraints strip PEP 440 +local segments to keep >= valid."""
    appended = update_constraint_dependencies_text(
        content='[project]\nname = "demo"\n',
        package="pkg",
        version="1.0.0+local1",
    )
    assert loads(appended)["tool"]["uv"]["constraint-dependencies"] == ["pkg>=1.0.0"], (
        f"Expected +local to be stripped on new [tool.uv] block, got {appended!r}"
    )

    inserted = update_constraint_dependencies_text(
        content="[tool.uv]\nmanaged = true\n",
        package="pkg",
        version="1.0.0+local1",
    )
    assert loads(inserted)["tool"]["uv"]["constraint-dependencies"] == ["pkg>=1.0.0"], (
        f"Expected +local to be stripped when adding constraint-dependencies key, got {inserted!r}"
    )

    merged = update_constraint_dependencies_text(
        content='[tool.uv]\nconstraint-dependencies = [\n  "other>=2.0.0",\n]\n',
        package="pkg",
        version="1.0.0+local1",
    )
    assert loads(merged)["tool"]["uv"]["constraint-dependencies"] == ["other>=2.0.0", "pkg>=1.0.0"], (
        f"Expected +local to be stripped when merging new constraint, got {merged!r}"
    )


@mark.parametrize(
    argnames="lock_error",
    argvalues=[
        CalledProcessError(returncode=1, cmd=["uv", "lock"]),
        TimeoutExpired(cmd=["uv", "lock"], timeout=SUBPROCESS_TIMEOUT_SECONDS),
        FileNotFoundError("uv not found"),
    ],
)
def test_uv_lock_failure_restores_pyproject_content(
    tmp_path: Path,
    lock_error: CalledProcessError | TimeoutExpired | OSError,
) -> None:
    """When uv lock fails, times out, or raises OSError, pyproject.toml is restored to its exact original content."""
    original_content = (
        '[project]\nname = "demo"\ndependencies = [\n  "requests>=2.32.3",\n]\n\n'
        "[tool.uv]\n"
        "constraint-dependencies = [\n"
        '  "certifi>=2026.1.4",\n'
        "]\n"
    )
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(data=original_content, encoding="utf-8")

    with patch(target=SUBPROCESS_RUN_TARGET, side_effect=lock_error):
        with raises(type(lock_error)):
            update_pyproject_cve(package="urllib3", version="2.6.0", pyproject_path=pyproject_path)

    assert pyproject_path.read_text(encoding="utf-8") == original_content, (
        "Expected pyproject.toml to be restored to its exact original content after uv lock failure"
    )


@mark.parametrize(
    argnames="invalid_package",
    argvalues=[
        "",
        "-leading-dash",
        "pkg; id",
        "pkg name",
        "pkg\n",
        "../evil",
    ],
)
def test_invalid_package_name_raises_value_error(tmp_path: Path, invalid_package: str) -> None:
    """Invalid package names raise ValueError before touching pyproject.toml or subprocesses."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(data='[project]\nname = "demo"\n', encoding="utf-8")

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        with raises(ValueError, match="Invalid package name"):
            update_pyproject_cve(package=invalid_package, version="1.0.0", pyproject_path=pyproject_path)

    mock_run.assert_not_called()


@mark.parametrize(
    argnames="invalid_version",
    argvalues=[
        "",
        "v1.0.0",
        "1.0.0; id",
        "1.0.0 extra",
        "1.0.0\n",
        "$(id)",
    ],
)
def test_invalid_version_raises_value_error(tmp_path: Path, invalid_version: str) -> None:
    """Invalid version strings raise ValueError before touching pyproject.toml or subprocesses."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(data='[project]\nname = "demo"\n', encoding="utf-8")

    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        with raises(ValueError, match="Invalid version"):
            update_pyproject_cve(package="urllib3", version=invalid_version, pyproject_path=pyproject_path)

    mock_run.assert_not_called()


def test_missing_pyproject_raises_file_not_found(tmp_path: Path) -> None:
    """Missing pyproject.toml raises FileNotFoundError."""
    missing_path = tmp_path / "nonexistent.toml"
    with patch(target=SUBPROCESS_RUN_TARGET) as mock_run:
        with raises(FileNotFoundError):
            update_pyproject_cve(package="urllib3", version="2.6.0", pyproject_path=missing_path)

    mock_run.assert_not_called()


def test_cli_main_succeeds_and_returns_zero(tmp_path: Path) -> None:
    """CLI main() parses positional args and --pyproject and returns 0 on success."""
    pyproject_path = tmp_path / "pyproject.toml"
    pyproject_path.write_text(
        data='[project]\nname = "demo"\ndependencies = [\n  "urllib3>=2.2.3",\n]\n',
        encoding="utf-8",
    )

    with patch(target=SUBPROCESS_RUN_TARGET, new=MagicMock()) as mock_run:
        exit_code = main(argv=["urllib3", "2.6.0", "--pyproject", str(pyproject_path)])

    assert exit_code == 0, f"Expected exit code 0, got {exit_code}"
    mock_run.assert_called_once_with(
        args=["uv", "add", "--no-sync", "urllib3>=2.6.0"],
        cwd=tmp_path,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )


def test_cli_main_exits_nonzero_on_missing_arguments() -> None:
    """CLI main() raises SystemExit with non-zero status when required positional args are missing."""
    with raises(SystemExit) as exc_info:
        main(argv=[])

    assert exc_info.value.code != 0, f"Expected non-zero SystemExit code, got {exc_info.value.code!r}"
