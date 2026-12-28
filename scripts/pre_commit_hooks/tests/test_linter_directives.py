"""Unit tests for linter-directive exception policy checks."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

from pytest import mark, raises

from scripts.pre_commit_hooks.check_linter_directives import (
    ExceptionManifestError,
    check_linter_directives,
    check_manifest_update,
    compute_source_fingerprint,
    load_exceptions,
)


def test_only_token_comments_are_directives() -> None:
    """Suppression-looking text in strings and docstrings is ignored."""
    source = '''
"""Documentation mentioning # noqa: D100."""
value = "# type: ignore"
# noqa: E501
# type: ignore
# pylint: disable=E501
'''

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=source,
        head_source="",
        exceptions=(),
    )

    assert [(violation.line_number, violation.message) for violation in violations] == [
        (4, "linter-directives/noqa: remove '# noqa: E501' or add an exact, reviewed exceptions.toml record"),
        (5, "linter-directives/type-ignore: remove '# type: ignore' or add an exact, reviewed exceptions.toml record"),
        (
            6,
            "linter-directives/pylint-disable: remove '# pylint: disable=E501' or add an exact, reviewed exceptions.toml record",
        ),
    ], "only real source comments should be treated as suppression directives"


def test_changed_statement_with_same_directive_is_new_and_requires_review() -> None:
    """Changing the statement under an unchanged directive changes its fingerprint."""
    head_source = "value = 1  # noqa: E123\n"
    indexed_source = "value = 2  # noqa: E123\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "a directive attached to changed source must be reviewed again"
    assert violations[0].line_number == 1, "the changed directive should report its source line"
    assert "noqa" in violations[0].message, "the violation should identify the changed directive rule"


def test_changed_sibling_statement_with_same_directive_is_new_and_requires_review() -> None:
    """Changing a same-line sibling under an unchanged directive changes its fingerprint."""
    head_source = "first = 1; second = 2  # noqa: E501\n"
    indexed_source = "first = 1; second = 3  # noqa: E501\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "a directive attached to a changed sibling must be reviewed again"
    assert violations[0].line_number == 1, "the changed directive should report its source line"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the changed directive"


def test_changed_call_in_same_line_sibling_with_directive_requires_review() -> None:
    """Changing a sibling call under an unchanged directive changes its fingerprint."""
    head = "first = 1; second = dangerous()  # noqa: E501\n"
    changed = "first = 1; second = safe()  # noqa: E501\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=changed,
        head_source=head,
        exceptions=(),
    )

    assert [(violation.line_number, violation.message) for violation in violations] == [
        (1, "linter-directives/noqa: remove '# noqa: E501' or add an exact, reviewed exceptions.toml record")
    ], "changing a same-line sibling call must require renewed review of its directive"


def test_unchanged_directive_remains_stable_when_source_line_shifts() -> None:
    """Moving an unchanged directive to another line does not change its fingerprint."""
    head_source = "value = 1  # noqa: E501\n"
    indexed_source = "prefix = 0\n" + head_source

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "line shifts must not require a new exception for unchanged source"


def test_edited_directive_is_new_even_when_its_statement_is_unchanged() -> None:
    """Editing the directive text creates a new occurrence."""
    head_source = "value = 1  # noqa: E123\n"
    indexed_source = "value = 1  # noqa: E124\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "an edited directive must not inherit the old approval"
    assert "# noqa: E124" in violations[0].message, "the edited directive should appear in the violation"


def test_legacy_duplicate_directives_are_consumed_by_occurrence_count() -> None:
    """Only occurrences beyond the number present in HEAD are considered new."""
    head_source = "value = 1  # noqa: E123\nvalue = 1  # noqa: E123\n"
    indexed_source = head_source + "value = 1  # noqa: E123\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert [(violation.line_number, violation.message) for violation in violations] == [
        (3, "linter-directives/noqa: remove '# noqa: E123' or add an exact, reviewed exceptions.toml record")
    ], "duplicate legacy occurrences should ratchet one occurrence at a time"


def test_exception_requires_exact_path_normalized_directive_and_fingerprint() -> None:
    """An exception permits exactly the reviewed source occurrence."""
    file_path = Path("utilities/example.py")
    source = "value = 1  #    noqa: E123\n"
    fingerprint = compute_source_fingerprint(
        source=source,
        line_number=1,
        directive="#    noqa: E123",
    )
    manifest = f'''[[exceptions]]
rule = "noqa"
path = "{file_path.as_posix()}"
directive = "# noqa: E123"
source_fingerprint = "{fingerprint}"
reason = "legacy generated code"
approval_url = "https://github.com/example/review/1"
'''

    exceptions = load_exceptions(source=manifest)
    violations = check_linter_directives(
        file_path=file_path,
        indexed_source=source,
        head_source="",
        exceptions=exceptions,
    )

    assert violations == [], "normalized directive text and its exact fingerprint should authorize the occurrence"
    assert exceptions[0].directive == "# noqa: E123", "manifest directives should be normalized"


def test_wrong_exception_path_or_fingerprint_does_not_authorize_a_directive() -> None:
    """An otherwise valid exception cannot be reused for another source occurrence."""
    source = "value = 1  # noqa: E123\n"
    fingerprint = compute_source_fingerprint(source=source, line_number=1, directive="# noqa: E123")
    exceptions = load_exceptions(
        source=f'''[[exceptions]]
rule = "noqa"
path = "utilities/other.py"
directive = "# noqa: E123"
source_fingerprint = "{fingerprint}"
reason = "reviewed"
approval_url = "https://github.com/example/review/2"
'''
    )

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=source,
        head_source="",
        exceptions=exceptions,
    )

    assert len(violations) == 1, "an exception for another path must not authorize this directive"


@mark.parametrize(
    argnames="manifest_source, expected_fragment",
    argvalues=[
        (
            '[[exceptions]]\nrule = "noqa"\npath = "utilities/example.py"\ndirective = "# noqa"\nsource_fingerprint = "sha256:'
            + "0" * 64
            + '"\nreason = ""\napproval_url = "https://github.com/example/review/1"\n',
            "reason",
        ),
        (
            '[[exceptions]]\nrule = "noqa"\npath = "utilities/example.py"\ndirective = "# noqa"\nsource_fingerprint = "sha256:'
            + "0" * 64
            + '"\nreason = "reviewed"\napproval_url = "TBD"\n',
            "approval_url",
        ),
        (
            '[[exceptions]]\nrule = "noqa"\npath = "utilities/example.py"\ndirective = "# noqa"\nsource_fingerprint = "sha256:'
            + "0" * 64
            + '"\nreason = "reviewed"\napproval_url = ""\n',
            "approval_url",
        ),
        (
            '[[exceptions]]\nrule = "noqa"\npath = "utilities/*.py"\ndirective = "# noqa"\nsource_fingerprint = "sha256:'
            + "0" * 64
            + '"\nreason = "reviewed"\napproval_url = "https://github.com/example/review/1"\n',
            "wildcards",
        ),
        (
            "[[exceptions]\n",
            "invalid TOML",
        ),
    ],
)
def test_load_exceptions_rejects_blank_wildcard_and_malformed_records(
    manifest_source: str, expected_fragment: str
) -> None:
    """Exception metadata must be complete, narrow, and valid TOML."""
    with raises(expected_exception=ExceptionManifestError, match=expected_fragment):
        load_exceptions(source=manifest_source)


def test_load_exceptions_rejects_duplicate_records() -> None:
    """Duplicate approval records are ambiguous and invalid."""
    record = """rule = "noqa"
path = "utilities/example.py"
directive = "# noqa"
source_fingerprint = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
reason = "reviewed"
approval_url = "https://github.com/example/review/1"
"""
    source = f"[[exceptions]]\n{record}\n[[exceptions]]\n{record}"

    with raises(expected_exception=ExceptionManifestError, match="duplicate"):
        load_exceptions(source=source)


def test_manifest_update_preserves_existing_reason_and_approval() -> None:
    """Changing approval metadata for an existing identity is forbidden."""
    head_source = """[[exceptions]]
rule = "noqa"
path = "utilities/example.py"
directive = "# noqa"
source_fingerprint = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
reason = "original reason"
approval_url = "https://github.com/example/review/1"
"""
    indexed_source = head_source.replace("original reason", "changed reason")

    violations = check_manifest_update(
        indexed_source=indexed_source,
        head_source=head_source,
        file_path=Path("scripts/pre_commit_hooks/exceptions.toml"),
    )

    assert len(violations) == 1, "existing approval metadata must not be edited in place"
    assert "reason/approval_url" in violations[0].message, "the violation should explain which fields are protected"


def test_manifest_update_allows_new_record_with_new_staged_directive() -> None:
    """A new manifest record may accompany its matching staged directive."""
    source = "value = 1  # noqa\n"
    fingerprint = compute_source_fingerprint(source=source, line_number=1, directive="# noqa")
    indexed_source = f'''[[exceptions]]
rule = "noqa"
path = "utilities/example.py"
directive = "# noqa"
source_fingerprint = "{fingerprint}"
reason = "new review"
approval_url = "https://github.com/example/review/3"
'''

    assert (
        check_manifest_update(
            indexed_source=indexed_source,
            head_source=None,
            staged_sources={Path("utilities/example.py"): (source, None)},
        )
        == []
    ), "a newly staged manifest record should match its newly staged directive"


def test_manifest_update_rejects_duplicate_directive_occurrences() -> None:
    """One manifest identity cannot authorize duplicate directive occurrences."""
    source = "value = 1  # noqa\n" * 2
    fingerprint = compute_source_fingerprint(source=source, line_number=1, directive="# noqa")
    indexed_source = f'''[[exceptions]]
rule = "noqa"
path = "utilities/example.py"
directive = "# noqa"
source_fingerprint = "{fingerprint}"
reason = "new review"
approval_url = "https://github.com/example/review/4"
'''

    violations = check_manifest_update(
        indexed_source=indexed_source,
        head_source="exceptions = []\n",
        staged_sources={Path("utilities/example.py"): (source, None)},
    )

    assert len(violations) == 1, "the duplicate staged occurrence must remain unauthorized"
    assert "additional identical suppression occurrences cannot be authorized" in violations[0].message, (
        "the violation should explain that duplicate manifest identities are forbidden"
    )


def test_one_approved_exception_covers_only_one_duplicate_occurrence() -> None:
    """One record authorizes one new occurrence after the HEAD baseline is consumed."""
    head_source = "value = 1  # noqa: E123\n"
    indexed_source = head_source * 3
    directive = "# noqa: E123"
    fingerprint = compute_source_fingerprint(source=head_source, line_number=1, directive=directive)
    exceptions = load_exceptions(
        source=f'''[[exceptions]]
