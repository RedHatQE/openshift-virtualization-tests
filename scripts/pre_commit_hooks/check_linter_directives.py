"""Check newly introduced linter suppression directives."""

from __future__ import annotations

from ast import (
    AsyncFunctionDef,
    ClassDef,
    ExceptHandler,
    FunctionDef,
    TryStar,
    dump,
    match_case,
    parse,
    stmt,
    walk,
)
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from copy import copy
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
from pathlib import Path, PurePosixPath
from re import IGNORECASE, compile, fullmatch
from tokenize import COMMENT, DEDENT, ENCODING, ENDMARKER, INDENT, NAME, NEWLINE, NL, OP, generate_tokens
from tomllib import TOMLDecodeError, loads
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from scripts.pre_commit_hooks.policy_types import PolicyViolation

if TYPE_CHECKING:
    from ast import Module, expr
    from collections.abc import Collection, Mapping
    from tokenize import TokenInfo
    from typing import Any

    _FingerprintNode = stmt | ExceptHandler | match_case

EXCEPTIONS_PATH = Path("scripts/pre_commit_hooks/exceptions.toml")
_DIRECTIVE_PATTERNS = {
    "noqa": compile(pattern=r"#\s*noqa\b", flags=IGNORECASE),
    "type-ignore": compile(pattern=r"#\s*type\s*:\s*ignore\b", flags=IGNORECASE),
    "pylint-disable": compile(pattern=r"#\s*pylint\s*:\s*disable\b", flags=IGNORECASE),
}
_PLACEHOLDER_VALUES = frozenset({"", "-", ".", "n/a", "none", "tba", "tbd"})
_SUITE_FIELDS = ("body", "orelse", "handlers", "finalbody", "cases")
_CLAUSE_HEADER_FIELDS = frozenset({"handlers", "cases"})
_LAYOUT_TOKEN_TYPES = frozenset({ENCODING, ENDMARKER})
_CLAUSE_LINE_TOKENS = frozenset({((NAME, "else"), (OP, ":")), ((NAME, "finally"), (OP, ":"))})


class ExceptionManifestError(ValueError):
    """Report an invalid linter-directive exception manifest."""


class _InvalidDirectiveError(ValueError):
    def __init__(self, line_number: int, directive: str) -> None:
        super().__init__(f"line {line_number} must contain exactly one supported suppression: {directive!r}")
        self.line_number = line_number


@dataclass(frozen=True, slots=True)
class DirectiveException:
    """Describe one explicitly reviewed linter-directive exception."""

    rule: str
    path: str
    directive: str
    source_fingerprint: str
    reason: str
    approval_url: str


@dataclass(frozen=True, slots=True)
class _Directive:
    rule: str
    text: str
    line_number: int
    fingerprint: str

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.rule, self.text, self.fingerprint


def _normalized_directive(comment: str) -> str:
    return " ".join(comment.strip().split())


def _rule_for_directive(directive: str) -> str:
    matches = [rule for rule, pattern in _DIRECTIVE_PATTERNS.items() if pattern.search(string=directive)]
    if len(matches) != 1:
        raise ExceptionManifestError(f"directive must contain exactly one supported suppression: {directive!r}")
    return matches[0]


def _last_line(node: stmt | ExceptHandler) -> int:
    return node.end_lineno or node.lineno


@dataclass(frozen=True, slots=True)
class _TokenScan:
    """Result of one ``tokenize`` pass over a source file."""

    code_tokens_by_line: dict[int, list[TokenInfo]]
    continued_code_lines: dict[int, int]
    case_positions: list[tuple[int, int]]
    at_positions: list[tuple[int, int]]
    comments: list[tuple[int, str]]
    indented_suite_comment_lines: frozenset[int]


def _indent_column(prefix: str) -> int:
    return len(prefix.rpartition("\f")[2].expandtabs(8))


