Generated using Claude cli

# Pytest Marker Analyzer

**Static dependency analysis for pytest marker-based test selection**

Analyzes PR changes to determine if tests with specific markers should run based on static dependency analysis. This script replaces CodeRabbit's AI-based analysis with a deterministic, offline-capable solution.

## Overview

The Pytest Marker Analyzer provides intelligent test execution decisions by:

- **Discovering tests** matching specified pytest marker expressions (e.g., `@pytest.mark.smoke`)
- **Tracing dependencies** via AST analysis (imports, fixtures, conftest.py files)
- **Matching changes** against dependency trees to identify affected tests
- **Returning decisions** in JSON or Markdown format for CI integration

This enables CI pipelines to skip expensive test suites when changes don't affect the relevant test dependencies, while ensuring critical tests run when needed.

## Architecture

```
┌─────────────┐    ┌──────────────┐    ┌─────────────┐
│   INPUT     │───▶│   ANALYSIS   │───▶│   OUTPUT    │
│ Git/GitHub  │    │ AST parsing  │    │ JSON/MD     │
└─────────────┘    └──────────────┘    └─────────────┘
     │                    │                    │
     │                    │                    │
  Changed              Test                Decision
   files           dependencies          (Run/Skip)
```

## How It Works

1. **Get changed files** - Fetch changed files via git diff or GitHub API
2. **Discover tests** - Find tests matching marker expression using pytest collection
3. **Trace dependencies** - Build dependency trees via AST analysis:
   - Direct imports (`import X`, `from X import Y`)
   - Fixtures (function parameters + decorators, and `pytest --setup-plan` fixture-name extraction across function (`F`), class (`C`), module (`M`), package (`P`), and session (`S`) scopes; the parser accepts all five scope letters but stores only fixture names, not scopes) — resolved with pytest scope precedence: test class (with same-file MRO base classes merged) -> enclosing outer classes -> test file -> nearest ancestor `conftest.py` -> root `conftest.py` -> static `pytest_plugins` (see [Smart conftest.py Detection](#smart-conftestpy-detection)); same-file base-class fixture merging applies only to bases defined in the same test module, as cross-file base-class fixture inheritance is not resolved statically by the AST fixture index
   - conftest.py files in directory hierarchy (and statically declared in-repo `pytest_plugins` modules)
   - Transitive imports (2 levels deep)
   - Fixture dependency graph (fixtures using other fixtures)
   - Symbols called or referenced by fixtures (functions, constants, classes, and attributes, in bodies, decorators, and default arguments)
4. **Match changed files** - Compare changed files against dependency trees
5. **Return decision** - Output JSON or Markdown with affected tests list

## Decision Logic

### RUN tests if:

- Changed file is in a marked test's dependency tree (includes direct imports, fixtures, conftest in hierarchy, and transitive imports)
- For conftest.py changes: Only run tests that use affected fixtures
  - Uses git diff to identify which specific fixtures/functions were modified
  - Computes transitive fixture dependencies
  - Only triggers if marked test uses at least one affected fixture
  - Changes to `pytest_plugins` variable trigger all dependent tests (structural change)

### SKIP tests if:

- No marked test dependencies are affected
- Changes are documentation-only
- Modified files, symbols, class members and conftest fixtures/functions are behaviorally equal to the merge base (see [AST behavioral-equivalence filtering](#ast-behavioral-equivalence-filtering))
- conftest.py modified but only changed fixtures NOT used by marked tests

### Smart conftest.py Detection:

- Maps changed and deleted git diff lines to their enclosing functions/fixtures using the parsed revisions' AST line ranges (rather than relying on hunk headers alone), falling back to hunk parsing only when a revision is unavailable or unparsable
- Uses AST to determine which functions are fixtures; both base and new revisions are parsed, so deleted fixtures and fixtures whose `@pytest.fixture` decorator was removed still classify as modified
- Computes transitive impact (fixtures that depend on modified fixtures)
- Only triggers marked tests that actually use affected fixtures
- Adding, removing, or behaviorally modifying `@pytest.fixture(autouse=True)` fixtures — as well as adding, removing, behaviorally editing, or changing imported/assigned bindings of `pytest_*` hooks in `conftest.py` (in both local and PR modes), editing items transitively referenced/requested by an existing `autouse` fixture or `pytest_*` hook (including cross-`conftest.py` transitive dependency traversal across the directory hierarchy and statically declared in-repo `pytest_plugins` modules from both ancestor conftests and the modified conftest itself, resolving `@pytest.fixture(name=...)` registered names and tracking `request.getfixturevalue(...)`, failing closed to `(None, None)` on computed/dynamic fixture names or when a fixture with a dynamic `name=` is directly modified or transitively depends on modified items), renaming a `conftest.py` (scope change), or adding a new `conftest.py` that is unreadable/unparsable or defines `pytest_plugins`, `pytest_*` hooks, `autouse` fixtures, or structural statements — returns `(None, None)` (flagging all dependent tests in scope); newly added fixtures (in added or existing child `conftest.py` files) that override a parent `conftest.py` fixture are retained as modified and also checked against ancestor `autouse` fixtures / `pytest_*` hooks (returning `(None, None)` if reached), while unused non-overriding fixture additions, comment-only edits, and docstring-only edits to existing `autouse` fixtures or `def pytest_*` hooks (when docstring stripping is allowed) remain filtered. Cross-`conftest.py` autouse, hook, and dynamic-fixture traversal separates cross-module pytest fixture edges from module-local Python symbol references (so same-named local helpers or globals in different conftest files do not collide, and non-fixture `pytest_*` hook arguments are not treated as fixtures), and fails closed to `(None, None)` whenever an opaque scope (unreadable/unparsable ancestor or plugin, dynamic/external `pytest_plugins`, star import — including an unchanged star import in the modified `conftest.py` — dynamic fixture `name=`, or factory-assigned fixture) or an unresolved `from ... import` (including unparsed `from ... import` fixture overrides) is reached by a scope entry point; built-in pytest fixtures are excluded only from undefined-fixture opacity (so overriding a built-in fixture like `tmp_path` or `monkeypatch` still triggers `(None, None)`). Removed and renamed `conftest.py` files match tests by their former (and destination) directory scopes
- Static in-repo `pytest_plugins` modules declared by `conftest.py` (resolved recursively) are indexed as fixture providers alongside `conftest.py` (including `autouse` fixture expansion for dependent tests, with `conftest.py` overrides taking precedence) and checked for both fixture usage (when loaded as plugins) and normal Python imports (direct, opaque, and transitive) when also imported by tests
- Fixture-provider precedence for test selection follows pytest's scope resolution: test class (with same-file MRO base classes merged) -> enclosing outer classes -> test file -> nearest ancestor `conftest.py` -> root `conftest.py` -> static `pytest_plugins`. Same-file base-class fixture merging applies only to bases defined in the same test module; cross-file base-class fixture inheritance is not resolved statically by the AST fixture index. Fixtures defined inside a test class are isolated to tests within that class (plus same-file base/enclosing test classes) instead of being visible module-wide. `pytest_plugins` fixture precedence follows plugin registration order (last-registered wins); when registration order is unknown, dynamic, or unparsable, all matching plugin providers are conservatively unioned. Star-imported fixture discovery (`from provider import *`) honors a static literal module `__all__` (including `_`-prefixed names) and fails closed conservatively when the export list is dynamic/unknown (even for fixtureless tests); aliased imported fixtures (`from provider import original as exported`) register under the local conftest binding unless decorated with an explicit `@pytest.fixture(name=...)`. Module-level and class-defined `autouse=True` fixtures in the test file itself also auto-apply to tests in their scope, expanding their dependency lists (including for fixtureless tests)
- Signal is `(None, None)` — flag every depending test — whenever the change cannot be classified: neither revision parses, or the change includes a structural module-level edit (`pytest_plugins` edits/deletions, star imports, attribute/subscript/unpacking assignments, cross-symbol top-level statement reordering, or added/modified/deleted non-definition executable module-level statements such as plugin registration calls — including when one revision is unavailable and the other contains structural statements; non-leading bare string-literal statements at `index >= 1` and safe top-level `if TYPE_CHECKING:` blocks proven inert by `_safe_type_checking_stmt_indices` are ignored as no-op statements in structural and cross-symbol ordering checks, while leading `index == 0` module docstrings remain governed by runtime-docstring stripping), which always returns `(None, None)` even alongside fixture edits. Other unattributed changes return `(None, None)` unconditionally when the base revision is unavailable or unparsable, and when the new revision is unavailable on a partial diff with missing diff content, uncovered deleted lines, or no modified fixtures or functions remaining (a new conftest revision that exists but fails to parse always returns `(None, None)`). AST-level comparison of top-level constants/classes, rebindings, and `import` / `from ... import` statements (including multi-line imports and removed `conftest.py` files) propagates changed or deleted bindings and referenced imports to referencing fixtures, and modified/removed `from ... import` re-exports to dependent fixtures (`modified_fixtures`), while ordinary (non-autouse, non-overriding) purely additive fixtures with standard blank lines and proven docstring-only or comment-only edits still return empty sets. On diff retrieval failure, structural checks (`pytest_plugins`, `autouse` fixtures, `pytest_*` hooks, and their transitive dependencies, structural module-level edits, or cross-symbol reordering) are evaluated on the parsed revision(s) first and return `(None, None)` when the new revision is unreadable/unparsable or structural changes cannot be ruled out; otherwise the non-structural diff-failure fallback flags every fixture and `from ... import` name of either revision plus any changed non-fixture bindings (returning `(None, None)` when both fallback sets are empty)

### Opaque conftest import narrowing:

- When a conftest opaquely imports a changed file (e.g., `from module import *` or re-exports), the analyzer performs symbol-level narrowing before flagging all tests
- Checks whether any fixture in the conftest calls or references a modified symbol (including constants, classes, and attributes, in bodies, decorators, and default arguments)
- Falls back to file-level flagging only when symbol-level analysis is inconclusive

### Transitive pathway narrowing:

- Applies 1-hop and 2-hop transitive narrowing (`caller → intermediate [→ hop2] → changed_file`, via `_evaluate_hop2_candidates`) with reachable downstream symbol-checked traversal for both conftest pathways (`_check_conftest_pathway`) and test-file transitive dependencies (`_check_test_transitive_pathway`): shallow unaffected imports do not clear deeper affected paths — all reachable routes to `changed_file` must be resolved or ruled out, and any affected or unresolvable deeper route (as well as unnarrowable direct opaque test-file imports, unreadable/unparsable intermediates, or unresolvable pathways) selects the test conservatively. When a changed file has no shallow 2-hop route, deep reachability (`depth >= 3`) is decided by `_is_target_reachable_from_seeds` — a per-seed import-closure BFS memoized in `depth3_path_cache` (each unique seed module is walked once per pinned revision, failing closed on unreadable/unparsable visited modules) — run from the test's direct imports and from its in-scope `conftest.py`/plugin seeds; a deep-reachable `changed_file` re-runs `_check_test_transitive_pathway` with `require_shallow_path=False` (no shallow-route fail-closed) and the conftest pathway — which analyzes `pytest_*` hooks and `autouse` fixtures in `conftest.py` — with `fallback_if_unresolved=True`
- Evaluates both symbol and opaque hops across 1-hop and 2-hop conftest and test-file pathways (even when the same `conftest.py` also directly imports an unmodified symbol from `changed_file`), narrowing the symbols imported by `conftest.py` or `test_file` through each intermediate (`intermediate` and, for 2-hop paths, `hop2`) to symbols that actually reach the overlapping modified symbols in `changed_file` (via intra-module caller/reference expansion, cached per run) before checking fixture usage or test impact
- **Bare-module attribute narrowing** (`_resolve_intermediate_accessed_symbols`): clean top-level bare-module imports of non-package modules (`import pkg.mod [as alias]`, `from pkg import mod [as alias]`) with at least one direct `<alias>.<attr>` load and no dynamic, escaped, dunder, or ancestor-package alias usage are resolved to their accessed `<attr>` names instead of triggering whole-module fallback. Opaque-importing conftests require **both hops** (`conftest → intermediate` and `intermediate → changed_file`) to resolve cleanly without alias-root re-export or shared ancestor-package access (and pass import-time/fixture checks), whereas direct opaque test-file imports only require the `test → intermediate` hop to resolve to clean bare-module `<alias>.<attr>` reads (and then apply normal symbol/bounded hop-2 narrowing to `changed_file`) — otherwise they fail closed alongside re-exported aliases (e.g. `__all__`), `import *`, package `__init__.py` targets, and zero-access side-effect imports. Ancestor-package checks fail closed when a caller actually binds an ancestor package root (`import pkg`, `import pkg as alias`, `from parent import pkg`, `from pkg import *`, relative/nested ancestor imports, or unaliased dotted `import pkg.other` with unsafe/shared-prefix root usage), whereas submodule imports that do not bind the ancestor package (such as `from pkg import other` or `import pkg.other as alias`) do not trigger false ancestor-package failures
- **Whole-module fail-closed** (retaining all imported symbols from the intermediate module): triggers when the intermediate file is unreadable/unparsable, uses star or unnarrowable opaque imports of `changed_file`, imports a submodule of a modified package `__init__.py`, uses relative `from .` imports, has conditional or structural `from <changed_file> import ...` statements, has unmapped overlapping symbols, or executes import-time side effects referencing affected symbols (in structural statements, top-level non-pure assignments, decorators, defaults, annotations, or class bases/bodies)
- **Per-symbol fail-closed** (retaining only the affected bound names while unrelated plain top-level definitions remain narrowed, except those preceding a non-`changed_file` star import): triggers for dynamic, control-flow, or unpacking bindings, and for a non-`changed_file` star import (`from other import *`), which clears all definitions appearing *before* the star import from proven-safe names because the star import can shadow them (so fixtures referencing those earlier definitions can still be flagged)

### Symbol extraction from diffs:

- Decorator lines are included in symbol line ranges, so marker-only changes (e.g., adding `@pytest.mark.polarion`) correctly map to the decorated function or class
- Pure-deletion hunks extract deleted `def`/`class` names for symbol-level narrowing instead of triggering a conservative full-file fallback
- Intra-module caller expansion transitively propagates modified and removed definitions to same-module callers and references — covering top-level functions, classes/methods (routing direct and transitively reached dunder methods as well as method decorators, type parameters, non-pure defaults, and non-pure annotations to whole-class impact, with member narrowing when safe), assignments (including unpacking, attribute/subscript mutations, annotated, and augmented assignments), PEP 695 `type` aliases, and definitions inside top-level `if`/`try`/`with`/`for` blocks (respecting local shadowing and `global` unmasking) — while excluding newly added symbols and unchanged re-imported bindings whose surrounding non-import top-level statement partition is preserved. Module-level `__getattr__` (PEP 562) enables dynamic caller selection: deletion-only edits inside `__getattr__` or its same-module helpers propagate the modification to `__getattr__` (via `_module_getattr_behaviorally_changed` / `_collect_deletion_modified_symbols`), and once `__getattr__` is modified, only attribute accesses outside `static_defined_symbols` — the intersection of unconditional static top-level bindings across both revisions, excluding `del`'d, conditional, `global`-declared, and module-namespace-dict-removed names (e.g. `globals().pop(...)`) — remain narrowable, failing closed on all accessed attributes when static bindings are unavailable

### AST behavioral-equivalence filtering:

- Before a change is reported, the merge base and new versions are parsed and compared with `ast.dump(include_attributes=False)`, which drops line/column numbers
- This applies at every level: whole modified files, top-level symbols, class members, and conftest fixtures/functions
- Comment-only, blank-line-only, formatting-only, safe top-level `if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:` block edits (without `else:`/`elif:` and without rebinding/aliasing `TYPE_CHECKING` or `typing`), and strippable docstring-only edits (when docstring stripping is allowed; see below) are therefore filtered out as non-behavioral. An unchanged `if TYPE_CHECKING:` guard with an `else:`/`elif:` branch (e.g., with only a comment edit) is still filtered as non-behavioral by whole-module AST equality; conservative fallback triggers when the base version is unavailable, when an unsafe `if TYPE_CHECKING:` guard (one with an `else:`/`elif:` branch or `TYPE_CHECKING`/`typing` rebinding/aliasing) has a behavioral change, or when a guard's safety status flips between inert and executable. Guard safety (`_safe_type_checking_stmt_indices`) additionally fails closed on module-namespace dict mutations (`globals()`, module-level 0-arg `vars()`/`locals()` — including `|=` and subscript/`update`/`pop`/`clear` mutations, escaped namespace dicts, and `exec(...)`) and on `sys.modules` interference — via chained `*.sys` aliases, private `sys._*` attribute access such as `sys._getframe`, or `from sys import modules` / `from sys import _<private>` bindings (e.g. `from sys import _getframe`, aliased or not) (read-only public loads like `sys.platform` stay eligible); the qualifying `TYPE_CHECKING` / `typing` import must additionally be an earlier top-level import in the same module body — an import inside a `try:` (or any other nested/conditional block), or one appearing after the guard, does not qualify, so behavioral edits inside that guard (or a change in the guard's safety status, such as moving the qualifying import in or out of the `try:`) trigger the conservative fallback, while comment-only or other non-behavioral edits inside the guard may still be filtered by whole-module AST equality
- Docstring stripping is decided once per file and is automatically disabled when either version of the changed file — or any dependent module (a marked test file depending on the changed file, or a file in its dependency tree) — references `__doc__`, `__dict__`, `getdoc`, `get_docstring`, `doctest`, `pydoc`, `wraps`, `update_wrapper`, `vars`, or `help` (aliased imports included); dependent-module runtime-docstring inspection runs lazily (only when a docstring actually changed in the modified file) and reads dependent modules at the pinned revision without ever reading the local working-tree copy: in local mode via `git show` at the pinned `HEAD` commit SHA; in PR `--checkout` mode (once local `HEAD == pr_head_ref` is verified), unchanged dependent modules via `git show <pr_head_ref>:<path>` (zero GitHub API calls), while changed dependent modules and remote (`--no-checkout`) PR runs fetch at `pr_head_ref` via the GitHub Contents API — treating HTTP 404 / verified-commit missing-path errors as absent and failing closed (disabling docstring stripping) on other read, git, or parse errors, while comment-only and formatting-only edits remain filtered
- When docstring stripping is disabled and a runtime-observable docstring changes, fallback scope depends on where runtime docstring usage occurs: for modules that read docstrings themselves, any module, class, or function docstring change triggers file-level fallback across direct importers, self-modifying test files, and conftest pathways so consumers reading `__doc__`-derived values are not skipped; when stripping is disabled externally (by dependent-module inspection), only leading module docstring changes or unattributed changed docstring scopes trigger file-level fallback, while unambiguous top-level class/function docstring edits and deletions stay attributed to `modified_symbols` for symbol-level narrowing
- Decorators (including pytest markers), non-docstring string literals and any executable change remain behavioral
- Falls back conservatively (nothing filtered) when either file version is unavailable or unparsable:
  - the merge-base source (`_fetch_old_file_source`) — fetched via the GitHub Contents API in PR mode (`--repo`/`--pr`, including `--checkout`) without falling back to the local working tree, or via `git show` against the pinned merge-base commit SHA in local mode (`--base`)
  - the new-version source (`_read_new_file_source`) and dependent-module runtime-docstring reads:
    - in PR mode (`--repo`/`--pr`, including `--checkout`), `_read_new_file_source` fetches changed files via the GitHub Contents API at `pr_head_ref` (returning `None` / nothing filtered when `pr_head_ref` is missing or the fetch fails, without falling back to the local working tree)
    - for dependent-module runtime-docstring reads in `--checkout` mode (once local `HEAD == pr_head_ref` is verified), unchanged dependent modules are read locally via `git show <pr_head_ref>:<path>` (counting zero GitHub API calls)
    - changed dependent modules and remote (`--no-checkout`) PR runs fetch via the GitHub Contents API (treating HTTP 404 / verified-commit missing-path as absent, and failing closed on other errors); neither path reads the local working-tree copy
    - in local mode (`--base`), both `HEAD` (failing nonzero if `HEAD` cannot be resolved) and the merge base are resolved and pinned once to single commit SHAs for changed-file/patch diffs and `git show <sha>:<path>` source-comparison reads — with the merge-base pinning guaranteed only when the initial `git merge-base` lookup in `run_local_mode` succeeds: if that lookup fails, `run_local_mode` falls back to `args.base` itself (a branch name, not a pinned SHA), and later steps (changed-file discovery in `get_changed_files`, `analyze_impact`'s own merge-base re-resolution, and old-revision resolution in `_fetch_old_file_source`) resolve that branch name independently at their own moment, so a concurrent update of the base branch can desync changed-file discovery from impact analysis. `run_local_mode` verifies at the end of analysis via `_verify_local_head_unchanged` that local `HEAD` did not drift mid-run (failing nonzero if it changed or cannot be re-verified) — a stability check that verifies only `HEAD`, not the base branch; however, test discovery (`pytest --collect-only` / `--setup-plan` or AST fallback) and dependency analysis read working-tree files, so a clean working tree matching `HEAD` is required when analyzing a committed revision. Local mode also infers `"added"` and `"removed"` file status from pre-hunk unified-diff headers (`--- /dev/null`, `+++ /dev/null`, `new file mode`, `deleted file mode`) so newly added and deleted files match PR-mode classification (avoiding false `has_runtime_docstring_change` on newly added files), and runs `git diff --find-renames -z --name-status` between the pinned SHAs to populate `renamed`/`added`/`removed` test-file statuses and each renamed test file's previous path — used to fail closed on cross-directory moves (including added test files matching a deleted test file in another directory, conservatively treated as cross-directory moves even when git rename detection cannot pair them) and to diff same-directory renames via `git diff --find-renames` across the previous and current paths
- In PR mode, both PR head and base SHAs (`pr_head_ref` and `pr_base_ref`) are fetched and verified before and after patch prefetch — with `pr_base_ref` forwarded to merge-base resolution — and `_prefetch_pr_diffs` verifies each entry's `contents_url` `?ref=` against the PR head SHA where present (excluding removed files, for which GitHub serves the base ref, and entries lacking a `contents_url` ref) alongside verifying the prefetched changed-file list against the list used for source reads (and in `--checkout` mode, local checkout `HEAD` is verified against the pinned `pr_head_ref`), with three distinct mismatch outcomes:
  - In `--checkout` mode, when local checkout `HEAD` differs from (or cannot be resolved against) the pinned `pr_head_ref`, `analyze_impact` raises `AnalyzerGitError` (`run_github_mode` exits nonzero)
  - When PR head or base drift (PR retargeting) or incomplete pagination occurs during patch prefetch (`_prefetch_pr_diffs`), analysis retries once and fails closed if the condition persists — flagging all marked tests unconditionally while preserving rename scopes from completed prefetch attempts (failed or mismatched prefetch attempts clear their rename map)
  - When the prefetched PR file list differs from the input `changed_files` list, analysis reconciles `changed_set`, falls back to file-level tracking across all pathways (including named conftest imports), and reports the reconciled sorted file set in `AnalysisResult.changed_files`
- The duplicate-definition fallback applies at symbol level, for a file that already has other behavioral changes: names bound more than once in a module or class are never dropped. A file whose whole normalized module AST is identical is filtered at whole-file scope, before any symbol-level ambiguity check runs
- Statement reordering stays conservative: top-level and class-member statements are compared only when shared statements keep their relative order and no unmatched executable statements exist (ignoring non-leading bare string-literal statements at `index >= 1` as no-op statements, strippable leading docstrings at `index == 0` governed by runtime-docstring stripping, safe top-level `if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:` blocks without `else:`/`elif:` and without rebinding/aliasing `TYPE_CHECKING` or `typing`, and unmatched definitions proven effect-free — undecorated functions whose defaults and annotations are purely literal or bare-name expressions, with no calls, subscripts, attribute chains, `|` operators, or builtin shadowing; added assignments and decorated definitions stay conservative); otherwise every candidate name remains flagged (including when an unsafe `if TYPE_CHECKING:` guard with an `else:`/`elif:` branch or `TYPE_CHECKING`/`typing`/`sys.modules` rebinding/aliasing (including chained `*.sys` aliases, private `sys._*` accesses like `sys._getframe`, and `from sys import modules` / `from sys import _<private>` bindings such as `from sys import _getframe`, aliased or not) has a behavioral change or undergoes a safety-status flip)
- Binding tracking counts every way a scope name can be bound or mutated, so a name touched by more than one statement — or by any statement that is not a single plain definition — is treated as ambiguous and remains flagged: imports (including a star import, which makes the whole scope ambiguous), multi-target and unpacking assignments, augmented assignments, `del`, `for`/`with`/`except ... as` targets, `match` capture patterns (`as`, `*rest`, `**rest`), walrus expressions (`:=`), and assignments nested in a control-flow body (`if`/`for`/`while`/`with`/`try`/`except`/`match`). A nested function, class or lambda body is its own scope and never shadows the outer name; a comprehension target stays local, but a `:=` inside one binds in the enclosing scope. Definitions whose definition-time expressions (defaults — including eager-call defaults that propagate changes from called definitions — decorators, annotations, or class bases/body) reference a changed earlier binding also remain flagged
- Class members are filtered *before* transitive expansion, so a docstring-only edit to a helper does not flag calling members

### Deletion and unmapped-line attribution:

- A changed new-file line that maps to no symbol is attributed, not treated as unattributed, under distinct rules for modified files (requiring a parsable base version) and newly added files (`file_status == "added"`, including local-mode status inferred from pre-hunk `--- /dev/null` or `new file mode` diff headers):
  - on modified files with a parsable base version, added standalone comments, verified non-token blank lines (outside multi-line string literals, f-strings, and t-strings), and lines inside safe top-level `if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:` blocks (without `else:`/`elif:` and without rebinding/aliasing `TYPE_CHECKING` or `typing`) are attributed cleanly even if docstrings are read at runtime (`__doc__`, etc.); a line in the new leading module docstring additionally requires docstring stripping to be enabled (not read at runtime by the changed file or dependent modules) — when docstrings are in use, only this leading-docstring exemption is disabled while standalone comments, verified non-token blank lines, and safe `if TYPE_CHECKING:` blocks remain attributed
  - without a parsable base version on non-added files — or when an unsafe `if TYPE_CHECKING:` guard (with an `else:`/`elif:` branch or `TYPE_CHECKING`/`typing` rebinding/aliasing, module-namespace dict mutation, or `sys.modules`/`sys`-alias interference) has a behavioral change or a guard's safety status flips between inert and executable — these fail closed conservatively (an unchanged `else:`/`elif:` guard with only a comment or formatting edit is still filtered as non-behavioral by whole-module AST equality)
  - on newly added files (`file_status == "added"`), standalone comments, leading module docstrings (even when `strip_docstrings` is `False`), non-star imports, bare string literals, pure `if TYPE_CHECKING:` guards (without `else` and containing only safe statements or `pass`), and blank lines not sharing a line with an unsafe top-level statement are attributed without setting `has_unattributed_changes = True`; star imports, semicolon-chained executable statements, and other executable/structural module-level code stay conservative
- Standalone comment lines and verified non-token blank lines are identified lexically with `tokenize`, so a `#` or blank line inside a multi-line string literal, f-string, t-string, or runtime-read docstring is never mistaken for a standalone comment or non-token blank line. A module docstring sharing its line with another statement (e.g. `"""doc"""; setup()`) is not exempted, and for module-scope comments the exemption covers the added new-file line only: replacing a comment still leaves its deleted base line unattributed unless that base line sat inside a changed or behaviourally unchanged symbol, or in the base leading module docstring (whereas verified non-token blank lines and safe top-level `if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:` blocks are attributed cleanly for both additions and deletions when the base version is parsable)
- A deleted line is attributed when the base version places it inside a symbol that also changed on the new side, inside a symbol proven behaviorally unchanged (so the deleted line held only a docstring, comment or blank line), or when the parsable base version identifies it as a verified non-token blank line (outside multi-line string literals, f-strings, and t-strings) or part of a safe top-level `if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:` block (without `else:`/`elif:` and without rebinding/aliasing `TYPE_CHECKING` or `typing`) — this is how comments, docstrings, blank lines, and safe `if TYPE_CHECKING:` blocks beside a real edit stay attributed
- A deleted module-level import whose bound names can be parsed is attributed: its names become removal symbols, so an import edit does not set `has_unattributed_changes`. A deleted star import, or an import line that cannot be parsed (e.g. unbalanced parentheses), stays unattributed. A deletion that maps to no changed new-file line (other than an attributed base blank line, safe `if TYPE_CHECKING:` block, or strippable leading module docstring), or whose base version is unavailable, also sets it
- Pure-deletion diffs follow the same rules and also attribute verified non-token blank lines, safe top-level `if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:` blocks, and lines of the base version's leading module docstring (when docstrings may be stripped) from the parsable base version, failing closed when the base version is unavailable

### Safe-line heuristic:

- A changed new-file line outside every symbol is not silently dropped: attributed lines — standalone comments, verified non-token blank lines, safe top-level `if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:` blocks, and strippable leading module docstrings on modified files with a parsable base version, plus the newly added file safe lines listed above — do not set `has_unattributed_changes`; other recognized safe patterns are reported as unattributed via `has_unattributed_changes`, and any other unmapped executable line falls back to file-level dependency tracking
- Recognized safe patterns (for non-added files when unattributed — e.g. without a parsable base version, or outside the attribution rules above): blank lines (when unverified or no base version is available), comment lines (when no base version is available on a non-added file), decorator lines (`@`), bare string-literal lines, a closing `)`, unattributed `if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:` guards (e.g. without a parsable base, with an `else:`/`elif:` branch, or with `TYPE_CHECKING`/`typing` rebinding/aliasing), `__all__` assignments, and import continuation lines (a trailing-comma identifier such as `TIMEOUT_2MIN,`) — generic closing brackets are *not* included

**Note:** Infrastructure (utilities/, libs/) and conftest.py changes only trigger marked tests if they are actually imported/used by a marked test. Blanket rules that triggered on ANY infrastructure or conftest change have been removed to reduce false positives.

## Installation / Requirements

- Uses the repo's requirements

## Usage Examples

### Local Mode

`--base` is required in local mode — pass the branch the work targets. There is no
default: diffing against `main` from a release-branch checkout (e.g. `cnv-5.0`)
reports the whole branch divergence as affected dependencies.

Analyze the current branch against the branch it targets:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py --base origin/main
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py --base origin/cnv-5.0
```

Analyze specific files (the base is still needed to diff each file's symbols):
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py --base origin/main \
  --files path/to/file1.py path/to/file2.py
```

### GitHub PR Mode

Most common for CI:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --repo owner/repo --pr 123
```

With explicit token:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --repo owner/repo --pr 123 --github-token ghp_xxx
```

With checkout (for CI without pre-checkout):
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --repo owner/repo --pr 123 --checkout
```

### Marker Expressions

Single marker:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --base origin/main --markers smoke
```

AND logic:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --base origin/main --markers "smoke and tier2"
```

OR logic:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --base origin/main --markers "smoke or gating"
```

NOT logic:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --base origin/main --markers "gating and not ipv4"
```

Complex expressions:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --base origin/main --markers "(tier2 or tier3) and not gpu"
```

### Output Formats

JSON for CI consumption:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --base origin/main --output json
```

Write output to directory (for CI artifacts):
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --base origin/main --output json --output-dir /tmp/results
```

Enable verbose logging:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --base origin/main --verbose
```

## Running in Container

When using the openshift-virtualization-tests container image:

```bash
podman run -v "$(pwd)":/mnt/host:Z \
  quay.io/openshift-cnv/openshift-virtualization-tests \
  uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --repo owner/repo --pr 123
```

## Output Formats

### Markdown (default)

Human-readable summary:

```markdown
## Test Execution Plan

**Run tests with marker expression `smoke`: true**

**Reason:** Changes affect 3 test(s) with marker expression: smoke

### Affected tests with marker expression `smoke`:
- `tests/virt/test_vm.py::test_create`
  - Test file: `tests/virt/test_vm.py`
  - Dependencies affected: 1
    - `utilities/virt.py`

**Total tests with marker expression `smoke`:** 20
**Changed files:** 1
```

### JSON

Machine-readable for CI:

```json
{
  "should_run_tests": true,
  "reason": "Changes affect 3 test(s) with marker expression: smoke",
  "marker_expression": "smoke",
  "affected_tests": [
    {
      "node_id": "tests/virt/test_vm.py::test_create",
      "test_name": "test_create",
      "test_file": "tests/virt/test_vm.py",
      "dependencies": ["utilities/virt.py"]
    }
  ],
  "total_tests": 20,
  "changed_files": ["utilities/virt.py"]
}
```

## CI Integration

### Using Shell Script Wrapper

The included `example_ci_integration.sh` provides a complete CI integration example:

```bash
./scripts/test_analyzer/example_ci_integration.sh --markers smoke
```

This script:
- Runs the analyzer with JSON output
- Parses the decision
- Sets environment variable: `TESTS_REQUIRED=true/false`
- Displays affected tests
- Exits with appropriate status code

### Manual CI Integration

Example Jenkins/GitHub Actions workflow:

```bash
# Run analyzer
RESULT=$(uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --repo $REPO --pr $PR_NUMBER --output json)

# Parse decision
SHOULD_RUN=$(echo "$RESULT" | jq -r '.should_run_tests')

if [ "$SHOULD_RUN" = "true" ]; then
  echo "Running smoke tests..."
  uv run pytest -m smoke
else
  echo "Skipping smoke tests (no dependencies affected)"
fi
```

### External Reporting

Report decision to Jenkins input step:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --repo owner/repo --pr 123 \
  --report-url "https://jenkins.example.com/job/smoke/buildWithParameters" \
  --report-format form \
  --report-token "$JENKINS_TOKEN"
```

Report to webhook with JSON:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --repo owner/repo --pr 123 \
  --report-url "https://webhook.example.com/smoke-decision" \
  --report-format json \
  --report-header "X-Custom-Header: value"
```

Supported formats:
- **json**: POST request with JSON body (default)
- **form**: POST request with form-encoded data
- **query**: GET request with query parameters

## Tools Included

### 1. pytest_marker_analyzer.py

Main analyzer tool for determining if tests should run.

**Features:**
- Pytest marker expression support (AND, OR, NOT logic)
- Local git mode and GitHub PR mode
- Smart conftest.py fixture-level analysis
- Transitive dependency tracking
- JSON and Markdown output formats

### 2. example_ci_integration.sh

Shell wrapper for CI integration.

**Usage:**
```bash
./scripts/test_analyzer/example_ci_integration.sh --markers smoke
./scripts/test_analyzer/example_ci_integration.sh \
  --markers "smoke and sanity"
./scripts/test_analyzer/example_ci_integration.sh --help
```

**Features:**
- Validates JSON output
- Sets TESTS_REQUIRED environment variable
- Displays affected tests
- Color-coded output
- Graceful fallback without jq

## Security Features

- **Strict repo name validation** - Prevents command injection
- **Token sent in headers, redacted from logs** - GitHub API requests pass the token in Authorization headers; clone URL credentials and raw tokens are redacted as `<redacted>` in logged error/warning messages
- **Symlink validation** - Prevents path traversal
- **Response size limits** - Prevents memory exhaustion
- **Timeouts on all subprocess calls** - Prevents hangs

## GitHub API Integration

When analyzing PRs (`--repo`/`--pr`, including `--checkout`):

- Uses GitHub API to fetch PR file diffs instead of local git
- `--no-checkout` only skips the automatic git checkout (PR diffs/sources still come from the GitHub API); it does not remove the need for a local source tree matching the PR head in the current working directory — test discovery (`pytest` collection / AST fallback) still reads the local directory, so new or modified PR tests are missed if the local tree is on `main`; without a matching local checkout, use the default `--checkout` mode
- Fetches merge-base (`_fetch_old_file_source`) and PR-head (`_read_new_file_source` at `pr_head_ref`, plus changed dependent modules and, in `--no-checkout` runs, unchanged dependent modules) contents via the GitHub Contents API without falling back to the local working tree for the AST behavioral comparison. In `--checkout` mode (once local `HEAD == pr_head_ref` is verified), ancestor `conftest.py` and statically resolved in-repo `pytest_plugins` reads as well as unchanged dependent-module runtime-docstring reads use `git show <pr_head_ref>:<path>` locally (counting zero GitHub API calls), while changed dependent modules and remote (`--no-checkout`) PR runs fetch via the GitHub Contents API (treating HTTP 404 / verified-commit missing-path as absent and failing closed on other errors; neither path reads the local working-tree copy). Local `--base` mode reads both merge-base and `HEAD` via `git show`; GitHub Contents API requests count toward API rate limits
- A changed conftest is analysed once per run and memoized, so `_extract_modified_items_from_conftest` fetches each version at most once and reuses the same text for fixture discovery, the `pytest_plugins` check and the behavioral filter
- Requires `GITHUB_TOKEN` for authentication and higher rate limits

Example:
```bash
export GITHUB_TOKEN=ghp_xxx
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --repo owner/repo --pr 123
```

## Advanced Options

### Work Directory Control

Use custom temporary directory:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --repo owner/repo --pr 123 --checkout \
  --work-dir /mnt/workspace/temp
```

Useful in Jenkins to use workspace directory instead of system temp.

### Output Directory

Write results to specific directory:
```bash
uv run python scripts/tests_analyzer/pytest_marker_analyzer.py \
  --base origin/main --output json --output-dir /tmp/results
```

Creates `marker_analysis.json` or `marker_analysis.md` in specified directory.

## Environment Variables

- `GITHUB_TOKEN` - GitHub API token for authentication
- `TESTS_REQUIRED` - Set by CI integration script (true/false)

## Exit Codes

- **0** - Success
- **1** - Error (analyzer failure, no tests found, invalid arguments)

## Contributing

When modifying the analyzer:

1. Test with various marker expressions
2. Verify fixture-level conftest.py analysis
3. Test both local and GitHub PR modes
4. Update tests if adding new features
5. Run comparison tool to validate against CodeRabbit

## License

See repository license.

## Related Documentation

- [pytest markers documentation](https://docs.pytest.org/en/stable/how-to/mark.html)
- [AST module documentation](https://docs.python.org/3/library/ast.html)
- [GitHub REST API](https://docs.github.com/en/rest)
- [uv documentation](https://github.com/astral-sh/uv)