rule = "noqa"
path = "utilities/example.py"
directive = "{directive}"
source_fingerprint = "{fingerprint}"
reason = "reviewed"
approval_url = "https://github.com/example/review/5"
'''
    )

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=exceptions,
    )

    assert [(violation.line_number, violation.message) for violation in violations] == [
        (3, "linter-directives/noqa: remove '# noqa: E123' or add an exact, reviewed exceptions.toml record")
    ], "the HEAD baseline and one record must not authorize two newly added duplicates"


def test_existing_exception_does_not_authorize_new_identical_suppression_after_old_one() -> None:
    """An existing exception and one old occurrence cannot authorize a newly added duplicate."""
    file_path = Path("utilities/example.py")
    head_source = "value = 1  # noqa: E123\n"
    indexed_source = head_source * 2
    directive = "# noqa: E123"
    fingerprint = compute_source_fingerprint(source=head_source, line_number=1, directive=directive)
    manifest = f'''[[exceptions]]
rule = "noqa"
path = "{file_path.as_posix()}"
directive = "{directive}"
source_fingerprint = "{fingerprint}"
reason = "reviewed"
approval_url = "https://github.com/example/review/10"
'''

    violations = check_manifest_update(
        indexed_source=manifest,
        head_source=manifest,
        staged_sources={file_path: (indexed_source, head_source)},
    )

    assert len(violations) == 1, "a newly duplicated suppression cannot reuse an existing exception"
    assert "additional identical suppression occurrences cannot be authorized" in violations[0].message, (
        "the manifest violation must explain why another identical record cannot authorize the duplicate"
    )


def test_manifest_update_allows_removing_an_old_record() -> None:
    """Removing obsolete approval metadata is allowed without an immutable archive."""
    head_source = """[[exceptions]]
rule = "noqa"
path = "utilities/example.py"
directive = "# noqa: E123"
source_fingerprint = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
reason = "obsolete"
approval_url = "https://github.com/example/review/6"
"""

    assert check_manifest_update(indexed_source="exceptions = []\n", head_source=head_source) == [], (
        "removed exception records should be permitted when no existing identity is modified"
    )


def test_existing_exception_does_not_authorize_a_copied_identical_suppression() -> None:
    """An approved directive remains bound to its original repository path."""
    original_source = "value = 1  # noqa: E123\n"
    fingerprint = compute_source_fingerprint(source=original_source, line_number=1, directive="# noqa: E123")
    exceptions = load_exceptions(
        source=f'''[[exceptions]]