def _token_scan(source: str) -> _TokenScan:
    r"""Tokenize ``source`` once into the per-line and per-keyword data fingerprints need.

    Universal-newline splitting matches ``ast.parse`` (``\r``, ``\r\n``, and
    ``\n``) without splitting on ``\x0c`` or ``\u2028``. Tokens that carry no
    code are dropped, multiline tokens count on every line they span,
    comment-only or blank lines inside an active logical line map back to the
    preceding code line of that logical line, and standalone comment-only lines
    indented within a lexical compound suite are recorded in
    ``indented_suite_comment_lines``.

    Args:
        source: Complete Python source.

    Returns:
        Code tokens per one-based line, continuation-line mappings, sorted
        ``case`` and ``@`` positions, comment tokens, and
        ``indented_suite_comment_lines``.
    """
    code_tokens_by_line: dict[int, list[TokenInfo]] = defaultdict(list)
    continued_code_lines: dict[int, int] = {}
    case_positions: list[tuple[int, int]] = []
    at_positions: list[tuple[int, int]] = []
    comments: list[tuple[int, str]] = []
    indent_stack: list[int] = [0]
    indented_suite_comment_lines: set[int] = set()
    logical_line_code_line: int | None = None
    for token in generate_tokens(readline=StringIO(initial_value=source, newline=None).readline):
        if token.type == INDENT:
            indent_stack.append(_indent_column(prefix=token.string))
            continue
        if token.type == DEDENT:
            indent_stack.pop()
            continue
        if token.type in {COMMENT, NEWLINE, NL}:
            line_has_code = bool(code_tokens_by_line.get(token.start[0]))
            if token.type == COMMENT:
                comments.append((token.start[0], token.string))
                if (
                    logical_line_code_line is None
                    and not line_has_code
                    and len(indent_stack) > 1
                    and _indent_column(prefix=token.line[: token.start[1]]) >= indent_stack[1]
                ):
                    indented_suite_comment_lines.add(token.start[0])
            if logical_line_code_line is not None and not line_has_code:
                continued_code_lines[token.start[0]] = logical_line_code_line
            if token.type == NEWLINE:
                logical_line_code_line = None
            continue
        if token.type == NAME and token.string == "case":
            case_positions.append(token.start)
        elif token.type == OP and token.string == "@":
            at_positions.append(token.start)
        if token.type in _LAYOUT_TOKEN_TYPES:
            continue
        for code_line in range(token.start[0], token.end[0] + 1):
            code_tokens_by_line[code_line].append(token)
        logical_line_code_line = token.end[0]
    return _TokenScan(
        code_tokens_by_line=dict(code_tokens_by_line),
        continued_code_lines=continued_code_lines,
        case_positions=case_positions,
        at_positions=at_positions,
        comments=comments,
        indented_suite_comment_lines=frozenset(indented_suite_comment_lines),
    )


def _decorator_at_line(decorator: expr, scan: _TokenScan) -> int:
    at_index = bisect_left(a=scan.at_positions, x=(decorator.lineno, decorator.col_offset))
    if at_index == 0:
        raise ValueError(f"missing '@' token before decorator at {decorator.lineno}:{decorator.col_offset}")
    return scan.at_positions[at_index - 1][0]


def _decorator_index(
    node: FunctionDef | AsyncFunctionDef | ClassDef,
    effective_line: int,
    scan: _TokenScan,
) -> int:
    decorator_lines = [_decorator_at_line(decorator=decorator, scan=scan) for decorator in node.decorator_list]
    index = bisect_right(a=decorator_lines, x=effective_line) - 1
    if index < 0:
        raise ValueError(f"line {effective_line} precedes all decorators of {node.name}")
    return index


