"""Update pyproject.toml and uv.lock for a Renovate CVE fix.

Stdlib-only script intended to run inside the Renovate container where only
Python 3.14 stdlib and ``uv`` are available.
"""

from __future__ import annotations

from argparse import ArgumentParser
from dataclasses import dataclass
from json import dumps as dump_json
from logging import INFO, basicConfig, getLogger
from pathlib import Path
from re import MULTILINE
from re import compile as compile_regex
from subprocess import CalledProcessError, TimeoutExpired
from subprocess import run as subprocess_run
from tomllib import loads
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from argparse import Namespace
    from typing import Any

LOGGER = getLogger(name=__name__)

PACKAGE_NAME_RE = compile_regex(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")
VERSION_RE = compile_regex(pattern=r"^[0-9][A-Za-z0-9._+!-]*\Z")
PEP503_SEPARATOR_RE = compile_regex(pattern=r"[-_.]+")
PEP508_BODY_RE = compile_regex(pattern=r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]+\])?\s*(.*)$")
TOOL_UV_HEADER_RE = compile_regex(pattern=r"^\[tool\.uv\]\s*(?:#.*)?$", flags=MULTILINE)
TOOL_UV_SOURCES_HEADER_RE = compile_regex(pattern=r"^\[tool\.uv\.sources\]\s*(?:#.*)?$", flags=MULTILINE)
NEXT_TABLE_HEADER_RE = compile_regex(pattern=r"^\[", flags=MULTILINE)
CONSTRAINT_DEPS_KEY_RE = compile_regex(pattern=r"^[ \t]*constraint-dependencies\s*=\s*\[", flags=MULTILINE)

SUBPROCESS_TIMEOUT_SECONDS = 120


@dataclass(frozen=True, slots=True)
class ParsedRequirement:
    """Parsed components of a PEP 508 dependency requirement."""

    name: str
    extras: str
    specifier: str
    marker: str


@dataclass(frozen=True, slots=True)
class DirectDeclaration:
    """Direct dependency declaration located in pyproject.toml."""

    parsed: ParsedRequirement
    optional_extra: str | None = None
    dependency_group: str | None = None


def validate_package_name(package: str) -> str:
    """Validate a PyPI package name against the allowed character set.

    Args:
        package: Candidate PyPI package name.

    Returns:
        The validated package name.

    Raises:
        ValueError: If the package name does not match the allowed pattern.
    """
    if not PACKAGE_NAME_RE.match(package):
        raise ValueError(f"Invalid package name: {package!r}")
    return package


def validate_version(version: str) -> str:
    """Validate a PEP 440-style version string against the allowed character set.

    Args:
        version: Candidate version string.

    Returns:
        The validated version string.

    Raises:
        ValueError: If the version string does not match the allowed pattern.
    """
    if not VERSION_RE.match(version):
        raise ValueError(f"Invalid version: {version!r}")
    return version


def normalize_package_name(name: str) -> str:
    """Normalize a PyPI package name according to PEP 503.

    Args:
        name: Raw package name.

    Returns:
        Lowercased PEP 503-normalized package name.
    """
    return PEP503_SEPARATOR_RE.sub(repl="-", string=name).lower()


def parse_requirement(requirement: str) -> ParsedRequirement:
    """Parse a PEP 508 requirement string into name, extras, specifier, and marker.

    Args:
        requirement: PEP 508 requirement string.

    Returns:
        Parsed requirement fields.

    Raises:
        ValueError: If the requirement string cannot be parsed.
    """
    body, _, raw_marker = requirement.partition(";")
    match = PEP508_BODY_RE.match(string=body.strip())
    if match is None:
        raise ValueError(f"Invalid PEP 508 requirement: {requirement!r}")
    return ParsedRequirement(
        name=match.group(1),
        extras=match.group(2) or "",
        specifier=match.group(3).strip(),
        marker=raw_marker.strip(),
    )


def _public_version(version: str) -> str:
    return version.split(sep="+", maxsplit=1)[0]