rule = "noqa"
path = "utilities/original.py"
directive = "# noqa: E123"
source_fingerprint = "{fingerprint}"
reason = "reviewed"
approval_url = "https://github.com/example/review/9"
'''
    )

    violations = check_linter_directives(
        file_path=Path("utilities/copied.py"),
        indexed_source=original_source,
        head_source="",
        exceptions=exceptions,
    )

    assert len(violations) == 1, "a copied suppression must require its own exception record"
    assert violations[0].line_number == 1, "the copied directive must identify its own source line"


def test_manifest_update_skips_staged_source_that_fails_to_parse() -> None:
    """A staged file with malformed Python is skipped instead of crashing the check."""
    violations = check_manifest_update(
        indexed_source="exceptions = []\n",
        head_source=None,
        staged_sources={Path("utilities/broken.py"): ("def broken(:\n", None)},
    )

    assert violations == [], "malformed staged source must be skipped without raising"


def test_manifest_update_rejects_retained_record_for_renamed_away_path() -> None:
    """A rename must not leave the approved record for the old path behind."""
    indexed_source = dedent(
        """
        [[exceptions]]
        rule = "noqa"
        path = "utilities/old_name.py"
        directive = "# noqa: E123"
        source_fingerprint = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        reason = "approved exception"
        approval_url = "https://example.com/approval"
        """
    )
    head_source = indexed_source

    violations = check_manifest_update(
        indexed_source=indexed_source,
        head_source=head_source,
        staged_sources={Path("utilities/new_name.py"): ("print('x')\n", None)},
        renamed_away_paths=frozenset({Path("utilities/old_name.py")}),
    )

    assert [violation.message for violation in violations] == [
        "linter-directives: this path was renamed; remove the obsolete exception record for utilities/old_name.py"
    ], "retaining the old-path record across a rename must fail policy"


def test_manifest_update_allows_obsolete_record_for_ordinary_deletion() -> None:
    """Records for paths deleted outright remain ordinary cleanup territory."""
    indexed_source = dedent(
        """
        [[exceptions]]
        rule = "noqa"
        path = "utilities/gone.py"
        directive = "# noqa: E123"
        source_fingerprint = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        reason = "approved exception"
        approval_url = "https://example.com/approval"
        """
    )
    head_source = indexed_source

    violations = check_manifest_update(
        indexed_source=indexed_source,
        head_source=head_source,
        staged_sources={},
        renamed_away_paths=frozenset(),
    )

    assert violations == [], "a record for a deleted path must not be flagged as a rename leftover"


DECORATED_MULTILINE_FUNCTION_SOURCE = dedent(
    """\
    from functools import lru_cache

    @lru_cache(maxsize=16)
    def get_oc_image_info(
        image: str,
        arch: str,
    ) -> dict:  # type: ignore[return]
        return {}
    """
)


def test_function_body_edit_preserves_decorated_multiline_header_directive() -> None:
    """A body-only edit keeps a decorated multiline function signature directive approved."""
    indexed_source = DECORATED_MULTILINE_FUNCTION_SOURCE.replace(
        "    return {}", '    return {"id": "sha256:0123456789"}'
    )

    violations = check_linter_directives(
        file_path=Path("utilities/virt.py"),
        indexed_source=indexed_source,
        head_source=DECORATED_MULTILINE_FUNCTION_SOURCE,
        exceptions=(),
    )

    assert violations == [], "editing only a function body must not invalidate its signature directive"


@mark.parametrize(
    argnames="original, replacement",
    argvalues=[
        ("    arch: str,\n", "    arch: str,\n    tag: str,\n"),
        ("-> dict:  # type: ignore[return]", "-> list:  # type: ignore[return]"),
        ("@lru_cache(maxsize=16)", "@lru_cache(maxsize=32)"),
    ],
    ids=["signature", "return-annotation", "decorator"],
)
def test_function_header_edit_invalidates_decorated_multiline_directive(original: str, replacement: str) -> None:
    """Signature, return annotation, and decorator edits all require renewed review."""
    indexed_source = DECORATED_MULTILINE_FUNCTION_SOURCE.replace(original, replacement)

    violations = check_linter_directives(
        file_path=Path("utilities/virt.py"),
        indexed_source=indexed_source,
        head_source=DECORATED_MULTILINE_FUNCTION_SOURCE,
        exceptions=(),
    )

    assert len(violations) == 1, "a function header edit must invalidate the signature directive"
    assert "type-ignore" in violations[0].message, "the violation should identify the type-ignore directive"


COMPOUND_HEADER_CASES = [
    (
        "class Container:  # noqa: E501\n    value = 1\n",
        "class Container:  # noqa: E501\n    value = 2\n",
        "class Holder:  # noqa: E501\n    value = 1\n",
    ),
    (
        "if ready:  # noqa: E501\n    start()\n",
        "if ready:  # noqa: E501\n    start(now=True)\n",
        "if paused:  # noqa: E501\n    start()\n",
    ),
    (
        "if ready:\n    start()\nelif pending:  # noqa: E501\n    wait()\n",
        "if ready:\n    start()\nelif pending:  # noqa: E501\n    wait(timeout=1)\n",
        "if ready:\n    start()\nelif blocked:  # noqa: E501\n    wait()\n",
    ),
    (
        "for item in items:  # noqa: E501\n    consume(item)\n",
        "for item in items:  # noqa: E501\n    consume(item, strict=True)\n",
        "for item in entries:  # noqa: E501\n    consume(item)\n",
    ),
    (
        "while pending:  # noqa: E501\n    drain()\n",
        "while pending:  # noqa: E501\n    drain(timeout=1)\n",
        "while active:  # noqa: E501\n    drain()\n",
    ),
    (
        "with open(path) as handle:  # noqa: E501\n    read(handle)\n",
        "with open(path) as handle:  # noqa: E501\n    read(handle, size=1)\n",
        "with open(other_path) as handle:  # noqa: E501\n    read(handle)\n",
    ),
    (
        "try:\n    first()\nexcept ValueError:  # noqa: E501\n    second()\n",
        "try:\n    first()\nexcept ValueError:  # noqa: E501\n    second(1)\n",
        "try:\n    first()\nexcept KeyError:  # noqa: E501\n    second()\n",
    ),
    (
        "try:\n    first()\nexcept* ValueError:  # noqa: E501\n    second()\n",
        "try:\n    first()\nexcept* ValueError:  # noqa: E501\n    second(1)\n",
        "try:\n    first()\nexcept* KeyError:  # noqa: E501\n    second()\n",
    ),
    (
        "match value:  # noqa: E501\n    case 1:\n        first()\n",
        "match value:  # noqa: E501\n    case 1:\n        first(1)\n",
        "match other:  # noqa: E501\n    case 1:\n        first()\n",
    ),
    (
        "match value:\n    case 1:  # noqa: E501\n        first()\n",
        "match value:\n    case 1:  # noqa: E501\n        first(1)\n",
        "match value:\n    case 2:  # noqa: E501\n        first()\n",
    ),
    (
        "match value:\n    case 1 if ready:  # noqa: E501\n        first()\n",
        "match value:\n    case 1 if ready:  # noqa: E501\n        first(1)\n",
        "match value:\n    case 1 if pending:  # noqa: E501\n        first()\n",
    ),
    (
        "async def fetch(url: str) -> str:  # noqa: E501\n    return await get(url)\n",
        "async def fetch(url: str) -> str:  # noqa: E501\n    return await get(url, timeout=1)\n",
        "async def fetch_text(url: str) -> str:  # noqa: E501\n    return await get(url)\n",
    ),
    (
        "async for item in stream:  # noqa: E501\n    consume(item)\n",
        "async for item in stream:  # noqa: E501\n    consume(item, strict=True)\n",
        "async for item in other_stream:  # noqa: E501\n    consume(item)\n",
    ),
    (
        "async with connect(url) as link:  # noqa: E501\n    send(link)\n",
        "async with connect(url) as link:  # noqa: E501\n    send(link, retry=True)\n",
        "async with connect(other_url) as link:  # noqa: E501\n    send(link)\n",
    ),
]
COMPOUND_HEADER_CASE_IDS = [
    "class",
    "if",
    "elif",
    "for",
    "while",
    "with",
    "except",
    "except-star",
    "match",
    "case",
    "case-guard",
    "async-def",
    "async-for",
    "async-with",
]


@mark.parametrize(
    argnames="head_source, body_edited_source",
    argvalues=[(head, body) for head, body, _ in COMPOUND_HEADER_CASES],
    ids=COMPOUND_HEADER_CASE_IDS,
)
def test_compound_statement_body_edit_preserves_header_directive(head_source: str, body_edited_source: str) -> None:
    """A suite-body edit leaves a compound header directive approved."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=body_edited_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "a suite edit must not invalidate the compound header directive"


@mark.parametrize(
    argnames="head_source, header_edited_source",
    argvalues=[(head, header) for head, _, header in COMPOUND_HEADER_CASES],
    ids=COMPOUND_HEADER_CASE_IDS,
)
def test_compound_statement_header_edit_invalidates_directive(head_source: str, header_edited_source: str) -> None:
    """A header edit invalidates the compound header directive."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=header_edited_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "a header edit must invalidate the compound header directive"
    assert "noqa" in violations[0].message, "the violation should identify the invalidated header directive"


@mark.parametrize(
    argnames="directive",
    argvalues=["# noqa: E501", "# noqa: SIM105"],
    ids=["e501", "sim105"],
)
def test_try_body_edit_preserves_try_header_directive(directive: str) -> None:
    """A try statement's suite and handler bodies do not participate in its header fingerprint."""
    head_source = f"try:  {directive}\n    first()\nexcept ValueError:\n    second()\n"
    indexed_source = f"try:  {directive}\n    first(1)\nexcept ValueError:\n    second(1)\n    third()\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], (
        "editing a try statement's suite and handler bodies must not invalidate the try header directive"
    )


def test_try_header_directive_invalidates_when_except_handler_widens() -> None:
    """Widening a handler changes the nested except header of the try fingerprint."""
    head_source = "try:  # noqa: SIM105\n    first()\nexcept ValueError:\n    second()\n"
    indexed_source = "try:  # noqa: SIM105\n    first()\nexcept BaseException:\n    second()\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "widening an except handler must invalidate the try header directive"
    assert "# noqa: SIM105" in violations[0].message, "the violation should identify the try header directive"


@mark.parametrize(
    argnames="head_source, unrelated_edit_source",
    argvalues=[
        (
            "if ready:\n    start()\nelse:  # noqa: E501\n    stop()\n",
            "if ready:\n    start(now=True)\nelse:  # noqa: E501\n    stop(now=True)\n    extra()\n",
        ),
        (
            "for item in items:\n    consume(item)\nelse:  # noqa: E501\n    report()\n",
            "for item in items:\n    consume(item, strict=True)\nelse:  # noqa: E501\n    report(verbose=True)\n",
        ),
        (
            "while pending:\n    drain()\nelse:  # noqa: E501\n    report()\n",
            "while pending:\n    drain(timeout=1)\nelse:  # noqa: E501\n    report(verbose=True)\n",
        ),
        (
            "try:\n    first()\nexcept ValueError:\n    second()\nfinally:  # noqa: E501\n    third()\n",
            "try:\n    first(1)\nexcept ValueError:\n    second(1)\nfinally:  # noqa: E501\n    third(1)\n    fourth()\n",
        ),
    ],
    ids=["if-else", "for-else", "while-else", "try-finally"],
)
def test_clause_directive_is_stable_across_unrelated_suite_edits(head_source: str, unrelated_edit_source: str) -> None:
    """An else or finally clause directive survives edits to any suite body of the enclosing compound statement."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=unrelated_edit_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "unrelated suite edits must not invalidate an else or finally clause directive"


@mark.parametrize(
    argnames="source, header_line_number, clause_line_number",
    argvalues=[
        ("if ready:\n    start()\nelse:  # noqa: E501\n    stop()\n", 1, 3),
        ("while pending:\n    drain()\nelse:  # noqa: E501\n    report()\n", 1, 3),
        ("try:\n    first()\nfinally:  # noqa: E501\n    second()\n", 1, 3),
        ("if ready:\n    start()\n    prefix = 1  # note\x0c\nelse:  # noqa: E501\n    stop()\n", 1, 4),
        ("if ready:\n    start()\n    prefix = 1  # note\u2028\nelse:  # noqa: E501\n    stop()\n", 1, 4),
    ],
    ids=["if-else", "while-else", "try-finally", "form-feed-else", "line-separator-else"],
)
def test_clause_fingerprint_differs_from_compound_header_fingerprint(
    source: str, header_line_number: int, clause_line_number: int
) -> None:
    """An else or finally clause must not share the fingerprint of its compound header."""
    clause_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=clause_line_number,
        directive="# noqa: E501",
    )
    header_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=header_line_number,
        directive="# noqa: E501",
    )

    assert clause_fingerprint != header_fingerprint, (
        "a clause directive on the same compound statement must not collide with its header fingerprint"
    )


@mark.parametrize(
    argnames="line_break",
    argvalues=["\x0c", "\u2028"],
    ids=["form-feed", "line-separator"],
)
def test_clause_fingerprint_ignores_non_lf_line_breaks(line_break: str) -> None:
    """A control character in a preceding line does not shift the clause fingerprint."""
    plain_source = "if ready:\n    start()\n    prefix = 1  # note\nelse:  # noqa: E501\n    stop()\n"
    line_break_source = plain_source.replace("# note", f"# note{line_break}")

    plain_fingerprint = compute_source_fingerprint(
        source=plain_source,
        line_number=4,
        directive="# noqa: E501",
    )
    line_break_fingerprint = compute_source_fingerprint(
        source=line_break_source,
        line_number=4,
        directive="# noqa: E501",
    )

    assert line_break_fingerprint == plain_fingerprint, (
        "a non-LF line break must not change the fingerprint of the following else clause directive"
    )


@mark.parametrize(
    argnames="head_source, header_edited_source",
    argvalues=[
        (
            "if ready:\n    start()\nelse:  # noqa: E501\n    stop()\n",
            "if paused:\n    start()\nelse:  # noqa: E501\n    stop()\n",
        ),
        (
            "for item in items:\n    consume(item)\nelse:  # noqa: E501\n    report()\n",
            "for item in entries:\n    consume(item)\nelse:  # noqa: E501\n    report()\n",
        ),
        (
            "while pending:\n    drain()\nelse:  # noqa: E501\n    report()\n",
            "while active:\n    drain()\nelse:  # noqa: E501\n    report()\n",
        ),
        (
            "try:\n    first()\nexcept ValueError:\n    second()\nfinally:  # noqa: E501\n    third()\n",
            "try:\n    first()\nexcept BaseException:\n    second()\nfinally:  # noqa: E501\n    third()\n",
        ),
    ],
    ids=["if-else", "for-else", "while-else", "try-except-finally"],
)
def test_clause_directive_invalidates_when_compound_header_changes(head_source: str, header_edited_source: str) -> None:
    """An else or finally clause is bound to the header of the compound statement it extends.

    Only a bare try/finally without except handlers has no editable header part.
    """
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=header_edited_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "changing the compound header must invalidate the clause directive"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the clause directive"


def test_match_header_directive_invalidates_when_case_pattern_changes() -> None:
    """A match header fingerprint keeps its nested case headers, so patterns are covered."""
    head_source = "match value:  # noqa: E501\n    case 1:\n        first()\n"
    indexed_source = "match value:  # noqa: E501\n    case 2:\n        first()\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "changing a case pattern must invalidate the match header directive"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the match header directive"


def test_multiline_string_closing_on_compound_header_line_fingerprints_as_header() -> None:
    """A `#` inside a multiline string default keeps the directive bound to the header."""
    source = 'def fetch(\n    query: str = """select\n# still string"""  # noqa: E501\n) -> None:\n    run(query)\n'

    directive_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=3,
        directive="# noqa: E501",
    )
    header_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=1,
        directive="# noqa: E501",
    )

    assert directive_fingerprint == header_fingerprint, (
        "a header directive after a multiline string must fingerprint as the function header"
    )


MULTILINE_CASE_HEADER_SOURCE = "match value:\n    case (  # noqa: E501\n        1 | 2\n    ):\n        first()\n"


@mark.parametrize(
    argnames="edited_source",
    argvalues=[
        "match value:\n    case (  # noqa: E501\n        1 | 2\n    ):\n        first(1)\n",
        "match other:\n    case (  # noqa: E501\n        1 | 2\n    ):\n        first()\n",
    ],
    ids=["case-body-edit", "match-subject-edit"],
)
def test_multiline_case_header_directive_survives_unrelated_edits(edited_source: str) -> None:
    """A multiline case header directive only depends on its own pattern and guard."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=edited_source,
        head_source=MULTILINE_CASE_HEADER_SOURCE,
        exceptions=(),
    )

    assert violations == [], "a case body or match subject edit must not invalidate the case header directive"


def test_multiline_case_header_directive_invalidates_when_pattern_changes() -> None:
    """A multiline case pattern is part of the header, so editing it requires review."""
    indexed_source = MULTILINE_CASE_HEADER_SOURCE.replace("1 | 2", "1 | 3")

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=MULTILINE_CASE_HEADER_SOURCE,
        exceptions=(),
    )

    assert len(violations) == 1, "changing a multiline case pattern must invalidate the case header directive"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the case header directive"


def test_multiline_case_header_fingerprint_differs_from_match_header_fingerprint() -> None:
    """A directive on `case (` fingerprints the case header, not the enclosing match header."""
    case_header_fingerprint = compute_source_fingerprint(
        source=MULTILINE_CASE_HEADER_SOURCE,
        line_number=2,
        directive="# noqa: E501",
    )
    match_header_fingerprint = compute_source_fingerprint(
        source=MULTILINE_CASE_HEADER_SOURCE,
        line_number=1,
        directive="# noqa: E501",
    )

    assert case_header_fingerprint != match_header_fingerprint, (
        "a multiline case directive must not collide with the enclosing match header fingerprint"
    )


def test_standalone_comment_directive_is_stable_across_unrelated_body_edits() -> None:
    """A comment-only directive between statements survives line shifts and body edits."""
    head_source = "def outer() -> int:  # noqa: E501\n    value = 1\n    # noqa: E501\n    return value\n"
    indexed_source = (
        "prefix = 0\n"
        "def outer() -> int:  # noqa: E501\n"
        "    value = 2\n"
        "    # noqa: E501\n"
        "    return value\n"
        "    extra = 1\n"
    )

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "a standalone comment directive must survive line shifts and body edits"


def test_standalone_comment_directive_does_not_collide_with_compound_header_fingerprint() -> None:
    """A comment-only directive inside a suite is distinct from the enclosing header directive."""
    source = "def outer() -> int:  # noqa: E501\n    value = 1\n    # noqa: E501\n    return value\n"

    header_fingerprint = compute_source_fingerprint(source=source, line_number=1, directive="# noqa: E501")
    standalone_fingerprint = compute_source_fingerprint(source=source, line_number=3, directive="# noqa: E501")

    assert standalone_fingerprint != header_fingerprint, (
        "a standalone comment directive must not reuse the enclosing compound header fingerprint"
    )


@mark.parametrize(
    argnames="source, header_line_number, comment_line_number",
    argvalues=[
        ("def outer() -> int:  # noqa: E501\n    # noqa: E501\n    return 1\n", 1, 2),
        ("try:\n    first()\nexcept ValueError:  # noqa: E501\n    # noqa: E501\n    second()\n", 3, 4),
        ("match value:\n    case 1:  # noqa: E501\n        # noqa: E501\n        first()\n", 2, 3),
    ],
    ids=["def", "except", "case"],
)
def test_top_of_suite_comment_directive_does_not_collide_with_header_fingerprint(
    source: str, header_line_number: int, comment_line_number: int
) -> None:
    """A comment-only directive above the first statement is not part of the header."""
    comment_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=comment_line_number,
        directive="# noqa: E501",
    )
    header_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=header_line_number,
        directive="# noqa: E501",
    )

    assert comment_fingerprint != header_fingerprint, (
        "a top-of-suite comment directive must not reuse the enclosing header fingerprint"
    )


@mark.parametrize(
    argnames="head_source, indexed_source",
    argvalues=[
        (
            "def outer() -> int:\n    # noqa: E501\n    return 1\n",
            'def outer() -> int:\n    """Docstring."""\n    # noqa: E501\n    return 1\n',
        ),
        (
            "def outer() -> int:\n    # noqa: E501\n    return 1\n",
            "def outer() -> int:\n    value = 0\n    # noqa: E501\n    return 1\n",
        ),
        (
            "def outer() -> int:\n    value = 0\n    # noqa: E501\n    return value\n",
            "def outer() -> int:\n    # noqa: E501\n    return value\n",
        ),
    ],
    ids=["docstring-inserted-above-top", "statement-inserted-above-top", "statement-removed-above-between"],
)
def test_standalone_comment_directive_survives_appearing_at_a_different_suite_position(
    head_source: str, indexed_source: str
) -> None:
    """Statements inserted or removed around a standalone comment leave it approved."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "a standalone comment directive must not depend on its suite position"


def test_top_of_suite_comment_directive_survives_def_header_rename() -> None:
    """A top-of-suite comment directive is independent of the enclosing def header."""
    head_source = "def outer() -> int:\n    # noqa: E501\n    return 1\n"
    indexed_source = "def renamed() -> int:\n    # noqa: E501\n    return 1\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "renaming a def header must not invalidate a top-of-suite comment directive"


def test_decorator_directive_inside_class_binds_to_the_decorated_function_header() -> None:
    """Unrelated class and function body edits keep a decorator-line directive approved."""
    head_source = (
        "class Container:\n"
        "    prefix = 1\n"
        "    @staticmethod  # noqa: E501\n"
        "    def method() -> int:\n"
        "        return 1\n"
    )
    indexed_source = (
        "class Container:\n"
        "    prefix = 2\n"
        "    @staticmethod  # noqa: E501\n"
        "    def method() -> int:\n"
        "        return 2\n"
        "    suffix = 3\n"
    )

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "a decorator-line directive must survive edits outside its decorated function header"


def test_decorator_edit_invalidates_decorator_directive_inside_class() -> None:
    """Editing the decorator itself requires renewed review of its directive."""
    head_source = (
        "class Container:\n"
        "    prefix = 1\n"
        "    @staticmethod  # noqa: E501\n"
        "    def method() -> int:\n"
        "        return 1\n"
    )
    indexed_source = head_source.replace("@staticmethod", "@classmethod")

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "editing a decorator must invalidate the directive on its line"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the decorator directive"


def test_decorator_directive_does_not_collide_with_enclosing_class_fingerprint() -> None:
    """A decorator-line directive fingerprints its function header, not the enclosing class."""
    source = (
        "class Container:  # noqa: E501\n"
        "    prefix = 1\n"
        "    @staticmethod  # noqa: E501\n"
        "    def method() -> int:\n"
        "        return 1\n"
    )

    class_fingerprint = compute_source_fingerprint(source=source, line_number=1, directive="# noqa: E501")
    decorator_fingerprint = compute_source_fingerprint(source=source, line_number=3, directive="# noqa: E501")

    assert decorator_fingerprint != class_fingerprint, (
        "a decorator-line directive must not reuse the enclosing class header fingerprint"
    )


def test_block_scoped_pylint_disable_invalidates_when_function_body_changes() -> None:
    """A pylint-disable on a def header covers the whole body, so body edits need review."""
    head_source = "def outer() -> int:  # pylint: disable=too-many-branches\n    value = 1\n    return value\n"
    indexed_source = (
        "def outer() -> int:  # pylint: disable=too-many-branches\n    value = 1\n    other = 2\n    return value\n"
    )

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "a body edit must invalidate a block-scoped pylint-disable"
    assert "pylint-disable" in violations[0].message, "the violation should identify the pylint-disable directive"


@mark.parametrize(
    argnames="head_source, indexed_source",
    argvalues=[
        (
            dedent(
                """\
                def outer() -> int:
                    # pylint: disable=too-many-branches
                    value = 1
                    return value
                def second() -> int:
                    return 2
                """
            ),
            dedent(
                """\
                def outer() -> int:
                    value = 1
                    return value
                def second() -> int:
                    # pylint: disable=too-many-branches
                    return 2
                """
            ),
        ),
        (
            dedent(
                """\
                def outer() -> int:
                    # pylint: disable=too-many-branches
                    value = 1
                    return value
                """
            ),
            dedent(
                """\
                def outer() -> int:
                    # pylint: disable=too-many-branches
                    value = 1
                    other = 2
                    return value
                """
            ),
        ),
    ],
    ids=["moved-to-other-function", "enclosing-body-changed"],
)
def test_standalone_pylint_disable_invalidates_when_enclosing_function_changes(
    head_source: str, indexed_source: str
) -> None:
    """A standalone pylint-disable fingerprints its enclosing function, not a sentinel."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "changing the enclosing function must invalidate a standalone pylint-disable"
    assert "pylint-disable" in violations[0].message, "the violation should identify the pylint-disable directive"


def test_single_line_suite_directive_invalidates_when_inline_statement_changes() -> None:
    """A single-line suite fingerprints its rightmost inline statement."""
    head_source = "if ready: start()  # noqa: E501\n"
    indexed_source = "if ready: begin()  # noqa: E501\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "editing the inline statement must invalidate the directive"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the inline directive"


def test_single_line_suite_directive_survives_header_only_edit() -> None:
    """A single-line suite directive ignores the header because it binds to the inline statement."""
    head_source = "if ready: start()  # noqa: E501\n"
    indexed_source = "if prepared: start()  # noqa: E501\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "a header-only edit must not invalidate a single-line suite directive"


DECORATED_ASYNC_FUNCTION_SOURCE = (
    "@retry(times=3)\nasync def fetch(url: str) -> str:  # noqa: E501\n    return await get(url)\n"
)


def test_decorated_async_function_body_edit_preserves_header_directive() -> None:
    """A body-only edit keeps a decorated async def header directive approved."""
    indexed_source = DECORATED_ASYNC_FUNCTION_SOURCE.replace("get(url)", "get(url, timeout=1)")

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=DECORATED_ASYNC_FUNCTION_SOURCE,
        exceptions=(),
    )

    assert violations == [], "editing only a decorated async def body must not invalidate its header directive"


def test_decorated_async_function_decorator_edit_invalidates_header_directive() -> None:
    """A decorator is part of the async def header, so editing it requires review."""
    indexed_source = DECORATED_ASYNC_FUNCTION_SOURCE.replace("@retry(times=3)", "@retry(times=5)")

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=DECORATED_ASYNC_FUNCTION_SOURCE,
        exceptions=(),
    )

    assert len(violations) == 1, "editing a decorator must invalidate the decorated async def directive"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the async def header directive"


def test_identical_compound_headers_ratchet_by_occurrence_count() -> None:
    """A second identical def header is one new occurrence beyond the HEAD baseline."""
    head_source = "def outer() -> int:  # noqa: E501\n    return 1\n"
    indexed_source = head_source + "def outer() -> int:  # noqa: E501\n    return 2\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert [(violation.line_number, violation.message) for violation in violations] == [
        (3, "linter-directives/noqa: remove '# noqa: E501' or add an exact, reviewed exceptions.toml record")
    ], "identical compound headers must ratchet one occurrence at a time"


def test_moving_def_header_directive_to_body_continuation_semicolon_is_rejected() -> None:
    """Moving a def header directive onto a body continuation semicolon is rejected."""
    head_source = "def target() -> int:  # noqa: E501\n    value = 1 \\\n;\n    return value\n"
    indexed_source = "def target() -> int:\n    value = 1 \\\n;  # noqa: E501\n    return value\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "a continuation semicolon in a suite must not reuse the def header fingerprint"
    assert violations[0].line_number == 3, "the rejected directive should report the continuation semicolon line"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the moved directive"


def test_body_edit_invalidates_directive_on_continuation_semicolon() -> None:
    """Editing a statement followed by a continuation semicolon invalidates its directive."""
    head_source = "def target() -> int:\n    value = 1 \\\n;  # noqa: E501\n    return value\n"
    indexed_source = "def target() -> int:\n    value = 2 \\\n;  # noqa: E501\n    return value\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "editing the body before a continuation semicolon must invalidate its directive"
    assert violations[0].line_number == 3, "the invalidated directive should report the continuation semicolon line"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the invalidated directive"


def test_backslash_split_else_clause_fingerprint_differs_from_if_header() -> None:
    """A backslash-split else clause produces a fingerprint distinct from its if header."""
    source = "if ready:\n    start()\nelse \\\n:  # noqa: E501\n    stop()\n"

    header_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=1,
        directive="# noqa: E501",
    )
    split_clause_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=4,
        directive="# noqa: E501",
    )

    assert split_clause_fingerprint != header_fingerprint, (
        "a backslash-split else clause must not collide with the enclosing if header fingerprint"
    )


MULTILINE_DECORATOR_FUNCTION_SOURCE = "@(  # noqa: E501\n    deco\n)\ndef target() -> int:\n    return 1\n"


def test_multiline_parenthesized_decorator_directive_survives_function_body_edit() -> None:
    """A directive on a multiline parenthesized decorator survives function body edits."""
    indexed_source = MULTILINE_DECORATOR_FUNCTION_SOURCE.replace("return 1", "return 2")

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=MULTILINE_DECORATOR_FUNCTION_SOURCE,
        exceptions=(),
    )

    assert violations == [], "editing only the function body must not invalidate a parenthesized decorator directive"


@mark.parametrize(
    argnames="original, replacement",
    argvalues=[
        ("    deco\n", "    other_deco\n"),
        ("def target() -> int:", "def renamed() -> int:"),
    ],
    ids=["decorator", "signature"],
)
def test_multiline_parenthesized_decorator_directive_invalidates_on_header_edit(
    original: str, replacement: str
) -> None:
    """Decorator and signature edits invalidate a directive on a parenthesized decorator."""
    indexed_source = MULTILINE_DECORATOR_FUNCTION_SOURCE.replace(original, replacement)

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=MULTILINE_DECORATOR_FUNCTION_SOURCE,
        exceptions=(),
    )

    assert len(violations) == 1, "editing the decorator or signature must invalidate the decorator directive"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the decorator directive"


def test_multiline_parenthesized_decorator_fingerprint_differs_from_comment_sentinel() -> None:
    """A module-level parenthesized decorator directive does not degrade to the comment sentinel."""
    decorator_fingerprint = compute_source_fingerprint(
        source=MULTILINE_DECORATOR_FUNCTION_SOURCE,
        line_number=1,
        directive="# noqa: E501",
    )
    standalone_comment_fingerprint = compute_source_fingerprint(
        source="# noqa: E501\n",
        line_number=1,
        directive="# noqa: E501",
    )

    assert decorator_fingerprint != standalone_comment_fingerprint, (
        "a parenthesized decorator directive must bind to the function header, not the comment sentinel"
    )


MULTILINE_DECORATOR_METHOD_SOURCE = (
    "class Container:\n"
    "    prefix = 1\n"
    "    @(  # noqa: E501\n"
    "        deco\n"
    "    )\n"
    "    def method(self) -> int:\n"
    "        return 1\n"
)


def test_multiline_parenthesized_decorator_inside_class_survives_body_edits() -> None:
    """A parenthesized decorator directive inside a class survives class and method body edits."""
    indexed_source = (
        "class Container:\n"
        "    prefix = 2\n"
        "    @(  # noqa: E501\n"
        "        deco\n"
        "    )\n"
        "    def method(self) -> int:\n"
        "        return 2\n"
        "    suffix = 3\n"
    )

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=MULTILINE_DECORATOR_METHOD_SOURCE,
        exceptions=(),
    )

    assert violations == [], (
        "editing unrelated class and method bodies must not invalidate a parenthesized decorator directive"
    )


def test_multiline_parenthesized_decorator_inside_class_invalidates_on_decorator_edit() -> None:
    """Editing a parenthesized decorator inside a class invalidates its directive."""
    indexed_source = MULTILINE_DECORATOR_METHOD_SOURCE.replace("        deco\n", "        other_deco\n")

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=MULTILINE_DECORATOR_METHOD_SOURCE,
        exceptions=(),
    )

    assert len(violations) == 1, "editing a parenthesized decorator inside a class must invalidate its directive"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the decorator directive"


def test_multiline_parenthesized_decorator_inside_class_differs_from_class_header_fingerprint() -> None:
    """A parenthesized decorator inside a class does not collide with the enclosing class header."""
    source = MULTILINE_DECORATOR_METHOD_SOURCE.replace("class Container:", "class Container:  # noqa: E501")

    class_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=1,
        directive="# noqa: E501",
    )
    decorator_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=3,
        directive="# noqa: E501",
    )

    assert decorator_fingerprint != class_fingerprint, (
        "a parenthesized decorator directive inside a class must not reuse the enclosing class header fingerprint"
    )


def test_switching_except_to_except_star_invalidates_handler_directive() -> None:
    """Switching an except clause to except* invalidates its handler directive."""
    head_source = "try:\n    first()\nexcept ValueError:  # noqa: E501\n    second()\n"
    indexed_source = "try:\n    first()\nexcept* ValueError:  # noqa: E501\n    second()\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "switching except to except* must invalidate the handler directive"
    assert violations[0].line_number == 3, "the invalidated directive should report the except* handler line"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the handler directive"


@mark.parametrize(
    argnames="head_source, indexed_source, expected_line, expected_fragment",
    argvalues=[
        (
            "def helper():\n    # type: ignore\n    return 1\n",
            "# type: ignore\ndef helper():\n    return 1\n",
            1,
            "# type: ignore",
        ),
        (
            "value = 1\n# type: ignore\n",
            "# type: ignore\nvalue = 1\n",
            1,
            "# type: ignore",
        ),
        (
            "def helper() -> int:\n    # noqa: E501\n    return 1\n",
            "def helper() -> int:\n    return 1\n# noqa: E501\n",
            3,
            "# noqa: E501",
        ),
    ],
    ids=["compound-body-to-top-of-file", "post-code-to-top-of-file", "compound-body-to-post-code"],
)
def test_moving_standalone_directive_across_sentinel_scopes_is_rejected(
    head_source: str,
    indexed_source: str,
    expected_line: int,
    expected_fragment: str,
) -> None:
    """Relocating a standalone directive across top-of-file, module, and compound scopes is rejected."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "relocating a standalone directive across sentinel scopes must be rejected"
    assert violations[0].line_number == expected_line, "the rejected directive should report its relocated line"
    assert expected_fragment in violations[0].message, "the violation should identify the relocated directive"


def test_top_of_file_type_ignore_survives_code_edits_below() -> None:
    """A top-of-file type-ignore before the first code token survives code edits below it."""
    head_source = "# type: ignore\nvalue = 1\n"
    indexed_source = "# type: ignore\nvalue = 2\nother = 3\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "editing code below a top-of-file type-ignore must not invalidate it"


@mark.parametrize(
    argnames="head_source, indexed_source, expected_line",
    argvalues=[
        (
            "unused = 1 \\\n    # noqa: F841\n",
            "other = 2 \\\n    # noqa: F841\n",
            2,
        ),
        (
            "def helper() -> None:\n    unused = 1 \\\n        # noqa: F841\n",
            "def helper() -> None:\n    other = 2 \\\n        # noqa: F841\n",
            3,
        ),
    ],
    ids=["module-level", "inside-function"],
)
def test_backslash_continued_comment_directive_invalidates_when_statement_changes(
    head_source: str,
    indexed_source: str,
    expected_line: int,
) -> None:
    """Editing a statement before a backslash-continued directive comment invalidates it."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "editing a statement before a backslash-continued directive must invalidate it"
    assert violations[0].line_number == expected_line, "the invalidated directive should report the continuation line"
    assert "# noqa: F841" in violations[0].message, "the violation should identify the invalidated directive"


@mark.parametrize(
    argnames="source, directive_line, sentinel_source, sentinel_line",
    argvalues=[
        (
            "unused = 1 \\\n    # noqa: F841\n",
            2,
            "prefix = 0\n# noqa: F841\n",
            2,
        ),
        (
            "unused = 1 \\\n    # noqa: F841\n",
            2,
            "# noqa: F841\n",
            1,
        ),
        (
            "def helper() -> None:\n    unused = 1 \\\n        # noqa: F841\n",
            3,
            "def helper() -> None:\n    # noqa: F841\n    return None\n",
            2,
        ),
    ],
    ids=["module-post-code-sentinel", "module-top-of-file-sentinel", "compound-body-sentinel"],
)
def test_backslash_continued_comment_fingerprint_differs_from_standalone_sentinel(
    source: str,
    directive_line: int,
    sentinel_source: str,
    sentinel_line: int,
) -> None:
    """A backslash-continued directive comment does not collide with a standalone comment sentinel."""
    continued_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=directive_line,
        directive="# noqa: F841",
    )
    standalone_fingerprint = compute_source_fingerprint(
        source=sentinel_source,
        line_number=sentinel_line,
        directive="# noqa: F841",
    )

    assert continued_fingerprint != standalone_fingerprint, (
        "a backslash-continued directive must bind to its statement, not a standalone comment sentinel"
    )


@mark.parametrize(
    argnames="head_source, indexed_source, expected_line",
    argvalues=[
        (
            "# noqa: F841\n",
            "unused = 1 \\\n    # noqa: F841\n",
            2,
        ),
        (
            "prefix = 0\n# noqa: F841\n",
            "prefix = 0\nunused = 1 \\\n    # noqa: F841\n",
            3,
        ),
        (
            "def helper() -> None:\n    # noqa: F841\n    return None\n",
            "def helper() -> None:\n    unused = 1 \\\n        # noqa: F841\n    return None\n",
            3,
        ),
    ],
    ids=["top-of-file-to-module", "post-code-to-module", "compound-body-to-function"],
)
def test_relocating_standalone_directive_onto_backslash_continued_statement_is_rejected(
    head_source: str,
    indexed_source: str,
    expected_line: int,
) -> None:
    """Moving a pre-existing standalone directive onto a backslash-continued statement is rejected."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "relocating a standalone directive onto a backslash-continued statement must fail"
    assert violations[0].line_number == expected_line, "the rejected directive should report the continuation line"
    assert "# noqa: F841" in violations[0].message, "the violation should identify the relocated directive"


MULTILINE_HEADER_COMMENT_CASES = [
    (
        "if (\n    ready\n    # noqa: F821\n):\n    start()\n",
        "ready",
        "other",
        "start()",
        "run()",
    ),
    (
        "def target(\n    value=default\n    # noqa: F821\n) -> None:\n    run(value)\n",
        "default",
        "other",
        "run(value)",
        "stop(value)",
    ),
    (
        "@(\n    deco\n    # noqa: F821\n)\ndef target() -> None:\n    run()\n",
        "deco",
        "other_deco",
        "run()",
        "stop()",
    ),
]


@mark.parametrize(
    argnames="head_source, body_old, body_new",
    argvalues=[(source, body_old, body_new) for source, _, _, body_old, body_new in MULTILINE_HEADER_COMMENT_CASES],
    ids=["if-header", "def-header", "decorator-header"],
)
def test_multiline_header_comment_line_directive_survives_body_edit(
    head_source: str,
    body_old: str,
    body_new: str,
) -> None:
    """A comment-only directive inside a parenthesized header or decorator survives body edits."""
    indexed_source = head_source.replace(body_old, body_new)

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "editing only the body must not invalidate a comment-only header directive"


@mark.parametrize(
    argnames="head_source, header_old, header_new",
    argvalues=[
        (source, header_old, header_new) for source, header_old, header_new, _, _ in MULTILINE_HEADER_COMMENT_CASES
    ],
    ids=["if-header", "def-header", "decorator-header"],
)
def test_multiline_header_comment_line_directive_invalidates_on_header_edit(
    head_source: str,
    header_old: str,
    header_new: str,
) -> None:
    """Editing a parenthesized header or decorator invalidates a comment-only directive inside it."""
    indexed_source = head_source.replace(header_old, header_new)

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "editing the header or decorator must invalidate its comment-only directive"
    assert violations[0].line_number == 3, "the invalidated directive should report the comment-only header line"
    assert "# noqa: F821" in violations[0].message, "the violation should identify the invalidated directive"


@mark.parametrize(
    argnames="source",
    argvalues=[case[0] for case in MULTILINE_HEADER_COMMENT_CASES],
    ids=["if-header", "def-header", "decorator-header"],
)
def test_multiline_header_comment_line_fingerprint_differs_from_standalone_sentinels(source: str) -> None:
    """A comment-only line inside a parenthesized header or decorator does not match standalone sentinels."""
    header_comment_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=3,
        directive="# noqa: F821",
    )
    sentinel_fingerprints = {
        compute_source_fingerprint(source="# noqa: F821\n", line_number=1, directive="# noqa: F821"),
        compute_source_fingerprint(source="prefix = 0\n# noqa: F821\n", line_number=2, directive="# noqa: F821"),
        compute_source_fingerprint(
            source="def helper() -> None:\n    # noqa: F821\n    return None\n",
            line_number=2,
            directive="# noqa: F821",
        ),
    }

    assert header_comment_fingerprint not in sentinel_fingerprints, (
        "a comment-only directive inside a parenthesized header must not collide with any standalone sentinel"
    )


CR_ONLY_DECORATOR_SOURCE = "x = 1\r@deco  # noqa: E501\rdef foo() -> int:\r    return 1\r"
CR_ONLY_ELSE_SOURCE = "if ready:\r    start()\relse:  # noqa: E501\r    stop()\r"


@mark.parametrize(
    argnames="cr_source, directive_line",
    argvalues=[
        (CR_ONLY_DECORATOR_SOURCE, 2),
        (CR_ONLY_ELSE_SOURCE, 3),
    ],
    ids=["decorator-header", "else-clause"],
)
def test_cr_only_line_endings_match_lf_fingerprint(cr_source: str, directive_line: int) -> None:
    """CR-only line endings produce the same directive fingerprint as LF line endings."""
    cr_fingerprint = compute_source_fingerprint(
        source=cr_source,
        line_number=directive_line,
        directive="# noqa: E501",
    )
    lf_fingerprint = compute_source_fingerprint(
        source=cr_source.replace("\r", "\n"),
        line_number=directive_line,
        directive="# noqa: E501",
    )

    assert cr_fingerprint == lf_fingerprint, "CR-only line endings must match the LF fingerprint"


def test_cr_only_decorator_directive_survives_body_edit() -> None:
    """Editing the body of a CR-only decorated function keeps its decorator directive valid."""
    indexed_source = CR_ONLY_DECORATOR_SOURCE.replace("return 1", "return 2")

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=CR_ONLY_DECORATOR_SOURCE,
        exceptions=(),
    )

    assert violations == [], "editing only the body of a CR-only decorated function must preserve its directive"


def test_cr_only_decorator_directive_invalidates_on_decorator_edit() -> None:
    """Editing a CR-only decorator invalidates the directive on its line."""
    indexed_source = CR_ONLY_DECORATOR_SOURCE.replace("@deco", "@other_deco")

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=CR_ONLY_DECORATOR_SOURCE,
        exceptions=(),
    )

    assert len(violations) == 1, "editing a CR-only decorator must invalidate its directive"
    assert violations[0].line_number == 2, "the invalidated directive should report the decorator line"
    assert "# noqa: E501" in violations[0].message, "the violation should identify the decorator directive"


def test_cr_only_else_clause_fingerprint_differs_from_standalone_sentinels() -> None:
    """A CR-only else clause directive does not degrade to any standalone comment sentinel."""
    clause_fingerprint = compute_source_fingerprint(
        source=CR_ONLY_ELSE_SOURCE,
        line_number=3,
        directive="# noqa: E501",
    )
    sentinel_fingerprints = {
        compute_source_fingerprint(source="# noqa: E501\n", line_number=1, directive="# noqa: E501"),
        compute_source_fingerprint(source="prefix = 0\n# noqa: E501\n", line_number=2, directive="# noqa: E501"),
        compute_source_fingerprint(
            source="def helper() -> None:\n    # noqa: E501\n    return None\n",
            line_number=2,
            directive="# noqa: E501",
        ),
    }

    assert clause_fingerprint not in sentinel_fingerprints, (
        "a CR-only else clause directive must not collide with any standalone comment sentinel"
    )


@mark.parametrize(
    argnames="head_source, indexed_source, expected_line",
    argvalues=[
        (
            "@deco\ndef foo() -> int:\n    # pylint: disable=too-many-arguments\n    return 1\n",
            "@deco\n# pylint: disable=too-many-arguments\ndef foo() -> int:\n    return 1\n",
            2,
        ),
        (
            dedent(
                """\
                class Container:
                    @deco
                    def foo(self) -> int:
                        # pylint: disable=too-many-arguments
                        return 1
                """
            ),
            dedent(
                """\
                class Container:
                    @deco
                    # pylint: disable=too-many-arguments
                    def foo(self) -> int:
                        return 1
                """
            ),
            3,
        ),
        (
            "@deco  # pylint: disable=too-many-arguments\ndef foo() -> int:\n    return 1\n",
            "@deco\ndef foo() -> int:\n    # pylint: disable=too-many-arguments\n    return 1\n",
            3,
        ),
        (
            "@deco\ndef foo() -> int:\n    # pylint: disable=too-many-arguments\n    return 1\n",
            "@deco  # pylint: disable=too-many-arguments\ndef foo() -> int:\n    return 1\n",
            1,
        ),
        (
            "@deco  # pylint: disable=too-many-arguments\ndef foo() -> int:\n    return 1\n",
            "@deco\n# pylint: disable=too-many-arguments\ndef foo() -> int:\n    return 1\n",
            2,
        ),
        (
            dedent(
                """\
                class Container:
                    @deco  # pylint: disable=too-many-arguments
                    def foo(self) -> int:
                        return 1
                """
            ),
            dedent(
                """\
                class Container:
                    @deco
                    # pylint: disable=too-many-arguments
                    def foo(self) -> int:
                        return 1
                """
            ),
            3,
        ),
    ],
    ids=[
        "module-body-to-between-decorator-and-def",
        "class-body-to-between-decorator-and-def",
        "module-inline-decorator-to-body",
        "module-body-to-inline-decorator",
        "module-inline-decorator-to-between-decorator-and-def",
        "class-inline-decorator-to-between-decorator-and-def",
    ],
)
def test_moving_pylint_disable_across_decorator_zone_is_rejected(
    head_source: str,
    indexed_source: str,
    expected_line: int,
) -> None:
    """Relocating pylint-disable across inline decorator, between-decorator, and body zones is rejected."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "relocating pylint-disable across decorator-zone boundaries must be rejected"
    assert violations[0].line_number == expected_line, "the rejected directive should report its relocated line"
    assert "pylint-disable" in violations[0].message, "the violation should identify the relocated pylint-disable"


@mark.parametrize(
    argnames="head_source, indexed_source, expected_line",
    argvalues=[
        (
            "try:\n    first()\nexcept ValueError:  # pylint: disable=broad-except\n    second()\n",
            "try:\n    first()\nexcept ValueError:  # pylint: disable=broad-except\n    third()\n",
            3,
        ),
        (
            "try:\n    first()\nexcept ValueError:\n    # pylint: disable=broad-except\n    second()\n",
            "try:\n    first()\nexcept ValueError:\n    # pylint: disable=broad-except\n    third()\n",
            4,
        ),
        (
            "try:\n    first()\nexcept* ValueError:  # pylint: disable=broad-except\n    second()\n",
            "try:\n    first()\nexcept* ValueError:  # pylint: disable=broad-except\n    third()\n",
            3,
        ),
        (
            "try:\n    first()\nexcept* ValueError:\n    # pylint: disable=broad-except\n    second()\n",
            "try:\n    first()\nexcept* ValueError:\n    # pylint: disable=broad-except\n    third()\n",
            4,
        ),
        (
            "match value:\n    case 1:  # pylint: disable=too-many-branches\n        first()\n",
            "match value:\n    case 1:  # pylint: disable=too-many-branches\n        second()\n",
            2,
        ),
        (
            "match value:\n    case 1:\n        # pylint: disable=too-many-branches\n        first()\n",
            "match value:\n    case 1:\n        # pylint: disable=too-many-branches\n        second()\n",
            3,
        ),
    ],
    ids=[
        "except-header",
        "except-body",
        "except-star-header",
        "except-star-body",
        "case-header",
        "case-body",
    ],
)
def test_pylint_disable_in_clause_invalidates_when_clause_body_changes(
    head_source: str,
    indexed_source: str,
    expected_line: int,
) -> None:
    """Editing an except, except*, or case clause body invalidates a pylint-disable on or inside it."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "editing the guarded clause body must invalidate its pylint-disable"
    assert violations[0].line_number == expected_line, "the invalidated directive should report the clause line"
    assert "pylint-disable" in violations[0].message, "the violation should identify the invalidated pylint-disable"


@mark.parametrize(
    argnames="head_source, indexed_source, expected_line",
    argvalues=[
        (
            "try:\n    first()\nexcept ValueError:  # pylint: disable=broad-except\n    second()\n",
            "try:\n    first()\nexcept* ValueError:  # pylint: disable=broad-except\n    second()\n",
            3,
        ),
        (
            "try:\n    first()\nexcept ValueError:\n    # pylint: disable=broad-except\n    second()\n",
            "try:\n    first()\nexcept* ValueError:\n    # pylint: disable=broad-except\n    second()\n",
            4,
        ),
    ],
    ids=["handler-header", "handler-body"],
)
def test_switching_except_to_except_star_invalidates_pylint_disable(
    head_source: str,
    indexed_source: str,
    expected_line: int,
) -> None:
    """Switching except to except* invalidates a pylint-disable on or inside that handler."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "switching except to except* must invalidate the handler pylint-disable"
    assert violations[0].line_number == expected_line, "the invalidated directive should report the handler line"
    assert "pylint-disable" in violations[0].message, "the violation should identify the invalidated pylint-disable"


@mark.parametrize(
    argnames="head_source, indexed_source",
    argvalues=[
        (
            dedent(
                """\
                try:
                    first()
                except ValueError:  # pylint: disable=broad-except
                    second()
                except KeyError:
                    third()
                """
            ),
            dedent(
                """\
                try:
                    first()
                except ValueError:  # pylint: disable=broad-except
                    second()
                except KeyError:
                    fourth()
                """
            ),
        ),
        (
            dedent(
                """\
                try:
                    first()
                except ValueError:
                    # pylint: disable=broad-except
                    second()
                except KeyError:
                    third()
                """
            ),
            dedent(
                """\
                try:
                    first()
                except ValueError:
                    # pylint: disable=broad-except
                    second()
                except KeyError:
                    fourth()
                """
            ),
        ),
        (
            dedent(
                """\
                try:
                    first()
                except* ValueError:  # pylint: disable=broad-except
                    second()
                except* KeyError:
                    third()
                """
            ),
            dedent(
                """\
                try:
                    first()
                except* ValueError:  # pylint: disable=broad-except
                    second()
                except* KeyError:
                    fourth()
                """
            ),
        ),
        (
            dedent(
                """\
                match value:
                    case 1:  # pylint: disable=too-many-branches
                        first()
                    case 2:
                        second()
                """
            ),
            dedent(
                """\
                match value:
                    case 1:  # pylint: disable=too-many-branches
                        first()
                    case 2:
                        third()
                """
            ),
        ),
        (
            dedent(
                """\
                match value:
                    case 1:
                        # pylint: disable=too-many-branches
                        first()
                    case 2:
                        second()
                """
            ),
            dedent(
                """\
                match value:
                    case 1:
                        # pylint: disable=too-many-branches
                        first()
                    case 2:
                        third()
                """
            ),
        ),
    ],
    ids=["except-header", "except-body", "except-star-header", "case-header", "case-body"],
)
def test_pylint_disable_in_clause_survives_sibling_clause_body_edit(
    head_source: str,
    indexed_source: str,
) -> None:
    """Editing a sibling except or case clause body preserves a pylint-disable on an unchanged clause."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "editing a sibling clause body must not invalidate a pylint-disable on an unchanged clause"


@mark.parametrize(
    argnames="head_source, indexed_source, expected_line",
    argvalues=[
        (
            "@(\n    deco  # pylint: disable=too-many-arguments\n)\ndef foo() -> int:\n    return 1\n",
            "@(\n    deco\n    # pylint: disable=too-many-arguments\n)\ndef foo() -> int:\n    return 1\n",
            3,
        ),
        (
            dedent(
                """\
                class Container:
                    @(
                        deco  # pylint: disable=too-many-arguments
                    )
                    def foo(self) -> int:
                        return 1
                """
            ),
            dedent(
                """\
                class Container:
                    @(
                        deco
                        # pylint: disable=too-many-arguments
                    )
                    def foo(self) -> int:
                        return 1
                """
            ),
            4,
        ),
        (
            "@deco(arg=1)  # pylint: disable=too-many-arguments\ndef foo() -> int:\n    return 1\n",
            "@deco(arg=1) \\\n    # pylint: disable=too-many-arguments\ndef foo() -> int:\n    return 1\n",
            2,
        ),
        (
            dedent(
                """\
                class Container:
                    @deco(arg=1)  # pylint: disable=too-many-arguments
                    def foo(self) -> int:
                        return 1
                """
            ),
            dedent(
                """\
                class Container:
                    @deco(arg=1) \\
                        # pylint: disable=too-many-arguments
                    def foo(self) -> int:
                        return 1
                """
            ),
            3,
        ),
    ],
    ids=[
        "module-parenthesized-decorator",
        "class-parenthesized-decorator",
        "module-backslash-continued-decorator",
        "class-backslash-continued-decorator",
    ],
)
def test_relocating_inline_decorator_pylint_disable_onto_comment_continuation_is_rejected(
    head_source: str,
    indexed_source: str,
    expected_line: int,
) -> None:
    """Moving an inline decorator pylint-disable onto a comment-only continuation line is rejected."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, (
        "relocating an inline decorator pylint-disable onto a comment-only continuation line must be rejected"
    )
    assert violations[0].line_number == expected_line, "the rejected directive should report its relocated line"
    assert "pylint-disable" in violations[0].message, "the violation should identify the relocated pylint-disable"


@mark.parametrize(
    argnames="head_source, indexed_source, expected_line",
    argvalues=[
        (
            "value = foo(1)  # pylint: disable=unused-argument\n",
            "value = foo(1) \\\n    # pylint: disable=unused-argument\n",
            2,
        ),
        (
            "def outer() -> int:\n    value = foo(1)  # pylint: disable=unused-argument\n    return value\n",
            "def outer() -> int:\n    value = foo(1) \\\n        # pylint: disable=unused-argument\n    return value\n",
            3,
        ),
    ],
    ids=["module-level", "inside-function"],
)
def test_relocating_inline_statement_pylint_disable_onto_backslash_continuation_is_rejected(
    head_source: str,
    indexed_source: str,
    expected_line: int,
) -> None:
    """Moving an inline statement pylint-disable onto a backslash-continued comment line is rejected."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, (
        "relocating an inline statement pylint-disable onto a backslash-continued comment line must be rejected"
    )
    assert violations[0].line_number == expected_line, "the rejected directive should report its relocated line"
    assert "pylint-disable" in violations[0].message, "the violation should identify the relocated pylint-disable"


@mark.parametrize(
    argnames="head_source, indexed_source, expected_line",
    argvalues=[
        (
            "value = foo(1)  # pylint: disable=unused-argument\n",
            "value = (\n    foo(1)\n    # pylint: disable=unused-argument\n)\n",
            3,
        ),
        (
            "value = (\n    foo(1)  # pylint: disable=unused-argument\n)\n",
            "value = (\n    foo(1)\n    # pylint: disable=unused-argument\n)\n",
            3,
        ),
        (
            dedent(
                """\
                def outer() -> int:
                    value = foo(1)  # pylint: disable=unused-argument
                    return value
                """
            ),
            dedent(
                """\
                def outer() -> int:
                    value = (
                        foo(1)
                        # pylint: disable=unused-argument
                    )
                    return value
                """
            ),
            4,
        ),
    ],
    ids=[
        "module-level",
        "module-level-already-parenthesized",
        "inside-function",
    ],
)
def test_relocating_inline_statement_pylint_disable_into_parenthesized_comment_is_rejected(
    head_source: str,
    indexed_source: str,
    expected_line: int,
) -> None:
    """Moving an inline statement pylint-disable onto a comment-only line inside parens is rejected."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, (
        "relocating an inline statement pylint-disable onto a comment-only line inside parens must be rejected"
    )
    assert violations[0].line_number == expected_line, "the rejected directive should report its relocated line"
    assert "pylint-disable" in violations[0].message, "the violation should identify the relocated pylint-disable"


def test_parenthesized_comment_pylint_disable_invalidates_on_enclosing_function_edit() -> None:
    """A comment-only pylint-disable inside a parenthesized simple statement binds to the enclosing function."""
    head_source = dedent(
        """\
        def outer() -> int:
            value = (
                foo(1)
                # pylint: disable=unused-argument
            )
            return value
        """
    )
    indexed_source = dedent(
        """\
        def outer() -> int:
            value = (
                foo(1)
                # pylint: disable=unused-argument
            )
            extra = 2
            return value
        """
    )

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, (
        "editing a sibling statement in the enclosing function must invalidate a parenthesized comment pylint-disable"
    )
    assert violations[0].line_number == 4, "the invalidated directive should report its source line"
    assert "pylint-disable" in violations[0].message, "the violation should identify the invalidated pylint-disable"


@mark.parametrize(
    argnames="head_source, indexed_source",
    argvalues=[
        (
            "def outer() -> None:\n    work()\n    # noqa: E501\n    cleanup()\n",
            "def outer() -> None:\n    work()\n    # noqa: E501\n",
        ),
        (
            "def outer() -> None:\n    work()\n    # noqa: E501\n    cleanup()\nother = 1\n",
            "def outer() -> None:\n    work()\n    # noqa: E501\nother = 1\n",
        ),
        (
            dedent(
                """\
                class Container:
                    def method(self) -> None:
                        work()
                    # noqa: E501
                    def other(self) -> None:
                        pass
                """
            ),
            dedent(
                """\
                class Container:
                    def method(self) -> None:
                        work()
                    # noqa: E501
                """
            ),
        ),
    ],
    ids=["function-eof", "function-followed-by-top-level", "class-suite-trailing"],
)
def test_trailing_indented_comment_directive_stays_stable_when_final_statement_removed(
    head_source: str,
    indexed_source: str,
) -> None:
    """Removing the final statement keeps an indented trailing standalone comment inside its suite."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "removing the final statement must keep an indented trailing directive in its suite"


@mark.parametrize(
    argnames="directive",
    argvalues=["# noqa: E501", "# type: ignore"],
    ids=["noqa", "type-ignore"],
)
def test_dedenting_trailing_suite_comment_to_module_level_is_rejected(directive: str) -> None:
    """Moving an indented trailing comment out of a function suite to column 0 is rejected."""
    head_source = f"def outer() -> None:\n    work()\n    {directive}\n"
    indexed_source = f"def outer() -> None:\n    work()\n{directive}\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert len(violations) == 1, "dedenting a trailing suite comment to module level must be rejected"
    assert violations[0].line_number == 3, "the rejected directive should report the dedented line"
    assert directive in violations[0].message, "the violation should identify the dedented directive"


def test_indented_comment_between_top_level_statements_fingerprints_as_module_comment() -> None:
    """An indented comment outside any open suite fingerprints as a module-level comment."""
    indented_source = "value = 1\n    # noqa: E501\nother = 2\n"
    module_source = "value = 1\n# noqa: E501\nother = 2\n"
    compound_source = "def outer() -> None:\n    work()\n    # noqa: E501\n"

    indented_fingerprint = compute_source_fingerprint(
        source=indented_source,
        line_number=2,
        directive="# noqa: E501",
    )
    module_fingerprint = compute_source_fingerprint(
        source=module_source,
        line_number=2,
        directive="# noqa: E501",
    )
    compound_fingerprint = compute_source_fingerprint(
        source=compound_source,
        line_number=3,
        directive="# noqa: E501",
    )

    assert indented_fingerprint == module_fingerprint, (
        "an indented comment outside any open suite must match the module-level comment fingerprint"
    )
    assert indented_fingerprint != compound_fingerprint, (
        "an indented comment outside any open suite must not fingerprint as a compound-body comment"
    )


@mark.parametrize(
    argnames="directive",
    argvalues=["# noqa: E501", "# type: ignore[misc]"],
    ids=["noqa", "type-ignore"],
)
@mark.parametrize(
    argnames="head_template, indexed_template, expected_line",
    argvalues=[
        (
            "@decorate  {directive}\ndef target() -> int:\n    return 1\n",
            "@decorate\ndef target() -> int:  {directive}\n    return 1\n",
            2,
        ),
        (
            "@decorate\ndef target() -> int:  {directive}\n    return 1\n",
            "@decorate  {directive}\ndef target() -> int:\n    return 1\n",
            1,
        ),
        (
            "@decorate  {directive}\nclass Target:\n    value = 1\n",
            "@decorate\nclass Target:  {directive}\n    value = 1\n",
            2,
        ),
        (
            "@decorate\nclass Target:  {directive}\n    value = 1\n",
            "@decorate  {directive}\nclass Target:\n    value = 1\n",
            1,
        ),
        (
            "@(  {directive}\n    deco\n)\ndef target() -> int:\n    return 1\n",
            "@(\n    deco\n)\ndef target() -> int:  {directive}\n    return 1\n",
            4,
        ),
        (
            "@decorate  {directive}\nasync def target() -> int:\n    return 1\n",
            "@decorate\nasync def target() -> int:  {directive}\n    return 1\n",
            2,
        ),
        (
            "@decorate\nasync def target() -> int:  {directive}\n    return 1\n",
            "@decorate  {directive}\nasync def target() -> int:\n    return 1\n",
            1,
        ),
    ],
    ids=[
        "decorator-to-def",
        "def-to-decorator",
        "decorator-to-class",
        "class-to-decorator",
        "parenthesized-decorator-to-def",
        "decorator-to-async-def",
        "async-def-to-decorator",
    ],
)
def test_moving_directive_between_decorator_and_compound_header_is_rejected(
    directive: str,
    head_template: str,
    indexed_template: str,
    expected_line: int,
) -> None:
    """Relocating a noqa or type-ignore directive between a decorator and its header is rejected."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_template.format(directive=directive),
        head_source=head_template.format(directive=directive),
        exceptions=(),
    )

    assert len(violations) == 1, "relocating a directive between a decorator and its compound header must be rejected"
    assert violations[0].line_number == expected_line, "the rejected directive should report its relocated line"
    assert directive in violations[0].message, "the violation should identify the relocated directive"


@mark.parametrize(
    argnames="directive",
    argvalues=["# noqa: E501", "# type: ignore[arg-type]", "# pylint: disable=too-many-arguments"],
    ids=["noqa", "type-ignore", "pylint-disable"],
)
@mark.parametrize(
    argnames="head_template, indexed_template, expected_line",
    argvalues=[
        (
            "@first_decorator  {directive}\n@second_decorator\ndef target() -> int:\n    return 1\n",
            "@first_decorator\n@second_decorator  {directive}\ndef target() -> int:\n    return 1\n",
            2,
        ),
        (
            "@first_decorator\n@second_decorator  {directive}\ndef target() -> int:\n    return 1\n",
            "@first_decorator  {directive}\n@second_decorator\ndef target() -> int:\n    return 1\n",
            1,
        ),
        (
            "@first_decorator  {directive}\n@second_decorator\nclass Target:\n    value = 1\n",
            "@first_decorator\n@second_decorator  {directive}\nclass Target:\n    value = 1\n",
            2,
        ),
        (
            "@first_decorator\n@second_decorator  {directive}\nclass Target:\n    value = 1\n",
            "@first_decorator  {directive}\n@second_decorator\nclass Target:\n    value = 1\n",
            1,
        ),
        (
            "@(\n    first_decorator  {directive}\n)\n@second_decorator\ndef target() -> int:\n    return 1\n",
            "@(\n    first_decorator\n)\n@second_decorator  {directive}\ndef target() -> int:\n    return 1\n",
            4,
        ),
        (
            "@(\n    first_decorator\n)\n@second_decorator  {directive}\ndef target() -> int:\n    return 1\n",
            "@(  {directive}\n    first_decorator\n)\n@second_decorator\ndef target() -> int:\n    return 1\n",
            1,
        ),
        (
            "@(\n    first_decorator  {directive}\n)\n@second_decorator\nclass Target:\n    value = 1\n",
            "@(\n    first_decorator\n)\n@second_decorator  {directive}\nclass Target:\n    value = 1\n",
            4,
        ),
    ],
    ids=[
        "def-first-to-second",
        "def-second-to-first",
        "class-first-to-second",
        "class-second-to-first",
        "parenthesized-def-first-to-second",
        "parenthesized-def-second-to-first",
        "parenthesized-class-first-to-second",
    ],
)
def test_moving_directive_between_stacked_decorators_is_rejected(
    directive: str,
    head_template: str,
    indexed_template: str,
    expected_line: int,
) -> None:
    """Relocating a directive between stacked decorators on the same def or class is rejected."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_template.format(directive=directive),
        head_source=head_template.format(directive=directive),
        exceptions=(),
    )

    assert len(violations) == 1, "relocating a directive between stacked decorators must be rejected"
    assert violations[0].line_number == expected_line, "the rejected directive should report its relocated line"
    assert directive in violations[0].message, "the violation should identify the relocated directive"


@mark.parametrize(
    argnames="directive",
    argvalues=["# noqa: E501", "# type: ignore[arg-type]", "# pylint: disable=too-many-arguments"],
    ids=["noqa", "type-ignore", "pylint-disable"],
)
def test_reformatting_decorator_onto_multiple_lines_preserves_fingerprint(directive: str) -> None:
    """Reformatting a decorator onto multiple lines preserves its decorator index and fingerprint."""
    single_line_source = f"@deco(1)  {directive}\ndef target() -> int:\n    return 1\n"
    multiline_opening_source = f"@(  {directive}\n    deco(1)\n)\ndef target() -> int:\n    return 1\n"
    multiline_expr_source = f"@(\n    deco(1)  {directive}\n)\ndef target() -> int:\n    return 1\n"
    stacked_single_source = f"@outer\n@deco(1)  {directive}\ndef target() -> int:\n    return 1\n"
    stacked_multiline_source = f"@outer\n@(\n    deco(1)  {directive}\n)\ndef target() -> int:\n    return 1\n"

    single_line_fingerprint = compute_source_fingerprint(
        source=single_line_source,
        line_number=1,
        directive=directive,
    )
    multiline_opening_fingerprint = compute_source_fingerprint(
        source=multiline_opening_source,
        line_number=1,
        directive=directive,
    )
    multiline_expr_fingerprint = compute_source_fingerprint(
        source=multiline_expr_source,
        line_number=2,
        directive=directive,
    )
    stacked_single_fingerprint = compute_source_fingerprint(
        source=stacked_single_source,
        line_number=2,
        directive=directive,
    )
    stacked_multiline_fingerprint = compute_source_fingerprint(
        source=stacked_multiline_source,
        line_number=3,
        directive=directive,
    )

    assert single_line_fingerprint == multiline_opening_fingerprint, (
        "wrapping a decorator onto multiple lines with the directive on '@(' must preserve its fingerprint"
    )
    assert single_line_fingerprint == multiline_expr_fingerprint, (
        "wrapping a decorator onto multiple lines with the directive on its expression must preserve its fingerprint"
    )
    assert stacked_single_fingerprint == stacked_multiline_fingerprint, (
        "wrapping a stacked decorator onto multiple lines must preserve its decorator index and fingerprint"
    )
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=multiline_expr_source,
        head_source=single_line_source,
        exceptions=(),
    )

    assert violations == [], (
        "reformatting a single decorator onto multiple lines without AST changes must stay approved"
    )


@mark.parametrize(
    argnames="directive",
    argvalues=["# noqa: E501", "# type: ignore[arg-type]"],
    ids=["noqa", "type-ignore"],
)
@mark.parametrize(
    argnames="head_template, indexed_template",
    argvalues=[
        (
            "@first_decorator  {directive}\n@second_decorator\ndef target() -> int:\n    return 1\n",
            "@first_decorator  {directive}\n@second_decorator\ndef target() -> int:\n    return 2\n",
        ),
        (
            "@first_decorator\n@second_decorator  {directive}\ndef target() -> int:\n    return 1\n",
            "@first_decorator\n@second_decorator  {directive}\ndef target() -> int:\n    return 2\n",
        ),
        (
            "@first_decorator\n@second_decorator  {directive}\nclass Target:\n    value = 1\n",
            "@first_decorator\n@second_decorator  {directive}\nclass Target:\n    value = 2\n",
        ),
    ],
    ids=["def-first-decorator", "def-second-decorator", "class-second-decorator"],
)
def test_stacked_decorator_directive_survives_body_only_edit(
    directive: str,
    head_template: str,
    indexed_template: str,
) -> None:
    """Body-only edits leave unchanged stacked-decorator noqa and type-ignore directives approved."""
    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_template.format(directive=directive),
        head_source=head_template.format(directive=directive),
        exceptions=(),
    )

    assert violations == [], "editing only the decorated body must keep stacked-decorator directives approved"


def test_form_feed_before_suite_indent_keeps_trailing_comment_directive_approved() -> None:
    """A form feed before suite indentation does not overcount suite width for trailing comments."""
    head_source = "def outer() -> None:\n\x0c    work()\n    # noqa: E501\n    cleanup()\n"
    indexed_source = "def outer() -> None:\n\x0c    work()\n    # noqa: E501\n"

    violations = check_linter_directives(
        file_path=Path("utilities/example.py"),
        indexed_source=indexed_source,
        head_source=head_source,
        exceptions=(),
    )

    assert violations == [], "removing cleanup() must keep a trailing comment inside a form-feed-indented suite"


def test_form_feed_resetting_comment_to_column_zero_fingerprints_as_module_comment() -> None:
    """A comment lexically reset to column 0 by a form feed fingerprints as a module-level comment."""
    source = "def outer() -> None:\n    work()\n    \x0c# noqa: E501\n"
    module_source = "value = 1\n# noqa: E501\n"
    compound_source = "def outer() -> None:\n    work()\n    # noqa: E501\n"

    form_feed_fingerprint = compute_source_fingerprint(
        source=source,
        line_number=3,
        directive="# noqa: E501",
    )
    module_fingerprint = compute_source_fingerprint(
        source=module_source,
        line_number=2,
        directive="# noqa: E501",
    )
    compound_fingerprint = compute_source_fingerprint(
        source=compound_source,
        line_number=3,
        directive="# noqa: E501",
    )

    assert form_feed_fingerprint == module_fingerprint, (
        "a comment reset to column 0 by a form feed must match the module-level comment fingerprint"
    )
    assert form_feed_fingerprint != compound_fingerprint, (
        "a comment reset to column 0 by a form feed must not fingerprint as an in-suite compound-comment"
    )