def _node_bounds(node: _FingerprintNode, scan: _TokenScan, include_decorators: bool = True) -> tuple[int, int, int]:
    """Return the inclusive line span and start column of ``node``.

    When ``include_decorators`` is true, decorators belong to the decorated
    function or class header, beginning at the ``@`` token before the first
    decorator expression so multiline parenthesized decorators stay bound to
    the header. ``match_case`` has no ``lineno``, and a multiline pattern
    starts after its ``case`` keyword, so its bounds begin at the last ``case``
    token before the pattern.

    Args:
        node: Candidate enclosing node.
        scan: Token scan containing sorted ``case`` and ``@`` positions.
        include_decorators: Whether decorated functions and classes include
            their decorator lines in the returned span.

    Returns:
        First line, last line, and start column of ``node``.

    Raises:
        ValueError: If an expected preceding ``case`` or ``@`` token is absent
            from ``scan``.
    """
    if isinstance(node, match_case):
        case_index = bisect_left(a=scan.case_positions, x=(node.pattern.lineno, node.pattern.col_offset))
        if case_index == 0:
            raise ValueError(
                f"missing 'case' token before match pattern at {node.pattern.lineno}:{node.pattern.col_offset}"
            )
        start_line, col_offset = scan.case_positions[case_index - 1]
        return start_line, max(_last_line(statement) for statement in node.body), col_offset
    if include_decorators and isinstance(node, (FunctionDef, AsyncFunctionDef, ClassDef)) and node.decorator_list:
        start_line = _decorator_at_line(decorator=node.decorator_list[0], scan=scan)
        return start_line, _last_line(node), node.col_offset
    return node.lineno, _last_line(node), node.col_offset


def _is_compound(node: _FingerprintNode) -> bool:
    return any(field in node._fields for field in _SUITE_FIELDS)


def _header_node(node: _FingerprintNode) -> _FingerprintNode:
    """Copy ``node`` without its suite bodies, so body edits cannot change its header.

    ``except`` and ``case`` clause headers are kept, so widening a handler or
    changing a case pattern still invalidates the enclosing header.
    """
    header = copy(node)
    for field in _SUITE_FIELDS:
        if field not in header._fields:
            continue
        children = getattr(node, field)
        setattr(header, field, [_header_node(child) for child in children] if field in _CLAUSE_HEADER_FIELDS else [])
    return header


def _first_child_line(node: _FingerprintNode, scan: _TokenScan) -> int:
    child_starts = [
        _node_bounds(node=child, scan=scan, include_decorators=True)[0]
        for field in _SUITE_FIELDS
        if field in node._fields
        for child in getattr(node, field)
    ]
    return min(child_starts)


def _fingerprint_source(tree: Module, line_number: int, rule: str, scan: _TokenScan) -> str:
    effective_line = (
        line_number
        if rule == "pylint-disable" or scan.code_tokens_by_line.get(line_number)
        else scan.continued_code_lines.get(line_number, line_number)
    )
    is_standalone_pylint = rule == "pylint-disable" and not scan.code_tokens_by_line.get(line_number)
    include_decorators = not is_standalone_pylint
    candidates: list[tuple[int, int, _FingerprintNode]] = []
    star_handlers: set[ExceptHandler] = set()
    for node in walk(tree):
        if isinstance(node, TryStar):
            star_handlers.update(node.handlers)
        if not isinstance(node, (stmt, ExceptHandler, match_case)):
            continue
        if is_standalone_pylint and not _is_compound(node):
            continue
        start_line, end_line, col_offset = _node_bounds(
            node=node,
            scan=scan,
            include_decorators=include_decorators,
        )
        if start_line <= effective_line <= end_line:
            candidates.append((end_line - start_line, -col_offset, node))
    if not candidates:
        if not scan.code_tokens_by_line or effective_line < min(scan.code_tokens_by_line):
            return "file-comment"
        if rule != "pylint-disable" and effective_line in scan.indented_suite_comment_lines:
            return "compound-comment"
        return "comment"
    node = min(candidates, key=lambda candidate: candidate[:2])[2]
    prefix = "except*:" if isinstance(node, ExceptHandler) and node in star_handlers else ""
    if rule == "pylint-disable":
        if isinstance(node, (FunctionDef, AsyncFunctionDef, ClassDef)) and effective_line < node.lineno:
            decorator_index = _decorator_index(node=node, effective_line=effective_line, scan=scan)
            return f"decorator[{decorator_index}]:{dump(node=node, annotate_fields=True, include_attributes=False)}"
        return f"{prefix}{dump(node=node, annotate_fields=True, include_attributes=False)}"
    if not _is_compound(node):
        return f"{prefix}{dump(node=node, annotate_fields=True, include_attributes=False)}"
    # A standalone comment-only line (outside logical-line continuations and
    # parenthesized headers) is never part of a header, whether between
    # decorators or in a suite.
    if not scan.code_tokens_by_line.get(effective_line):
        return "compound-comment"
    header_dump = f"{prefix}{dump(node=_header_node(node=node), annotate_fields=True, include_attributes=False)}"
    if isinstance(node, (FunctionDef, AsyncFunctionDef, ClassDef)) and effective_line < node.lineno:
        decorator_index = _decorator_index(node=node, effective_line=effective_line, scan=scan)
        header_dump = f"decorator[{decorator_index}]:{header_dump}"
    if effective_line < _first_child_line(node=node, scan=scan):
        return header_dump
    line_tokens = tuple((token.type, token.string) for token in scan.code_tokens_by_line[effective_line])
    if line_tokens in _CLAUSE_LINE_TOKENS:
        return f"{line_tokens[0][1]}:{header_dump}"
    return f"{prefix}{dump(node=node, annotate_fields=True, include_attributes=False)}"