def build_updated_requirement(
    parsed: ParsedRequirement,
    version: str,
    include_marker: bool = True,
    package_name: str | None = None,
) -> str:
    """Build an updated PEP 508 requirement bumped to the target version.

    Preserves extras, ``~=`` (when the target version has multiple segments) or
    ``==`` leading operators (defaulting to ``>=``), any upper-bound or
    exclusion clauses (``<``, ``<=``, ``!=``), and optionally the environment
    marker.

    Args:
        parsed: Existing parsed requirement.
        version: Target minimum or pinned version.
        include_marker: Whether to append ``; <marker>`` when a marker is present.
        package_name: Optional override for the package name in the output.

    Returns:
        Updated PEP 508 requirement string.
    """
    name = package_name if package_name is not None else parsed.name
    clauses = [clause.strip() for clause in parsed.specifier.split(",") if clause.strip()]
    public_version = _public_version(version=version)
    if parsed.specifier.startswith("~=") and "." in public_version:
        operator = "~="
    elif parsed.specifier.startswith("=="):
        operator = "=="
    else:
        operator = ">="

    effective_version = version if operator == "==" else public_version
    preserved_clauses = [clause for clause in clauses if clause.startswith(("<", "<=", "!="))]
    updated_specifier = ",".join([f"{operator}{effective_version}", *preserved_clauses])
    updated = f"{name}{parsed.extras}{updated_specifier}"
    if include_marker and parsed.marker:
        return f"{updated}; {parsed.marker}"
    return updated


def find_direct_declarations(
    pyproject_data: dict[str, Any],
    normalized_package: str,
) -> list[DirectDeclaration]:
    """Find all direct declarations of a package across pyproject.toml sections.

    Searches ``[project].dependencies``, ``[project.optional-dependencies]``,
    and ``[dependency-groups]`` (ignoring non-string entries such as
    ``{include-group = ...}``).

    Args:
        pyproject_data: Parsed pyproject.toml mapping.
        normalized_package: PEP 503-normalized package name to match.

    Returns:
        Matching direct dependency declarations in section order.
    """
    declarations: list[DirectDeclaration] = []

    project = pyproject_data.get("project", {})
    if isinstance(project, dict):
        for entry in project.get("dependencies", []):
            if isinstance(entry, str):
                parsed = parse_requirement(requirement=entry)
                if normalize_package_name(name=parsed.name) == normalized_package:
                    declarations.append(DirectDeclaration(parsed=parsed))

        optional_deps = project.get("optional-dependencies", {})
        if isinstance(optional_deps, dict):
            for extra_name, entries in optional_deps.items():
                if isinstance(entries, list):
                    for entry in entries:
                        if isinstance(entry, str):
                            parsed = parse_requirement(requirement=entry)
                            if normalize_package_name(name=parsed.name) == normalized_package:
                                declarations.append(
                                    DirectDeclaration(parsed=parsed, optional_extra=extra_name),
                                )

    dep_groups = pyproject_data.get("dependency-groups", {})
    if isinstance(dep_groups, dict):
        for group_name, entries in dep_groups.items():
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, str):
                        parsed = parse_requirement(requirement=entry)
                        if normalize_package_name(name=parsed.name) == normalized_package:
                            declarations.append(
                                DirectDeclaration(parsed=parsed, dependency_group=group_name),
                            )

    return declarations


def _has_constraint_dependency(
    pyproject_data: dict[str, Any],
    normalized_package: str,
) -> bool:
    tool_section = pyproject_data.get("tool", {})
    if not isinstance(tool_section, dict):
        return False
    uv_section = tool_section.get("uv", {})
    if not isinstance(uv_section, dict):
        return False
    constraints = uv_section.get("constraint-dependencies", [])
    if not isinstance(constraints, list):
        return False
    return any(
        isinstance(item, str)
        and normalize_package_name(name=parse_requirement(requirement=item).name) == normalized_package
        for item in constraints
    )


def _find_toml_array_end(text: str, open_bracket_index: int) -> int:
    depth = 0
    index = open_bracket_index
    length = len(text)

    while index < length:
        char = text[index]
        if char == "#":
            newline_index = text.find("\n", index)
            if newline_index == -1:
                break
            index = newline_index + 1
            continue
        if text.startswith('"""', index):
            index += 3
            while index < length:
                if text[index] == "\\":
                    index += 2
                    continue
                if text.startswith('"""', index):
                    index += 3
                    while index < length and text[index] == '"':
                        index += 1
                    break
                index += 1
            continue
        if text.startswith("'''", index):
            end_quote = text.find("'''", index + 3)
            if end_quote == -1:
                break
            index = end_quote + 3
            while index < length and text[index] == "'":
                index += 1
            continue
        if char == '"':
            index += 1
            while index < length:
                if text[index] == "\\":
                    index += 2
                    continue
                if text[index] == '"':
                    index += 1
                    break
                index += 1
            continue
        if char == "'":
            end_quote = text.find("'", index + 1)
            if end_quote == -1:
                break
            index = end_quote + 1
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1

    raise ValueError("Unterminated TOML array for constraint-dependencies")