def _compute_source_fingerprint(tree: Module, line_number: int, directive: str, rule: str, scan: _TokenScan) -> str:
    normalized = _normalized_directive(comment=directive)
    fingerprint_source = _fingerprint_source(tree=tree, line_number=line_number, rule=rule, scan=scan)
    digest = sha256(f"{rule}\0{normalized}\0{fingerprint_source}".encode()).hexdigest()
    return f"sha256:{digest}"


def compute_source_fingerprint(source: str, line_number: int, directive: str) -> str:
    """Return the stable fingerprint used by ``exceptions.toml``.

    The SHA-256 input is the directive rule, the normalized directive comment,
    and the fingerprint source of the smallest enclosing node. For ``noqa`` and
    ``type-ignore`` (not ``pylint-disable``), a continuation comment-only line
    (backslash-continued or inside open brackets) resolves to the preceding
    code line of its logical line before the per-construct rules below apply:

    - simple statements and single-line suites (``if cond: stmt  # noqa``)
      contribute the complete attribute-free AST of the smallest enclosing
      statement (rightmost inline statement on semicolon-separated or
      single-line-suite lines);
    - ``noqa`` and ``type-ignore`` on a multi-line compound header (including
      decorators, parenthesized multiline headers/decorators, and nested
      ``except``/``except*``/``case`` headers, with ``except*`` distinguished
      from ``except``) contribute only the header, with decorator lines before
      ``def``/``async def``/``class`` carrying a per-decorator indexed
      ``decorator[<index>]:`` prefix so directives cannot silently relocate
      between stacked decorators or between a decorator and
      ``def``/``async def``/``class``; ``else:``/``finally:`` lines contribute
      that clause plus the enclosing header; any other code line at or after
      the first child falls back to the complete enclosing node AST;
    - ``pylint-disable`` contributes the complete AST of the smallest enclosing
      statement or ``except``/``except*``/``case`` clause (with ``except*``
      distinguished from ``except``), with inline decorator lines carrying a
      per-decorator indexed ``decorator[<index>]:`` prefix (so directives
      cannot relocate between stacked decorators or between a decorator and
      ``def``/``async def``/``class``) and standalone comment-only lines before
      ``def``/``class`` resolving to their enclosing block (statement, class,
      or module) scope rather than the decorated function or class;
      comment-only lines inside parenthesized simple statements, inside
      multiline/backslash-continued decorators, or after backslash-continued
      statements are not remapped via logical-line continuations, skip
      non-compound statements, and resolve to their enclosing compound block or
      module scope rather than colliding with inline statement or decorator
      directives;
    - standalone comment-only lines outside any logical-line continuation use
      distinct sentinels — ``"file-comment"`` before the first code token in
      the file, ``"comment"`` for post-code module-level comments outside any
      node (including dedented comments after a compound suite), and
      ``"compound-comment"`` for ``noqa``/``type-ignore`` comment-only lines
      whose smallest enclosing node is compound or an
      ``except``/``except*``/``case`` clause (not inside a multiline simple
      statement or parenthesized header/decorator) as well as indented trailing
      standalone comments inside a lexical compound suite even after the
      suite's last AST statement.

    Args:
        source: Complete Python source containing the directive.
        line_number: One-based directive comment line.
        directive: Complete directive comment text.

    Returns:
        A ``sha256:<hex>`` fingerprint.

    Raises:
        ExceptionManifestError: If the comment contains zero or multiple
            supported suppression directives.
        SyntaxError: If ``source`` is invalid Python.
    """
    normalized = _normalized_directive(comment=directive)
    return _compute_source_fingerprint(
        tree=parse(source=source),
        line_number=line_number,
        directive=normalized,
        rule=_rule_for_directive(directive=normalized),
        scan=_token_scan(source=source),
    )


def _directives(source: str) -> list[_Directive]:
    tree = parse(source=source)
    scan = _token_scan(source=source)
    directives: list[_Directive] = []
    for line_number, comment in scan.comments:
        normalized = _normalized_directive(comment=comment)
        matching_rules = [rule for rule, pattern in _DIRECTIVE_PATTERNS.items() if pattern.search(string=normalized)]
        if len(matching_rules) > 1:
            raise _InvalidDirectiveError(line_number=line_number, directive=normalized)
        if not matching_rules:
            continue
        rule = matching_rules[0]
        directives.append(
            _Directive(
                rule=rule,
                text=normalized,
                line_number=line_number,
                fingerprint=_compute_source_fingerprint(
                    tree=tree,
                    line_number=line_number,
                    directive=normalized,
                    rule=rule,
                    scan=scan,
                ),
            )
        )
    return directives


def _required_string(record: dict[str, Any], field: str, index: int) -> str:
    value = record.get(field)
    if not isinstance(value, str) or value.strip().lower() in _PLACEHOLDER_VALUES:
        raise ExceptionManifestError(f"exceptions[{index}].{field} must be a non-placeholder string")
    return value.strip()


def _validate_path(path: str, index: int) -> str:
    normalized = PurePosixPath(path).as_posix()
    if path != normalized or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
        raise ExceptionManifestError(f"exceptions[{index}].path must be a normalized repository-relative path")
    if any(character in path for character in "*?[]"):
        raise ExceptionManifestError(f"exceptions[{index}].path cannot contain wildcards")
    return path