def _format_constraint_dependencies(items: list[str]) -> str:
    lines = ["constraint-dependencies = ["]
    for item in items:
        lines.append(f"  {dump_json(obj=item, ensure_ascii=False)},")
    lines.append("]")
    return "\n".join(lines)


def _merge_constraint_dependencies(
    existing_items: list[str],
    package: str,
    version: str,
) -> list[str]:
    normalized_target = normalize_package_name(name=package)
    updated_items: list[str] = []
    found_existing = False

    for item in existing_items:
        parsed = parse_requirement(requirement=item)
        if normalize_package_name(name=parsed.name) == normalized_target:
            updated_items.append(
                build_updated_requirement(
                    parsed=parsed,
                    version=version,
                    include_marker=True,
                    package_name=package,
                )
            )
            found_existing = True
        else:
            updated_items.append(item)

    if not found_existing:
        public_version = _public_version(version=version)
        updated_items.append(f"{package}>={public_version}")

    return sorted(
        updated_items,
        key=lambda requirement: normalize_package_name(name=parse_requirement(requirement=requirement).name),
    )


def update_constraint_dependencies_text(
    content: str,
    package: str,
    version: str,
) -> str:
    """Update or insert ``[tool.uv] constraint-dependencies`` in pyproject.toml text.

    Preserves all existing comments and formatting outside the rewritten array.

    Args:
        content: Raw ``pyproject.toml`` text.
        package: Validated PyPI package name.
        version: Validated target minimum version.

    Returns:
        Updated ``pyproject.toml`` text.
    """
    public_version = _public_version(version=version)
    uv_header_match = TOOL_UV_HEADER_RE.search(string=content)
    if uv_header_match is not None:
        section_start = uv_header_match.end()
        next_header_match = NEXT_TABLE_HEADER_RE.search(string=content, pos=section_start)
        section_end = next_header_match.start() if next_header_match is not None else len(content)
        section_body = content[section_start:section_end]

        key_match = CONSTRAINT_DEPS_KEY_RE.search(string=section_body)
        if key_match is not None:
            abs_key_start = section_start + key_match.start()
            open_bracket_index = section_start + key_match.end() - 1
            abs_array_end = _find_toml_array_end(text=content, open_bracket_index=open_bracket_index)
            parsed_array = loads(content[abs_key_start:abs_array_end])
            existing_items = parsed_array["constraint-dependencies"]
            merged_items = _merge_constraint_dependencies(
                existing_items=existing_items,
                package=package,
                version=version,
            )
            replacement = _format_constraint_dependencies(items=merged_items)
            return f"{content[:abs_key_start]}{replacement}{content[abs_array_end:]}"

        formatted_constraints = _format_constraint_dependencies(items=[f"{package}>={public_version}"])
        body_without_trailing_newlines = section_body.rstrip("\n")
        trailing_newlines = "\n" * (len(section_body) - len(body_without_trailing_newlines))
        suffix = trailing_newlines or "\n"
        return (
            f"{content[:section_start]}{body_without_trailing_newlines}\n"
            f"{formatted_constraints}{suffix}{content[section_end:]}"
        )

    formatted_block = f"[tool.uv]\n{_format_constraint_dependencies(items=[f'{package}>={public_version}'])}\n"
    sources_match = TOOL_UV_SOURCES_HEADER_RE.search(string=content)
    if sources_match is not None:
        insert_pos = sources_match.start()
        return f"{content[:insert_pos]}{formatted_block}\n{content[insert_pos:]}"

    if not content:
        return formatted_block
    if content.endswith("\n"):
        return f"{content}\n{formatted_block}"
    return f"{content}\n\n{formatted_block}"