def _validate_approval_url(url: str, index: int) -> str:
    parsed = urlparse(url=url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ExceptionManifestError(f"exceptions[{index}].approval_url must be an http(s) review URL")
    return url


def load_exceptions(source: str) -> tuple[DirectiveException, ...]:
    """Parse and strictly validate a linter-directive exception manifest.

    Args:
        source: TOML manifest source.

    Returns:
        Exact exception records.

    Raises:
        ExceptionManifestError: If the manifest is malformed or too broad.
    """
    try:
        data = loads(source)
    except TOMLDecodeError as error:
        raise ExceptionManifestError(f"invalid TOML: {error}") from error
    if set(data) != {"exceptions"} or not isinstance(data["exceptions"], list):
        raise ExceptionManifestError("manifest must contain only an 'exceptions' array")

    expected_fields = {"rule", "path", "directive", "source_fingerprint", "reason", "approval_url"}
    exceptions: list[DirectiveException] = []
    for index, raw_record in enumerate(data["exceptions"]):
        if not isinstance(raw_record, dict) or set(raw_record) != expected_fields:
            raise ExceptionManifestError(
                f"exceptions[{index}] must contain exactly: {', '.join(sorted(expected_fields))}"
            )
        rule = _required_string(record=raw_record, field="rule", index=index)
        if rule not in _DIRECTIVE_PATTERNS:
            raise ExceptionManifestError(
                f"exceptions[{index}].rule must be one of: {', '.join(sorted(_DIRECTIVE_PATTERNS))}"
            )
        directive = _required_string(record=raw_record, field="directive", index=index)
        if _rule_for_directive(directive=directive) != rule:
            raise ExceptionManifestError(f"exceptions[{index}].directive does not match its rule")
        fingerprint = _required_string(record=raw_record, field="source_fingerprint", index=index)
        if fullmatch(pattern=r"sha256:[0-9a-f]{64}", string=fingerprint) is None:
            raise ExceptionManifestError(f"exceptions[{index}].source_fingerprint must be a sha256 fingerprint")
        exceptions.append(
            DirectiveException(
                rule=rule,
                path=_validate_path(
                    path=_required_string(record=raw_record, field="path", index=index),
                    index=index,
                ),
                directive=_normalized_directive(comment=directive),
                source_fingerprint=fingerprint,
                reason=_required_string(record=raw_record, field="reason", index=index),
                approval_url=_validate_approval_url(
                    url=_required_string(record=raw_record, field="approval_url", index=index),
                    index=index,
                ),
            )
        )
    identities = [(record.rule, record.path, record.directive, record.source_fingerprint) for record in exceptions]
    if len(set(identities)) != len(identities):
        raise ExceptionManifestError("duplicate exception records are not allowed")
    return tuple(exceptions)


def _new_directive_identities(
    file_path: Path,
    indexed_source: str,
    head_source: str | None,
) -> list[tuple[str, str, str, str]]:
    indexed_directives = _directives(source=indexed_source)
    head_counts = Counter(directive.identity for directive in _directives(source=head_source or ""))
    identities: list[tuple[str, str, str, str]] = []
    for directive in indexed_directives:
        if head_counts[directive.identity]:
            head_counts[directive.identity] -= 1
        else:
            identities.append((directive.rule, file_path.as_posix(), directive.text, directive.fingerprint))
    return sorted(identities)


def check_manifest_update(
    indexed_source: str,
    head_source: str | None,
    file_path: Path = EXCEPTIONS_PATH,
    staged_sources: Mapping[Path, tuple[str, str | None]] | None = None,
    renamed_away_paths: frozenset[Path] = frozenset(),
) -> list[PolicyViolation]:
    """Validate staged exception records and protect existing approval metadata.

    Args:
        indexed_source: Manifest source from the Git index.
        head_source: Manifest source from ``HEAD``, if it exists.
        file_path: Path used in policy violations.
        staged_sources: Staged Python source and its path-specific ``HEAD``
            baseline. Every new record must match a new directive occurrence.
        renamed_away_paths: Head paths renamed in this commit. Retained
            records for these paths must be removed alongside the rename.

    Returns:
        Malformed metadata, modified approval, or orphan-record violations.
    """
    try:
        indexed = load_exceptions(source=indexed_source)
        head = load_exceptions(source=head_source) if head_source is not None else ()
    except ExceptionManifestError as error:
        return [
            PolicyViolation(
                file_path=file_path,
                line_number=None,
                message=f"linter-directives: fix malformed exception manifest: {error}",
            )
        ]

    indexed_by_identity = {
        (record.rule, record.path, record.directive, record.source_fingerprint): record for record in indexed
    }
    head_identities = {(record.rule, record.path, record.directive, record.source_fingerprint) for record in head}
    for old_record in head:
        identity = (old_record.rule, old_record.path, old_record.directive, old_record.source_fingerprint)
        if new_record := indexed_by_identity.get(identity):
            if (new_record.reason, new_record.approval_url) != (old_record.reason, old_record.approval_url):
                return [
                    PolicyViolation(
                        file_path=file_path,
                        line_number=None,
                        message=(
                            "linter-directives: do not modify existing reason/approval_url fields; "
                            "add a separately reviewed exception record"
                        ),
                    )
                ]

    staged_directives: Counter[tuple[str, str, str, str]] = Counter()
    for source_path, (source, source_at_head) in (staged_sources or {}).items():
        try:
            staged_directives.update(
                _new_directive_identities(
                    file_path=source_path,
                    indexed_source=source,
                    head_source=source_at_head,
                )
            )
        except SyntaxError, _InvalidDirectiveError:
            continue

    violations: list[PolicyViolation] = []
    new_record_identities = sorted(indexed_by_identity.keys() - head_identities)
    for identity in new_record_identities:
        record = indexed_by_identity[identity]
        if staged_directives[identity]:
            staged_directives[identity] -= 1
            continue
        violations.append(
            PolicyViolation(
                file_path=file_path,
                line_number=None,
                message=(
                    "linter-directives: each new exception record must match one newly staged suppression "
                    f"directive occurrence in the same index snapshot: {record.path} {record.directive!r}"
                ),
            )
        )
    for identity, occurrences in sorted(staged_directives.items()):
        if not occurrences:
            continue
        path = identity[1]
        directive = identity[2]
        if identity in indexed_by_identity:
            guidance = (
                "additional identical suppression occurrences cannot be authorized because duplicate exception "
                "records are forbidden; remove the additional suppression"
            )
        else:
            guidance = "add one new exact exception record for this newly staged suppression"
        for _occurrence in range(occurrences):
            violations.append(
                PolicyViolation(
                    file_path=file_path,
                    line_number=None,
                    message=f"linter-directives: {guidance}: {path} {directive!r}",
                )
            )
    for retained_path in sorted({Path(record.path) for record in indexed} & renamed_away_paths):
        violations.append(
            PolicyViolation(
                file_path=file_path,
                line_number=None,
                message=(
                    "linter-directives: this path was renamed; remove the obsolete exception record "
                    f"for {retained_path}"
                ),
            )
        )
    return violations


def check_linter_directives(
    file_path: Path,
    indexed_source: str,
    head_source: str | None,
    exceptions: Collection[DirectiveException],
) -> list[PolicyViolation]:
    """Reject suppression directives newly introduced or changed from ``HEAD``.

    Args:
        file_path: Repository-relative Python source path.
        indexed_source: Current source from the Git index.
        head_source: Previous source from ``HEAD``, if any.
        exceptions: Exact reviewed exception records.

    Returns:
        Invalid or unapproved directive occurrences in source order.
    """
    try:
        indexed_directives = _directives(source=indexed_source)
        head_directives = _directives(source=head_source or "")
    except _InvalidDirectiveError as error:
        return [
            PolicyViolation(
                file_path=file_path,
                line_number=error.line_number,
                message=f"linter-directives: {error}",
            )
        ]
    head_counts = Counter(directive.identity for directive in head_directives)
    allowed = Counter((record.rule, record.path, record.directive, record.source_fingerprint) for record in exceptions)
    violations: list[PolicyViolation] = []
    for directive in indexed_directives:
        if head_counts[directive.identity]:
            head_counts[directive.identity] -= 1
            continue
        exception_identity = (directive.rule, file_path.as_posix(), directive.text, directive.fingerprint)
        if allowed[exception_identity]:
            allowed[exception_identity] -= 1
            continue
        violations.append(
            PolicyViolation(
                file_path=file_path,
                line_number=directive.line_number,
                message=(
                    f"linter-directives/{directive.rule}: remove {directive.text!r} or add an exact, "
                    "reviewed exceptions.toml record"
                ),
            )
        )
    return violations