def _run_uv_add(
    declaration: DirectDeclaration,
    version: str,
    pyproject_path: Path,
) -> None:
    command = ["uv", "add", "--no-sync"]
    if declaration.optional_extra is not None:
        command.extend(["--optional", declaration.optional_extra])
    elif declaration.dependency_group is not None:
        command.extend(["--group", declaration.dependency_group])
    if declaration.parsed.marker:
        command.extend(["--marker", declaration.parsed.marker])
    command.append(
        build_updated_requirement(
            parsed=declaration.parsed,
            version=version,
            include_marker=False,
        )
    )
    LOGGER.info(f"Running {' '.join(command)}")
    subprocess_run(
        args=command,
        cwd=pyproject_path.parent,
        check=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        shell=False,
    )


def _write_and_lock_constraints(
    pyproject_path: Path,
    package: str,
    version: str,
) -> None:
    current_content = pyproject_path.read_text(encoding="utf-8")
    updated_content = update_constraint_dependencies_text(
        content=current_content,
        package=package,
        version=version,
    )
    loads(updated_content)
    pyproject_path.write_text(data=updated_content, encoding="utf-8")
    LOGGER.info(f"Updated [tool.uv] constraint-dependencies for {package}>={version} in {pyproject_path}")
    try:
        subprocess_run(
            args=["uv", "lock"],
            cwd=pyproject_path.parent,
            check=True,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
            shell=False,
        )
    except (CalledProcessError, TimeoutExpired, OSError) as err:
        LOGGER.error(f"uv lock failed after updating {pyproject_path}; restoring original content: {err}")
        pyproject_path.write_text(data=current_content, encoding="utf-8")
        raise


def update_pyproject_cve(
    package: str,
    version: str,
    pyproject_path: Path = Path("pyproject.toml"),
) -> None:
    """Update pyproject.toml and uv.lock for a CVE fix on a direct or transitive package.

    For direct declarations in ``[project].dependencies``,
    ``[project.optional-dependencies]``, or ``[dependency-groups]``, invokes
    ``uv add --no-sync`` with the matching section flag and marker, and also
    updates any pre-existing ``[tool.uv] constraint-dependencies`` entry.
    For transitive-only dependencies, updates ``[tool.uv] constraint-dependencies``
    in place and runs ``uv lock``.

    Args:
        package: PyPI package name to update.
        version: Minimum fixed version.
        pyproject_path: Path to ``pyproject.toml``.

    Raises:
        ValueError: If ``package`` or ``version`` fails validation.
        FileNotFoundError: If ``pyproject_path`` does not exist.
    """
    validate_package_name(package=package)
    validate_version(version=version)

    content = pyproject_path.read_text(encoding="utf-8")
    pyproject_data = loads(content)
    normalized_package = normalize_package_name(name=package)
    declarations = find_direct_declarations(
        pyproject_data=pyproject_data,
        normalized_package=normalized_package,
    )

    if declarations:
        for declaration in declarations:
            _run_uv_add(
                declaration=declaration,
                version=version,
                pyproject_path=pyproject_path,
            )
        if _has_constraint_dependency(
            pyproject_data=pyproject_data,
            normalized_package=normalized_package,
        ):
            _write_and_lock_constraints(
                pyproject_path=pyproject_path,
                package=package,
                version=version,
            )
        return

    _write_and_lock_constraints(
        pyproject_path=pyproject_path,
        package=package,
        version=version,
    )


def parse_args(argv: list[str] | None = None) -> Namespace:
    """Parse CLI arguments for the CVE pyproject updater.

    Args:
        argv: Optional argument vector; defaults to ``sys.argv[1:]`` when ``None``.

    Returns:
        Parsed argument namespace.
    """
    parser = ArgumentParser(description="Update pyproject.toml and uv.lock for a CVE dependency fix.")
    parser.add_argument("package", help="PyPI package name to update.")
    parser.add_argument("version", help="Minimum fixed version.")
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=Path("pyproject.toml"),
        help="Path to pyproject.toml (default: pyproject.toml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for updating pyproject.toml and uv.lock on CVE fixes.

    Args:
        argv: Optional argument vector; defaults to ``sys.argv[1:]`` when ``None``.

    Returns:
        Process exit code (``0`` on success).
    """
    basicConfig(level=INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = parse_args(argv=argv)
    update_pyproject_cve(
        package=args.package,
        version=args.version,
        pyproject_path=args.pyproject,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
