"""
Unit tests for pytest_marker_analyzer hierarchical symbol analysis.

Co-authored-by: Claude <noreply@anthropic.com>
"""

from __future__ import annotations

import argparse
import ast
import base64
import difflib
import json
import textwrap
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest
from pyhelper_utils.shell import run_command

from scripts.tests_analyzer.pytest_marker_analyzer import (
    _GIT_COMMIT_EXISTS_CACHE,
    _GITHUB_TREE_ENTRIES_CACHE,
    _OLD_REVISION_CACHE,
    GITHUB_API_MAX_PER_PAGE,
    AnalyzerGitError,
    AttributeAccessCollector,
    Fixture,
    FixtureDefinitionVisitor,
    ImportVisitor,
    MarkedTest,
    MarkerTestAnalyzer,
    SymbolClassification,
    _added_file_safe_and_unsafe_lines,
    _analyze_intermediate_narrowing,
    _analyze_intra_class_call_graph,
    _build_intra_class_call_graph,
    _build_line_to_symbol_map,
    _build_unambiguous_definition_nodes,
    _check_conftest_pathway,
    _check_test_impact,
    _collect_ancestor_conftest_fixtures,
    _collect_free_name_references,
    _collect_removal_symbols,
    _collect_test_attribute_accesses,
    _collect_test_function_calls,
    _compute_intermediate_proven_safe_names,
    _cross_symbol_order_changed,
    _definition_order_preserved,
    _dependent_modules_use_runtime_docstrings,
    _discover_static_pytest_plugin_paths,
    _drop_non_behavioral_conftest_items,
    _expand_intra_module_callers,
    _expand_modified_members_transitively,
    _extract_deleted_symbols_from_diff,
    _extract_file_imports,
    _extract_modified_items_from_conftest,
    _extract_modified_symbols,
    _extract_static_pytest_plugins,
    _fetch_file_at_ref_with_status,
    _fetch_merge_base_sha,
    _fetch_old_file_source,
    _file_uses_runtime_docstrings,
    _format_repo_relative_path,
    _get_diff_content,
    _get_modified_function_names,
    _has_structural_module_level_change,
    _infer_file_status_from_diff,
    _is_bare_string_statement,
    _is_fixture_decorator_standalone,
    _is_git_regular_file_entry,
    _is_github_regular_file_entry,
    _is_safe_added_statement,
    _iter_diff_statements,
    _module_docstring_range,
    _narrow_intermediate_affected_symbols,
    _nodes_behaviorally_equal,
    _non_behavioral_class_members,
    _parse_diff_for_functions,
    _prefetch_pr_diffs,
    _read_intermediate_source,
    _read_new_file_source,
    _read_pinned_repo_file_with_status,
    _resolve_local_head_sha,
    _resolve_visitor_symbol_imports,
    _scope_entry_depends_on_items,
    _statement_skeleton,
    _unchanged_import_binding_names,
    get_pr_file_diff,
    main,
    run_github_mode,
    run_local_mode,
)
from scripts.tests_analyzer.tests.utils import (
    build_analyzer_in_git_repo,
    build_json_response,
    build_pr_files_response,
    commit_repo_files,
    create_feature_commit,
    extract_conftest_from_git_repo,
    init_git_repo,
    remove_repo_file_on_branch,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from pytest import CaptureFixture

# A (changed file, marked test, classification cache) conftest pathway.
Pathway = tuple[Path, MarkedTest, dict[Path, SymbolClassification | None]]


@pytest.fixture(autouse=True)
def isolated_revision_cache() -> Iterator[None]:
    """Isolate cached merge-base revisions, GitHub tree entries, and commit checks between tests."""
    _OLD_REVISION_CACHE.clear()
    _GITHUB_TREE_ENTRIES_CACHE.clear()
    _GIT_COMMIT_EXISTS_CACHE.clear()
    yield
    _OLD_REVISION_CACHE.clear()
    _GITHUB_TREE_ENTRIES_CACHE.clear()
    _GIT_COMMIT_EXISTS_CACHE.clear()


@pytest.fixture()
def git_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Initialize a clean temporary git repository on branch main."""
    for variable in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
    ):
        monkeypatch.delenv(name=variable, raising=False)
    return init_git_repo(repo_path=tmp_path)


class TestBuildLineToSymbolMap:
    def test_top_level_function(self):
        source = textwrap.dedent("""\
            def hello():
                pass
        """)
        symbol_map = _build_line_to_symbol_map(source=source)
        names = [entry[2] for entry in symbol_map.top_level]
        assert "hello" in names

    def test_async_function(self):
        source = textwrap.dedent("""\
            async def async_hello():
                pass
        """)
        symbol_map = _build_line_to_symbol_map(source=source)
        names = [entry[2] for entry in symbol_map.top_level]
        assert "async_hello" in names

    def test_class_with_methods(self):
        source = textwrap.dedent("""\
            class MyClass:
                def method_a(self):
                    pass
                def method_b(self):
                    pass
        """)
        symbol_map = _build_line_to_symbol_map(source=source)
        top_level_names = [entry[2] for entry in symbol_map.top_level]
        assert "MyClass" in top_level_names
        assert "MyClass" in symbol_map.class_members
        member_info = symbol_map.class_members["MyClass"]
        assert "method_a" in member_info.members
        assert "method_b" in member_info.members

    def test_class_member_line_ranges(self):
        source = textwrap.dedent("""\
            class MyClass:
                def method_a(self):
                    x = 1
                    return x
                def method_b(self):
                    pass
        """)
        symbol_map = _build_line_to_symbol_map(source=source)
        member_info = symbol_map.class_members["MyClass"]
        start_a, end_a = member_info.members["method_a"]
        start_b, end_b = member_info.members["method_b"]
        assert start_a < end_a, "method_a should span multiple lines"
        assert start_b <= end_b, "method_b should have valid range"
        assert start_a < start_b, "method_a should come before method_b"

    def test_class_intra_call_graph(self):
        source = textwrap.dedent("""\
            class MyClass:
                def caller(self):
                    self.helper()
                def helper(self):
                    pass
        """)
        symbol_map = _build_line_to_symbol_map(source=source)
        member_info = symbol_map.class_members["MyClass"]
        assert "helper" in member_info.internal_calls["caller"]

    def test_module_level_assignment(self):
        source = "FOO = 42\n"
        symbol_map = _build_line_to_symbol_map(source=source)
        names = [entry[2] for entry in symbol_map.top_level]
        assert "FOO" in names

    def test_annotated_assignment(self):
        source = "FOO: int = 42\n"
        symbol_map = _build_line_to_symbol_map(source=source)
        names = [entry[2] for entry in symbol_map.top_level]
        assert "FOO" in names

    def test_empty_source(self):
        symbol_map = _build_line_to_symbol_map(source="")
        assert symbol_map.top_level == []
        assert symbol_map.class_members == {}

    def test_mixed_definitions(self):
        source = textwrap.dedent("""\
            FOO = 1

            def my_func():
                pass

            class MyClass:
                def method(self):
                    pass
        """)
        symbol_map = _build_line_to_symbol_map(source=source)
        names = [entry[2] for entry in symbol_map.top_level]
        assert "FOO" in names
        assert "my_func" in names
        assert "MyClass" in names
        assert "MyClass" in symbol_map.class_members

    def test_sorted_by_start_line(self):
        source = textwrap.dedent("""\
            def second_func():
                pass

            FOO = 1

            class MyClass:
                pass
        """)
        symbol_map = _build_line_to_symbol_map(source=source)
        start_lines = [entry[0] for entry in symbol_map.top_level]
        assert start_lines == sorted(start_lines), "top_level should be sorted by start line"


class TestBuildIntraClassCallGraph:
    def test_simple_self_call(self):
        source = textwrap.dedent("""\
            class MyClass:
                def method_a(self):
                    self.helper()
                def helper(self):
                    pass
        """)
        tree = ast.parse(source)
        class_node = tree.body[0]
        graph = _build_intra_class_call_graph(class_node=class_node)
        assert "helper" in graph["method_a"]

    def test_no_self_calls(self):
        source = textwrap.dedent("""\
            class MyClass:
                def method_a(self):
                    print("hello")
        """)
        tree = ast.parse(source)
        class_node = tree.body[0]
        graph = _build_intra_class_call_graph(class_node=class_node)
        assert graph["method_a"] == set()

    def test_multiple_callees(self):
        source = textwrap.dedent("""\
            class MyClass:
                def method_a(self):
                    self.helper_one()
                    self.helper_two()
                def helper_one(self):
                    pass
                def helper_two(self):
                    pass
        """)
        tree = ast.parse(source)
        class_node = tree.body[0]
        graph = _build_intra_class_call_graph(class_node=class_node)
        assert graph["method_a"] == {"helper_one", "helper_two"}

    def test_nested_self_call(self):
        source = textwrap.dedent("""\
            class MyClass:
                def method_a(self):
                    if True:
                        for i in range(10):
                            self.helper()
                def helper(self):
                    pass
        """)
        tree = ast.parse(source)
        class_node = tree.body[0]
        graph = _build_intra_class_call_graph(class_node=class_node)
        assert "helper" in graph["method_a"]

    def test_non_self_call_ignored(self):
        source = textwrap.dedent("""\
            class MyClass:
                def method_a(self):
                    other.method()
                    obj.do_thing()
        """)
        tree = ast.parse(source)
        class_node = tree.body[0]
        graph = _build_intra_class_call_graph(class_node=class_node)
        assert graph["method_a"] == set()


class TestExpandModifiedMembersTransitively:
    def test_no_expansion_needed(self):
        directly_modified = {"lonely_method"}
        internal_calls = {
            "other_method": {"unrelated"},
        }
        result = _expand_modified_members_transitively(
            directly_modified=directly_modified,
            internal_calls=internal_calls,
        )
        assert result == {"lonely_method"}

    def test_single_transitive_caller(self):
        directly_modified = {"helper"}
        internal_calls = {
            "caller": {"helper"},
            "helper": set(),
        }
        result = _expand_modified_members_transitively(
            directly_modified=directly_modified,
            internal_calls=internal_calls,
        )
        assert result == {"caller", "helper"}

    def test_chain_expansion(self):
        directly_modified = {"leaf"}
        internal_calls = {
            "top": {"middle"},
            "middle": {"leaf"},
            "leaf": set(),
        }
        result = _expand_modified_members_transitively(
            directly_modified=directly_modified,
            internal_calls=internal_calls,
        )
        assert result == {"top", "middle", "leaf"}

    def test_diamond_expansion(self):
        directly_modified = {"target"}
        internal_calls = {
            "caller_a": {"target"},
            "caller_b": {"target"},
            "target": set(),
        }
        result = _expand_modified_members_transitively(
            directly_modified=directly_modified,
            internal_calls=internal_calls,
        )
        assert result == {"caller_a", "caller_b", "target"}

    def test_empty_modified(self):
        internal_calls = {
            "method_a": {"method_b"},
            "method_b": set(),
        }
        result = _expand_modified_members_transitively(
            directly_modified=set(),
            internal_calls=internal_calls,
        )
        assert result == set()

    def test_cycle_handling(self):
        directly_modified = {"method_a"}
        internal_calls = {
            "method_a": {"method_b"},
            "method_b": {"method_a"},
        }
        result = _expand_modified_members_transitively(
            directly_modified=directly_modified,
            internal_calls=internal_calls,
        )
        assert result == {"method_a", "method_b"}


class TestAttributeAccessCollector:
    def test_simple_attribute(self):
        source = "obj.attr"
        tree = ast.parse(source)
        collector = AttributeAccessCollector()
        collector.visit(node=tree)
        assert "attr" in collector.accessed_attrs

    def test_multiple_attributes(self):
        source = textwrap.dedent("""\
            obj.x
            obj.y
        """)
        tree = ast.parse(source)
        collector = AttributeAccessCollector()
        collector.visit(node=tree)
        assert collector.accessed_attrs == {"x", "y"}

    def test_getattr_sets_dynamic(self):
        source = 'getattr(obj, "x")'
        tree = ast.parse(source)
        collector = AttributeAccessCollector()
        collector.visit(node=tree)
        assert collector.has_dynamic_access is True

    def test_setattr_sets_dynamic(self):
        source = 'setattr(obj, "x", value)'
        tree = ast.parse(source)
        collector = AttributeAccessCollector()
        collector.visit(node=tree)
        assert collector.has_dynamic_access is True

    def test_delattr_sets_dynamic(self):
        source = 'delattr(obj, "x")'
        tree = ast.parse(source)
        collector = AttributeAccessCollector()
        collector.visit(node=tree)
        assert collector.has_dynamic_access is True

    def test_no_dynamic_access(self):
        source = "obj.normal_attr"
        tree = ast.parse(source)
        collector = AttributeAccessCollector()
        collector.visit(node=tree)
        assert collector.has_dynamic_access is False

    def test_method_call_attribute(self):
        source = "obj.method()"
        tree = ast.parse(source)
        collector = AttributeAccessCollector()
        collector.visit(node=tree)
        assert "method" in collector.accessed_attrs

    def test_chained_attribute(self):
        source = "obj.a.b.c"
        tree = ast.parse(source)
        collector = AttributeAccessCollector()
        collector.visit(node=tree)
        assert {"a", "b", "c"} == collector.accessed_attrs


class TestCollectTestAttributeAccesses:
    def test_simple_test_function(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_foo(vm):
                vm.start()
                vm.stop()
        """)
        )
        result = _collect_test_attribute_accesses(
            test_file=test_file,
            test_name="test_foo",
        )
        assert result is not None
        assert "start" in result
        assert "stop" in result

    def test_class_based_test(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            class TestVM:
                def test_boot(self, vm):
                    vm.start()

            class TestOther:
                def test_boot(self, svc):
                    svc.restart()
        """)
        )
        result = _collect_test_attribute_accesses(
            test_file=test_file,
            test_name="TestVM::test_boot",
        )
        assert result is not None
        assert "start" in result
        assert "restart" not in result

    def test_parametrized_name_stripped(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_foo(vm):
                vm.migrate()
        """)
        )
        result = _collect_test_attribute_accesses(
            test_file=test_file,
            test_name="test_foo[param1]",
        )
        assert result is not None
        assert "migrate" in result

    def test_class_parametrized_stripped(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            class TestVM:
                def test_boot(self, vm):
                    vm.start()
        """)
        )
        result = _collect_test_attribute_accesses(
            test_file=test_file,
            test_name="TestVM::test_boot[linux-fedora]",
        )
        assert result is not None
        assert "start" in result

    def test_dynamic_access_returns_none(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_dynamic(vm):
                getattr(vm, "start")()
        """)
        )
        result = _collect_test_attribute_accesses(
            test_file=test_file,
            test_name="test_dynamic",
        )
        assert result is None

    def test_constructor_adds_init(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_create(ns):
                vm = VirtualMachine()
                vm.start()
        """)
        )
        result = _collect_test_attribute_accesses(
            test_file=test_file,
            test_name="test_create",
        )
        assert result is not None
        assert "__init__" in result

    def test_nonexistent_test_returns_none(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_existing(vm):
                vm.start()
        """)
        )
        result = _collect_test_attribute_accesses(
            test_file=test_file,
            test_name="test_nonexistent",
        )
        assert result is None

    def test_invalid_syntax_returns_none(self, tmp_path: Path):
        test_file = tmp_path / "test_bad.py"
        test_file.write_text("def broken(:\n")
        result = _collect_test_attribute_accesses(
            test_file=test_file,
            test_name="broken",
        )
        assert result is None


class TestCollectTestFunctionCalls:
    def test_simple_function_call(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_calls():
                foo()
        """)
        )
        result = _collect_test_function_calls(
            test_file=test_file,
            test_name="test_calls",
        )
        assert result is not None
        assert "foo" in result

    def test_method_call(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_method(obj):
                obj.bar()
        """)
        )
        result = _collect_test_function_calls(
            test_file=test_file,
            test_name="test_method",
        )
        assert result is not None
        assert "bar" in result

    def test_class_based_test(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            class TestSuite:
                def test_inner(self):
                    helper()

            def test_inner():
                other_func()
        """)
        )
        result = _collect_test_function_calls(
            test_file=test_file,
            test_name="TestSuite::test_inner",
        )
        assert result is not None
        assert "helper" in result
        assert "other_func" not in result

    def test_parametrized_name_stripped(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_param():
                do_work()
        """)
        )
        result = _collect_test_function_calls(
            test_file=test_file,
            test_name="test_param[case-1]",
        )
        assert result is not None
        assert "do_work" in result

    def test_nonexistent_returns_none(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_real():
                pass
        """)
        )
        result = _collect_test_function_calls(
            test_file=test_file,
            test_name="test_ghost",
        )
        assert result is None

    def test_multiple_calls(self, tmp_path: Path):
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            textwrap.dedent("""\
            def test_multi():
                alpha()
                beta()
                obj.gamma()
        """)
        )
        result = _collect_test_function_calls(
            test_file=test_file,
            test_name="test_multi",
        )
        assert result is not None
        assert {"alpha", "beta", "gamma"}.issubset(result)

    @pytest.mark.parametrize(
        argnames=("statement", "expected_symbols"),
        argvalues=[
            pytest.param("helper.__doc__", {"helper", "__doc__"}, id="direct-dunder-doc"),
            pytest.param("inspect.getdoc(helper)", {"inspect", "getdoc", "helper"}, id="inspect-getdoc-arg"),
            pytest.param("utils.helper.__doc__", {"utils", "helper", "__doc__"}, id="module-qualified-dunder-doc"),
            pytest.param("run(helper)", {"run", "helper"}, id="callback-argument"),
        ],
    )
    def test_non_call_symbol_references_are_collected(
        self,
        tmp_path: Path,
        statement: str,
        expected_symbols: set[str],
    ) -> None:
        """Non-call symbol loads and attribute accesses are collected from test bodies."""
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            data=f"def test_refs():\n    {statement}\n",
            encoding="utf-8",
        )
        result = _collect_test_function_calls(
            test_file=test_file,
            test_name="test_refs",
        )
        assert result is not None, "test_refs must be found and parsed"
        assert expected_symbols.issubset(result), (
            f"expected {expected_symbols} to be collected from {statement!r}, got {result}"
        )

    def test_store_only_assignment_is_not_collected(self, tmp_path: Path) -> None:
        """A Store-only assignment target does not count as a symbol reference."""
        test_file = tmp_path / "test_example.py"
        test_file.write_text(
            data="def test_store_only():\n    helper = 1\n",
            encoding="utf-8",
        )
        result = _collect_test_function_calls(
            test_file=test_file,
            test_name="test_store_only",
        )
        assert result is not None, "test_store_only must be found and parsed"
        assert "helper" not in result, f"Store-only target helper must not be collected, got {result}"


class TestFixtureDefinitionVisitor:
    """FixtureDefinitionVisitor records symbol references across decorators, defaults, and body."""

    def test_records_decorator_default_and_body_symbol_references(self) -> None:
        """Fixture references in decorator params, default args, and body are captured."""
        source = textwrap.dedent("""\
            import pytest

            @pytest.fixture(params=MY_PARAMS)
            def vm(timeout=DEFAULT_TIMEOUT):
                return helper.__doc__
        """)
        visitor = FixtureDefinitionVisitor()
        visitor.visit(node=ast.parse(source=source))

        assert "vm" in visitor.fixtures, "vm fixture definition must be discovered"
        fixture_calls = visitor.fixtures["vm"].function_calls
        assert "MY_PARAMS" in fixture_calls, "decorator params symbol reference must be recorded"
        assert "DEFAULT_TIMEOUT" in fixture_calls, "default argument symbol reference must be recorded"
        assert "helper" in fixture_calls, "body attribute base symbol reference must be recorded"
        assert "__doc__" in fixture_calls, "body attribute name must be recorded"


class TestIsFixtureDecoratorStandalone:
    def test_bare_fixture(self):
        source = textwrap.dedent("""\
            @fixture
            def my_fixture():
                pass
        """)
        tree = ast.parse(source)
        func_node = tree.body[0]
        decorator = func_node.decorator_list[0]
        assert _is_fixture_decorator_standalone(decorator=decorator) is True

    def test_pytest_fixture(self):
        source = textwrap.dedent("""\
            @pytest.fixture
            def my_fixture():
                pass
        """)
        tree = ast.parse(source)
        func_node = tree.body[0]
        decorator = func_node.decorator_list[0]
        assert _is_fixture_decorator_standalone(decorator=decorator) is True

    def test_pytest_fixture_with_params(self):
        source = textwrap.dedent("""\
            @pytest.fixture(scope="session")
            def my_fixture():
                pass
        """)
        tree = ast.parse(source)
        func_node = tree.body[0]
        decorator = func_node.decorator_list[0]
        assert _is_fixture_decorator_standalone(decorator=decorator) is True

    def test_non_fixture_decorator(self):
        source = textwrap.dedent("""\
            @pytest.mark.smoke
            def my_test():
                pass
        """)
        tree = ast.parse(source)
        func_node = tree.body[0]
        decorator = func_node.decorator_list[0]
        assert _is_fixture_decorator_standalone(decorator=decorator) is False

    def test_random_decorator(self):
        source = textwrap.dedent("""\
            @my_decorator
            def my_func():
                pass
        """)
        tree = ast.parse(source)
        func_node = tree.body[0]
        decorator = func_node.decorator_list[0]
        assert _is_fixture_decorator_standalone(decorator=decorator) is False


class TestParseDiffForFunctions:
    def test_single_function_modified(self):
        diff_content = textwrap.dedent("""\
            @@ -10,6 +10,7 @@ def my_function(arg):
                 existing_code()
            +    new_code()
                 more_code()
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert result == {"my_function"}

    def test_multiple_functions_modified(self):
        diff_content = textwrap.dedent("""\
            @@ -10,6 +10,7 @@ def func_one():
                 existing()
            +    added()
            @@ -30,6 +31,7 @@ def func_two():
                 existing()
            +    also_added()
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert result == {"func_one", "func_two"}

    def test_no_functions_modified(self):
        diff_content = textwrap.dedent("""\
            @@ -1,3 +1,4 @@
             import os
            +import sys
             import re
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert result == set()

    def test_async_function_modified(self):
        diff_content = textwrap.dedent("""\
            @@ -10,6 +10,7 @@ async def async_handler(request):
                 data = await fetch()
            +    log(data)
                 return data
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert result == {"async_handler"}

    def test_comment_only_changes_ignored(self):
        diff_content = textwrap.dedent("""\
            @@ -10,6 +10,7 @@ def my_function():
                 code()
            +    # this is just a comment
                 more_code()
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert result == set()

    def test_whitespace_only_changes_ignored(self):
        diff_content = textwrap.dedent("""\
            @@ -10,6 +10,7 @@ def my_function():
                 code()
            +
                 more_code()
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert result == set()

    def test_new_function_added_after_existing(self) -> None:
        diff_content = textwrap.dedent("""\
            @@ -93,3 +96,25 @@ def uploaded_dv_scope_class(request):
            +
            +@pytest.fixture(scope="module")
            +def uploaded_dv_in_udn_namespace(request):
            +    yield from create_dv(request)
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert result == {"uploaded_dv_in_udn_namespace"}, "New function added after existing should be detected"

    def test_new_function_added_does_not_mark_existing_as_modified(self) -> None:
        diff_content = textwrap.dedent("""\
            @@ -50,3 +50,10 @@ def existing_func():
            +
            +def brand_new_func():
            +    do_something()
            +    do_more()
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert "existing_func" not in result, (
            "Existing function in @@ header should not be marked as modified when only new code was added"
        )
        assert result == {"brand_new_func"}, "Only the newly added function should be in the result"

    def test_removed_function_detected(self) -> None:
        diff_content = textwrap.dedent("""\
            @@ -50,10 +50,3 @@ def existing_func():
            -
            -def removed_func():
            -    do_something()
            -    do_more()
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert "existing_func" not in result, (
            "Existing function in @@ header should not be marked when a different function was removed"
        )
        assert result == {"removed_func"}, "Removed function should be detected in the diff"

    def test_new_async_function_added_after_existing(self) -> None:
        diff_content = textwrap.dedent("""\
            @@ -93,3 +96,10 @@ def existing_func():
            +
            +async def new_async_handler(request):
            +    data = await fetch()
            +    return data
        """)
        result = _parse_diff_for_functions(diff_content=diff_content)
        assert result == {"new_async_handler"}, "New async function added after existing should be detected"
        assert "existing_func" not in result, (
            "Existing function in @@ header should not be marked when only new async code was added"
        )


class TestSymbolClassificationModifiedMembers:
    def test_default_empty_dict(self):
        classification = SymbolClassification(
            modified_symbols=set(),
            new_symbols=set(),
        )
        assert classification.modified_members == {}

    def test_with_modified_members(self):
        members = {"MyClass": {"method_a", "method_b"}}
        classification = SymbolClassification(
            modified_symbols={"MyClass"},
            new_symbols=set(),
            modified_members=members,
        )
        assert classification.modified_members == members
        assert "method_a" in classification.modified_members["MyClass"]


class TestGetModifiedFunctionNames:
    """Tests for _get_modified_function_names return type semantics."""

    def test_returns_none_when_github_api_returns_no_diff(self, tmp_path: Path) -> None:
        """When GitHub API returns empty/None diff_content, function returns None."""
        file_path = tmp_path / "conftest.py"
        file_path.write_text("def my_func(): pass\n")
        github_pr_info = {"repo": "org/repo", "pr_number": 1, "token": "fake"}

        with patch(
            "scripts.tests_analyzer.pytest_marker_analyzer.get_pr_file_diff",
            return_value="",
        ):
            result = _get_modified_function_names(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
            )

        assert result is None

    def test_returns_set_when_github_api_returns_valid_diff(self, tmp_path: Path) -> None:
        """When GitHub API returns valid diff with no function changes, returns empty set."""
        file_path = tmp_path / "conftest.py"
        file_path.write_text("import os\n")
        github_pr_info = {"repo": "org/repo", "pr_number": 1, "token": "fake"}
        diff_content = "--- a/conftest.py\n+++ b/conftest.py\n@@ -1 +1 @@\n-import sys\n+import os\n"

        with patch(
            "scripts.tests_analyzer.pytest_marker_analyzer.get_pr_file_diff",
            return_value=diff_content,
        ):
            result = _get_modified_function_names(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
            )

        assert result is not None
        assert result == set()

    def test_returns_none_when_git_diff_fails(self, tmp_path: Path) -> None:
        """When local git diff subprocess fails, returns None."""
        file_path = tmp_path / "conftest.py"
        file_path.write_text("def my_func(): pass\n")

        with patch(
            "scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
            side_effect=OSError("git not found"),
        ):
            result = _get_modified_function_names(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is None

    def test_returns_none_when_git_diff_nonzero_returncode(self, tmp_path: Path) -> None:
        """When local git diff returns non-zero exit code, returns None."""
        file_path = tmp_path / "conftest.py"
        file_path.write_text("def my_func(): pass\n")

        mock_result = type("Result", (), {"returncode": 128, "stdout": "", "stderr": "fatal: bad revision"})()
        with patch(
            "scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
            return_value=mock_result,
        ):
            result = _get_modified_function_names(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is None

    def test_returns_empty_set_for_module_level_only_diff(self, tmp_path: Path) -> None:
        """When git diff succeeds but only module-level lines changed, returns empty set."""
        file_path = tmp_path / "conftest.py"
        file_path.write_text("import os\n")
        diff_content = "--- a/conftest.py\n+++ b/conftest.py\n@@ -1 +1 @@\n-import sys\n+import os\n"

        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with patch(
            "scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
            return_value=mock_result,
        ):
            result = _get_modified_function_names(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None
        assert result == set()

    def test_returns_function_names_from_cache(self, tmp_path: Path) -> None:
        """When diff is in pr_diffs_cache, returns parsed function names."""
        file_path = tmp_path / "conftest.py"
        file_path.write_text("def my_fixture(): pass\n")
        diff_content = (
            "--- a/conftest.py\n"
            "+++ b/conftest.py\n"
            "@@ -1,3 +1,3 @@ def my_fixture\n"
            " def my_fixture():\n"
            "-    pass\n"
            "+    return 42\n"
        )

        result = _get_modified_function_names(
            file_path=file_path,
            base_branch="main",
            repo_root=tmp_path,
            github_pr_info=None,
            pr_diffs_cache={"conftest.py": diff_content},
        )

        assert result == {"my_fixture"}

    def test_checkout_mode_falls_through_to_local_git_when_github_api_empty(self, tmp_path: Path) -> None:
        """In checkout mode, when GitHub API returns empty diff, fall through to local git diff."""
        file_path = tmp_path / "conftest.py"
        file_path.write_text("def my_func(): pass\n")
        github_pr_info = {"repo": "org/repo", "pr_number": 1, "token": "fake"}
        diff_content = (
            "--- a/conftest.py\n"
            "+++ b/conftest.py\n"
            "@@ -1,3 +1,3 @@ def my_func\n"
            " def my_func():\n"
            "-    pass\n"
            "+    return 42\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()

        with (
            patch(
                "scripts.tests_analyzer.pytest_marker_analyzer.get_pr_file_diff",
                return_value="",
            ),
            patch(
                "scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
        ):
            result = _get_modified_function_names(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
                is_checkout=True,
            )

        assert result is not None, "Checkout mode should fall through to local git diff"
        assert result == {"my_func"}

    def test_remote_mode_returns_none_when_github_api_empty(self, tmp_path: Path) -> None:
        """In remote mode (default), when GitHub API returns empty diff, returns None without local fallback."""
        file_path = tmp_path / "conftest.py"
        file_path.write_text("def my_func(): pass\n")
        github_pr_info = {"repo": "org/repo", "pr_number": 1, "token": "fake"}

        with patch(
            "scripts.tests_analyzer.pytest_marker_analyzer.get_pr_file_diff",
            return_value="",
        ):
            result = _get_modified_function_names(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
                is_checkout=False,
            )

        assert result is None


class TestExtractModifiedItemsFromConftestDiffFailure:
    """Tests that _extract_modified_items_from_conftest handles diff failure vs empty diff correctly."""

    def test_module_level_changes_do_not_flag_all_fixtures(self, tmp_path: Path) -> None:
        """When only module-level imports change, no fixtures should be flagged.

        This is the core bug: module-level changes produce an empty set (not None)
        from _get_modified_function_names, meaning no functions were modified.
        The conftest should NOT return all fixtures as modified.
        """
        conftest = tmp_path / "conftest.py"
        conftest.write_text(
            textwrap.dedent("""\
            import pytest
            import os

            @pytest.fixture()
            def my_fixture():
                return 42

            @pytest.fixture()
            def another_fixture():
                return "hello"
        """)
        )

        no_pytest_plugins = SymbolClassification(
            modified_symbols={"os"},
            new_symbols=set(),
        )
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_modified_function_names",
                return_value=set(),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._extract_modified_symbols",
                return_value=no_pytest_plugins,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=conftest.read_text(),
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert modified_fixtures == set()
        assert modified_functions == set()

    def test_diff_failure_returns_all_fixtures_conservatively(self, tmp_path: Path) -> None:
        """When diff retrieval fails (returns None), all fixtures returned conservatively."""
        conftest = tmp_path / "conftest.py"
        conftest.write_text(
            textwrap.dedent("""\
            import pytest

            @pytest.fixture()
            def my_fixture():
                return 42

            @pytest.fixture()
            def another_fixture():
                return "hello"
        """)
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_modified_function_names",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=conftest.read_text(),
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert modified_fixtures == {"my_fixture", "another_fixture"}
        assert modified_functions == set()

    def test_passes_is_checkout_to_get_modified_function_names(self, tmp_path: Path) -> None:
        """Verify is_checkout parameter is threaded through to _get_modified_function_names."""
        conftest = tmp_path / "conftest.py"
        conftest.write_text(
            textwrap.dedent("""\
            import pytest

            @pytest.fixture()
            def my_fixture():
                return 42
        """)
        )

        no_pytest_plugins = SymbolClassification(
            modified_symbols=set(),
            new_symbols=set(),
        )
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_modified_function_names",
                return_value=set(),
            ) as mock_get_modified,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._extract_modified_symbols",
                return_value=no_pytest_plugins,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=conftest.read_text(),
            ),
        ):
            _extract_modified_items_from_conftest(
                changed_file=conftest,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
                is_checkout=True,
            )

        mock_get_modified.assert_called_once()
        call_kwargs = mock_get_modified.call_args[1]
        assert call_kwargs["is_checkout"] is True, "is_checkout must be passed through"

    def test_diff_failure_on_fixtureless_conftest_switching_pytest_plugins_returns_none_tuple(
        self, tmp_path: Path
    ) -> None:
        """Diff failure on a fixtureless conftest switching pytest_plugins must fail closed to (None, None)."""
        old_source = 'pytest_plugins = ["plugin_a"]\n'
        new_source = 'pytest_plugins = ["plugin_b"]\n'
        conftest = tmp_path / "conftest.py"
        conftest.write_text(data=new_source, encoding="utf-8")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_modified_function_names",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert (modified_fixtures, modified_functions) == (None, None), (
            f"diff failure on a fixtureless conftest switching pytest_plugins must return (None, None), "
            f"got {(modified_fixtures, modified_functions)}"
        )


class TestSymbolClassificationHasUnattributedChanges:
    """Tests for the has_unattributed_changes field on SymbolClassification."""

    def test_defaults_to_false(self) -> None:
        classification = SymbolClassification(modified_symbols={"foo"}, new_symbols=set())
        assert classification.has_unattributed_changes is False

    def test_can_be_set_to_true(self) -> None:
        classification = SymbolClassification(
            modified_symbols={"foo"},
            new_symbols=set(),
            has_unattributed_changes=True,
        )
        assert classification.has_unattributed_changes is True


class TestExtractModifiedSymbolsUnattributed:
    """Tests that _extract_modified_symbols handles unattributed lines correctly.

    Safe unmapped lines (imports, comments, blanks, docstrings) set
    has_unattributed_changes=True.  Unsafe unmapped lines (executable
    module-level code like function calls or assignments not captured
    in the symbol map) force a conservative None return.
    """

    def test_import_only_change_returns_classification_not_none(self, tmp_path: Path) -> None:
        """An import swap is attributed to the imported names, not left unattributed.

        ``utilities.ssp.get_windows_timezone`` is no longer bound by the new
        file, so it is reported as a removal; ``TCP_TIMEOUT_30SEC`` is bound, so
        swapping in its import has no impact.
        """
        source = textwrap.dedent("""\
            from utilities.constants import TCP_TIMEOUT_30SEC

            def my_func():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that changes only the import line (line 1)
        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1 +1 @@\n"
            "-from utilities.ssp import get_windows_timezone\n"
            "+from utilities.constants import TCP_TIMEOUT_30SEC\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "Should return SymbolClassification, not None"
        assert result.modified_symbols == {"get_windows_timezone"}, (
            "a removed project import name must be attributed as modified"
        )
        assert result.has_unattributed_changes is False, "import-line edits must not force file-level fallback"

    def test_mixed_import_and_constant_change(self, tmp_path: Path) -> None:
        """When both an import and a constant change, returns both info."""
        source = textwrap.dedent("""\
            import os

            TIMEOUT = 60

            def my_func():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that changes both line 1 (import) and line 3 (constant)
        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1,3 +1,3 @@\n"
            "-import sys\n"
            "+import os\n"
            " \n"
            "-TIMEOUT = 30\n"
            "+TIMEOUT = 60\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value="import sys\n\nTIMEOUT = 30\n\ndef my_func():\n    pass\n",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "Should return SymbolClassification, not None"
        assert "TIMEOUT" in result.modified_symbols
        assert result.has_unattributed_changes is False, (
            "import edits alongside a constant change are still attributable"
        )

    def test_all_changes_within_symbols_no_unattributed(self, tmp_path: Path) -> None:
        """When all changed lines fall within symbols, has_unattributed_changes is False."""
        source = textwrap.dedent("""\
            TIMEOUT = 60

            def my_func():
                return 42
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that changes only line 4 (inside my_func)
        diff_content = (
            "--- a/module.py\n+++ b/module.py\n@@ -3,2 +3,2 @@\n def my_func():\n-    return 0\n+    return 42\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value="TIMEOUT = 60\n\ndef my_func():\n    return 0\n",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None
        assert "my_func" in result.modified_symbols
        assert result.has_unattributed_changes is False

    def test_diff_failure_still_returns_none(self, tmp_path: Path) -> None:
        """When diff retrieval fails, still returns None (not SymbolClassification)."""
        file_path = tmp_path / "module.py"
        file_path.write_text("def foo(): pass\n")

        mock_result = type("Result", (), {"returncode": 1, "stdout": "", "stderr": "error"})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value="def foo(): pass\n",
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is None

    def test_pure_deletion_returns_classification_with_removed_imports(self, tmp_path: Path) -> None:
        """A pure deletion of imports returns the unbound names, not an empty set."""
        source = "def foo(): pass\n"
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff with only deletions (no + lines except the +++ header)
        diff_content = "--- a/module.py\n+++ b/module.py\n@@ -1,3 +1 @@\n-import os\n-import sys\n def foo(): pass\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        # Pure deletion now returns SymbolClassification (not None) to enable symbol narrowing
        assert result is not None
        assert result.modified_symbols == {"os", "sys"}, "dropped imports unbind their names, so both are removals"

    def test_executable_module_level_code_returns_none(self, tmp_path: Path) -> None:
        """When unmapped line is executable code (e.g. function call), returns None (conservative)."""
        source = textwrap.dedent("""\
            import os

            setup_logging()

            def my_func():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that changes line 3 (setup_logging() call — executable, unmapped)
        diff_content = "--- a/module.py\n+++ b/module.py\n@@ -3 +3 @@\n-configure_logging()\n+setup_logging()\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is None, "Executable module-level code should trigger conservative fallback"

    def test_comment_between_functions_is_safe(self, tmp_path: Path) -> None:
        """When unmapped line is a comment, returns SymbolClassification with has_unattributed_changes."""
        source = textwrap.dedent("""\
            def func_a():
                pass

            # This is a comment between functions

            def func_b():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that changes only line 4 (comment)
        diff_content = (
            "--- a/module.py\n+++ b/module.py\n@@ -4 +4 @@\n-# Old comment\n+# This is a comment between functions\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "Comment-only change should not trigger conservative fallback"
        assert result.has_unattributed_changes is True

    def test_indented_docstring_line_starting_with_from_is_not_an_import(self, tmp_path: Path) -> None:
        """An indented prose line starting with ``from`` binds no import name.

        The prose line sits in a behavioural multiline string literal, so the
        enclosing symbol must be reported as modified while the deleted prose
        line is still not mistaken for an import statement.
        """
        source = textwrap.dedent('''\
            def helper():
                return """
                Values are taken
                from the caller.
                """
        ''')
        old_source = source.replace("from the caller.", "from the environment.")
        file_path = tmp_path / "module.py"
        file_path.write_text(data=source, encoding="utf-8")

        diff_content = "".join(
            difflib.unified_diff(
                a=old_source.splitlines(keepends=True),
                b=source.splitlines(keepends=True),
                fromfile="a/module.py",
                tofile="b/module.py",
                n=3,
            )
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, (
            "the literal value changed, so only the enclosing symbol is modified "
            "and no prose line may leak in as an imported name"
        )
        assert result.has_unattributed_changes is False, (
            "an indented prose line starting with 'from' must not be read as an import edit"
        )

    def test_indented_docstring_line_starting_with_from_edit_is_not_behavioral(self, tmp_path: Path) -> None:
        """Editing prose that starts with ``from`` inside a docstring changes no behaviour."""
        source = textwrap.dedent('''\
            def helper():
                """Docstring.

                Values are taken
                from the caller.
                """
                return True
        ''')
        old_source = source.replace("from the caller.", "from the environment.")
        file_path = tmp_path / "module.py"
        file_path.write_text(data=source, encoding="utf-8")

        diff_content = "".join(
            difflib.unified_diff(
                a=old_source.splitlines(keepends=True),
                b=source.splitlines(keepends=True),
                fromfile="a/module.py",
                tofile="b/module.py",
                n=3,
            )
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == set(), "a docstring is inert, so helper() is not modified"
        assert result.has_unattributed_changes is False, "a docstring edit must not look unattributed"

    def test_blank_line_between_functions_is_safe(self, tmp_path: Path) -> None:
        """When unmapped line is blank, returns SymbolClassification with has_unattributed_changes."""
        source = textwrap.dedent("""\
            def func_a():
                pass


            def func_b():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that adds a blank line (line 3 is blank, line 4 is blank)
        diff_content = "--- a/module.py\n+++ b/module.py\n@@ -2,2 +2,3 @@\n     pass\n+\n \n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "Blank-line change should not trigger conservative fallback"
        assert result.has_unattributed_changes is True

    def test_module_docstring_is_safe(self, tmp_path: Path) -> None:
        """When unmapped line is a string literal (docstring), returns SymbolClassification."""
        source = textwrap.dedent('''\
            """Module docstring."""

            def my_func():
                pass
        ''')
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that changes line 1 (module docstring)
        diff_content = (
            '--- a/module.py\n+++ b/module.py\n@@ -1 +1 @@\n-"""Old docstring."""\n+"""Module docstring."""\n'
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "Docstring change should not trigger conservative fallback"
        assert result.has_unattributed_changes is True

    def test_mixed_safe_and_unsafe_unmapped_returns_none(self, tmp_path: Path) -> None:
        """When unmapped lines include both safe (import) and unsafe (call), returns None."""
        source = textwrap.dedent("""\
            import os

            register_plugin()

            def my_func():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that changes both line 1 (import) and line 3 (executable call)
        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1,3 +1,3 @@\n"
            "-import sys\n"
            "+import os\n"
            " \n"
            "-init_plugin()\n"
            "+register_plugin()\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is None, "Executable module-level code should trigger conservative fallback"

    def test_new_decorated_function_classified_as_new_symbol(self, tmp_path: Path) -> None:
        """A newly added decorated function should be classified as a new symbol.

        When a diff adds a decorated function (decorator + def + body), all
        changed lines fall within the function's symbol range because
        ``_symbol_start_line`` includes decorators.  The function should be
        classified as a *new* symbol (not modified), and no conservative
        fallback should occur.
        """
        source = textwrap.dedent("""\
            import pytest

            @pytest.mark.some_marker("ID-1234")
            def test_new_feature():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that adds the decorated function (lines 3-5).  _symbol_start_line
        # includes the decorator, so the symbol range covers all changed lines.
        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1,2 +1,5 @@\n"
            " import pytest\n"
            " \n"
            '+@pytest.mark.some_marker("ID-1234")\n'
            "+def test_new_feature():\n"
            "+    pass\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "Decorated new function should not trigger conservative fallback"
        assert "test_new_feature" in result.new_symbols, "Newly added decorated function should be in new_symbols"
        assert "test_new_feature" not in result.modified_symbols, (
            "Newly added function should not appear in modified_symbols"
        )

    def test_line_number_beyond_source_returns_none(self, tmp_path: Path) -> None:
        """When changed line number exceeds source length, returns None (conservative)."""
        source = "def my_func():\n    pass\n"
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff claims change at line 10, but source only has 2 lines
        diff_content = "--- a/module.py\n+++ b/module.py\n@@ -10 +10 @@\n-old_line\n+new_line\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is None, "Line beyond source should trigger conservative fallback"

    def test_fetch_failure_returns_none_in_checkout_mode(self, tmp_path: Path) -> None:
        """When _fetch_file_at_ref fails in checkout mode, return None conservatively.

        Even in --checkout mode, the local working tree may have uncommitted
        edits that diverge from the PR diff, so a failed PR-head fetch must
        fall back conservatively to file-level handling.
        """
        source = textwrap.dedent("""\
            def my_func():
                return 42
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that changes line 2 (inside my_func)
        diff_content = (
            "--- a/module.py\n+++ b/module.py\n@@ -1,2 +1,2 @@\n def my_func():\n-    return 0\n+    return 42\n"
        )
        pr_diffs_cache = {"module.py": diff_content}

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_file_at_ref",
            return_value=None,
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo"},
                pr_diffs_cache=pr_diffs_cache,
                pr_head_ref="abc123",
                is_checkout=True,
            )

        assert result is None, "Checkout mode fetch failure must return None (conservative file-level fallback)"

    def test_fetch_failure_returns_none_in_remote_mode(self, tmp_path: Path) -> None:
        """When _fetch_file_at_ref fails in remote mode, should return None.

        In remote mode (no --checkout), the local file may be on a
        different branch/commit than the PR HEAD.  Using it would build
        the symbol map from the wrong file version and potentially
        narrow away real impacts.
        """
        source = textwrap.dedent("""\
            def my_func():
                return 42
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that changes line 2 (inside my_func)
        diff_content = (
            "--- a/module.py\n+++ b/module.py\n@@ -1,2 +1,2 @@\n def my_func():\n-    return 0\n+    return 42\n"
        )
        pr_diffs_cache = {"module.py": diff_content}

        with patch(
            "scripts.tests_analyzer.pytest_marker_analyzer._fetch_file_at_ref",
            return_value=None,
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo"},
                pr_diffs_cache=pr_diffs_cache,
                pr_head_ref="abc123",
                is_checkout=False,
            )

        assert result is None, "Remote mode fetch failure should return None (conservative fallback)"


class TestLocalModeRequiresBaseBranch:
    """Local mode must not silently diff against an assumed base branch.

    Diffing a release-branch checkout against main reports the whole branch
    divergence as affected dependencies, so local mode requires --base.
    """

    def test_local_mode_without_base_exits_with_parser_error(self, capsys: CaptureFixture[str]) -> None:
        """Local mode without --base exits with a parser error naming --base."""
        with (
            patch(target="sys.argv", new=["pytest_marker_analyzer.py", "--markers", "smoke"]),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 2, "argparse errors must exit with code 2"
        assert "--base is required in local mode" in capsys.readouterr().err, (
            "local mode without --base must fail with a message naming --base"
        )

    def test_get_changed_files_without_base_or_files_raises(self, tmp_path: Path) -> None:
        """get_changed_files raises when neither files nor base_branch is provided."""
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=tmp_path)

        with pytest.raises(ValueError, match="base_branch is required when files is not provided"):
            analyzer.get_changed_files()

    def test_get_changed_files_unresolvable_base_raises(self, tmp_path: Path) -> None:
        """An unresolvable base ref raises instead of reporting an empty change set."""
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=tmp_path)
        unresolved = type("Result", (), {"returncode": 1, "stdout": "", "stderr": ""})()

        with (
            patch(
                "scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=unresolved,
            ),
            pytest.raises(AnalyzerGitError) as exc_info,
        ):
            analyzer.get_changed_files(base_branch="origin/cnv-5.0")

        assert "origin/cnv-5.0" in str(exc_info.value), "error must name the unresolvable base branch"

    def test_get_changed_files_failing_diff_raises_with_context(self, tmp_path: Path) -> None:
        """A failing git diff (e.g. no merge base) raises with base, cwd and stderr."""
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=tmp_path)
        verified = type("Result", (), {"returncode": 0, "stdout": "abc123\n", "stderr": ""})()
        diff_failed = type("Result", (), {"returncode": 128, "stdout": "", "stderr": "fatal: no merge base"})()

        with (
            patch(
                "scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                side_effect=[verified, diff_failed],
            ),
            pytest.raises(AnalyzerGitError) as exc_info,
        ):
            analyzer.get_changed_files(base_branch="origin/cnv-5.0")

        message = str(exc_info.value)
        assert "origin/cnv-5.0" in message, "error must name the base branch"
        assert str(tmp_path) in message, "error must name the working directory"
        assert "fatal: no merge base" in message, "error must include the git stderr"

    def test_run_local_mode_returns_error_on_analyzer_git_error(self) -> None:
        """run_local_mode exits non-zero when the change set cannot be determined."""
        with patch("scripts.tests_analyzer.pytest_marker_analyzer.MarkerTestAnalyzer") as mock_analyzer_cls:
            mock_analyzer = MagicMock()
            mock_analyzer.marked_tests = ["test_something"]
            mock_analyzer.get_changed_files.side_effect = AnalyzerGitError(
                "base branch 'origin/nope' could not be resolved; pass a valid --base"
            )
            mock_analyzer_cls.return_value = mock_analyzer

            result, exit_code = run_local_mode(args=argparse.Namespace(markers="smoke", base="origin/nope", files=None))

        assert result is None, "run_local_mode must not return a result when the change set is undeterminable"
        assert exit_code == 1, "an undeterminable change set must exit non-zero"


class TestSymbolAttributionRemovals:
    """Moved/removed symbols must be attributed instead of wiping the change set.

    PR 6631 moved helpers from ``utilities/ssp.py`` to ``utilities/windows.py``
    and re-imported them.  The deleted ``def`` lines and the changed import
    lines must attribute those names.  A removal-derived name always stays in
    ``modified_symbols``, even when the new file re-binds it from another
    module: the re-export can still change behaviour for importers.
    """

    def test_import_swap_with_name_still_bound_stays_modified(self, tmp_path: Path) -> None:
        """``from utilities.ssp import x`` -> ``from utilities.guest_agent import x``."""
        source = textwrap.dedent("""\
            from utilities.guest_agent import guest_agent_version_parser

            def some_helper():
                return 1
        """)
        file_path = tmp_path / "infra.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/infra.py\n"
            "+++ b/utilities/infra.py\n"
            "@@ -1 +1 @@\n"
            "-from utilities.ssp import guest_agent_version_parser\n"
            "+from utilities.guest_agent import guest_agent_version_parser\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "guest_agent_version_parser" in result.modified_symbols, (
            "a re-bound removal-derived name stays modified: the new source can change behaviour"
        )
        assert result.has_unattributed_changes is False, "import-line edits must not force file-level fallback"

    def test_import_removal_of_unbound_name_is_attributed(self, tmp_path: Path) -> None:
        """A name removed by an import edit and not re-bound is a modified symbol."""
        source = textwrap.dedent("""\
            from utilities.guest_agent import something_else

            def some_helper():
                return 1
        """)
        file_path = tmp_path / "infra.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/infra.py\n"
            "+++ b/utilities/infra.py\n"
            "@@ -1 +1 @@\n"
            "-from utilities.ssp import guest_agent_version_parser\n"
            "+from utilities.guest_agent import something_else\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "guest_agent_version_parser" in result.modified_symbols, (
            "a removed project import name must be attributed as modified"
        )
        assert result.has_unattributed_changes is False, "import-line edits must not force file-level fallback"

    def test_mixed_deletion_and_addition_keeps_deleted_defs(self, tmp_path: Path) -> None:
        """Deleted defs stay in modified_symbols even when the new file re-imports one."""
        source = textwrap.dedent("""\
            from utilities.windows import get_windows_os_info

            def helper():
                return 42
        """)
        file_path = tmp_path / "ssp.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/ssp.py\n"
            "+++ b/utilities/ssp.py\n"
            "@@ -1,6 +1,4 @@\n"
            "+from utilities.windows import get_windows_os_info\n"
            " \n"
            "-def get_windows_os_info():\n"
            '-    return "ga"\n'
            "-def get_windows_timezone():\n"
            '-    return "tz"\n'
            "+def helper():\n"
            "+    return 42\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "get_windows_timezone" in result.modified_symbols, "deleted defs must stay attributed"
        assert "get_windows_os_info" in result.modified_symbols, (
            "a deleted def stays modified even though the new file re-imports the name"
        )
        assert result.has_unattributed_changes is False, "import and deletion edits are fully attributable"

    def test_body_modified_symbol_is_never_dropped(self, tmp_path: Path) -> None:
        """A changed function body keeps the symbol even though its def binds the name."""
        source = textwrap.dedent("""\
            def wait_for_windows_vm():
                return True
        """)
        file_path = tmp_path / "virt.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/virt.py\n"
            "+++ b/utilities/virt.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def wait_for_windows_vm():\n"
            "-    return False\n"
            "+    return True\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value="def wait_for_windows_vm():\n    return False\n",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "wait_for_windows_vm" in result.modified_symbols, "a body-modified symbol must stay attributed"
        assert result.has_unattributed_changes is False, "import-line edits must not force file-level fallback"

    def test_removed_third_party_imports_are_symbol_removals(self, tmp_path: Path) -> None:
        """A diff-dropped stdlib/third-party import still unbinds its names.

        PR 6631 moved helpers out of ``utilities/ssp.py``; the now-unused
        ``import json``, ``import shlex`` and ``run_ssh_commands`` import were
        dropped by the diff.  The names leave the module namespace, so callers
        using ``ssp.run_ssh_commands()`` break and must not be skipped.
        """
        source = textwrap.dedent("""\
            from utilities.constants import TCP_TIMEOUT_30SEC
            from ocp_resources.virtual_machine import VirtualMachine

            def some_helper():
                return 1
        """)
        file_path = tmp_path / "ssp.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/ssp.py\n"
            "+++ b/utilities/ssp.py\n"
            "@@ -1,3 +1,2 @@\n"
            "-import json\n"
            "-import shlex\n"
            "-from pyhelper_utils.shell import run_ssh_commands\n"
            "+from utilities.constants import TCP_TIMEOUT_30SEC\n"
            "+from ocp_resources.virtual_machine import VirtualMachine\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"json", "shlex", "run_ssh_commands"}, (
            f"every name a removed import bound is a removal symbol: {result.modified_symbols}"
        )
        assert result.has_unattributed_changes is False, "third-party import removals are fully attributable"

    def test_relative_import_removal_of_unbound_name_is_attributed(self, tmp_path: Path) -> None:
        """A relative import of project code is a project import."""
        source = textwrap.dedent("""\
            from .windows import something_else

            def some_helper():
                return 1
        """)
        file_path = tmp_path / "infra.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/infra.py\n"
            "+++ b/utilities/infra.py\n"
            "@@ -1 +1 @@\n"
            "-from .ssp import guest_agent_version_parser\n"
            "+from .windows import something_else\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "guest_agent_version_parser" in result.modified_symbols, (
            "a removed project import name must be attributed as modified"
        )
        assert "something_else" not in result.modified_symbols, (
            "an added import binds a name here; it removes no API from this module"
        )
        assert result.has_unattributed_changes is False, "import-line edits must not force file-level fallback"

    def test_removed_multiline_project_import_is_attributed(self, tmp_path: Path) -> None:
        """A parenthesized multi-line project import attributes its removed names."""
        source = textwrap.dedent("""\
            from utilities.guest_agent import something_else

            def some_helper():
                return 1
        """)
        file_path = tmp_path / "infra.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/infra.py\n"
            "+++ b/utilities/infra.py\n"
            "@@ -1,3 +1 @@\n"
            "-from utilities.ssp import (\n"
            "-    guest_agent_version_parser,\n"
            "-)\n"
            "+from utilities.guest_agent import something_else\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "guest_agent_version_parser" in result.modified_symbols, (
            "a name removed by a multi-line import must be attributed, not silently ignored"
        )
        assert result.has_unattributed_changes is False, "a balanced multi-line import is fully attributable"

    def test_incomplete_multiline_import_is_unattributed(self, tmp_path: Path) -> None:
        """An unbalanced import hunk cannot be narrowed and must stay conservative."""
        source = "def some_helper():\n    return 1\n"
        file_path = tmp_path / "infra.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/infra.py\n"
            "+++ b/utilities/infra.py\n"
            "@@ -1,2 +1,0 @@\n"
            "-from utilities.ssp import (\n"
            "-    guest_agent_version_parser,\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.has_unattributed_changes is True, (
            "an import whose continuation lines are missing must not be silently ignored"
        )

    def test_deleted_body_statement_is_unattributed(self, tmp_path: Path) -> None:
        """Deleting one statement inside a live function must not look clean."""
        source = "def wait_for_windows_vm():\n    return True\n"
        file_path = tmp_path / "virt.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/virt.py\n"
            "+++ b/utilities/virt.py\n"
            "@@ -1,3 +1,2 @@\n"
            " def wait_for_windows_vm():\n"
            '-    return "debug"\n'
            "     return True\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == set(), "a deleted body line maps to no new-file line"
        assert result.has_unattributed_changes is True, (
            "a deletion the diff cannot attribute must force the conservative fallback"
        )

    def test_replacement_adjacent_to_another_symbol_is_unattributed(self, tmp_path: Path) -> None:
        """A deletion followed by an unrelated new function is not a replacement.

        CodeRabbit's example: ``helper()`` loses its ``return False`` while an
        unrelated ``newly_added()`` is added right after it.  Mapping the deleted
        line to its old symbol (``helper``) shows that no modified symbol owns
        it, so the change must stay conservative: a conftest fixture calling
        ``helper()`` now gets ``None`` instead of ``False``.
        """
        source = "def helper():\n    setup()\ndef newly_added():\n    return True\n"
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1,3 +1,4 @@\n"
            " def helper():\n"
            "     setup()\n"
            "-    return False\n"
            "+def newly_added():\n"
            "+    return True\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value="def helper():\n    setup()\n    return False\n",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.has_unattributed_changes is True, (
            "the deleted return belongs to helper(), which has no changed line on the new side"
        )
        assert result.new_symbols == {"newly_added"}, "the unrelated addition is still a new symbol"

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()
        test_file = tmp_path / "tests" / "test_module.py"
        test_file.touch()
        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_module",
            node_id="tests/test_module.py::test_module",
            dependencies={conftest_path},
            fixtures=set(),
            symbol_imports={},
        )
        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=file_path,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps={conftest_path: {file_path}},
            modified_symbols_cache={file_path: result},
            fixtures_dict={},
            repo_root=tmp_path,
        )

        assert is_affected is True, (
            "a conftest fixture calling helper() must be flagged when helper() changes behaviour"
        )
        assert matching_deps, "a flagged pathway must report the dependency that caused it"

    def test_module_level_deletion_with_unrelated_addition_is_unattributed(self, tmp_path: Path) -> None:
        """A deleted module-level statement belongs to no modified symbol."""
        source = "def helper():\n    return True\ndef newly_added():\n    return 1\n"
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1,3 +1,4 @@\n"
            "-TIMEOUT = 30\n"
            " def helper():\n"
            "     return True\n"
            "+def newly_added():\n"
            "+    return 1\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value="TIMEOUT = 30\ndef helper():\n    return True\n",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.has_unattributed_changes is True, "a deleted module-level statement maps to no modified symbol"

    def test_deleted_function_with_new_function_addition_still_narrows(self, tmp_path: Path) -> None:
        """Deleting a definition must not stop a separate added function being new."""
        source = "def helper():\n    return True\ndef newly_added():\n    return 1\n"
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1,4 +1,4 @@\n"
            "-def removed():\n"
            "-    return False\n"
            " def helper():\n"
            "     return True\n"
            "+def newly_added():\n"
            "+    return 1\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value="def removed():\n    return False\ndef helper():\n    return True\n",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"removed"}, "the deleted definition stays attributed"
        assert result.new_symbols == {"newly_added"}, "a fully added function must stay eligible for narrowing"
        assert result.has_unattributed_changes is False, (
            "a deleted definition and a new function are both fully attributable"
        )

    def test_in_place_body_edit_without_old_source_is_unattributed(self, tmp_path: Path) -> None:
        """Without the old source a body edit cannot be proven to be in-place."""
        source = "def wait_for_windows_vm():\n    return True\n"
        file_path = tmp_path / "virt.py"
        file_path.write_text(source)

        diff_content = (
            "--- a/utilities/virt.py\n"
            "+++ b/utilities/virt.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def wait_for_windows_vm():\n"
            "-    return False\n"
            "+    return True\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "an unavailable old file must not make the diff unresolvable"
        assert result.has_unattributed_changes is True, (
            "an unattributable deletion must stay conservative instead of looking clean"
        )


class TestBlankLineAndMemberAttribution:
    """Removed blank lines and class members are attributed to their own code."""

    def test_removed_blank_line_in_behavioral_multiline_string_is_unattributed(self, tmp_path: Path) -> None:
        """A blank line inside a behavioural string literal changes the string value."""
        old_source = 'def helper():\n    return """\n    First line.\n\n    Second line.\n    """\n'
        new_source = 'def helper():\n    return """\n    First line.\n    Second line.\n    """\n'
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)

        diff_content = "--- a/module.py\n+++ b/module.py\n@@ -4,1 +3,0 @@\n-\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.has_unattributed_changes is True, (
            "removing a blank line from a returned string changes its value and must not look clean"
        )

    def test_removed_blank_line_inside_docstring_is_ignored(self, tmp_path: Path) -> None:
        """A blank line inside a docstring is inert, so its removal is not a change."""
        old_source = 'def helper():\n    """\n    First line.\n\n    Second line.\n    """\n    return True\n'
        new_source = 'def helper():\n    """\n    First line.\n    Second line.\n    """\n    return True\n'
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)

        diff_content = "--- a/module.py\n+++ b/module.py\n@@ -4,1 +3,0 @@\n-\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == set(), "a docstring is inert, so no symbol is modified"
        assert result.has_unattributed_changes is False, (
            "a blank line inside a docstring separates no code and changes no behaviour"
        )

    def test_removed_blank_line_between_definitions_is_ignored(self, tmp_path: Path) -> None:
        """A blank separator between definitions carries no behaviour."""
        source = "def first():\n    return 1\n\n\ndef second():\n    return 2\n"
        new_source = "def first():\n    return 1\n\ndef second():\n    return 2\n"
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)

        diff_content = "--- a/module.py\n+++ b/module.py\n@@ -4,1 +3,0 @@\n-\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.has_unattributed_changes is False, (
            "a blank line between definitions belongs to no symbol and changes nothing"
        )

    def test_removed_blank_line_in_modified_function_is_attributed(self, tmp_path: Path) -> None:
        """A docstring blank line is attributed when the same function also changed."""
        old_source = 'def helper():\n    """\n    Do the thing.\n\n    More detail.\n    """\n    return True\n'
        new_source = 'def helper():\n    """\n    Do the thing.\n    More detail.\n    """\n    return False\n'
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)

        diff_content = "--- a/module.py\n+++ b/module.py\n@@ -4,1 +3,0 @@\n-\n@@ -7,1 +6,1 @@\n-    return True\n+    return False\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, "the changed function stays reported"
        assert result.has_unattributed_changes is False, (
            "the blank line belongs to helper, which is modified on the new side"
        )

    def test_deletion_in_unmodified_method_of_modified_class_is_unattributed(self, tmp_path: Path) -> None:
        """A class-level match is not enough: the deleted line's method must have changed."""
        old_source = (
            "class Service:\n"
            "    def first(self):\n"
            "        setup()\n"
            "        return 1\n"
            "\n"
            "    def second(self):\n"
            "        return 2\n"
        )
        new_source = (
            "class Service:\n    def first(self):\n        setup()\n\n    def second(self):\n        return 3\n"
        )
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)

        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -4,1 +4,0 @@\n"
            "-        return 1\n"
            "@@ -7,1 +6,1 @@\n"
            "-        return 2\n"
            "+        return 3\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"Service"}, "the class is reported as modified"
        assert result.modified_members == {}, (
            "an unattributed deletion may hide a class-scope change, so member detail is dropped"
        )
        assert result.has_unattributed_changes is True, (
            "the deleted line belongs to first(), which has no changed line on the new side"
        )

    def test_deletion_in_modified_method_is_attributed(self, tmp_path: Path) -> None:
        """An in-place edit of one method stays attributed at member level."""
        old_source = (
            "class Service:\n    def first(self):\n        return 1\n\n    def second(self):\n        return 2\n"
        )
        new_source = (
            "class Service:\n    def first(self):\n        return 3\n\n    def second(self):\n        return 2\n"
        )
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)

        diff_content = "--- a/module.py\n+++ b/module.py\n@@ -3,1 +3,1 @@\n-        return 1\n+        return 3\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_members == {"Service": {"first"}}, "the edited method is tracked"
        assert result.has_unattributed_changes is False, (
            "the deleted line belongs to the same method that changed on the new side"
        )

    def test_deletion_falls_back_to_class_when_members_are_unmapped(self, tmp_path: Path) -> None:
        """A class-level change without member mapping keeps class-level attribution."""
        old_source = (
            "class Service:\n"
            "    def first(self):\n"
            "        setup()\n"
            "        return 1\n"
            "\n"
            "    def second(self):\n"
            "        return 2\n"
        )
        new_source = (
            "class Service:\n"
            "    timeout = 5\n"
            "\n"
            "    def first(self):\n"
            "        setup()\n"
            "\n"
            "    def second(self):\n"
            "        return 2\n"
        )
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)

        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1,1 +1,2 @@\n"
            " class Service:\n"
            "+    timeout = 5\n"
            "@@ -4,1 +5,0 @@\n"
            "-        return 1\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_members == {}, "an unmapped class line leaves member detail unknown"
        assert result.has_unattributed_changes is False, (
            "without member detail the deletion is attributed at class level"
        )

    def test_class_scope_deletion_drops_member_narrowing(self, tmp_path: Path) -> None:
        """A removed class decorator changes every member, so narrowing must not survive."""
        old_source = (
            "@dataclass\n"
            "class Service:\n"
            "    def first(self):\n"
            "        return 1\n"
            "\n"
            "    def second(self):\n"
            "        return 2\n"
        )
        new_source = (
            "class Service:\n    def first(self):\n        return 1\n\n    def second(self):\n        return 3\n"
        )
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)

        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1,1 +0,0 @@\n"
            "-@dataclass\n"
            "@@ -7,1 +6,1 @@\n"
            "-        return 2\n"
            "+        return 3\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"Service"}, "the class is reported as modified"
        assert result.modified_members == {}, (
            "a removed class decorator affects every member, so narrowing to second() would skip first()"
        )
        assert result.has_unattributed_changes is False, (
            "a class-scope deletion is attributed to the class itself, which is reported as modified"
        )


class TestAstBehavioralEquivalence:
    """Only changes that can alter runtime behaviour count as modified code.

    The analyzer compares the base and new parsed trees, so docstrings, comments,
    blank lines and formatting unless read at runtime never flag a symbol.  Any
    evidence gap (missing or unparseable base version, ambiguous name) must stay
    conservative instead of looking clean.
    """

    @pytest.fixture(name="symbol_classifier")
    def _symbol_classifier(self, tmp_path: Path) -> Callable[..., SymbolClassification | None]:
        """Return a classifier for a base source and its edited working-tree version."""

        def classify(old_source: str, new_source: str) -> SymbolClassification | None:
            file_path = tmp_path / "module.py"
            file_path.write_text(new_source)
            diff_content = "".join(
                difflib.unified_diff(
                    old_source.splitlines(keepends=True),
                    new_source.splitlines(keepends=True),
                    fromfile="a/module.py",
                    tofile="b/module.py",
                )
            )
            mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
            with (
                patch(
                    target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                    return_value=mock_result,
                ),
                patch(
                    target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                    return_value=old_source,
                ),
                patch(
                    target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                    return_value=new_source,
                ),
            ):
                return _extract_modified_symbols(
                    file_path=file_path,
                    base_branch="main",
                    repo_root=tmp_path,
                    github_pr_info=None,
                )

        return classify

    @pytest.mark.parametrize(
        argnames=("old_docstring", "new_docstring"),
        argvalues=[
            pytest.param('"""Old description."""', '"""New description."""', id="edited"),
            pytest.param("", '"""New description."""', id="added"),
            pytest.param('"""Old description."""', "", id="deleted"),
        ],
    )
    @pytest.mark.parametrize(
        argnames=("source_prefix", "source_indent", "source_suffix"),
        argvalues=[
            pytest.param("", "", "\n\ndef helper() -> int:\n    return 1\n", id="module"),
            pytest.param("def helper() -> int:\n", "    ", "    return 1\n", id="function"),
            pytest.param("async def helper() -> int:\n", "    ", "    return 1\n", id="async-function"),
            pytest.param("class Service:\n", "    ", "\n    def run(self) -> int:\n        return 1\n", id="class"),
        ],
    )
    def test_docstring_only_edits_are_not_behavioral(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
        source_prefix: str,
        source_indent: str,
        source_suffix: str,
        old_docstring: str,
        new_docstring: str,
    ) -> None:
        """Adding, editing or deleting a docstring never changes behaviour."""
        old_body = f"{source_indent}{old_docstring}\n" if old_docstring else ""
        new_body = f"{source_indent}{new_docstring}\n" if new_docstring else ""

        result = symbol_classifier(
            old_source=f"{source_prefix}{old_body}{source_suffix}",
            new_source=f"{source_prefix}{new_body}{source_suffix}",
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == set(), "a docstring is inert, so no symbol is modified"
        assert result.has_unattributed_changes is False, "a docstring edit belongs to a known symbol"

    def test_comment_only_edit_is_not_behavioral(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A comment never reaches the AST."""
        result = symbol_classifier(
            old_source="def helper() -> int:\n    return 1\n",
            new_source="def helper() -> int:\n    # explain the returned value\n    return 1\n",
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == set(), "a comment is inert, so helper() is not modified"
        assert result.has_unattributed_changes is False, "a comment inside a function is attributed"

    def test_blank_line_only_edit_is_not_behavioral(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A blank line between statements separates the same code."""
        result = symbol_classifier(
            old_source="def helper() -> int:\n    value = 1\n\n    return value\n",
            new_source="def helper() -> int:\n    value = 1\n    return value\n",
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == set(), "a blank line is inert, so helper() is not modified"
        assert result.has_unattributed_changes is False, "a blank line inside a function is attributed"

    def test_formatting_only_edit_is_not_behavioral(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """Parenthesising an expression keeps the same tree."""
        result = symbol_classifier(
            old_source="def helper(value: int) -> int:\n    return value + 1\n",
            new_source="def helper(value: int) -> int:\n    return (value + 1)\n",
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == set(), "reformatting changes no behaviour, so nothing is modified"
        assert result.has_unattributed_changes is False, "the reformatted line belongs to helper()"

    def test_mixed_file_keeps_only_the_behavioral_change(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A docstring-only function next to a changed one is not reported."""
        old_source = (
            'def first() -> int:\n    """Old description."""\n    return 1\n\n\ndef second() -> int:\n    return 2\n'
        )
        new_source = old_source.replace("Old description.", "New description.").replace(
            "    return 2\n", "    return 3\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"second"}, "only the function whose logic changed is modified"
        assert result.has_unattributed_changes is False, "both functions hold changed lines on the new side"

    def test_method_docstring_only_edit_drops_the_whole_class(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A class whose only edit is a method docstring is not modified."""
        old_source = (
            "class Service:\n"
            "    def method_a(self) -> int:\n"
            "        return 1\n"
            "\n"
            "    def method_b(self) -> int:\n"
            '        """Old description."""\n'
            "        return 2\n"
        )
        new_source = old_source.replace("Old description.", "New description.")

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == set(), "a docstring-only member edit leaves the class untouched"
        assert result.modified_members == {}, "a class that is not modified has no modified members"
        assert result.has_unattributed_changes is False, "the docstring edit belongs to method_b"

    def test_docstring_only_method_does_not_taint_its_caller(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """Only the method with a real edit is reported, not the method calling it."""
        old_source = (
            "class Service:\n"
            "    def method_a(self) -> int:\n"
            "        return self.method_b()\n"
            "\n"
            "    def method_b(self) -> int:\n"
            '        """Docstring.\n'
            "\n"
            "        Existing detail.\n"
            '        """\n'
            "        return 2\n"
            "\n"
            "    def method_c(self) -> int:\n"
            "        return 3\n"
        )
        # The docstring line is added, not replaced, so this edit deletes no line
        # that would need its own member attribution.
        new_source = old_source.replace(
            "        Existing detail.\n",
            "        Added detail.\n        Existing detail.\n",
        ).replace("        return 3\n", "        return 4\n")

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"Service"}, "the class holds a behavioural change"
        assert result.modified_members == {"Service": {"method_c"}}, (
            "a docstring-only method_b must not taint method_a, which merely calls it"
        )
        assert result.has_unattributed_changes is False, "every changed line maps to a member"

    def test_replaced_method_docstring_does_not_taint_its_caller(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A docstring line replaced in the diff deletes a line but changes no behaviour."""
        old_source = (
            "class Service:\n"
            "    def method_a(self) -> int:\n"
            "        return self.method_b()\n"
            "\n"
            "    def method_b(self) -> int:\n"
            '        """Old description."""\n'
            "        return 2\n"
            "\n"
            "    def method_c(self) -> int:\n"
            "        return 3\n"
        )
        new_source = old_source.replace('"""Old description."""', '"""New description."""').replace(
            "        return 3\n", "        return 4\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"Service"}, "the class holds a behavioural change"
        assert result.modified_members == {"Service": {"method_c"}}, (
            "the deleted docstring line belongs to the behaviourally equal method_b, so it neither "
            "taints method_a nor wipes the member narrowing"
        )
        assert result.has_unattributed_changes is False, "the docstring replacement maps to method_b"

    def test_real_method_edit_expands_to_its_caller(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A behavioural edit still expands through the internal call graph."""
        old_source = (
            "class Service:\n"
            "    def method_a(self) -> int:\n"
            "        return self.method_b()\n"
            "\n"
            "    def method_b(self) -> int:\n"
            "        return 2\n"
        )
        new_source = old_source.replace("        return 2\n", "        return 3\n")

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_members == {"Service": {"method_a", "method_b"}}, (
            "the edited method and every member calling it are modified"
        )
        assert result.has_unattributed_changes is False, "the deleted line belongs to method_b"

    def test_added_decorator_keeps_the_symbol_modified(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A decorator line maps to the decorated symbol."""
        result = symbol_classifier(
            old_source="def helper() -> int:\n    return 1\n",
            new_source="@pytest.mark.gating\ndef helper() -> int:\n    return 1\n",
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, "an added decorator changes helper() behaviour"
        assert result.has_unattributed_changes is False, "the decorator line belongs to helper()"

    def test_removed_decorator_stays_flagged(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A removed decorator leaves no changed line, so it must stay flagged."""
        result = symbol_classifier(
            old_source='@pytest.mark.polarion("CNV-1234")\ndef helper() -> int:\n    return 1\n',
            new_source="def helper() -> int:\n    return 1\n",
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == set(), "a removed decorator adds no changed line to map"
        assert result.has_unattributed_changes is True, (
            "dropping a marker changes behaviour, so the unattributable deletion must not look clean"
        )

    @pytest.mark.parametrize(
        argnames="introspection",
        argvalues=[
            pytest.param("return __doc__", id="dunder-doc"),
            pytest.param('return getattr(object(), "__doc__")', id="getattr-dunder-doc"),
            pytest.param("return inspect.getdoc(object())", id="inspect-getdoc"),
            pytest.param('return ast.get_docstring(ast.parse("value = 1"))', id="ast-get-docstring"),
        ],
    )
    def test_runtime_docstring_read_keeps_the_docstring_edit_flagged(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
        introspection: str,
    ) -> None:
        """A docstring read at runtime is behaviour, so editing it is a real change."""
        old_source = (
            "import ast\n"
            "import inspect\n"
            "\n"
            "\n"
            "def helper():\n"
            '    """Old description."""\n'
            f"    {introspection}\n"
            "\n"
            "\n"
            "def other() -> int:\n"
            "    return 1\n"
        )
        new_source = old_source.replace("Old description.", "New description.").replace(
            "    return 1\n", "    # explain\n    return 1\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, (
            f"a docstring read through {introspection} makes the edit behavioural"
        )
        assert result.has_unattributed_changes is False, "the comment-only edit in other() is still ignored"

    def test_module_level_docstring_read_keeps_a_docstring_only_symbol(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A docstring read in another symbol makes the guard apply module-wide."""
        old_source = (
            "def foo() -> int:\n"
            '    """Old description."""\n'
            "    return 1\n"
            "\n\n"
            "def bar() -> str:\n"
            "    return foo.__doc__ or ''\n"
        )
        new_source = old_source.replace("Old description.", "New description.").replace(
            "    return foo.__doc__ or ''\n", "    return (foo.__doc__ or '').strip()\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"foo", "bar"}, (
            "bar() reads foo.__doc__, so the module-level guard must keep foo() despite its docstring-only edit"
        )
        assert result.has_unattributed_changes is False, "both changed lines belong to foo() or bar()"

    def test_module_sql_literal_edit_is_modified(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A module-level SQL literal is a value, not a docstring."""
        result = symbol_classifier(
            old_source='SQL = """\nSELECT 1;\n"""\n',
            new_source='SQL = """\nSELECT 2;\n"""\n',
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"SQL"}, "the literal value changed, so SQL is modified"
        assert result.has_unattributed_changes is False, "the literal lines belong to SQL"

    def test_returned_multiline_string_edit_is_modified(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A returned string literal is a value, not a docstring."""
        result = symbol_classifier(
            old_source='def helper() -> str:\n    return """\n    First value.\n    """\n',
            new_source='def helper() -> str:\n    return """\n    Second value.\n    """\n',
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, "the returned value changed, so helper() is modified"
        assert result.has_unattributed_changes is False, "the literal lines belong to helper()"

    def test_second_bare_string_expression_edit_is_modified(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """Only the first statement of a body can be a docstring."""
        result = symbol_classifier(
            old_source='def helper() -> int:\n    value = 1\n    """Historical note."""\n    return value\n',
            new_source='def helper() -> int:\n    value = 1\n    """Updated note."""\n    return value\n',
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, (
            "a bare string after a real statement is a value, so helper() is modified"
        )
        assert result.has_unattributed_changes is False, "the string line belongs to helper()"

    def test_docstring_only_conftest_edit_returns_nothing(self, tmp_path: Path) -> None:
        """A conftest edit that only touches a fixture docstring changes nothing."""
        old_source = (
            'import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    """Old fixture description."""\n    return 1\n'
        )
        new_source = old_source.replace("Old fixture description.", "New fixture description.")
        # The hunk heading names the enclosing fixture so the diff-to-function
        # parser attributes the docstring line to fixture_a.
        diff_content = (
            "--- a/conftest.py\n"
            "+++ b/conftest.py\n"
            "@@ -4,4 +4,4 @@ def fixture_a():\n"
            " @pytest.fixture()\n"
            " def fixture_a():\n"
            '-    """Old fixture description."""\n'
            '+    """New fixture description."""\n'
            "     return 1\n"
        )
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text(new_source)
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert modified_fixtures == set(), "a docstring-only fixture cannot affect depending tests"
        assert modified_functions == set(), "a docstring-only conftest changes nothing at all"

    def test_mixed_conftest_keeps_only_the_behavioral_fixture(self, git_repo: Path) -> None:
        """A docstring-only fixture next to a changed one is not reported even in a merged git diff hunk."""
        old_source = (
            "import pytest\n"
            "\n"
            "\n"
            "@pytest.fixture()\n"
            "def fixture_a():\n"
            '    """Old fixture description."""\n'
            "    return 1\n"
            "\n"
            "\n"
            "@pytest.fixture()\n"
            "def fixture_b():\n"
            "    return 2\n"
        )
        new_source = old_source.replace("Old fixture description.", "New fixture description.").replace(
            "    return 2\n", "    return 3\n"
        )
        commit_repo_files(repo_path=git_repo, files={"conftest.py": old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"conftest.py": new_source}, message="head")
        conftest_path = feature_paths["conftest.py"]

        _, diff_output, _ = run_command(
            command=["git", "diff", "-U3", "main...HEAD", "--", "conftest.py"],
            cwd=git_repo,
            check=True,
            verify_stderr=False,
        )
        hunk_headers = [line for line in diff_output.splitlines() if line.startswith("@@ ")]
        assert hunk_headers == ["@@ -3,10 +3,10 @@ import pytest"], (
            f"expected a single merged hunk headed by import pytest, got {hunk_headers}"
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=conftest_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        old_fixtures = {
            node.name: node
            for node in ast.parse(source=old_source).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(_is_fixture_decorator_standalone(decorator=decorator) for decorator in node.decorator_list)
        }
        new_fixtures = {
            node.name: node
            for node in ast.parse(source=new_source).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(_is_fixture_decorator_standalone(decorator=decorator) for decorator in node.decorator_list)
        }
        expected_fixtures = {
            name
            for name in old_fixtures.keys() & new_fixtures.keys()
            if not _nodes_behaviorally_equal(
                old_node=old_fixtures[name],
                new_node=new_fixtures[name],
                strip_docstrings=True,
            )
        }

        assert expected_fixtures == {"fixture_b"}, "AST comparison must identify only fixture_b as behaviorally changed"
        assert modified_fixtures == expected_fixtures, "only the fixture whose logic changed is affected"
        assert modified_functions == set(), "both changed items are fixtures"

    @pytest.mark.parametrize(
        argnames="fetched_old_source",
        argvalues=[
            pytest.param(None, id="old-source-unavailable"),
            pytest.param("def helper(:\n", id="old-source-unparseable"),
        ],
    )
    def test_unusable_old_source_keeps_the_docstring_edit_flagged(
        self, tmp_path: Path, fetched_old_source: str | None
    ) -> None:
        """Without a comparable base version a docstring edit must stay flagged."""
        new_source = 'def helper() -> int:\n    """New description."""\n    return 1\n'
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)
        diff_content = (
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1,3 +1,3 @@\n"
            " def helper() -> int:\n"
            '-    """Old description."""\n'
            '+    """New description."""\n'
            "     return 1\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=fetched_old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, (
            "without a comparable base version the analyzer cannot prove the docstring inert"
        )

    def test_duplicate_top_level_names_stay_flagged(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A name bound twice cannot be matched one-to-one, so it stays reported."""
        old_source = (
            "def helper() -> int:\n"
            '    """First helper."""\n'
            "    return 1\n"
            "\n"
            "\n"
            "def helper() -> int:\n"
            '    """Second helper."""\n'
            "    return 2\n"
            "\n"
            "\n"
            "def other() -> int:\n"
            "    return 3\n"
        )
        new_source = old_source.replace('"""Second helper."""', '"""Updated second helper."""').replace(
            "    return 3\n", "    return 4\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper", "other"}, (
            "a duplicated name cannot be verified against one definition, so it cannot be dropped"
        )

    def test_remote_deletion_keeps_the_deleted_symbol_without_pr_head_ref(self, tmp_path: Path) -> None:
        """Remote analysis must never compare the base version with itself.

        In remote no-checkout mode the local file is not the PR head, so the new
        version is unavailable and the deleted function must still be reported.
        """
        base_source = "def helper() -> int:\n    return 1\n\n\ndef other() -> int:\n    return 2\n"
        new_source = "def other() -> int:\n    return 2\n"
        file_path = tmp_path / "module.py"
        file_path.write_text(base_source)
        diff_content = "".join(
            difflib.unified_diff(
                base_source.splitlines(keepends=True),
                new_source.splitlines(keepends=True),
                fromfile="a/module.py",
                tofile="b/module.py",
            )
        )

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
            return_value=base_source,
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7},
                pr_diffs_cache={"module.py": diff_content},
                is_checkout=False,
                pr_head_ref=None,
            )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, (
            "the local file still holds the base version, so comparing it with itself would hide the deletion"
        )
        assert result.has_unattributed_changes is False, "the deleted definition is attributed to helper"

    def test_reordered_constant_and_default_argument_stays_flagged(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """Moving a definition above the constant it uses changes behaviour."""
        result = symbol_classifier(
            old_source="TIMEOUT = 30\n\n\ndef wait(seconds=TIMEOUT):\n    return seconds\n",
            new_source="def wait(seconds=TIMEOUT):\n    return seconds\n\n\nTIMEOUT = 30\n",
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"TIMEOUT", "wait"}, (
            "wait() now reads TIMEOUT before it is bound, so the reordered definition cannot be dropped"
        )

    def test_reordered_test_functions_stay_flagged(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A swapped definition order survives an unrelated docstring edit."""
        result = symbol_classifier(
            old_source="def test_one():\n    pass\n\n\ndef test_two():\n    pass\n",
            new_source='def test_two():\n    pass\n\n\ndef test_one():\n    """Documented."""\n    pass\n',
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"test_one", "test_two"}, (
            "collection order changed, so no reordered test function can be dismissed"
        )

    def test_import_rebinding_a_local_definition_stays_flagged(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """Re-pointing an import that also binds a local definition changes behaviour."""
        old_source = "from mod_a import helper\n\n\ndef helper():\n    return 1\n"
        new_source = "from mod_b import helper\n\n\ndef helper():\n    return 1\n"

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, (
            "helper is bound by both the import and the definition, so its unchanged def cannot be dismissed"
        )
        assert result.has_unattributed_changes is False, "the removed import binds helper, so nothing is unattributed"

    def test_multi_target_assignment_rebinding_stays_flagged(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A multi-target assignment binds its names ambiguously, so they stay flagged."""
        result = symbol_classifier(
            old_source="FOO = 1\nFOO = BAR = 2\n\n\ndef helper() -> int:\n    return FOO\n",
            new_source="FOO = 1\nFOO = BAR = 999\n\n\ndef helper() -> int:\n    return FOO\n",
        )

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "FOO" in result.modified_symbols, (
            "FOO is bound by two statements, so its value change cannot be dismissed as non-behavioural"
        )
        assert result.has_unattributed_changes is False, "the changed assignment is attributed to its own line"

    def test_control_flow_rebinding_keeps_the_symbol_flagged(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A name also bound inside a module-level if is never treated as unambiguous."""
        old_source = "FLAG = True\nFOO = (\n    1\n)\nif FLAG:\n    FOO = 2\n\n\ndef helper() -> int:\n    return 1\n"
        # The FOO assignment only loses indentation, but the control-flow binding
        # makes it ambiguous, so it cannot be proven non-behavioural.
        new_source = old_source.replace("    1\n", "        1\n").replace("    return 1\n", "    return 2\n")

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "FOO" in result.modified_symbols, (
            "FOO is also bound inside a module-level if, so its formatting-only edit cannot be dismissed"
        )

    def test_control_flow_rebinding_edit_is_never_reported_clean(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """Editing a name bound inside a module-level if must never look clean."""
        result = symbol_classifier(
            old_source="FLAG = True\nFOO = 1\nif FLAG:\n    FOO = 2\n",
            new_source="FLAG = True\nFOO = 1\nif FLAG:\n    FOO = 3\n",
        )

        assert result is None or "FOO" in result.modified_symbols, (
            "the module-level if maps to no symbol, so the analyzer must either fall back to file-level analysis "
            "or report FOO — never a clean file"
        )

    def test_deleted_function_docstring_beside_a_real_edit_is_attributed(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A deleted docstring line of an unchanged function is not unattributed."""
        old_source = 'def helper() -> int:\n    """Old."""\n    return 1\n\n\ndef other() -> int:\n    return 2\n'
        new_source = "def helper() -> int:\n    return 1\n\n\ndef other() -> int:\n    return 3\n"

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"other"}, "helper() keeps its behaviour, so only other() is modified"
        assert result.has_unattributed_changes is False, (
            "the deleted docstring line belongs to the behaviourally equal helper()"
        )

    def test_deleted_module_docstring_beside_a_real_edit_is_attributed(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A deleted module docstring is non-behavioural, so it is attributed."""
        old_source = (
            '"""Module description."""\n\n\ndef helper() -> int:\n    return 1\n\n\ndef other() -> int:\n    return 2\n'
        )
        new_source = "def helper() -> int:\n    return 1\n\n\ndef other() -> int:\n    return 3\n"

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"other"}, (
            "the module docstring belongs to no symbol, so only other() is modified"
        )
        assert result.has_unattributed_changes is False, "a deleted module docstring holds no code"

    @pytest.mark.parametrize(
        argnames="introspection_import",
        argvalues=[
            pytest.param("from inspect import getdoc as _read_doc", id="aliased-inspect-getdoc"),
            pytest.param("from functools import wraps as wrap_fn", id="aliased-functools-wraps"),
            pytest.param("import doctest as dt", id="aliased-doctest"),
            pytest.param("import pydoc", id="pydoc"),
        ],
    )
    def test_aliased_runtime_docstring_use_keeps_the_edit_flagged(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
        introspection_import: str,
    ) -> None:
        """An aliased import still makes docstrings behavioural module-wide."""
        old_source = f'{introspection_import}\n\n\ndef helper():\n    """Old description."""\n    return 1\n'
        new_source = old_source.replace("Old description.", "New description.")

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, (
            f"a docstring read through the aliased import {introspection_import!r} makes the edit behavioural"
        )

    def test_duplicate_class_member_name_stays_flagged(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A method defined twice cannot be matched one-to-one, so it stays reported."""
        old_source = (
            "class Service:\n"
            "    def run(self) -> int:\n"
            '        """First description."""\n'
            "        return 1\n"
            "\n"
            "    def run(self) -> int:\n"
            '        """Second description."""\n'
            "        return 2\n"
            "\n"
            "    def stop(self) -> int:\n"
            "        return 3\n"
        )
        # The duplicate run(), not the real edit, is the docstring one.
        new_source = old_source.replace('"""Second description."""', '"""Updated second description."""').replace(
            "        return 3\n", "        return 4\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"Service"}, "the class holds a behavioural change"
        assert result.modified_members == {"Service": {"run", "stop"}}, (
            "the duplicated run() cannot be verified against one member, so its docstring edit stays flagged"
        )

    def test_duplicate_conftest_fixture_name_survives_the_filter(self) -> None:
        """A fixture defined twice cannot be dismissed by the behavioural filter."""
        old_source = (
            "import pytest\n"
            "\n"
            "DEFAULT_VALUE = 1\n"
            "\n\n"
            "@pytest.fixture()\n"
            "def fixture_a():\n"
            '    """First description."""\n'
            "    return 1\n"
            "\n\n"
            "@pytest.fixture()\n"
            "def fixture_a():\n"
            '    """Second description."""\n'
            "    return 2\n"
        )
        # The module-level edit keeps the whole-file check from short-circuiting.
        new_source = old_source.replace('"""Second description."""', '"""Updated second description."""').replace(
            "DEFAULT_VALUE = 1\n", "DEFAULT_VALUE = 2\n"
        )

        remaining = _drop_non_behavioral_conftest_items(
            names={"fixture_a"},
            old_source=old_source,
            new_source=new_source,
            file_path=Path("/repo/conftest.py"),
        )

        assert remaining == {"fixture_a"}, (
            "the duplicate fixture name cannot be matched to one definition, so it must survive the filter"
        )

    def test_precomputed_conftest_cache_skips_reanalysis(self, tmp_path: Path) -> None:
        """A cached conftest result is reused instead of re-analysing the file."""
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text("")
        marked_test = MarkedTest(
            file_path=tmp_path / "test_module.py",
            test_name="test_example",
            node_id="tests/test_module.py::test_example",
            dependencies={conftest_path},
            fixtures={"fixture_a"},
        )
        fixtures_dict = {"fixture_a": Fixture(name="fixture_a", file_path=conftest_path)}

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._extract_modified_items_from_conftest"
        ) as extract_modified_items:
            result = _check_test_impact(
                node_id=marked_test.node_id,
                marked_test=marked_test,
                changed_set={conftest_path},
                repo_root=tmp_path,
                fixtures_dict=fixtures_dict,
                base_branch="main",
                github_pr_info=None,
                conftest_modified_items_cache={conftest_path: ({"fixture_a"}, set())},
            )

        extract_modified_items.assert_not_called()
        assert result is not None, "the test uses a cached modified fixture, so it is affected"
        assert result["dependencies"] == ["conftest.py (fixtures: fixture_a)"], (
            "the cached fixture set drives the impact instead of a fresh conftest analysis"
        )

    def test_try_except_fixture_rebinding_survives_the_conftest_filter(self) -> None:
        """A fixture also rebound inside try/except cannot be proven non-behavioural."""
        old_source = (
            "import pytest\n"
            "\n\n"
            "@pytest.fixture()\n"
            "def my_fixture():\n"
            "    return 1\n"
            "\n\n"
            "try:\n"
            "    import optional_module\n"
            "except ImportError:\n"
            "    def my_fixture():\n"
            "        return 2\n"
        )
        new_source = old_source.replace("        return 2\n", "        return 999\n")

        remaining = _drop_non_behavioral_conftest_items(
            names={"my_fixture"},
            old_source=old_source,
            new_source=new_source,
            file_path=Path("/repo/conftest.py"),
        )

        assert remaining == {"my_fixture"}, (
            "my_fixture is bound by both the top-level fixture and the except branch, so the "
            "return-value edit cannot be dismissed as non-behavioural"
        )

    def test_try_except_fixture_rebinding_is_never_reported_clean(self, tmp_path: Path) -> None:
        """Editing the except-branch fixture must never produce an empty change set."""
        old_source = (
            "import pytest\n"
            "\n\n"
            "@pytest.fixture()\n"
            "def my_fixture():\n"
            "    return 1\n"
            "\n\n"
            "try:\n"
            "    import optional_module\n"
            "except ImportError:\n"
            "    def my_fixture():\n"
            "        return 2\n"
        )
        new_source = old_source.replace("        return 2\n", "        return 999\n")
        diff_content = (
            "--- a/conftest.py\n"
            "+++ b/conftest.py\n"
            "@@ -11,3 +11,3 @@ def my_fixture():\n"
            " except ImportError:\n"
            "     def my_fixture():\n"
            "-        return 2\n"
            "+        return 999\n"
        )
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text(new_source)
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert (modified_fixtures, modified_functions) != (set(), set()), (
            "the except-branch edit must never be reported as a clean conftest; the conservative "
            "structural fallback is the weakest acceptable outcome"
        )

    def test_star_import_inside_except_makes_every_definition_ambiguous(self) -> None:
        """A star import can rebind any name, so no definition is provable."""
        source = (
            "try:\n"
            "    import optional_module\n"
            "except ImportError:\n"
            "    from fallback import *\n"
            "\n\n"
            "def my_fixture() -> int:\n"
            "    return 1\n"
        )

        definition_nodes = _build_unambiguous_definition_nodes(body=ast.parse(source=source).body)

        assert definition_nodes == {}, (
            "the star import inside the except branch rebinds arbitrary names, so no definition "
            "can be matched one-to-one and the whole body stays ambiguous"
        )

    @pytest.mark.parametrize(
        argnames=("binding_statement", "rebinding_names"),
        argvalues=[
            pytest.param(
                "match SUBJECT:\n    case [item]:\n        helper = item\n",
                {"helper"},
                id="match-body-rebinding",
            ),
            pytest.param(
                "match SUBJECT:\n    case [helper]:\n        pass\n",
                {"helper"},
                id="case-capture-pattern",
            ),
            pytest.param("for helper in ITEMS:\n    pass\n", {"helper"}, id="for-target"),
            pytest.param("with CONTEXT as helper:\n    pass\n", {"helper"}, id="with-target"),
            pytest.param(
                "try:\n    pass\nexcept ValueError as helper:\n    pass\n",
                {"helper"},
                id="except-as-target",
            ),
            pytest.param("helper = (X := 2)\n", {"helper", "X"}, id="walrus-target"),
        ],
    )
    def test_control_flow_binding_keeps_names_out_of_the_unambiguous_map(
        self,
        binding_statement: str,
        rebinding_names: set[str],
    ) -> None:
        """Every binding construct, not only ``def``, owns the names it binds."""
        source = f"def helper() -> int:\n    return 1\n\n\ndef other() -> int:\n    return 2\n\n\n{binding_statement}"

        definition_nodes = _build_unambiguous_definition_nodes(body=ast.parse(source=source).body)

        assert set(definition_nodes) == {"other"}, (
            f"only other is bound once, so the ambiguous names must stay out of the map: {binding_statement!r}"
        )
        assert rebinding_names.isdisjoint(definition_nodes), (
            f"{sorted(rebinding_names)} are bound by a second statement, so they cannot be proven unchanged"
        )

    def test_repeated_statement_around_a_moved_definition_keeps_it_flagged(self) -> None:
        """Identical statements on both sides of a move must not hide the move."""
        old_source = "tick()\nTIMEOUT = 30\ntick()\n"
        new_source = "tick()\ntick()\nTIMEOUT = 30\n"
        old_body = ast.parse(source=old_source).body
        new_body = ast.parse(source=new_source).body
        old_nodes = _build_unambiguous_definition_nodes(body=old_body)
        new_nodes = _build_unambiguous_definition_nodes(body=new_body)

        order_preserved = _definition_order_preserved(
            old_body=old_body,
            new_body=new_body,
            old_nodes=old_nodes,
            new_nodes=new_nodes,
        )
        remaining = _drop_non_behavioral_conftest_items(
            names={"TIMEOUT"},
            old_source=old_source,
            new_source=new_source,
            file_path=Path("/repo/conftest.py"),
        )

        assert order_preserved is False, (
            "TIMEOUT moved after the repeated tick() call, so the shared statements did not keep their order"
        )
        assert remaining == {"TIMEOUT"}, (
            "a moved definition can change behaviour even with an identical AST, so it stays flagged"
        )

    def test_class_member_docstring_deletion_beside_a_real_member_edit_is_attributed(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A deleted docstring line of an unchanged member is not unattributed."""
        old_source = (
            "class Service:\n"
            "    def first(self) -> int:\n"
            '        """Old."""\n'
            "        return 1\n"
            "\n"
            "    def second(self) -> int:\n"
            "        return 2\n"
        )
        new_source = old_source.replace('        """Old."""\n', "").replace("        return 2\n", "        return 3\n")

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"Service"}, "the class holds a behavioural change in second()"
        assert result.modified_members == {"Service": {"second"}}, (
            "first() is behaviourally equal, so its docstring deletion belongs to it and only second() is modified"
        )
        assert result.has_unattributed_changes is False, (
            "the deleted docstring line is attributed to the unchanged first() member"
        )

    @pytest.mark.parametrize(
        argnames=("old_header", "new_header"),
        argvalues=[
            pytest.param(
                '"""Old module description."""\n',
                '"""New module description."""\n',
                id="docstring-edited",
            ),
            pytest.param("", "# Explains the module.\n", id="comment-added"),
        ],
    )
    def test_module_header_edit_beside_a_real_function_edit_is_attributed(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
        old_header: str,
        new_header: str,
    ) -> None:
        """A module docstring or comment edit belongs to no symbol but is still attributed."""
        body = "def helper() -> int:\n    return 1\n\n\ndef other() -> int:\n    return 2\n"
        old_source = f"{old_header}\n\n{body}"
        new_source = f"{new_header}\n\n{body}".replace("    return 2\n", "    return 3\n")

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"other"}, (
            "the module header reaches no AST, so only the function whose logic changed is modified"
        )
        assert result.has_unattributed_changes is False, (
            "a module docstring or comment line holds no code, so it is not an unattributed change"
        )

    def test_added_file_skips_the_base_source_fetch(self, tmp_path: Path) -> None:
        """A file added by the PR has no base version to fetch."""
        new_source = "def helper() -> int:\n    return 1\n"
        diff_content = "".join(
            difflib.unified_diff(
                [],
                new_source.splitlines(keepends=True),
                fromfile="a/module.py",
                tofile="b/module.py",
            )
        )
        file_path = tmp_path / "module.py"
        file_path.write_text(new_source)
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source") as fetch_old_source,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
                file_status="added",
            )

        fetch_old_source.assert_not_called()
        assert result is not None, "an added file with a readable new version must be classified"
        assert result.new_symbols == {"helper"}, "every symbol of an added file is a new symbol"
        assert result.modified_symbols == set(), "an added file modifies no existing symbol"

    def test_conftest_analysis_reads_each_version_once(self, tmp_path: Path) -> None:
        """Both conftest versions are fetched once and reused by every filter."""
        old_source = "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"
        new_source = old_source.replace("    return 1\n", "    return 2\n")
        diff_content = (
            "--- a/conftest.py\n"
            "+++ b/conftest.py\n"
            "@@ -4,4 +4,4 @@ def fixture_a():\n"
            " @pytest.fixture()\n"
            " def fixture_a():\n"
            "-    return 1\n"
            "+    return 2\n"
        )
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text(new_source)
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ) as fetch_old_source,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ) as read_new_source,
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert fetch_old_source.call_count == 1, (
            "the base version is read once and reused by the fixture, symbol and behavioural filters"
        )
        assert read_new_source.call_count == 1, (
            "the new version is read once and reused by the fixture, symbol and behavioural filters"
        )
        assert modified_fixtures == {"fixture_a"}, "the fixture whose body changed is the only affected one"
        assert modified_functions == set(), "the changed item is a fixture, not a plain function"

    def test_added_hash_line_inside_a_string_literal_is_not_exempted(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A ``#`` line inside a module-level string literal is data, not a comment."""
        old_source = 'register("""\nline1\n""")\n'
        new_source = 'register("""\nline1\n# added header\n""")\n'

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.has_unattributed_changes is True, (
            "the added line lives inside a string literal, so it is executable module-level data "
            "and cannot be exempted as a comment"
        )

    def test_added_hash_line_inside_a_runtime_read_docstring_is_not_exempted(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A module docstring read through ``__doc__`` carries its ``#`` lines to runtime."""
        old_source = '"""\nIntro\n"""\n\nDOCS = __doc__\n'
        new_source = '"""\nIntro\n# heading\n"""\n\nDOCS = __doc__\n'

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.has_unattributed_changes is True, (
            "the docstring is read at runtime, so the added line changes DOCS and must never look clean"
        )

    def test_module_docstring_range_ignores_a_docstring_sharing_its_line_with_code(self) -> None:
        """A docstring that shares its line with a statement has no pure line range."""
        module = ast.parse(source='"""Doc."""; run_setup()\n')

        assert _module_docstring_range(module=module) is None, (
            "line 1 also holds run_setup(), so exempting it as docstring-only would hide code"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source"),
        argvalues=[
            pytest.param('"""Doc."""\n', '"""Doc."""; run_setup()\n', id="code-added-on-the-docstring-line"),
            pytest.param(
                '"""Doc."""\nrun_setup(1)\n',
                '"""Doc."""; run_setup(2)\n',
                id="code-changed-on-the-docstring-line",
            ),
        ],
    )
    def test_code_sharing_the_module_docstring_line_is_not_exempted(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
        old_source: str,
        new_source: str,
    ) -> None:
        """Executable code on the module docstring line is not part of the docstring."""
        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is None or result.has_unattributed_changes is True, (
            "the changed docstring line also holds run_setup(), so it cannot be exempted as a header edit"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source"),
        argvalues=[
            pytest.param(
                '"""Module docs."""\n\n\ndef dead() -> int:\n    return 0\n\n\ndef helper() -> int:\n    return 1\n',
                "\n\ndef helper() -> int:\n    return 1\n",
                id="module-docstring",
            ),
            pytest.param(
                'def helper() -> int:\n    """Helper docs."""\n    return 1\n\n\ndef dead() -> int:\n    return 0\n',
                "def helper() -> int:\n    return 1\n",
                id="function-docstring",
            ),
        ],
    )
    def test_pure_deletion_of_a_dead_function_beside_a_deleted_docstring_is_attributed(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
        old_source: str,
        new_source: str,
    ) -> None:
        """A deleted docstring line must not make the deleted dead function unattributed."""
        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"dead"}, (
            "only the removed dead function changes behaviour; the deleted docstring lines are non-behavioural"
        )
        assert result.has_unattributed_changes is False, (
            "every deleted line belongs to the removed dead function or a docstring"
        )

    def test_method_docstring_deletion_beside_a_module_function_edit_is_attributed(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A deleted method docstring is not mistaken for a module-level change."""
        old_source = (
            "class S:\n"
            "    def go(self) -> int:\n"
            '        """Docs."""\n'
            "        return 1\n"
            "\n\n"
            "def other() -> int:\n"
            "    return 2\n"
        )
        new_source = old_source.replace('        """Docs."""\n', "").replace("    return 2\n", "    return 3\n")

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"other"}, (
            "S is behaviourally unchanged, so only the module-level function whose logic changed is modified"
        )
        assert result.has_unattributed_changes is False, (
            "the deleted docstring belongs to the unchanged S.go member, so nothing is unattributed"
        )

    def test_method_comment_deletion_in_one_class_beside_an_edit_in_another_is_attributed(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A deleted class member comment is not attributed to a different class."""
        old_source = (
            "class A:\n"
            "    def go(self) -> int:\n"
            "        # comment\n"
            "        return 1\n"
            "\n\n"
            "class B:\n"
            "    def go(self) -> int:\n"
            "        return 2\n"
        )
        new_source = old_source.replace("        # comment\n", "").replace("        return 2\n", "        return 3\n")

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"B"}, (
            "A is behaviourally unchanged, so the deleted comment stays with A and only B is modified"
        )
        assert result.modified_members == {"B": {"go"}}, "the behavioural change is inside B.go"
        assert result.has_unattributed_changes is False, "the deleted comment line belongs to the unchanged A.go member"

    def test_remote_conftest_diff_failure_without_a_new_source_is_structural(self, tmp_path: Path) -> None:
        """Neither a diff nor a PR-head source means the conftest change is structural."""
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text("def helper() -> int:\n    return 1\n")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_modified_function_names",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value="def helper() -> int:\n    return 0\n",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=None,
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "org/repo", "pr_number": 1234},
                is_checkout=False,
                pr_head_ref=None,
            )

        assert (modified_fixtures, modified_functions) == (None, None), (
            "a remote failure with no PR-head source must flag every depending test instead of "
            "reporting an empty, clean set"
        )

    def test_multiline_string_closing_line_with_trailing_comment_is_not_a_standalone_comment(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A closing quotes line that also holds ``# note`` carries string data, not a comment."""
        result = symbol_classifier(
            old_source='register(\n    """\nline1\n"""  # note\n)\n',
            new_source='register(\n    """\nline1\nCHANGED"""  # note\n)\n',
        )

        assert result is None or result.has_unattributed_changes is True, (
            "the changed line ends the triple-quoted string before the comment, so it changes the literal "
            "value and must never be exempted as a standalone comment"
        )

    def test_remote_conftest_pure_deletion_classifies_the_fixture_from_base_source(self, tmp_path: Path) -> None:
        """Without a PR-head source the fixture decorator is still read from the base version."""
        base_source = "import pytest\n\n\n@pytest.fixture()\ndef vm_fixture():\n    setup = 1\n    return setup\n"
        new_source = "import pytest\n\n\n@pytest.fixture()\ndef vm_fixture():\n    return setup\n"
        diff_content = (
            "--- a/conftest.py\n"
            "+++ b/conftest.py\n"
            "@@ -5,2 +5,1 @@ def vm_fixture():\n"
            "-    setup = 1\n"
            "     return setup\n"
        )
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text(new_source)

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=base_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=None,
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7},
                pr_diffs_cache={"conftest.py": diff_content},
                is_checkout=False,
                pr_head_ref="headsha",
            )

        assert modified_fixtures == {"vm_fixture"}, (
            "the base version still holds @pytest.fixture(), so the deleted fixture body must be classified "
            "as a fixture and not as a plain function"
        )
        assert modified_functions == set(), "vm_fixture is a fixture, so no plain function is modified"

    def test_removed_fixture_decorator_keeps_the_fixture_classification(self, tmp_path: Path) -> None:
        """A fixture whose decorator was removed is still a fixture on the base side."""
        base_source = "import pytest\n\n\n@pytest.fixture()\ndef vm_fixture():\n    return 1\n"
        new_source = "import pytest\n\n\ndef vm_fixture():\n    return 1\n"
        diff_content = (
            "--- a/conftest.py\n"
            "+++ b/conftest.py\n"
            "@@ -4,2 +4,1 @@\n"
            "-@pytest.fixture()\n"
            " def vm_fixture():\n"
            "     return 1\n"
        )
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text(new_source)

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=base_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
                pr_diffs_cache={"conftest.py": diff_content},
            )

        assert modified_fixtures == {"vm_fixture"}, (
            "dropping @pytest.fixture() changes behaviour, and the base decorator proves vm_fixture is a fixture"
        )
        assert modified_functions == set(), "the changed item is a fixture, not a plain function"

    @pytest.mark.parametrize(
        argnames="modified_function_names",
        argvalues=[
            pytest.param({"vm_fixture"}, id="diff-names-known"),
            pytest.param(None, id="diff-unavailable"),
        ],
    )
    def test_conftest_without_any_readable_revision_flags_every_dependent_test(
        self, tmp_path: Path, modified_function_names: set[str] | None
    ) -> None:
        """No diff and no parseable revision means the conftest change is structural."""
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text("def vm_fixture():\n    return 1\n")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_modified_function_names",
                return_value=modified_function_names,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=None,
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7},
                is_checkout=False,
                pr_head_ref=None,
            )

        assert (modified_fixtures, modified_functions) == (None, None), (
            "with neither version parseable the fixture cannot be told apart from a plain function, "
            "so every depending test must be flagged instead of reporting a clean result"
        )

    def test_diff_failure_with_only_an_unparsable_new_conftest_is_structural(self, tmp_path: Path) -> None:
        """A diff failure plus an unparsable PR-head conftest has no fixture list to fall back on."""
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text("def helper(:\n")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_modified_function_names",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value="import pytest\n",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value="def helper(:\n",
            ),
        ):
            result = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result == (None, None), (
            "an unparsable new revision yields no fixtures to return conservatively, so every depending "
            "test must be flagged instead of reporting a clean empty set"
        )

    def test_empty_modified_names_with_no_parsable_conftest_revision_is_structural(self, tmp_path: Path) -> None:
        """An empty name set with no parsable revision says nothing about what changed."""
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text("def helper(:\n")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_modified_function_names",
                return_value=set(),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value="def helper(:\n",
            ),
        ):
            result = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result == (None, None), (
            "an empty name set plus an unparsable revision cannot prove nothing changed, so every "
            "depending test must be flagged instead of reporting a clean empty set"
        )

    def test_module_level_reordering_keeps_the_docstring_only_member_flagged(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """A swapped class order makes every member narrowing untrustworthy."""
        old_source = (
            "class A:\n"
            "    def first(self) -> int:\n"
            '        """Old."""\n'
            "        return 1\n"
            "\n"
            "    def second(self) -> int:\n"
            "        return 2\n"
            "\n\n"
            "class B:\n"
            "    def run(self) -> int:\n"
            "        return 3\n"
        )
        new_source = (
            "class B:\n"
            "    def run(self) -> int:\n"
            "        return 3\n"
            "\n\n"
            "class A:\n"
            "    def first(self) -> int:\n"
            '        """New."""\n'
            "        return 1\n"
            "\n"
            "    def second(self) -> int:\n"
            "        return 20\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "A" in result.modified_symbols, (
            "A holds a real behavioural change in second(), so the reordered class must stay flagged"
        )
        class_members = result.modified_members.get("A")
        assert class_members is not None, "A is flagged, so its modified members must be reported"
        assert "first" in class_members, (
            "the swapped module-level order makes a docstring-only edit unverifiable, so first() must not be "
            "narrowed away as a non-behavioural member"
        )

    def test_moved_helper_across_replaced_import_stays_modified(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """Moving a def across a replaced import can change default-arg binding and must keep it flagged."""
        old_source = (
            "from math import floor as convert\n"
            "\n\n"
            "def helper(value=convert(1.5)):\n"
            '    """old"""\n'
            "    return value\n"
            "\n\n"
            "from math import trunc as convert\n"
        )
        new_source = (
            "from math import floor as convert\n"
            "from math import ceil as convert\n"
            "\n\n"
            "def helper(value=convert(1.5)):\n"
            '    """new"""\n'
            "    return value\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "helper" in result.modified_symbols, (
            "replacing an import before helper changes execution order, so helper must not be dropped"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source", "expected_modified", "expected_new"),
        argvalues=[
            pytest.param(
                'def helper() -> int:\n    """Old."""\n    return 1\n',
                'def helper() -> int:\n    """New."""\n    return 1\n\n\ndef extra() -> int:\n    return 2\n',
                set(),
                {"extra"},
                id="added-other-def",
            ),
            pytest.param(
                'def helper() -> int:\n    """Old."""\n    return 1\n\n\ndef other() -> int:\n    return 2\n',
                'def helper() -> int:\n    """New."""\n    return 1\n\n\ndef other() -> int:\n    return 3\n',
                {"other"},
                set(),
                id="edited-other-def",
            ),
            pytest.param(
                'def helper() -> int:\n    """Old."""\n    return 1\n\n\ndef dead() -> int:\n    return 2\n',
                'def helper() -> int:\n    """New."""\n    return 1\n',
                {"dead"},
                set(),
                id="deleted-other-def",
            ),
            pytest.param(
                '"""Old module doc."""\n\n\ndef helper() -> int:\n    """Old."""\n    return 1\n',
                '"""New module doc."""\n\n\ndef helper() -> int:\n    """New."""\n    return 1\n',
                set(),
                set(),
                id="edited-leading-module-docstring",
            ),
        ],
    )
    def test_unchanged_surrounding_execution_order_still_drops_docstring_only_helper(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
        old_source: str,
        new_source: str,
        expected_modified: set[str],
        expected_new: set[str],
    ) -> None:
        """Adding, editing, or deleting defs or strippable docstrings keeps order preserved for helper."""
        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "helper" not in result.modified_symbols, (
            "helper has only a docstring edit and surrounding executable order is unchanged"
        )
        assert result.modified_symbols == expected_modified, (
            f"expected modified_symbols {expected_modified}, got {result.modified_symbols}"
        )
        assert result.new_symbols == expected_new, f"expected new_symbols {expected_new}, got {result.new_symbols}"

    def test_reformatted_function_header_beside_behavioral_edit_is_not_readded_as_removal(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """Reformatting ``def helper(value):`` must not re-add ``helper`` via removal extraction."""
        old_source = "def helper(value):\n    return value\n\n\ndef other():\n    return 1\n"
        new_source = "def helper( value ):\n    return value\n\n\ndef other():\n    return 2\n"

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"other"}, (
            "reformatting helper's header changes no behaviour and must not stay in modified_symbols"
        )
        assert result.has_unattributed_changes is False, "reformatted header is attributed to non-behavioral helper"

    def test_reformatted_class_method_header_beside_behavioral_edit_keeps_member_narrowing(
        self, symbol_classifier: Callable[..., SymbolClassification | None]
    ) -> None:
        """Reformatting a method header must not flag that method as modified or removed."""
        old_source = (
            "class Service:\n"
            "    def method_a(self, value):\n"
            "        return value\n"
            "\n"
            "    def method_b(self):\n"
            "        return 1\n"
        )
        new_source = (
            "class Service:\n"
            "    def method_a(self,  value):\n"
            "        return value\n"
            "\n"
            "    def method_b(self):\n"
            "        return 2\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"Service"}, "only the enclosing class should be reported"
        assert result.modified_members == {"Service": {"method_b"}}, (
            "only method_b changed behaviour; reformatted method_a must not leak into modified_members"
        )
        assert result.has_unattributed_changes is False, "method header reformatting is fully attributed"

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source"),
        argvalues=[
            pytest.param(
                "def helper():\n    return 1\n\n\ndef other():\n    return 2\n",
                "def other():\n    return 2\n",
                id="genuine-function-deletion",
            ),
            pytest.param(
                "def helper():\n    return 1\n\n\ndef other():\n    return 2\n",
                "from mod import helper\n\n\ndef other():\n    return 2\n",
                id="function-replaced-by-import-rebind",
            ),
        ],
    )
    def test_genuine_deletion_and_import_rebind_keep_symbol_modified(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
        old_source: str,
        new_source: str,
    ) -> None:
        """Genuine deletions and import rebinds must still keep the removed symbol flagged."""
        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "helper" in result.modified_symbols, (
            "a genuinely deleted or rebound definition must remain in modified_symbols"
        )

    def test_pure_addition_shadowing_existing_import_stays_modified(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
    ) -> None:
        """Pure-addition rebinding below an unchanged import stays in modified_symbols, not new_symbols."""
        old_source = "from helpers import shared_fix\n"
        new_source = "from helpers import shared_fix\nshared_fix = wrap(shared_fix)\n"

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "pure-addition shadowing of an existing import must return a SymbolClassification"
        assert "shared_fix" in result.modified_symbols, (
            f"shadowing existing import shared_fix must keep it in modified_symbols, got {result.modified_symbols}"
        )
        assert "shared_fix" not in result.new_symbols, (
            f"shadowing existing import shared_fix must not classify it as new_symbols, got {result.new_symbols}"
        )

    def test_deleting_star_import_and_adding_function_keeps_symbol_modified(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
    ) -> None:
        """Deleting a base star import keeps a newly added symbol in modified_symbols rather than new_symbols."""
        old_source = "from legacy import *\n"
        new_source = "def foo() -> int:\n    return 1\n"

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "deleting a star import and adding a function must return a SymbolClassification"
        assert "foo" in result.modified_symbols, (
            f"foo may replace a symbol from the deleted star import and must stay in modified_symbols, "
            f"got {result.modified_symbols}"
        )
        assert result.new_symbols == set(), (
            f"base star import must prevent classifying foo in new_symbols, got {result.new_symbols}"
        )

    def test_pure_deletion_leaving_syntax_invalid_new_source_returns_none(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
    ) -> None:
        """A pure-deletion diff leaving syntax-invalid new source must fail closed and return None."""
        old_source = "def helper():\n    return 1\n"
        new_source = "def helper():\n"

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is None, f"pure-deletion diff leaving syntax-invalid new_source must return None, got {result}"

    def test_inserted_side_effect_assignment_before_default_arg_keeps_docstring_helper_modified(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
    ) -> None:
        """Inserting a mutating assignment before a def with an evaluated default keeps helper modified."""
        old_source = 'settings = ["old"]\n\n\ndef helper(value=tuple(settings)):\n    """Old."""\n    return value\n'
        new_source = (
            'settings = ["old"]\n'
            'marker = settings.append("new")\n\n\n'
            "def helper(value=tuple(settings)):\n"
            '    """New."""\n'
            "    return value\n"
        )

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert "helper" in result.modified_symbols, (
            f"inserting a side-effect assignment before helper's default evaluation must keep helper "
            f"in modified_symbols, got {result.modified_symbols}"
        )

    def test_deleted_column_zero_from_line_in_module_docstring_is_not_misread_as_deleted_import(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
    ) -> None:
        """Deleting a column-zero 'from ...' line inside a module docstring must not be parsed as an import."""
        old_source = '"""Example usage:\nfrom example import helper\n"""\n\n\ndef other() -> int:\n    return 1\n'
        new_source = '"""Example usage:\n"""\n\n\ndef other() -> int:\n    return 2\n'

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"other"}, (
            f"deleting docstring prose starting with 'from ' must not report helper as modified, "
            f"got {result.modified_symbols}"
        )
        assert result.has_unattributed_changes is False, (
            "deleting a line inside a strippable leading module docstring must remain attributed"
        )

    def test_added_column_zero_from_line_in_module_docstring_is_not_misread_as_added_import(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
    ) -> None:
        """Adding a column-zero 'from ...' line inside a module docstring must not be parsed as an import."""
        old_source = '"""Example usage:\n"""\n\n\ndef other() -> int:\n    return 1\n'
        new_source = '"""Example usage:\nfrom now on it returns 2\n"""\n\n\ndef other() -> int:\n    return 2\n'

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert result.modified_symbols == {"other"}, (
            f"adding docstring prose starting with 'from ' must not report extra modified symbols, "
            f"got {result.modified_symbols}"
        )
        assert result.has_unattributed_changes is False, (
            "adding a line inside a strippable leading module docstring must remain attributed"
        )

    def test_deleted_runtime_module_docstring_with_unavailable_old_source_sets_flag(self, tmp_path: Path) -> None:
        """Deleting a module docstring when old_module is None sets has_runtime_docstring_change."""
        file_path = tmp_path / "module.py"
        new_source = "DOCS = __doc__\n\n\ndef helper() -> int:\n    return 1\n"
        file_path.write_text(data=new_source, encoding="utf-8")
        diff_content = (
            '--- a/module.py\n+++ b/module.py\n@@ -1,4 +1,2 @@\n-"""Old module docs."""\n-\n DOCS = __doc__\n'
        )
        mock_result = MagicMock(returncode=0, stdout=diff_content, stderr="")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "a pure-deletion diff with parsable new source must return a SymbolClassification"
        assert result.has_runtime_docstring_change is True, (
            "deleting a runtime-observable module docstring when old_module is None must set "
            "has_runtime_docstring_change"
        )

    @pytest.mark.parametrize(
        argnames=("new_value", "new_other", "expect_helper_modified"),
        argvalues=[
            pytest.param(2, 1, True, id="tainted-call-chain"),
            pytest.param(1, 2, False, id="unrelated-constant"),
        ],
    )
    def test_eager_default_call_chain_propagation(
        self,
        symbol_classifier: Callable[..., SymbolClassification | None],
        new_value: int,
        new_other: int,
        expect_helper_modified: bool,
    ) -> None:
        """Changing a constant read via a default-argument call chain keeps a docstring-edited helper modified."""
        old_source = textwrap.dedent("""\
            VALUE = 1
            OTHER = 1


            def get_value() -> int:
                return VALUE


            def helper(value: int = get_value()) -> int:
                \"\"\"old\"\"\"
                return value
        """)
        new_source = textwrap.dedent(f"""\
            VALUE = {new_value}
            OTHER = {new_other}


            def get_value() -> int:
                return VALUE


            def helper(value: int = get_value()) -> int:
                \"\"\"new\"\"\"
                return value
        """)

        result = symbol_classifier(old_source=old_source, new_source=new_source)

        assert result is not None, "a resolvable diff must produce a classification, not None"
        assert ("helper" in result.modified_symbols) is expect_helper_modified, (
            f"VALUE=1->{new_value}, OTHER=1->{new_other} expected helper in modified_symbols "
            f"to be {expect_helper_modified}, got {result.modified_symbols}"
        )


class TestFetchOldFileSourceRevision:
    """The old file must come from the revision the diff was computed against."""

    @staticmethod
    def _json_response(payload: dict) -> MagicMock:
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(payload).encode()
        return response

    def test_local_mode_reads_the_merge_base(self, tmp_path: Path) -> None:
        """``git diff main...HEAD`` is relative to the merge base, not to main's tip."""
        file_path = tmp_path / "module.py"
        file_path.write_text(data="def helper():\n    return True\n", encoding="utf-8")
        merge_base_result = MagicMock(returncode=0, stdout="mergebasesha\n", stderr="")
        show_result = MagicMock(returncode=0, stdout="def helper():\n    return False\n", stderr="")
        ls_tree_result = MagicMock(returncode=0, stdout="100644 blob abcdef1234567890\tmodule.py\n", stderr="")

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
            side_effect=[merge_base_result, show_result, ls_tree_result],
        ) as run_mock:
            content = _fetch_old_file_source(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert content == "def helper():\n    return False\n", "the base content must be returned"
        commands = [call.args[0] for call in run_mock.call_args_list]
        assert commands == [
            ["git", "merge-base", "main", "HEAD"],
            ["git", "show", "mergebasesha:module.py"],
            ["git", "ls-tree", "mergebasesha", "--", "module.py"],
        ], f"the file must be read from the merge base and verified as a regular blob, not from main: {commands}"

    def test_local_mode_unresolvable_merge_base_is_conservative(self, tmp_path: Path) -> None:
        """Without a merge base the old content is unknown, so nothing is attributed."""
        file_path = tmp_path / "module.py"
        file_path.write_text("def helper():\n    return True\n")
        merge_base_result = MagicMock(returncode=1, stdout="", stderr="fatal: no merge base")

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
            side_effect=[merge_base_result],
        ) as run_mock:
            content = _fetch_old_file_source(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert content is None, "an unresolvable merge base must not fall back to the base tip"
        assert len(run_mock.call_args_list) == 1, "no file read may happen without a merge base"

    def test_remote_mode_reads_the_merge_base(self, tmp_path: Path) -> None:
        """The pull-request patch is relative to the merge base, so the Contents API must use it."""
        file_path = tmp_path / "module.py"
        file_path.write_text(data="def helper():\n    return True\n", encoding="utf-8")
        compare_response = self._json_response(payload={"merge_base_commit": {"sha": "mergebasesha"}})
        contents_response = self._json_response(
            payload={
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(b"def helper():\n    return False\n").decode(),
            }
        )
        tree_response = self._json_response(payload={"tree": [{"path": "module.py", "mode": "100644", "type": "blob"}]})

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_sha",
                return_value="headsha",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                side_effect=[compare_response, contents_response, tree_response],
            ) as urlopen_mock,
        ):
            content = _fetch_old_file_source(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
            )

        assert content == "def helper():\n    return False\n", "the base content must be returned"
        urls = [
            (call_entry.args[0] if call_entry.args else call_entry.kwargs["url"]).full_url
            for call_entry in urlopen_mock.call_args_list
        ]
        assert any("/compare/main...headsha" in url for url in urls), f"the merge base must be resolved: {urls}"
        assert any("/contents/module.py?ref=mergebasesha" in url for url in urls), (
            f"the file must be read at the merge base: {urls}"
        )
        assert any("/git/trees/mergebasesha" in url for url in urls), (
            f"the pinned merge-base git tree must be queried to verify blob mode: {urls}"
        )

    def test_merge_base_is_resolved_once_per_run(self, tmp_path: Path) -> None:
        """The merge base is a property of the run, so it is resolved once."""
        file_path = tmp_path / "module.py"
        file_path.write_text(data="def helper():\n    return True\n", encoding="utf-8")
        merge_base_result = MagicMock(returncode=0, stdout="mergebasesha\n", stderr="")
        show_result = MagicMock(returncode=0, stdout="def helper():\n    return False\n", stderr="")
        ls_tree_result = MagicMock(returncode=0, stdout="100644 blob abcdef1234567890\tmodule.py\n", stderr="")

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
            side_effect=[merge_base_result, show_result, ls_tree_result, show_result, ls_tree_result],
        ) as run_mock:
            for _ in range(2):
                content = _fetch_old_file_source(
                    file_path=file_path,
                    base_branch="main",
                    repo_root=tmp_path,
                    github_pr_info=None,
                )
                assert content == "def helper():\n    return False\n", "the base content must be returned on each read"

        merge_base_calls = [call for call in run_mock.call_args_list if call.args[0][1] == "merge-base"]
        assert len(merge_base_calls) == 1, f"the merge base must be resolved once per run: {merge_base_calls}"


class TestCheckConftestPathwayEmptyCleanClassification:
    """An empty-and-clean classification must resolve the conftest pathway as safe."""

    @pytest.fixture(scope="function")
    def pathway_builder(self, tmp_path: Path) -> Callable[[SymbolClassification], Pathway]:
        """Build a conftest pathway that opaquely imports a changed module.

        Args:
            tmp_path: Pytest temporary directory used as the repository root.

        Returns:
            A builder taking the changed file's classification and returning the
            changed file, a marked test depending on the conftest, and the
            classification cache keyed by the changed file.
        """

        def build(classification: SymbolClassification) -> Pathway:
            conftest_path = tmp_path / "tests" / "conftest.py"
            conftest_path.parent.mkdir(parents=True)
            conftest_path.touch()

            changed_file = tmp_path / "utilities" / "ssp.py"
            changed_file.parent.mkdir(parents=True)
            changed_file.touch()

            test_file = tmp_path / "tests" / "test_ssp.py"
            test_file.touch()

            marked_test = MarkedTest(
                file_path=test_file,
                test_name="test_ssp",
                node_id="tests/test_ssp.py::test_ssp",
                dependencies={conftest_path},
                fixtures=set(),
                symbol_imports={},
            )
            return changed_file, marked_test, {changed_file: classification}

        return build

    def test_empty_clean_classification_is_not_affected(
        self,
        pathway_builder: Callable[[SymbolClassification], Pathway],
        tmp_path: Path,
    ) -> None:
        """Nothing observable changed — every opaque importer must not be flagged."""
        changed_file, marked_test, modified_symbols_cache = pathway_builder(
            SymbolClassification(modified_symbols=set(), new_symbols=set(), has_unattributed_changes=False)
        )

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps={tmp_path / "tests" / "conftest.py": {changed_file}},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict={},
            repo_root=tmp_path,
        )

        assert is_affected is False, f"empty-and-clean classification must not flag tests, got {matching_deps}"
        assert matching_deps == [], "an empty-and-clean classification must produce no dependency entries"

    def test_unattributed_changes_still_flag(
        self,
        pathway_builder: Callable[[SymbolClassification], Pathway],
        tmp_path: Path,
    ) -> None:
        """Module-level changes we could not attribute stay conservative."""
        changed_file, marked_test, modified_symbols_cache = pathway_builder(
            SymbolClassification(modified_symbols=set(), new_symbols=set(), has_unattributed_changes=True)
        )

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps={tmp_path / "tests" / "conftest.py": {changed_file}},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict={},
            repo_root=tmp_path,
        )

        assert is_affected is True, "unattributed changes must still flag the test through the conftest pathway"
        assert matching_deps, "a flagged pathway must report the dependency that caused it"

    def test_deletion_only_body_edit_flags_instead_of_resolving(
        self,
        tmp_path: Path,
        pathway_builder: Callable[[SymbolClassification], Pathway],
    ) -> None:
        """A diff that only deletes a body statement must not resolve as safe."""
        new_source = "def helper():\n    return True\n"
        changed_path = tmp_path / "module.py"
        changed_path.write_text(new_source)
        diff_content = (
            '--- a/module.py\n+++ b/module.py\n@@ -1,3 +1,2 @@\n def helper():\n-    return "debug"\n     return True\n'
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            classification = _extract_modified_symbols(
                file_path=changed_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert classification is not None, "a resolvable diff must produce a classification, not None"
        assert classification.has_unattributed_changes is True, (
            "a deletion-only body edit must not look like an empty-and-clean diff"
        )

        changed_file, marked_test, modified_symbols_cache = pathway_builder(classification)
        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps={tmp_path / "tests" / "conftest.py": {changed_file}},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict={},
            repo_root=tmp_path,
        )

        assert is_affected is True, "a deletion-only body edit must flag the test instead of resolving the pathway"
        assert matching_deps, "a flagged pathway must report the dependency that caused it"


class TestRunGithubModeCheckoutGithubPrInfo:
    """Verify that checkout mode passes github_pr_info to MarkerTestAnalyzer.

    When --checkout is used, the analyzer must still receive github_pr_info
    so the GitHub API diffs cache is available as fallback when local git
    diff fails (e.g., base branch fetch failure or shallow clone).
    """

    @patch("scripts.tests_analyzer.pytest_marker_analyzer.cleanup_temp_dir")
    @patch("scripts.tests_analyzer.pytest_marker_analyzer.os.chdir")
    @patch("scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run")
    @patch("scripts.tests_analyzer.pytest_marker_analyzer.checkout_pr")
    @patch("scripts.tests_analyzer.pytest_marker_analyzer.get_pr_changed_files", return_value=["some_file.py"])
    @patch(
        "scripts.tests_analyzer.pytest_marker_analyzer.get_pr_info",
        return_value={"base_ref": "main", "head_ref": "feature-branch"},
    )
    @patch("scripts.tests_analyzer.pytest_marker_analyzer.MarkerTestAnalyzer")
    def test_checkout_mode_passes_github_pr_info(
        self,
        mock_analyzer_cls,
        mock_get_pr_info,
        mock_get_changed_files,
        mock_checkout_pr,
        mock_subprocess_run,
        mock_chdir,
        mock_cleanup,
        tmp_path,
    ):
        """Checkout mode must pass github_pr_info dict, not None."""
        mock_analyzer = MagicMock()
        mock_analyzer.marked_tests = ["test_something"]
        mock_analyzer.analyze_impact.return_value = MagicMock()
        mock_analyzer_cls.return_value = mock_analyzer

        args = argparse.Namespace(
            repo="org/repo",
            pr=42,
            github_token="fake-token",
            checkout=True,
            workdir=tmp_path,
            work_dir=None,
            markers="smoke",
        )

        run_github_mode(args=args)

        constructor_kwargs = mock_analyzer_cls.call_args
        actual_github_pr_info = constructor_kwargs.kwargs["github_pr_info"]

        assert actual_github_pr_info is not None, (
            "github_pr_info must not be None in checkout mode; it is needed as fallback when local git diff fails"
        )
        assert actual_github_pr_info["repo"] == "org/repo", (
            f"checkout mode must pass the repository through, got {actual_github_pr_info['repo']}"
        )
        assert actual_github_pr_info["pr_number"] == 42, (
            f"checkout mode must pass the PR number through, got {actual_github_pr_info['pr_number']}"
        )
        assert actual_github_pr_info["token"] == "fake-token", "checkout mode must pass the token through"

    def test_checkout_mode_resolves_relative_workdir_before_chdir(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Checkout mode with a relative --workdir resolves repo_root before os.chdir."""
        monkeypatch.chdir(tmp_path)
        relative_workdir = Path("checkout_repo")
        expected_repo_root = (tmp_path / relative_workdir).resolve()

        mock_analyzer = MagicMock()
        mock_analyzer.marked_tests = ["test_something"]
        mock_analyzer.analyze_impact.return_value = MagicMock()

        args = argparse.Namespace(
            repo="org/repo",
            pr=42,
            github_token="fake-token",
            checkout=True,
            workdir=relative_workdir,
            work_dir=None,
            markers="smoke",
        )

        with (
            patch(target="scripts.tests_analyzer.pytest_marker_analyzer.cleanup_temp_dir"),
            patch(target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run") as mock_subprocess_run,
            patch(target="scripts.tests_analyzer.pytest_marker_analyzer.checkout_pr"),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.get_pr_changed_files",
                return_value=["some_file.py"],
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.get_pr_info",
                return_value={"base_ref": "main", "head_ref": "feature-branch"},
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.MarkerTestAnalyzer",
                return_value=mock_analyzer,
            ) as mock_analyzer_cls,
        ):
            run_github_mode(args=args)

        assert mock_analyzer_cls.call_args.kwargs["repo_root"] == expected_repo_root, (
            f"run_github_mode must resolve relative workdir before os.chdir, "
            f"got {mock_analyzer_cls.call_args.kwargs['repo_root']}"
        )
        assert mock_subprocess_run.call_args.args[0][:3] == ["git", "-C", str(expected_repo_root)], (
            f"git fetch must target the resolved repo_root, got {mock_subprocess_run.call_args.args[0]}"
        )
        changed_files_arg = mock_analyzer.analyze_impact.call_args.kwargs["changed_files"]
        assert changed_files_arg == [expected_repo_root / "some_file.py"], (
            f"changed_files must be rooted at the resolved repo_root, got {changed_files_arg}"
        )

    def test_marker_test_analyzer_resolves_relative_repo_root(
        self,
        monkeypatch: pytest.MonkeyPatch,
        git_repo: Path,
    ) -> None:
        """MarkerTestAnalyzer resolves a relative repo_root so paths match changed_set."""
        commit_repo_files(
            repo_path=git_repo,
            files={"utils.py": "def helper() -> int:\n    return 1\n"},
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utils.py": "def helper() -> int:\n    return 2\n"},
            message="head",
        )
        utils_path = feature_paths["utils.py"]
        monkeypatch.chdir(git_repo.parent)
        relative_repo_root = Path(git_repo.name)

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=relative_repo_root,
            base_branch="main",
        )
        node_id = "tests/test_sample.py::test_helper"
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=(git_repo / "tests" / "test_sample.py").resolve(),
                test_name="test_helper",
                node_id=node_id,
                dependencies={utils_path.resolve()},
                fixtures=set(),
                symbol_imports={utils_path.resolve(): {"helper"}},
            )
        }

        assert analyzer.repo_root == git_repo.resolve(), (
            f"MarkerTestAnalyzer must resolve relative repo_root to {git_repo.resolve()}, got {analyzer.repo_root}"
        )
        result = analyzer.analyze_impact(changed_files=[relative_repo_root / "utils.py"])
        assert result.should_run_tests is True, (
            "relative repo_root must still match changed_set and flag affected tests"
        )
        assert result.changed_files == ["utils.py"], (
            f"resolved repo_root must compute repo-relative changed_files cleanly, got {result.changed_files}"
        )


class TestCheckConftestPathwayNoFixtureMatch:
    """Conftest imports a modified symbol but no fixture used by the test calls it."""

    def test_no_fixture_calls_overlapping_symbol_does_not_flag(self, tmp_path: Path) -> None:
        """When no fixture calls the overlapping symbol the test should NOT be flagged.

        Previously this was a false positive: the analyzer conservatively flagged
        the test even though no fixture connected the modified symbol to the test.
        """
        repo_root = tmp_path
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        changed_file = tmp_path / "utilities" / "network.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_vm_deletion.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_vm_deletion",
            node_id="tests/test_vm_deletion.py::test_vm_deletion",
            dependencies={conftest_path},
            fixtures={"some_unrelated_fixture"},
            symbol_imports={},
        )

        # Conftest imports lookup_iface_status from the changed file
        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {
            conftest_path: {changed_file: {"lookup_iface_status"}},
        }

        # lookup_iface_status was modified
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(
                modified_symbols={"lookup_iface_status"},
                new_symbols=set(),
            ),
        }

        # The fixture used by the test does NOT call lookup_iface_status
        fixtures_dict: dict[str, Fixture] = {
            "some_unrelated_fixture": Fixture(
                name="some_unrelated_fixture",
                file_path=conftest_path,
                function_calls={"other_function"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert not is_affected, (
            f"Test should NOT be flagged when no fixture calls the modified symbol, "
            f"but got matching_deps={matching_deps}"
        )
        assert matching_deps == [], f"no dependency should be reported, but got {matching_deps}"

    def test_hierarchy_scans_past_no_fixture_match_conftest(self, tmp_path: Path) -> None:
        """When the first conftest has no fixture match, later conftests must still be checked.

        A test can inherit multiple conftest.py files. If the first conftest
        imports the modified symbol but no fixture calls it (safe), the loop
        must continue to check subsequent conftest files that may have a real
        fixture dependency.
        """
        repo_root = tmp_path
        # First conftest: imports modified symbol, but no fixture match
        conftest_parent = tmp_path / "tests" / "conftest.py"
        conftest_parent.parent.mkdir(parents=True)
        conftest_parent.touch()

        # Second conftest: imports modified symbol AND has a matching fixture
        conftest_child = tmp_path / "tests" / "network" / "conftest.py"
        conftest_child.parent.mkdir(parents=True)
        conftest_child.touch()

        changed_file = tmp_path / "utilities" / "network.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "network" / "test_connectivity.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_connectivity",
            node_id="tests/network/test_connectivity.py::test_connectivity",
            dependencies={conftest_parent, conftest_child},
            fixtures={"unrelated_fixture", "network_fixture"},
            symbol_imports={},
        )

        # Both conftests import lookup_iface_status from the changed file
        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {
            conftest_parent: {changed_file: {"lookup_iface_status"}},
            conftest_child: {changed_file: {"lookup_iface_status"}},
        }

        # lookup_iface_status was modified
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(
                modified_symbols={"lookup_iface_status"},
                new_symbols=set(),
            ),
        }

        # First conftest: fixture does NOT call lookup_iface_status
        # Second conftest: fixture DOES call lookup_iface_status
        fixtures_dict: dict[str, Fixture] = {
            "unrelated_fixture": Fixture(
                name="unrelated_fixture",
                file_path=conftest_parent,
                function_calls={"other_function"},
            ),
            "network_fixture": Fixture(
                name="network_fixture",
                file_path=conftest_child,
                function_calls={"lookup_iface_status"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert is_affected, (
            "Test SHOULD be flagged when a later conftest in the hierarchy has a fixture that calls the modified symbol"
        )
        assert matching_deps, "Should have at least one matching dependency"
        assert any("network_fixture" in dep for dep in matching_deps), (
            f"Should reference network_fixture, got {matching_deps}"
        )

    def test_diff_unavailable_no_fixture_match_does_not_flag(self, tmp_path: Path) -> None:
        """When the diff for the changed file is unavailable but no fixture used
        by the test calls the imported symbols, the test should NOT be flagged.
        Fixture narrowing should apply even without diff info.
        """
        repo_root = tmp_path
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        changed_file = tmp_path / "utilities" / "storage.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_csv.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_csv_properties",
            node_id="tests/test_csv.py::test_csv_properties",
            dependencies={conftest_path},
            fixtures={"csv_scope_session"},
            symbol_imports={},
        )

        # Conftest imports wait_for_default_sc from the changed file
        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {
            conftest_path: {changed_file: {"wait_for_default_sc_in_cdiconfig"}},
        }

        # Diff unavailable — classification is None
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: None,
        }

        # The fixture used by the test does NOT call wait_for_default_sc_in_cdiconfig
        fixtures_dict: dict[str, Fixture] = {
            "csv_scope_session": Fixture(
                name="csv_scope_session",
                file_path=conftest_path,
                function_calls={"get_csv", "other_function"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert not is_affected, (
            f"Test should NOT be flagged when diff is unavailable and no fixture "
            f"calls the imported symbols, but got matching_deps={matching_deps}"
        )
        assert matching_deps == [], f"unaffected test must report empty matching_deps, got {matching_deps}"


class TestRenamedFileHandling:
    """Tests that renamed files with no content changes do not flag tests as affected.

    When GitHub reports file_status="renamed" with no diff patch, the file was
    only moved (e.g., tests/network/libs/ip.py -> libs/net/ip.py). All symbols
    exist in the new location but none were modified, so zero tests should be
    impacted.
    """

    def test_extract_modified_symbols_renamed_file_returns_empty(self, tmp_path: Path) -> None:
        """Pure renames return empty classification; missing previous path or edited sources fail closed."""
        base_source = textwrap.dedent("""\
            def helper_func():
                return 42

            class MyClass:
                def method(self):
                    pass
        """)
        edited_source = base_source.replace("return 42", "return 99")
        old_file_path = tmp_path / "old_ip.py"
        new_file_path = tmp_path / "ip.py"
        new_file_path.write_text(data=base_source, encoding="utf-8")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=base_source,
            ) as fetch_old_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=base_source,
            ),
        ):
            pure_rename_result = _extract_modified_symbols(
                file_path=new_file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
                file_status="renamed",
                previous_file_path=old_file_path,
            )

        assert pure_rename_result == SymbolClassification(modified_symbols=set(), new_symbols=set()), (
            f"Pure rename with identical base/head sources must return empty classification, got {pure_rename_result}"
        )
        assert fetch_old_mock.call_args.kwargs["file_path"] == old_file_path, (
            f"Old source lookup must target previous_file_path, got {fetch_old_mock.call_args.kwargs}"
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=base_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=base_source,
            ),
        ):
            missing_previous_result = _extract_modified_symbols(
                file_path=new_file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
                file_status="renamed",
                previous_file_path=None,
            )

        assert missing_previous_result is None, (
            f"Renamed file without previous_file_path must fail closed (None), got {missing_previous_result}"
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=base_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=edited_source,
            ),
        ):
            edited_rename_result = _extract_modified_symbols(
                file_path=new_file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
                file_status="renamed",
                previous_file_path=old_file_path,
            )

        assert edited_rename_result is None, (
            f"Large edited rename with omitted patch and differing sources must fail closed (None), "
            f"got {edited_rename_result}"
        )

    def test_extract_modified_items_from_conftest_renamed_returns_none_tuple(self, tmp_path: Path) -> None:
        """Renamed conftest.py should return (None, None) because moving changes directory scope."""
        conftest = tmp_path / "conftest.py"
        conftest.write_text(
            data=textwrap.dedent("""\
            import pytest

            @pytest.fixture()
            def my_fixture():
                return 42

            @pytest.fixture()
            def another_fixture():
                return "hello"

            def helper():
                pass
        """),
            encoding="utf-8",
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=conftest,
            base_branch="main",
            repo_root=tmp_path,
            github_pr_info=None,
            file_status="renamed",
        )

        assert (modified_fixtures, modified_functions) == (None, None), (
            f"Renamed conftest must return (None, None) because directory scope changed, "
            f"got {(modified_fixtures, modified_functions)}"
        )


class TestImportVisitorTypeChecking:
    """Tests for TYPE_CHECKING-guarded import exclusion."""

    def test_regular_imports_collected(self):
        source = textwrap.dedent("""\
            from libs.vm.vm import BaseVirtualMachine
            from libs.net.ip import get_ip
        """)
        tree = ast.parse(source)
        visitor = ImportVisitor()
        visitor.visit(node=tree)
        assert "libs.vm.vm" in visitor.imports, f"regular import libs.vm.vm must be collected, got {visitor.imports}"
        assert "libs.net.ip" in visitor.imports, f"regular import libs.net.ip must be collected, got {visitor.imports}"

    def test_type_checking_imports_skipped(self):
        source = textwrap.dedent("""\
            from typing import TYPE_CHECKING

            from libs.net.ip import get_ip

            if TYPE_CHECKING:
                from libs.vm.vm import BaseVirtualMachine
        """)
        tree = ast.parse(source)
        visitor = ImportVisitor()
        visitor.visit(node=tree)
        assert "libs.net.ip" in visitor.imports, f"runtime import libs.net.ip must be collected, got {visitor.imports}"
        assert "libs.vm.vm" not in visitor.imports, (
            f"TYPE_CHECKING-guarded libs.vm.vm import must be skipped, got {visitor.imports}"
        )
        assert "libs.vm.vm.BaseVirtualMachine" not in visitor.imports, (
            f"TYPE_CHECKING-guarded symbol import must be skipped, got {visitor.imports}"
        )

    def test_typing_dot_type_checking_skipped(self):
        source = textwrap.dedent("""\
            import typing

            from libs.net.ip import get_ip

            if typing.TYPE_CHECKING:
                from libs.vm.vm import BaseVirtualMachine
        """)
        tree = ast.parse(source)
        visitor = ImportVisitor()
        visitor.visit(node=tree)
        assert "libs.net.ip" in visitor.imports, f"runtime import libs.net.ip must be collected, got {visitor.imports}"
        assert "libs.vm.vm" not in visitor.imports, (
            f"typing.TYPE_CHECKING-guarded libs.vm.vm import must be skipped, got {visitor.imports}"
        )

    def test_type_checking_does_not_affect_symbol_imports(self):
        source = textwrap.dedent("""\
            from typing import TYPE_CHECKING
            from libs.net.ip import get_ip

            if TYPE_CHECKING:
                from libs.vm.vm import BaseVirtualMachine
        """)
        tree = ast.parse(source)
        visitor = ImportVisitor()
        visitor.visit(node=tree)
        assert "libs.net.ip" in visitor.symbol_imports, (
            f"runtime symbol import libs.net.ip must be collected, got {visitor.symbol_imports}"
        )
        assert "libs.vm.vm" not in visitor.symbol_imports, (
            f"TYPE_CHECKING-guarded libs.vm.vm must not appear in symbol_imports, got {visitor.symbol_imports}"
        )

    def test_bare_import_inside_type_checking_skipped(self):
        source = textwrap.dedent("""\
            from typing import TYPE_CHECKING

            if TYPE_CHECKING:
                import libs.vm.vm
        """)
        tree = ast.parse(source)
        visitor = ImportVisitor()
        visitor.visit(node=tree)
        assert "libs.vm.vm" not in visitor.imports, (
            f"TYPE_CHECKING-guarded bare import must be skipped from imports, got {visitor.imports}"
        )
        assert "libs.vm.vm" not in visitor.opaque_imports, (
            f"TYPE_CHECKING-guarded bare import must be skipped from opaque_imports, got {visitor.opaque_imports}"
        )

    def test_else_branch_of_type_checking_collected(self):
        source = textwrap.dedent("""\
            from typing import TYPE_CHECKING

            if TYPE_CHECKING:
                from typing_extensions import Protocol
            else:
                from collections.abc import Protocol
        """)
        tree = ast.parse(source)
        visitor = ImportVisitor()
        visitor.visit(node=tree)
        assert "typing_extensions" not in visitor.imports, (
            f"TYPE_CHECKING branch import must be skipped, got {visitor.imports}"
        )
        assert "collections.abc" in visitor.imports, (
            f"runtime else-branch import collections.abc must be collected, got {visitor.imports}"
        )

    def test_elif_after_type_checking_collected(self):
        source = textwrap.dedent("""\
            from typing import TYPE_CHECKING
            import sys

            if TYPE_CHECKING:
                from libs.vm.vm import BaseVirtualMachine
            elif sys.version_info >= (3, 11):
                from libs.fallback import FallbackVM
        """)
        tree = ast.parse(source)
        visitor = ImportVisitor()
        visitor.visit(node=tree)
        assert "libs.vm.vm" not in visitor.imports, (
            f"TYPE_CHECKING branch import must be skipped, got {visitor.imports}"
        )
        assert "libs.fallback" in visitor.imports, (
            f"runtime elif-branch import libs.fallback must be collected, got {visitor.imports}"
        )

    def test_non_typing_type_checking_not_skipped(self):
        source = textwrap.dedent("""\
            import settings

            from libs.net.ip import get_ip

            if settings.TYPE_CHECKING:
                from libs.vm.vm import BaseVirtualMachine
        """)
        tree = ast.parse(source)
        visitor = ImportVisitor()
        visitor.visit(node=tree)
        assert "libs.net.ip" in visitor.imports, f"runtime import libs.net.ip must be collected, got {visitor.imports}"
        assert "libs.vm.vm" in visitor.imports, (
            f"non-typing TYPE_CHECKING guard must not skip libs.vm.vm import, got {visitor.imports}"
        )


class TestCheckConftestPathwayOpaqueNarrowing:
    """Opaque conftest imports should use symbol-level narrowing when available."""

    def test_opaque_import_narrowed_by_modified_symbols(self, tmp_path: Path) -> None:
        """When conftest opaquely imports a changed file but no fixture calls modified symbols, test is safe."""
        repo_root = tmp_path
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        changed_file = tmp_path / "utilities" / "hco.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_smoke.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_smoke",
            node_id="tests/test_smoke.py::test_smoke",
            dependencies={conftest_path},
            fixtures={"vm_fixture"},
            symbol_imports={},
        )

        # Conftest opaquely imports the changed file
        conftest_opaque_deps: dict[Path, set[Path]] = {
            conftest_path: {changed_file},
        }

        # Symbol analysis shows only verify_boot_sources was modified
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(
                modified_symbols={"verify_boot_sources_reimported"},
                new_symbols=set(),
            ),
        }

        # The test's fixture does NOT call verify_boot_sources_reimported
        fixtures_dict: dict[str, Fixture] = {
            "vm_fixture": Fixture(
                name="vm_fixture",
                file_path=conftest_path,
                function_calls={"create_vm", "wait_for_vm"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps=conftest_opaque_deps,
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert not is_affected, (
            f"Test should NOT be flagged when opaque import is narrowed and no fixture calls modified symbols, "
            f"but got matching_deps={matching_deps}"
        )

    def test_opaque_import_flags_when_fixture_calls_modified_symbol(self, tmp_path: Path) -> None:
        """When conftest opaquely imports a changed file AND a fixture calls the modified symbol, flag test."""
        repo_root = tmp_path
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        changed_file = tmp_path / "utilities" / "hco.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_hco_update.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_hco_update",
            node_id="tests/test_hco_update.py::test_hco_update",
            dependencies={conftest_path},
            fixtures={"hco_fixture"},
            symbol_imports={},
        )

        conftest_opaque_deps: dict[Path, set[Path]] = {
            conftest_path: {changed_file},
        }

        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(
                modified_symbols={"verify_boot_sources_reimported"},
                new_symbols=set(),
            ),
        }

        # This fixture DOES call the modified symbol
        fixtures_dict: dict[str, Fixture] = {
            "hco_fixture": Fixture(
                name="hco_fixture",
                file_path=conftest_path,
                function_calls={"verify_boot_sources_reimported", "get_hco_cr"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps=conftest_opaque_deps,
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert is_affected, "Test SHOULD be flagged when fixture calls the modified symbol"
        assert any("via fixture hco_fixture" in dep for dep in matching_deps), (
            f"matching_deps must identify hco_fixture as the affected pathway, got {matching_deps}"
        )

    def test_opaque_import_only_new_symbols_skips(self, tmp_path: Path) -> None:
        """When opaquely imported file has only new symbols (no modifications), test is safe."""
        repo_root = tmp_path
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        changed_file = tmp_path / "utilities" / "hco.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_smoke.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_smoke",
            node_id="tests/test_smoke.py::test_smoke",
            dependencies={conftest_path},
            fixtures={"vm_fixture"},
            symbol_imports={},
        )

        conftest_opaque_deps: dict[Path, set[Path]] = {
            conftest_path: {changed_file},
        }

        # Only new symbols — nothing was modified
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(
                modified_symbols=set(),
                new_symbols={"new_helper_function"},
            ),
        }

        fixtures_dict: dict[str, Fixture] = {
            "vm_fixture": Fixture(
                name="vm_fixture",
                file_path=conftest_path,
                function_calls={"create_vm"},
            ),
        }

        is_affected, _ = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps=conftest_opaque_deps,
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert not is_affected, "Test should NOT be flagged when only new symbols were added"

    def test_opaque_import_no_classification_falls_back(self, tmp_path: Path) -> None:
        """When classification is None (diff failed), fall back to conservative file-level flagging."""
        repo_root = tmp_path
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        changed_file = tmp_path / "utilities" / "hco.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_smoke.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_smoke",
            node_id="tests/test_smoke.py::test_smoke",
            dependencies={conftest_path},
            fixtures={"vm_fixture"},
            symbol_imports={},
        )

        conftest_opaque_deps: dict[Path, set[Path]] = {
            conftest_path: {changed_file},
        }

        # Classification is None — diff parsing failed
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: None,
        }

        fixtures_dict: dict[str, Fixture] = {
            "vm_fixture": Fixture(
                name="vm_fixture",
                file_path=conftest_path,
                function_calls={"create_vm"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps=conftest_opaque_deps,
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert is_affected, "Test SHOULD be flagged when classification is None (conservative fallback)"
        assert any("opaque import" in dep for dep in matching_deps), (
            f"matching_deps must record the opaque import conservative fallback, got {matching_deps}"
        )


class TestCheckConftestPathwayTransitive:
    """Transitive conftest narrowing: conftest -> intermediate -> changed_file."""

    def test_transitive_no_fixture_match_does_not_flag(self, tmp_path: Path) -> None:
        """When conftest imports an intermediate module that imports the changed file,
        but no fixture used by the test calls the intermediate's symbols, the test
        should NOT be flagged.
        """
        repo_root = tmp_path

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        intermediate_path = tmp_path / "libs" / "net" / "vmspec.py"
        intermediate_path.parent.mkdir(parents=True, exist_ok=True)
        # Intermediate module imports BaseVirtualMachine from the changed file
        intermediate_path.write_text(
            "from libs.vm.vm import BaseVirtualMachine\n",
            encoding="utf-8",
        )

        changed_file = tmp_path / "libs" / "vm" / "vm.py"
        changed_file.parent.mkdir(parents=True, exist_ok=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_smoke.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_smoke_basic",
            node_id="tests/test_smoke.py::test_smoke_basic",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"some_unrelated_fixture"},
            symbol_imports={},
        )

        # Conftest imports lookup_iface_status from the intermediate (NOT directly from changed_file)
        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {
            conftest_path: {intermediate_path: {"lookup_iface_status"}},
        }

        # BaseVirtualMachine was modified in the changed file
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(
                modified_symbols={"BaseVirtualMachine"},
                new_symbols=set(),
            ),
        }

        # The fixture used by the test does NOT call lookup_iface_status
        fixtures_dict: dict[str, Fixture] = {
            "some_unrelated_fixture": Fixture(
                name="some_unrelated_fixture",
                file_path=conftest_path,
                function_calls={"other_function"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert not is_affected, (
            f"Test should NOT be flagged via transitive path when no fixture calls "
            f"the intermediate module's symbols, but got matching_deps={matching_deps}"
        )
        assert matching_deps == [], (
            f"unaffected transitive pathway must return empty matching_deps, got {matching_deps}"
        )

    def test_transitive_with_fixture_match_flags_test(self, tmp_path: Path) -> None:
        """When a fixture used by the test calls the intermediate module's symbols,
        and the intermediate imports modified symbols from the changed file,
        the test SHOULD be flagged.
        """
        repo_root = tmp_path

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        intermediate_path = tmp_path / "libs" / "net" / "vmspec.py"
        intermediate_path.parent.mkdir(parents=True, exist_ok=True)
        intermediate_path.write_text(
            "from libs.vm.vm import BaseVirtualMachine\n",
            encoding="utf-8",
        )

        changed_file = tmp_path / "libs" / "vm" / "vm.py"
        changed_file.parent.mkdir(parents=True, exist_ok=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_upgrade.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_upgrade_network",
            node_id="tests/test_upgrade.py::test_upgrade_network",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"running_vm_upgrade_a"},
            symbol_imports={},
        )

        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {
            conftest_path: {intermediate_path: {"lookup_iface_status"}},
        }

        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(
                modified_symbols={"BaseVirtualMachine"},
                new_symbols=set(),
            ),
        }

        # This fixture DOES call lookup_iface_status AND the test uses it
        fixtures_dict: dict[str, Fixture] = {
            "running_vm_upgrade_a": Fixture(
                name="running_vm_upgrade_a",
                file_path=conftest_path,
                function_calls={"lookup_iface_status", "other_call"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert is_affected, "Test SHOULD be flagged when fixture uses transitive dependency"
        assert len(matching_deps) == 1, f"expected one transitive dependency entry, got {matching_deps}"
        assert "lookup_iface_status" in matching_deps[0], (
            f"matching dependency must name lookup_iface_status, got {matching_deps[0]}"
        )

    def test_transitive_no_overlapping_symbols_does_not_flag(self, tmp_path: Path) -> None:
        """When the intermediate imports from the changed file but none of the
        modified symbols overlap, the test should NOT be flagged.
        """
        repo_root = tmp_path

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        intermediate_path = tmp_path / "libs" / "net" / "vmspec.py"
        intermediate_path.parent.mkdir(parents=True, exist_ok=True)
        # Intermediate imports BaseVirtualMachine but only container_image was modified
        intermediate_path.write_text(
            "from libs.vm.vm import BaseVirtualMachine\n",
            encoding="utf-8",
        )

        changed_file = tmp_path / "libs" / "vm" / "vm.py"
        changed_file.parent.mkdir(parents=True, exist_ok=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_smoke.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_smoke_basic",
            node_id="tests/test_smoke.py::test_smoke_basic",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"running_vm_upgrade_a"},
            symbol_imports={},
        )

        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {
            conftest_path: {intermediate_path: {"lookup_iface_status"}},
        }

        # Only container_image was modified, NOT BaseVirtualMachine
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(
                modified_symbols={"container_image"},
                new_symbols=set(),
            ),
        }

        fixtures_dict: dict[str, Fixture] = {
            "running_vm_upgrade_a": Fixture(
                name="running_vm_upgrade_a",
                file_path=conftest_path,
                function_calls={"lookup_iface_status"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert not is_affected, (
            f"Test should NOT be flagged when modified symbols don't overlap with "
            f"intermediate imports, but got matching_deps={matching_deps}"
        )

    def test_transitive_diff_unavailable_no_fixture_match_does_not_flag(self, tmp_path: Path) -> None:
        """When the diff for the changed file is unavailable but no fixture used
        by the test calls the intermediate module's symbols, the test should NOT
        be flagged. Fixture narrowing should still apply even without diff info.
        """
        repo_root = tmp_path

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        intermediate_path = tmp_path / "libs" / "net" / "vmspec.py"
        intermediate_path.parent.mkdir(parents=True, exist_ok=True)
        intermediate_path.write_text(
            "from libs.vm.vm import BaseVirtualMachine\n",
            encoding="utf-8",
        )

        changed_file = tmp_path / "libs" / "vm" / "vm.py"
        changed_file.parent.mkdir(parents=True, exist_ok=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_smoke.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_smoke_basic",
            node_id="tests/test_smoke.py::test_smoke_basic",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"some_unrelated_fixture"},
            symbol_imports={},
        )

        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {
            conftest_path: {intermediate_path: {"lookup_iface_status"}},
        }

        # Diff unavailable — classification is None
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: None,
        }

        fixtures_dict: dict[str, Fixture] = {
            "some_unrelated_fixture": Fixture(
                name="some_unrelated_fixture",
                file_path=conftest_path,
                function_calls={"other_function"},
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert not is_affected, (
            f"Test should NOT be flagged even with diff unavailable when no fixture "
            f"calls the intermediate module's symbols, but got matching_deps={matching_deps}"
        )
        assert matching_deps == [], (
            f"unaffected transitive pathway must return empty matching_deps, got {matching_deps}"
        )

    def test_transitive_fixture_chain_flags_test(self, tmp_path: Path) -> None:
        """When fixture_a depends on fixture_b and fixture_b calls the
        intermediate module's symbols, the test should be flagged even though
        the test only directly uses fixture_a.
        """
        repo_root = tmp_path

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        intermediate_path = tmp_path / "libs" / "net" / "vmspec.py"
        intermediate_path.parent.mkdir(parents=True, exist_ok=True)
        intermediate_path.write_text(
            "from libs.vm.vm import BaseVirtualMachine\n",
            encoding="utf-8",
        )

        changed_file = tmp_path / "libs" / "vm" / "vm.py"
        changed_file.parent.mkdir(parents=True, exist_ok=True)
        changed_file.touch()

        test_file = tmp_path / "tests" / "test_upgrade.py"
        test_file.touch()

        # Test only directly uses fixture_a, but fixture_a depends on fixture_b
        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_upgrade_vm",
            node_id="tests/test_upgrade.py::test_upgrade_vm",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"fixture_a"},
            symbol_imports={},
        )

        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {
            conftest_path: {intermediate_path: {"lookup_iface_status"}},
        }

        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(
                modified_symbols={"BaseVirtualMachine"},
                new_symbols=set(),
            ),
        }

        # fixture_a depends on fixture_b, fixture_b calls lookup_iface_status
        fixtures_dict: dict[str, Fixture] = {
            "fixture_a": Fixture(
                name="fixture_a",
                file_path=conftest_path,
                function_calls={"some_setup"},
                fixture_deps={"fixture_b"},
            ),
            "fixture_b": Fixture(
                name="fixture_b",
                file_path=conftest_path,
                function_calls={"lookup_iface_status"},
                fixture_deps=set(),
            ),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=repo_root,
        )

        assert is_affected, (
            "Test SHOULD be flagged when fixture_b (transitively used via fixture_a) "
            "calls the intermediate module's symbols"
        )
        assert len(matching_deps) == 1, f"expected one transitive fixture-chain dependency entry, got {matching_deps}"
        assert "lookup_iface_status" in matching_deps[0], (
            f"matching dependency must name lookup_iface_status, got {matching_deps[0]}"
        )

    def test_transitive_unrelated_symbol_in_intermediate_does_not_flag(self, tmp_path: Path) -> None:
        """Fixture calling an intermediate symbol that never references the modified import is NOT flagged."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        changed_file = tmp_path / "utilities" / "artifactory.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(data="def get_artifactory_secret():\n    return 'secret'\n", encoding="utf-8")

        intermediate_path = tmp_path / "tests" / "utils.py"
        intermediate_path.write_text(
            data=textwrap.dedent("""\
                from utilities.artifactory import get_artifactory_secret

                def create_cirros_vm():
                    return get_artifactory_secret()

                def verify_cpumanager_workers():
                    return True
            """),
            encoding="utf-8",
        )

        test_file = tmp_path / "tests" / "test_smoke.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_smoke_basic",
            node_id="tests/test_smoke.py::test_smoke_basic",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"special_infra_sanity"},
            symbol_imports={},
        )

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={
                conftest_path: {intermediate_path: {"verify_cpumanager_workers", "create_cirros_vm"}},
            },
            conftest_opaque_deps={},
            modified_symbols_cache={
                changed_file: SymbolClassification(modified_symbols={"get_artifactory_secret"}, new_symbols=set()),
            },
            fixtures_dict={
                "special_infra_sanity": Fixture(
                    name="special_infra_sanity",
                    file_path=conftest_path,
                    function_calls={"verify_cpumanager_workers"},
                ),
            },
            repo_root=tmp_path,
        )

        assert not is_affected, (
            f"Unrelated intermediate symbol must not trigger transitive flag, got matching_deps={matching_deps}"
        )
        assert matching_deps == [], (
            f"expected empty matching_deps for unrelated intermediate symbol, got {matching_deps}"
        )

    def test_transitive_fixture_narrowing_uses_committed_head_over_dirty_working_tree(
        self,
        git_repo: Path,
    ) -> None:
        """Dirty working-tree edits to an intermediate module must not hide committed HEAD usage."""
        committed_utils_source = textwrap.dedent("""\
            from utilities.artifactory import get_artifactory_secret


            def create_cirros_vm():
                return get_artifactory_secret()


            def verify_cpumanager_workers():
                return get_artifactory_secret()
        """)
        dirty_utils_source = textwrap.dedent("""\
            from utilities.artifactory import get_artifactory_secret


            def create_cirros_vm():
                return get_artifactory_secret()


            def verify_cpumanager_workers():
                return True
        """)
        conftest_source = textwrap.dedent("""\
            import pytest
            from tests.utils import create_cirros_vm, verify_cpumanager_workers


            @pytest.fixture()
            def special_infra_sanity():
                return verify_cpumanager_workers()
        """)
        test_source = textwrap.dedent("""\
            import pytest


            @pytest.mark.smoke
            def test_smoke_basic(special_infra_sanity):
                assert special_infra_sanity
        """)
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "utilities/artifactory.py": "def get_artifactory_secret():\n    return 'secret'\n",
                "tests/utils.py": committed_utils_source,
                "tests/conftest.py": conftest_source,
                "tests/test_smoke.py": test_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/artifactory.py": "def get_artifactory_secret():\n    return 'updated-secret'\n"},
            message="modify artifactory secret",
        )
        local_head_ref = _resolve_local_head_sha(repo_root=git_repo)
        assert local_head_ref is not None, "expected committed HEAD SHA in test git repository"

        intermediate_path = base_paths["tests/utils.py"].resolve()
        intermediate_path.write_text(data=dirty_utils_source, encoding="utf-8")

        conftest_path = base_paths["tests/conftest.py"].resolve()
        changed_file = feature_paths["utilities/artifactory.py"].resolve()
        test_file = base_paths["tests/test_smoke.py"].resolve()
        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_smoke_basic",
            node_id="tests/test_smoke.py::test_smoke_basic",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"special_infra_sanity"},
            symbol_imports={},
        )

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={
                conftest_path: {intermediate_path: {"verify_cpumanager_workers", "create_cirros_vm"}},
            },
            conftest_opaque_deps={},
            modified_symbols_cache={
                changed_file: SymbolClassification(modified_symbols={"get_artifactory_secret"}, new_symbols=set()),
            },
            fixtures_dict={
                "special_infra_sanity": Fixture(
                    name="special_infra_sanity",
                    file_path=conftest_path,
                    function_calls={"verify_cpumanager_workers"},
                ),
            },
            repo_root=git_repo,
            local_head_ref=local_head_ref,
        )

        assert is_affected is True, (
            f"dirty working-tree intermediate body must not suppress flagging from committed HEAD, "
            f"got matching_deps={matching_deps}"
        )
        assert any("verify_cpumanager_workers" in dep_reason for dep_reason in matching_deps), (
            f"expected verify_cpumanager_workers in matching_deps from committed HEAD, got {matching_deps}"
        )

    def test_transitive_caller_alias_and_reexport_are_flagged(self, tmp_path: Path) -> None:
        """Transitive intra-module callers, aliased imports, and re-exports remain flagged."""
        changed_file = tmp_path / "utilities" / "artifactory.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(data="def get_secret():\n    return 'secret'\n", encoding="utf-8")

        other_file = tmp_path / "utilities" / "other.py"
        other_file.write_text(data="def other_helper():\n    return 1\n", encoding="utf-8")

        intermediate_path = tmp_path / "tests" / "utils.py"
        intermediate_path.parent.mkdir(parents=True)
        intermediate_path.write_text(
            data=textwrap.dedent("""\
                from typing import TYPE_CHECKING
                from utilities.artifactory import get_secret as fetch_secret
                from utilities.other import other_helper

                if TYPE_CHECKING:
                    from utilities.artifactory import UnusedType

                def inner_caller():
                    return fetch_secret()

                def outer_caller():
                    return inner_caller()

                def unrelated_helper():
                    return 42
            """),
            encoding="utf-8",
        )

        narrowed = _narrow_intermediate_affected_symbols(
            intermediate_path=intermediate_path,
            changed_file=changed_file,
            overlapping={"get_secret"},
            conftest_imported={
                "fetch_secret",
                "outer_caller",
                "unrelated_helper",
                "other_helper",
                "dynamically_bound",
            },
            repo_root=tmp_path,
        )

        assert narrowed == {"fetch_secret", "outer_caller", "dynamically_bound"}, (
            f"Expected direct alias re-export, transitive caller, and unknown dynamic name; got {narrowed}"
        )

    @pytest.mark.parametrize(
        argnames="intermediate_source",
        argvalues=[
            pytest.param("from utilities.artifactory import *\ndef safe():\n    return 1\n", id="star-import"),
            pytest.param(
                "import utilities.artifactory\nfrom utilities.artifactory import get_secret\ndef safe():\n    return 1\n",
                id="bare-opaque-import",
            ),
            pytest.param("def broken(:\n", id="syntax-error"),
            pytest.param(
                "from utilities.artifactory import get_secret\n\ndef init_state():\n    return get_secret()\n\ninit_state()\n\ndef safe():\n    return 1\n",
                id="top-level-side-effect",
            ),
        ],
    )
    def test_narrow_intermediate_fail_closed_cases(self, tmp_path: Path, intermediate_source: str) -> None:
        """Opaque imports, syntax errors, and import-time side effects fail closed."""
        changed_file = tmp_path / "utilities" / "artifactory.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(data="def get_secret():\n    return 'secret'\n", encoding="utf-8")

        intermediate_path = tmp_path / "tests" / "utils.py"
        intermediate_path.parent.mkdir(parents=True)
        intermediate_path.write_text(data=intermediate_source, encoding="utf-8")

        conftest_imported = {"safe", "other"}
        narrowed = _narrow_intermediate_affected_symbols(
            intermediate_path=intermediate_path,
            changed_file=changed_file,
            overlapping={"get_secret"},
            conftest_imported=conftest_imported,
            repo_root=tmp_path,
        )

        assert narrowed == conftest_imported, (
            f"fail-closed intermediate analysis must retain all imported symbols {conftest_imported}, got {narrowed}"
        )

    def test_narrow_intermediate_control_flow_binding_fails_closed_for_bound_name(self, tmp_path: Path) -> None:
        """Top-level control flow defining a symbol fails closed for that symbol while keeping unrelated symbols safe."""
        changed_file = tmp_path / "utilities" / "artifactory.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(data="def get_secret():\n    return 'secret'\n", encoding="utf-8")

        intermediate_path = tmp_path / "tests" / "utils.py"
        intermediate_path.parent.mkdir(parents=True)
        intermediate_path.write_text(
            data=textwrap.dedent("""\
                from utilities.artifactory import get_secret

                FLAG = True
                if FLAG:
                    def conditional_helper():
                        return 1

                def safe_helper():
                    return 2
            """),
            encoding="utf-8",
        )

        narrowed = _narrow_intermediate_affected_symbols(
            intermediate_path=intermediate_path,
            changed_file=changed_file,
            overlapping={"get_secret"},
            conftest_imported={"conditional_helper", "safe_helper"},
            repo_root=tmp_path,
        )

        assert narrowed == {"conditional_helper"}, (
            f"expected only conditional_helper to fail closed while keeping safe_helper safe, got {narrowed}"
        )

    def test_narrow_intermediate_uses_per_run_cache(self, tmp_path: Path) -> None:
        """Per-run cache avoids re-parsing intermediate_path across repeated checks."""
        changed_file = tmp_path / "utilities" / "artifactory.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(data="def get_secret():\n    return 'secret'\n", encoding="utf-8")

        intermediate_path = tmp_path / "tests" / "utils.py"
        intermediate_path.parent.mkdir(parents=True)
        intermediate_path.write_text(
            data=textwrap.dedent("""\
                from utilities.artifactory import get_secret

                def caller():
                    return get_secret()

                def safe():
                    return 1
            """),
            encoding="utf-8",
        )

        narrowing_cache: dict[tuple[Path, Path, frozenset[str]], frozenset[str]] = {}
        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._compute_intermediate_proven_safe_names",
            wraps=_compute_intermediate_proven_safe_names,
        ) as mock_compute:
            first_result = _narrow_intermediate_affected_symbols(
                intermediate_path=intermediate_path,
                changed_file=changed_file,
                overlapping={"get_secret"},
                conftest_imported={"safe"},
                repo_root=tmp_path,
                narrowing_cache=narrowing_cache,
            )
            second_result = _narrow_intermediate_affected_symbols(
                intermediate_path=intermediate_path,
                changed_file=changed_file,
                overlapping={"get_secret"},
                conftest_imported={"caller", "safe"},
                repo_root=tmp_path,
                narrowing_cache=narrowing_cache,
            )

        assert first_result == set(), f"expected empty narrowed symbols for safe-only lookup, got {first_result}"
        assert second_result == {"caller"}, f"expected only caller in narrowed symbols, got {second_result}"
        assert mock_compute.call_count == 1, (
            f"expected per-run narrowing cache to compute once, got {mock_compute.call_count} calls"
        )


class TestExtractDeletedSymbolsFromDiff:
    """Tests for _extract_deleted_symbols_from_diff extracting function/class names."""

    def test_deleted_function(self) -> None:
        """Detects deleted function definitions."""
        diff = (
            "@@ -10,5 +10,0 @@\n"
            "-def skip_no_reencrypt_route(upload_proxy_route):\n"
            "-    if upload_proxy_route.termination != 'reencrypt':\n"
            "-        pytest.skip('Skip testing.')\n"
        )
        result = _extract_deleted_symbols_from_diff(diff_content=diff)
        assert result == {"skip_no_reencrypt_route"}, f"deleted function name must be extracted from diff, got {result}"

    def test_deleted_async_function(self) -> None:
        """Detects deleted async function definitions."""
        diff = "@@ -1,3 +1,0 @@\n-async def fetch_data(url):\n-    return await get(url)\n"
        result = _extract_deleted_symbols_from_diff(diff_content=diff)
        assert result == {"fetch_data"}, f"deleted async function name must be extracted from diff, got {result}"

    def test_deleted_class_and_members(self) -> None:
        """Deleted class and its member methods are both extracted as symbols."""
        diff = "@@ -1,4 +1,0 @@\n-class OldHelper:\n-    def method(self):\n-        pass\n"
        result = _extract_deleted_symbols_from_diff(diff_content=diff)
        assert result == {"OldHelper", "method"}, (
            f"deleted class and member method must both be extracted, got {result}"
        )

    def test_no_deletions_returns_empty(self) -> None:
        """No deletion lines produces empty set."""
        diff = "@@ -1,2 +1,3 @@\n context\n+new_line\n context\n"
        result = _extract_deleted_symbols_from_diff(diff_content=diff)
        assert result == set(), f"diff without deletions must return empty set, got {result}"

    def test_file_header_not_matched(self) -> None:
        """--- file header is not treated as a deletion."""
        diff = "--- a/old_file.py\n+++ b/new_file.py\n@@ -1,1 +1,1 @@\n-old_content\n+new_content\n"
        result = _extract_deleted_symbols_from_diff(diff_content=diff)
        assert result == set(), f"diff file header lines must not be extracted as deleted symbols, got {result}"

    def test_mixed_deletions_and_additions(self) -> None:
        """Only deleted symbol definitions are captured, not added ones."""
        diff = "@@ -1,4 +1,4 @@\n-def old_func():\n-    pass\n+def new_func():\n+    pass\n"
        result = _extract_deleted_symbols_from_diff(diff_content=diff)
        assert result == {"old_func"}, f"only deleted function definitions must be extracted, got {result}"

    def test_deleted_class_member_collides_with_toplevel(self) -> None:
        """Deleted class members are returned as bare names, which may collide with unrelated top-level symbols."""
        diff = (
            "@@ -1,6 +1,0 @@\n"
            "-class OldHelper:\n"
            "-    def setup(self):\n"
            "-        pass\n"
            "-    def teardown(self):\n"
            "-        pass\n"
        )
        result = _extract_deleted_symbols_from_diff(diff_content=diff)
        # Both the class and its members are extracted as independent symbols.
        # "setup" and "teardown" could collide with unrelated top-level fixtures,
        # causing broader test selection — acceptable over-reporting for safety.
        assert result == {"OldHelper", "setup", "teardown"}, (
            f"deleted class and all member names must be extracted, got {result}"
        )

    def test_paren_in_string_keeps_following_deleted_def(self) -> None:
        """A paren inside a string literal must not swallow the next deleted def."""
        diff = '@@ -1,4 +1,0 @@\n-def first(label="("):\n-    return label\n-def removed_helper():\n-    return None\n'
        result = _extract_deleted_symbols_from_diff(diff_content=diff)
        assert result == {"first", "removed_helper"}, (
            f"every deleted def is detected on its own line; removed_helper must not be lost: {result}"
        )


class TestIterDiffStatements:
    """Tests for the statement grouping used for import attribution."""

    def test_balanced_multiline_import_is_one_statement(self) -> None:
        """A parenthesized multi-line import stays grouped as a single statement."""
        diff = "@@ -1,3 +1,0 @@\n-from utilities.ssp import (\n-    guest_agent_version_parser,\n-)\n"
        statements = [statement for sign, statement, _, _ in _iter_diff_statements(diff_content=diff) if sign]
        assert statements == ["from utilities.ssp import (\n    guest_agent_version_parser,\n)"], (
            f"a balanced multiline import must be attributed as one statement: {statements}"
        )


class TestPureDeletionSymbolNarrowing:
    """Tests that pure-deletion diffs enable symbol-level narrowing."""

    def test_pure_deletion_returns_classification_not_none(self, tmp_path: Path) -> None:
        """When a diff only deletes a function, returns SymbolClassification with the deleted symbol."""
        source = textwrap.dedent("""\
            import pytest

            def remaining_func():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that only deletes a function (no additions)
        diff_content = "@@ -3,4 +3,0 @@\n-def deleted_func():\n-    if True:\n-        pytest.skip()\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "Should return SymbolClassification, not None (was the old bug)"
        assert result.modified_symbols == {"deleted_func"}, (
            f"pure deletion must attribute deleted_func in modified_symbols, got {result.modified_symbols}"
        )
        assert result.new_symbols == set(), f"pure deletion must report no new symbols, got {result.new_symbols}"

    def test_pure_deletion_no_symbols_returns_empty_classification(self, tmp_path: Path) -> None:
        """A diff that deletes only non-symbol lines attributes no symbol."""
        source = textwrap.dedent("""\
            import os

            def my_func():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that deletes only a comment/blank line (no function/class defs)
        diff_content = "@@ -1,2 +1,1 @@\n-# old comment\n"
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, "Should return SymbolClassification, not None"
        assert result.modified_symbols == set(), "a deleted comment attributes no symbol"
        assert result.has_unattributed_changes is True, (
            "a deletion the diff cannot attribute must force the conservative fallback"
        )


class TestTypeCheckingLineSafety:
    """Tests that if TYPE_CHECKING: lines are treated as safe unmapped lines."""

    def test_type_checking_guard_is_safe(self, tmp_path: Path) -> None:
        """if TYPE_CHECKING: line should NOT cause conservative fallback."""
        source = textwrap.dedent("""\
            from __future__ import annotations

            from typing import TYPE_CHECKING

            if TYPE_CHECKING:
                from some_module import SomeType

            CONSTANT = 42

            def my_func():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        # Diff that adds TYPE_CHECKING guard (lines 3-6 are additions)
        diff_content = (
            "@@ -1,2 +1,7 @@\n"
            " from __future__ import annotations\n"
            " \n"
            "+from typing import TYPE_CHECKING\n"
            "+\n"
            "+if TYPE_CHECKING:\n"
            "+    from some_module import SomeType\n"
            "+\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, (
            "Should return SymbolClassification, not None \u2014 if TYPE_CHECKING: should be treated as safe"
        )
        assert result.has_unattributed_changes is True, (
            "module-level TYPE_CHECKING guard lines are unmapped and must remain marked unattributed"
        )

    def test_typing_type_checking_guard_is_safe(self, tmp_path: Path) -> None:
        """if typing.TYPE_CHECKING: line should NOT cause conservative fallback."""
        source = textwrap.dedent("""\
            import typing

            if typing.TYPE_CHECKING:
                from some_module import SomeType

            def my_func():
                pass
        """)
        file_path = tmp_path / "module.py"
        file_path.write_text(source)

        diff_content = (
            "@@ -1,1 +1,5 @@\n+import typing\n+\n+if typing.TYPE_CHECKING:\n+    from some_module import SomeType\n+\n"
        )
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert result is not None, (
            "Should return SymbolClassification, not None \u2014 if typing.TYPE_CHECKING: should be treated as safe"
        )
        assert result.has_unattributed_changes is True, (
            "module-level typing.TYPE_CHECKING guard lines are unmapped and must remain marked unattributed"
        )


class TestDecoratorLineRange:
    """Tests that decorator lines are included in symbol line ranges."""

    def test_function_with_decorators_includes_decorator_lines(self) -> None:
        """Decorator lines are included in the function's line range."""
        source = "@pytest.mark.smoke\n@pytest.mark.s390x\ndef test_something():\n    pass\n"
        symbol_map = _build_line_to_symbol_map(source=source)
        # Decorator at line 1 should be included in the range
        assert symbol_map.top_level[0] == (1, 4, "test_something"), (
            "Function range should start at first decorator line"
        )

    def test_class_with_decorators_includes_decorator_lines(self) -> None:
        """Decorator lines are included in the class's line range."""
        source = "@pytest.mark.some_marker('FAKE-1234')\nclass TestFoo:\n    def test_bar(self):\n        pass\n"
        symbol_map = _build_line_to_symbol_map(source=source)
        assert symbol_map.top_level[0] == (1, 4, "TestFoo"), "Class range should start at first decorator line"

    def test_function_without_decorators_unchanged(self) -> None:
        """Functions without decorators start at def keyword."""
        source = "def plain_function():\n    return 1\n"
        symbol_map = _build_line_to_symbol_map(source=source)
        assert symbol_map.top_level[0] == (1, 2, "plain_function"), (
            "Function without decorators should start at def line"
        )

    def test_class_member_with_decorator_includes_decorator_lines(self) -> None:
        """Class member decorator lines are included in member line range."""
        source = "class Foo:\n    @pytest.fixture\n    def my_fixture(self):\n        return 1\n"
        symbol_map = _build_line_to_symbol_map(source=source)
        members = symbol_map.class_members["Foo"].members
        assert members["my_fixture"] == (2, 4), "Member range should start at decorator line"

    def test_decorator_change_maps_to_function(self, tmp_path: Path) -> None:
        """Decorator-only diff change maps to the decorated function."""
        source = (
            "import pytest\n"
            "\n"
            "@pytest.mark.smoke\n"
            "@pytest.mark.s390x\n"
            "def test_something():\n"
            "    pass\n"
            "\n"
            "def test_other():\n"
            "    pass\n"
        )
        diff = (
            "--- a/tests/example/test_file.py\n"
            "+++ b/tests/example/test_file.py\n"
            "@@ -3,6 +3,7 @@\n"
            " @pytest.mark.smoke\n"
            "+@pytest.mark.s390x\n"
            " def test_something():\n"
            "     pass\n"
        )
        source_file = tmp_path / "tests" / "example" / "test_file.py"
        source_file.parent.mkdir(parents=True, exist_ok=True)
        source_file.write_text(source)

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=diff,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=source_file,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )
        assert result is not None, "Should return SymbolClassification, not None"
        assert "test_something" in result.modified_symbols, "Decorator change should map to test_something"
        assert "test_other" not in result.modified_symbols, "Unmodified function should not be in modified symbols"


class TestImportContinuationSafety:
    """Tests that multi-line import continuation lines are treated as safe."""

    def test_import_continuation_line_is_safe(self, tmp_path: Path) -> None:
        """Import continuation lines do not trigger conservative fallback."""
        source = (
            "from utilities.constants.timeouts import (\n"
            "    TIMEOUT_1MIN,\n"
            "    TIMEOUT_2MIN,\n"
            ")\n"
            "\n"
            "def existing_func():\n"
            "    pass\n"
        )
        diff = (
            "--- a/utilities/example.py\n"
            "+++ b/utilities/example.py\n"
            "@@ -1,3 +1,4 @@\n"
            " from utilities.constants.timeouts import (\n"
            "     TIMEOUT_1MIN,\n"
            "+    TIMEOUT_2MIN,\n"
            " )\n"
        )
        source_file = tmp_path / "utilities" / "example.py"
        source_file.parent.mkdir(parents=True, exist_ok=True)
        source_file.write_text(source)

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=diff,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=source_file,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )
        assert result is not None, "Import continuation should not trigger file-level fallback"
        assert result.has_unattributed_changes is True, "an unmapped import continuation must remain unattributed"
        assert result.modified_symbols == set(), (
            "adding an import continuation must not mark an existing symbol as modified"
        )

    def test_import_continuation_with_alias(self, tmp_path: Path) -> None:
        """Import continuation with 'as' alias is treated as safe."""
        source = "from collections.abc import (\n    Generator,\n    Collection as Col,\n)\n\ndef func():\n    pass\n"
        diff = (
            "--- a/utilities/example.py\n"
            "+++ b/utilities/example.py\n"
            "@@ -1,3 +1,4 @@\n"
            " from collections.abc import (\n"
            "     Generator,\n"
            "+    Collection as Col,\n"
            " )\n"
        )
        source_file = tmp_path / "utilities" / "example.py"
        source_file.parent.mkdir(parents=True, exist_ok=True)
        source_file.write_text(source)

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=diff,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=source_file,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )
        assert result is not None, "Import continuation with alias should not trigger fallback"

    def test_closing_paren_is_safe(self, tmp_path: Path) -> None:
        """Closing parenthesis of multi-line import is treated as safe when added on its own line."""
        old_source = "from os.path import (join,)\n\ndef func():\n    pass\n"
        new_source = "from os.path import (\n    join,\n)\n\ndef func():\n    pass\n"
        diff = "".join(
            difflib.unified_diff(
                a=old_source.splitlines(keepends=True),
                b=new_source.splitlines(keepends=True),
                fromfile="a/utils.py",
                tofile="b/utils.py",
                n=3,
            )
        )
        assert "\n+)\n" in diff, f"expected standalone closing paren as an added diff line, got:\n{diff}"
        source_file = tmp_path / "utils.py"
        source_file.write_text(data=new_source, encoding="utf-8")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=diff,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            result = _extract_modified_symbols(
                file_path=source_file,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )
        assert result is not None, "Closing paren should not trigger file-level fallback"

    def test_closing_paren_is_safe_when_function_also_changes(self, tmp_path: Path) -> None:
        """Closing parenthesis line is classified cleanly even when AST fast path is bypassed by a func() edit."""
        old_source = "from os.path import (join,)\n\ndef func():\n    return 1\n"
        new_source = "from os.path import (\n    join,\n)\n\ndef func():\n    return 2\n"
        diff = "".join(
            difflib.unified_diff(
                a=old_source.splitlines(keepends=True),
                b=new_source.splitlines(keepends=True),
                fromfile="a/utils.py",
                tofile="b/utils.py",
                n=3,
            )
        )
        assert "\n+)\n" in diff, f"expected standalone closing paren as an added diff line, got:\n{diff}"
        source_file = tmp_path / "utils.py"
        source_file.write_text(data=new_source, encoding="utf-8")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=diff,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            classification = _extract_modified_symbols(
                file_path=source_file,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert classification is not None, (
            "Closing paren alongside a behavioral func() edit must not trigger file-level fallback"
        )
        assert classification.modified_symbols == {"func"}, (
            f"expected only func in modified_symbols when closing paren is added, got {classification.modified_symbols}"
        )


class TestParseDiffForFunctionsContextReset:
    """Tests that _parse_diff_for_functions resets context on new function definitions."""

    def test_appended_function_not_attributed_to_context(self) -> None:
        """New function appended after context function is attributed correctly."""
        diff = (
            "@@ -50,6 +50,15 @@ def existing_fixture():\n"
            "     return dv\n"
            " \n"
            " \n"
            "+def new_fixture():\n"
            '+    """Brand new fixture."""\n'
            "+    return something\n"
        )
        result = _parse_diff_for_functions(diff_content=diff)
        assert "new_fixture" in result, "Appended function should be in modified set"
        assert "existing_fixture" not in result, (
            "Context function should NOT be in modified set when only new code is appended after it"
        )

    def test_modified_context_function_still_detected(self) -> None:
        """When both the context function and an appended function are modified."""
        diff = (
            "@@ -50,6 +50,15 @@ def existing_fixture():\n"
            "-    return old_dv\n"
            "+    return new_dv\n"
            " \n"
            " \n"
            "+def new_fixture():\n"
            "+    return something\n"
        )
        result = _parse_diff_for_functions(diff_content=diff)
        assert "existing_fixture" in result, "Modified context function should be detected"
        assert "new_fixture" in result, "Appended function should also be detected"

    def test_deleted_function_attributed_correctly(self) -> None:
        """Deleted function definition is attributed to the deleted function, not context."""
        diff = (
            "@@ -50,10 +50,3 @@ def existing_fixture():\n"
            "     return dv\n"
            " \n"
            " \n"
            "-def old_fixture():\n"
            '-    """Old fixture to remove."""\n'
            "-    return old_thing\n"
        )
        result = _parse_diff_for_functions(diff_content=diff)
        assert "old_fixture" in result, "Deleted function should be in modified set"
        assert "existing_fixture" not in result, (
            "Context function should NOT be in modified set when only a subsequent function is deleted"
        )

    def test_async_function_appended(self) -> None:
        """Async function appended after context is attributed correctly."""
        diff = (
            "@@ -10,3 +10,8 @@ def sync_func():\n     pass\n \n+async def new_async_func():\n+    await something()\n"
        )
        result = _parse_diff_for_functions(diff_content=diff)
        assert "new_async_func" in result, "Appended async function should be in modified set"
        assert "sync_func" not in result, (
            "Context function should NOT be in modified set when only async function is appended after it"
        )

    def test_decorator_before_appended_function(self) -> None:
        """Decorator before appended function is not attributed to context function."""
        diff = (
            "@@ -50,6 +50,16 @@ def existing_fixture():\n"
            "     return dv\n"
            " \n"
            '+@pytest.fixture(scope="session")\n'
            "+def new_fixture():\n"
            "+    return something\n"
        )
        result = _parse_diff_for_functions(diff_content=diff)
        assert "new_fixture" in result, "Appended function with decorator should be in modified set"
        assert "existing_fixture" not in result, (
            "Context function should NOT be in modified set when decorator belongs to appended function"
        )

    def test_parse_diff_decorator_bound_to_context_def(self) -> None:
        """Decorator-only diff followed by context def line binds to that function."""
        diff = "@@ -10,6 +10,7 @@ def other_func\n+@pytest.mark.tier3\n def existing_fixture():\n     pass\n"
        result = _parse_diff_for_functions(diff_content=diff)
        assert result == {"existing_fixture"}, f"Decorator change should bind only to context def line, got {result}"


class TestPytestPluginsDetection:
    """Tests that pytest_plugins changes are detected by symbol-level analysis."""

    def test_pytest_plugins_in_symbol_map(self) -> None:
        """pytest_plugins assignment is tracked as a top-level symbol."""
        source = textwrap.dedent("""\
            import logging
            import pytest

            pytest_plugins = [
                "tests.fixtures.network.l2_bridge",
                "tests.fixtures.network.cluster",
            ]

            LOGGER = logging.getLogger(__name__)
        """)
        symbol_map = _build_line_to_symbol_map(source=source)
        symbol_names = {name for _, _, name in symbol_map.top_level}
        assert "pytest_plugins" in symbol_names, "pytest_plugins assignment should be tracked as a top-level symbol"


class TestReadNewFileSourceLocalMode:
    """Local mode must read HEAD via git show, never the uncommitted working tree."""

    def test_local_mode_reads_head_not_uncommitted_working_tree(self, git_repo: Path) -> None:
        """Uncommitted working-tree edits reverting HEAD must not hide committed changes."""
        commit_repo_files(
            repo_path=git_repo,
            files={"module.py": "def helper():\n    return 1\n"},
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"module.py": "def helper():\n    return 2\n"},
            message="head",
        )
        module_path = feature_paths["module.py"]

        # Dirty the working tree by restoring the base implementation without committing.
        module_path.write_text(data="def helper():\n    return 1\n", encoding="utf-8")

        result = _extract_modified_symbols(
            file_path=module_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert result is not None, "a resolvable git diff must produce a classification, not None"
        assert result.modified_symbols == {"helper"}, (
            "local mode must compare base against HEAD, ignoring uncommitted working-tree edits"
        )

    @pytest.mark.parametrize(
        argnames="repo_root_kind",
        argvalues=[
            pytest.param("relative", id="relative-repo-root"),
            pytest.param("symlinked", id="symlinked-repo-root"),
        ],
    )
    def test_read_new_file_source_resolves_relative_and_symlinked_repo_root(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path_factory: pytest.TempPathFactory,
        git_repo: Path,
        repo_root_kind: str,
    ) -> None:
        """Local mode resolves relative and symlinked repo_root paths when reading HEAD."""
        committed_source = "def helper():\n    return 1\n"
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={"module.py": committed_source},
            message="base",
        )
        module_path = base_paths["module.py"]

        if repo_root_kind == "relative":
            monkeypatch.chdir(git_repo.parent)
            repo_root_arg = Path(git_repo.name)
        else:
            symlink_parent = tmp_path_factory.mktemp("symlink_parent")
            repo_root_arg = symlink_parent / "repo_link"
            repo_root_arg.symlink_to(target=git_repo)

        source = _read_new_file_source(
            file_path=module_path.resolve(),
            repo_root=repo_root_arg,
            github_pr_info=None,
            pr_head_ref=None,
        )

        assert source == committed_source, (
            f"_read_new_file_source must resolve {repo_root_kind} repo_root and return HEAD source"
        )

    def test_read_new_file_source_returns_none_when_git_show_fails_in_local_mode(self, tmp_path: Path) -> None:
        """A non-zero git show exit code in local mode returns None instead of reading disk."""
        module_path = tmp_path / "module.py"
        module_path.write_text(data="def helper():\n    return 1\n", encoding="utf-8")

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
            return_value=(False, "", "fatal: bad object HEAD"),
        ) as mock_run_command:
            source = _read_new_file_source(
                file_path=module_path,
                repo_root=tmp_path,
                github_pr_info=None,
                pr_head_ref=None,
            )

        mock_run_command.assert_called_once()
        assert source is None, "git show failure in local mode must return None, never fall back to disk"

    def test_read_new_file_source_returns_none_when_git_show_raises_oserror(self, tmp_path: Path) -> None:
        """An OSError executing git show in local mode returns None conservatively."""
        module_path = tmp_path / "module.py"
        module_path.write_text(data="def helper():\n    return 1\n", encoding="utf-8")

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
            side_effect=OSError("git not found"),
        ) as mock_run_command:
            source = _read_new_file_source(
                file_path=module_path,
                repo_root=tmp_path,
                github_pr_info=None,
                pr_head_ref=None,
            )

        mock_run_command.assert_called_once()
        assert source is None, "run_command OSError in local mode must return None"

    def test_read_new_file_source_returns_none_when_git_show_raises_unicode_decode_error(self, tmp_path: Path) -> None:
        """A UnicodeDecodeError decoding git show output in local mode returns None conservatively."""
        module_path = tmp_path / "module.py"
        module_path.write_text(data="def helper():\n    return 1\n", encoding="utf-8")

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
            side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ) as mock_run_command:
            source = _read_new_file_source(
                file_path=module_path,
                repo_root=tmp_path,
                github_pr_info=None,
                pr_head_ref=None,
            )

        mock_run_command.assert_called_once()
        assert source is None, "run_command UnicodeDecodeError in local mode must return None"


class TestConftestStructuralDeletionsAndLineMapping:
    """Conftest structural deletions fail closed while AST line ranges map long fixtures."""

    def test_pure_deletion_of_pytest_plugins_returns_none_tuple(self, git_repo: Path) -> None:
        """Deleting pytest_plugins with no function changes is a structural conftest change."""
        old_source = (
            "import pytest\n\n"
            'pytest_plugins = ["project_plugin"]\n\n\n'
            "@pytest.fixture()\n"
            "def fixture_a():\n"
            "    return 1\n"
        )
        new_source = "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert (modified_fixtures, modified_functions) == (None, None), (
            "deleting pytest_plugins must flag all dependent tests via (None, None)"
        )

    def test_deletion_of_pytest_plugins_with_fixture_edit_returns_none_tuple(self, git_repo: Path) -> None:
        """Deleting pytest_plugins alongside a fixture edit still triggers structural fallback."""
        old_source = (
            "import pytest\n\n"
            'pytest_plugins = ["project_plugin"]\n\n\n'
            "@pytest.fixture()\n"
            "def fixture_a():\n"
            "    return 1\n"
        )
        new_source = "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 2\n"

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert (modified_fixtures, modified_functions) == (None, None), (
            "deleting pytest_plugins alongside a fixture edit must still return (None, None)"
        )

    def test_unattributed_module_level_deletion_returns_none_tuple(self, git_repo: Path) -> None:
        """Deleting a module-level executable call with no function changes fails closed."""
        old_source = "import pytest\n\nregister_plugin()\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"
        new_source = "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert (modified_fixtures, modified_functions) == (None, None), (
            "unattributed module-level deletion in conftest must return (None, None)"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source"),
        argvalues=[
            pytest.param(
                "import pytest\n\nregister_plugin()\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n",
                (
                    "import pytest\n\n\n"
                    "@pytest.fixture()\n"
                    "def fixture_a():\n"
                    "    return 1\n\n\n"
                    "@pytest.fixture()\n"
                    "def fixture_b():\n"
                    "    return 2\n"
                ),
                id="delete-module-call-plus-new-fixture",
            ),
            pytest.param(
                "import pytest\n\nregister_plugin()\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n",
                "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 2\n",
                id="delete-module-call-plus-edit-fixture",
            ),
            pytest.param(
                "import pytest\nfrom extra_fixtures import *\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n",
                "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 2\n",
                id="delete-star-import-plus-edit-fixture",
            ),
            pytest.param(
                (
                    "import os\n"
                    "import pytest\n\n"
                    'os.environ["FLAG"] = "1"\n\n\n'
                    "@pytest.fixture()\n"
                    "def fixture_a():\n"
                    "    return 1\n"
                ),
                "import os\nimport pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 2\n",
                id="delete-subscript-assign-plus-edit-fixture",
            ),
            pytest.param(
                "import pytest\n\nconfig.flag = True\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n",
                "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 2\n",
                id="delete-attribute-assign-plus-edit-fixture",
            ),
        ],
    )
    def test_structural_deletion_alongside_fixture_changes_returns_none_tuple(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
    ) -> None:
        """Structural module-level deletions fail closed even when fixtures are added or edited."""
        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert (modified_fixtures, modified_functions) == (None, None), (
            "deleting a structural module-level statement alongside fixture changes must return (None, None)"
        )

    def test_purely_additive_fixture_with_pep8_blank_lines_returns_empty_sets(self, git_repo: Path) -> None:
        """Appending a new fixture with standard PEP 8 blank lines does not trigger conservative fallback."""
        old_source = "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"
        new_source = (
            "import pytest\n\n\n"
            "@pytest.fixture()\n"
            "def fixture_a():\n"
            "    return 1\n\n\n"
            "@pytest.fixture()\n"
            "def fixture_b():\n"
            "    return 2\n"
        )

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert (modified_fixtures, modified_functions) == (set(), set()), (
            "appending a purely additive fixture with PEP 8 blank lines must return empty sets, not (None, None)"
        )

    def test_deleting_top_level_constant_with_fixture_edit_reports_both(self, git_repo: Path) -> None:
        """Deleting a top-level constant alongside a fixture edit reports both symbols."""
        old_source = "import pytest\n\nDEFAULT_TIMEOUT = 10\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"
        new_source = "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 2\n"

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_fixtures == {"fixture_a"}, (
            f"edited fixture_a must be reported in modified_fixtures, got {modified_fixtures}"
        )
        assert modified_functions == {"DEFAULT_TIMEOUT"}, (
            f"deleted top-level constant DEFAULT_TIMEOUT must be reported in modified_functions, "
            f"got {modified_functions}"
        )

    def test_removed_conftest_with_structural_statement_and_fixture_returns_none_tuple(self, git_repo: Path) -> None:
        """A removed conftest.py that had a structural statement alongside a fixture returns (None, None)."""
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": (
                    "import pytest\n\nregister_plugin()\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"
                ),
            },
            message="base",
        )
        conftest_path = remove_repo_file_on_branch(
            repo_path=git_repo,
            relative_path="conftest.py",
            message="remove conftest",
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=conftest_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status="removed",
        )

        assert (modified_fixtures, modified_functions) == (None, None), (
            "removing a conftest with a structural statement alongside a fixture must return (None, None)"
        )

    @pytest.mark.parametrize(
        argnames="new_source",
        argvalues=[
            pytest.param(
                (
                    "import pytest\n"
                    "from tests.fixtures.network_v2 import shared_fixture\n\n\n"
                    "@pytest.fixture()\n"
                    "def fixture_a():\n"
                    "    return 1\n"
                ),
                id="modify-reexported-fixture-import",
            ),
            pytest.param(
                "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n",
                id="remove-reexported-fixture-import",
            ),
        ],
    )
    def test_reexported_fixture_import_edit_or_removal_reports_modified_fixture(
        self,
        git_repo: Path,
        new_source: str,
    ) -> None:
        """Modifying or removing a re-exported fixture import includes it in modified_fixtures."""
        old_source = (
            "import pytest\n"
            "from tests.fixtures.network import shared_fixture\n\n\n"
            "@pytest.fixture()\n"
            "def fixture_a():\n"
            "    return 1\n"
        )

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_fixtures == {"shared_fixture"}, (
            f"modified or removed re-exported fixture import must include shared_fixture, got {modified_fixtures}"
        )
        assert modified_functions == set(), (
            f"unreferenced re-exported fixture import must not populate modified_functions, got {modified_functions}"
        )

    def test_missing_base_source_with_unattributed_changes_and_fixture_edit_returns_none_tuple(
        self, git_repo: Path
    ) -> None:
        """When old_tree is None and unattributed changes accompany a fixture edit, return (None, None)."""
        old_source = "import pytest\n\nregister_plugin()\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"
        new_source = "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 2\n"

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
            return_value=None,
        ):
            modified_fixtures, modified_functions = extract_conftest_from_git_repo(
                git_repo=git_repo,
                old_source=old_source,
                new_source=new_source,
                extractor=_extract_modified_items_from_conftest,
            )

        assert (modified_fixtures, modified_functions) == (None, None), (
            "unattributed changes with missing base source (old_tree is None) must fail closed to (None, None)"
        )

    def test_modified_top_level_constant_referenced_by_fixture_propagates(self, git_repo: Path) -> None:
        """Modifying a top-level constant referenced by a fixture propagates into modified_functions."""
        old_source = (
            "import pytest\n\nDEFAULT_TIMEOUT = 10\n\n\n@pytest.fixture()\ndef vm():\n    return DEFAULT_TIMEOUT\n"
        )
        new_source = (
            "import pytest\n\nDEFAULT_TIMEOUT = 20\n\n\n@pytest.fixture()\ndef vm():\n    return DEFAULT_TIMEOUT\n"
        )

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_fixtures == set(), "vm fixture body itself was not edited"
        assert modified_functions is not None, "constant edit must not fall back to None"
        assert "DEFAULT_TIMEOUT" in modified_functions, (
            f"modified top-level constant DEFAULT_TIMEOUT must propagate, got {modified_functions}"
        )

    def test_proven_docstring_only_conftest_edit_returns_empty_sets(self, git_repo: Path) -> None:
        """A proven docstring-only edit in conftest still produces empty sets."""
        old_source = (
            '"""Old module docstring."""\n'
            "\n"
            "import pytest\n"
            "\n\n"
            "@pytest.fixture()\n"
            "def fixture_a():\n"
            '    """Old fixture docstring."""\n'
            "    return 1\n"
        )
        new_source = old_source.replace("Old module docstring.", "New module docstring.").replace(
            "Old fixture docstring.", "New fixture docstring."
        )

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert (modified_fixtures, modified_functions) == (set(), set()), (
            "proven docstring-only edits in conftest must return empty sets"
        )

    def test_long_fixture_edit_without_def_in_hunk_header_selects_fixture(self, tmp_path: Path) -> None:
        """AST line ranges map a change deep inside a long fixture even with a -U0 diff."""
        body_lines = "".join(f"    step_{index} = {index}\n" for index in range(1, 20))
        old_source = f"import pytest\n\n\n@pytest.fixture()\ndef long_fixture():\n{body_lines}    return step_1\n"
        new_source = old_source.replace("    return step_1\n", "    return step_19\n")
        diff_content = "".join(
            difflib.unified_diff(
                a=old_source.splitlines(keepends=True),
                b=new_source.splitlines(keepends=True),
                fromfile="a/conftest.py",
                tofile="b/conftest.py",
                n=0,
            )
        )
        assert "def long_fixture" not in diff_content, "zero-context diff must not include the def line or header"

        mapped = _parse_diff_for_functions(
            diff_content=diff_content,
            new_source=new_source,
            old_source=old_source,
        )
        assert mapped == {"long_fixture"}, (
            f"_parse_diff_for_functions must map zero-context diff lines to long_fixture via AST ranges, got {mapped}"
        )

        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text(data=new_source, encoding="utf-8")
        mock_result = type("Result", (), {"returncode": 0, "stdout": diff_content, "stderr": ""})()

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                return_value=mock_result,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
            )

        assert modified_fixtures == {"long_fixture"}, (
            "AST line-range mapping must attribute deep edits inside a long fixture even without a def hunk header"
        )
        assert modified_functions == set(), "long_fixture is a fixture, not a plain function"

    def test_collect_removal_symbols_keeps_deleted_func_after_deleted_triple_dash_line(self) -> None:
        """Deleting a '---' line inside a multiline string must not drift old line numbers."""
        old_source = (
            'def kept_func():\n    """Header\n---\n    Footer"""\n    return 1\ndef deleted_func():\n    return 2\n'
        )
        new_source = 'def kept_func():\n    """Header\n    Footer"""\n    return 1\n'
        diff_content = "".join(
            difflib.unified_diff(
                a=old_source.splitlines(keepends=True),
                b=new_source.splitlines(keepends=True),
                fromfile="a/module.py",
                tofile="b/module.py",
                n=3,
            )
        )
        old_symbol_map = _build_line_to_symbol_map(source=old_source)
        deleted_statements = [
            (statement, old_line_number)
            for sign, statement, old_line_number, _ in _iter_diff_statements(diff_content=diff_content)
            if sign == "-"
        ]
        assert ("---", 3) in deleted_statements, (
            f"expected _iter_diff_statements to emit deleted '---' at old line 3, got {deleted_statements}"
        )
        assert ("def deleted_func():", 6) in deleted_statements, (
            f"expected _iter_diff_statements to emit deleted 'def deleted_func():' at old line 6, "
            f"got {deleted_statements}"
        )

        removal_symbols, has_unattributed, _ = _collect_removal_symbols(
            diff_content=diff_content,
            body_modified_symbols=set(),
            modified_members={},
            get_old_symbol_map=lambda: old_symbol_map,
            non_behavioral_symbols={"kept_func"},
        )

        assert "deleted_func" in removal_symbols, (
            f"deleted_func must remain in removal_symbols after a deleted '---' hunk line, got {removal_symbols}"
        )
        assert has_unattributed is False, "non-behavioral docstring removal and deleted_func are both attributed"

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source", "expected_fixture"),
        argvalues=[
            pytest.param(
                'import pytest\n\n\n@pytest.fixture()\ndef yaml_fixture():\n    return """\n---\nkind: Pod\n"""\n',
                'import pytest\n\n\n@pytest.fixture()\ndef yaml_fixture():\n    return """\nkind: Pod\n"""\n',
                "yaml_fixture",
                id="delete-triple-dash-line",
            ),
            pytest.param(
                'import pytest\n\n\n@pytest.fixture()\ndef banner_fixture():\n    return """\ntitle\n"""\n',
                'import pytest\n\n\n@pytest.fixture()\ndef banner_fixture():\n    return """\n+++\ntitle\n"""\n',
                "banner_fixture",
                id="add-triple-plus-line",
            ),
        ],
    )
    def test_parse_diff_for_functions_detects_triple_dash_and_plus_edits_in_multiline_strings(
        self,
        old_source: str,
        new_source: str,
        expected_fixture: str,
    ) -> None:
        """Deleting '---' or adding '+++' inside a fixture's multiline string detects the fixture."""
        diff_content = "".join(
            difflib.unified_diff(
                a=old_source.splitlines(keepends=True),
                b=new_source.splitlines(keepends=True),
                fromfile="a/conftest.py",
                tofile="b/conftest.py",
                n=3,
            )
        )

        modified = _parse_diff_for_functions(
            diff_content=diff_content,
            new_source=new_source,
            old_source=old_source,
        )

        assert modified == {expected_fixture}, (
            f"expected {expected_fixture} to be detected for multiline string marker edit, got {modified}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source", "expected_fixtures"),
        argvalues=[
            pytest.param(
                "from tests.fixtures.network import (\n    fixture_a,\n    fixture_b,\n)\n",
                "from tests.fixtures.network import (\n    fixture_a,\n)\n",
                {"fixture_b"},
                id="delete-single-imported-fixture",
            ),
            pytest.param(
                "from tests.fixtures.v1 import (\n    fixture_a,\n    fixture_b,\n)\n",
                "from tests.fixtures.v2 import (\n    fixture_a,\n    fixture_b,\n)\n",
                {"fixture_a", "fixture_b"},
                id="change-import-module-path",
            ),
        ],
    )
    def test_multiline_from_import_reports_only_changed_bindings(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
        expected_fixtures: set[str],
    ) -> None:
        """Multi-line from-import edits report only the deleted or repointed bindings."""
        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_fixtures == expected_fixtures, (
            f"expected modified_fixtures to be {expected_fixtures}, got {modified_fixtures}"
        )
        assert modified_functions == set(), (
            f"unreferenced from-import edits must not populate modified_functions, got {modified_functions}"
        )

    @pytest.mark.parametrize(
        argnames="new_source",
        argvalues=[
            pytest.param(
                "import pytest\n\n\n@pytest.fixture()\ndef my_fix():\n    return 1\n",
                id="replace-with-fixture-def",
            ),
            pytest.param(
                "import pytest\n\nmy_fix = None\n",
                id="replace-with-assignment",
            ),
        ],
    )
    def test_replacing_from_import_with_definition_or_assignment_reports_modified_fixture(
        self,
        git_repo: Path,
        new_source: str,
    ) -> None:
        """Replacing a from-import with a local fixture definition or assignment reports it in modified_fixtures."""
        old_source = "import pytest\nfrom shared_fixtures import my_fix\n"

        modified_fixtures, _ = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_fixtures is not None, "replacing a from-import must not fall back to None"
        assert "my_fix" in modified_fixtures, (
            f"replacing from-import of my_fix must report it in modified_fixtures, got {modified_fixtures}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source", "expected_fixture"),
        argvalues=[
            pytest.param(
                "import pytest\n\n\n@pytest.fixture()\ndef my_fixture():\n    return 1\n",
                (
                    "import pytest\n\n\n"
                    "@pytest.fixture()\n"
                    "def my_fixture():\n"
                    "    return 1\n\n\n"
                    "my_fixture = wrap(my_fixture)\n"
                ),
                "my_fixture",
                id="shadow-fixture-with-assignment",
            ),
            pytest.param(
                "from shared_fixtures import my_fix\n",
                "from shared_fixtures import my_fix\nfrom override_fixtures import my_fix\n",
                "my_fix",
                id="shadow-from-import-with-override-import",
            ),
        ],
    )
    def test_shadowing_existing_binding_reports_modified_fixture(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
        expected_fixture: str,
    ) -> None:
        """Appending a shadowing assignment or import below an existing binding reports it in modified_fixtures."""
        modified_fixtures, _ = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_fixtures is not None, "shadowing an existing binding must not fall back to None"
        assert expected_fixture in modified_fixtures, (
            f"shadowing {expected_fixture} must report it in modified_fixtures, got {modified_fixtures}"
        )

    def test_removed_conftest_reports_fixture_and_top_level_constant(self, git_repo: Path) -> None:
        """Removing a conftest.py reports both its fixtures and top-level constants."""
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": (
                    "import pytest\n\nDEFAULT_TIMEOUT = 10\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"
                ),
            },
            message="base",
        )
        conftest_path = remove_repo_file_on_branch(
            repo_path=git_repo,
            relative_path="conftest.py",
            message="remove conftest",
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=conftest_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status="removed",
        )

        assert modified_fixtures is not None, "removing a non-structural conftest must not fall back to None"
        assert modified_functions is not None, "removing a non-structural conftest must not fall back to None"
        assert "fixture_a" in modified_fixtures, (
            f"removed fixture_a must be reported in modified_fixtures, got {modified_fixtures}"
        )
        assert "DEFAULT_TIMEOUT" in modified_functions, (
            f"removed constant DEFAULT_TIMEOUT must be reported in modified_functions, got {modified_functions}"
        )

    def test_local_git_rm_conftest_without_file_status_reports_fixture_and_constant(self, git_repo: Path) -> None:
        """Local-mode git rm conftest.py with file_status=None still reports fixtures and constants."""
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": (
                    "import pytest\n\nDEFAULT_TIMEOUT = 10\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n"
                ),
            },
            message="base",
        )
        conftest_path = remove_repo_file_on_branch(
            repo_path=git_repo,
            relative_path="conftest.py",
            message="remove conftest",
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=conftest_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=None,
        )

        assert modified_fixtures == {"fixture_a"}, (
            f"local git rm conftest.py must report removed fixture_a, got {modified_fixtures}"
        )
        assert modified_functions is not None, "local git rm conftest.py must not fall back to None"
        assert "DEFAULT_TIMEOUT" in modified_functions, (
            f"local git rm conftest.py must report removed constant DEFAULT_TIMEOUT, got {modified_functions}"
        )

    def test_remote_partial_pure_deletion_reports_fixture_and_constant(self, tmp_path: Path) -> None:
        """Remote partial pure-deletion with new_tree=None reports both the deleted constant and fixture."""
        base_source = (
            "import pytest\n\n"
            "DEFAULT_TIMEOUT = 10\n\n\n"
            "@pytest.fixture()\n"
            "def vm_fixture():\n"
            "    setup = 1\n"
            "    return setup\n"
        )
        new_source = "import pytest\n\n\n\n@pytest.fixture()\ndef vm_fixture():\n    return setup\n"
        diff_content = "".join(
            difflib.unified_diff(
                a=base_source.splitlines(keepends=True),
                b=new_source.splitlines(keepends=True),
                fromfile="a/conftest.py",
                tofile="b/conftest.py",
                n=3,
            )
        )
        conftest_path = tmp_path / "conftest.py"
        conftest_path.write_text(data=new_source, encoding="utf-8")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=base_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=None,
            ),
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7},
                pr_diffs_cache={"conftest.py": diff_content},
                file_status=None,
                is_checkout=False,
                pr_head_ref="headsha",
            )

        assert modified_fixtures == {"vm_fixture"}, (
            f"remote partial pure-deletion must report vm_fixture, got {modified_fixtures}"
        )
        assert modified_functions is not None, "remote partial pure-deletion must not fall back to None"
        assert "DEFAULT_TIMEOUT" in modified_functions, (
            f"remote partial pure-deletion must report deleted constant DEFAULT_TIMEOUT, got {modified_functions}"
        )

    def test_cross_kind_reordering_of_import_and_fixture_reports_modified_fixture(self, git_repo: Path) -> None:
        """Moving a from-import across a same-named fixture changes the final binding and reports the fixture."""
        old_source = (
            "import pytest\nfrom mod import my_fixture\n\n\n@pytest.fixture()\ndef my_fixture():\n    return 1\n"
        )
        new_source = (
            "import pytest\n\n\n@pytest.fixture()\ndef my_fixture():\n    return 1\n\n\nfrom mod import my_fixture\n"
        )

        modified_fixtures, _ = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_fixtures is not None, "reordering same-named bindings must not fall back to None"
        assert "my_fixture" in modified_fixtures, (
            f"reordering from-import below my_fixture must report it in modified_fixtures, got {modified_fixtures}"
        )

    def test_appending_plain_function_shadowing_from_import_reports_fixture_and_function(self, git_repo: Path) -> None:
        """Appending a plain def with the same name as an existing from-import reports both fixture and function."""
        old_source = "from helpers import shared_fix\n"
        new_source = "from helpers import shared_fix\n\n\ndef shared_fix():\n    return 1\n"

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_fixtures is not None, "shadowing a from-import with a def must not fall back to None"
        assert modified_functions is not None, "shadowing a from-import with a def must not fall back to None"
        assert "shared_fix" in modified_fixtures, (
            f"shadowing from-import shared_fix must report it in modified_fixtures, got {modified_fixtures}"
        )
        assert "shared_fix" in modified_functions, (
            f"appending def shared_fix must also report it in modified_functions, got {modified_functions}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source", "expected_fixture"),
        argvalues=[
            pytest.param(
                "import pytest\n\n\n@pytest.fixture()\ndef my_fixture():\n    return 1\n",
                (
                    "import pytest\n\n\n"
                    "@pytest.fixture()\n"
                    "def my_fixture():\n"
                    "    return 1\n"
                    "my_fixture = wrap(my_fixture)\n"
                ),
                "my_fixture",
                id="rebind-fixture-after-def",
            ),
            pytest.param(
                "from shared import my_fix\n",
                "import my_fix\n",
                "my_fix",
                id="replace-from-import-with-plain-import",
            ),
        ],
    )
    def test_missing_base_source_rebinding_or_replaced_from_import_reports_fixture(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
        expected_fixture: str,
    ) -> None:
        """When old_tree is None, rebinding a fixture or replacing a from-import still reports the fixture."""
        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
            return_value=None,
        ):
            modified_fixtures, _ = extract_conftest_from_git_repo(
                git_repo=git_repo,
                old_source=old_source,
                new_source=new_source,
                extractor=_extract_modified_items_from_conftest,
            )

        assert modified_fixtures is not None, (
            "rebinding or replacing a from-import without base source must not fall back to None"
        )
        assert expected_fixture in modified_fixtures, (
            f"expected {expected_fixture} in modified_fixtures when old_tree is None, got {modified_fixtures}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source"),
        argvalues=[
            pytest.param(
                (
                    "import pytest\n\n"
                    "TIMEOUT = 30\n\n\n"
                    "@pytest.fixture()\n"
                    "def my_fixture(seconds=TIMEOUT):\n"
                    "    return seconds\n"
                ),
                (
                    "import pytest\n\n\n"
                    "@pytest.fixture()\n"
                    "def my_fixture(seconds=TIMEOUT):\n"
                    "    return seconds\n\n\n"
                    "TIMEOUT = 30\n"
                ),
                id="move-constant-below-fixture",
            ),
            pytest.param(
                "import pytest\n\n\n@pytest.fixture()\ndef my_fixture():\n    return 1\n",
                "@pytest.fixture()\ndef my_fixture():\n    return 1\n\n\nimport pytest\n",
                id="move-import-below-fixture",
            ),
            pytest.param(
                "X = 1\nif COND:\n    X = 2\n",
                "if COND:\n    X = 2\nX = 1\n",
                id="move-assignment-across-conditional-rebind",
            ),
            pytest.param(
                (
                    "import pytest\n"
                    "from mod import DEFAULT_TIMEOUT, OTHER\n\n\n"
                    "@pytest.fixture()\n"
                    "def my_fixture(timeout=DEFAULT_TIMEOUT):\n"
                    "    return timeout\n"
                ),
                (
                    "import pytest\n\n\n"
                    "@pytest.fixture()\n"
                    "def my_fixture(timeout=DEFAULT_TIMEOUT):\n"
                    "    return timeout\n\n\n"
                    "from mod import DEFAULT_TIMEOUT, OTHER, EXTRA\n"
                ),
                id="move-and-edit-multi-name-import-below-fixture",
            ),
        ],
    )
    def test_cross_symbol_top_level_reordering_returns_none_tuple(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
    ) -> None:
        """Reordering top-level statements across definitions or control flow returns (None, None)."""
        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert (modified_fixtures, modified_functions) == (None, None), (
            f"cross-symbol top-level reordering in conftest must return (None, None), "
            f"got {(modified_fixtures, modified_functions)}"
        )

    def test_missing_base_source_pure_addition_def_shadowing_from_import_reports_fixture(
        self,
        git_repo: Path,
    ) -> None:
        """When old_tree is None, appending a shadowing def below an unchanged from-import reports the fixture."""
        old_source = "from helpers import shared_fix\n"
        new_source = "from helpers import shared_fix\ndef shared_fix():\n    return 1\n"

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
            return_value=None,
        ):
            modified_fixtures, _ = extract_conftest_from_git_repo(
                git_repo=git_repo,
                old_source=old_source,
                new_source=new_source,
                extractor=_extract_modified_items_from_conftest,
            )

        assert modified_fixtures is not None, (
            "pure-addition def shadowing an unchanged from-import without base source must not fall back to None"
        )
        assert "shared_fix" in modified_fixtures, (
            f"shadowing from-import shared_fix when old_tree is None must report it in modified_fixtures, "
            f"got {modified_fixtures}"
        )

    def test_syntax_invalid_new_conftest_on_pure_deletion_returns_none_tuple(self, git_repo: Path) -> None:
        """A pure-deletion diff that leaves the new conftest.py syntax-invalid returns (None, None)."""
        old_source = "@pytest.fixture()\ndef my_fixture():\n    return 1\n"
        new_source = "@pytest.fixture()\ndef my_fixture():\n"

        modified_fixtures, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert (modified_fixtures, modified_functions) == (None, None), (
            f"syntax-invalid new conftest.py on pure-deletion diff must return (None, None), "
            f"got {(modified_fixtures, modified_functions)}"
        )

    def test_missing_base_source_deleted_multiline_from_import_reports_all_fixtures(self, git_repo: Path) -> None:
        """When old_tree is None, deleting a multiline from-import with an opening-line name reports all fixtures."""
        old_source = "from shared import (fix_a,\n    fix_b,\n)\n"
        new_source = "import fix_a\nimport fix_b\n"

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
            return_value=None,
        ):
            modified_fixtures, _ = extract_conftest_from_git_repo(
                git_repo=git_repo,
                old_source=old_source,
                new_source=new_source,
                extractor=_extract_modified_items_from_conftest,
            )

        assert modified_fixtures is not None, (
            "replacing a multiline from-import without base source must not fall back to None"
        )
        assert {"fix_a", "fix_b"}.issubset(modified_fixtures), (
            f"expected both fix_a and fix_b in modified_fixtures when old_tree is None, got {modified_fixtures}"
        )

    def test_removed_conftest_with_empty_diff_reports_fixture_and_helper_function(self, tmp_path: Path) -> None:
        """Removing a conftest.py with an empty diff still reports both fixtures and helper functions."""
        base_source = (
            "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n\n\ndef helper_fn():\n    return 2\n"
        )
        conftest_path = tmp_path / "conftest.py"

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
            return_value=base_source,
        ):
            modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
                changed_file=conftest_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7},
                pr_diffs_cache={"conftest.py": ""},
                file_status="removed",
                is_checkout=False,
                pr_head_ref="headsha",
            )

        assert modified_fixtures is not None, (
            "removing a non-structural conftest with an empty diff must not fall back to None"
        )
        assert modified_functions is not None, (
            "removing a non-structural conftest with an empty diff must not fall back to None"
        )
        assert "fixture_a" in modified_fixtures, (
            f"removed fixture_a must be reported in modified_fixtures, got {modified_fixtures}"
        )
        assert "helper_fn" in modified_functions, (
            f"removed helper_fn must be reported in modified_functions, got {modified_functions}"
        )

    def test_unchanged_star_import_with_appended_fixture_reports_modified_fixture(self, git_repo: Path) -> None:
        """Appending a fixture under an unchanged base star import reports that fixture as modified."""
        old_source = "from legacy import *\n"
        new_source = "from legacy import *\n\n\n@pytest.fixture()\ndef foo():\n    return 1\n"

        modified_fixtures, _ = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_fixtures is not None, "appending a fixture under a base star import must not fall back to None"
        assert "foo" in modified_fixtures, (
            f"appended fixture foo under a base star import must be in modified_fixtures, got {modified_fixtures}"
        )

    def test_unchanged_unpacking_assignment_with_rebind_reports_modified_function(self, git_repo: Path) -> None:
        """Appending a rebind below an unchanged tuple-unpacking assignment reports the name in modified_functions."""
        old_source = "TIMEOUT, RETRIES = 10, 3\n"
        new_source = "TIMEOUT, RETRIES = 10, 3\nTIMEOUT = 999\n"

        _, modified_functions = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_functions is not None, (
            "appending a rebind below an unchanged unpacking assignment must not fall back to None"
        )
        assert "TIMEOUT" in modified_functions, (
            f"rebinding unpacked TIMEOUT must report it in modified_functions, got {modified_functions}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source", "expected_result"),
        argvalues=[
            pytest.param(
                "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n",
                (
                    "import pytest\n\n\n"
                    "@pytest.fixture()\n"
                    "def fixture_a():\n"
                    "    return 1\n\n\n"
                    "@pytest.fixture(autouse=True)\n"
                    "def auto_setup():\n"
                    "    return True\n"
                ),
                (None, None),
                id="add-autouse-fixture-fails-closed",
            ),
            pytest.param(
                (
                    "import pytest\n\n\n"
                    "@pytest.fixture(autouse=True)\n"
                    "def auto_setup():\n"
                    '    """Old docs."""\n'
                    "    return True\n"
                ),
                (
                    "import pytest\n\n\n"
                    "@pytest.fixture(autouse=True)\n"
                    "def auto_setup():\n"
                    '    """New docs."""\n'
                    "    return True\n"
                ),
                (set(), set()),
                id="autouse-fixture-docstring-only-edit-returns-empty",
            ),
            pytest.param(
                "import pytest\n\n\n@pytest.fixture()\ndef fixture_a():\n    return 1\n",
                (
                    "import pytest\n\n\n"
                    "@pytest.fixture()\n"
                    "def fixture_a():\n"
                    "    return 1\n\n\n"
                    "@pytest.fixture()\n"
                    "def unused_fixture():\n"
                    "    return 2\n"
                ),
                (set(), set()),
                id="add-ordinary-unused-fixture-returns-empty",
            ),
            pytest.param(
                (
                    "import pytest\n\n"
                    "FIXTURE_OPTS = {'autouse': True}\n\n\n"
                    "@pytest.fixture()\n"
                    "def fixture_a():\n"
                    "    return 1\n"
                ),
                (
                    "import pytest\n\n"
                    "FIXTURE_OPTS = {'autouse': True}\n\n\n"
                    "@pytest.fixture()\n"
                    "def fixture_a():\n"
                    "    return 1\n\n\n"
                    "@pytest.fixture(**FIXTURE_OPTS)\n"
                    "def dynamic_setup():\n"
                    "    return True\n"
                ),
                (None, None),
                id="kwargs-unpacked-fixture-decorator-fails-closed",
            ),
            pytest.param(
                (
                    "import pytest\n\n"
                    "TIMEOUT = 10\n\n\n"
                    "@pytest.fixture(autouse=True)\n"
                    "def auto_setup():\n"
                    "    return TIMEOUT\n"
                ),
                (
                    "import pytest\n\n"
                    "TIMEOUT = 20\n\n\n"
                    "@pytest.fixture(autouse=True)\n"
                    "def auto_setup():\n"
                    "    return TIMEOUT\n"
                ),
                (None, None),
                id="unchanged-autouse-fixture-referencing-modified-constant-fails-closed",
            ),
        ],
    )
    def test_autouse_fixture_changes_and_docstring_edits(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
        expected_result: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Adding an autouse fixture fails closed; autouse docstring edits and ordinary unused fixtures return empty."""
        result = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert result == expected_result, f"expected {expected_result} for conftest fixture change, got {result}"

    def test_added_conftest_with_autouse_fixture_returns_none_tuple(self, git_repo: Path) -> None:
        """A newly added conftest.py defining an autouse fixture returns (None, None)."""
        commit_repo_files(repo_path=git_repo, files={"README.md": "base\n"}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={
                "conftest.py": (
                    "import pytest\n\n\n@pytest.fixture(autouse=True)\ndef auto_setup():\n    return True\n"
                ),
            },
            message="add conftest",
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=feature_paths["conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status="added",
        )

        assert (modified_fixtures, modified_functions) == (None, None), (
            f"newly added conftest with autouse fixture must return (None, None), "
            f"got {(modified_fixtures, modified_functions)}"
        )


class TestCrossModuleRuntimeDocstrings:
    """End-to-end MarkerTestAnalyzer.analyze_impact tests for cross-module docstring readers."""

    @pytest.mark.parametrize(
        argnames="test_source",
        argvalues=[
            pytest.param(
                "import pytest\n"
                "from utils import helper\n\n"
                "@pytest.mark.smoke\n"
                "def test_helper():\n"
                '    assert helper.__doc__ == "Old docs."\n',
                id="dunder-doc",
            ),
            pytest.param(
                "import inspect\n"
                "import pytest\n"
                "from utils import helper\n\n"
                "@pytest.mark.smoke\n"
                "def test_helper():\n"
                '    assert inspect.getdoc(helper) == "Old docs."\n',
                id="inspect-getdoc",
            ),
        ],
    )
    def test_docstring_only_edit_runs_tests_when_dependent_reads_docstrings(
        self,
        git_repo: Path,
        test_source: str,
    ) -> None:
        """A docstring-only edit triggers tests when a dependent module inspects docstrings."""
        old_utils = 'def helper() -> int:\n    """Old docs."""\n    return 1\n'
        new_utils = 'def helper() -> int:\n    """New docs."""\n    return 1\n'
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils,
            new_utils_source=new_utils,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is True, (
            "a docstring-only edit must run dependent tests when a dependent module reads docstrings"
        )

    def test_comment_and_formatting_edit_skips_tests_even_when_dependent_reads_dunder_doc(self, git_repo: Path) -> None:
        """A comment/formatting-only edit does not trigger tests even if a dependent reads __doc__."""
        old_utils = 'def helper() -> int:\n    """Stable docs."""\n    return 1\n'
        new_utils = 'def helper() -> int:\n    """Stable docs."""\n    # clarify return value\n    return (1)\n'
        test_source = (
            "import pytest\n"
            "from utils import helper\n\n"
            "@pytest.mark.smoke\n"
            "def test_helper():\n"
            "    assert helper() == 1\n"
            '    assert helper.__doc__ == "Stable docs."\n'
        )
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils,
            new_utils_source=new_utils,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is False, (
            "comments and formatting do not alter __doc__, so dependent tests should not run"
        )

    def test_docstring_only_edit_skips_tests_when_dependent_does_not_read_docstrings(self, git_repo: Path) -> None:
        """A docstring-only edit skips tests when no dependent module reads docstrings."""
        old_utils = 'def helper() -> int:\n    """Old docs."""\n    return 1\n'
        new_utils = 'def helper() -> int:\n    """New docs."""\n    return 1\n'
        test_source = (
            "import pytest\n"
            "from utils import helper\n\n"
            "@pytest.mark.smoke\n"
            "def test_helper():\n"
            "    assert helper() == 1\n"
        )
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils,
            new_utils_source=new_utils,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is False, (
            "a docstring-only edit must not trigger tests when no dependent module inspects docstrings"
        )

    def test_unparsable_dependent_module_fails_closed_on_docstring_edit(self, git_repo: Path) -> None:
        """A dependent module with a SyntaxError disables docstring stripping and fails closed."""
        old_utils = 'def helper() -> int:\n    """Old docs."""\n    return 1\n'
        new_utils = 'def helper() -> int:\n    """New docs."""\n    return 1\n'
        test_source = (
            "import pytest\n"
            "from utils import helper\n\n"
            "@pytest.mark.smoke\n"
            "def test_helper():\n"
            "    assert helper() == 1\n"
        )
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils,
            new_utils_source=new_utils,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            extra_files={"broken_dep.py": "def broken(:\n"},
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is True, (
            "an unparsable dependent module must fail closed and keep docstring edits flagged"
        )

    def test_uncommitted_working_tree_removal_of_dunder_doc_in_unchanged_dependent_still_triggers(
        self,
        git_repo: Path,
    ) -> None:
        """An uncommitted working-tree edit removing helper.__doc__ from an unchanged dependent still inspects HEAD."""
        old_utils = 'def helper() -> int:\n    """Old docs."""\n    return 1\n'
        new_utils = 'def helper() -> int:\n    """New docs."""\n    return 1\n'
        committed_test_source = (
            "import pytest\n"
            "from utils import helper\n\n"
            "@pytest.mark.smoke\n"
            "def test_helper():\n"
            '    assert helper.__doc__ == "Old docs."\n'
        )
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils,
            new_utils_source=new_utils,
            test_source=committed_test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
        )

        # Dirty the unchanged test file in the working tree by removing helper.__doc__ without committing.
        (git_repo / "tests" / "test_sample.py").write_text(
            data=(
                "import pytest\n"
                "from utils import helper\n\n"
                "@pytest.mark.smoke\n"
                "def test_helper():\n"
                "    assert helper() == 1\n"
            ),
            encoding="utf-8",
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is True, (
            "unchanged dependent modules must be inspected from HEAD, ignoring uncommitted working-tree edits"
        )

    @pytest.mark.parametrize(
        argnames=("new_utils_source", "expected_should_run"),
        argvalues=[
            pytest.param(
                '"""New module docs."""\n\nDOCS = __doc__\n',
                True,
                id="edited-module-docstring-triggers",
            ),
            pytest.param(
                '"""Old module docs."""\n\n# comment only\nDOCS = __doc__\n',
                False,
                id="comment-only-edit-skips",
            ),
        ],
    )
    def test_module_reading_own_dunder_doc_triggers_on_module_docstring_edit_not_comment(
        self,
        git_repo: Path,
        new_utils_source: str,
        expected_should_run: bool,
    ) -> None:
        """A module assigning DOCS = __doc__ triggers tests on module docstring edits, not comment-only edits."""
        old_utils_source = '"""Old module docs."""\n\nDOCS = __doc__\n'
        test_source = (
            "import pytest\n"
            "from utils import DOCS\n\n"
            "@pytest.mark.smoke\n"
            "def test_helper():\n"
            '    assert DOCS == "Old module docs."\n'
        )
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"DOCS"},
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is expected_should_run, (
            f"expected should_run_tests={expected_should_run} for DOCS = __doc__ module edit, "
            f"got {result.should_run_tests}"
        )

    def test_self_modified_test_file_reading_own_dunder_doc_runs_on_module_docstring_edit(
        self,
        git_repo: Path,
    ) -> None:
        """A marked test file reading its own __doc__ runs when its leading module docstring changes."""
        base_test_source = (
            '"""Old test module docs."""\n\n'
            "import pytest\n\n"
            "@pytest.mark.smoke\n"
            "def test_self_doc():\n"
            '    assert __doc__ == "Old test module docs."\n'
        )
        head_test_source = (
            '"""New test module docs."""\n\n'
            "import pytest\n\n"
            "@pytest.mark.smoke\n"
            "def test_self_doc():\n"
            '    assert __doc__ == "Old test module docs."\n'
        )
        commit_repo_files(repo_path=git_repo, files={"tests/test_sample.py": base_test_source}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/test_sample.py": head_test_source},
            message="head",
        )
        test_path = feature_paths["tests/test_sample.py"]

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=git_repo,
            base_branch="main",
        )
        node_id = "tests/test_sample.py::test_self_doc"
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path.resolve(),
                test_name="test_self_doc",
                node_id=node_id,
                dependencies=set(),
                fixtures=set(),
                symbol_imports={},
            )
        }

        result = analyzer.analyze_impact(changed_files=[test_path])

        assert result.should_run_tests is True, (
            "a self-modified test file reading its own __doc__ must run when its module docstring changes"
        )

    def test_non_docstring_edit_skips_reading_unchanged_dependent_modules(self, git_repo: Path) -> None:
        """A non-docstring edit in utils.py does not read unchanged dependent test modules."""
        old_utils = 'def helper() -> int:\n    """Stable docs."""\n    return 1\n'
        new_utils = 'def helper() -> int:\n    """Stable docs."""\n    return 2\n'
        test_source = (
            "import pytest\n"
            "from utils import helper\n\n"
            "@pytest.mark.smoke\n"
            "def test_helper():\n"
            "    assert helper() == 1\n"
        )
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils,
            new_utils_source=new_utils,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
        )

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
            wraps=_read_new_file_source,
        ) as read_source_mock:
            result = analyzer.analyze_impact(changed_files=[utils_path])

        read_paths = {call.kwargs["file_path"].resolve() for call in read_source_mock.call_args_list}
        dependent_test_path = (git_repo / "tests" / "test_sample.py").resolve()

        assert result.should_run_tests is True, (
            "a behavioral edit in helper must still trigger the dependent marked test"
        )
        assert dependent_test_path not in read_paths, (
            f"a non-docstring edit in utils.py must not read unchanged dependent module {dependent_test_path}, "
            f"read paths: {read_paths}"
        )

    @pytest.mark.parametrize(
        argnames="repo_root_kind",
        argvalues=[
            pytest.param("symlinked", id="symlinked-repo-root"),
            pytest.param("relative", id="relative-repo-root"),
        ],
    )
    def test_dependent_modules_use_runtime_docstrings_matches_unresolved_test_file_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path_factory: pytest.TempPathFactory,
        git_repo: Path,
        repo_root_kind: str,
    ) -> None:
        """Unresolved MarkedTest.file_path under a symlinked or relative repo_root matches changed_set."""
        base_test_source = "from utils import helper\n\ndef test_helper():\n    assert helper() == 1\n"
        head_test_source = 'from utils import helper\n\ndef test_helper():\n    assert helper.__doc__ == "New"\n'

        commit_repo_files(
            repo_path=git_repo,
            files={
                "utils.py": 'def helper():\n    """Old"""\n    return 1\n',
                "tests/test_sample.py": base_test_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={
                "utils.py": 'def helper():\n    """New"""\n    return 1\n',
                "tests/test_sample.py": head_test_source,
            },
            message="head",
        )
        utils_path = feature_paths["utils.py"]
        test_path = feature_paths["tests/test_sample.py"]

        # Restore working tree to base test source so only HEAD (matched via changed_set) reads __doc__.
        test_path.write_text(data=base_test_source, encoding="utf-8")

        if repo_root_kind == "relative":
            monkeypatch.chdir(git_repo.parent)
            repo_root_arg = Path(git_repo.name)
        else:
            symlink_parent = tmp_path_factory.mktemp("docstring_symlink_parent")
            repo_root_arg = symlink_parent / "repo_link"
            repo_root_arg.symlink_to(target=git_repo)

        unresolved_test_path = repo_root_arg / "tests" / "test_sample.py"
        unresolved_utils_path = repo_root_arg / "utils.py"
        node_id = "tests/test_sample.py::test_helper"
        marked_tests = {
            node_id: MarkedTest(
                file_path=unresolved_test_path,
                test_name="test_helper",
                node_id=node_id,
                dependencies={unresolved_utils_path},
                fixtures=set(),
                symbol_imports={unresolved_utils_path: {"helper"}},
            )
        }

        uses_docstrings = _dependent_modules_use_runtime_docstrings(
            changed_file=utils_path.resolve(),
            marked_tests=marked_tests,
            cache={},
            changed_set={utils_path.resolve(), test_path.resolve()},
            repo_root=repo_root_arg,
            github_pr_info=None,
            pr_head_ref=None,
        )

        assert uses_docstrings is True, (
            f"unresolved MarkedTest.file_path under {repo_root_kind} repo_root must match changed_set and read HEAD"
        )

    @pytest.mark.parametrize(
        argnames=("fetch_result", "expected_uses_docstrings"),
        argvalues=[
            pytest.param((None, True), False, id="http-404-absent-returns-false"),
            pytest.param((None, False), True, id="non-404-error-fails-closed"),
        ],
    )
    def test_file_uses_runtime_docstrings_remote_pr_mode_404_vs_error(
        self,
        tmp_path: Path,
        fetch_result: tuple[str | None, bool],
        expected_uses_docstrings: bool,
    ) -> None:
        """Remote PR mode caches False on HTTP 404 absence and fails closed (True) on non-404 errors."""
        target_file = tmp_path / "dep.py"
        cache: dict[Path, bool] = {}
        github_pr_info = {"repo": "owner/repo", "pr_number": 7, "token": "token"}

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_file_at_ref_with_status",
            return_value=fetch_result,
        ) as fetch_mock:
            first_result = _file_uses_runtime_docstrings(
                file_path=target_file,
                cache=cache,
                changed_set=set(),
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
                pr_head_ref="headsha",
                is_checkout=False,
            )
            cached_result = _file_uses_runtime_docstrings(
                file_path=target_file,
                cache=cache,
                changed_set=set(),
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
                pr_head_ref="headsha",
                is_checkout=False,
            )

        assert first_result is expected_uses_docstrings, (
            f"remote PR mode with fetch_result={fetch_result!r} must return {expected_uses_docstrings}, "
            f"got {first_result}"
        )
        assert cached_result is expected_uses_docstrings, (
            f"cached remote PR mode lookup must return {expected_uses_docstrings}, got {cached_result}"
        )
        assert cache[target_file.resolve()] is expected_uses_docstrings, (
            f"cache must store {expected_uses_docstrings} for {target_file.resolve()}, got {cache}"
        )
        assert fetch_mock.call_count == 1, (
            f"second lookup must hit cache without re-fetching, got call_count={fetch_mock.call_count}"
        )

    @pytest.mark.parametrize(
        argnames=("run_results", "expected_commands", "expected_uses_docstrings"),
        argvalues=[
            pytest.param(
                {
                    "show": (True, "def helper() -> int:\n    return 1\n", ""),
                    "ls-tree": (True, "100644 blob abcdef1234567890\tdep.py\n", ""),
                },
                [
                    ["git", "show", "headsha:dep.py"],
                    ["git", "ls-tree", "headsha", "--", "dep.py"],
                ],
                False,
                id="git-show-plain-source",
            ),
            pytest.param(
                {
                    "show": (False, "", "fatal: path 'dep.py' does not exist in 'headsha'"),
                    "cat-file": (True, "", ""),
                },
                [
                    ["git", "show", "headsha:dep.py"],
                    ["git", "cat-file", "-e", "headsha^{commit}"],
                ],
                False,
                id="git-missing-path-returns-false",
            ),
            pytest.param(
                {
                    "show": (False, "", "fatal: path 'dep.py' does not exist in 'headsha'"),
                    "cat-file": (False, "", ""),
                },
                [
                    ["git", "show", "headsha:dep.py"],
                    ["git", "cat-file", "-e", "headsha^{commit}"],
                ],
                True,
                id="git-missing-path-with-missing-commit-fails-closed",
            ),
            pytest.param(
                {
                    "show": (False, "", "fatal: bad object headsha\n"),
                },
                [["git", "show", "headsha:dep.py"]],
                True,
                id="git-unexpected-error-fails-closed",
            ),
        ],
    )
    def test_file_uses_runtime_docstrings_checkout_mode_uses_git_show(
        self,
        tmp_path: Path,
        run_results: dict[str, tuple[bool, str, str]],
        expected_commands: list[list[str]],
        expected_uses_docstrings: bool,
    ) -> None:
        """Checkout mode reads unchanged dependents via git show without remote HTTP fetches."""
        target_file = tmp_path / "dep.py"
        cache: dict[Path, bool] = {}

        def dispatch_git_command(command: list[str], **_kwargs: object) -> tuple[bool, str, str]:
            subcommand = command[1]
            assert subcommand in run_results, f"unexpected git subcommand {subcommand!r} in {command}"
            return run_results[subcommand]

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
                side_effect=dispatch_git_command,
            ) as run_cmd_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_file_at_ref_with_status",
                side_effect=AssertionError(
                    "checkout mode must not call _fetch_file_at_ref_with_status for unchanged dependents"
                ),
            ),
        ):
            result = _file_uses_runtime_docstrings(
                file_path=target_file,
                cache=cache,
                changed_set=set(),
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
                pr_head_ref="headsha",
                is_checkout=True,
            )

        assert result is expected_uses_docstrings, (
            f"checkout mode git command results {run_results!r} must return {expected_uses_docstrings}, got {result}"
        )
        assert cache[target_file.resolve()] is expected_uses_docstrings, (
            f"checkout mode must cache {expected_uses_docstrings} for {target_file.resolve()}, got {cache}"
        )
        actual_commands = [call.kwargs["command"] for call in run_cmd_mock.call_args_list]
        assert actual_commands == expected_commands, (
            f"checkout mode must execute {expected_commands}, got {actual_commands}"
        )

    @pytest.mark.parametrize(
        argnames=("head_source", "expected_modified", "expected_new", "expected_runtime_docstring_change"),
        argvalues=[
            pytest.param(
                '"""Old module docs."""\n\n\n'
                'def helper() -> int:\n    """Old helper docs."""\n    return 1\n\n\n'
                'def unused_helper() -> int:\n    """Brand new docs."""\n    return 2\n',
                set(),
                {"unused_helper"},
                False,
                id="new-unused-function-with-docstring",
            ),
            pytest.param(
                '"""Old module docs."""\n\n\ndef helper() -> int:\n    """New helper docs."""\n    return 1\n',
                {"helper"},
                set(),
                False,
                id="edited-existing-function-docstring",
            ),
            pytest.param(
                '"""New module docs."""\n\n\ndef helper() -> int:\n    """Old helper docs."""\n    return 1\n',
                set(),
                set(),
                True,
                id="edited-module-leading-docstring",
            ),
        ],
    )
    def test_external_strip_docstrings_false_scopes_runtime_docstring_change(
        self,
        git_repo: Path,
        head_source: str,
        expected_modified: set[str],
        expected_new: set[str],
        expected_runtime_docstring_change: bool,
    ) -> None:
        """External allow_docstring_stripping=False flags module docstring edits without widening function edits."""
        base_source = '"""Old module docs."""\n\n\ndef helper() -> int:\n    """Old helper docs."""\n    return 1\n'
        commit_repo_files(repo_path=git_repo, files={"utils.py": base_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"utils.py": head_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths["utils.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            allow_docstring_stripping=False,
        )

        assert classification is not None, (
            "extracting symbols with allow_docstring_stripping=False must return a SymbolClassification"
        )
        assert classification.has_runtime_docstring_change is expected_runtime_docstring_change, (
            f"expected has_runtime_docstring_change={expected_runtime_docstring_change}, got {classification}"
        )
        assert classification.modified_symbols == expected_modified, (
            f"expected modified_symbols={expected_modified}, got {classification.modified_symbols}"
        )
        assert classification.new_symbols == expected_new, (
            f"expected new_symbols={expected_new}, got {classification.new_symbols}"
        )

    @pytest.mark.parametrize(
        argnames=("test_source", "expected_should_run"),
        argvalues=[
            pytest.param(
                "import pytest\n"
                "from utils import helper\n\n"
                "@pytest.mark.smoke\n"
                "def test_helper():\n"
                '    assert helper.__doc__ == "Old docs."\n',
                True,
                id="reads-dunder-doc",
            ),
            pytest.param(
                "import pytest\n"
                "from utils import helper\n\n"
                "@pytest.mark.smoke\n"
                "def test_helper():\n"
                "    assert helper() == 1\n",
                False,
                id="ignores-docstring",
            ),
        ],
    )
    def test_pure_deletion_of_function_docstring_respects_external_docstring_reader(
        self,
        git_repo: Path,
        test_source: str,
        expected_should_run: bool,
    ) -> None:
        """Deleting only a function docstring runs tests if and only if an external dependent reads docstrings."""
        old_utils = 'def helper() -> int:\n    """Old docs."""\n    return 1\n'
        new_utils = "def helper() -> int:\n    return 1\n"
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils,
            new_utils_source=new_utils,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is expected_should_run, (
            f"deleting only helper docstring expected should_run_tests={expected_should_run}, "
            f"got {result.should_run_tests}"
        )


class TestPrModeHeadShaMismatch:
    """PR mode must fall back conservatively when head SHA or contents_url ref mismatches."""

    def test_get_pr_file_diff_returns_none_on_contents_url_ref_mismatch(self) -> None:
        """get_pr_file_diff returns None when contents_url ?ref= differs from expected_head_sha."""
        response = build_pr_files_response(
            files_payload=[
                {
                    "filename": "utils.py",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-old\n+new\n",
                    "contents_url": "https://api.github.com/repos/owner/repo/contents/utils.py?ref=newsha",
                }
            ]
        )

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
            return_value=response,
        ):
            diff = get_pr_file_diff(
                repo="owner/repo",
                pr_number=7,
                file_path="utils.py",
                expected_head_sha="oldsha",
            )

        assert diff is None, f"contents_url ref mismatch in get_pr_file_diff must return None, got {diff!r}"

    def test_get_modified_function_names_returns_none_on_ref_mismatch_in_checkout_mode(self, tmp_path: Path) -> None:
        """_get_modified_function_names returns None immediately on ref mismatch without running local git diff."""
        file_path = tmp_path / "utils.py"
        file_path.write_text(data="def helper() -> int:\n    return 1\n", encoding="utf-8")
        response = build_pr_files_response(
            files_payload=[
                {
                    "filename": "utils.py",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-old\n+new\n",
                    "contents_url": "https://api.github.com/repos/owner/repo/contents/utils.py?ref=newsha",
                }
            ]
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                return_value=response,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.subprocess.run",
                side_effect=AssertionError("local git diff fallback must not run on PR head ref mismatch"),
            ),
        ):
            modified_names = _get_modified_function_names(
                file_path=file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
                is_checkout=True,
                pr_head_ref="oldsha",
            )

        assert modified_names is None, (
            f"ref mismatch in checkout mode must return None without falling back to git diff, got {modified_names}"
        )

    def test_prefetch_pr_diffs_returns_none_tuple_on_contents_url_ref_mismatch(self) -> None:
        """_prefetch_pr_diffs returns (None, None) when contents_url ?ref= differs from expected_head_sha."""
        response = build_pr_files_response(
            files_payload=[
                {
                    "filename": "utils.py",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-old\n+new\n",
                    "contents_url": "https://api.github.com/repos/owner/repo/contents/utils.py?ref=newsha",
                }
            ]
        )

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
            return_value=response,
        ):
            diffs, statuses = _prefetch_pr_diffs(
                repo="owner/repo",
                pr_number=7,
                expected_head_sha="oldsha",
            )

        assert (diffs, statuses) == (None, None), (
            f"contents_url ref mismatch in _prefetch_pr_diffs must return (None, None), got {(diffs, statuses)}"
        )

    @pytest.mark.parametrize(
        argnames="changed_filename",
        argvalues=[
            pytest.param("utils.py", id="module-file-mismatch"),
            pytest.param("conftest.py", id="conftest-file-mismatch"),
        ],
    )
    def test_analyze_impact_falls_back_conservatively_on_pr_head_sha_mismatch(
        self,
        tmp_path: Path,
        changed_filename: str,
    ) -> None:
        """When _fetch_pr_head_and_base_shas changes across prefetch, analyze_impact falls back and runs tests."""
        changed_file = tmp_path / changed_filename
        changed_file.write_text(data="def helper() -> int:\n    return 1\n", encoding="utf-8")
        test_file = tmp_path / "tests" / "test_sample.py"
        unrelated_test_file = tmp_path / "tests" / "test_unrelated.py"
        test_file.parent.mkdir(parents=True, exist_ok=True)
        test_file.write_text(data="def test_helper():\n    assert True\n", encoding="utf-8")
        unrelated_test_file.write_text(data="def test_unrelated():\n    assert True\n", encoding="utf-8")

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
        )
        node_id = "tests/test_sample.py::test_helper"
        unrelated_node_id = "tests/test_unrelated.py::test_unrelated"
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_file.resolve(),
                test_name="test_helper",
                node_id=node_id,
                dependencies={changed_file.resolve()},
                fixtures=set(),
                symbol_imports={} if changed_filename == "conftest.py" else {changed_file.resolve(): {"helper"}},
            ),
            unrelated_node_id: MarkedTest(
                file_path=unrelated_test_file.resolve(),
                test_name="test_unrelated",
                node_id=unrelated_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
        }

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                side_effect=[("sha-1", "base-1"), ("sha-2", "base-1"), ("sha-3", "base-1")],
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._prefetch_pr_diffs",
                return_value=({changed_filename: "@@ -1 +1 @@\n-# old\n+# new\n"}, {changed_filename: "modified"}),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._extract_modified_symbols",
                side_effect=AssertionError("_extract_modified_symbols must not be called after head SHA mismatch"),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._extract_modified_items_from_conftest",
                side_effect=AssertionError(
                    "_extract_modified_items_from_conftest must not be called after head SHA mismatch"
                ),
            ),
        ):
            result = analyzer.analyze_impact(changed_files=[changed_file])

        affected_node_ids = {entry["node_id"] for entry in result.affected_tests}
        assert result.should_run_tests is True, (
            f"PR head SHA mismatch on {changed_filename} must fall back conservatively and run affected tests"
        )
        assert affected_node_ids == {node_id, unrelated_node_id}, (
            f"persistent PR head SHA mismatch must conservatively flag all marked tests, got {affected_node_ids}"
        )

    def test_checkout_mode_analyze_impact_raises_on_head_sha_mismatch(self, tmp_path: Path) -> None:
        """Checkout mode raises AnalyzerGitError when local HEAD differs from PR head SHA."""
        changed_file = tmp_path / "utils.py"
        changed_file.write_text(data="def helper() -> int:\n    return 1\n", encoding="utf-8")

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
            is_checkout=True,
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                return_value=("pr-head-sha", "pr-base-sha"),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._prefetch_pr_diffs",
                return_value=({"utils.py": "@@ -1 +1 @@\n-old\n+new\n"}, {"utils.py": "modified"}),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._resolve_local_head_sha",
                return_value="different-checkout-sha",
            ),
            pytest.raises(expected_exception=AnalyzerGitError, match="does not match PR head SHA"),
        ):
            analyzer.analyze_impact(changed_files=[changed_file])

    def test_run_github_mode_returns_error_on_checkout_head_mismatch(self, tmp_path: Path) -> None:
        """run_github_mode returns (None, 1) when checkout analysis raises AnalyzerGitError."""
        mock_analyzer = MagicMock()
        mock_analyzer.marked_tests = {"tests/test_sample.py::test_sample": MagicMock()}
        mock_analyzer.analyze_impact.side_effect = AnalyzerGitError(
            "Checkout HEAD (local-sha) does not match PR head SHA (pr-sha)"
        )
        args = argparse.Namespace(
            repo="org/repo",
            pr=42,
            github_token="fake-token",
            checkout=True,
            workdir=tmp_path,
            work_dir=None,
            markers="smoke",
        )

        with (
            patch(target="scripts.tests_analyzer.pytest_marker_analyzer.cleanup_temp_dir"),
            patch(target="scripts.tests_analyzer.pytest_marker_analyzer.checkout_pr"),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.get_pr_changed_files",
                return_value=["utils.py"],
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.get_pr_info",
                return_value={"base_ref": "main", "head_ref": "feature-branch"},
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
                return_value=(True, "", ""),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.MarkerTestAnalyzer",
                return_value=mock_analyzer,
            ),
        ):
            result, exit_code = run_github_mode(args=args)

        assert (result, exit_code) == (None, 1), (
            f"run_github_mode must return (None, 1) on AnalyzerGitError, got {(result, exit_code)}"
        )

    def test_pr_head_mismatch_single_retry_preserves_renamed_conftest_and_reconciles_changed_files(
        self,
        tmp_path: Path,
    ) -> None:
        """Retry succeeding on attempt 2 preserves renamed conftest scope and reconciles changed_files."""
        old_test = tmp_path / "tests" / "old" / "test_old.py"
        new_test = tmp_path / "tests" / "new" / "test_new.py"
        other_test = tmp_path / "tests" / "other" / "test_other.py"
        dest_conftest = tmp_path / "tests" / "new" / "conftest.py"
        extra_file = tmp_path / "extra_prefetched.py"
        for file_path, content in (
            (old_test, "def test_old():\n    assert True\n"),
            (new_test, "def test_new():\n    assert True\n"),
            (other_test, "def test_other():\n    assert True\n"),
            (dest_conftest, "import pytest\n\n@pytest.fixture()\ndef moved_fix():\n    return 1\n"),
            (extra_file, "VALUE = 2\n"),
        ):
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(data=content, encoding="utf-8")

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
        )
        old_node_id = "tests/old/test_old.py::test_old"
        new_node_id = "tests/new/test_new.py::test_new"
        other_node_id = "tests/other/test_other.py::test_other"
        analyzer.marked_tests = {
            old_node_id: MarkedTest(
                file_path=old_test.resolve(),
                test_name="test_old",
                node_id=old_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
            new_node_id: MarkedTest(
                file_path=new_test.resolve(),
                test_name="test_new",
                node_id=new_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
            other_node_id: MarkedTest(
                file_path=other_test.resolve(),
                test_name="test_other",
                node_id=other_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
        }

        attempt_1_response = build_pr_files_response(
            files_payload=[
                {
                    "filename": "tests/new/conftest.py",
                    "previous_filename": "tests/old/conftest.py",
                    "status": "renamed",
                    "patch": "",
                    "contents_url": (
                        "https://api.github.com/repos/owner/repo/contents/tests/new/conftest.py?ref=sha-1"
                    ),
                }
            ]
        )
        attempt_2_response = build_pr_files_response(
            files_payload=[
                {
                    "filename": "tests/new/conftest.py",
                    "status": "modified",
                    "patch": "",
                    "contents_url": (
                        "https://api.github.com/repos/owner/repo/contents/tests/new/conftest.py?ref=sha-2"
                    ),
                },
                {
                    "filename": "extra_prefetched.py",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n",
                    "contents_url": ("https://api.github.com/repos/owner/repo/contents/extra_prefetched.py?ref=sha-2"),
                },
            ]
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                side_effect=[("sha-1", "base-1"), ("sha-2", "base-1"), ("sha-2", "base-1")],
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                side_effect=[attempt_1_response, attempt_2_response],
            ),
        ):
            result = analyzer.analyze_impact(changed_files=[dest_conftest])

        affected_node_ids = {entry["node_id"] for entry in result.affected_tests}
        expected_changed_files = ["extra_prefetched.py", "tests/new/conftest.py", "tests/old/conftest.py"]
        assert result.should_run_tests is True, "retrying after PR head advance must flag affected tests"
        assert old_node_id in affected_node_ids, (
            f"renamed tests/old/conftest.py scope must be preserved across retry, got {affected_node_ids}"
        )
        assert new_node_id in affected_node_ids, (
            f"destination tests/new/conftest.py scope must be flagged, got {affected_node_ids}"
        )
        assert other_node_id not in affected_node_ids, (
            f"unrelated test outside renamed conftest scopes must not be flagged on successful retry, "
            f"got {affected_node_ids}"
        )
        assert result.changed_files == expected_changed_files, (
            f"AnalysisResult.changed_files must be reconciled and sorted as {expected_changed_files}, "
            f"got {result.changed_files}"
        )

    def test_pr_head_persistent_mismatch_flags_all_tests_and_preserves_renamed_conftest(
        self,
        tmp_path: Path,
    ) -> None:
        """Persistent PR head mismatch flags all marked tests without losing tests/old/conftest.py."""
        old_test = tmp_path / "tests" / "old" / "test_old.py"
        other_test = tmp_path / "tests" / "other" / "test_other.py"
        dest_conftest = tmp_path / "tests" / "new" / "conftest.py"
        for file_path, content in (
            (old_test, "def test_old():\n    assert True\n"),
            (other_test, "def test_other():\n    assert True\n"),
            (dest_conftest, "import pytest\n\n@pytest.fixture()\ndef moved_fix():\n    return 1\n"),
        ):
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(data=content, encoding="utf-8")

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
        )
        old_node_id = "tests/old/test_old.py::test_old"
        other_node_id = "tests/other/test_other.py::test_other"
        analyzer.marked_tests = {
            old_node_id: MarkedTest(
                file_path=old_test.resolve(),
                test_name="test_old",
                node_id=old_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
            other_node_id: MarkedTest(
                file_path=other_test.resolve(),
                test_name="test_other",
                node_id=other_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
        }

        attempt_1_response = build_pr_files_response(
            files_payload=[
                {
                    "filename": "tests/new/conftest.py",
                    "previous_filename": "tests/old/conftest.py",
                    "status": "renamed",
                    "patch": "",
                    "contents_url": (
                        "https://api.github.com/repos/owner/repo/contents/tests/new/conftest.py?ref=sha-1"
                    ),
                }
            ]
        )
        attempt_2_response = build_pr_files_response(
            files_payload=[
                {
                    "filename": "tests/new/conftest.py",
                    "status": "modified",
                    "patch": "",
                    "contents_url": (
                        "https://api.github.com/repos/owner/repo/contents/tests/new/conftest.py?ref=sha-2"
                    ),
                }
            ]
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                side_effect=[("sha-1", "base-1"), ("sha-2", "base-1"), ("sha-3", "base-1")],
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                side_effect=[attempt_1_response, attempt_2_response],
            ),
        ):
            result = analyzer.analyze_impact(changed_files=[dest_conftest])

        affected_node_ids = {entry["node_id"] for entry in result.affected_tests}
        expected_changed_files = ["tests/new/conftest.py", "tests/old/conftest.py"]
        assert result.should_run_tests is True, "persistent PR head mismatch must trigger all marked tests"
        assert affected_node_ids == {old_node_id, other_node_id}, (
            f"persistent PR head mismatch must flag all marked tests, got {affected_node_ids}"
        )
        assert result.changed_files == expected_changed_files, (
            f"persistent mismatch must retain tests/old/conftest.py in changed_files, got {result.changed_files}"
        )
        for entry in result.affected_tests:
            assert any("tests/old/conftest.py" in dep for dep in entry["dependencies"]), (
                f"conservative fallback dependencies must preserve tests/old/conftest.py, got {entry['dependencies']}"
            )

    def test_removed_file_base_ref_accepted_while_modified_mismatch_rejected(self) -> None:
        """Removed files with base-SHA contents_url ?ref= pass while mismatched modified files are rejected."""
        removed_patch = "@@ -1 +0,0 @@\n-old\n"
        modified_patch = "@@ -1 +1 @@\n-old\n+new\n"
        accepted_payload = [
            {
                "filename": "deleted.py",
                "status": "removed",
                "patch": removed_patch,
                "contents_url": "https://api.github.com/repos/owner/repo/contents/deleted.py?ref=basesha",
            },
            {
                "filename": "utils.py",
                "status": "modified",
                "patch": modified_patch,
                "contents_url": "https://api.github.com/repos/owner/repo/contents/utils.py?ref=headsha",
            },
        ]
        mismatched_payload = [
            accepted_payload[0],
            {
                "filename": "utils.py",
                "status": "modified",
                "patch": modified_patch,
                "contents_url": "https://api.github.com/repos/owner/repo/contents/utils.py?ref=stalesha",
            },
        ]

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
            side_effect=[
                build_pr_files_response(files_payload=accepted_payload),
                build_pr_files_response(files_payload=accepted_payload),
                build_pr_files_response(files_payload=mismatched_payload),
                build_pr_files_response(files_payload=mismatched_payload),
            ],
        ):
            accepted_diffs, accepted_statuses = _prefetch_pr_diffs(
                repo="owner/repo",
                pr_number=7,
                expected_head_sha="headsha",
            )
            removed_diff = get_pr_file_diff(
                repo="owner/repo",
                pr_number=7,
                file_path="deleted.py",
                expected_head_sha="headsha",
            )
            rejected_prefetch = _prefetch_pr_diffs(
                repo="owner/repo",
                pr_number=7,
                expected_head_sha="headsha",
            )
            rejected_diff = get_pr_file_diff(
                repo="owner/repo",
                pr_number=7,
                file_path="utils.py",
                expected_head_sha="headsha",
            )

        assert accepted_diffs == {"deleted.py": removed_patch, "utils.py": modified_patch}, (
            f"_prefetch_pr_diffs must accept removed file with base-SHA ref, got {accepted_diffs}"
        )
        assert accepted_statuses == {"deleted.py": "removed", "utils.py": "modified"}, (
            f"_prefetch_pr_diffs must preserve statuses for removed and modified files, got {accepted_statuses}"
        )
        assert removed_diff == removed_patch, (
            f"get_pr_file_diff must accept removed file with base-SHA ref, got {removed_diff!r}"
        )
        assert rejected_prefetch == (None, None), (
            f"_prefetch_pr_diffs must reject modified file with mismatched ref, got {rejected_prefetch}"
        )
        assert rejected_diff is None, (
            f"get_pr_file_diff must reject modified file with mismatched ref, got {rejected_diff!r}"
        )

    @pytest.mark.parametrize(
        argnames="page_two_error",
        argvalues=[
            pytest.param(
                HTTPError(
                    url="https://api.github.com/repos/owner/repo/pulls/7/files?per_page=100&page=2",
                    code=500,
                    msg="Server Error",
                    hdrs=Message(),
                    fp=None,
                ),
                id="http-error",
            ),
            pytest.param(
                URLError(reason="network unreachable"),
                id="url-error",
            ),
        ],
    )
    def test_prefetch_pr_diffs_returns_none_and_clears_renames_on_incomplete_pagination(
        self,
        page_two_error: Exception,
    ) -> None:
        """_prefetch_pr_diffs returns (None, None) and clears previous_filenames_out if a later page fails."""
        page_one_payload = [
            {
                "filename": "renamed_module.py",
                "previous_filename": "old_module.py",
                "status": "renamed",
                "patch": "@@ -1 +1 @@\n-old\n+new\n",
            },
            *[
                {
                    "filename": f"module_{index}.py",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-old\n+new\n",
                }
                for index in range(1, GITHUB_API_MAX_PER_PAGE)
            ],
        ]
        previous_filenames: dict[str, str] = {}

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
            side_effect=[build_pr_files_response(files_payload=page_one_payload), page_two_error],
        ) as urlopen_mock:
            diffs, statuses = _prefetch_pr_diffs(
                repo="owner/repo",
                pr_number=7,
                previous_filenames_out=previous_filenames,
            )

        requested_urls = [call.args[0].full_url for call in urlopen_mock.call_args_list]
        assert requested_urls == [
            f"https://api.github.com/repos/owner/repo/pulls/7/files?per_page={GITHUB_API_MAX_PER_PAGE}&page=1",
            f"https://api.github.com/repos/owner/repo/pulls/7/files?per_page={GITHUB_API_MAX_PER_PAGE}&page=2",
        ], f"expected pages 1 and 2 requested in order before page-2 failure, got {requested_urls}"
        assert (diffs, statuses) == (None, None), (
            f"incomplete pagination raising {page_two_error!r} must return (None, None), got {(diffs, statuses)}"
        )
        assert not previous_filenames, (
            f"incomplete pagination raising {page_two_error!r} must clear previous_filenames_out, "
            f"got {previous_filenames}"
        )


class TestAstEquivalenceAndConftestEdgeCases:
    """Regression tests for AST equivalence, docstring sensitivity, and conftest edge cases."""

    def test_local_mode_pins_head_sha_once_across_git_diff_and_git_show(
        self,
        monkeypatch: pytest.MonkeyPatch,
        git_repo: Path,
    ) -> None:
        """Local mode resolves HEAD SHA once and uses it instead of HEAD across git diff and git show."""
        analyzer, _ = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source="def helper() -> int:\n    return 1\n",
            new_utils_source="def helper() -> int:\n    return 2\n",
            test_source=(
                "import pytest\n"
                "from utils import helper\n\n"
                "@pytest.mark.smoke\n"
                "def test_helper():\n"
                "    assert helper() == 1\n"
            ),
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
        )
        _, head_stdout, _ = run_command(
            command=["git", "rev-parse", "HEAD"],
            cwd=git_repo,
            check=True,
            verify_stderr=False,
        )
        expected_sha = head_stdout.strip()
        _, merge_base_stdout, _ = run_command(
            command=["git", "merge-base", "main", expected_sha],
            cwd=git_repo,
            check=True,
            verify_stderr=False,
        )
        expected_merge_base = merge_base_stdout.strip()
        monkeypatch.chdir(git_repo)
        args = argparse.Namespace(markers="smoke", base="main", files=None)

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.MarkerTestAnalyzer",
                return_value=analyzer,
            ),
            patch.object(target=analyzer, attribute="discover_marked_tests"),
            patch.object(target=analyzer, attribute="analyze_dependencies"),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._resolve_local_head_sha",
                wraps=_resolve_local_head_sha,
            ) as mock_resolve_head,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
                wraps=run_command,
            ) as mock_run_command,
        ):
            result, exit_code = run_local_mode(args=args)

        assert exit_code == 0, f"run_local_mode must exit 0, got {exit_code}"
        assert result is not None and result.should_run_tests is True, (
            f"modified helper must trigger dependent test in local mode, got {result}"
        )
        assert mock_resolve_head.call_count == 1, (
            f"_resolve_local_head_sha must be called once in local mode, got {mock_resolve_head.call_count}"
        )

        diff_commands = [
            call.kwargs["command"]
            for call in mock_run_command.call_args_list
            if call.kwargs.get("command", [])[:2] == ["git", "diff"]
        ]
        assert len(diff_commands) >= 2, f"expected git diff calls for changed files and file diff, got {diff_commands}"
        expected_range = f"{expected_merge_base}...{expected_sha}"
        for command in diff_commands:
            assert expected_range in command, f"git diff must use pinned range {expected_range}, got {command}"
            assert "main...HEAD" not in command, f"git diff must not pass literal main...HEAD, got {command}"
            assert all("HEAD" not in argument for argument in command), (
                f"git diff must not pass literal HEAD when pinned SHA is available, got {command}"
            )

        show_commands = [
            call.kwargs["command"]
            for call in mock_run_command.call_args_list
            if call.kwargs.get("command", [])[:2] == ["git", "show"]
        ]
        assert show_commands, f"expected at least one git show invocation, got {mock_run_command.call_args_list}"
        for command in show_commands:
            assert command[2].startswith(f"{expected_sha}:"), (
                f"git show must read pinned SHA {expected_sha}, got {command}"
            )
            assert not command[2].startswith("HEAD:"), (
                f"git show must not pass literal HEAD when pinned SHA is available, got {command}"
            )

    def test_run_local_mode_returns_error_when_head_sha_unresolved(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """run_local_mode refuses to proceed and returns (None, 1) when HEAD SHA cannot be resolved."""
        monkeypatch.chdir(tmp_path)
        args = argparse.Namespace(markers="smoke", base="main", files=None)

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._resolve_local_head_sha",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.MarkerTestAnalyzer",
                side_effect=AssertionError("MarkerTestAnalyzer must not be instantiated when HEAD is unresolved"),
            ),
        ):
            result, exit_code = run_local_mode(args=args)

        assert (result, exit_code) == (None, 1), (
            f"run_local_mode must return (None, 1) when HEAD SHA is unresolved, got {(result, exit_code)}"
        )

    @pytest.mark.parametrize(
        argnames=("new_utils_source", "expected_should_run"),
        argvalues=[
            pytest.param(
                'def helper():\n    """New."""\n    return 1\n\nDOCS = helper.__doc__\n',
                True,
                id="function-docstring-change-triggers-docs-importer",
            ),
            pytest.param(
                'def helper():\n    """Old."""\n    # comment only\n    return 1\n\nDOCS = helper.__doc__\n',
                False,
                id="comment-only-edit-skips-docs-importer",
            ),
        ],
    )
    def test_runtime_function_docstring_read_in_same_module(
        self,
        git_repo: Path,
        new_utils_source: str,
        expected_should_run: bool,
    ) -> None:
        """Changing helper.__doc__ triggers tests importing DOCS; comment-only edits skip."""
        old_utils_source = 'def helper():\n    """Old."""\n    return 1\n\nDOCS = helper.__doc__\n'
        test_source = (
            "import pytest\n"
            "from utils import DOCS\n\n"
            "@pytest.mark.smoke\n"
            "def test_helper():\n"
            '    assert DOCS == "Old."\n'
        )
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"DOCS"},
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is expected_should_run, (
            f"expected should_run_tests={expected_should_run} for DOCS-only importer, got {result.should_run_tests}"
        )

    @pytest.mark.parametrize(
        argnames="added_default",
        argvalues=[
            pytest.param("trigger[0]", id="subscript-default"),
            pytest.param("obj.attr", id="attribute-default"),
            pytest.param("a | b", id="bitor-default"),
            pytest.param("{trigger}", id="set-non-constant-default"),
            pytest.param("{trigger: 1}", id="dict-non-constant-key-default"),
        ],
    )
    def test_inserting_impure_default_function_before_helper_keeps_helper_modified(
        self,
        git_repo: Path,
        added_default: str,
    ) -> None:
        """Inserting a function with an impure default keeps a subsequent helper modified."""
        base_source = textwrap.dedent("""\
            settings = [1, 2]
            trigger = [10]
            obj = object()
            a = 1
            b = 2


            def helper(value=tuple(settings)):
                \"\"\"Old.\"\"\"
                return value
        """)
        head_source = textwrap.dedent(f"""\
            settings = [1, 2]
            trigger = [10]
            obj = object()
            a = 1
            b = 2


            def added(value={added_default}):
                return value


            def helper(value=tuple(settings)):
                \"\"\"New.\"\"\"
                return value
        """)
        commit_repo_files(repo_path=git_repo, files={"utils.py": base_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"utils.py": head_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths["utils.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, (
            f"classification must not be None when inserting added(value={added_default}) before helper"
        )
        assert "helper" in classification.modified_symbols, (
            f"helper must remain in modified_symbols when added(value={added_default}) precedes it, "
            f"got {classification.modified_symbols}"
        )

    def test_removed_conftest_with_pytest_plugins_flags_in_scope_and_skips_sibling(self, git_repo: Path) -> None:
        """Removed conftest.py not in marked_test.dependencies flags in-scope tests and skips siblings."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/pkg_a/conftest.py": 'pytest_plugins = ["some_plugin"]\n',
                "tests/pkg_a/test_in_scope.py": (
                    "import pytest\n\n@pytest.mark.smoke\ndef test_in_scope():\n    assert True\n"
                ),
                "tests/pkg_b/test_sibling.py": (
                    "import pytest\n\n@pytest.mark.smoke\ndef test_sibling():\n    assert True\n"
                ),
            },
            message="base",
        )
        removed_conftest = remove_repo_file_on_branch(
            repo_path=git_repo,
            relative_path="tests/pkg_a/conftest.py",
        )
        assert not removed_conftest.exists(), f"removed conftest must not exist on disk: {removed_conftest}"

        in_scope_test = base_paths["tests/pkg_a/test_in_scope.py"].resolve()
        sibling_test = base_paths["tests/pkg_b/test_sibling.py"].resolve()

        in_scope_analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        in_scope_analyzer.marked_tests = {
            "tests/pkg_a/test_in_scope.py::test_in_scope": MarkedTest(
                file_path=in_scope_test,
                test_name="test_in_scope",
                node_id="tests/pkg_a/test_in_scope.py::test_in_scope",
                dependencies=set(),
                fixtures=set(),
            )
        }
        in_scope_result = in_scope_analyzer.analyze_impact(changed_files=[removed_conftest])

        sibling_analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        sibling_analyzer.marked_tests = {
            "tests/pkg_b/test_sibling.py::test_sibling": MarkedTest(
                file_path=sibling_test,
                test_name="test_sibling",
                node_id="tests/pkg_b/test_sibling.py::test_sibling",
                dependencies=set(),
                fixtures=set(),
            )
        }
        sibling_result = sibling_analyzer.analyze_impact(changed_files=[removed_conftest])

        assert in_scope_result.should_run_tests is True, (
            "removed conftest.py declaring pytest_plugins must trigger tests in its former directory scope"
        )
        assert sibling_result.should_run_tests is False, (
            "removed conftest.py must not trigger tests in a sibling directory outside its former scope"
        )

    @pytest.mark.parametrize(
        argnames="working_subdir",
        argvalues=[
            pytest.param(None, id="from-repo-root"),
            pytest.param("tests", id="from-tests-subdir"),
        ],
    )
    def test_renamed_conftest_in_pr_flags_previous_and_destination_scopes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        working_subdir: str | None,
    ) -> None:
        """Renamed conftest.py in PR files flags tests in both previous and destination directories."""
        prev_test = tmp_path / "tests" / "prev" / "test_prev.py"
        dest_test = tmp_path / "tests" / "dest" / "test_dest.py"
        other_test = tmp_path / "tests" / "other" / "test_other.py"
        dest_conftest = tmp_path / "tests" / "dest" / "conftest.py"
        for file_path, content in (
            (prev_test, "def test_prev():\n    assert True\n"),
            (dest_test, "def test_dest():\n    assert True\n"),
            (other_test, "def test_other():\n    assert True\n"),
            (dest_conftest, "import pytest\n\n@pytest.fixture()\ndef moved_fix():\n    return 1\n"),
        ):
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(data=content, encoding="utf-8")

        if working_subdir is not None:
            monkeypatch.chdir(tmp_path / working_subdir)

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
        )
        prev_node_id = "tests/prev/test_prev.py::test_prev"
        dest_node_id = "tests/dest/test_dest.py::test_dest"
        other_node_id = "tests/other/test_other.py::test_other"
        analyzer.marked_tests = {
            prev_node_id: MarkedTest(
                file_path=prev_test.resolve(),
                test_name="test_prev",
                node_id=prev_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
            dest_node_id: MarkedTest(
                file_path=dest_test.resolve(),
                test_name="test_dest",
                node_id=dest_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
            other_node_id: MarkedTest(
                file_path=other_test.resolve(),
                test_name="test_other",
                node_id=other_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
        }
        pr_response = build_pr_files_response(
            files_payload=[
                {
                    "filename": "tests/dest/conftest.py",
                    "previous_filename": "tests/prev/conftest.py",
                    "status": "renamed",
                    "patch": "",
                    "contents_url": (
                        "https://api.github.com/repos/owner/repo/contents/tests/dest/conftest.py?ref=headsha"
                    ),
                }
            ]
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                return_value=("headsha", "basesha"),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                return_value=pr_response,
            ),
        ):
            result = analyzer.analyze_impact(changed_files=[dest_conftest])

        affected_node_ids = {entry["node_id"] for entry in result.affected_tests}
        assert result.should_run_tests is True, "renamed conftest.py must trigger affected tests"
        assert prev_node_id in affected_node_ids, (
            f"test in previous conftest directory must be flagged, got {affected_node_ids}"
        )
        assert dest_node_id in affected_node_ids, (
            f"test in destination conftest directory must be flagged, got {affected_node_ids}"
        )
        assert other_node_id not in affected_node_ids, (
            f"test outside both previous and destination directories must not be flagged, got {affected_node_ids}"
        )

    @pytest.mark.parametrize(
        argnames="new_source",
        argvalues=[
            pytest.param(None, id="unreadable-none-source"),
            pytest.param("def broken(:\n    pass\n", id="syntax-invalid-source"),
        ],
    )
    def test_added_conftest_unreadable_or_syntax_invalid_returns_none_tuple(
        self,
        tmp_path: Path,
        new_source: str | None,
    ) -> None:
        """Added conftest.py with None or syntax-invalid source returns (None, None)."""
        conftest = tmp_path / "conftest.py"

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
            return_value=new_source,
        ):
            modified_items = _extract_modified_items_from_conftest(
                changed_file=conftest,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
                file_status="added",
            )

        assert modified_items == (None, None), (
            f"added conftest with new_source={new_source!r} must return (None, None), got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("new_source", "expected_items"),
        argvalues=[
            pytest.param("def pytest_configure(config):\n    pass\n", (None, None), id="pytest-hook-added"),
            pytest.param(
                "import pytest\n\n@pytest.fixture()\ndef unused_fixture():\n    return 1\n",
                (set(), set()),
                id="unused-fixture-added",
            ),
        ],
    )
    def test_added_conftest_pytest_hook_vs_unused_fixture(
        self,
        tmp_path: Path,
        new_source: str,
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Added conftest.py with pytest_configure returns (None, None); unused fixture returns empty sets."""
        conftest = tmp_path / "conftest.py"

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
            return_value=new_source,
        ):
            modified_items = _extract_modified_items_from_conftest(
                changed_file=conftest,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
                file_status="added",
            )

        assert modified_items == expected_items, f"added conftest expected {expected_items}, got {modified_items}"

    @pytest.mark.parametrize(
        argnames=("edited_body_replacement", "expected_items"),
        argvalues=[
            pytest.param(("return 1", "return 2"), (None, None), id="transitive-autouse-leaf-modified"),
            pytest.param(("return 10", "return 20"), ({"unrelated"}, set()), id="unrelated-fixture-modified"),
        ],
    )
    def test_transitive_autouse_dependency_chain(
        self,
        git_repo: Path,
        edited_body_replacement: tuple[str, str],
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Transitive autouse chain returns (None, None); unrelated fixture outside chain returns itself."""
        old_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture(autouse=True)
            def setup(middle):
                return middle


            @pytest.fixture()
            def middle(leaf):
                return leaf


            @pytest.fixture()
            def leaf():
                return 1


            @pytest.fixture()
            def unrelated():
                return 10
        """)
        old_snippet, new_snippet = edited_body_replacement
        new_source = old_source.replace(old_snippet, new_snippet, 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == expected_items, (
            f"expected {expected_items} for replacement {edited_body_replacement}, got {modified_items}"
        )

    def test_pr_changed_file_list_mismatch_adds_new_file_and_forces_file_level(self, tmp_path: Path) -> None:
        """Newly pushed file in pr_file_statuses forces file-level tracking for conftest hooks."""
        unrelated_file = tmp_path / "unrelated.py"
        utils_file = tmp_path / "utils.py"
        conftest_file = tmp_path / "tests" / "conftest.py"
        test_file = tmp_path / "tests" / "test_sample.py"
        for file_path, content in (
            (unrelated_file, "VALUE = 1\n"),
            (utils_file, "def configure():\n    return 1\n"),
            (conftest_file, "from utils import configure\n\ndef pytest_configure(config):\n    configure()\n"),
            (test_file, "def test_sample():\n    assert True\n"),
        ):
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(data=content, encoding="utf-8")

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
        )
        node_id = "tests/test_sample.py::test_sample"
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_file.resolve(),
                test_name="test_sample",
                node_id=node_id,
                dependencies={conftest_file.resolve(), utils_file.resolve()},
                fixtures=set(),
                symbol_imports={},
            )
        }
        analyzer.conftest_symbol_imports = {conftest_file.resolve(): {utils_file.resolve(): {"configure"}}}

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                return_value=("headsha", "basesha"),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._prefetch_pr_diffs",
                return_value=(
                    {
                        "unrelated.py": "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n",
                        "utils.py": "@@ -1 +1 @@\n-# old\n+# new\n",
                    },
                    {"unrelated.py": "modified", "utils.py": "modified"},
                ),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._extract_modified_symbols",
                side_effect=AssertionError("_extract_modified_symbols must not run when PR file list mismatches"),
            ),
        ):
            result = analyzer.analyze_impact(changed_files=[unrelated_file])

        assert result.should_run_tests is True, (
            "PR file-list mismatch must add the newly pushed file and force file-level tracking for dependent tests"
        )
        affected_node_ids = {entry["node_id"] for entry in result.affected_tests}
        assert node_id in affected_node_ids, (
            f"test depending on utils.py via conftest pytest_configure must be flagged, got {affected_node_ids}"
        )

    def test_force_file_level_flags_conftest_named_import_used_in_pytest_configure(self, tmp_path: Path) -> None:
        """force_file_level=True flags tests when conftest calls named import in pytest_configure."""
        utils_file = tmp_path / "utils.py"
        conftest_file = tmp_path / "tests" / "conftest.py"
        test_file = tmp_path / "tests" / "test_sample.py"
        for file_path, content in (
            (utils_file, "def configure():\n    return 1\n"),
            (conftest_file, "from utils import configure\n\ndef pytest_configure(config):\n    configure()\n"),
            (test_file, "def test_sample():\n    assert True\n"),
        ):
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(data=content, encoding="utf-8")

        node_id = "tests/test_sample.py::test_sample"
        marked_test = MarkedTest(
            file_path=test_file.resolve(),
            test_name="test_sample",
            node_id=node_id,
            dependencies={conftest_file.resolve(), utils_file.resolve()},
            fixtures=set(),
            symbol_imports={},
        )

        impact = _check_test_impact(
            node_id=node_id,
            marked_test=marked_test,
            changed_set={utils_file.resolve()},
            modified_symbols_cache={utils_file.resolve(): None},
            conftest_modified_items_cache={},
            conftest_symbol_imports={conftest_file.resolve(): {utils_file.resolve(): {"configure"}}},
            conftest_opaque_deps={},
            fixtures_dict={},
            base_branch="main",
            repo_root=tmp_path.resolve(),
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
            force_file_level=True,
        )

        assert impact is not None, (
            "force_file_level=True must flag tests whose conftest calls a named import in pytest_configure"
        )
        assert impact["node_id"] == node_id, f"expected node_id {node_id}, got {impact['node_id']}"

    def test_committed_external_symlink_formats_lexically_in_changed_files(
        self,
        tmp_path_factory: pytest.TempPathFactory,
        git_repo: Path,
    ) -> None:
        """Committed symlink pointing outside repo_root formats lexically without ValueError."""
        external_dir = tmp_path_factory.mktemp("external_symlink_target")
        external_file = external_dir / "outside.py"
        external_file.write_text(data="VALUE = 1\n", encoding="utf-8")

        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={"tests/test_sample.py": "def test_sample():\n    assert True\n"},
            message="base",
        )
        run_command(command=["git", "checkout", "-qb", "feature"], cwd=git_repo, check=True, verify_stderr=False)
        symlink_path = git_repo / "ext_link.py"
        symlink_path.symlink_to(target=external_file)
        run_command(command=["git", "add", "ext_link.py"], cwd=git_repo, check=True, verify_stderr=False)
        run_command(
            command=["git", "commit", "-qm", "add external symlink"], cwd=git_repo, check=True, verify_stderr=False
        )

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        node_id = "tests/test_sample.py::test_sample"
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_sample.py"].resolve(),
                test_name="test_sample",
                node_id=node_id,
                dependencies=set(),
                fixtures=set(),
            )
        }

        result = analyzer.analyze_impact(changed_files=[symlink_path])

        assert result.changed_files == ["ext_link.py"], (
            f"external symlink must format lexically as ['ext_link.py'], got {result.changed_files}"
        )

    def test_run_github_mode_checkout_uses_run_command_timeout_60_and_continues_on_nonzero(
        self,
        tmp_path: Path,
    ) -> None:
        """--checkout fetches base branch via run_command(timeout=60) and survives failure."""
        expected_result = MagicMock()
        mock_analyzer = MagicMock()
        mock_analyzer.marked_tests = {"tests/test_sample.py::test_sample": MagicMock()}
        mock_analyzer.analyze_impact.return_value = expected_result

        args = argparse.Namespace(
            repo="org/repo",
            pr=42,
            github_token="fake-token",
            checkout=True,
            workdir=tmp_path,
            work_dir=None,
            markers="smoke",
        )

        with (
            patch(target="scripts.tests_analyzer.pytest_marker_analyzer.cleanup_temp_dir"),
            patch(target="scripts.tests_analyzer.pytest_marker_analyzer.checkout_pr"),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.get_pr_changed_files",
                return_value=["some_file.py"],
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.get_pr_info",
                return_value={"base_ref": "main", "head_ref": "feature-branch"},
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
                return_value=(False, "", "fatal: couldn't find remote ref main"),
            ) as mock_run_command,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.MarkerTestAnalyzer",
                return_value=mock_analyzer,
            ),
        ):
            result, exit_code = run_github_mode(args=args)

        assert exit_code == 0, f"run_github_mode must continue cleanly after fetch failure, got exit code {exit_code}"
        assert result is expected_result, f"run_github_mode must return analyzer result, got {result}"
        assert mock_run_command.call_count == 1, (
            f"run_command must be called once for base branch fetch, got {mock_run_command.call_count}"
        )
        fetch_kwargs = mock_run_command.call_args.kwargs
        assert fetch_kwargs["command"] == ["git", "-C", str(tmp_path.resolve()), "fetch", "origin", "main:main"], (
            f"unexpected git fetch command: {fetch_kwargs['command']}"
        )
        assert fetch_kwargs["timeout"] == 60, (
            f"base branch fetch must pass timeout=60 to run_command, got {fetch_kwargs.get('timeout')}"
        )
        assert fetch_kwargs["check"] is False, (
            f"base branch fetch must pass check=False so non-zero exit does not abort, got {fetch_kwargs.get('check')}"
        )
        assert mock_analyzer.analyze_impact.call_count == 1, (
            f"analyze_impact must still run after fetch failure, got {mock_analyzer.analyze_impact.call_count}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source"),
        argvalues=[
            pytest.param(
                "import pytest\n\n@pytest.fixture()\ndef keep_fixture():\n    return 1\n",
                (
                    "import pytest\n\n"
                    "@pytest.fixture()\n"
                    "def keep_fixture():\n"
                    "    return 1\n\n"
                    "def pytest_configure(config):\n"
                    "    pass\n"
                ),
                id="added-pytest-configure",
            ),
            pytest.param(
                "def pytest_configure(config):\n    return 1\n",
                "def pytest_configure(config):\n    return 2\n",
                id="edited-pytest-configure",
            ),
        ],
    )
    def test_local_mode_adding_or_editing_pytest_configure_returns_none_tuple(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
    ) -> None:
        """Local mode (file_status=None) adding or editing pytest_configure in conftest.py returns (None, None)."""
        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"adding or editing pytest_configure in local mode must return (None, None), got {modified_items}"
        )

    def test_transitive_autouse_dependency_through_top_level_constant_returns_none_tuple(
        self,
        git_repo: Path,
    ) -> None:
        """Transitive autouse fixture dependency through a top-level constant returns (None, None)."""
        old_source = textwrap.dedent("""\
            import pytest


            def leaf_fn():
                return 1


            CONFIG = [leaf_fn]


            @pytest.fixture(autouse=True)
            def setup():
                return CONFIG
        """)
        new_source = old_source.replace("return 1", "return 2")

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"modifying leaf_fn referenced via top-level constant CONFIG from autouse fixture "
            f"must return (None, None), got {modified_items}"
        )

    def test_adding_docstringless_helper_with_runtime_doc_read_keeps_docstring_flag_false(
        self,
        git_repo: Path,
    ) -> None:
        """Adding a docstring-less helper when a module reads __doc__ leaves has_runtime_docstring_change False."""
        base_source = 'def helper():\n    """Keep."""\n    return 1\n\nDOCS = helper.__doc__\n'
        head_source = (
            'def helper():\n    """Keep."""\n    return 1\n\nDOCS = helper.__doc__\n\n'
            "def extra_helper():\n    return 2\n"
        )
        commit_repo_files(repo_path=git_repo, files={"utils.py": base_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"utils.py": head_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths["utils.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, "adding a docstring-less helper must produce a SymbolClassification"
        assert classification.has_runtime_docstring_change is False, (
            "adding a docstring-less helper when __doc__ is read at runtime must not set "
            f"has_runtime_docstring_change=True, got {classification}"
        )
        assert classification.new_symbols == {"extra_helper"}, (
            f"expected extra_helper to be classified as a new symbol, got {classification.new_symbols}"
        )

    def test_path_traversal_rejected_by_read_new_source_and_format_relative_path(
        self,
        tmp_path: Path,
    ) -> None:
        """Path traversal outside repo_root is rejected by _read_new_file_source and not formatted relatively."""
        traversal_path = tmp_path / ".." / ".." / "etc" / "passwd"

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
            side_effect=AssertionError("git show must not run for paths escaping repo_root"),
        ):
            source = _read_new_file_source(
                file_path=traversal_path,
                repo_root=tmp_path,
                github_pr_info=None,
                pr_head_ref=None,
            )

        formatted = _format_repo_relative_path(file_path=traversal_path, repo_root=tmp_path)

        assert source is None, f"path traversal {traversal_path} must be rejected with None, got {source!r}"
        assert formatted != "../../etc/passwd", (
            f"path traversal must not produce '../../etc/passwd' from _format_repo_relative_path, got {formatted!r}"
        )
        assert formatted == traversal_path.as_posix(), (
            f"path traversal must fall back to full path {traversal_path.as_posix()!r}, got {formatted!r}"
        )

    @pytest.mark.parametrize(
        argnames=("new_utils_source", "expected_docstring_change"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    def helper():
                        return 1


                    def helper():
                        \"\"\"D\"\"\"
                        return 1


                    DOCS = helper.__doc__
                """),
                True,
                id="move-docstring-to-second-repeated-def",
            ),
            pytest.param(
                textwrap.dedent("""\
                    def helper():
                        \"\"\"D\"\"\"
                        return 1


                    def helper():
                        return 1


                    DOCS = helper.__doc__


                    def brand_new():
                        return 2
                """),
                False,
                id="add-distinct-docstringless-def",
            ),
        ],
    )
    def test_repeated_definition_docstring_ownership(
        self,
        git_repo: Path,
        new_utils_source: str,
        expected_docstring_change: bool,
    ) -> None:
        """Moving a docstring across repeated defs triggers DOCS-only importers; adding brand_new does not."""
        old_utils_source = textwrap.dedent("""\
            def helper():
                \"\"\"D\"\"\"
                return 1


            def helper():
                return 1


            DOCS = helper.__doc__
        """)
        test_source = (
            'import pytest\nfrom utils import DOCS\n\n@pytest.mark.smoke\ndef test_helper():\n    assert DOCS == "D"\n'
        )
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"DOCS"},
        )

        classification = _extract_modified_symbols(
            file_path=utils_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert classification is not None, "repeated-definition module edit must produce a SymbolClassification"
        assert classification.has_runtime_docstring_change is expected_docstring_change, (
            f"expected has_runtime_docstring_change={expected_docstring_change}, got {classification}"
        )
        assert result.should_run_tests is expected_docstring_change, (
            f"expected should_run_tests={expected_docstring_change} for DOCS-only importer, "
            f"got {result.should_run_tests}"
        )

    @pytest.mark.parametrize(
        argnames=("changed_constant", "expect_helper_modified"),
        argvalues=[
            pytest.param("VALUE", True, id="changed-binding-feeding-default"),
            pytest.param("OTHER", False, id="unrelated-binding-changed"),
        ],
    )
    def test_changed_earlier_binding_feeding_default_keeps_helper_modified(
        self,
        git_repo: Path,
        changed_constant: str,
        expect_helper_modified: bool,
    ) -> None:
        """Editing an earlier binding used in a default keeps helper modified; unrelated edits drop helper."""
        base_source = textwrap.dedent("""\
            VALUE = 1
            OTHER = 1


            def helper(value=VALUE):
                \"\"\"Old.\"\"\"
                return value
        """)
        head_source = base_source.replace(f"{changed_constant} = 1", f"{changed_constant} = 2", 1).replace(
            '"""Old."""',
            '"""New."""',
            1,
        )
        commit_repo_files(repo_path=git_repo, files={"utils.py": base_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"utils.py": head_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths["utils.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, (
            f"editing {changed_constant} alongside helper docstring must produce a SymbolClassification"
        )
        assert ("helper" in classification.modified_symbols) is expect_helper_modified, (
            f"expected helper modified={expect_helper_modified} when changing {changed_constant}, "
            f"got {classification.modified_symbols}"
        )

    @pytest.mark.parametrize(
        argnames=("file_status", "added_fixture_name", "expected_items"),
        argvalues=[
            pytest.param("added", "settings", ({"settings"}, set()), id="added-child-conftest-overrides-parent"),
            pytest.param(None, "settings", ({"settings"}, set()), id="modified-child-conftest-overrides-parent"),
            pytest.param("added", "unused_local", (set(), set()), id="added-child-conftest-non-overriding"),
            pytest.param(None, "unused_local", (set(), set()), id="modified-child-conftest-non-overriding"),
        ],
    )
    def test_child_conftest_fixture_override_vs_unused_addition(
        self,
        git_repo: Path,
        file_status: str | None,
        added_fixture_name: str,
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Child conftest overriding a parent fixture reports it; non-overriding additions return empty sets."""
        base_files: dict[str, str] = {
            "tests/conftest.py": "import pytest\n\n@pytest.fixture()\ndef settings():\n    return 'parent'\n",
        }
        existing_child_prefix = ""
        if file_status is None:
            existing_child_prefix = "import pytest\n\n@pytest.fixture()\ndef existing():\n    return 1\n\n"
            base_files["tests/sub/conftest.py"] = existing_child_prefix

        commit_repo_files(repo_path=git_repo, files=base_files, message="base")
        child_source = (
            f"{existing_child_prefix or 'import pytest\n\n'}"
            f"@pytest.fixture()\ndef {added_fixture_name}():\n    return 'child'\n"
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/sub/conftest.py": child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/sub/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=file_status,
        )

        assert modified_items == expected_items, (
            f"child conftest (file_status={file_status!r}, fixture={added_fixture_name!r}) "
            f"expected {expected_items}, got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("replacement", "expected_items"),
        argvalues=[
            pytest.param(("return 1", "return 2"), (None, None), id="hook-helper-modified"),
            pytest.param(("return 10", "return 20"), (set(), {"unused_helper"}), id="unused-helper-modified"),
        ],
    )
    def test_pytest_hook_helper_reachability_in_conftest(
        self,
        git_repo: Path,
        replacement: tuple[str, str],
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Editing a helper called by pytest_configure returns (None, None); unused helpers stay narrow."""
        old_source = textwrap.dedent("""\
            def verbosity():
                return 1


            def unused_helper():
                return 10


            def pytest_configure(config):
                config.option.verbose = verbosity()
        """)
        old_snippet, new_snippet = replacement
        new_source = old_source.replace(old_snippet, new_snippet, 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == expected_items, (
            f"expected {expected_items} for replacement {replacement}, got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "replacement", "expected_items"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def leaf():
                        return 1


                    @pytest.fixture()
                    def other():
                        return 10


                    @pytest.fixture(autouse=True)
                    def setup(request):
                        return request.getfixturevalue("leaf")
                """),
                ("return 1", "return 2"),
                (None, None),
                id="literal-getfixturevalue-leaf-changed",
            ),
            pytest.param(
                textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def leaf():
                        return 1


                    @pytest.fixture()
                    def other():
                        return 10


                    @pytest.fixture(autouse=True)
                    def setup(request):
                        return request.getfixturevalue("leaf")
                """),
                ("return 10", "return 20"),
                ({"other"}, set()),
                id="literal-getfixturevalue-unrelated-changed",
            ),
            pytest.param(
                textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def other():
                        return 10


                    @pytest.fixture(autouse=True)
                    def setup(request):
                        name_var = "leaf"
                        return request.getfixturevalue(name_var)
                """),
                ("return 10", "return 20"),
                (None, None),
                id="dynamic-getfixturevalue-fails-closed",
            ),
        ],
    )
    def test_autouse_getfixturevalue_literal_and_dynamic(
        self,
        git_repo: Path,
        old_source: str,
        replacement: tuple[str, str],
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Autouse request.getfixturevalue tracks literal targets and fails closed on dynamic names."""
        old_snippet, new_snippet = replacement
        new_source = old_source.replace(old_snippet, new_snippet, 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == expected_items, (
            f"expected {expected_items} for getfixturevalue edit {replacement}, got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "expected_items"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    import pytest


                    @pytest.fixture(name="leaf")
                    def provide_leaf():
                        return 1


                    @pytest.fixture(autouse=True)
                    def setup(leaf):
                        return leaf
                """),
                (None, None),
                id="aliased-fixture-requested-by-autouse",
            ),
            pytest.param(
                textwrap.dedent("""\
                    import pytest


                    @pytest.fixture(name="leaf")
                    def provide_leaf():
                        return 1
                """),
                ({"leaf"}, {"provide_leaf"}),
                id="aliased-non-autouse-fixture",
            ),
        ],
    )
    def test_fixture_explicit_name_alias_autouse_and_ordinary(
        self,
        git_repo: Path,
        old_source: str,
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """@pytest.fixture(name='leaf') propagates to autouse dependents and reports 'leaf' in modified_fixtures."""
        new_source = old_source.replace("return 1", "return 2", 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == expected_items, (
            f"expected {expected_items} for @pytest.fixture(name='leaf') edit, got {modified_items}"
        )

    def test_modified_from_import_helper_under_opaque_parent_conftest(self, git_repo: Path) -> None:
        """Modified from-import helper called by a fixture under an opaque parent stays in modified_functions."""
        parent_source = 'pytest_plugins = ["p"]\n'
        old_child_source = textwrap.dedent("""\
            import pytest
            from foo import helper_fn


            @pytest.fixture()
            def sample_fixture():
                return helper_fn()
        """)
        new_child_source = textwrap.dedent("""\
            import pytest
            from bar import helper_fn


            @pytest.fixture()
            def sample_fixture():
                return helper_fn()
        """)
        commit_repo_files(
            repo_path=git_repo,
            files={"tests/conftest.py": parent_source, "tests/sub/conftest.py": old_child_source},
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/sub/conftest.py": new_child_source},
            message="head",
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/sub/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_functions is not None, (
            f"modified from-import helper under opaque parent must return concrete function set, "
            f"got ({modified_fixtures}, {modified_functions})"
        )
        assert "helper_fn" in modified_functions, (
            f"expected 'helper_fn' in modified_functions under opaque parent, got {modified_functions}"
        )

    @pytest.mark.parametrize(
        argnames="file_status",
        argvalues=[
            pytest.param("added", id="added-child-conftest"),
            pytest.param(None, id="modified-child-conftest"),
        ],
    )
    def test_ancestor_autouse_fixture_depending_on_overridden_child_fixture(
        self,
        git_repo: Path,
        file_status: str | None,
    ) -> None:
        """Overriding a parent fixture requested by an ancestor autouse fixture returns (None, None)."""
        parent_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def settings():
                return 1


            @pytest.fixture(autouse=True)
            def setup(settings):
                return settings
        """)
        base_files: dict[str, str] = {"tests/conftest.py": parent_source}
        existing_child_prefix = ""
        if file_status is None:
            existing_child_prefix = "import pytest\n\n@pytest.fixture()\ndef existing():\n    return 0\n\n"
            base_files["tests/sub/conftest.py"] = existing_child_prefix

        commit_repo_files(repo_path=git_repo, files=base_files, message="base")
        child_source = (
            f"{existing_child_prefix or 'import pytest\n\n'}@pytest.fixture()\ndef settings():\n    return 2\n"
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/sub/conftest.py": child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/sub/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=file_status,
        )

        assert modified_items == (None, None), (
            f"overriding parent fixture used by ancestor autouse (file_status={file_status!r}) "
            f"must return (None, None), got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames="file_status",
        argvalues=[
            pytest.param("added", id="added-child-conftest"),
            pytest.param(None, id="modified-child-conftest"),
        ],
    )
    def test_plain_name_assignment_override_in_child_conftest(
        self,
        git_repo: Path,
        file_status: str | None,
    ) -> None:
        """Child conftest plain-name assignment overriding a parent fixture reports it in modified_fixtures."""
        parent_source = "import pytest\n\n@pytest.fixture()\ndef settings():\n    return 1\n"
        base_files: dict[str, str] = {"tests/conftest.py": parent_source}
        if file_status is None:
            base_files["tests/sub/conftest.py"] = "from factory import make_fixture\n"

        commit_repo_files(repo_path=git_repo, files=base_files, message="base")
        child_source = "from factory import make_fixture\n\nsettings = make_fixture()\n"
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/sub/conftest.py": child_source},
            message="head",
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/sub/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=file_status,
        )

        assert modified_fixtures is not None, (
            f"plain-name assignment override (file_status={file_status!r}) must return concrete fixture set, "
            f"got ({modified_fixtures}, {modified_functions})"
        )
        assert "settings" in modified_fixtures, (
            f"expected 'settings' in modified_fixtures for plain-name assignment override "
            f"(file_status={file_status!r}), got {modified_fixtures}"
        )

    def test_module_level_changed_binding_taints_class_member_default(self, git_repo: Path) -> None:
        """Changing a module-level constant before a class keeps a docstring-edited member using it modified."""
        base_source = textwrap.dedent("""\
            DEFAULT = 1


            class Service:
                def method_a(self, value=DEFAULT):
                    \"\"\"Old.\"\"\"
                    return value

                def method_b(self):
                    return 1
        """)
        head_source = textwrap.dedent("""\
            DEFAULT = 2


            class Service:
                def method_a(self, value=DEFAULT):
                    \"\"\"New.\"\"\"
                    return value

                def method_b(self):
                    return 2
        """)
        commit_repo_files(repo_path=git_repo, files={"utils.py": base_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"utils.py": head_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths["utils.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, "module-level constant and class member edit must produce a classification"
        assert classification.modified_members == {"Service": {"method_a", "method_b"}}, (
            f"expected Service modified_members to include both tainted method_a and edited method_b, "
            f"got {classification.modified_members}"
        )

    @pytest.mark.parametrize(
        argnames="replacement",
        argvalues=[
            pytest.param(("return 1", "return 2"), id="modified-helper"),
            pytest.param(('"leaf"', '"other"'), id="modified-name-constant"),
        ],
    )
    def test_dynamic_named_fixture_depending_on_modified_constant_or_helper(
        self,
        git_repo: Path,
        replacement: tuple[str, str],
    ) -> None:
        """Dynamic-named fixture depending on a modified helper or constant returns (None, None)."""
        old_source = textwrap.dedent("""\
            import pytest

            FIXTURE_NAME = "leaf"


            def helper():
                return 1


            @pytest.fixture(name=FIXTURE_NAME)
            def provide_leaf():
                return helper()
        """)
        old_snippet, new_snippet = replacement
        new_source = old_source.replace(old_snippet, new_snippet, 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"dynamic-named fixture depending on modified item {replacement} must return (None, None), "
            f"got {modified_items}"
        )

    def test_checkout_mode_analyze_impact_raises_on_unresolved_local_head(self, tmp_path: Path) -> None:
        """Checkout mode fails closed with AnalyzerGitError when local HEAD cannot be resolved."""
        changed_file = tmp_path / "utils.py"
        changed_file.write_text(data="def helper() -> int:\n    return 1\n", encoding="utf-8")

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
            is_checkout=True,
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                return_value=("headsha", "basesha"),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._prefetch_pr_diffs",
                return_value=({"utils.py": "@@ -1 +1 @@\n-old\n+new\n"}, {"utils.py": "modified"}),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._resolve_local_head_sha",
                return_value=None,
            ),
            pytest.raises(expected_exception=AnalyzerGitError, match="does not match PR head SHA") as exc_info,
        ):
            analyzer.analyze_impact(changed_files=[changed_file])

        error_text = str(exc_info.value)
        assert "<unresolved>" in error_text, (
            f"unresolved checkout HEAD error must mention '<unresolved>', got {error_text!r}"
        )
        assert "headsha" in error_text, (
            f"unresolved checkout HEAD error must mention expected PR head SHA 'headsha', got {error_text!r}"
        )

    @pytest.mark.parametrize(
        argnames=("added_fixture_name", "file_status", "expected_result"),
        argvalues=[
            pytest.param("settings", None, (None, None), id="modified-overrides-chained-ancestor-fixture"),
            pytest.param("unrelated", None, (set(), set()), id="modified-unused-fixture-outside-chain"),
            pytest.param("settings", "added", (None, None), id="added-overrides-chained-ancestor-fixture"),
            pytest.param("unrelated", "added", (set(), set()), id="added-unused-fixture-outside-chain"),
        ],
    )
    def test_cross_conftest_transitive_autouse_chain(
        self,
        git_repo: Path,
        added_fixture_name: str,
        file_status: str | None,
        expected_result: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Overriding a fixture transitively used by an ancestor autouse across conftests returns (None, None)."""
        root_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture(autouse=True)
            def setup(middle):
                return middle
        """)
        intermediate_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def settings():
                return 1


            @pytest.fixture()
            def middle(settings):
                return settings
        """)
        base_files: dict[str, str] = {
            "conftest.py": root_source,
            "tests/conftest.py": intermediate_source,
        }
        if file_status == "added":
            head_child_source = textwrap.dedent(f"""\
                import pytest


                @pytest.fixture()
                def {added_fixture_name}():
                    return 2
            """)
        else:
            base_child_source = textwrap.dedent("""\
                import pytest


                @pytest.fixture()
                def existing():
                    return 0
            """)
            base_files["tests/sub/conftest.py"] = base_child_source
            head_child_source = f"{base_child_source}\n\n@pytest.fixture()\ndef {added_fixture_name}():\n    return 2\n"
        commit_repo_files(
            repo_path=git_repo,
            files=base_files,
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/sub/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/sub/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=file_status,
        )

        assert modified_items == expected_result, (
            f"adding fixture {added_fixture_name!r} with file_status={file_status!r} in child conftest "
            f"expected {expected_result}, got {modified_items}"
        )

    def test_static_in_repo_pytest_plugins_keeps_unrelated_leaf_fixture_narrow(self, git_repo: Path) -> None:
        """Static in-repo pytest_plugins resolves plugin fixtures so editing an unrelated leaf stays narrow."""
        root_source = 'pytest_plugins = ["tests.fixtures.shared"]\n'
        plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def shared_dep():
                return 1
        """)
        parent_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture(autouse=True)
            def autouse_fixtures(shared_dep):
                return shared_dep
        """)
        base_child_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def index_number():
                return 1
        """)
        head_child_source = base_child_source.replace("return 1", "return 2", 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/fixtures/shared.py": plugin_source,
                "tests/conftest.py": parent_source,
                "tests/network/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/network/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/network/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == ({"index_number"}, set()), (
            f"editing unrelated leaf fixture under static in-repo pytest_plugins expected "
            f"({{'index_number'}}, set()), got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames="override_fixture",
        argvalues=[
            pytest.param("shared_dep", id="direct-plugin-fixture"),
            pytest.param("leaf_dep", id="transitive-plugin-dep"),
        ],
    )
    def test_static_in_repo_pytest_plugins_override_fails_closed(
        self,
        git_repo: Path,
        override_fixture: str,
    ) -> None:
        """Overriding a static in-repo plugin fixture used by an ancestor autouse fixture returns (None, None)."""
        root_source = 'pytest_plugins = ["tests.fixtures.shared"]\n'
        plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def leaf_dep():
                return 1


            @pytest.fixture()
            def shared_dep(leaf_dep):
                return leaf_dep
        """)
        parent_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture(autouse=True)
            def autouse_fixtures(shared_dep):
                return shared_dep
        """)
        base_child_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def index_number():
                return 1
        """)
        head_child_source = f"{base_child_source}\n\n@pytest.fixture()\ndef {override_fixture}():\n    return 2\n"
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/fixtures/shared.py": plugin_source,
                "tests/conftest.py": parent_source,
                "tests/network/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/network/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/network/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"overriding plugin fixture {override_fixture!r} used by ancestor autouse must return "
            f"(None, None), got {modified_items}"
        )

    def test_pytest_builtin_fixtures_on_autouse_under_opaque_parent_stay_narrow(self, git_repo: Path) -> None:
        """Autouse requesting only pytest built-ins under an opaque parent keeps unrelated leaf edits narrow."""
        root_source = 'pytest_plugins = ["external_plugin"]\n'
        parent_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture(autouse=True)
            def autouse_setup(tmp_path, monkeypatch, pytestconfig):
                return tmp_path, monkeypatch, pytestconfig
        """)
        base_child_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def leaf():
                return 1
        """)
        head_child_source = base_child_source.replace("return 1", "return 2", 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/conftest.py": parent_source,
                "tests/sub/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/sub/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/sub/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == ({"leaf"}, set()), (
            f"editing unrelated leaf fixture with builtin-only autouse under opaque parent expected "
            f"({{'leaf'}}, set()), got {modified_items}"
        )

    def test_class_method_eager_default_call_chain_stays_behavioral(self, git_repo: Path) -> None:
        """Method whose eager default calls an unchanged helper reading a changed constant is not dropped."""
        old_utils_source = textwrap.dedent("""\
            VALUE = 1


            def get_value():
                return VALUE


            class Service:
                def method(self, value=get_value()):
                    \"\"\"Old method docs.\"\"\"
                    return value

                def other(self):
                    return 1
        """)
        new_utils_source = textwrap.dedent("""\
            VALUE = 2


            def get_value():
                return VALUE


            class Service:
                def method(self, value=get_value()):
                    \"\"\"New method docs.\"\"\"
                    return value

                def other(self):
                    return 2
        """)
        equal_members = _non_behavioral_class_members(
            old_module=ast.parse(source=old_utils_source),
            new_module=ast.parse(source=new_utils_source),
            strip_docstrings=True,
        )
        assert "method" not in equal_members.get("Service", set()), (
            f"Service.method has an eager default calling get_value()->VALUE and must not be dropped as "
            f"non-behavioral, got equal_members={equal_members}"
        )

        test_source = textwrap.dedent("""\
            import pytest
            from utils import Service


            @pytest.mark.smoke
            def test_helper():
                assert Service().method() == 2
        """)
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"Service"},
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is True, (
            f"marked test calling Service().method() must run when VALUE->get_value() feeds method's default, "
            f"got should_run_tests={result.should_run_tests}"
        )

    def test_pre_class_module_statement_calling_helper_feeds_class_member(self, git_repo: Path) -> None:
        """Pre-class statement calling get_value()->VALUE invalidates a downstream class member default."""
        old_utils_source = textwrap.dedent("""\
            VALUE = 1


            def get_value():
                return VALUE


            if True:
                DERIVED = get_value()


            class Service:
                def method(self, value=DERIVED):
                    \"\"\"Old method docs.\"\"\"
                    return value

                def other(self):
                    return 1
        """)
        new_utils_source = textwrap.dedent("""\
            VALUE = 2


            def get_value():
                return VALUE


            if True:
                DERIVED = get_value()


            class Service:
                def method(self, value=DERIVED):
                    \"\"\"New method docs.\"\"\"
                    return value

                def other(self):
                    return 2
        """)
        equal_members = _non_behavioral_class_members(
            old_module=ast.parse(source=old_utils_source),
            new_module=ast.parse(source=new_utils_source),
            strip_docstrings=True,
        )
        assert "method" not in equal_members.get("Service", set()), (
            f"Service.method referencing pre-class DERIVED = get_value() must not be dropped as non-behavioral, "
            f"got equal_members={equal_members}"
        )

        test_source = textwrap.dedent("""\
            import pytest
            from utils import Service


            @pytest.mark.smoke
            def test_helper():
                assert Service().method() == 2
        """)
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"Service"},
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is True, (
            f"marked test calling Service().method() must run when pre-class statement calling get_value() "
            f"feeds DERIVED, got should_run_tests={result.should_run_tests}"
        )

    @pytest.mark.parametrize(
        argnames=("new_utils_source", "test_source", "expected_should_run"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    # unrelated comment
                    def helper() -> int:
                        return 1


                    def other() -> int:
                        return 10
                """),
                textwrap.dedent("""\
                    import pytest
                    from utils import helper


                    @pytest.mark.smoke
                    def test_helper():
                        assert helper.__doc__ == "Helper docs."
                """),
                True,
                id="deleted-docstring-plus-comment-with-doc-reader",
            ),
            pytest.param(
                textwrap.dedent("""\
                    def helper() -> int:
                        return 1


                    def other() -> int:
                        return 20
                """),
                textwrap.dedent("""\
                    import pytest
                    from utils import helper


                    @pytest.mark.smoke
                    def test_helper():
                        assert helper.__doc__ == "Helper docs."
                """),
                True,
                id="deleted-docstring-plus-other-edit-with-doc-reader",
            ),
            pytest.param(
                textwrap.dedent("""\
                    # unrelated comment
                    def helper() -> int:
                        return 1


                    def other() -> int:
                        return 10
                """),
                textwrap.dedent("""\
                    import pytest
                    from utils import helper


                    @pytest.mark.smoke
                    def test_helper():
                        assert helper() == 1
                """),
                False,
                id="deleted-docstring-plus-comment-without-doc-reader",
            ),
        ],
    )
    def test_deleted_function_docstring_with_other_file_change_respects_doc_readers(
        self,
        git_repo: Path,
        new_utils_source: str,
        test_source: str,
        expected_should_run: bool,
    ) -> None:
        """Deleting helper.__doc__ alongside a comment or sibling edit triggers only when a reader inspects __doc__."""
        old_utils_source = textwrap.dedent("""\
            def helper() -> int:
                \"\"\"Helper docs.\"\"\"
                return 1


            def other() -> int:
                return 10
        """)
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"helper"},
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is expected_should_run, (
            f"deleted function docstring with non-empty changed_lines expected "
            f"should_run_tests={expected_should_run}, got {result.should_run_tests}"
        )

    def test_class_method_docstring_deletion_with_sibling_edit_flags_doc_reader(self, git_repo: Path) -> None:
        """Deleting a method docstring alongside a sibling method edit keeps Service and method flagged."""
        old_utils_source = textwrap.dedent("""\
            class Service:
                def method(self) -> int:
                    \"\"\"Method docs.\"\"\"
                    return 1

                def other(self) -> int:
                    return 10
        """)
        new_utils_source = textwrap.dedent("""\
            class Service:
                def method(self) -> int:
                    return 1

                def other(self) -> int:
                    return 20
        """)
        test_source = textwrap.dedent("""\
            import pytest
            from utils import Service


            @pytest.mark.smoke
            def test_helper():
                assert Service.method.__doc__ == "Method docs."
        """)
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"Service"},
        )

        classification = _extract_modified_symbols(
            file_path=utils_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            allow_docstring_stripping=False,
        )
        assert classification is not None, "expected SymbolClassification for class method docstring deletion"
        assert "Service" in classification.modified_symbols, (
            f"Service must remain in modified_symbols when method docstring is deleted, got {classification}"
        )
        assert "Service" not in classification.modified_members, (
            f"Service must not be narrowed to only sibling member when method docstring is deleted, "
            f"got {classification}"
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is True, (
            f"test reading Service.method.__doc__ must run when method docstring is deleted alongside sibling edit, "
            f"got should_run_tests={result.should_run_tests}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    def helper() -> int:
                        \"\"\"First helper docs.\"\"\"
                        return 1


                    def helper() -> int:
                        return 2
                """),
                textwrap.dedent("""\
                    def helper() -> int:
                        return 1


                    def helper() -> int:
                        return 2
                """),
                id="duplicated-function-docstring-deletion",
            ),
            pytest.param(
                textwrap.dedent("""\
                    FLAG = True
                    if FLAG:
                        def helper() -> int:
                            \"\"\"Conditional helper docs.\"\"\"
                            return 1
                """),
                textwrap.dedent("""\
                    FLAG = True
                    if FLAG:
                        def helper() -> int:
                            return 1
                """),
                id="conditional-function-docstring-deletion",
            ),
        ],
    )
    def test_pure_deletion_unattributed_docstring_sets_runtime_flag(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
    ) -> None:
        """Pure deletion of a docstring outside unambiguous definitions sets has_runtime_docstring_change=True."""
        commit_repo_files(repo_path=git_repo, files={"utils.py": old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"utils.py": new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths["utils.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            allow_docstring_stripping=False,
        )

        assert classification is not None, "expected SymbolClassification for pure docstring deletion"
        assert classification.has_runtime_docstring_change is True, (
            f"deleting docstring inside duplicated/conditional function with allow_docstring_stripping=False "
            f"must set has_runtime_docstring_change=True, got {classification}"
        )

    @pytest.mark.parametrize(
        argnames=("root_source", "base_child_source", "head_child_source", "expected_result"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    import LOGGER
                    import pytest


                    def _helper():
                        return "root"


                    def pytest_collection_modifyitems(config, items):
                        return LOGGER, config, items


                    @pytest.fixture(autouse=True)
                    def root_setup():
                        return _helper()
                """),
                textwrap.dedent("""\
                    LOGGER = "child_v1"


                    def _helper():
                        return "child_v1"


                    def config():
                        return "child_v1"
                """),
                textwrap.dedent("""\
                    LOGGER = "child_v2"


                    def _helper():
                        return "child_v2"


                    def config():
                        return "child_v2"
                """),
                (set(), {"LOGGER", "_helper", "config"}),
                id="child-local-functions-and-logger-do-not-collide-with-ancestor-hook-or-autouse",
            ),
            pytest.param(
                textwrap.dedent("""\
                    import pytest

                    LOGGER = "root"


                    def _helper():
                        return "root"


                    def pytest_collection_modifyitems(config, items):
                        return LOGGER, config, items


                    @pytest.fixture(autouse=True)
                    def root_setup():
                        return _helper()
                """),
                textwrap.dedent("""\
                    LOGGER = "child_v1"


                    def _helper():
                        return "child_v1"
                """),
                textwrap.dedent("""\
                    LOGGER = "child_v2"


                    def _helper():
                        return "child_v2"
                """),
                ({"LOGGER"}, {"LOGGER", "_helper"}),
                id="child-local-logger-with-root-plain-assign-stays-narrow",
            ),
        ],
    )
    def test_separated_local_vs_fixture_namespace_keeps_child_edits_narrow(
        self,
        git_repo: Path,
        root_source: str,
        base_child_source: str,
        head_child_source: str,
        expected_result: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Ancestor hook/autouse local symbol references do not falsely collide with same-named child helpers."""
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == expected_result, (
            f"editing child local symbols with same names as ancestor hook/autouse references expected "
            f"{expected_result}, got {modified_items}"
        )

    def test_child_own_autouse_calling_modified_local_helper_returns_none_tuple(self, git_repo: Path) -> None:
        """Child conftest modifying a local helper called by its own autouse fixture returns (None, None)."""
        base_child_source = textwrap.dedent("""\
            import pytest


            def _helper():
                return 1


            @pytest.fixture(autouse=True)
            def child_setup():
                return _helper()
        """)
        head_child_source = base_child_source.replace("return 1", "return 2", 1)
        commit_repo_files(
            repo_path=git_repo,
            files={"tests/conftest.py": base_child_source},
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"editing local _helper called by child conftest's own autouse fixture must return (None, None), "
            f"got {modified_items}"
        )

    def test_unresolved_import_from_fixture_in_ancestor_autouse_fails_closed(self, git_repo: Path) -> None:
        """Ancestor autouse requesting an unparsed ImportFrom fixture fails closed even when parent is non-opaque."""
        root_source = textwrap.dedent("""\
            import pytest
            from some_pkg.fixtures import middle


            @pytest.fixture(autouse=True)
            def setup(middle):
                return middle
        """)
        base_child_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def settings():
                return 1
        """)
        head_child_source = base_child_source.replace("return 1", "return 2", 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        _, has_opaque_parent, _ = _collect_ancestor_conftest_fixtures(
            conftest_path=feature_paths["tests/conftest.py"],
            repo_root=git_repo,
        )
        assert has_opaque_parent is False, (
            f"ancestor with plain ImportFrom fixture should not mark parent opaque, got {has_opaque_parent}"
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"modifying fixture under ancestor autouse requesting unresolved ImportFrom fixture must return "
            f"(None, None), got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("edited_fixture", "expected_result"),
        argvalues=[
            pytest.param("base_fix", (None, None), id="edited-fixture-requested-by-own-plugin-autouse"),
            pytest.param("unrelated_fix", ({"unrelated_fix"}, set()), id="edited-unrelated-fixture-stays-narrow"),
        ],
    )
    def test_modified_conftest_own_unchanged_pytest_plugins_resolved(
        self,
        git_repo: Path,
        edited_fixture: str,
        expected_result: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Unchanged static pytest_plugins in a modified conftest are resolved to trace autouse fixture chains."""
        plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture(autouse=True)
            def auto_use_base(base_fix):
                return base_fix
        """)
        base_conftest_source = textwrap.dedent("""\
            import pytest

            pytest_plugins = ["plugins.autouse_mod"]


            @pytest.fixture()
            def base_fix():
                return "base_v1"


            @pytest.fixture()
            def unrelated_fix():
                return "unrelated_v1"
        """)
        if edited_fixture == "base_fix":
            head_conftest_source = base_conftest_source.replace('"base_v1"', '"base_v2"', 1)
        else:
            head_conftest_source = base_conftest_source.replace('"unrelated_v1"', '"unrelated_v2"', 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "plugins/autouse_mod.py": plugin_source,
                "conftest.py": base_conftest_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"conftest.py": head_conftest_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == expected_result, (
            f"editing {edited_fixture!r} in conftest with unchanged static pytest_plugins expected "
            f"{expected_result}, got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("source", "expected_plugins", "expected_is_dynamic"),
        argvalues=[
            pytest.param('pytest_plugins = "plugins.mod_a"\n', ["plugins.mod_a"], False, id="string-constant"),
            pytest.param(
                'pytest_plugins = ["plugins.mod_a", "plugins.mod_b"]\n',
                ["plugins.mod_a", "plugins.mod_b"],
                False,
                id="list-of-strings",
            ),
            pytest.param(
                'pytest_plugins = ("plugins.mod_a", "plugins.mod_b")\n',
                ["plugins.mod_a", "plugins.mod_b"],
                False,
                id="tuple-of-strings",
            ),
            pytest.param(
                'pytest_plugins: list[str] = ["plugins.mod_a"]\n',
                ["plugins.mod_a"],
                False,
                id="annotated-assignment",
            ),
            pytest.param(
                'pytest_plugins = ["plugins.mod_a"]\npytest_plugins.append("plugins.mod_b")\n',
                [],
                True,
                id="dynamic-append-mutation",
            ),
            pytest.param(
                'PLUGIN_NAME = "plugins.mod_a"\npytest_plugins = [PLUGIN_NAME]\n',
                [],
                True,
                id="non-literal-element",
            ),
        ],
    )
    def test_extract_static_pytest_plugins(
        self,
        source: str,
        expected_plugins: list[str],
        expected_is_dynamic: bool,
    ) -> None:
        """_extract_static_pytest_plugins distinguishes static string/sequence declarations from dynamic forms."""
        plugin_modules, is_dynamic = _extract_static_pytest_plugins(tree=ast.parse(source=source))

        assert (plugin_modules, is_dynamic) == (expected_plugins, expected_is_dynamic), (
            f"for source {source!r} expected ({expected_plugins}, {expected_is_dynamic}), "
            f"got ({plugin_modules}, {is_dynamic})"
        )

    @pytest.mark.parametrize(
        argnames=("child_fixture_name", "expected_result"),
        argvalues=[
            pytest.param("leaf", ({"leaf"}, set()), id="unrelated-leaf-stays-narrow"),
            pytest.param("shared_dep", (None, None), id="override-package-plugin-autouse-dep-fails-closed"),
        ],
    )
    def test_static_pytest_plugins_package_init_resolution(
        self,
        git_repo: Path,
        child_fixture_name: str,
        expected_result: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Static pytest_plugins = ['plugins'] falls back to plugins/__init__.py when plugins.py does not exist."""
        root_source = 'pytest_plugins = ["plugins"]\n'
        package_init_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def shared_dep():
                return 1


            @pytest.fixture(autouse=True)
            def pkg_autouse(shared_dep):
                return shared_dep
        """)
        base_child_source = textwrap.dedent(f"""\
            import pytest


            @pytest.fixture()
            def {child_fixture_name}():
                return 1
        """)
        head_child_source = base_child_source.replace("return 1", "return 2", 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "plugins/__init__.py": package_init_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == expected_result, (
            f"editing {child_fixture_name!r} with package plugin plugins/__init__.py expected "
            f"{expected_result}, got {modified_items}"
        )

    def test_read_pinned_repo_file_with_status_checkout_mode_uses_git_show(self, git_repo: Path) -> None:
        """PR --checkout mode reads pinned files via local git show with zero GitHub API calls."""
        committed_source = 'pytest_plugins = ["plugins"]\n'
        written_paths = commit_repo_files(
            repo_path=git_repo,
            files={"conftest.py": committed_source},
            message="base",
        )
        head_sha = _resolve_local_head_sha(repo_root=git_repo)
        assert head_sha is not None, "expected resolved local HEAD SHA in initialized git repo"
        github_pr_info = {"repo": "org/repo", "pr_number": 42, "token": "secret-token"}

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_file_at_ref_with_status",
            side_effect=AssertionError("GitHub API must not be called in --checkout mode"),
        ) as mock_github_fetch:
            found_result = _read_pinned_repo_file_with_status(
                file_path=written_paths["conftest.py"],
                repo_root=git_repo,
                github_pr_info=github_pr_info,
                pr_head_ref=head_sha,
                is_checkout=True,
            )
            missing_result = _read_pinned_repo_file_with_status(
                file_path=git_repo / "nonexistent_conftest.py",
                repo_root=git_repo,
                github_pr_info=github_pr_info,
                pr_head_ref=head_sha,
                is_checkout=True,
            )

        assert found_result == (committed_source, False), (
            f"checkout mode git show for committed file expected ({committed_source!r}, False), got {found_result}"
        )
        assert missing_result == (None, True), (
            f"checkout mode git show for absent file at valid commit expected (None, True), got {missing_result}"
        )
        mock_github_fetch.assert_not_called()

    @pytest.mark.parametrize(
        argnames=("commit_exists", "expected_result"),
        argvalues=[
            pytest.param(False, (None, False), id="missing-commit-fails-closed"),
            pytest.param(True, (None, True), id="existing-commit-confirms-absent-path"),
        ],
    )
    def test_read_pinned_repo_file_with_status_missing_commit_guard(
        self,
        git_repo: Path,
        commit_exists: bool,
        expected_result: tuple[str | None, bool],
    ) -> None:
        """Missing-path stderr from git show returns (None, False) when _git_commit_exists is False."""
        target_file = git_repo / "conftest.py"
        pinned_ref = "deadbeef"
        missing_path_stderr = f"fatal: path 'conftest.py' does not exist in '{pinned_ref}'\n"

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
                return_value=(False, "", missing_path_stderr),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._git_commit_exists",
                return_value=commit_exists,
            ) as mock_commit_exists,
        ):
            read_result = _read_pinned_repo_file_with_status(
                file_path=target_file,
                repo_root=git_repo,
                local_head_ref=pinned_ref,
            )

        assert read_result == expected_result, (
            f"_read_pinned_repo_file_with_status with _git_commit_exists={commit_exists} expected "
            f"{expected_result}, got {read_result}"
        )
        mock_commit_exists.assert_called_once_with(repo_root=git_repo, ref=pinned_ref)

    def test_invalidated_helper_mutating_shared_container_keeps_top_level_consumer_behavioral(
        self,
        git_repo: Path,
    ) -> None:
        """Top-level consumer default reading a container mutated by an invalidated helper stays behavioral."""
        old_utils_source = textwrap.dedent("""\
            SECRET = 1
            CONFIG = []


            def setup():
                CONFIG.append(SECRET)


            setup()


            def consumer(value=tuple(CONFIG)):
                \"\"\"Old consumer docs.\"\"\"
                return value
        """)
        new_utils_source = textwrap.dedent("""\
            SECRET = 2
            CONFIG = []


            def setup():
                CONFIG.append(SECRET)


            setup()


            def consumer(value=tuple(CONFIG)):
                \"\"\"New consumer docs.\"\"\"
                return value
        """)
        test_source = textwrap.dedent("""\
            import pytest
            from utils import consumer


            @pytest.mark.smoke
            def test_consumer():
                assert consumer() == (2,)
        """)
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"consumer"},
        )

        classification = _extract_modified_symbols(
            file_path=utils_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, (
            "expected SymbolClassification for top-level invalidated helper container mutation"
        )
        assert "consumer" in classification.modified_symbols, (
            f"consumer referencing CONFIG mutated by setup()->SECRET must remain behavioral, "
            f"got modified_symbols={classification.modified_symbols}"
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is True, (
            f"marked test importing consumer must run when setup()->SECRET mutates CONFIG, "
            f"got should_run_tests={result.should_run_tests}"
        )

    def test_invalidated_helper_mutating_shared_container_keeps_class_member_behavioral(
        self,
        git_repo: Path,
    ) -> None:
        """Class member default reading a container mutated by an invalidated pre-class helper stays behavioral."""
        old_utils_source = textwrap.dedent("""\
            SECRET = 1
            CONFIG = []


            def setup():
                CONFIG.append(SECRET)


            setup()


            class Service:
                def method(self, value=tuple(CONFIG)):
                    \"\"\"Old method docs.\"\"\"
                    return value

                def other(self):
                    return 1
        """)
        new_utils_source = textwrap.dedent("""\
            SECRET = 2
            CONFIG = []


            def setup():
                CONFIG.append(SECRET)


            setup()


            class Service:
                def method(self, value=tuple(CONFIG)):
                    \"\"\"New method docs.\"\"\"
                    return value

                def other(self):
                    return 2
        """)
        equal_members = _non_behavioral_class_members(
            old_module=ast.parse(source=old_utils_source),
            new_module=ast.parse(source=new_utils_source),
            strip_docstrings=True,
        )
        assert "method" not in equal_members.get("Service", set()), (
            f"Service.method referencing CONFIG mutated by setup()->SECRET must not be dropped as non-behavioral, "
            f"got equal_members={equal_members}"
        )

        test_source = textwrap.dedent("""\
            import pytest
            from utils import Service


            @pytest.mark.smoke
            def test_service_method():
                assert Service().method() == (2,)
        """)
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"Service"},
        )

        result = analyzer.analyze_impact(changed_files=[utils_path])

        assert result.should_run_tests is True, (
            f"marked test calling Service().method() must run when setup()->SECRET mutates CONFIG, "
            f"got should_run_tests={result.should_run_tests}"
        )

    def test_overriding_builtin_fixture_requested_by_ancestor_autouse_returns_none_tuple(
        self,
        git_repo: Path,
    ) -> None:
        """Child conftest modifying a built-in pytest fixture override requested by ancestor autouse fails closed."""
        root_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture(autouse=True)
            def setup(tmp_path):
                return tmp_path
        """)
        base_child_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def tmp_path():
                return "override_v1"
        """)
        head_child_source = base_child_source.replace('"override_v1"', '"override_v2"', 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"modifying child tmp_path override requested by ancestor autouse setup must return (None, None), "
            f"got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("entry_source", "fixture_decorator"),
        argvalues=[
            pytest.param(
                "def pytest_configure(config):\n    return my_fix\n",
                "@pytest.fixture()",
                id="hook-references-plain-local-fixture",
            ),
            pytest.param(
                "def pytest_configure(config):\n    return my_fix\n",
                '@pytest.fixture(name="my_alias")',
                id="hook-references-aliased-local-fixture",
            ),
            pytest.param(
                "@pytest.fixture(autouse=True)\ndef auto_setup():\n    return my_fix\n",
                "@pytest.fixture()",
                id="autouse-references-plain-local-fixture",
            ),
            pytest.param(
                "@pytest.fixture(autouse=True)\ndef auto_setup():\n    return my_fix\n",
                '@pytest.fixture(name="my_alias")',
                id="autouse-references-aliased-local-fixture",
            ),
        ],
    )
    def test_local_symbol_reference_to_modified_local_fixture_returns_none_tuple(
        self,
        git_repo: Path,
        entry_source: str,
        fixture_decorator: str,
    ) -> None:
        """Hook or autouse referencing a modified local fixture or aliased fixture by Python name fails closed."""
        old_source = f"import pytest\n\n\n{fixture_decorator}\ndef my_fix():\n    return 1\n\n\n{entry_source}"
        new_source = old_source.replace("return 1", "return 2", 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"local symbol reference to modified fixture ({fixture_decorator}) must return (None, None), "
            f"got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("alias_statement",),
        argvalues=[
            pytest.param("alias_fix = target_fix", id="plain-assign-alias"),
            pytest.param("alias_fix: object = target_fix", id="ann-assign-alias"),
        ],
    )
    def test_plain_assign_fixture_alias_requested_by_autouse_returns_none_tuple(
        self,
        git_repo: Path,
        alias_statement: str,
    ) -> None:
        """Editing target_fix when autouse requests an Assign/AnnAssign alias_fix = target_fix fails closed."""
        old_source = textwrap.dedent(f"""\
            import pytest


            @pytest.fixture()
            def target_fix():
                return 1


            {alias_statement}


            @pytest.fixture(autouse=True)
            def auto_setup(alias_fix):
                return alias_fix
        """)
        new_source = old_source.replace("return 1", "return 2", 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"editing target_fix behind {alias_statement!r} requested by autouse must return (None, None), "
            f"got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("factory_statement",),
        argvalues=[
            pytest.param("shared_fix = make_fixture()", id="plain-assign-factory"),
            pytest.param("shared_fix: object = make_fixture()", id="ann-assign-factory"),
        ],
    )
    def test_factory_assigned_fixture_requested_by_autouse_fails_closed(
        self,
        git_repo: Path,
        factory_statement: str,
    ) -> None:
        """Autouse requesting a factory-assigned fixture fails closed when another fixture is edited."""
        old_source = textwrap.dedent(f"""\
            import pytest


            def make_fixture():
                @pytest.fixture()
                def _inner():
                    return 1

                return _inner


            {factory_statement}


            @pytest.fixture(autouse=True)
            def auto_setup(shared_fix):
                return shared_fix


            @pytest.fixture()
            def leaf():
                return "leaf_v1"
        """)
        new_source = old_source.replace('"leaf_v1"', '"leaf_v2"', 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"editing leaf under autouse requesting {factory_statement!r} must fail closed with (None, None), "
            f"got {modified_items}"
        )

    def test_unchanged_star_import_in_modified_conftest_fails_closed(self, git_repo: Path) -> None:
        """Unchanged star import in modified conftest marks scope opaque when autouse requests imported fixture."""
        old_source = textwrap.dedent("""\
            import pytest
            from external_fixtures import *


            @pytest.fixture(autouse=True)
            def setup(star_imported_fix):
                return star_imported_fix


            @pytest.fixture()
            def leaf():
                return 1
        """)
        new_source = old_source.replace("return 1", "return 2", 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"editing leaf in conftest with unchanged star import and autouse requesting star_imported_fix "
            f"must return (None, None), got {modified_items}"
        )

    def test_child_unparsed_import_from_override_masking_ancestor_fixture_fails_closed(
        self,
        git_repo: Path,
    ) -> None:
        """Unchanged child ImportFrom overriding an ancestor fixture requested by ancestor autouse fails closed."""
        root_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def shared_fix():
                return 1


            @pytest.fixture(autouse=True)
            def auto_user(shared_fix):
                return shared_fix
        """)
        base_child_source = textwrap.dedent("""\
            import pytest
            from my_fixtures import shared_fix


            @pytest.fixture()
            def leaf():
                return "leaf_v1"
        """)
        head_child_source = base_child_source.replace('"leaf_v1"', '"leaf_v2"', 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"editing leaf in child conftest with unparsed ImportFrom shared_fix masking ancestor fixture "
            f"must return (None, None), got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("alias_statement",),
        argvalues=[
            pytest.param("aliased_fix = ext_fix", id="plain-assign"),
            pytest.param("aliased_fix: object = ext_fix", id="ann-assign"),
        ],
    )
    def test_bare_name_alias_of_unparsed_import_from_fixture_requested_by_autouse_fails_closed(
        self,
        git_repo: Path,
        alias_statement: str,
    ) -> None:
        """Bare-Name Assign/AnnAssign alias of an unparsed ImportFrom fixture requested by autouse fails closed."""
        old_source = textwrap.dedent(f"""\
            import pytest
            from ext_mod import ext_fix


            {alias_statement}


            @pytest.fixture(autouse=True)
            def auto_setup(aliased_fix):
                return aliased_fix


            @pytest.fixture()
            def leaf():
                return "leaf_v1"
        """)
        new_source = old_source.replace('"leaf_v1"', '"leaf_v2"', 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"autouse requesting unparsed ImportFrom alias {alias_statement!r} must return (None, None), "
            f"got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("alias_statement",),
        argvalues=[
            pytest.param("aliased_fix = factory_fix", id="plain-assign"),
            pytest.param("aliased_fix: object = factory_fix", id="ann-assign"),
        ],
    )
    def test_bare_name_alias_of_factory_assigned_fixture_requested_by_autouse_fails_closed(
        self,
        git_repo: Path,
        alias_statement: str,
    ) -> None:
        """Bare-Name Assign/AnnAssign alias of a factory-assigned fixture requested by autouse fails closed."""
        old_source = textwrap.dedent(f"""\
            import pytest


            def make_fixture():
                @pytest.fixture()
                def _inner():
                    return 1

                return _inner


            factory_fix = make_fixture()
            {alias_statement}


            @pytest.fixture(autouse=True)
            def auto_setup(aliased_fix):
                return aliased_fix


            @pytest.fixture()
            def leaf():
                return "leaf_v1"
        """)
        new_source = old_source.replace('"leaf_v1"', '"leaf_v2"', 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"autouse requesting factory-assigned fixture alias {alias_statement!r} must return (None, None), "
            f"got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("alias_statement",),
        argvalues=[
            pytest.param("aliased_fix = plugin_fix", id="plain-assign"),
            pytest.param("aliased_fix: object = plugin_fix", id="ann-assign"),
        ],
    )
    @pytest.mark.parametrize(
        argnames=("edited_token", "expected_items"),
        argvalues=[
            pytest.param("leaf_v1", (None, None), id="modified-leaf-fails-closed"),
            pytest.param("unrelated_v1", ({"unrelated"}, set()), id="unrelated-edit-stays-narrow"),
        ],
    )
    def test_bare_name_alias_of_resolved_plugin_fixture_tracks_leaf_and_stays_narrow(
        self,
        git_repo: Path,
        alias_statement: str,
        edited_token: str,
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Bare-Name alias of a statically resolved pytest_plugins fixture tracks leaf and stays narrow."""
        plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def plugin_fix(leaf):
                return leaf
        """)
        base_conftest_source = textwrap.dedent(f"""\
            import pytest
            from my_plugin import plugin_fix

            pytest_plugins = ["my_plugin"]

            {alias_statement}


            @pytest.fixture(autouse=True)
            def auto_setup(aliased_fix):
                return aliased_fix


            @pytest.fixture()
            def leaf():
                return "leaf_v1"


            @pytest.fixture()
            def unrelated():
                return "unrelated_v1"
        """)
        head_conftest_source = base_conftest_source.replace(edited_token, f"{edited_token}_updated", 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "my_plugin.py": plugin_source,
                "conftest.py": base_conftest_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"conftest.py": head_conftest_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == expected_items, (
            f"editing {edited_token!r} with resolved plugin alias {alias_statement!r} must return "
            f"{expected_items}, got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("alias_statement",),
        argvalues=[
            pytest.param("aliased_fix = _impl", id="plain-assign"),
            pytest.param("aliased_fix: object = _impl", id="ann-assign"),
        ],
    )
    @pytest.mark.parametrize(
        argnames=("edited_token", "expected_items"),
        argvalues=[
            pytest.param("unrelated_v1", ({"unrelated"}, set()), id="unrelated-edit-stays-narrow-opaque-parent"),
            pytest.param("custom_v1", (None, None), id="modified-custom-fix-fails-closed"),
        ],
    )
    def test_bare_name_alias_of_custom_named_fixture_under_opaque_parent(
        self,
        git_repo: Path,
        alias_statement: str,
        edited_token: str,
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Bare-Name alias of a same-tree custom-named fixture stays narrow on unrelated edit under opaque parent."""
        root_source = textwrap.dedent("""\
            import pytest

            pytest_plugins = get_dynamic_plugins()


            @pytest.fixture()
            def aliased_fix():
                return "base"


            @pytest.fixture(autouse=True)
            def auto_setup(aliased_fix):
                return aliased_fix
        """)
        base_child_source = textwrap.dedent(f"""\
            import pytest


            @pytest.fixture(name="custom_fix")
            def _impl():
                return "custom_v1"


            {alias_statement}


            @pytest.fixture()
            def unrelated():
                return "unrelated_v1"
        """)
        head_child_source = base_child_source.replace(edited_token, f"{edited_token}_updated", 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == expected_items, (
            f"editing {edited_token!r} with custom-named fixture alias {alias_statement!r} under opaque parent "
            f"must return {expected_items}, got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("edited_token", "expected_items"),
        argvalues=[
            pytest.param("leaf_v1", (None, None), id="modified-leaf-fails-closed"),
            pytest.param("unrelated_v1", ({"unrelated_fix"}, set()), id="unrelated-edit-stays-narrow"),
        ],
    )
    def test_aliased_import_from_resolved_plugin_override_tracks_leaf_and_stays_narrow(
        self,
        git_repo: Path,
        edited_token: str,
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Child aliased ImportFrom override from resolved plugin_a follows impl_fix->leaf_fix and stays narrow."""
        plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def impl_fix(leaf_fix):
                return leaf_fix
        """)
        root_source = textwrap.dedent("""\
            import pytest

            pytest_plugins = ["plugin_a"]


            @pytest.fixture()
            def shared():
                return 1


            @pytest.fixture(autouse=True)
            def auto_user(shared):
                return shared
        """)
        base_child_source = textwrap.dedent("""\
            import pytest
            from plugin_a import impl_fix as shared


            @pytest.fixture()
            def leaf_fix():
                return "leaf_v1"


            @pytest.fixture()
            def unrelated_fix():
                return "unrelated_v1"
        """)
        head_child_source = base_child_source.replace(edited_token, f"{edited_token}_updated", 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "plugin_a.py": plugin_source,
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == expected_items, (
            f"editing {edited_token!r} with child 'from plugin_a import impl_fix as shared' override "
            f"must return {expected_items}, got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("is_new_conftest",),
        argvalues=[
            pytest.param(True, id="added-child-conftest"),
            pytest.param(False, id="existing-child-conftest"),
        ],
    )
    def test_newly_added_builtin_fixture_override_requested_by_ancestor_autouse_returns_none_tuple(
        self,
        git_repo: Path,
        is_new_conftest: bool,
    ) -> None:
        """Adding a tmp_path fixture in a new or existing child conftest fails closed under ancestor autouse."""
        root_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture(autouse=True)
            def auto_setup(tmp_path):
                return tmp_path
        """)
        base_files: dict[str, str] = {"conftest.py": root_source}
        if is_new_conftest:
            head_child_source = textwrap.dedent("""\
                import pytest


                @pytest.fixture()
                def tmp_path():
                    return "custom_tmp_path"
            """)
            file_status: str | None = "added"
        else:
            base_child_source = textwrap.dedent("""\
                import pytest


                @pytest.fixture()
                def existing_fix():
                    return 1
            """)
            base_files["tests/conftest.py"] = base_child_source
            head_child_source = textwrap.dedent("""\
                import pytest


                @pytest.fixture()
                def existing_fix():
                    return 1


                @pytest.fixture()
                def tmp_path():
                    return "custom_tmp_path"
            """)
            file_status = None

        commit_repo_files(repo_path=git_repo, files=base_files, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=file_status,
        )

        assert modified_items == (None, None), (
            f"adding brand-new tmp_path fixture override (is_new_conftest={is_new_conftest}) requested by "
            f"ancestor autouse must return (None, None), got {modified_items}"
        )

    def test_deleting_pre_class_mutating_helper_call_keeps_class_member_behavioral(
        self,
        git_repo: Path,
    ) -> None:
        """Deleting a pre-class mutating helper call keeps a subsequent class member behavioral."""
        old_utils_source = textwrap.dedent("""\
            STATE = []


            def mutate():
                STATE.append(1)


            mutate()


            class Service:
                def bar(self, val=list(STATE)):
                    \"\"\"Old bar docstring.\"\"\"
                    return val

                def other(self):
                    return 1
        """)
        new_utils_source = textwrap.dedent("""\
            STATE = []


            def mutate():
                STATE.append(1)


            class Service:
                def bar(self, val=list(STATE)):
                    \"\"\"New bar docstring.\"\"\"
                    return val

                def other(self):
                    return 1
        """)
        equal_members = _non_behavioral_class_members(
            old_module=ast.parse(source=old_utils_source),
            new_module=ast.parse(source=new_utils_source),
            strip_docstrings=True,
        )
        assert "bar" not in equal_members.get("Service", set()), (
            f"Service.bar referencing STATE after deleted pre-class mutate() call must stay behavioral, "
            f"got equal_members={equal_members}"
        )
        assert "other" in equal_members.get("Service", set()), (
            f"unchanged Service.other should remain non-behavioral, got equal_members={equal_members}"
        )

        test_source = textwrap.dedent("""\
            import pytest
            from utils import Service


            @pytest.mark.smoke
            def test_helper():
                assert Service().bar() == []
        """)
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"Service"},
        )

        impact_result = analyzer.analyze_impact(changed_files=[utils_path])

        assert impact_result.should_run_tests is True, (
            f"marked test calling Service().bar() must run after deleting pre-class mutate() call, "
            f"got should_run_tests={impact_result.should_run_tests}"
        )

    @pytest.mark.parametrize(
        argnames=("old_utils_source", "new_utils_source"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    STATE = []


                    def mutate():
                        STATE.append(1)
                        return 1


                    X = 0


                    def target(val=list(STATE)):
                        \"\"\"Old target docstring.\"\"\"
                        return val
                """),
                textwrap.dedent("""\
                    STATE = []


                    def mutate():
                        STATE.append(1)
                        return 1


                    X = mutate()


                    def target(val=list(STATE)):
                        \"\"\"New target docstring.\"\"\"
                        return val
                """),
                id="direct-assignment-change-to-mutate-call",
            ),
            pytest.param(
                textwrap.dedent("""\
                    FLAG = False
                    STATE = []


                    def maybe_mutate():
                        if FLAG:
                            STATE.append(1)
                        return FLAG


                    X = maybe_mutate()


                    def target(val=list(STATE)):
                        \"\"\"Old target docstring.\"\"\"
                        return val
                """),
                textwrap.dedent("""\
                    FLAG = True
                    STATE = []


                    def maybe_mutate():
                        if FLAG:
                            STATE.append(1)
                        return FLAG


                    X = maybe_mutate()


                    def target(val=list(STATE)):
                        \"\"\"New target docstring.\"\"\"
                        return val
                """),
                id="invalidated-assignment-via-flag-change",
            ),
        ],
    )
    def test_changed_or_invalidated_mutating_assignment_keeps_downstream_top_level_target_behavioral(
        self,
        git_repo: Path,
        old_utils_source: str,
        new_utils_source: str,
    ) -> None:
        """Changed or invalidated assignment mutating STATE keeps downstream top-level target behavioral."""
        test_source = textwrap.dedent("""\
            import pytest
            from utils import target


            @pytest.mark.smoke
            def test_helper():
                assert target() == [1]
        """)
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"target"},
        )

        classification = _extract_modified_symbols(
            file_path=utils_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, (
            "expected SymbolClassification for mutating assignment affecting downstream top-level target"
        )
        assert "target" in classification.modified_symbols, (
            f"downstream target reading STATE mutated by X assignment must remain behavioral, "
            f"got modified_symbols={classification.modified_symbols}"
        )

        impact_result = analyzer.analyze_impact(changed_files=[utils_path])

        assert impact_result.should_run_tests is True, (
            f"marked test calling target() must run when upstream assignment mutates STATE, "
            f"got should_run_tests={impact_result.should_run_tests}"
        )

    @pytest.mark.parametrize(
        argnames=("old_utils_source", "new_utils_source"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    STATE = []


                    def mutate():
                        STATE.append(1)
                        return 1


                    X = 0


                    class Service:
                        def target(self, val=list(STATE)):
                            \"\"\"Old target docstring.\"\"\"
                            return val

                        def other(self):
                            return 1
                """),
                textwrap.dedent("""\
                    STATE = []


                    def mutate():
                        STATE.append(1)
                        return 1


                    X = mutate()


                    class Service:
                        def target(self, val=list(STATE)):
                            \"\"\"New target docstring.\"\"\"
                            return val

                        def other(self):
                            return 1
                """),
                id="direct-assignment-change-to-mutate-call",
            ),
            pytest.param(
                textwrap.dedent("""\
                    FLAG = False
                    STATE = []


                    def maybe_mutate():
                        if FLAG:
                            STATE.append(1)
                        return FLAG


                    X = maybe_mutate()


                    class Service:
                        def target(self, val=list(STATE)):
                            \"\"\"Old target docstring.\"\"\"
                            return val

                        def other(self):
                            return 1
                """),
                textwrap.dedent("""\
                    FLAG = True
                    STATE = []


                    def maybe_mutate():
                        if FLAG:
                            STATE.append(1)
                        return FLAG


                    X = maybe_mutate()


                    class Service:
                        def target(self, val=list(STATE)):
                            \"\"\"New target docstring.\"\"\"
                            return val

                        def other(self):
                            return 1
                """),
                id="invalidated-assignment-via-flag-change",
            ),
        ],
    )
    def test_changed_or_invalidated_mutating_assignment_keeps_downstream_class_member_behavioral(
        self,
        git_repo: Path,
        old_utils_source: str,
        new_utils_source: str,
    ) -> None:
        """Changed or invalidated assignment mutating STATE keeps downstream class member behavioral."""
        equal_members = _non_behavioral_class_members(
            old_module=ast.parse(source=old_utils_source),
            new_module=ast.parse(source=new_utils_source),
            strip_docstrings=True,
        )
        assert "target" not in equal_members.get("Service", set()), (
            f"Service.target reading STATE mutated by upstream X assignment must stay behavioral, "
            f"got equal_members={equal_members}"
        )
        assert "other" in equal_members.get("Service", set()), (
            f"unchanged Service.other should remain non-behavioral, got equal_members={equal_members}"
        )

        test_source = textwrap.dedent("""\
            import pytest
            from utils import Service


            @pytest.mark.smoke
            def test_helper():
                assert Service().target() == [1]
        """)
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols={"Service"},
        )

        classification = _extract_modified_symbols(
            file_path=utils_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, (
            "expected SymbolClassification for mutating assignment affecting downstream class member"
        )
        assert "target" in classification.modified_members.get("Service", set()), (
            f"Service.target must remain in modified_members when upstream X assignment mutates STATE, "
            f"got modified_members={classification.modified_members}"
        )

        impact_result = analyzer.analyze_impact(changed_files=[utils_path])

        assert impact_result.should_run_tests is True, (
            f"marked test calling Service().target() must run when upstream assignment mutates STATE, "
            f"got should_run_tests={impact_result.should_run_tests}"
        )

    @pytest.mark.parametrize(
        argnames=("relative_path", "old_source", "new_source", "expected_modified_symbols"),
        argvalues=[
            pytest.param(
                "tests/test_precision.py",
                textwrap.dedent("""\
                    import pytest


                    @pytest.mark.smoke
                    def test_a():
                        assert 1 == 1


                    @pytest.mark.smoke
                    def test_b():
                        \"\"\"Old test_b docstring.\"\"\"
                        assert 2 == 2
                """),
                textwrap.dedent("""\
                    import pytest


                    @pytest.mark.smoke
                    def test_a():
                        assert 1 == 2


                    @pytest.mark.smoke
                    def test_b():
                        \"\"\"New test_b docstring.\"\"\"
                        assert 2 == 2
                """),
                {"test_a"},
                id="marked-test-body-edit-does-not-poison-subsequent-marked-test",
            ),
            pytest.param(
                "helpers.py",
                textwrap.dedent("""\
                    def func_a(x: int) -> str:
                        return str(x)


                    def func_b(y: int) -> str:
                        \"\"\"Old func_b docstring.\"\"\"
                        return str(y)
                """),
                textwrap.dedent("""\
                    def func_a(x: int) -> str:
                        return str(x + 1)


                    def func_b(y: int) -> str:
                        \"\"\"New func_b docstring.\"\"\"
                        return str(y)
                """),
                {"func_a"},
                id="annotated-function-body-edit-does-not-poison-subsequent-annotated-function",
            ),
        ],
    )
    def test_runtime_body_edit_does_not_invalidate_subsequent_docstring_only_function(
        self,
        git_repo: Path,
        relative_path: str,
        old_source: str,
        new_source: str,
        expected_modified_symbols: set[str],
    ) -> None:
        """Editing only a function's runtime body does not invalidate a subsequent docstring-only edited function."""
        commit_repo_files(repo_path=git_repo, files={relative_path: old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={relative_path: new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths[relative_path],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, f"expected SymbolClassification for {relative_path}"
        assert classification.modified_symbols == expected_modified_symbols, (
            f"editing only runtime body in {relative_path} must keep modified_symbols={expected_modified_symbols} "
            f"without invalidating subsequent docstring-only function, got {classification.modified_symbols}"
        )

    @pytest.mark.parametrize(
        argnames=("relative_path", "old_source", "new_source", "expected_modified_symbols"),
        argvalues=[
            pytest.param(
                "registry.py",
                textwrap.dedent("""\
                    STATE = []


                    def register(fn):
                        STATE.append(fn())
                        return fn


                    @register
                    def first():
                        return 1


                    def second(snapshot=tuple(STATE)):
                        \"\"\"Old second docstring.\"\"\"
                        return snapshot
                """),
                textwrap.dedent("""\
                    STATE = []


                    def register(fn):
                        STATE.append(fn())
                        return fn


                    @register
                    def first():
                        return 2


                    def second(snapshot=tuple(STATE)):
                        \"\"\"New second docstring.\"\"\"
                        return snapshot
                """),
                {"first", "second"},
                id="local-mutating-decorator-keeps-downstream-behavioral",
            ),
            pytest.param(
                "tests/test_marked.py",
                textwrap.dedent("""\
                    import pytest


                    @pytest.mark.smoke
                    def test_first():
                        assert 1 == 1


                    @pytest.mark.smoke
                    def test_second():
                        \"\"\"Old test_second docstring.\"\"\"
                        assert 2 == 2
                """),
                textwrap.dedent("""\
                    import pytest


                    @pytest.mark.smoke
                    def test_first():
                        assert 1 == 2


                    @pytest.mark.smoke
                    def test_second():
                        \"\"\"New test_second docstring.\"\"\"
                        assert 2 == 2
                """),
                {"test_first"},
                id="external-pytest-mark-body-edit-does-not-poison-subsequent-test",
            ),
        ],
    )
    def test_decorated_function_body_edit_taints_only_local_mutating_decorator_state(
        self,
        git_repo: Path,
        relative_path: str,
        old_source: str,
        new_source: str,
        expected_modified_symbols: set[str],
    ) -> None:
        """Body-only edit on local @register taints downstream STATE without poisoning @pytest.mark tests."""
        commit_repo_files(repo_path=git_repo, files={relative_path: old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={relative_path: new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths[relative_path],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, f"expected SymbolClassification for {relative_path}"
        assert classification.modified_symbols == expected_modified_symbols, (
            f"decorated body-only edit in {relative_path} must yield modified_symbols="
            f"{expected_modified_symbols}, got {classification.modified_symbols}"
        )

    def test_deleted_unambiguous_mutating_definition_keeps_class_member_behavioral(self) -> None:
        """Deleting SEED = mutate() keeps downstream Service.bar reading STATE behavioral."""
        old_source = textwrap.dedent("""\
            STATE = []


            def mutate():
                STATE.append(1)
                return 1


            SEED = mutate()


            class Service:
                def bar(self, val=list(STATE)):
                    \"\"\"Old bar docstring.\"\"\"
                    return val

                def other(self):
                    return 1
        """)
        new_source = textwrap.dedent("""\
            STATE = []


            def mutate():
                STATE.append(1)
                return 1


            class Service:
                def bar(self, val=list(STATE)):
                    \"\"\"New bar docstring.\"\"\"
                    return val

                def other(self):
                    return 1
        """)

        equal_members = _non_behavioral_class_members(
            old_module=ast.parse(source=old_source),
            new_module=ast.parse(source=new_source),
            strip_docstrings=True,
        )

        assert "bar" not in equal_members.get("Service", set()), (
            f"Service.bar reading STATE after deleting SEED = mutate() must stay behavioral, "
            f"got equal_members={equal_members}"
        )
        assert "other" in equal_members.get("Service", set()), (
            f"unchanged Service.other should remain non-behavioral, got equal_members={equal_members}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source", "expected_modified_symbols"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    REGISTRY = {}


                    class Box:
                        def _helper():
                            REGISTRY["k"] = 1
                            return 1

                        VAL = _helper()


                    def consumer(value=REGISTRY):
                        \"\"\"Old consumer docstring.\"\"\"
                        return value
                """),
                textwrap.dedent("""\
                    REGISTRY = {}


                    class Box:
                        def _helper():
                            REGISTRY["k"] = 2
                            return 1

                        VAL = _helper()


                    def consumer(value=REGISTRY):
                        \"\"\"New consumer docstring.\"\"\"
                        return value
                """),
                {"Box", "consumer"},
                id="editing-class-local-helper-invalidates-downstream-consumer",
            ),
            pytest.param(
                textwrap.dedent("""\
                    REGISTRY = 1


                    class Box:
                        \"\"\"Old Box docstring.\"\"\"

                        def _helper():
                            return REGISTRY

                        VAL = _helper()
                """),
                textwrap.dedent("""\
                    REGISTRY = 2


                    class Box:
                        \"\"\"New Box docstring.\"\"\"

                        def _helper():
                            return REGISTRY

                        VAL = _helper()
                """),
                {"REGISTRY", "Box"},
                id="editing-registry-invalidates-ast-equal-class-with-local-helper",
            ),
        ],
    )
    def test_class_local_helper_expansion_propagates_taint_in_both_directions(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
        expected_modified_symbols: set[str],
    ) -> None:
        """Class-local helper expansion propagates REGISTRY taint both out of and into Box."""
        commit_repo_files(repo_path=git_repo, files={"box_mod.py": old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"box_mod.py": new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths["box_mod.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, "expected SymbolClassification for box_mod.py"
        assert classification.modified_symbols == expected_modified_symbols, (
            f"class-local helper taint propagation must keep modified_symbols={expected_modified_symbols}, "
            f"got {classification.modified_symbols}"
        )

    @pytest.mark.parametrize(
        argnames=("override_statement",),
        argvalues=[
            pytest.param("from custom_fixtures import tmp_path", id="unparsed-import-override"),
            pytest.param("tmp_path = make_tmp_path_fixture()", id="factory-assignment-override"),
        ],
    )
    def test_explicit_opaque_builtin_fixture_override_requested_by_autouse_returns_none_tuple(
        self,
        git_repo: Path,
        override_statement: str,
    ) -> None:
        """Opaque import or factory override of tmp_path fails closed under autouse."""
        base_source = textwrap.dedent(f"""\
            import pytest
            {override_statement}


            @pytest.fixture(autouse=True)
            def auto_setup(tmp_path):
                return tmp_path


            @pytest.fixture()
            def other_fix():
                return "v1"
        """)
        head_source = base_source.replace('"v1"', '"v2"', 1)
        commit_repo_files(repo_path=git_repo, files={"conftest.py": base_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"conftest.py": head_source}, message="head")

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"opaque tmp_path override {override_statement!r} under autouse must fail closed to (None, None), "
            f"got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("edited_token", "expected_items"),
        argvalues=[
            pytest.param("unrelated_v1", ({"unrelated_fix"}, set()), id="unrelated-edit-stays-narrow"),
            pytest.param("leaf_v1", (None, None), id="leaf-edit-fails-closed"),
        ],
    )
    def test_resolved_plugin_named_fixture_attr_import_tracks_leaf_and_stays_narrow(
        self,
        git_repo: Path,
        edited_token: str,
        expected_items: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Importing _impl from plugin defining @pytest.fixture(name='pub') maps _impl->pub->leaf_fix."""
        plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture(name="pub")
            def _impl(leaf_fix):
                return leaf_fix
        """)
        root_source = textwrap.dedent("""\
            import pytest

            pytest_plugins = ["plugin_a"]


            @pytest.fixture(autouse=True)
            def auto_user(_impl):
                return _impl
        """)
        base_child_source = textwrap.dedent("""\
            import pytest
            from plugin_a import _impl


            @pytest.fixture()
            def leaf_fix():
                return "leaf_v1"


            @pytest.fixture()
            def unrelated_fix():
                return "unrelated_v1"
        """)
        head_child_source = base_child_source.replace(edited_token, f"{edited_token}_updated", 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "plugin_a.py": plugin_source,
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == expected_items, (
            f"editing {edited_token!r} with child 'from plugin_a import _impl' must return {expected_items}, "
            f"got {modified_items}"
        )

    def test_resolved_plugin_fixture_shadowed_by_later_assignment_fails_closed(
        self,
        git_repo: Path,
    ) -> None:
        """Importing target from plugin_a after target = make_fixture(leaf) fails closed."""
        plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def target():
                return 1


            target = make_fixture(leaf)
        """)
        root_source = textwrap.dedent("""\
            import pytest

            pytest_plugins = ["plugin_a"]


            @pytest.fixture(autouse=True)
            def auto_user(target):
                return target
        """)
        base_child_source = textwrap.dedent("""\
            import pytest
            from plugin_a import target


            @pytest.fixture()
            def unrelated_fix():
                return "v1"
        """)
        head_child_source = base_child_source.replace('"v1"', '"v2"', 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "plugin_a.py": plugin_source,
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"importing later-shadowed plugin target must fail closed to (None, None), got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("base_source",),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    import pytest

                    COND = True

                    if COND:

                        @pytest.fixture(autouse=True)
                        def setup(leaf):
                            return leaf


                    @pytest.fixture()
                    def leaf():
                        return "v1"
                """),
                id="conditional-autouse-in-if-block",
            ),
            pytest.param(
                textwrap.dedent("""\
                    import pytest

                    COND = True

                    if COND:
                        from ext import *


                    @pytest.fixture(autouse=True)
                    def auto_user(dep):
                        return dep


                    @pytest.fixture()
                    def other_fix():
                        return "v1"
                """),
                id="conditional-star-import-in-if-block",
            ),
            pytest.param(
                textwrap.dedent("""\
                    import pytest

                    fix_a, fix_b = make_fixtures()


                    @pytest.fixture(autouse=True)
                    def auto_user(fix_b):
                        return fix_b


                    @pytest.fixture()
                    def other_fix():
                        return "v1"
                """),
                id="unpacking-factory-assignment-requested-by-autouse",
            ),
        ],
    )
    def test_module_scope_compound_block_and_unpacking_factory_fail_closed(
        self,
        git_repo: Path,
        base_source: str,
    ) -> None:
        """Conditional autouse/star-import blocks and unpacking factory fixtures fail closed."""
        head_source = base_source.replace('"v1"', '"v2"', 1)
        commit_repo_files(repo_path=git_repo, files={"conftest.py": base_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"conftest.py": head_source}, message="head")

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"compound-block or unpacking-factory conftest must fail closed to (None, None), got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("binding_block",),
        argvalues=[
            pytest.param("with make_fixture() as helper_fix:\n    pass", id="with-header-as-binding"),
            pytest.param("if (helper_fix := make_fixture()):\n    pass", id="if-header-walrus-binding"),
        ],
    )
    def test_compound_header_and_walrus_fixture_bindings_fail_closed(
        self,
        git_repo: Path,
        binding_block: str,
    ) -> None:
        """Compound header as-targets and walrus bindings requested by autouse fail closed."""
        base_source = textwrap.dedent("""\
            import pytest

            {binding_block}


            @pytest.fixture(autouse=True)
            def auto_user(helper_fix):
                return helper_fix


            @pytest.fixture()
            def other_fix():
                return "v1"
        """).format(binding_block=binding_block)
        head_source = base_source.replace('"v1"', '"v2"', 1)
        commit_repo_files(repo_path=git_repo, files={"conftest.py": base_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"conftest.py": head_source}, message="head")

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"compound header/walrus binding {binding_block!r} must fail closed to (None, None), got {modified_items}"
        )

    def test_plugin_fixture_overwritten_by_with_header_fails_closed(
        self,
        git_repo: Path,
    ) -> None:
        """Importing a plugin fixture overwritten later by 'with ctx() as target:' fails closed."""
        plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def target():
                return 1


            with ctx() as target:
                pass
        """)
        root_source = textwrap.dedent("""\
            import pytest

            pytest_plugins = ["plugin_a"]


            @pytest.fixture(autouse=True)
            def auto_user(target):
                return target
        """)
        base_child_source = textwrap.dedent("""\
            import pytest
            from plugin_a import target


            @pytest.fixture()
            def unrelated_fix():
                return "v1"
        """)
        head_child_source = base_child_source.replace('"v1"', '"v2"', 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "plugin_a.py": plugin_source,
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"importing plugin fixture overwritten by with-header must fail closed to (None, None), "
            f"got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("prior_binding",),
        argvalues=[
            pytest.param("from ext import target", id="prior-unparsed-import"),
            pytest.param("target = make_fixture()", id="prior-factory-assign"),
        ],
    )
    def test_unconditional_named_fixture_does_not_discard_prior_opaque_target(
        self,
        git_repo: Path,
        prior_binding: str,
    ) -> None:
        """Unconditional @pytest.fixture(name='target') on aaa_impl keeps earlier opaque target binding."""
        base_source = textwrap.dedent(f"""\
            import pytest
            {prior_binding}


            @pytest.fixture(name="target")
            def aaa_impl():
                return "impl"


            @pytest.fixture(autouse=True)
            def auto_user(target):
                return target


            @pytest.fixture()
            def other_fix():
                return "v1"
        """)
        head_source = base_source.replace('"v1"', '"v2"', 1)
        commit_repo_files(repo_path=git_repo, files={"conftest.py": base_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"conftest.py": head_source}, message="head")

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"earlier opaque {prior_binding!r} before @pytest.fixture(name='target') def aaa_impl must fail closed "
            f"to (None, None), got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("child_fixture_block",),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    COND = True

                    if COND:

                        @pytest.fixture()
                        def shared_fix():
                            return "cond"
                """),
                id="conditional-fixture-in-if",
            ),
            pytest.param(
                textwrap.dedent("""\
                    @pytest.fixture()
                    def shared_fix():
                        return "top"


                    del shared_fix
                """),
                id="deleted-top-level-fixture",
            ),
        ],
    )
    def test_conditional_or_deleted_fixture_does_not_mask_opaque_parent(
        self,
        git_repo: Path,
        child_fixture_block: str,
    ) -> None:
        """Under opaque parent, conditional or deleted @pytest.fixture does not mark shared_fix defined."""
        root_source = textwrap.dedent("""\
            import pytest

            pytest_plugins = get_dynamic_plugins()


            @pytest.fixture(autouse=True)
            def auto_setup(shared_fix):
                return shared_fix
        """)
        base_child_source = (
            f'import pytest\n\n\n{child_fixture_block}\n\n@pytest.fixture()\ndef unrelated_fix():\n    return "v1"\n'
        )
        head_child_source = base_child_source.replace('"v1"', '"v2"', 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"conditional or deleted shared_fix under opaque parent must fail closed to (None, None), "
            f"got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("ancestor_source",),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    COND = True

                    if COND:
                        from mod import parent_fix
                """),
                id="ancestor-conditional-import",
            ),
            pytest.param(
                textwrap.dedent("""\
                    parent_fix, other_fix = make_fixtures()
                """),
                id="ancestor-unpacked-assign",
            ),
        ],
    )
    def test_added_child_conftest_retains_ancestor_compound_or_unpacked_fixture_override(
        self,
        git_repo: Path,
        ancestor_source: str,
    ) -> None:
        """Added child conftest overriding ancestor conditional-import or unpacked fixture stays modified."""
        head_child_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def parent_fix():
                return "child"


            @pytest.fixture()
            def brand_new_fix():
                return "new"
        """)
        commit_repo_files(repo_path=git_repo, files={"conftest.py": ancestor_source}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status="added",
        )

        assert modified_items == ({"parent_fix"}, set()), (
            f"added child overriding ancestor fixture must retain {{'parent_fix'}}, got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    import ext

                    STATE, OTHER = [], []


                    @ext.register(STATE)
                    def first():
                        return 1


                    def second(snapshot=tuple(STATE)):
                        \"\"\"Old second docstring.\"\"\"
                        return snapshot
                """),
                textwrap.dedent("""\
                    import ext

                    STATE, OTHER = [], []


                    @ext.register(STATE)
                    def first():
                        return 2


                    def second(snapshot=tuple(STATE)):
                        \"\"\"New second docstring.\"\"\"
                        return snapshot
                """),
                id="unpacked-local-state-in-external-decorator",
            ),
            pytest.param(
                textwrap.dedent("""\
                    from shared import REGISTRY


                    def register(fn):
                        REGISTRY.append(fn)
                        return fn


                    @register
                    def first():
                        return 1


                    def second(snapshot=tuple(REGISTRY)):
                        \"\"\"Old second docstring.\"\"\"
                        return snapshot
                """),
                textwrap.dedent("""\
                    from shared import REGISTRY


                    def register(fn):
                        REGISTRY.append(fn)
                        return fn


                    @register
                    def first():
                        return 2


                    def second(snapshot=tuple(REGISTRY)):
                        \"\"\"New second docstring.\"\"\"
                        return snapshot
                """),
                id="local-decorator-mutating-imported-state",
            ),
        ],
    )
    def test_unpacked_local_state_and_local_decorator_imported_state_keep_downstream_behavioral(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
    ) -> None:
        """Unpacked local decorator args and local decorators mutating imported state keep downstream behavioral."""
        relative_path = "utilities/registry_helper.py"
        commit_repo_files(repo_path=git_repo, files={relative_path: old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={relative_path: new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths[relative_path],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, f"expected SymbolClassification for {relative_path}"
        assert classification.modified_symbols == {"first", "second"}, (
            f"decorator state mutation must keep 'second' behavioral alongside 'first', "
            f"got {classification.modified_symbols}"
        )

    @pytest.mark.parametrize(
        argnames=("helper_body",),
        argvalues=[
            pytest.param("global STATE\n    STATE = NEW_VAL", id="global-assign-in-helper"),
            pytest.param("global STATE\n    STATE += NEW_VAL", id="augassign-in-helper"),
        ],
    )
    def test_helper_global_or_augassign_mutation_keeps_downstream_consumer_behavioral(
        self,
        git_repo: Path,
        helper_body: str,
    ) -> None:
        """Changing NEW_VAL read by a helper mutating STATE via global/AugAssign keeps consumer behavioral."""
        old_source = textwrap.dedent("""\
            NEW_VAL = 1
            STATE = 0


            def bump():
                {helper_body}


            bump()


            def consumer(snapshot=STATE):
                \"\"\"Old consumer docstring.\"\"\"
                return snapshot
        """).format(helper_body=helper_body)
        new_source = old_source.replace("NEW_VAL = 1", "NEW_VAL = 2", 1).replace(
            "Old consumer docstring.",
            "New consumer docstring.",
            1,
        )
        relative_path = "utilities/state_helper.py"
        commit_repo_files(repo_path=git_repo, files={relative_path: old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={relative_path: new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths[relative_path],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, f"expected SymbolClassification for {relative_path}"
        assert classification.modified_symbols == {"NEW_VAL", "bump", "consumer"}, (
            f"invalidated bump() mutating STATE via {helper_body!r} must keep consumer behavioral "
            f"(and intra-module expansion includes bump), got {classification.modified_symbols}"
        )

    def test_subscript_slice_mark_map_does_not_taint_subsequent_marked_test(self, git_repo: Path) -> None:
        """MARK_MAP[pytest.mark.smoke] = ... must not bind pytest or poison docstring-only test_second."""
        old_source = textwrap.dedent("""\
            import pytest

            MARK_MAP = {}
            MARK_MAP[pytest.mark.smoke] = "smoke"


            @pytest.mark.smoke
            def test_first():
                assert 1 == 1


            @pytest.mark.smoke
            def test_second():
                \"\"\"Old test_second docstring.\"\"\"
                assert 2 == 2
        """)
        new_source = old_source.replace("assert 1 == 1", "assert 1 == 2", 1).replace(
            "Old test_second docstring.",
            "New test_second docstring.",
            1,
        )
        relative_path = "tests/test_mark_map.py"
        commit_repo_files(repo_path=git_repo, files={relative_path: old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={relative_path: new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths[relative_path],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, f"expected SymbolClassification for {relative_path}"
        assert classification.modified_symbols == {"test_first"}, (
            f"subscript slice pytest.mark.smoke must not taint test_second, got {classification.modified_symbols}"
        )

    def test_ancestor_subscript_slice_cache_does_not_drop_defined_fixture(self, git_repo: Path) -> None:
        """CACHE[shared] = 'meta' in an ancestor conftest keeps shared defined and non-opaque."""
        root_source = textwrap.dedent("""\
            import pytest

            pytest_plugins = get_dynamic_plugins()
            CACHE = {}


            @pytest.fixture()
            def shared():
                return "shared"


            CACHE[shared] = "meta"


            @pytest.fixture(autouse=True)
            def auto_setup(shared):
                return shared
        """)
        base_child_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def unrelated_fix():
                return "v1"
        """)
        head_child_source = base_child_source.replace('"v1"', '"v2"', 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == ({"unrelated_fix"}, set()), (
            f"CACHE[shared] = 'meta' must not pop shared from defined_fixtures or mark it opaque, got {modified_items}"
        )

    @pytest.mark.parametrize(
        argnames=("decorator_def",),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    if True:

                        def register(fn):
                            REGISTRY.append(fn)
                            return fn
                """).rstrip(),
                id="compound-block-decorator-def",
            ),
            pytest.param(
                "register, _ = (lambda fn: REGISTRY.append(fn) or fn, None)",
                id="unpacked-lambda-decorator",
            ),
        ],
    )
    def test_compound_and_unpacked_decorator_bindings_keep_downstream_snap_behavioral(
        self,
        git_repo: Path,
        decorator_def: str,
    ) -> None:
        """Compound-block and unpacked decorator bindings propagate taint from @register body edits to SNAP."""
        old_source = (
            "REGISTRY = []\n\n"
            f"{decorator_def}\n\n\n"
            "@register\n"
            "def first():\n"
            "    return 1\n\n\n"
            "SNAP = list(REGISTRY)  # old\n"
        )
        new_source = old_source.replace("return 1", "return 2", 1).replace("# old", "# new", 1)
        relative_path = "utilities/decorator_bindings.py"
        commit_repo_files(repo_path=git_repo, files={relative_path: old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={relative_path: new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths[relative_path],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, f"expected SymbolClassification for {relative_path}"
        assert classification.modified_symbols == {"first", "SNAP"}, (
            f"body-only edit under {decorator_def!r} must keep SNAP behavioral, got {classification.modified_symbols}"
        )

    @pytest.mark.parametrize(
        argnames=("counter_init", "old_class_body", "new_class_body"),
        argvalues=[
            pytest.param(
                "COUNTER = 0",
                "    global COUNTER\n    COUNTER = 1",
                "    global COUNTER\n    COUNTER = 2",
                id="class-global-assign",
            ),
            pytest.param(
                "COUNTER = 0",
                "    global COUNTER\n    COUNTER += 1",
                "    global COUNTER\n    COUNTER += 2",
                id="class-global-augassign",
            ),
            pytest.param(
                "COUNTER = [0]",
                "    COUNTER += [1]",
                "    COUNTER += [2]",
                id="class-augassign-without-global",
            ),
        ],
    )
    def test_class_mutator_global_or_augassign_keeps_downstream_snap_behavioral(
        self,
        git_repo: Path,
        counter_init: str,
        old_class_body: str,
        new_class_body: str,
    ) -> None:
        """Editing global assignment or AugAssign inside class Mutator keeps downstream SNAP = COUNTER behavioral."""
        old_source = f"{counter_init}\n\n\nclass Mutator:\n{old_class_body}\n\n\nSNAP = COUNTER  # old\n"
        new_source = f"{counter_init}\n\n\nclass Mutator:\n{new_class_body}\n\n\nSNAP = COUNTER  # new\n"
        relative_path = "utilities/class_mutator.py"
        commit_repo_files(repo_path=git_repo, files={relative_path: old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={relative_path: new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths[relative_path],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, f"expected SymbolClassification for {relative_path}"
        assert classification.modified_symbols == {"Mutator", "SNAP"}, (
            f"editing Mutator body ({old_class_body!r} -> {new_class_body!r}) must keep SNAP behavioral, "
            f"got {classification.modified_symbols}"
        )

    def test_dynamic_name_fixture_under_opaque_parent_does_not_register_defined_fixture(
        self,
        git_repo: Path,
    ) -> None:
        """Under opaque parent, @pytest.fixture(name=DYNAMIC_VAR) def shared() does not mark shared defined."""
        root_source = textwrap.dedent("""\
            import pytest

            pytest_plugins = get_dynamic_plugins()


            @pytest.fixture(autouse=True)
            def auto_setup(shared):
                return shared
        """)
        base_child_source = textwrap.dedent("""\
            import pytest

            DYNAMIC_VAR = "aliased_shared"


            @pytest.fixture(name=DYNAMIC_VAR)
            def shared():
                return "dynamic"


            @pytest.fixture()
            def other_fix():
                return "v1"
        """)
        head_child_source = base_child_source.replace('"v1"', '"v2"', 1)
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_source,
                "tests/conftest.py": base_child_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_child_source},
            message="head",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert modified_items == (None, None), (
            f"dynamic name= fixture must not register 'shared' in defined_fixtures under opaque parent, "
            f"got {modified_items}"
        )

    def test_compound_header_walrus_getfixturevalue_registers_entry_node(self, git_repo: Path) -> None:
        """Compound header binding a walrus target and calling getfixturevalue fails closed on modified_fix."""
        base_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def modified_fix():
                return "v1"


            if (val := req.getfixturevalue("modified_fix")):
                pass
        """)
        head_source = base_source.replace('"v1"', '"v2"', 1)

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=base_source,
            new_source=head_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (None, None), (
            f"compound header walrus getfixturevalue('modified_fix') must return (None, None), got {modified_items}"
        )


class TestNonLeadingBareStringLiterals:
    """Regression tests for #6421 non-leading bare string literal handling."""

    @pytest.mark.parametrize(
        argnames=("statement_source", "expected_result"),
        argvalues=[
            pytest.param('"""Windows-specific fixtures"""\n', True, id="triple-quoted-bare-string"),
            pytest.param('"section banner"\n', True, id="single-line-bare-string"),
            pytest.param("42\n", False, id="bare-integer-constant"),
            pytest.param("register_fixtures()\n", False, id="executable-call-expression"),
            pytest.param('LABEL = "Windows-specific fixtures"\n', False, id="string-assignment"),
        ],
    )
    def test_is_bare_string_statement_classification(
        self,
        statement_source: str,
        expected_result: bool,
    ) -> None:
        """_is_bare_string_statement matches only standalone string-constant expressions."""
        statement = ast.parse(source=statement_source).body[0]
        actual = _is_bare_string_statement(statement=statement)
        assert actual is expected_result, (
            f"_is_bare_string_statement({statement_source!r}) expected {expected_result}, got {actual}"
        )

    @pytest.mark.parametrize(
        argnames="strip_docstrings",
        argvalues=[
            pytest.param(True, id="strip-docstrings-true"),
            pytest.param(False, id="strip-docstrings-false"),
        ],
    )
    def test_mid_file_bare_string_delete_and_add_not_structural_or_reordered(
        self,
        strip_docstrings: bool,
    ) -> None:
        """Deleting or adding a mid-file bare string does not trigger structural or order changes."""
        source_with_mid_string = textwrap.dedent("""\
            \"\"\"Conftest module docstring.\"\"\"
            import pytest


            @pytest.fixture()
            def alpha_fixture():
                return "alpha"


            \"\"\"Windows-specific fixtures\"\"\"


            @pytest.fixture()
            def beta_fixture():
                return "beta"
        """)
        source_without_mid_string = source_with_mid_string.replace('"""Windows-specific fixtures"""\n\n\n', "")

        tree_with = ast.parse(source=source_with_mid_string)
        tree_without = ast.parse(source=source_without_mid_string)

        assert (
            _has_structural_module_level_change(
                old_tree=tree_with,
                new_tree=tree_without,
                strip_docstrings=strip_docstrings,
            )
            is False
        ), f"deleting mid-file bare string must not be structural (strip_docstrings={strip_docstrings})"
        assert (
            _has_structural_module_level_change(
                old_tree=tree_without,
                new_tree=tree_with,
                strip_docstrings=strip_docstrings,
            )
            is False
        ), f"adding mid-file bare string must not be structural (strip_docstrings={strip_docstrings})"
        assert (
            _cross_symbol_order_changed(
                old_tree=tree_with,
                new_tree=tree_without,
                strip_docstrings=strip_docstrings,
            )
            is False
        ), f"deleting mid-file bare string must not change cross-symbol order (strip_docstrings={strip_docstrings})"
        assert (
            _cross_symbol_order_changed(
                old_tree=tree_without,
                new_tree=tree_with,
                strip_docstrings=strip_docstrings,
            )
            is False
        ), f"adding mid-file bare string must not change cross-symbol order (strip_docstrings={strip_docstrings})"

    def test_conftest_removing_mid_file_string_and_unused_fixture_narrowed_precisely(
        self,
        git_repo: Path,
    ) -> None:
        """Removing a mid-file bare string and an unused fixture returns only that fixture and skips smoke tests."""
        base_conftest = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def active_fixture():
                return "active"


            \"\"\"Windows-specific fixtures\"\"\"


            @pytest.fixture()
            def windows_unused_fixture():
                return "windows"
        """)
        head_conftest = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def active_fixture():
                return "active"
        """)
        smoke_test_source = textwrap.dedent("""\
            import pytest


            @pytest.mark.smoke
            def test_smoke(active_fixture):
                assert active_fixture == "active"
        """)

        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/conftest.py": base_conftest,
                "tests/test_smoke.py": smoke_test_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_conftest},
            message="remove windows fixture and section string",
        )

        modified_items = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/conftest.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert modified_items == ({"windows_unused_fixture"}, set()), (
            f"expected only deleted windows_unused_fixture without structural fallback, got {modified_items}"
        )

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        node_id = "tests/test_smoke.py::test_smoke"
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_smoke.py"].resolve(),
                test_name="test_smoke",
                node_id=node_id,
                dependencies=set(),
                fixtures=set(),
            )
        }
        analyzer.analyze_dependencies()
        impact = analyzer.analyze_impact(changed_files=[feature_paths["tests/conftest.py"].resolve()])

        assert impact.should_run_tests is False, (
            f"smoke test not using windows_unused_fixture must not be flagged, got {impact.affected_tests}"
        )
        assert impact.affected_tests == [], (
            f"expected empty affected_tests when only unused fixture + mid-file string removed, got {impact.affected_tests}"
        )

    @pytest.mark.parametrize(
        argnames="edit_direction",
        argvalues=[
            pytest.param("delete", id="delete-only-mid-file-string"),
            pytest.param("add", id="add-only-mid-file-string"),
        ],
    )
    def test_conftest_only_mid_file_bare_string_change_returns_empty_sets(
        self,
        git_repo: Path,
        edit_direction: str,
    ) -> None:
        """Adding or removing only a mid-file bare string in conftest returns empty modified sets."""
        source_with_string = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def kept_fixture():
                return "kept"


            \"\"\"Windows-specific fixtures\"\"\"


            @pytest.fixture()
            def second_fixture():
                return "second"
        """)
        source_without_string = source_with_string.replace('"""Windows-specific fixtures"""\n\n\n', "")

        old_source = source_with_string if edit_direction == "delete" else source_without_string
        new_source = source_without_string if edit_direction == "delete" else source_with_string

        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == (set(), set()), (
            f"conftest edit ({edit_direction}) touching only a mid-file bare string must return empty sets, "
            f"got {modified_items}"
        )

    def test_leading_module_docstring_still_structural_when_strip_docstrings_false(self) -> None:
        """Leading docstring at body[0] remains structural when strip_docstrings=False, including shift from body[1]."""
        with_leading_doc = textwrap.dedent("""\
            \"\"\"Leading module docstring.\"\"\"
            import pytest
        """)
        without_leading_doc = "import pytest\n"

        assert (
            _has_structural_module_level_change(
                old_tree=ast.parse(source=with_leading_doc),
                new_tree=ast.parse(source=without_leading_doc),
                strip_docstrings=False,
            )
            is True
        ), "deleting body[0] module docstring must be structural when strip_docstrings=False"
        assert (
            _has_structural_module_level_change(
                old_tree=ast.parse(source=with_leading_doc),
                new_tree=ast.parse(source=without_leading_doc),
                strip_docstrings=True,
            )
            is False
        ), "deleting body[0] module docstring must be ignored when strip_docstrings=True"

        two_bare_strings = textwrap.dedent("""\
            \"\"\"First docstring.\"\"\"
            \"\"\"Second bare string.\"\"\"
            import pytest
        """)
        shifted_leading_string = textwrap.dedent("""\
            \"\"\"Second bare string.\"\"\"
            import pytest
        """)

        assert (
            _has_structural_module_level_change(
                old_tree=ast.parse(source=two_bare_strings),
                new_tree=ast.parse(source=shifted_leading_string),
                strip_docstrings=False,
            )
            is True
        ), "deleting body[0] when body[1] is a bare string changes __doc__ and must be structural"

    def test_statement_skeleton_and_definition_order_ignore_mid_file_strings_not_calls(self) -> None:
        """_statement_skeleton and _definition_order_preserved ignore mid-file bare strings but keep calls."""
        base_source = textwrap.dedent("""\
            \"\"\"Module docstring.\"\"\"
            import pytest


            def alpha():
                return 1


            \"\"\"Mid-file section comment\"\"\"


            register_side_effect()


            def beta():
                return 2
        """)
        without_mid_string = base_source.replace('"""Mid-file section comment"""\n\n\n', "")
        reordered_past_call = textwrap.dedent("""\
            \"\"\"Module docstring.\"\"\"
            import pytest


            def alpha():
                return 1


            def beta():
                return 2


            register_side_effect()
        """)

        base_body = ast.parse(source=base_source).body
        base_nodes = _build_unambiguous_definition_nodes(body=base_body)
        without_body = ast.parse(source=without_mid_string).body
        without_nodes = _build_unambiguous_definition_nodes(body=without_body)
        reordered_body = ast.parse(source=reordered_past_call).body
        reordered_nodes = _build_unambiguous_definition_nodes(body=reordered_body)

        skeleton_keep_doc = _statement_skeleton(
            body=base_body,
            definition_nodes=base_nodes,
            strip_docstrings=False,
        )
        skeleton_strip_doc = _statement_skeleton(
            body=base_body,
            definition_nodes=base_nodes,
            strip_docstrings=True,
        )

        call_dump = ast.dump(node=ast.parse(source="register_side_effect()\n").body[0], include_attributes=False)
        mid_string_dump = ast.dump(
            node=ast.parse(source='"""Mid-file section comment"""\n').body[0],
            include_attributes=False,
        )
        leading_doc_dump = ast.dump(
            node=ast.parse(source='"""Module docstring."""\n').body[0],
            include_attributes=False,
        )

        assert ("other", mid_string_dump) not in skeleton_keep_doc, (
            f"mid-file bare string must be omitted from skeleton even when strip_docstrings=False: {skeleton_keep_doc}"
        )
        assert ("other", leading_doc_dump) in skeleton_keep_doc, (
            f"leading docstring must remain in skeleton when strip_docstrings=False: {skeleton_keep_doc}"
        )
        assert ("other", leading_doc_dump) not in skeleton_strip_doc, (
            f"leading docstring must be omitted from skeleton when strip_docstrings=True: {skeleton_strip_doc}"
        )
        assert ("other", call_dump) in skeleton_keep_doc and ("other", call_dump) in skeleton_strip_doc, (
            f"executable call expression must never be omitted from skeleton: {skeleton_strip_doc}"
        )

        assert (
            _definition_order_preserved(
                old_body=base_body,
                new_body=without_body,
                old_nodes=base_nodes,
                new_nodes=without_nodes,
                strip_docstrings=False,
            )
            is True
        ), "removing a mid-file bare string must preserve definition order"
        assert (
            _definition_order_preserved(
                old_body=base_body,
                new_body=reordered_body,
                old_nodes=base_nodes,
                new_nodes=reordered_nodes,
                strip_docstrings=True,
            )
            is False
        ), "moving beta() before executable call register_side_effect() must fail definition order check"


class TestLocalModeAddedRemovedFileStatusInference:
    """Regression tests for #6631 / #6587 local-mode file status inference from diffs."""

    @pytest.mark.parametrize(
        argnames=("diff_content", "expected_status"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    diff --git a/utilities/new_mod.py b/utilities/new_mod.py
                    --- /dev/null
                    +++ b/utilities/new_mod.py
                    @@ -0,0 +1,2 @@
                    +def helper():
                    +    return 1
                """),
                "added",
                id="pre-hunk-old-dev-null",
            ),
            pytest.param(
                textwrap.dedent("""\
                    diff --git a/utilities/new_mod.py b/utilities/new_mod.py
                    new file mode 100644
                    index 0000000..1111111
                    @@ -0,0 +1,2 @@
                    +def helper():
                    +    return 1
                """),
                "added",
                id="pre-hunk-new-file-mode",
            ),
            pytest.param(
                textwrap.dedent("""\
                    diff --git a/utilities/old_mod.py b/utilities/old_mod.py
                    --- a/utilities/old_mod.py
                    +++ /dev/null
                    @@ -1,2 +0,0 @@
                    -def helper():
                    -    return 1
                """),
                "removed",
                id="pre-hunk-new-dev-null",
            ),
            pytest.param(
                textwrap.dedent("""\
                    diff --git a/utilities/old_mod.py b/utilities/old_mod.py
                    deleted file mode 100644
                    index 1111111..0000000
                    @@ -1,2 +0,0 @@
                    -def helper():
                    -    return 1
                """),
                "removed",
                id="pre-hunk-deleted-file-mode",
            ),
            pytest.param(
                textwrap.dedent("""\
                    diff --git a/utilities/mod.py b/utilities/mod.py
                    --- a/utilities/mod.py
                    +++ b/utilities/mod.py
                    @@ -1,3 +1,5 @@
                     DIFF_TEXT = \"\"\"
                    +--- /dev/null
                    ++++ /dev/null
                     \"\"\"
                """),
                None,
                id="spoofed-dev-null-lines-inside-hunk-with-plus",
            ),
            pytest.param(
                textwrap.dedent("""\
                    diff --git a/utilities/mod.py b/utilities/mod.py
                    --- a/utilities/mod.py
                    +++ b/utilities/mod.py
                    @@ -1,3 +1,3 @@
                    --- /dev/null
                    +++ /dev/null
                    new file mode 100644
                    deleted file mode 100644
                """),
                None,
                id="spoofed-bare-headers-inside-hunk",
            ),
        ],
    )
    def test_infer_file_status_from_diff(
        self,
        diff_content: str,
        expected_status: str | None,
    ) -> None:
        """_infer_file_status_from_diff inspects only pre-hunk headers and ignores hunk lines."""
        inferred = _infer_file_status_from_diff(diff_content=diff_content)
        assert inferred == expected_status, f"expected inferred file status {expected_status!r}, got {inferred!r}"

    def test_local_mode_added_module_with_docstring_classified_as_new(
        self,
        git_repo: Path,
    ) -> None:
        """Local-mode added module with module docstring + functions classifies all symbols as new."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/conftest.py": textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def base_fixture():
                        return "base"
                """),
                "tests/test_smoke.py": textwrap.dedent("""\
                    import pytest


                    @pytest.mark.smoke
                    def test_smoke():
                        assert True
                """),
            },
            message="base",
        )
        new_module_source = textwrap.dedent("""\
            \"\"\"Brand-new utility module docstring.\"\"\"


            def helper_alpha() -> int:
                return 1


            def helper_beta() -> int:
                return 2
        """)
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/new_module.py": new_module_source},
            message="add new_module",
        )
        new_module_path = feature_paths["utilities/new_module.py"].resolve()

        classification = _extract_modified_symbols(
            file_path=new_module_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=None,
            allow_docstring_stripping=False,
        )

        assert classification is not None, "local-mode added module must produce a SymbolClassification"
        assert classification.modified_symbols == set(), (
            f"added module must have empty modified_symbols, got {classification.modified_symbols}"
        )
        assert classification.new_symbols == {"helper_alpha", "helper_beta"}, (
            f"added module must classify its functions as new_symbols, got {classification.new_symbols}"
        )
        assert classification.has_runtime_docstring_change is False, (
            "added module docstring must not be treated as a runtime docstring change"
        )

        conftest_path = base_paths["tests/conftest.py"].resolve()
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        node_id = "tests/test_smoke.py::test_smoke"
        analyzer.conftest_symbol_imports = {conftest_path: {new_module_path: {"helper_alpha"}}}
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_smoke.py"].resolve(),
                test_name="test_smoke",
                node_id=node_id,
                dependencies={conftest_path, new_module_path},
                fixtures=set(),
            )
        }

        impact = analyzer.analyze_impact(changed_files=[new_module_path])

        assert impact.should_run_tests is False, (
            f"newly added module imported via conftest must not flag smoke test, got {impact.affected_tests}"
        )
        assert impact.affected_tests == [], (
            f"expected no affected smoke tests for newly added module, got {impact.affected_tests}"
        )

    def test_local_mode_added_module_with_docstring_does_not_trigger_opaque_import_fallback(
        self,
        git_repo: Path,
    ) -> None:
        """Local-mode added module with module docstring + functions must not trigger opaque-import fallback."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/conftest.py": textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def base_fixture():
                        return "base"
                """),
                "tests/test_smoke.py": textwrap.dedent("""\
                    import pytest


                    @pytest.mark.smoke
                    def test_smoke():
                        assert True
                """),
            },
            message="base",
        )
        new_module_source = textwrap.dedent("""\
            \"\"\"Brand-new utility module docstring.\"\"\"


            def helper_alpha() -> int:
                return 1


            def helper_beta() -> int:
                return 2
        """)
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/new_module.py": new_module_source},
            message="add new_module",
        )
        new_module_path = feature_paths["utilities/new_module.py"].resolve()

        conftest_path = base_paths["tests/conftest.py"].resolve()
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        node_id = "tests/test_smoke.py::test_smoke"
        analyzer.conftest_opaque_deps = {conftest_path: {new_module_path}}
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_smoke.py"].resolve(),
                test_name="test_smoke",
                node_id=node_id,
                dependencies={conftest_path, new_module_path},
                fixtures=set(),
            )
        }

        impact = analyzer.analyze_impact(changed_files=[new_module_path])

        assert impact.should_run_tests is False, (
            f"newly added module must not trigger opaque-import fallback on smoke test, got {impact.affected_tests}"
        )
        assert impact.affected_tests == [], (
            f"expected no affected smoke tests for newly added module, got {impact.affected_tests}"
        )


class TestIntraModuleCallersAndStaticPytestPlugins:
    """Regression tests for #6727 intra-module caller expansion and static pytest_plugins indexing."""

    def test_expand_intra_module_callers_direct_and_transitive(self) -> None:
        """Modifying get_machine_platform expands to direct and transitive same-module callers only."""
        module_source = textwrap.dedent("""\
            def get_machine_platform() -> str:
                return "amd64"


            def download_file_from_cluster() -> str:
                return get_machine_platform()


            def fetch_virtctl_binary() -> str:
                return download_file_from_cluster()


            def unrelated_helper() -> int:
                return 42
        """)
        parsed_module = ast.parse(source=module_source)

        expanded_symbols, updated_members = _expand_intra_module_callers(
            new_module=parsed_module,
            modified_symbols={"get_machine_platform"},
            excluded_symbols=set(),
            modified_members={},
            class_members_map={},
            allow_member_narrowing=True,
        )

        assert expanded_symbols == {
            "get_machine_platform",
            "download_file_from_cluster",
            "fetch_virtctl_binary",
        }, f"expected direct and transitive callers expanded without unrelated_helper, got {expanded_symbols}"
        assert updated_members == {}, f"expected empty modified_members, got {updated_members}"

    def test_expand_intra_module_callers_respects_parameter_and_assignment_shadowing(self) -> None:
        """Functions shadowing get_machine_platform via parameter or local assignment are not expanded."""
        module_source = textwrap.dedent("""\
            def get_machine_platform() -> str:
                return "amd64"


            def shadowed_by_param(get_machine_platform) -> str:
                return get_machine_platform()


            def shadowed_by_local_assign() -> str:
                get_machine_platform = lambda: "local"
                return get_machine_platform()


            def download_file_from_cluster() -> str:
                return get_machine_platform()
        """)
        parsed_module = ast.parse(source=module_source)

        expanded_symbols, _ = _expand_intra_module_callers(
            new_module=parsed_module,
            modified_symbols={"get_machine_platform"},
            excluded_symbols=set(),
            modified_members={},
            class_members_map={},
            allow_member_narrowing=True,
        )

        assert expanded_symbols == {"get_machine_platform", "download_file_from_cluster"}, (
            f"shadowed_by_param and shadowed_by_local_assign must not be expanded, got {expanded_symbols}"
        )

    def test_expand_intra_module_callers_does_not_promote_new_symbols(self, git_repo: Path) -> None:
        """Newly added callers remain in new_symbols and are never promoted into modified_symbols."""
        old_source = textwrap.dedent("""\
            def get_machine_platform() -> str:
                return "amd64"


            def download_file_from_cluster() -> str:
                return get_machine_platform()
        """)
        new_source = textwrap.dedent("""\
            def get_machine_platform() -> str:
                return "arm64"


            def download_file_from_cluster() -> str:
                return get_machine_platform()


            def newly_added_caller() -> str:
                return get_machine_platform()
        """)

        direct_expanded, _ = _expand_intra_module_callers(
            new_module=ast.parse(source=new_source),
            modified_symbols={"get_machine_platform"},
            excluded_symbols={"newly_added_caller"},
            modified_members={},
            class_members_map={},
            allow_member_narrowing=True,
        )
        assert direct_expanded == {"get_machine_platform", "download_file_from_cluster"}, (
            f"excluded symbol newly_added_caller must not be promoted, got {direct_expanded}"
        )

        commit_repo_files(repo_path=git_repo, files={"utilities/infra.py": old_source}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/infra.py": new_source},
            message="update platform and add caller",
        )

        classification = _extract_modified_symbols(
            file_path=feature_paths["utilities/infra.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, "expected SymbolClassification for utilities/infra.py"
        assert classification.modified_symbols == {"get_machine_platform", "download_file_from_cluster"}, (
            f"modified_symbols must expand existing caller without promoting new_symbols, got {classification.modified_symbols}"
        )
        assert classification.new_symbols == {"newly_added_caller"}, (
            f"newly_added_caller must remain in new_symbols, got {classification.new_symbols}"
        )

    def test_reformatted_import_does_not_seed_caller_expansion_for_unchanged_binding(
        self,
        git_repo: Path,
    ) -> None:
        """Replacing an adjacent import name does not treat unchanged AMD_64 as modified or expand its callers."""
        old_source = textwrap.dedent("""\
            from mod import AMD_64, X86_64


            def uses_amd() -> str:
                return AMD_64


            def unrelated() -> int:
                return 1
        """)
        new_source = textwrap.dedent("""\
            from mod import AMD_64, ARM_64


            def uses_amd() -> str:
                return AMD_64


            def unrelated() -> int:
                return 1
        """)

        commit_repo_files(repo_path=git_repo, files={"utilities/arch.py": old_source}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/arch.py": new_source},
            message="swap X86_64 import for ARM_64",
        )

        classification = _extract_modified_symbols(
            file_path=feature_paths["utilities/arch.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, "expected SymbolClassification for utilities/arch.py"
        assert "AMD_64" not in classification.modified_symbols, (
            f"unchanged re-imported AMD_64 must not be in modified_symbols, got {classification.modified_symbols}"
        )
        assert "uses_amd" not in classification.modified_symbols, (
            f"caller of unchanged AMD_64 must not be expanded into modified_symbols, got {classification.modified_symbols}"
        )
        assert "X86_64" in classification.modified_symbols, (
            f"removed import X86_64 must remain in modified_symbols, got {classification.modified_symbols}"
        )

    def test_discover_static_pytest_plugin_paths_resolves_nested_and_skips_dynamic(
        self,
        tmp_path: Path,
    ) -> None:
        """_discover_static_pytest_plugin_paths resolves static in-repo plugins transitively and skips dynamic ones."""
        root_conftest = tmp_path / "conftest.py"
        binaries_plugin = tmp_path / "tests" / "fixtures" / "cluster" / "binaries.py"
        nested_package_init = tmp_path / "tests" / "fixtures" / "cluster" / "nested" / "__init__.py"
        dynamic_conftest = tmp_path / "tests" / "conftest.py"

        for file_path, content in (
            (root_conftest, 'pytest_plugins = ["tests.fixtures.cluster.binaries", "nonexistent.plugin"]\n'),
            (binaries_plugin, 'pytest_plugins = ["tests.fixtures.cluster.nested"]\n'),
            (nested_package_init, "# nested plugin package\n"),
            (dynamic_conftest, "pytest_plugins = load_dynamic_plugins()\n"),
        ):
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(data=content, encoding="utf-8")

        discovered = _discover_static_pytest_plugin_paths(conftest_path=root_conftest, repo_root=tmp_path)
        assert discovered == {binaries_plugin.resolve(), nested_package_init.resolve()}, (
            f"expected static plugin module and nested package __init__.py, got {discovered}"
        )

        dynamic_discovered = _discover_static_pytest_plugin_paths(conftest_path=dynamic_conftest, repo_root=tmp_path)
        assert dynamic_discovered == set(), f"dynamic pytest_plugins must return empty set, got {dynamic_discovered}"

    def test_static_pytest_plugins_autouse_chain_flags_smoke_test_on_intra_module_edit(
        self,
        git_repo: Path,
    ) -> None:
        """Modifying utilities/infra.py::get_machine_platform flags smoke test via static pytest_plugins autouse chain."""
        root_conftest = 'pytest_plugins = ["tests.fixtures.cluster.binaries"]\n'
        binaries_plugin = textwrap.dedent("""\
            import pytest
            from utilities.infra import download_file_from_cluster


            @pytest.fixture(scope="session")
            def virtctl_binary() -> str:
                return download_file_from_cluster()


            @pytest.fixture(scope="session", autouse=True)
            def bin_directory_to_os_path(virtctl_binary: str) -> str:
                return virtctl_binary
        """)
        base_infra = textwrap.dedent("""\
            def get_machine_platform() -> str:
                return "amd64"


            def download_file_from_cluster() -> str:
                return get_machine_platform()
        """)
        head_infra = base_infra.replace('"amd64"', '"arm64"', 1)
        smoke_test = textwrap.dedent("""\
            import pytest


            @pytest.mark.smoke
            def test_smoke() -> None:
                assert True
        """)

        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_conftest,
                "tests/fixtures/cluster/binaries.py": binaries_plugin,
                "utilities/infra.py": base_infra,
                "tests/test_smoke.py": smoke_test,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/infra.py": head_infra},
            message="update get_machine_platform",
        )

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        node_id = "tests/test_smoke.py::test_smoke"
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_smoke.py"].resolve(),
                test_name="test_smoke",
                node_id=node_id,
                dependencies=set(),
                fixtures=set(),
            )
        }
        analyzer.analyze_dependencies()

        binaries_resolved = base_paths["tests/fixtures/cluster/binaries.py"].resolve()
        assert binaries_resolved in analyzer.plugin_files, (
            f"static pytest_plugins file must be discovered in analyzer.plugin_files, got {analyzer.plugin_files}"
        )
        assert "bin_directory_to_os_path" in analyzer.marked_tests[node_id].fixtures, (
            f"autouse fixture from static pytest_plugins must be attached to smoke test, "
            f"got {analyzer.marked_tests[node_id].fixtures}"
        )

        impact = analyzer.analyze_impact(changed_files=[feature_paths["utilities/infra.py"].resolve()])

        assert impact.should_run_tests is True, (
            "modifying get_machine_platform must flag smoke test via autouse -> virtctl_binary -> "
            "download_file_from_cluster -> get_machine_platform"
        )
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert affected_node_ids == {node_id}, (
            f"expected smoke test {node_id!r} to be flagged, got {impact.affected_tests}"
        )

    def test_editing_unused_fixture_in_pytest_plugins_does_not_flag_smoke_test(
        self,
        git_repo: Path,
    ) -> None:
        """Editing an unused fixture in a static pytest_plugins file does not flag unrelated smoke tests."""
        root_conftest = 'pytest_plugins = ["tests.fixtures.upgrade.resources"]\n'
        base_upgrade_plugin = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def unused_upgrade_resource() -> str:
                return "v1"


            @pytest.fixture()
            def other_upgrade_resource() -> str:
                return "shared"
        """)
        head_upgrade_plugin = base_upgrade_plugin.replace('"v1"', '"v2"', 1)
        smoke_test = textwrap.dedent("""\
            import pytest


            @pytest.mark.smoke
            def test_smoke() -> None:
                assert True
        """)

        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_conftest,
                "tests/fixtures/upgrade/resources.py": base_upgrade_plugin,
                "tests/test_smoke.py": smoke_test,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/fixtures/upgrade/resources.py": head_upgrade_plugin},
            message="edit unused upgrade fixture",
        )

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        node_id = "tests/test_smoke.py::test_smoke"
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_smoke.py"].resolve(),
                test_name="test_smoke",
                node_id=node_id,
                dependencies=set(),
                fixtures=set(),
            )
        }
        analyzer.analyze_dependencies()

        upgrade_plugin_resolved = feature_paths["tests/fixtures/upgrade/resources.py"].resolve()
        assert upgrade_plugin_resolved in analyzer.plugin_files, (
            f"upgrade plugin must be indexed in analyzer.plugin_files, got {analyzer.plugin_files}"
        )

        impact = analyzer.analyze_impact(changed_files=[upgrade_plugin_resolved])

        assert impact.should_run_tests is False, (
            f"editing unused fixture in pytest_plugins file must not flag smoke test, got {impact.affected_tests}"
        )
        assert impact.affected_tests == [], (
            f"expected empty affected_tests for unused pytest_plugins fixture edit, got {impact.affected_tests}"
        )


class TestAddedFileSafeUnsafeLinesAndConftestInference:
    """Regression tests for added-file safe/unsafe line classification and local-mode conftest status inference."""

    def test_added_file_safe_statements_have_no_unattributed_changes(self, git_repo: Path) -> None:
        """Brand-new file with non-star imports, TYPE_CHECKING block, comments, bare strings, and blanks stays safe."""
        commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/test_smoke.py": "import pytest\n\n@pytest.mark.smoke\ndef test_smoke() -> None:\n    assert True\n"
            },
            message="base",
        )
        added_source = textwrap.dedent("""\
            \"\"\"Leading module docstring.\"\"\"

            import os
            from pathlib import Path
            from typing import TYPE_CHECKING

            if TYPE_CHECKING:
                from typing import Any
                pass

            # Standalone comment line
            "Non-leading bare string literal"


            def safe_helper() -> str:
                return str(Path(os.getcwd()))
        """)
        parsed_added = ast.parse(source=added_source)

        for statement in parsed_added.body[:-1]:
            assert _is_safe_added_statement(statement=statement) is True, (
                f"expected non-executable added statement {ast.dump(node=statement)} to be safe"
            )

        safe_lines, unsafe_lines = _added_file_safe_and_unsafe_lines(module=parsed_added)
        assert unsafe_lines == set(), f"expected no unsafe lines in safe added file, got {unsafe_lines}"
        assert safe_lines, "expected safe_lines to include imports, TYPE_CHECKING, and bare string statements"

        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/safe_added.py": added_source},
            message="add safe_added module",
        )
        classification = _extract_modified_symbols(
            file_path=feature_paths["utilities/safe_added.py"].resolve(),
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=None,
        )

        assert classification is not None, "safe newly added module must return a SymbolClassification"
        assert classification.modified_symbols == set(), (
            f"newly added module must have empty modified_symbols, got {classification.modified_symbols}"
        )
        assert classification.new_symbols == {"safe_helper"}, (
            f"newly added module must classify safe_helper as new, got {classification.new_symbols}"
        )
        assert classification.has_unattributed_changes is False, (
            "safe added module with imports, TYPE_CHECKING, comments, bare strings, and blanks must not be unattributed"
        )

    def test_added_file_star_import_stays_conservative_and_flags_opaque_conftest(self, git_repo: Path) -> None:
        """Brand-new file containing a star import stays conservative and flags opaque conftest consumers."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/conftest.py": textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def base_fixture() -> str:
                        return "base"
                """),
                "tests/test_smoke.py": textwrap.dedent("""\
                    import pytest


                    @pytest.mark.smoke
                    def test_smoke() -> None:
                        assert True
                """),
            },
            message="base",
        )
        star_added_source = textwrap.dedent("""\
            from mod import *


            def helper_fn() -> int:
                return 1
        """)
        parsed_star = ast.parse(source=star_added_source)
        assert _is_safe_added_statement(statement=parsed_star.body[0]) is False, (
            "star import statement must never be classified as a safe added statement"
        )
        safe_lines, unsafe_lines = _added_file_safe_and_unsafe_lines(module=parsed_star)
        assert 1 in unsafe_lines and 1 not in safe_lines, (
            f"star import line 1 must be in unsafe_lines and excluded from safe_lines, "
            f"got safe={safe_lines}, unsafe={unsafe_lines}"
        )

        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/star_added.py": star_added_source},
            message="add star_added module",
        )
        star_module_path = feature_paths["utilities/star_added.py"].resolve()
        classification = _extract_modified_symbols(
            file_path=star_module_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=None,
        )
        assert classification is None or classification.has_unattributed_changes is True, (
            f"newly added file with star import must stay conservative (None or unattributed), got {classification}"
        )

        conftest_path = base_paths["tests/conftest.py"].resolve()
        node_id = "tests/test_smoke.py::test_smoke"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.conftest_opaque_deps = {conftest_path: {star_module_path}}
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_smoke.py"].resolve(),
                test_name="test_smoke",
                node_id=node_id,
                dependencies={conftest_path, star_module_path},
                fixtures=set(),
            )
        }

        impact = analyzer.analyze_impact(changed_files=[star_module_path])
        assert impact.should_run_tests is True, (
            "opaque conftest import of newly added file with star import must flag smoke test"
        )
        assert {entry["node_id"] for entry in impact.affected_tests} == {node_id}, (
            f"expected smoke test {node_id!r} to be flagged, got {impact.affected_tests}"
        )

    @pytest.mark.parametrize(
        argnames="added_source",
        argvalues=[
            pytest.param("setup()\n\ndef helper() -> int:\n    return 1\n", id="module-level-call"),
            pytest.param('"""doc"""; setup()\n\ndef helper() -> int:\n    return 1\n', id="semicolon-docstring-call"),
            pytest.param("import os; setup()\n\ndef helper() -> int:\n    return 1\n", id="semicolon-import-call"),
            pytest.param(
                textwrap.dedent("""\
                    from typing import TYPE_CHECKING

                    if TYPE_CHECKING:
                        import os
                    else:
                        setup()


                    def helper() -> int:
                        return 1
                """),
                id="type-checking-with-else-call",
            ),
        ],
    )
    def test_added_file_unsafe_statements_fail_closed(self, git_repo: Path, added_source: str) -> None:
        """Added files with executable module-level code, semicolon-joined calls, or TYPE_CHECKING else return None."""
        parsed_module = ast.parse(source=added_source)
        safe_lines, unsafe_lines = _added_file_safe_and_unsafe_lines(module=parsed_module)
        assert unsafe_lines, f"expected non-empty unsafe_lines for unsafe added module, got safe={safe_lines}"
        assert safe_lines.isdisjoint(unsafe_lines), (
            f"safe_lines and unsafe_lines must be disjoint, got safe={safe_lines}, unsafe={unsafe_lines}"
        )

        commit_repo_files(repo_path=git_repo, files={"utilities/base.py": "BASE = 1\n"}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/unsafe_added.py": added_source},
            message="add unsafe_added module",
        )

        classification = _extract_modified_symbols(
            file_path=feature_paths["utilities/unsafe_added.py"].resolve(),
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=None,
        )
        assert classification is None, (
            f"added file with unsafe module-level statement must fail closed (return None), got {classification}"
        )

    def test_local_mode_inferred_added_status_in_extract_modified_items_from_conftest(self, git_repo: Path) -> None:
        """Local-mode _extract_modified_items_from_conftest infers 'added' status and flags only ancestor overrides."""
        commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def parent_fixture() -> str:
                        return "parent"
                """),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={
                "tests/safe_sub/conftest.py": textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def child_only_fixture() -> str:
                        return "child"
                """),
                "tests/override_sub/conftest.py": textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def parent_fixture() -> str:
                        return "overridden"
                """),
            },
            message="add child conftests",
        )

        safe_fixtures, safe_functions = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/safe_sub/conftest.py"].resolve(),
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=None,
        )
        assert (safe_fixtures, safe_functions) == (set(), set()), (
            f"added non-overriding child conftest must return (set(), set()), got {(safe_fixtures, safe_functions)}"
        )

        override_fixtures, override_functions = _extract_modified_items_from_conftest(
            changed_file=feature_paths["tests/override_sub/conftest.py"].resolve(),
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=None,
        )
        assert override_fixtures == {"parent_fixture"}, (
            f"added child conftest overriding parent_fixture must return it, got {override_fixtures}"
        )
        assert override_functions == set(), (
            f"added overriding conftest must have empty modified_functions, got {override_functions}"
        )

    def test_local_mode_inferred_removed_status_in_extract_modified_items_from_conftest(self, git_repo: Path) -> None:
        """Local-mode _extract_modified_items_from_conftest infers 'removed' status and propagates base items."""
        commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/sub/conftest.py": textwrap.dedent("""\
                    import pytest


                    def sub_helper() -> str:
                        return "helper"


                    @pytest.fixture()
                    def sub_fixture() -> str:
                        return sub_helper()
                """),
            },
            message="base",
        )
        removed_conftest = remove_repo_file_on_branch(
            repo_path=git_repo,
            relative_path="tests/sub/conftest.py",
            message="remove sub conftest",
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=removed_conftest.resolve(),
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            file_status=None,
        )
        assert modified_fixtures == {"sub_fixture"}, (
            f"removed conftest must propagate base fixture sub_fixture, got {modified_fixtures}"
        )
        assert modified_functions == {"sub_helper", "pytest"}, (
            f"removed conftest must propagate base helper sub_helper and referenced import pytest, "
            f"got {modified_functions}"
        )


class TestStaticPluginConsumersDeletedAndSelfOverride:
    """Regression tests for #6727 Round 1 static pytest_plugins consumer, deletion, and self-override fixes."""

    def test_editing_used_fixture_in_static_pytest_plugins_flags_smoke_test(self, git_repo: Path) -> None:
        """Editing a fixture used by a smoke test in a static pytest_plugins module flags that smoke test."""
        root_conftest = 'pytest_plugins = ["tests.fixtures.cluster.shared"]\n'
        base_plugin = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def shared_cluster_resource() -> str:
                return "v1"
        """)
        head_plugin = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def shared_cluster_resource() -> str:
                return "v2"
        """)
        smoke_test = textwrap.dedent("""\
            import pytest


            @pytest.mark.smoke
            def test_uses_plugin_fixture(shared_cluster_resource: str) -> None:
                assert shared_cluster_resource
        """)

        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_conftest,
                "tests/fixtures/cluster/shared.py": base_plugin,
                "tests/test_smoke.py": smoke_test,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/fixtures/cluster/shared.py": head_plugin},
            message="edit used plugin fixture",
        )

        node_id = "tests/test_smoke.py::test_uses_plugin_fixture"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_smoke.py"].resolve(),
                test_name="test_uses_plugin_fixture",
                node_id=node_id,
                dependencies=set(),
                fixtures={"shared_cluster_resource"},
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[feature_paths["tests/fixtures/cluster/shared.py"].resolve()])
        assert impact.should_run_tests is True, "editing a used fixture in static pytest_plugins must flag smoke test"
        assert {entry["node_id"] for entry in impact.affected_tests} == {node_id}, (
            f"expected {node_id!r} to be flagged, got {impact.affected_tests}"
        )

    def test_editing_internal_helper_in_static_plugin_flags_direct_opaque_and_transitive_consumers(
        self,
        git_repo: Path,
    ) -> None:
        """Editing _inner_helper called by public_helper in a plugin flags direct, opaque, and transitive consumers."""
        root_conftest = 'pytest_plugins = ["tests.fixtures.cluster.shared"]\n'
        base_plugin = textwrap.dedent("""\
            import pytest


            def _inner_helper() -> str:
                return "v1"


            def public_helper() -> str:
                return _inner_helper()


            @pytest.fixture()
            def unused_plugin_fixture() -> str:
                return "unused"
        """)
        head_plugin = textwrap.dedent("""\
            import pytest


            def _inner_helper() -> str:
                return "v2"


            def public_helper() -> str:
                return _inner_helper()


            @pytest.fixture()
            def unused_plugin_fixture() -> str:
                return "unused"
        """)
        utils_consumer = textwrap.dedent("""\
            from tests.fixtures.cluster.shared import public_helper


            def run_via_utils() -> str:
                return public_helper()
        """)
        direct_test = textwrap.dedent("""\
            import pytest
            from tests.fixtures.cluster.shared import public_helper


            @pytest.mark.smoke
            def test_direct_import() -> None:
                assert public_helper()
        """)
        opaque_test = textwrap.dedent("""\
            import pytest
            import tests.fixtures.cluster.shared


            @pytest.mark.smoke
            def test_opaque_import() -> None:
                assert tests.fixtures.cluster.shared.public_helper()
        """)
        transitive_test = textwrap.dedent("""\
            import pytest
            from tests.utils_consumer import run_via_utils


            @pytest.mark.smoke
            def test_transitive_import() -> None:
                assert run_via_utils()
        """)
        unrelated_test = textwrap.dedent("""\
            import pytest


            @pytest.mark.smoke
            def test_unrelated() -> None:
                assert True
        """)

        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_conftest,
                "tests/fixtures/cluster/shared.py": base_plugin,
                "tests/utils_consumer.py": utils_consumer,
                "tests/test_direct.py": direct_test,
                "tests/test_opaque.py": opaque_test,
                "tests/test_transitive.py": transitive_test,
                "tests/test_unrelated.py": unrelated_test,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/fixtures/cluster/shared.py": head_plugin},
            message="edit _inner_helper in plugin",
        )
        plugin_path = feature_paths["tests/fixtures/cluster/shared.py"].resolve()

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=plugin_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            declaring_conftests=[base_paths["conftest.py"].resolve()],
        )
        assert modified_fixtures == set(), f"no fixtures were modified, got {modified_fixtures}"
        assert modified_functions == {"_inner_helper", "public_helper"}, (
            f"intra-module expansion inside plugin must include public_helper caller, got {modified_functions}"
        )

        direct_node = "tests/test_direct.py::test_direct_import"
        opaque_node = "tests/test_opaque.py::test_opaque_import"
        transitive_node = "tests/test_transitive.py::test_transitive_import"
        unrelated_node = "tests/test_unrelated.py::test_unrelated"

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            direct_node: MarkedTest(
                file_path=base_paths["tests/test_direct.py"].resolve(),
                test_name="test_direct_import",
                node_id=direct_node,
            ),
            opaque_node: MarkedTest(
                file_path=base_paths["tests/test_opaque.py"].resolve(),
                test_name="test_opaque_import",
                node_id=opaque_node,
            ),
            transitive_node: MarkedTest(
                file_path=base_paths["tests/test_transitive.py"].resolve(),
                test_name="test_transitive_import",
                node_id=transitive_node,
            ),
            unrelated_node: MarkedTest(
                file_path=base_paths["tests/test_unrelated.py"].resolve(),
                test_name="test_unrelated",
                node_id=unrelated_node,
            ),
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[plugin_path])
        affected_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert affected_ids == {direct_node, opaque_node, transitive_node}, (
            f"direct, opaque, and transitive plugin helper consumers must be flagged (and unrelated excluded), "
            f"got {affected_ids}"
        )

    def test_deleting_declared_pytest_plugins_module_flags_in_scope_tests_only(self, git_repo: Path) -> None:
        """Deleting an in-repo pytest_plugins module still listed in conftest.py flags tests in that conftest scope."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/sub/conftest.py": 'pytest_plugins = ["tests.fixtures.deleted_mod"]\n',
                "tests/fixtures/deleted_mod.py": textwrap.dedent("""\
                    import pytest


                    @pytest.fixture()
                    def deleted_fixture() -> str:
                        return "deleted"
                """),
                "tests/sub/test_in_scope.py": textwrap.dedent("""\
                    import pytest


                    @pytest.mark.smoke
                    def test_in_scope() -> None:
                        assert True
                """),
                "tests/other/test_out_of_scope.py": textwrap.dedent("""\
                    import pytest


                    @pytest.mark.smoke
                    def test_out_of_scope() -> None:
                        assert True
                """),
            },
            message="base",
        )
        deleted_plugin_path = remove_repo_file_on_branch(
            repo_path=git_repo,
            relative_path="tests/fixtures/deleted_mod.py",
            message="delete declared plugin module",
        ).resolve()

        in_scope_node = "tests/sub/test_in_scope.py::test_in_scope"
        out_of_scope_node = "tests/other/test_out_of_scope.py::test_out_of_scope"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            in_scope_node: MarkedTest(
                file_path=base_paths["tests/sub/test_in_scope.py"].resolve(),
                test_name="test_in_scope",
                node_id=in_scope_node,
            ),
            out_of_scope_node: MarkedTest(
                file_path=base_paths["tests/other/test_out_of_scope.py"].resolve(),
                test_name="test_out_of_scope",
                node_id=out_of_scope_node,
            ),
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[deleted_plugin_path])
        affected_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert affected_ids == {in_scope_node}, (
            f"deleting a declared pytest_plugins module must flag only tests in its declaring conftest scope, "
            f"got {impact.affected_tests}"
        )
        assert any("missing pytest_plugins module" in dep for dep in impact.affected_tests[0]["dependencies"]), (
            f"expected missing pytest_plugins module reason, got {impact.affected_tests[0]['dependencies']}"
        )

    def test_adding_unused_fixture_to_root_pytest_plugins_does_not_self_override(self, git_repo: Path) -> None:
        """Adding a brand-new unused fixture to a root pytest_plugins module does not self-override or flag smoke."""
        root_conftest_source = 'pytest_plugins = ["tests.fixtures.cluster.shared"]\n'
        base_plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def existing_fixture() -> str:
                return "existing"
        """)
        head_plugin_source = textwrap.dedent("""\
            import pytest


            @pytest.fixture()
            def existing_fixture() -> str:
                return "existing"


            @pytest.fixture()
            def brand_new_unused_fixture() -> str:
                return "new"
        """)
        smoke_test_source = textwrap.dedent("""\
            import pytest


            @pytest.mark.smoke
            def test_smoke() -> None:
                assert True
        """)

        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": root_conftest_source,
                "tests/fixtures/cluster/shared.py": base_plugin_source,
                "tests/test_smoke.py": smoke_test_source,
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/fixtures/cluster/shared.py": head_plugin_source},
            message="add brand_new_unused_fixture",
        )
        root_conftest_path = base_paths["conftest.py"].resolve()
        plugin_path = feature_paths["tests/fixtures/cluster/shared.py"].resolve()

        ancestor_fixtures, has_opaque_parent, _ = _collect_ancestor_conftest_fixtures(
            conftest_path=plugin_path,
            repo_root=git_repo,
            declaring_conftests=[root_conftest_path],
        )
        assert has_opaque_parent is False, "expected non-opaque ancestor scope for static root pytest_plugins"
        assert "brand_new_unused_fixture" not in ancestor_fixtures, (
            f"modified plugin must not index itself as its own ancestor, got {ancestor_fixtures}"
        )
        assert "existing_fixture" not in ancestor_fixtures, (
            f"modified plugin must not include its own existing fixtures as ancestor fixtures, got {ancestor_fixtures}"
        )

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=plugin_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
            declaring_conftests=[root_conftest_path],
        )
        assert (modified_fixtures, modified_functions) == (set(), set()), (
            f"adding brand-new unused fixture to plugin must return (set(), set()), "
            f"got {(modified_fixtures, modified_functions)}"
        )

        node_id = "tests/test_smoke.py::test_smoke"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_smoke.py"].resolve(),
                test_name="test_smoke",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[plugin_path])
        assert impact.should_run_tests is False, (
            f"adding unused fixture to static pytest_plugins must not flag smoke test, got {impact.affected_tests}"
        )
        assert impact.affected_tests == [], (
            f"expected empty affected_tests when adding unused plugin fixture, got {impact.affected_tests}"
        )


class TestDirectImportUnmodifiedWithConftestPathway:
    """Regression tests for tests directly importing an unmodified symbol while affected via conftest."""

    def test_direct_unmodified_import_still_flags_via_transitive_conftest_pathway(self, tmp_path: Path) -> None:
        """Direct unmodified import from changed_file must still flag when fixture reaches modified_fn via intermediate."""
        changed_file = tmp_path / "utilities" / "changed.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(
            data="SAFE_CONST = 'safe'\n\ndef modified_fn() -> str:\n    return 'updated'\n",
            encoding="utf-8",
        )

        intermediate_path = tmp_path / "tests" / "intermediate.py"
        intermediate_path.parent.mkdir(parents=True)
        intermediate_path.write_text(
            data=textwrap.dedent("""\
                from utilities.changed import modified_fn


                def intermediate_helper() -> str:
                    return modified_fn()
            """),
            encoding="utf-8",
        )

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.touch()

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(
            data=textwrap.dedent("""\
                from utilities.changed import SAFE_CONST


                def test_uses_safe_and_fixture(my_fixture: str) -> None:
                    assert SAFE_CONST and my_fixture
            """),
            encoding="utf-8",
        )

        fixtures_dict = {
            "my_fixture": Fixture(
                name="my_fixture",
                file_path=conftest_path,
                function_calls={"intermediate_helper"},
            ),
        }
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(modified_symbols={"modified_fn"}, new_symbols=set()),
        }
        conftest_symbol_imports = {conftest_path: {intermediate_path: {"intermediate_helper"}}}

        marked_test_with_fixture = MarkedTest(
            file_path=test_file,
            test_name="test_uses_safe_and_fixture",
            node_id="tests/test_sample.py::test_uses_safe_and_fixture",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"my_fixture"},
            symbol_imports={changed_file: {"SAFE_CONST"}},
        )
        flagged_result = _check_test_impact(
            node_id=marked_test_with_fixture.node_id,
            marked_test=marked_test_with_fixture,
            changed_set={changed_file},
            repo_root=tmp_path,
            fixtures_dict=fixtures_dict,
            base_branch="main",
            github_pr_info=None,
            modified_symbols_cache=modified_symbols_cache,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
        )
        assert flagged_result is not None, (
            "test importing SAFE_CONST must still be flagged when its fixture reaches modified_fn via intermediate"
        )
        assert any("intermediate_helper" in dep for dep in flagged_result["dependencies"]), (
            f"expected transitive conftest dependency mentioning intermediate_helper, got {flagged_result}"
        )

        marked_test_without_fixture = MarkedTest(
            file_path=test_file,
            test_name="test_uses_safe_and_fixture",
            node_id="tests/test_sample.py::test_uses_safe_and_fixture",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures=set(),
            symbol_imports={changed_file: {"SAFE_CONST"}},
        )
        unflagged_result = _check_test_impact(
            node_id=marked_test_without_fixture.node_id,
            marked_test=marked_test_without_fixture,
            changed_set={changed_file},
            repo_root=tmp_path,
            fixtures_dict=fixtures_dict,
            base_branch="main",
            github_pr_info=None,
            modified_symbols_cache=modified_symbols_cache,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps={},
        )
        assert unflagged_result is None, (
            f"test importing only SAFE_CONST without using my_fixture must not be flagged, got {unflagged_result}"
        )

    def test_direct_unmodified_import_still_flags_via_opaque_unattributed_conftest(self, tmp_path: Path) -> None:
        """Direct unmodified import from changed_file must still flag when conftest opaquely imports unattributed diff."""
        changed_file = tmp_path / "utilities" / "changed.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(data="SAFE_CONST = 'safe'\n", encoding="utf-8")

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True)
        conftest_path.touch()

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(
            data=textwrap.dedent("""\
                from utilities.changed import SAFE_CONST


                def test_uses_safe_const() -> None:
                    assert SAFE_CONST
            """),
            encoding="utf-8",
        )

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_uses_safe_const",
            node_id="tests/test_sample.py::test_uses_safe_const",
            dependencies={conftest_path, changed_file},
            fixtures=set(),
            symbol_imports={changed_file: {"SAFE_CONST"}},
        )

        result = _check_test_impact(
            node_id=marked_test.node_id,
            marked_test=marked_test,
            changed_set={changed_file},
            repo_root=tmp_path,
            fixtures_dict={},
            base_branch="main",
            github_pr_info=None,
            modified_symbols_cache={
                changed_file: SymbolClassification(
                    modified_symbols={"other_fn"},
                    new_symbols=set(),
                    has_unattributed_changes=True,
                ),
            },
            conftest_symbol_imports={},
            conftest_opaque_deps={conftest_path: {changed_file}},
        )

        assert result is not None, (
            "test importing SAFE_CONST must still be flagged when conftest opaquely imports changed_file "
            "with has_unattributed_changes=True"
        )
        assert any("opaque import" in dep for dep in result["dependencies"]), (
            f"expected opaque import reason in dependencies, got {result}"
        )

    def test_direct_unmodified_import_flags_when_intermediate_opaquely_imports_changed(self, tmp_path: Path) -> None:
        """Direct unmodified import with fallback_if_unresolved=False still flags via opaque intermediate hop."""
        changed_file = tmp_path / "utilities" / "changed.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(
            data="SAFE_CONST = 'safe'\n\ndef modified_fn() -> str:\n    return 'updated'\n",
            encoding="utf-8",
        )

        intermediate_path = tmp_path / "tests" / "intermediate.py"
        intermediate_path.parent.mkdir(parents=True)
        intermediate_path.write_text(
            data=textwrap.dedent("""\
                import utilities.changed


                def helper() -> str:
                    return utilities.changed.modified_fn()
            """),
            encoding="utf-8",
        )

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.touch()
        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_uses_safe_and_fixture",
            node_id="tests/test_sample.py::test_uses_safe_and_fixture",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"my_fixture"},
            symbol_imports={changed_file: {"SAFE_CONST"}},
        )
        fixtures_dict = {
            "my_fixture": Fixture(
                name="my_fixture",
                file_path=conftest_path,
                function_calls={"helper"},
            ),
        }
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(modified_symbols={"modified_fn"}, new_symbols=set()),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={conftest_path: {intermediate_path: {"helper"}}},
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=tmp_path,
            fallback_if_unresolved=False,
        )
        assert is_affected is True, (
            "test importing SAFE_CONST must be flagged when fixture reaches changed.py through an opaque intermediate"
        )
        assert any("helper" in dep for dep in matching_deps), (
            f"expected matching dependency referencing helper, got {matching_deps}"
        )

    @pytest.mark.parametrize(
        argnames=("intermediate_source", "expected_affected"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    from utilities.changed import modified_fn


                    def helper() -> str:
                        return modified_fn()
                """),
                True,
                id="opaque-intermediate-imports-modified-symbol",
            ),
            pytest.param(
                textwrap.dedent("""\
                    from utilities.changed import SAFE_CONST


                    def helper() -> str:
                        return SAFE_CONST
                """),
                False,
                id="opaque-intermediate-imports-only-unmodified-symbol",
            ),
        ],
    )
    def test_opaque_conftest_intermediate_transitive_pathway(
        self,
        tmp_path: Path,
        intermediate_source: str,
        expected_affected: bool,
    ) -> None:
        """Opaque conftest->intermediate import flags iff intermediate imports modified symbols from changed_file."""
        changed_file = tmp_path / "utilities" / "changed.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(
            data="SAFE_CONST = 'safe'\n\ndef modified_fn() -> str:\n    return 'updated'\n",
            encoding="utf-8",
        )

        intermediate_path = tmp_path / "tests" / "intermediate.py"
        intermediate_path.parent.mkdir(parents=True)
        intermediate_path.write_text(data=intermediate_source, encoding="utf-8")

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.touch()
        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_uses_fixture",
            node_id="tests/test_sample.py::test_uses_fixture",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"my_fixture"},
        )
        fixtures_dict = {
            "my_fixture": Fixture(
                name="my_fixture",
                file_path=conftest_path,
                function_calls={"helper"},
            ),
        }
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(modified_symbols={"modified_fn"}, new_symbols=set()),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps={conftest_path: {intermediate_path}},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=tmp_path,
            fallback_if_unresolved=False,
        )
        assert is_affected is expected_affected, (
            f"expected is_affected={expected_affected} for opaque conftest->intermediate pathway, "
            f"got {(is_affected, matching_deps)}"
        )
        if expected_affected:
            assert any("opaque transitive" in dep for dep in matching_deps), (
                f"expected opaque transitive dependency reason, got {matching_deps}"
            )
        else:
            assert matching_deps == [], f"expected no matching dependencies for safe intermediate, got {matching_deps}"

    def test_same_conftest_direct_unmodified_and_transitive_modified_flags_test(self, tmp_path: Path) -> None:
        """Conftest directly importing SAFE_CONST and transitively importing modified_fn via intermediate flags test."""
        changed_file = tmp_path / "utilities" / "changed.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(
            data="SAFE_CONST = 'safe'\n\ndef modified_fn() -> str:\n    return 'updated'\n",
            encoding="utf-8",
        )

        intermediate_path = tmp_path / "tests" / "intermediate.py"
        intermediate_path.parent.mkdir(parents=True)
        intermediate_path.write_text(
            data=textwrap.dedent("""\
                from utilities.changed import modified_fn


                def helper() -> str:
                    return modified_fn()
            """),
            encoding="utf-8",
        )

        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.touch()
        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.touch()

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_uses_fixture",
            node_id="tests/test_sample.py::test_uses_fixture",
            dependencies={conftest_path, intermediate_path, changed_file},
            fixtures={"my_fixture"},
        )
        fixtures_dict = {
            "my_fixture": Fixture(
                name="my_fixture",
                file_path=conftest_path,
                function_calls={"helper"},
            ),
        }
        modified_symbols_cache: dict[Path, SymbolClassification | None] = {
            changed_file: SymbolClassification(modified_symbols={"modified_fn"}, new_symbols=set()),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={
                conftest_path: {
                    changed_file: {"SAFE_CONST"},
                    intermediate_path: {"helper"},
                },
            },
            conftest_opaque_deps={},
            modified_symbols_cache=modified_symbols_cache,
            fixtures_dict=fixtures_dict,
            repo_root=tmp_path,
            fallback_if_unresolved=False,
        )
        assert is_affected is True, (
            "direct unmodified import in conftest must not short-circuit transitive modified intermediate on same conftest"
        )
        assert any("helper" in dep for dep in matching_deps), (
            f"expected transitive dependency mentioning helper, got {matching_deps}"
        )


class TestIntermediateImportTimeSideEffectsAndImports:
    """Regression tests for _compute_intermediate_proven_safe_names fail-closed cases."""

    @pytest.mark.parametrize(
        argnames=("intermediate_source", "overlapping"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    from utilities.changed import modified_fn

                    _CACHE = modified_fn()


                    def safe_helper() -> int:
                        return 1
                """),
                {"modified_fn"},
                id="non-pure-top-level-assign",
            ),
            pytest.param(
                textwrap.dedent("""\
                    from utilities.changed import modified_dec


                    @modified_dec
                    def decorated_helper() -> int:
                        return 1


                    def safe_helper() -> int:
                        return 2
                """),
                {"modified_dec"},
                id="function-decorator-ref",
            ),
            pytest.param(
                textwrap.dedent("""\
                    from utilities.changed import modified_fn


                    def uses_default(value: object = modified_fn()) -> object:
                        return value


                    def safe_helper() -> int:
                        return 2
                """),
                {"modified_fn"},
                id="non-pure-default-arg",
            ),
            pytest.param(
                textwrap.dedent("""\
                    from .changed import modified_fn


                    def safe_helper() -> int:
                        return 1
                """),
                {"modified_fn"},
                id="relative-from-import",
            ),
            pytest.param(
                textwrap.dedent("""\
                    COND = True
                    if COND:
                        from utilities.changed import modified_fn as alt


                    def safe_helper() -> int:
                        return 1
                """),
                {"modified_fn"},
                id="conditional-from-import",
            ),
        ],
    )
    def test_intermediate_side_effects_and_relative_or_conditional_imports_fail_closed(
        self,
        tmp_path: Path,
        intermediate_source: str,
        overlapping: set[str],
    ) -> None:
        """Import-time side effects, relative imports, and conditional imports fail closed and retain all imports."""
        changed_file = tmp_path / "utilities" / "changed.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(
            data="def modified_fn():\n    return 1\n\ndef modified_dec(fn):\n    return fn\n",
            encoding="utf-8",
        )

        intermediate_path = tmp_path / "utilities" / "intermediate.py"
        intermediate_path.write_text(data=intermediate_source, encoding="utf-8")

        proven_safe = _compute_intermediate_proven_safe_names(
            intermediate_path=intermediate_path,
            changed_file=changed_file,
            overlapping=overlapping,
            repo_root=tmp_path,
        )
        assert proven_safe == frozenset(), f"expected empty proven_safe set (fail closed), got {proven_safe}"

        conftest_imported = {"safe_helper", "other_symbol"}
        narrowed = _narrow_intermediate_affected_symbols(
            intermediate_path=intermediate_path,
            changed_file=changed_file,
            overlapping=overlapping,
            conftest_imported=conftest_imported,
            repo_root=tmp_path,
        )
        assert narrowed == conftest_imported, (
            f"fail-closed intermediate must retain all conftest_imported symbols {conftest_imported}, got {narrowed}"
        )

    @pytest.mark.parametrize(
        argnames="import_stmt",
        argvalues=[
            pytest.param("import pkg.submod", id="import-pkg-submod"),
            pytest.param("from pkg.submod import item", id="from-pkg-submod-import-item"),
        ],
    )
    def test_ancestor_package_init_prefix_imports_fail_closed(self, tmp_path: Path, import_stmt: str) -> None:
        """Importing a submodule of a changed pkg/__init__.py fails closed in _compute_intermediate_proven_safe_names."""
        changed_file = tmp_path / "pkg" / "__init__.py"
        changed_file.parent.mkdir(parents=True)
        changed_file.write_text(data="def modified_fn() -> int:\n    return 1\n", encoding="utf-8")

        submod_file = tmp_path / "pkg" / "submod.py"
        submod_file.write_text(data="item = 1\n", encoding="utf-8")

        intermediate_path = tmp_path / "utilities" / "intermediate.py"
        intermediate_path.parent.mkdir(parents=True)
        intermediate_path.write_text(
            data=f"{import_stmt}\n\ndef safe_helper() -> int:\n    return 1\n",
            encoding="utf-8",
        )

        proven_safe = _compute_intermediate_proven_safe_names(
            intermediate_path=intermediate_path,
            changed_file=changed_file,
            overlapping={"modified_fn"},
            repo_root=tmp_path,
        )
        assert proven_safe == frozenset(), (
            f"expected fail-closed frozenset() for '{import_stmt}' against changed pkg/__init__.py, got {proven_safe}"
        )


class TestIntraModuleCallerScopingAndSetupPlanEdgeCases:
    """Regression tests for intra-module caller expansion, scoping edge cases, and --setup-plan parsing."""

    def test_class_member_narrowing_for_regular_method_vs_dunder_and_class_decorator(self) -> None:
        """Regular method caller narrows modified_members, while __init__ and class decorator flag the whole class."""
        module_source = textwrap.dedent("""\
            def helper_for_regular() -> int:
                return 1


            def helper_for_dunder() -> int:
                return 2


            def helper_for_decorator(target_cls: type) -> type:
                return target_cls


            class RegularCallerClass:
                def regular_method(self) -> int:
                    return helper_for_regular()

                def untouched_method(self) -> int:
                    return 0


            class DunderCallerClass:
                def __init__(self) -> None:
                    self.value = helper_for_dunder()

                def untouched_method(self) -> int:
                    return 0


            @helper_for_decorator
            class DecoratedClass:
                def untouched_method(self) -> int:
                    return 0
        """)
        parsed_module = ast.parse(source=module_source)
        class_members_map = _build_line_to_symbol_map(source=module_source).class_members

        regular_symbols, regular_members = _expand_intra_module_callers(
            new_module=parsed_module,
            modified_symbols={"helper_for_regular"},
            excluded_symbols=set(),
            modified_members={},
            class_members_map=class_members_map,
            allow_member_narrowing=True,
        )
        assert regular_symbols == {"helper_for_regular", "RegularCallerClass"}, (
            f"expected RegularCallerClass expanded, got {regular_symbols}"
        )
        assert regular_members == {"RegularCallerClass": {"regular_method"}}, (
            f"expected RegularCallerClass narrowed to regular_method only, got {regular_members}"
        )

        dunder_symbols, dunder_members = _expand_intra_module_callers(
            new_module=parsed_module,
            modified_symbols={"helper_for_dunder"},
            excluded_symbols=set(),
            modified_members={},
            class_members_map=class_members_map,
            allow_member_narrowing=True,
        )
        assert dunder_symbols == {"helper_for_dunder", "DunderCallerClass"}, (
            f"expected DunderCallerClass expanded, got {dunder_symbols}"
        )
        assert "DunderCallerClass" not in dunder_members, (
            f"__init__ caller must flag whole DunderCallerClass instead of narrowing, got {dunder_members}"
        )

        decorated_symbols, decorated_members = _expand_intra_module_callers(
            new_module=parsed_module,
            modified_symbols={"helper_for_decorator"},
            excluded_symbols=set(),
            modified_members={},
            class_members_map=class_members_map,
            allow_member_narrowing=True,
        )
        assert decorated_symbols == {"helper_for_decorator", "DecoratedClass"}, (
            f"expected DecoratedClass expanded, got {decorated_symbols}"
        )
        assert "DecoratedClass" not in decorated_members, (
            f"class decorator caller must flag whole DecoratedClass instead of narrowing, got {decorated_members}"
        )

    def test_unpacking_assignment_expands_all_unpacked_targets(self) -> None:
        """Unpacking assignment FIRST_VAL, SECOND_VAL = modified_helper() expands both unpacked target names."""
        module_source = textwrap.dedent("""\
            def modified_helper() -> tuple[int, int]:
                return 1, 2


            FIRST_VAL, SECOND_VAL = modified_helper()
            UNRELATED_VAL = 99
        """)
        expanded_symbols, _ = _expand_intra_module_callers(
            new_module=ast.parse(source=module_source),
            modified_symbols={"modified_helper"},
            excluded_symbols=set(),
            modified_members={},
            class_members_map={},
            allow_member_narrowing=True,
        )
        assert expanded_symbols == {"modified_helper", "FIRST_VAL", "SECOND_VAL"}, (
            f"unpacking assignment must expand both FIRST_VAL and SECOND_VAL, got {expanded_symbols}"
        )

    def test_pure_deletion_diff_expands_removed_symbol_to_intra_module_callers(self, git_repo: Path) -> None:
        """Pure-deletion diff expands the removed symbol to its remaining intra-module callers."""
        base_source = textwrap.dedent("""\
            def removed_helper() -> str:
                return "old"


            def caller_of_removed() -> str:
                return removed_helper()


            def unrelated_fn() -> int:
                return 1
        """)
        head_source = textwrap.dedent("""\
            def caller_of_removed() -> str:
                return removed_helper()


            def unrelated_fn() -> int:
                return 1
        """)
        commit_repo_files(repo_path=git_repo, files={"utilities/mod.py": base_source}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"utilities/mod.py": head_source},
            message="delete removed_helper",
        )

        classification = _extract_modified_symbols(
            file_path=feature_paths["utilities/mod.py"].resolve(),
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "pure-deletion diff must return a SymbolClassification"
        assert classification.modified_symbols == {"removed_helper", "caller_of_removed"}, (
            f"pure-deletion diff must expand removed_helper to caller_of_removed without unrelated_fn, "
            f"got {classification.modified_symbols}"
        )

    def test_nested_function_global_declaration_captures_module_global_reference(self) -> None:
        """Nested function declaring global SHARED_VALUE inside outer local binding still captures SHARED_VALUE."""
        global_decl_source = textwrap.dedent("""\
            def outer_with_global():
                SHARED_VALUE = "local"

                def inner_with_global():
                    global SHARED_VALUE
                    return SHARED_VALUE

                return inner_with_global
        """)
        shadowed_source = textwrap.dedent("""\
            def outer_shadowed():
                SHARED_VALUE = "local"

                def inner_shadowed():
                    return SHARED_VALUE

                return inner_shadowed
        """)

        global_refs = _collect_free_name_references(node=ast.parse(source=global_decl_source).body[0])
        assert "SHARED_VALUE" in global_refs, (
            f"nested global SHARED_VALUE must unmask enclosing local binding, got {global_refs}"
        )

        shadowed_refs = _collect_free_name_references(node=ast.parse(source=shadowed_source).body[0])
        assert "SHARED_VALUE" not in shadowed_refs, (
            f"nested closure over local SHARED_VALUE must remain shadowed, got {shadowed_refs}"
        )

    def test_reordered_import_across_statement_is_not_unchanged_import_binding(self) -> None:
        """Reordering 'from pkg import SYMBOL_ALPHA' across 'VAL = SYMBOL_ALPHA()' is not an unchanged binding."""
        old_module = ast.parse(
            source=textwrap.dedent("""\
                from pkg import SYMBOL_ALPHA

                VAL = SYMBOL_ALPHA()
            """)
        )
        reordered_module = ast.parse(
            source=textwrap.dedent("""\
                VAL = SYMBOL_ALPHA()

                from pkg import SYMBOL_ALPHA
            """)
        )
        reordered_unchanged = _unchanged_import_binding_names(old_module=old_module, new_module=reordered_module)
        assert "SYMBOL_ALPHA" not in reordered_unchanged, (
            f"reordering import across VAL = SYMBOL_ALPHA() must not be treated as unchanged, got {reordered_unchanged}"
        )

        same_order_old = ast.parse(
            source=textwrap.dedent("""\
                from pkg import SYMBOL_ALPHA, SYMBOL_OLD

                VAL = SYMBOL_ALPHA()
            """)
        )
        same_order_new = ast.parse(
            source=textwrap.dedent("""\
                from pkg import SYMBOL_ALPHA, SYMBOL_NEW

                VAL = SYMBOL_ALPHA()
            """)
        )
        same_order_unchanged = _unchanged_import_binding_names(old_module=same_order_old, new_module=same_order_new)
        assert same_order_unchanged == {"SYMBOL_ALPHA"}, (
            f"unchanged import in same position must be retained as unchanged, got {same_order_unchanged}"
        )

    def test_try_pytest_setup_plan_parses_all_fsmcp_fixture_scopes(self, tmp_path: Path) -> None:
        """_try_pytest_setup_plan parses SETUP F, C, M, P, and S fixture scopes cleanly."""
        node_id = "tests/test_smoke.py::test_all_scopes"
        test_file = tmp_path / "tests" / "test_smoke.py"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=tmp_path, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_file,
                test_name="test_all_scopes",
                node_id=node_id,
            )
        }
        setup_plan_stdout = textwrap.dedent("""\
            SETUP    S session_fix
            SETUP    P package_fix
            SETUP    M module_fix
            SETUP    C class_fix
            SETUP    F func_fix
              tests/test_smoke.py::test_all_scopes (fixtures used: session_fix, package_fix, module_fix, class_fix, func_fix)
            TEARDOWN F func_fix
            TEARDOWN C class_fix
            TEARDOWN M module_fix
            TEARDOWN P package_fix
            TEARDOWN S session_fix
        """)
        mock_completed = MagicMock(returncode=0, stdout=setup_plan_stdout)

        with patch.object(target=analyzer, attribute="_run_pytest_command", return_value=mock_completed):
            succeeded = analyzer._try_pytest_setup_plan()

        assert succeeded is True, "expected _try_pytest_setup_plan to succeed when SETUP lines match discovered test"
        expected_fixtures = {"session_fix", "package_fix", "module_fix", "class_fix", "func_fix"}
        assert analyzer.fixture_usage.get(node_id) == expected_fixtures, (
            f"expected all [FSMCP] scope fixtures {expected_fixtures}, got {analyzer.fixture_usage.get(node_id)}"
        )

    def test_transitively_reached_dunder_method_flags_whole_class(self) -> None:
        """Transitive chain helper() -> Foo._setup() -> Foo.__init__() flags whole Foo without member narrowing."""
        module_source = textwrap.dedent("""\
            def helper() -> int:
                return 1


            class Foo:
                def _setup(self) -> int:
                    return helper()

                def __init__(self) -> None:
                    self.value = self._setup()

                def untouched(self) -> int:
                    return 0
        """)
        parsed_module = ast.parse(source=module_source)
        class_members_map = _build_line_to_symbol_map(source=module_source).class_members

        expanded_symbols, expanded_members = _expand_intra_module_callers(
            new_module=parsed_module,
            modified_symbols={"helper"},
            excluded_symbols=set(),
            modified_members={},
            class_members_map=class_members_map,
            allow_member_narrowing=True,
        )
        assert "Foo" in expanded_symbols, f"expected Foo in expanded modified_symbols, got {expanded_symbols}"
        assert "Foo" not in expanded_members, (
            f"transitively reached Foo.__init__ must flag whole Foo instead of narrowing, got {expanded_members}"
        )

    def test_subscript_attribute_targets_and_for_loop_expand_modified_symbols(self) -> None:
        """Subscript, attribute, and for-loop targets fed by modified_fn expand HANDLERS, obj, and REGISTRY."""
        module_source = textwrap.dedent("""\
            HANDLERS: dict[str, object] = {}
            REGISTRY: dict[str, object] = {}


            def modified_fn() -> list[tuple[str, int]]:
                return [("item", 1)]


            HANDLERS["default"] = modified_fn()
            obj.attr = modified_fn()
            for key, val in modified_fn():
                REGISTRY[key] = val
            UNRELATED = 42
        """)
        expanded_symbols, _ = _expand_intra_module_callers(
            new_module=ast.parse(source=module_source),
            modified_symbols={"modified_fn"},
            excluded_symbols=set(),
            modified_members={},
            class_members_map={},
            allow_member_narrowing=True,
        )
        expected_symbols = {"modified_fn", "HANDLERS", "obj", "REGISTRY"}
        assert expanded_symbols == expected_symbols, (
            f"expected {expected_symbols} from subscript/attribute/for-loop expansion, got {expanded_symbols}"
        )

    def test_conftest_from_import_feeding_constant_to_fixture_flags_dependent_test(self, git_repo: Path) -> None:
        """Changing from-import feeding CONFIG -> my_fix puts CONFIG in modified_functions and flags my_fix tests."""
        base_conftest = textwrap.dedent("""\
            import pytest
            from pkg_a import build_val

            CONFIG = build_val()


            @pytest.fixture
            def my_fix() -> str:
                return CONFIG


            @pytest.fixture
            def unrelated_fix() -> str:
                return "ok"
        """)
        head_conftest = base_conftest.replace("from pkg_a import build_val", "from pkg_b import build_val")
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "pkg_a.py": "def build_val() -> str:\n    return 'a'\n",
                "pkg_b.py": "def build_val() -> str:\n    return 'b'\n",
                "tests/conftest.py": base_conftest,
                "tests/test_uses_my_fix.py": "def test_uses_my_fix(my_fix: str) -> None:\n    assert my_fix\n",
                "tests/test_uses_unrelated_fix.py": (
                    "def test_uses_unrelated_fix(unrelated_fix: str) -> None:\n    assert unrelated_fix\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_conftest},
            message="switch build_val import source",
        )
        conftest_path = feature_paths["tests/conftest.py"].resolve()

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=conftest_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert modified_functions is not None, (
            f"expected non-None modified_functions for conftest from-import edit, got {modified_fixtures}"
        )
        assert "CONFIG" in modified_functions, (
            f"expected CONFIG expanded into modified_functions via build_val, got {modified_functions}"
        )

        my_fix_node = "tests/test_uses_my_fix.py::test_uses_my_fix"
        unrelated_node = "tests/test_uses_unrelated_fix.py::test_uses_unrelated_fix"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            my_fix_node: MarkedTest(
                file_path=base_paths["tests/test_uses_my_fix.py"].resolve(),
                test_name="test_uses_my_fix",
                node_id=my_fix_node,
            ),
            unrelated_node: MarkedTest(
                file_path=base_paths["tests/test_uses_unrelated_fix.py"].resolve(),
                test_name="test_uses_unrelated_fix",
                node_id=unrelated_node,
            ),
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[conftest_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"changing build_val import feeding CONFIG -> my_fix must flag my_fix test, got {impact}"
        )
        assert affected_node_ids == {my_fix_node}, f"expected only {my_fix_node} to be flagged, got {affected_node_ids}"


class TestOpaqueImportAndPlainImportRegressions:
    """Targeted regression tests for opaque import resolution, conftest pathways, and plain-import bindings."""

    def test_resolve_visitor_symbol_imports_submodule_opaque_and_path_disjointness(self, tmp_path: Path) -> None:
        """Submodule ``from pkg import submod`` puts both submodule and parent package in ``opaque_deps`` with Path disjointness."""
        pkg_dir = tmp_path / "pkg"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        pkg_init_path = pkg_dir / "__init__.py"
        pkg_init_path.write_text(data="def pkg_fn() -> None:\n    pass\n", encoding="utf-8")
        submod_path = pkg_dir / "submod.py"
        submod_path.write_text(data="def sub_fn() -> None:\n    pass\n", encoding="utf-8")

        tests_sub_dir = tmp_path / "tests" / "sub"
        tests_sub_dir.mkdir(parents=True, exist_ok=True)
        (tests_sub_dir / "__init__.py").write_text(data="", encoding="utf-8")
        mod_path = tests_sub_dir / "mod.py"
        mod_path.write_text(data="def safe_fn() -> None:\n    pass\n", encoding="utf-8")

        source = textwrap.dedent("""\
            from pkg import pkg_fn, submod
            from tests.sub.mod import safe_fn
            import sub.mod
        """)
        visitor = ImportVisitor()
        visitor.visit(node=ast.parse(source=source))

        symbol_imports, opaque_deps = _resolve_visitor_symbol_imports(visitor=visitor, repo_root=tmp_path)

        assert submod_path in opaque_deps, (
            f"expected submodule {submod_path} in opaque_deps for 'from pkg import submod', got {opaque_deps}"
        )
        assert submod_path not in symbol_imports, (
            f"submodule {submod_path} must not appear in symbol_imports, got {symbol_imports}"
        )
        assert pkg_init_path in opaque_deps, (
            f"expected parent package {pkg_init_path} in opaque_deps for 'from pkg import pkg_fn, submod', "
            f"got {opaque_deps}"
        )
        assert pkg_init_path not in symbol_imports, (
            f"parent package {pkg_init_path} imported alongside submodule must not appear in symbol_imports, "
            f"got {symbol_imports}"
        )
        assert mod_path in opaque_deps, f"expected {mod_path} in opaque_deps via 'import sub.mod', got {opaque_deps}"
        assert mod_path not in symbol_imports, (
            f"path {mod_path} imported both explicitly and opaquely must be excluded from symbol_imports, "
            f"got {symbol_imports}"
        )
        assert symbol_imports == {}, (
            f"expected empty symbol_imports because both {pkg_init_path} and {mod_path} are in opaque_deps, "
            f"got {symbol_imports}"
        )
        assert set(symbol_imports).isdisjoint(opaque_deps), (
            f"symbol_imports keys and opaque_deps must be disjoint, overlap={set(symbol_imports) & opaque_deps}"
        )

    @pytest.mark.parametrize(
        argnames=("classification", "expected_affected"),
        argvalues=[
            (None, True),
            (
                SymbolClassification(
                    modified_symbols=set(),
                    new_symbols=set(),
                    has_unattributed_changes=True,
                ),
                True,
            ),
            (
                SymbolClassification(
                    modified_symbols=set(),
                    new_symbols={"added_fn"},
                    has_unattributed_changes=False,
                ),
                False,
            ),
        ],
        ids=["none-classification", "unattributed-changes", "additive-only"],
    )
    def test_check_conftest_pathway_opaque_hop_fail_closed_and_additive_safe(
        self,
        tmp_path: Path,
        classification: SymbolClassification | None,
        expected_affected: bool,
    ) -> None:
        """Opaque transitive hop fails closed on missing/unattributed classification and stays safe on additive-only."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True, exist_ok=True)
        conftest_path.write_text(data="from intermediate import helper\n", encoding="utf-8")

        intermediate_path = tmp_path / "intermediate.py"
        intermediate_path.write_text(
            data="import changed\n\ndef helper() -> None:\n    pass\n",
            encoding="utf-8",
        )

        changed_file = tmp_path / "changed.py"
        changed_file.write_text(data="def existing_fn() -> None:\n    pass\n", encoding="utf-8")

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(
            data="def test_sample(unrelated_fix: str) -> None:\n    assert unrelated_fix\n", encoding="utf-8"
        )

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_sample",
            node_id="tests/test_sample.py::test_sample",
            dependencies={conftest_path, changed_file},
            fixtures={"unrelated_fix"},
        )
        fixtures_dict: dict[str, Fixture] = {
            "helper_fix": Fixture(name="helper_fix", file_path=conftest_path, function_calls={"helper"}),
            "unrelated_fix": Fixture(name="unrelated_fix", file_path=conftest_path, function_calls={"other_fn"}),
        }

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={conftest_path: {intermediate_path: {"helper"}}},
            conftest_opaque_deps={},
            modified_symbols_cache={changed_file: classification},
            fixtures_dict=fixtures_dict,
            repo_root=tmp_path,
        )

        assert is_affected is expected_affected, (
            f"expected is_affected={expected_affected} for classification={classification}, "
            f"got is_affected={is_affected} with matching_deps={matching_deps}"
        )
        if expected_affected:
            assert any("opaque transitive" in dep_reason for dep_reason in matching_deps), (
                f"expected 'opaque transitive' reason in matching_deps, got {matching_deps}"
            )
        else:
            assert matching_deps == [], f"expected empty matching_deps for clean additive change, got {matching_deps}"

    def test_check_conftest_pathway_opaque_intermediate_disjointness_guard(self, tmp_path: Path) -> None:
        """Non-disjoint intermediate imports containing changed_file in both symbol and opaque sets must still flag."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True, exist_ok=True)
        conftest_path.write_text(data="import intermediate\n", encoding="utf-8")

        intermediate_path = tmp_path / "intermediate.py"
        intermediate_path.write_text(data="", encoding="utf-8")

        changed_file = tmp_path / "changed.py"
        changed_file.write_text(data="", encoding="utf-8")

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(data="def test_sample(my_fix: str) -> None:\n    assert my_fix\n", encoding="utf-8")

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_sample",
            node_id="tests/test_sample.py::test_sample",
            dependencies={conftest_path, changed_file},
            fixtures={"my_fix"},
        )
        fixtures_dict: dict[str, Fixture] = {
            "my_fix": Fixture(name="my_fix", file_path=conftest_path, function_calls=set()),
        }
        classification = SymbolClassification(modified_symbols={"changed_fn"}, new_symbols=set())

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer._extract_file_imports",
            return_value=({changed_file: {"unmodified_fn"}}, {changed_file}),
        ):
            is_affected, matching_deps = _check_conftest_pathway(
                changed_file=changed_file,
                marked_test=marked_test,
                conftest_symbol_imports={},
                conftest_opaque_deps={conftest_path: {intermediate_path}},
                modified_symbols_cache={changed_file: classification},
                fixtures_dict=fixtures_dict,
                repo_root=tmp_path,
            )

        assert is_affected is True, (
            f"non-disjoint intermediate imports with changed_file in opaque_deps must not skip early, "
            f"got is_affected={is_affected} matching_deps={matching_deps}"
        )
        assert any("opaque transitive" in dep_reason for dep_reason in matching_deps), (
            f"expected 'opaque transitive' reason in matching_deps, got {matching_deps}"
        )

    def test_conftest_plain_import_binding_feeding_constant_flags_fixture_test(self, git_repo: Path) -> None:
        """Changing plain ``import pkg_a as helper_mod`` feeding ``CONFIG -> my_fix`` flags tests using ``my_fix``."""
        base_conftest = textwrap.dedent("""\
            import pytest

            import pkg_a as helper_mod

            CONFIG = helper_mod.build_val()


            @pytest.fixture
            def my_fix() -> str:
                return CONFIG


            @pytest.fixture
            def unrelated_fix() -> str:
                return "ok"
        """)
        head_conftest = textwrap.dedent("""\
            import pytest

            import pkg_b as helper_mod

            CONFIG = helper_mod.build_val()


            @pytest.fixture
            def my_fix() -> str:
                return CONFIG


            @pytest.fixture
            def unrelated_fix() -> str:
                return "ok"
        """)
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "pkg_a.py": "def build_val() -> str:\n    return 'a'\n",
                "pkg_b.py": "def build_val() -> str:\n    return 'b'\n",
                "tests/conftest.py": base_conftest,
                "tests/test_uses_my_fix.py": "def test_uses_my_fix(my_fix: str) -> None:\n    assert my_fix\n",
                "tests/test_uses_unrelated_fix.py": (
                    "def test_uses_unrelated_fix(unrelated_fix: str) -> None:\n    assert unrelated_fix\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_conftest},
            message="switch helper_mod plain import source",
        )
        conftest_path = feature_paths["tests/conftest.py"].resolve()

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=conftest_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert modified_fixtures is not None, (
            f"expected non-None modified_fixtures for conftest plain-import edit, got {modified_fixtures}"
        )
        assert modified_functions is not None, (
            f"expected non-None modified_functions for conftest plain-import edit, got {modified_functions}"
        )
        assert "CONFIG" in modified_functions, (
            f"expected CONFIG expanded into modified_functions via helper_mod, got {modified_functions}"
        )
        assert "helper_mod" not in modified_fixtures, (
            f"plain import alias helper_mod must not leak into modified_fixtures, got {modified_fixtures}"
        )

        my_fix_node = "tests/test_uses_my_fix.py::test_uses_my_fix"
        unrelated_node = "tests/test_uses_unrelated_fix.py::test_uses_unrelated_fix"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            my_fix_node: MarkedTest(
                file_path=base_paths["tests/test_uses_my_fix.py"].resolve(),
                test_name="test_uses_my_fix",
                node_id=my_fix_node,
            ),
            unrelated_node: MarkedTest(
                file_path=base_paths["tests/test_uses_unrelated_fix.py"].resolve(),
                test_name="test_uses_unrelated_fix",
                node_id=unrelated_node,
            ),
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[conftest_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"changing helper_mod plain import feeding CONFIG -> my_fix must flag my_fix test, got {impact}"
        )
        assert affected_node_ids == {my_fix_node}, f"expected only {my_fix_node} to be flagged, got {affected_node_ids}"


class TestCodeRabbitRound6Regressions:
    """Regression tests for CodeRabbit round-6 production fixes (#5-#14)."""

    @pytest.mark.parametrize(
        argnames=("head_pkg_init_source", "edited_symbol"),
        argvalues=[
            pytest.param(
                'MODE = "v1"\n\ndef settings() -> str:\n    return "v2"\n',
                "settings",
                id="edit-shadowing-settings-export",
            ),
            pytest.param(
                'MODE = "v2"\n\ndef settings() -> str:\n    return "v1"\n',
                "MODE",
                id="edit-package-initializer-mode",
            ),
        ],
    )
    def test_package_export_shadowing_submodule_flags_test_while_keeping_submodule_opaque(
        self,
        git_repo: Path,
        head_pkg_init_source: str,
        edited_symbol: str,
    ) -> None:
        """Editing pkg/__init__.py::settings or pkg/__init__.py::MODE flags 'from pkg import settings' via opaque pkg."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": 'MODE = "v1"\n\ndef settings() -> str:\n    return "v1"\n',
                "pkg/settings.py": 'def sub_helper() -> str:\n    return "sub"\n',
                "tests/test_pkg_settings.py": (
                    "import pytest\n"
                    "from pkg import settings\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_pkg_settings() -> None:\n"
                    '    assert settings() == "v1"\n'
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"pkg/__init__.py": head_pkg_init_source},
            message=f"update pkg {edited_symbol}",
        )
        pkg_init_path = feature_paths["pkg/__init__.py"].resolve()
        pkg_settings_path = base_paths["pkg/settings.py"].resolve()
        test_path = base_paths["tests/test_pkg_settings.py"].resolve()

        visitor = ImportVisitor()
        visitor.visit(node=ast.parse(source=test_path.read_text(encoding="utf-8")))
        symbol_imports, opaque_deps = _resolve_visitor_symbol_imports(visitor=visitor, repo_root=git_repo.resolve())
        assert symbol_imports == {}, (
            f"expected empty symbol_imports when {pkg_init_path} is opaque alongside submodule, got {symbol_imports}"
        )
        assert pkg_init_path in opaque_deps, (
            f"expected parent package {pkg_init_path} in opaque_deps alongside submodule, got {opaque_deps}"
        )
        assert pkg_settings_path in opaque_deps, (
            f"expected submodule {pkg_settings_path} retained in opaque_deps, got {opaque_deps}"
        )

        node_id = "tests/test_pkg_settings.py::test_pkg_settings"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_pkg_settings",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[pkg_init_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"modifying pkg/__init__.py::{edited_symbol} must flag test importing 'from pkg import settings', "
            f"got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    def test_pr_retargeting_base_sha_drift_retries_and_forwards_verified_pr_base_ref(
        self,
        tmp_path: Path,
    ) -> None:
        """PR retargeting with unchanged head SHA retries, discards stale patch, and passes verified pr_base_ref."""
        utils_file = tmp_path / "utils.py"
        utils_file.write_text(data="def helper() -> int:\n    return 2\n", encoding="utf-8")
        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.parent.mkdir(parents=True, exist_ok=True)
        test_file.write_text(
            data="from utils import helper\n\n\ndef test_helper() -> None:\n    assert helper() == 2\n",
            encoding="utf-8",
        )

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
        )
        node_id = "tests/test_sample.py::test_helper"
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_file.resolve(),
                test_name="test_helper",
                node_id=node_id,
                dependencies={utils_file.resolve()},
                fixtures=set(),
                symbol_imports={utils_file.resolve(): {"helper"}},
            )
        }
        stale_first_patch = "@@ -1,2 +1,2 @@\n def stale_unused() -> int:\n-    return 9\n+    return 10\n"
        retry_patch = "@@ -1,2 +1,2 @@\n def helper() -> int:\n-    return 1\n+    return 2\n"

        base_contents_response = build_json_response(
            payload={
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(b"def helper() -> int:\n    return 1\n").decode(),
            }
        )
        base_tree_response = build_json_response(
            payload={"tree": [{"path": "utils.py", "mode": "100644", "type": "blob", "sha": "utils-blob-sha"}]}
        )

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                side_effect=[("head-1", "base-old"), ("head-1", "base-new"), ("head-1", "base-new")],
            ) as fetch_shas_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._prefetch_pr_diffs",
                side_effect=[
                    ({"utils.py": stale_first_patch}, {"utils.py": "modified"}),
                    ({"utils.py": retry_patch}, {"utils.py": "modified"}),
                ],
            ) as prefetch_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._extract_modified_symbols",
                wraps=_extract_modified_symbols,
            ) as extract_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_merge_base_sha",
                return_value="merge-base-new",
            ) as merge_base_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                side_effect=[base_contents_response, base_tree_response],
            ) as urlopen_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_file_at_ref_with_status",
                return_value=("def helper() -> int:\n    return 2\n", False),
            ) as fetch_at_ref_mock,
        ):
            impact = analyzer.analyze_impact(changed_files=[utils_file])

        assert fetch_shas_mock.call_count == 3, (
            f"base SHA drift with unchanged head SHA must trigger one retry (3 SHA fetches), "
            f"got {fetch_shas_mock.call_count}"
        )
        assert prefetch_mock.call_count == 2, (
            f"expected _prefetch_pr_diffs called twice (rejected attempt + verified retry), "
            f"got {prefetch_mock.call_count}"
        )
        assert extract_mock.call_count == 1, (
            f"expected classifier _extract_modified_symbols called once on retry patch, got {extract_mock.call_count}"
        )
        assert extract_mock.call_args.kwargs["pr_diffs_cache"] == {"utils.py": retry_patch}, (
            f"classifier must receive only the accepted retry patch, got {extract_mock.call_args.kwargs['pr_diffs_cache']}"
        )
        assert merge_base_mock.call_count == 1, (
            f"expected _fetch_merge_base_sha called once with verified base SHA, got {merge_base_mock.call_count}"
        )
        assert merge_base_mock.call_args.kwargs["pr_base_ref"] == "base-new", (
            f"expected verified pr_base_ref='base-new' forwarded to _fetch_merge_base_sha, "
            f"got {merge_base_mock.call_args.kwargs}"
        )
        assert merge_base_mock.call_args.kwargs["pr_head_ref"] == "head-1", (
            f"expected verified pr_head_ref='head-1' forwarded to _fetch_merge_base_sha, "
            f"got {merge_base_mock.call_args.kwargs}"
        )
        requested_urls = [
            (call_entry.args[0] if call_entry.args else call_entry.kwargs["url"]).full_url
            for call_entry in urlopen_mock.call_args_list
        ]
        assert len(requested_urls) == 2, (
            f"expected exactly 2 mocked GitHub API calls (base Contents + pinned Trees), got {requested_urls}"
        )
        assert requested_urls[0].endswith("/contents/utils.py?ref=merge-base-new"), (
            f"expected base Contents request at mocked merge-base SHA, got {requested_urls[0]}"
        )
        assert requested_urls[1].endswith("/git/trees/merge-base-new"), (
            f"expected Git Trees mode verification at mocked merge-base SHA, got {requested_urls[1]}"
        )
        assert fetch_at_ref_mock.call_args.kwargs["ref"] == "head-1", (
            f"expected head source fetch at verified PR head SHA 'head-1', got {fetch_at_ref_mock.call_args.kwargs}"
        )
        assert impact.should_run_tests is True, (
            f"modified helper() after PR retargeting retry must flag dependent test, got {impact}"
        )
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert affected_node_ids == {node_id}, f"expected affected node IDs {{{node_id}}}, got {affected_node_ids}"
        dependencies = impact.affected_tests[0]["dependencies"]
        assert any("symbols: helper" in dep for dep in dependencies), (
            f"expected narrowed symbol dependency match containing 'symbols: helper', got {dependencies}"
        )
        assert not any("PR head mismatch" in dep for dep in dependencies), (
            f"conservative PR head mismatch fallback must not run after verified retry, got {dependencies}"
        )
        assert "utils.py" not in dependencies, (
            f"file-level fallback must not run when symbol-level narrowing succeeds, got {dependencies}"
        )

    def test_pr_retargeting_persistent_base_sha_drift_fails_closed_for_all_tests(self, tmp_path: Path) -> None:
        """Persistent base SHA drift with identical head SHA fails closed and flags all marked tests."""
        utils_file = tmp_path / "utils.py"
        utils_file.write_text(data="def helper() -> int:\n    return 1\n", encoding="utf-8")
        dep_test = tmp_path / "tests" / "test_dep.py"
        unrelated_test = tmp_path / "tests" / "test_unrelated.py"
        dep_test.parent.mkdir(parents=True, exist_ok=True)
        dep_test.write_text(data="def test_dep() -> None:\n    assert True\n", encoding="utf-8")
        unrelated_test.write_text(data="def test_unrelated() -> None:\n    assert True\n", encoding="utf-8")

        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
        )
        dep_node_id = "tests/test_dep.py::test_dep"
        unrelated_node_id = "tests/test_unrelated.py::test_unrelated"
        analyzer.marked_tests = {
            dep_node_id: MarkedTest(
                file_path=dep_test.resolve(),
                test_name="test_dep",
                node_id=dep_node_id,
                dependencies={utils_file.resolve()},
                fixtures=set(),
                symbol_imports={utils_file.resolve(): {"helper"}},
            ),
            unrelated_node_id: MarkedTest(
                file_path=unrelated_test.resolve(),
                test_name="test_unrelated",
                node_id=unrelated_node_id,
                dependencies=set(),
                fixtures=set(),
            ),
        }

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                side_effect=[("same-head", "base-1"), ("same-head", "base-2"), ("same-head", "base-3")],
            ) as fetch_shas_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._prefetch_pr_diffs",
                return_value=({"utils.py": "@@ -1 +1 @@\n-old\n+new\n"}, {"utils.py": "modified"}),
            ) as prefetch_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._extract_modified_symbols",
                side_effect=AssertionError("_extract_modified_symbols must not run when PR base SHA drift persists"),
            ),
        ):
            impact = analyzer.analyze_impact(changed_files=[utils_file])

        assert fetch_shas_mock.call_count == 3, (
            f"persistent PR base SHA drift must consume all 3 SHA observations, got {fetch_shas_mock.call_count}"
        )
        assert prefetch_mock.call_count == 2, (
            f"persistent PR base SHA drift must run _prefetch_pr_diffs twice before failing closed, "
            f"got {prefetch_mock.call_count}"
        )
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"persistent PR base SHA drift must fail closed and run tests, got {impact}"
        )
        assert affected_node_ids == {dep_node_id, unrelated_node_id}, (
            f"persistent PR base SHA drift must flag all marked tests, got {affected_node_ids}"
        )

    def test_fetch_merge_base_sha_uses_verified_pr_base_ref_over_base_branch(self) -> None:
        """_fetch_merge_base_sha compares against pr_base_ref instead of stale base_branch when supplied."""
        compare_response = MagicMock()
        compare_response.__enter__.return_value = compare_response
        compare_response.read.return_value = json.dumps({"merge_base_commit": {"sha": "verified-mb"}}).encode()

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
            return_value=compare_response,
        ) as urlopen_mock:
            merge_base_sha = _fetch_merge_base_sha(
                github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
                base_branch="main",
                pr_head_ref="verified-head",
                pr_base_ref="verified-base",
            )

        assert merge_base_sha == "verified-mb", f"expected merge_base_sha='verified-mb', got {merge_base_sha!r}"
        requested_url = urlopen_mock.call_args.args[0].full_url
        assert "/compare/verified-base...verified-head" in requested_url, (
            f"expected GitHub compare URL to use verified-base...verified-head, got {requested_url}"
        )

    @pytest.mark.parametrize(
        argnames=("old_utils_source", "new_utils_source", "test_source", "imported_symbols"),
        argvalues=[
            pytest.param(
                'class Example:\n    """Old class docstring."""\n    value = 1\n',
                'class Example:\n    """New class docstring."""\n    value = 1\n',
                (
                    "import pytest\n"
                    "from utils import Example\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_helper() -> None:\n"
                    '    assert "Old class docstring." in vars(Example).values()\n'
                ),
                {"Example"},
                id="vars-reads-class-docstring",
            ),
            pytest.param(
                'class Example:\n    """Old class docstring."""\n    value = 1\n',
                'class Example:\n    """New class docstring."""\n    value = 1\n',
                (
                    "import pytest\n"
                    "from utils import Example\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_helper() -> None:\n"
                    '    assert "Old class docstring." in Example.__dict__.values()\n'
                ),
                {"Example"},
                id="dunder-dict-reads-class-docstring",
            ),
            pytest.param(
                'def helper() -> int:\n    """Old helper docstring."""\n    return 1\n',
                'def helper() -> int:\n    """New helper docstring."""\n    return 1\n',
                (
                    "import pytest\n"
                    "from utils import helper\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_helper() -> None:\n"
                    "    help(helper)\n"
                ),
                {"helper"},
                id="help-reads-function-docstring",
            ),
        ],
    )
    def test_vars_dunder_dict_and_help_disable_docstring_stripping(
        self,
        git_repo: Path,
        old_utils_source: str,
        new_utils_source: str,
        test_source: str,
        imported_symbols: set[str],
    ) -> None:
        """vars(Example), Example.__dict__, and help(helper) prevent docstring-only edits from skipping tests."""
        analyzer, utils_path = build_analyzer_in_git_repo(
            git_repo=git_repo,
            old_utils_source=old_utils_source,
            new_utils_source=new_utils_source,
            test_source=test_source,
            analyzer_cls=MarkerTestAnalyzer,
            marked_test_cls=MarkedTest,
            imported_symbols=imported_symbols,
        )

        impact = analyzer.analyze_impact(changed_files=[utils_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"runtime docstring reader ({imported_symbols}) must keep docstring-only edit behavioral, got {impact}"
        )
        assert affected_node_ids == {"tests/test_sample.py::test_helper"}, (
            f"expected tests/test_sample.py::test_helper flagged for docstring-only edit, got {affected_node_ids}"
        )

    def test_property_edit_keeps_reader_method_with_docstring_edit_in_modified_members(
        self,
        git_repo: Path,
    ) -> None:
        """Reader.read() accessing @property self.value stays in modified_members when value changes."""
        old_source = textwrap.dedent('''\
            class Reader:
                @property
                def value(self) -> int:
                    return 1

                def read(self) -> int:
                    """Old docstring."""
                    return self.value
        ''')
        new_source = textwrap.dedent('''\
            class Reader:
                @property
                def value(self) -> int:
                    return 2

                def read(self) -> int:
                    """New docstring."""
                    return self.value
        ''')
        commit_repo_files(repo_path=git_repo, files={"reader.py": old_source}, message="base")
        feature_paths = create_feature_commit(repo_path=git_repo, files={"reader.py": new_source}, message="head")

        classification = _extract_modified_symbols(
            file_path=feature_paths["reader.py"],
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )

        assert classification is not None, "expected SymbolClassification for property edit in Reader"
        assert classification.modified_symbols == {"Reader"}, (
            f"expected Reader in modified_symbols, got {classification.modified_symbols}"
        )
        assert classification.modified_members == {"Reader": {"value", "read"}}, (
            f"property edit must keep Reader.read in modified_members despite docstring-only edit on read(), "
            f"got {classification.modified_members}"
        )

    def test_deleted_top_level_single_segment_pytest_plugin_flags_root_scope_without_marking_external(
        self,
        git_repo: Path,
    ) -> None:
        """Deleting top-level smoke_plugin.py flags root conftest scope while external pytester is not a repo file."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "conftest.py": 'pytest_plugins = ["smoke_plugin", "pytester"]\n',
                "smoke_plugin.py": (
                    "import pytest\n\n@pytest.fixture()\ndef smoke_plugin_fixture() -> int:\n    return 1\n"
                ),
                "tests/test_sample.py": "def test_sample() -> None:\n    assert True\n",
            },
            message="base",
        )
        removed_plugin_path = remove_repo_file_on_branch(
            repo_path=git_repo,
            relative_path="smoke_plugin.py",
            message="remove smoke_plugin",
        )

        unresolved_modules: set[str] = set()
        resolved_plugin_paths = _discover_static_pytest_plugin_paths(
            conftest_path=base_paths["conftest.py"].resolve(),
            repo_root=git_repo.resolve(),
            unresolved_modules_out=unresolved_modules,
        )
        assert resolved_plugin_paths == set(), (
            f"deleted single-segment plugin and external plugin must not resolve on disk, got {resolved_plugin_paths}"
        )
        assert unresolved_modules == {"smoke_plugin", "pytester"}, (
            f"expected unresolved_modules={{'smoke_plugin', 'pytester'}}, got {unresolved_modules}"
        )

        node_id = "tests/test_sample.py::test_sample"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_sample.py"].resolve(),
                test_name="test_sample",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        pytester_candidate = git_repo.resolve() / "pytester.py"
        assert pytester_candidate not in analyzer.plugin_files, (
            f"external plugin 'pytester' must not be registered as a repo plugin file: {analyzer.plugin_files}"
        )

        impact = analyzer.analyze_impact(changed_files=[removed_plugin_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"deleting top-level single-segment pytest_plugins target smoke_plugin.py must flag root scope, "
            f"got {impact}"
        )
        assert affected_node_ids == {node_id}, (
            f"expected {node_id} flagged on smoke_plugin removal, got {affected_node_ids}"
        )

    def test_opaque_intermediate_does_not_skip_when_changed_file_has_unattributed_changes(
        self,
        tmp_path: Path,
    ) -> None:
        """Opaque intermediate importing an unmodified symbol must not skip when changed.py has unattributed edits."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True, exist_ok=True)
        conftest_path.write_text(data="import intermediate\n", encoding="utf-8")

        intermediate_path = tmp_path / "intermediate.py"
        intermediate_path.write_text(data="from changed import settings\n", encoding="utf-8")

        changed_file = tmp_path / "changed.py"
        changed_file.write_text(data="settings = []\n", encoding="utf-8")

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(data="def test_sample(my_fix: list[str]) -> None:\n    assert my_fix\n", encoding="utf-8")

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_sample",
            node_id="tests/test_sample.py::test_sample",
            dependencies={conftest_path, changed_file},
            fixtures={"my_fix"},
        )
        fixtures_dict: dict[str, Fixture] = {
            "my_fix": Fixture(name="my_fix", file_path=conftest_path, function_calls=set()),
        }
        classification = SymbolClassification(
            modified_symbols=set(),
            new_symbols=set(),
            has_unattributed_changes=True,
        )

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps={conftest_path: {intermediate_path}},
            modified_symbols_cache={changed_file: classification},
            fixtures_dict=fixtures_dict,
            repo_root=tmp_path,
            fallback_if_unresolved=False,
        )

        assert is_affected is True, (
            f"unattributed top-level change in changed.py must not be skipped through opaque intermediate, "
            f"got is_affected={is_affected} matching_deps={matching_deps}"
        )
        assert matching_deps, "expected non-empty matching_deps for unattributed change via opaque intermediate"

    def test_opaque_intermediate_module_scope_call_to_modified_symbol_flags_fixtureless_test(
        self,
        tmp_path: Path,
    ) -> None:
        """conftest importing intermediate that calls modified utility.configure() at import time flags fixtureless tests."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True, exist_ok=True)
        conftest_path.write_text(data="import intermediate\n", encoding="utf-8")

        intermediate_path = tmp_path / "intermediate.py"
        intermediate_path.write_text(
            data="from utility import configure\n\nconfigure()\n",
            encoding="utf-8",
        )

        utility_file = tmp_path / "utility.py"
        utility_file.write_text(data="def configure() -> None:\n    pass\n", encoding="utf-8")

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(data="def test_sample() -> None:\n    assert True\n", encoding="utf-8")

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_sample",
            node_id="tests/test_sample.py::test_sample",
            dependencies={conftest_path, utility_file},
            fixtures=set(),
        )
        classification = SymbolClassification(modified_symbols={"configure"}, new_symbols=set())

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=utility_file,
            marked_test=marked_test,
            conftest_symbol_imports={},
            conftest_opaque_deps={conftest_path: {intermediate_path}},
            modified_symbols_cache={utility_file: classification},
            fixtures_dict={},
            repo_root=tmp_path,
            fallback_if_unresolved=False,
        )

        assert is_affected is True, (
            f"module-scope call to modified configure() inside opaque intermediate must flag fixtureless test, "
            f"got is_affected={is_affected} matching_deps={matching_deps}"
        )
        assert matching_deps, "expected non-empty matching_deps for import-time call in opaque intermediate"

    @pytest.mark.parametrize(
        argnames=("old_source", "new_source", "expected_result"),
        argvalues=[
            pytest.param(
                "from setup_a import pytest_configure\n",
                "from setup_b import pytest_configure\n",
                (None, None),
                id="imported-pytest-hook-changed",
            ),
            pytest.param(
                "def hook_a(config):\n    return None\n\ndef hook_b(config):\n    return None\n\npytest_configure = hook_a\n",
                "def hook_a(config):\n    return None\n\ndef hook_b(config):\n    return None\n\npytest_configure = hook_b\n",
                (None, None),
                id="assigned-pytest-hook-changed",
            ),
            pytest.param(
                'def pytest_configure(config):\n    """Old hook docstring."""\n    return None\n',
                'def pytest_configure(config):\n    """New hook docstring."""\n    return None\n',
                (set(), set()),
                id="def-pytest-hook-docstring-only-filtered",
            ),
        ],
    )
    def test_conftest_pytest_hook_rebind_is_structural_while_def_docstring_edit_is_filtered(
        self,
        git_repo: Path,
        old_source: str,
        new_source: str,
        expected_result: tuple[set[str] | None, set[str] | None],
    ) -> None:
        """Rebinding pytest_configure via import or assignment is structural; docstring-only def edit stays filtered."""
        modified_items = extract_conftest_from_git_repo(
            git_repo=git_repo,
            old_source=old_source,
            new_source=new_source,
            extractor=_extract_modified_items_from_conftest,
        )

        assert modified_items == expected_result, (
            f"expected {expected_result} for conftest pytest_configure edit, got {modified_items}"
        )

    def test_run_local_mode_exits_nonzero_when_head_drifts_mid_run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        git_repo: Path,
    ) -> None:
        """run_local_mode returns (None, 1) when git HEAD changes between pinning and end of analysis."""
        commit_repo_files(
            repo_path=git_repo,
            files={
                "utils.py": "def helper() -> int:\n    return 1\n",
                "tests/test_sample.py": "def test_sample() -> None:\n    assert True\n",
            },
            message="base",
        )
        create_feature_commit(
            repo_path=git_repo,
            files={"utils.py": "def helper() -> int:\n    return 2\n"},
            message="feature change",
        )
        monkeypatch.chdir(git_repo)
        args = argparse.Namespace(markers="smoke", base="main", files=None)

        def drift_head_and_return(
            changed_files: list[Path],
            local_head_ref: str | None = None,
        ) -> MagicMock:
            assert changed_files, "expected changed files passed to analyze_impact"
            assert local_head_ref is not None, "expected pinned local_head_ref passed to analyze_impact"
            run_command(command=["git", "checkout", "-q", "main"], cwd=git_repo, check=True, verify_stderr=False)
            return MagicMock()

        mock_analyzer = MagicMock()
        mock_analyzer.marked_tests = {"tests/test_sample.py::test_sample": MagicMock()}
        mock_analyzer.analyze_impact.side_effect = drift_head_and_return

        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.MarkerTestAnalyzer",
            return_value=mock_analyzer,
        ):
            result, exit_code = run_local_mode(args=args)

        assert (result, exit_code) == (None, 1), (
            f"run_local_mode must exit nonzero (None, 1) when HEAD drifts mid-run, got {(result, exit_code)}"
        )

    @pytest.mark.parametrize(
        argnames="import_mode",
        argvalues=[
            pytest.param("symbol", id="symbol-imported-intermediate"),
            pytest.param("opaque", id="opaque-imported-intermediate"),
        ],
    )
    def test_unreadable_intermediate_fails_closed_even_when_resolved_and_no_fallback(
        self,
        tmp_path: Path,
        import_mode: str,
    ) -> None:
        """SyntaxError in a conftest intermediate returns None from _extract_file_imports and fails closed."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True, exist_ok=True)
        conftest_source = (
            "from changed import untouched\nfrom intermediate import broken_helper\n"
            if import_mode == "symbol"
            else "from changed import untouched\nimport intermediate\n"
        )
        conftest_path.write_text(data=conftest_source, encoding="utf-8")

        intermediate_path = tmp_path / "intermediate.py"
        intermediate_path.write_text(data="def broken(:\n", encoding="utf-8")

        changed_file = tmp_path / "changed.py"
        changed_file.write_text(
            data="def modified_fn() -> int:\n    return 1\n\ndef untouched() -> int:\n    return 2\n",
            encoding="utf-8",
        )

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(data="def test_sample() -> None:\n    assert True\n", encoding="utf-8")

        extracted = _extract_file_imports(file_path=intermediate_path, repo_root=tmp_path)
        assert extracted is None, f"expected None from _extract_file_imports on SyntaxError, got {extracted}"

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_sample",
            node_id="tests/test_sample.py::test_sample",
            dependencies={conftest_path, changed_file},
            fixtures=set(),
        )
        classification = SymbolClassification(modified_symbols={"modified_fn"}, new_symbols=set())
        # Direct non-overlapping import on the same conftest sets conftest_resolved=True before checking intermediates.
        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = (
            {conftest_path: {changed_file: {"untouched"}, intermediate_path: {"broken_helper"}}}
            if import_mode == "symbol"
            else {conftest_path: {changed_file: {"untouched"}}}
        )
        conftest_opaque_deps: dict[Path, set[Path]] = (
            {} if import_mode == "symbol" else {conftest_path: {intermediate_path}}
        )

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports=conftest_symbol_imports,
            conftest_opaque_deps=conftest_opaque_deps,
            modified_symbols_cache={changed_file: classification},
            fixtures_dict={},
            repo_root=tmp_path,
            fallback_if_unresolved=False,
        )

        assert is_affected is True, (
            f"unreadable intermediate ({import_mode}) must fail closed even with conftest_resolved=True "
            f"and fallback_if_unresolved=False, got is_affected={is_affected} matching_deps={matching_deps}"
        )
        assert any("unreadable intermediate" in dep for dep in matching_deps), (
            f"expected 'unreadable intermediate' in matching_deps, got {matching_deps}"
        )

    @pytest.mark.parametrize(
        argnames="is_checkout",
        argvalues=[
            pytest.param(False, id="api-mode"),
            pytest.param(True, id="checkout-mode"),
        ],
    )
    def test_pr_info_without_pr_head_ref_fails_closed_without_reading_disk(
        self,
        tmp_path: Path,
        is_checkout: bool,
    ) -> None:
        """Missing pr_head_ref with github_pr_info set returns None/(False, frozenset()) without reading disk."""
        changed_file = tmp_path / "changed.py"
        changed_file.write_text(data="def modified_fn() -> int:\n    return 1\n", encoding="utf-8")

        intermediate_path = tmp_path / "intermediate.py"
        intermediate_path.write_text(
            data="from changed import modified_fn\n\ndef safe_fn() -> int:\n    return 2\n",
            encoding="utf-8",
        )
        github_pr_info = {"repo": "org/repo", "pr_number": 42}

        with patch.object(
            target=Path,
            attribute="read_text",
            side_effect=AssertionError("must not read working-tree file when pr_head_ref is None"),
        ):
            source = _read_intermediate_source(
                file_path=intermediate_path,
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
                pr_head_ref=None,
                is_checkout=is_checkout,
            )
            extracted = _extract_file_imports(
                file_path=intermediate_path,
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
                pr_head_ref=None,
                is_checkout=is_checkout,
            )
            narrowing_result = _analyze_intermediate_narrowing(
                intermediate_path=intermediate_path,
                changed_file=changed_file,
                overlapping={"modified_fn"},
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
                pr_head_ref=None,
                is_checkout=is_checkout,
            )

        assert source is None, f"expected None from _read_intermediate_source without pr_head_ref, got {source!r}"
        assert extracted is None, f"expected None from _extract_file_imports without pr_head_ref, got {extracted}"
        assert narrowing_result == (False, frozenset()), (
            f"expected (False, frozenset()) from _analyze_intermediate_narrowing without pr_head_ref, "
            f"got {narrowing_result}"
        )

    @pytest.mark.parametrize(
        argnames=("intermediate_source", "classification", "expected_reason"),
        argvalues=[
            pytest.param(
                "from changed import untouched\n\ndef safe_helper() -> int:\n    return 2\n",
                SymbolClassification(modified_symbols=set(), new_symbols=set(), has_unattributed_changes=True),
                "unattributed transitive via",
                id="unattributed-changes-empty-modified-symbols",
            ),
            pytest.param(
                "from changed import configure\n\nconfigure()\n\ndef safe_helper() -> int:\n    return 2\n",
                SymbolClassification(modified_symbols={"configure"}, new_symbols=set()),
                "import-time transitive via",
                id="module-scope-call-to-modified-symbol",
            ),
            pytest.param(
                "import changed\n\ndef safe_helper() -> int:\n    return 2\n",
                SymbolClassification(modified_symbols={"configure"}, new_symbols=set()),
                "opaque transitive via",
                id="opaque-hop-with-modified-symbols",
            ),
        ],
    )
    def test_conftest_symbol_transitive_loop_fails_closed_for_fixtureless_test(
        self,
        tmp_path: Path,
        intermediate_source: str,
        classification: SymbolClassification,
        expected_reason: str,
    ) -> None:
        """conftest_syms transitive loop flags fixtureless tests on unattributed edits, import-time calls, and opaque hops."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True, exist_ok=True)
        conftest_path.write_text(data="from intermediate import safe_helper\n", encoding="utf-8")

        intermediate_path = tmp_path / "intermediate.py"
        intermediate_path.write_text(data=intermediate_source, encoding="utf-8")

        changed_file = tmp_path / "changed.py"
        changed_file.write_text(
            data="def configure() -> None:\n    pass\n\ndef untouched() -> int:\n    return 1\n",
            encoding="utf-8",
        )

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(data="def test_sample() -> None:\n    assert True\n", encoding="utf-8")

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_sample",
            node_id="tests/test_sample.py::test_sample",
            dependencies={conftest_path, changed_file},
            fixtures=set(),
        )

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={conftest_path: {intermediate_path: {"safe_helper"}}},
            conftest_opaque_deps={},
            modified_symbols_cache={changed_file: classification},
            fixtures_dict={},
            repo_root=tmp_path,
        )

        assert is_affected is True, (
            f"conftest_syms transitive case ({expected_reason}) must flag fixtureless test, "
            f"got is_affected={is_affected} matching_deps={matching_deps}"
        )
        assert any(expected_reason in dep for dep in matching_deps), (
            f"expected '{expected_reason}' in matching_deps, got {matching_deps}"
        )

    @pytest.mark.parametrize(
        argnames="import_mode",
        argvalues=[
            pytest.param("symbol", id="conftest-syms-path"),
            pytest.param("opaque", id="opaque-intermediate-path"),
        ],
    )
    def test_check_conftest_pathway_reuses_per_run_intermediate_caches_across_tests(
        self,
        tmp_path: Path,
        import_mode: str,
    ) -> None:
        """Shared file_imports_cache, intermediate_narrowing_cache, and pinned_file_cache avoid re-reading or re-analyzing."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True, exist_ok=True)
        conftest_source = (
            "from intermediate import safe_helper\n" if import_mode == "symbol" else "import intermediate\n"
        )
        conftest_path.write_text(data=conftest_source, encoding="utf-8")

        intermediate_path = tmp_path / "intermediate.py"
        intermediate_path.write_text(
            data=(
                "from changed import modified_fn\n\n"
                "def affected_helper() -> int:\n"
                "    return modified_fn()\n\n"
                "def safe_helper() -> int:\n"
                "    return 2\n"
            ),
            encoding="utf-8",
        )

        changed_file = tmp_path / "changed.py"
        changed_file.write_text(data="def modified_fn() -> int:\n    return 1\n", encoding="utf-8")

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(
            data="def test_first() -> None:\n    assert True\n\ndef test_second() -> None:\n    assert True\n",
            encoding="utf-8",
        )

        first_test = MarkedTest(
            file_path=test_file,
            test_name="test_first",
            node_id="tests/test_sample.py::test_first",
            dependencies={conftest_path, changed_file},
            fixtures=set(),
        )
        second_test = MarkedTest(
            file_path=test_file,
            test_name="test_second",
            node_id="tests/test_sample.py::test_second",
            dependencies={conftest_path, changed_file},
            fixtures=set(),
        )

        classification = SymbolClassification(modified_symbols={"modified_fn"}, new_symbols=set())
        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = (
            {conftest_path: {intermediate_path: {"safe_helper"}}} if import_mode == "symbol" else {}
        )
        conftest_opaque_deps: dict[Path, set[Path]] = (
            {} if import_mode == "symbol" else {conftest_path: {intermediate_path}}
        )
        file_imports_cache: dict[tuple[Path, str], tuple[dict[Path, set[str]], set[Path]] | None] = {}
        intermediate_narrowing_cache: dict[tuple[Path, Path, frozenset[str]], tuple[bool, frozenset[str]]] = {}
        pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] = {}

        original_read_text = Path.read_text
        intermediate_disk_reads: list[Path] = []

        def counting_read_text(path_obj: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if path_obj == intermediate_path:
                intermediate_disk_reads.append(path_obj)
            return original_read_text(self=path_obj, encoding=encoding, errors=errors)

        with (
            patch.object(target=Path, attribute="read_text", new=counting_read_text),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._analyze_intermediate_narrowing",
                wraps=_analyze_intermediate_narrowing,
            ) as mock_analyze,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_intermediate_source",
                wraps=_read_intermediate_source,
            ) as mock_read_source,
        ):
            first_result = _check_conftest_pathway(
                changed_file=changed_file,
                marked_test=first_test,
                conftest_symbol_imports=conftest_symbol_imports,
                conftest_opaque_deps=conftest_opaque_deps,
                modified_symbols_cache={changed_file: classification},
                fixtures_dict={},
                repo_root=tmp_path,
                intermediate_narrowing_cache=intermediate_narrowing_cache,
                pinned_file_cache=pinned_file_cache,
                file_imports_cache=file_imports_cache,
            )
            first_read_source_calls = mock_read_source.call_count
            second_result = _check_conftest_pathway(
                changed_file=changed_file,
                marked_test=second_test,
                conftest_symbol_imports=conftest_symbol_imports,
                conftest_opaque_deps=conftest_opaque_deps,
                modified_symbols_cache={changed_file: classification},
                fixtures_dict={},
                repo_root=tmp_path,
                intermediate_narrowing_cache=intermediate_narrowing_cache,
                pinned_file_cache=pinned_file_cache,
                file_imports_cache=file_imports_cache,
            )

        assert first_result == (False, []), (
            f"expected first {import_mode} check to resolve safely as (False, []), got {first_result}"
        )
        assert second_result == (False, []), (
            f"expected second {import_mode} check to resolve safely as (False, []), got {second_result}"
        )
        assert mock_analyze.call_count == 1, (
            f"expected _analyze_intermediate_narrowing called once across two tests ({import_mode}), "
            f"got {mock_analyze.call_count}"
        )
        assert mock_read_source.call_count == first_read_source_calls, (
            f"expected second _check_conftest_pathway call ({import_mode}) to skip _read_intermediate_source "
            f"via file_imports_cache/intermediate_narrowing_cache, got {mock_read_source.call_count} "
            f"vs {first_read_source_calls}"
        )
        assert intermediate_disk_reads == [intermediate_path], (
            f"expected intermediate.py read from disk once via pinned_file_cache ({import_mode}), "
            f"got {len(intermediate_disk_reads)} reads"
        )
        assert (intermediate_path, "disk") in file_imports_cache, (
            f"expected (intermediate_path, 'disk') cached in file_imports_cache, got {file_imports_cache}"
        )
        assert (intermediate_path, changed_file, frozenset({"modified_fn"})) in intermediate_narrowing_cache, (
            f"expected narrowing key cached in intermediate_narrowing_cache, got {intermediate_narrowing_cache}"
        )
        assert ("disk", intermediate_path) in pinned_file_cache, (
            f"expected ('disk', intermediate_path) cached in pinned_file_cache, got {pinned_file_cache}"
        )

    def test_check_conftest_pathway_flags_import_time_risk_without_classification_and_caches_missing_file(
        self,
        tmp_path: Path,
    ) -> None:
        """classification=None flags import-time call in symbol-imported intermediate and missing disk read caches (None, True)."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True, exist_ok=True)
        conftest_path.write_text(data="from intermediate import safe_helper\n", encoding="utf-8")

        intermediate_path = tmp_path / "intermediate.py"
        intermediate_path.write_text(
            data=("from changed import configure\n\nconfigure()\n\ndef safe_helper() -> int:\n    return 2\n"),
            encoding="utf-8",
        )

        changed_file = tmp_path / "changed.py"
        changed_file.write_text(data="def configure() -> None:\n    pass\n", encoding="utf-8")

        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(data="def test_fixtureless() -> None:\n    assert True\n", encoding="utf-8")

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_fixtureless",
            node_id="tests/test_sample.py::test_fixtureless",
            dependencies={conftest_path, changed_file},
            fixtures=set(),
        )
        pinned_file_cache: dict[tuple[str, Path], tuple[str | None, bool]] = {}

        is_affected, matching_deps = _check_conftest_pathway(
            changed_file=changed_file,
            marked_test=marked_test,
            conftest_symbol_imports={conftest_path: {intermediate_path: {"safe_helper"}}},
            conftest_opaque_deps={},
            modified_symbols_cache={changed_file: None},
            fixtures_dict={},
            repo_root=tmp_path,
            pinned_file_cache=pinned_file_cache,
        )

        assert is_affected is True, (
            f"expected fixtureless test flagged for import-time call with classification=None, "
            f"got is_affected={is_affected}, matching_deps={matching_deps}"
        )
        assert any("import-time risk" in dep for dep in matching_deps), (
            f"expected 'import-time risk' in matching_deps, got {matching_deps}"
        )

        missing_intermediate = tmp_path / "missing_intermediate.py"
        missing_source = _read_intermediate_source(
            file_path=missing_intermediate,
            repo_root=tmp_path,
            pinned_file_cache=pinned_file_cache,
        )
        assert missing_source is None, f"expected None for missing disk file, got {missing_source!r}"
        assert pinned_file_cache.get(("disk", missing_intermediate)) == (None, True), (
            f"expected pinned_file_cache entry (None, True) for missing disk file, "
            f"got {pinned_file_cache.get(('disk', missing_intermediate))!r}"
        )
        cached_pinned_status = _read_pinned_repo_file_with_status(
            file_path=missing_intermediate,
            repo_root=tmp_path,
            file_cache=pinned_file_cache,
        )
        assert cached_pinned_status == (None, True), (
            f"expected _read_pinned_repo_file_with_status to read cached (None, True), got {cached_pinned_status!r}"
        )


class TestCodeRabbitRound7Regressions:
    """Regression tests for CodeRabbit round-7 production fixes (#3-#8)."""

    def test_submodule_import_flags_test_when_parent_package_mode_changes(self, git_repo: Path) -> None:
        """``from pkg import submod`` where ``pkg/submod.py`` imports ``MODE`` flags test when ``pkg/__init__.py::MODE`` changes."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": 'MODE = "v1"\n',
                "pkg/submod.py": "from pkg import MODE\n\ndef read_mode() -> str:\n    return MODE\n",
                "tests/test_submod.py": (
                    "import pytest\n"
                    "from pkg import submod\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_submod() -> None:\n"
                    '    assert submod.read_mode() == "v1"\n'
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"pkg/__init__.py": 'MODE = "v2"\n'},
            message="update pkg MODE",
        )
        pkg_init_path = feature_paths["pkg/__init__.py"].resolve()
        pkg_submod_path = base_paths["pkg/submod.py"].resolve()
        test_path = base_paths["tests/test_submod.py"].resolve()

        visitor = ImportVisitor()
        visitor.visit(node=ast.parse(source=test_path.read_text(encoding="utf-8")))
        symbol_imports, opaque_deps = _resolve_visitor_symbol_imports(visitor=visitor, repo_root=git_repo.resolve())
        assert symbol_imports == {}, f"expected empty symbol_imports for submodule import, got {symbol_imports}"
        assert {pkg_init_path, pkg_submod_path} <= opaque_deps, (
            f"expected both parent package and submodule in opaque_deps, got {opaque_deps}"
        )

        node_id = "tests/test_submod.py::test_submod"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_submod",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[pkg_init_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"editing MODE in pkg/__init__.py must flag test importing 'from pkg import submod', got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    @pytest.mark.parametrize(
        argnames="backend",
        argvalues=[
            pytest.param("git", id="git-ls-tree-symlink-mode"),
            pytest.param("github-api", id="github-contents-api-symlink-type"),
            pytest.param("disk", id="disk-path-symlink"),
        ],
    )
    def test_pinned_symlink_rejected_and_conftest_pathway_fails_closed(
        self,
        tmp_path: Path,
        backend: str,
    ) -> None:
        """Symlinks across git, GitHub Contents API, and disk return (None, False) and fail closed as unreadable intermediate."""
        conftest_path = tmp_path / "tests" / "conftest.py"
        conftest_path.parent.mkdir(parents=True, exist_ok=True)
        conftest_path.write_text(
            data="from changed import untouched\nfrom intermediate import helper\n",
            encoding="utf-8",
        )
        changed_file = tmp_path / "changed.py"
        changed_file.write_text(
            data="def modified_fn() -> int:\n    return 1\n\ndef untouched() -> int:\n    return 2\n",
            encoding="utf-8",
        )
        test_file = tmp_path / "tests" / "test_sample.py"
        test_file.write_text(data="def test_sample() -> None:\n    assert True\n", encoding="utf-8")

        target_file = tmp_path / "target_module.py"
        target_file.write_text(data="def helper() -> int:\n    return 1\n", encoding="utf-8")
        intermediate_path = tmp_path / "intermediate.py"
        if backend == "disk":
            intermediate_path.symlink_to(target_file)
        else:
            intermediate_path.write_text(data="def helper() -> int:\n    return 1\n", encoding="utf-8")

        marked_test = MarkedTest(
            file_path=test_file,
            test_name="test_sample",
            node_id="tests/test_sample.py::test_sample",
            dependencies={conftest_path, changed_file},
            fixtures=set(),
        )
        classification = SymbolClassification(modified_symbols={"modified_fn"}, new_symbols=set())
        conftest_symbol_imports: dict[Path, dict[Path, set[str]]] = {
            conftest_path: {changed_file: {"untouched"}, intermediate_path: {"helper"}},
        }

        if backend == "git":

            def dispatch_git_symlink(command: list[str], **_kwargs: object) -> tuple[bool, str, str]:
                subcommand = command[1]
                if subcommand == "show":
                    return True, "target_module.py", ""
                if subcommand == "ls-tree":
                    return True, "120000 blob abcdef1234567890\tintermediate.py\n", ""
                raise AssertionError(f"unexpected git subcommand {subcommand!r} in {command}")

            with patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
                side_effect=dispatch_git_symlink,
            ):
                pinned_status = _read_pinned_repo_file_with_status(
                    file_path=intermediate_path,
                    repo_root=tmp_path,
                    local_head_ref="deadbeef",
                )
                is_affected, matching_deps = _check_conftest_pathway(
                    changed_file=changed_file,
                    marked_test=marked_test,
                    conftest_symbol_imports=conftest_symbol_imports,
                    conftest_opaque_deps={},
                    modified_symbols_cache={changed_file: classification},
                    fixtures_dict={},
                    repo_root=tmp_path,
                    local_head_ref="deadbeef",
                    fallback_if_unresolved=False,
                )
        elif backend == "github-api":
            symlink_payload = {
                "type": "symlink",
                "target": "target_module.py",
                "encoding": "base64",
                "content": base64.b64encode(b"target_module.py").decode(),
            }
            github_pr_info = {"repo": "owner/repo", "pr_number": 7, "token": "token"}

            def build_symlink_response(*_args: object, **_kwargs: object) -> MagicMock:
                response = MagicMock()
                response.__enter__.return_value = response
                response.read.return_value = json.dumps(symlink_payload).encode()
                return response

            with patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                side_effect=build_symlink_response,
            ):
                pinned_status = _read_pinned_repo_file_with_status(
                    file_path=intermediate_path,
                    repo_root=tmp_path,
                    github_pr_info=github_pr_info,
                    pr_head_ref="headsha",
                    is_checkout=False,
                )
                is_affected, matching_deps = _check_conftest_pathway(
                    changed_file=changed_file,
                    marked_test=marked_test,
                    conftest_symbol_imports=conftest_symbol_imports,
                    conftest_opaque_deps={},
                    modified_symbols_cache={changed_file: classification},
                    fixtures_dict={},
                    repo_root=tmp_path,
                    github_pr_info=github_pr_info,
                    pr_head_ref="headsha",
                    is_checkout=False,
                    fallback_if_unresolved=False,
                )
        else:
            pinned_status = _read_pinned_repo_file_with_status(
                file_path=intermediate_path,
                repo_root=tmp_path,
            )
            is_affected, matching_deps = _check_conftest_pathway(
                changed_file=changed_file,
                marked_test=marked_test,
                conftest_symbol_imports=conftest_symbol_imports,
                conftest_opaque_deps={},
                modified_symbols_cache={changed_file: classification},
                fixtures_dict={},
                repo_root=tmp_path,
                fallback_if_unresolved=False,
            )

        assert pinned_status == (None, False), (
            f"expected (None, False) when rejecting {backend} symlink, got {pinned_status!r}"
        )
        assert is_affected is True, (
            f"{backend} symlink intermediate must fail closed in _check_conftest_pathway, "
            f"got is_affected={is_affected} matching_deps={matching_deps}"
        )
        assert any("unreadable intermediate" in dep for dep in matching_deps), (
            f"expected 'unreadable intermediate' for {backend} symlink, got {matching_deps}"
        )

    @pytest.mark.parametrize(
        argnames="pr_diffs_cache",
        argvalues=[
            pytest.param({}, id="empty-snapshot-cache"),
            pytest.param({"other.py": "@@ -1 +1 @@\n-old\n+new\n"}, id="cache-missing-target-path"),
        ],
    )
    def test_pr_diffs_cache_miss_returns_none_without_live_diff_fallback(
        self,
        tmp_path: Path,
        pr_diffs_cache: dict[str, str],
    ) -> None:
        """Non-None pr_diffs_cache missing target path returns None without calling get_pr_file_diff or git diff."""
        target_file = tmp_path / "utils.py"
        target_file.write_text(data="def helper() -> int:\n    return 1\n", encoding="utf-8")
        github_pr_info = {"repo": "owner/repo", "pr_number": 7, "token": "token"}

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.get_pr_file_diff",
                return_value="@@ -1 +1 @@\n-old\n+new\n",
            ) as get_pr_diff_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.run_command",
                return_value=(True, "@@ -1 +1 @@\n-old\n+new\n", ""),
            ) as run_command_mock,
        ):
            diff_content = _get_diff_content(
                file_path=target_file,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
                pr_diffs_cache=pr_diffs_cache,
                pr_head_ref="headsha",
            )
            modified_functions = _get_modified_function_names(
                file_path=target_file,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=github_pr_info,
                pr_diffs_cache=pr_diffs_cache,
                is_checkout=True,
                pr_head_ref="headsha",
            )

        assert diff_content is None, (
            f"expected _get_diff_content to return None on pr_diffs_cache miss, got {diff_content!r}"
        )
        assert modified_functions is None, (
            f"expected _get_modified_function_names to return None on pr_diffs_cache miss, got {modified_functions!r}"
        )
        get_pr_diff_mock.assert_not_called()
        run_command_mock.assert_not_called()

    def test_deleted_dotted_pytest_plugin_with_remaining_data_dir_records_unresolved_and_flags_scope(
        self,
        git_repo: Path,
    ) -> None:
        """Deleting plugins/status.py while plugins/status/data.txt exists records unresolved module and flags conftest scope."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/conftest.py": 'pytest_plugins = ["plugins.status"]\n',
                "plugins/__init__.py": "",
                "plugins/status.py": (
                    "import pytest\n\n@pytest.fixture()\ndef status_fixture() -> int:\n    return 1\n"
                ),
                "plugins/status/data.txt": "keep directory present after status.py removal\n",
                "tests/test_in_scope.py": "def test_in_scope() -> None:\n    assert True\n",
                "other/test_out_of_scope.py": "def test_out_of_scope() -> None:\n    assert True\n",
            },
            message="base",
        )
        removed_plugin_path = remove_repo_file_on_branch(
            repo_path=git_repo,
            relative_path="plugins/status.py",
            message="remove plugins/status.py",
        )
        assert (git_repo / "plugins" / "status" / "data.txt").is_file(), (
            "plugins/status/data.txt must remain on disk so plugins/status/ directory still exists"
        )

        unresolved_modules: set[str] = set()
        resolved_plugin_paths = _discover_static_pytest_plugin_paths(
            conftest_path=base_paths["tests/conftest.py"].resolve(),
            repo_root=git_repo.resolve(),
            unresolved_modules_out=unresolved_modules,
        )
        assert resolved_plugin_paths == set(), (
            f"expected empty resolved_plugin_paths when plugins/status.py is deleted and no __init__.py exists, "
            f"got {resolved_plugin_paths}"
        )
        assert unresolved_modules == {"plugins.status"}, (
            f"expected unresolved_modules={{'plugins.status'}}, got {unresolved_modules}"
        )

        in_scope_node = "tests/test_in_scope.py::test_in_scope"
        out_of_scope_node = "other/test_out_of_scope.py::test_out_of_scope"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            in_scope_node: MarkedTest(
                file_path=base_paths["tests/test_in_scope.py"].resolve(),
                test_name="test_in_scope",
                node_id=in_scope_node,
            ),
            out_of_scope_node: MarkedTest(
                file_path=base_paths["other/test_out_of_scope.py"].resolve(),
                test_name="test_out_of_scope",
                node_id=out_of_scope_node,
            ),
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[removed_plugin_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"removing plugins/status.py referenced by tests/conftest.py must flag tests in scope, got {impact}"
        )
        assert affected_node_ids == {in_scope_node}, (
            f"expected only declaring conftest scope ({in_scope_node}) flagged, got {affected_node_ids}"
        )

    def test_assigned_and_opaque_pytest_hook_bindings_traverse_and_fail_closed(self, git_repo: Path) -> None:
        """``pytest_configure = configure`` traverses to ``configure`` and opaque hook bindings fail closed unless cleared."""
        alias_tree = ast.parse(
            source=textwrap.dedent("""\
                def configure(config: object) -> int:
                    return 1


                def unrelated() -> int:
                    return 2


                pytest_configure = configure
            """)
        )
        assert (
            _scope_entry_depends_on_items(
                ancestor_trees=[],
                local_trees=[alias_tree],
                modified_fixtures=set(),
                modified_functions={"configure"},
            )
            is True
        ), "editing configure() must traverse pytest_configure -> configure via _scope_entry_depends_on_items"
        assert (
            _scope_entry_depends_on_items(
                ancestor_trees=[],
                local_trees=[alias_tree],
                modified_fixtures=set(),
                modified_functions={"unrelated"},
            )
            is False
        ), "editing unrelated() must not trigger pytest_configure = configure dependency"

        opaque_hook_tree = ast.parse(
            source=textwrap.dedent("""\
                def make_hook() -> object:
                    return lambda config: None


                def unrelated() -> int:
                    return 2


                pytest_configure = make_hook()
            """)
        )
        assert (
            _scope_entry_depends_on_items(
                ancestor_trees=[],
                local_trees=[opaque_hook_tree],
                modified_fixtures=set(),
                modified_functions={"unrelated"},
            )
            is True
        ), "opaque hook binding pytest_configure = make_hook() must fail closed"

        overwritten_hook_tree = ast.parse(
            source=textwrap.dedent("""\
                def make_hook() -> object:
                    return lambda config: None


                def clean_hook(config: object) -> int:
                    return 1


                def unrelated() -> int:
                    return 2


                pytest_configure = make_hook()
                pytest_configure = clean_hook
            """)
        )
        assert (
            _scope_entry_depends_on_items(
                ancestor_trees=[],
                local_trees=[overwritten_hook_tree],
                modified_fixtures=set(),
                modified_functions={"unrelated"},
            )
            is False
        ), "unconditionally overwritten opaque hook binding must not fail closed for unrelated edit"
        assert (
            _scope_entry_depends_on_items(
                ancestor_trees=[],
                local_trees=[overwritten_hook_tree],
                modified_fixtures=set(),
                modified_functions={"clean_hook"},
            )
            is True
        ), "unconditionally overwritten hook binding must still traverse to clean_hook"

        deleted_hook_tree = ast.parse(
            source=textwrap.dedent("""\
                def make_hook() -> object:
                    return lambda config: None


                def unrelated() -> int:
                    return 2


                pytest_configure = make_hook()
                del pytest_configure
            """)
        )
        assert (
            _scope_entry_depends_on_items(
                ancestor_trees=[],
                local_trees=[deleted_hook_tree],
                modified_fixtures=set(),
                modified_functions={"unrelated"},
            )
            is False
        ), "unconditionally deleted opaque hook binding must not fail closed"

        base_conftest = textwrap.dedent("""\
            def configure(config: object) -> int:
                return 1


            pytest_configure = configure
        """)
        head_conftest = textwrap.dedent("""\
            def configure(config: object) -> int:
                return 2


            pytest_configure = configure
        """)
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/conftest.py": base_conftest,
                "tests/test_fixtureless.py": "def test_fixtureless() -> None:\n    assert True\n",
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"tests/conftest.py": head_conftest},
            message="edit configure body referenced by pytest_configure alias",
        )
        conftest_path = feature_paths["tests/conftest.py"].resolve()

        modified_items = _extract_modified_items_from_conftest(
            changed_file=conftest_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert modified_items == (None, None), (
            f"editing configure() bound via pytest_configure = configure must return (None, None), got {modified_items}"
        )

        node_id = "tests/test_fixtureless.py::test_fixtureless"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=base_paths["tests/test_fixtureless.py"].resolve(),
                test_name="test_fixtureless",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[conftest_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"editing configure() aliased to pytest_configure must flag fixtureless tests in scope, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    def test_intra_class_call_graph_tracks_custom_receiver_but_excludes_staticmethod(self) -> None:
        """Custom receiver ``instance`` tracks ``@property value -> read`` while ``@staticmethod helper(instance)`` does not."""
        module_tree = ast.parse(
            source=textwrap.dedent("""\
                import builtins


                class Reader:
                    @property
                    def value(self) -> int:
                        return 1

                    def read(instance) -> int:
                        return instance.value

                    @staticmethod
                    def helper(instance) -> int:
                        return instance.value

                    @builtins.staticmethod
                    def builtin_helper(instance) -> int:
                        return instance.value
            """)
        )
        class_node = module_tree.body[1]
        assert isinstance(class_node, ast.ClassDef), f"expected ClassDef node, got {type(class_node).__name__}"

        call_graph = _build_intra_class_call_graph(class_node=class_node)
        assert call_graph["read"] == {"value"}, (
            f"custom receiver 'instance' in read(instance) must track @property value, got {call_graph}"
        )
        assert call_graph["helper"] == set(), (
            f"@staticmethod helper(instance) must not treat 'instance' as class receiver, got {call_graph}"
        )
        assert call_graph["builtin_helper"] == set(), (
            f"@builtins.staticmethod builtin_helper(instance) must not treat 'instance' as class receiver, "
            f"got {call_graph}"
        )

        expanded_members = _expand_modified_members_transitively(
            directly_modified={"value"},
            internal_calls=call_graph,
        )
        assert expanded_members == {"value", "read"}, (
            f"modifying @property value must propagate to read(instance) only, not staticmethods: {expanded_members}"
        )

    def test_read_pinned_repo_file_disk_symlinked_dir_and_escape(self, tmp_path: Path) -> None:
        """Disk pinned reads reject symlinked intermediate dirs and repo escapes while confirming missing regular paths."""
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        outside_init = outside_dir / "__init__.py"
        outside_init.write_text(data="OUTSIDE_SENTINEL = True\n", encoding="utf-8")

        symlinked_package = repo_root / "evil_pkg"
        symlinked_package.symlink_to(outside_dir)

        symlinked_result = _read_pinned_repo_file_with_status(
            file_path=symlinked_package / "__init__.py",
            repo_root=repo_root,
        )
        assert symlinked_result == (None, False), (
            f"symlinked intermediate package dir pointing outside repo must fail closed, got {symlinked_result!r}"
        )

        escaped_result = _read_pinned_repo_file_with_status(
            file_path=repo_root / ".." / "outside" / "__init__.py",
            repo_root=repo_root,
        )
        assert escaped_result == (None, False), f"path escaping repo_root must fail closed, got {escaped_result!r}"

        real_dir = repo_root / "real_dir"
        real_dir.mkdir()
        (real_dir / "target.py").write_text(data="INSIDE_SENTINEL = True\n", encoding="utf-8")
        in_repo_symlink = repo_root / "link_in_repo"
        in_repo_symlink.symlink_to(real_dir)
        dotdot_symlink_result = _read_pinned_repo_file_with_status(
            file_path=repo_root / "nonexistent" / ".." / "link_in_repo" / "target.py",
            repo_root=repo_root,
        )
        assert dotdot_symlink_result == (None, False), (
            f"path with '..' across an in-repo symlink must fail closed, got {dotdot_symlink_result!r}"
        )

        missing_result = _read_pinned_repo_file_with_status(
            file_path=repo_root / "missing_pkg" / "__init__.py",
            repo_root=repo_root,
        )
        assert missing_result == (None, True), (
            f"confirmed missing regular path inside repo_root must return (None, True), got {missing_result!r}"
        )

    @pytest.mark.parametrize(
        argnames=("module_source", "expected_depends"),
        argvalues=[
            pytest.param(
                "pytest_configure = make_hook()\ndel pytest_configure.tmp_attr\n",
                True,
                id="del-attr-keeps-opaque-hook",
            ),
            pytest.param(
                "pytest_configure = make_hook()\ndel pytest_configure[0]\n",
                True,
                id="del-subscript-keeps-opaque-hook",
            ),
            pytest.param(
                "del holder[(pytest_configure := make_hook())]\n",
                True,
                id="del-walrus-records-opaque-hook",
            ),
            pytest.param(
                "pytest_configure = make_hook()\ndel pytest_configure\n",
                False,
                id="direct-del-clears-opaque-hook",
            ),
            pytest.param(
                "pytest_configure = make_hook()\ndel pytest_configure, holder[(pytest_configure := make_other_hook())]\n",
                True,
                id="del-then-walrus-rebinds-opaque-hook",
            ),
        ],
    )
    def test_scope_entry_delete_attr_subscript_and_walrus_hook_edge_cases(
        self,
        module_source: str,
        expected_depends: bool,
    ) -> None:
        """Attribute/subscript deletes keep opaque hooks, del walrus records them, and direct del clears them."""
        module_tree = ast.parse(module_source)
        result = _scope_entry_depends_on_items(
            ancestor_trees=[],
            local_trees=[module_tree],
            modified_fixtures=set(),
            modified_functions={"unrelated"},
        )
        assert result is expected_depends, (
            f"expected _scope_entry_depends_on_items={expected_depends} for {module_source!r}, got {result}"
        )

    @pytest.mark.parametrize(
        argnames="module_source",
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    import ext_hook as configure
                    if flag:
                        def configure(config):
                            pass
                    pytest_configure = configure
                """),
                id="conditional-def-after-import-alias",
            ),
            pytest.param(
                textwrap.dedent("""\
                    def clean_hook(config):
                        pass
                    if flag:
                        import ext_hook as hook_alias
                    else:
                        hook_alias = clean_hook
                    pytest_configure = hook_alias
                """),
                id="conditional-import-vs-clean-alias",
            ),
            pytest.param(
                textwrap.dedent("""\
                    from external import BaseHook
                    class MyHook(BaseHook):
                        pass
                    pytest_configure = MyHook
                """),
                id="classdef-with-external-base-hook-alias",
            ),
            pytest.param(
                textwrap.dedent("""\
                    @external_wrap
                    class MyHook:
                        pass
                    pytest_configure = MyHook
                """),
                id="decorated-classdef-hook-alias",
            ),
            pytest.param(
                textwrap.dedent("""\
                    @external_wrap
                    def configure(config):
                        pass
                    pytest_configure = configure
                """),
                id="decorated-funcdef-hook-alias",
            ),
        ],
    )
    def test_scope_entry_conditional_import_def_and_class_base_hook_aliases_fail_closed(
        self,
        module_source: str,
    ) -> None:
        """Conditional def/alias after import, external-base classes, and decorated defs/classes must fail closed."""
        module_tree = ast.parse(module_source)
        result = _scope_entry_depends_on_items(
            ancestor_trees=[],
            local_trees=[module_tree],
            modified_fixtures=set(),
            modified_functions={"unrelated"},
        )
        assert result is True, (
            f"opaque conditional import/def, external-base class, or decorated hook alias must fail closed for "
            f"{module_source!r}"
        )

    @pytest.mark.parametrize(
        argnames=("module_source", "expected_depends"),
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    @external_wrap
                    def pytest_configure(config):
                        pass
                """),
                True,
                id="decorated-pytest-hook-non-hookimpl-fails-closed",
            ),
            pytest.param(
                textwrap.dedent("""\
                    @pytest.hookimpl
                    def pytest_configure(config):
                        pass
                """),
                False,
                id="hookimpl-decorated-pytest-hook-stays-narrow",
            ),
            pytest.param(
                "pytest_configure: (pytest_configure := make_hook())\n",
                True,
                id="valueless-annassign-walrus-hook-fails-closed",
            ),
            pytest.param(
                "pytest_configure: Callable\n",
                False,
                id="plain-valueless-annassign-hook-stays-narrow",
            ),
        ],
    )
    def test_scope_entry_decorated_hook_and_valueless_annassign_edge_cases(
        self,
        module_source: str,
        expected_depends: bool,
    ) -> None:
        """Non-hookimpl hook decorators and walrus annotations fail closed while @pytest.hookimpl and plain annotations stay narrow."""
        module_tree = ast.parse(source=module_source)
        result = _scope_entry_depends_on_items(
            ancestor_trees=[],
            local_trees=[module_tree],
            modified_fixtures=set(),
            modified_functions={"unrelated"},
        )
        assert result is expected_depends, (
            f"expected _scope_entry_depends_on_items={expected_depends} for {module_source!r}, got {result}"
        )


class TestCodeRabbitRound8Regressions:
    """Regression tests for CodeRabbit round-8 production fixes."""

    def test_direct_opaque_import_of_package_init_not_cleared_by_conftest(self, git_repo: Path) -> None:
        """Conftest importing an unrelated pkg symbol must not clear a test's direct opaque import of pkg/__init__.py."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": (
                    'def settings() -> str:\n    return "v1"\n\ndef unrelated() -> int:\n    return 1\n'
                ),
                "pkg/settings.py": "SUBMODULE_FLAG = True\n",
                "tests/conftest.py": (
                    "import pytest\n"
                    "from pkg import unrelated\n\n"
                    "@pytest.fixture()\n"
                    "def unused_fixture() -> int:\n"
                    "    return unrelated()\n"
                ),
                "tests/test_pkg.py": (
                    "import pytest\n"
                    "from pkg import settings\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_pkg_settings() -> None:\n"
                    '    assert settings() == "v1"\n'
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": (
                    'def settings() -> str:\n    return "v2"\n\ndef unrelated() -> int:\n    return 1\n'
                ),
            },
            message="modify pkg settings",
        )
        pkg_init_path = feature_paths["pkg/__init__.py"].resolve()
        test_path = base_paths["tests/test_pkg.py"].resolve()
        node_id = "tests/test_pkg.py::test_pkg_settings"

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_pkg_settings",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        assert pkg_init_path in analyzer.marked_tests[node_id].direct_opaque_imports, (
            f"expected pkg/__init__.py in direct_opaque_imports, got {analyzer.marked_tests[node_id].direct_opaque_imports}"
        )

        impact = analyzer.analyze_impact(changed_files=[pkg_init_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"modifying pkg/__init__.py::settings() must flag test with direct opaque import, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"
        dependencies = impact.affected_tests[0]["dependencies"]
        assert any("direct opaque import" in dep for dep in dependencies), (
            f"expected 'direct opaque import' dependency reason, got {dependencies}"
        )

    def test_direct_opaque_import_additive_only_change_not_flagged(self, git_repo: Path) -> None:
        """Clean additive-only symbol addition to pkg/__init__.py must not flag a test with direct opaque import."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": (
                    'def settings() -> str:\n    return "v1"\n\ndef unrelated() -> int:\n    return 1\n'
                ),
                "pkg/settings.py": "SUBMODULE_FLAG = True\n",
                "tests/conftest.py": (
                    "import pytest\n"
                    "from pkg import unrelated\n\n"
                    "@pytest.fixture()\n"
                    "def unused_fixture() -> int:\n"
                    "    return unrelated()\n"
                ),
                "tests/test_pkg.py": (
                    "import pytest\n"
                    "from pkg import settings\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_pkg_settings() -> None:\n"
                    '    assert settings() == "v1"\n'
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": (
                    'def settings() -> str:\n    return "v1"\n\n'
                    "def unrelated() -> int:\n    return 1\n"
                    "def new_unused() -> int:\n    return 99\n"
                ),
            },
            message="add unused symbol to pkg init",
        )
        pkg_init_path = feature_paths["pkg/__init__.py"].resolve()
        test_path = base_paths["tests/test_pkg.py"].resolve()
        node_id = "tests/test_pkg.py::test_pkg_settings"

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_pkg_settings",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[pkg_init_path])
        assert impact.should_run_tests is False, (
            f"clean additive-only change to pkg/__init__.py must not flag test, got {impact}"
        )
        assert impact.affected_tests == [], f"expected no affected tests, got {impact.affected_tests}"

    @pytest.mark.parametrize(
        argnames=("fetcher_kind", "tree_mode", "expect_success"),
        argvalues=[
            pytest.param("fetch-old-file-source", "120000", False, id="fetch-old-rejects-symlink-120000"),
            pytest.param("fetch-old-file-source", "100644", True, id="fetch-old-accepts-regular-100644"),
            pytest.param("fetch-file-at-ref-with-status", "120000", False, id="fetch-at-ref-rejects-symlink-120000"),
            pytest.param("fetch-file-at-ref-with-status", "100644", True, id="fetch-at-ref-accepts-regular-100644"),
        ],
    )
    def test_github_contents_file_checked_against_pinned_tree_mode(
        self,
        tmp_path: Path,
        fetcher_kind: str,
        tree_mode: str,
        expect_success: bool,
    ) -> None:
        """GitHub Contents type='file' is rejected when pinned Git Trees mode is 120000 and accepted for 100644."""
        file_path = tmp_path / "pkg" / "module.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        expected_source = "def helper() -> int:\n    return 1\n"
        file_path.write_text(data=expected_source, encoding="utf-8")

        contents_response = build_json_response(
            payload={
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(expected_source.encode()).decode(),
            }
        )
        root_tree_response = build_json_response(
            payload={"tree": [{"path": "pkg", "mode": "040000", "type": "tree", "sha": "pkg-tree-sha"}]}
        )
        pkg_tree_response = build_json_response(
            payload={"tree": [{"path": "module.py", "mode": tree_mode, "type": "blob", "sha": "module-blob-sha"}]}
        )

        if fetcher_kind == "fetch-old-file-source":
            pinned_ref = "mergebasesha"
            with (
                patch(
                    target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_merge_base_sha",
                    return_value=pinned_ref,
                ),
                patch(
                    target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                    side_effect=[contents_response, root_tree_response, pkg_tree_response],
                ) as urlopen_mock,
            ):
                fetched_old = _fetch_old_file_source(
                    file_path=file_path,
                    base_branch="main",
                    repo_root=tmp_path,
                    github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
                    pr_head_ref="headsha",
                    pr_base_ref="basesha",
                )
            expected_old = expected_source if expect_success else None
            assert fetched_old == expected_old, (
                f"expected _fetch_old_file_source={expected_old!r} for tree mode {tree_mode}, got {fetched_old!r}"
            )
        else:
            pinned_ref = "headsha"
            with patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                side_effect=[contents_response, root_tree_response, pkg_tree_response],
            ) as urlopen_mock:
                fetched_at_ref = _fetch_file_at_ref_with_status(
                    file_path=file_path,
                    repo_root=tmp_path,
                    repo="owner/repo",
                    ref=pinned_ref,
                    token="token",
                )
            expected_pair = (expected_source, False) if expect_success else (None, False)
            assert fetched_at_ref == expected_pair, (
                f"expected _fetch_file_at_ref_with_status={expected_pair!r} for tree mode {tree_mode}, "
                f"got {fetched_at_ref!r}"
            )

        urls = [
            (call_entry.args[0] if call_entry.args else call_entry.kwargs["url"]).full_url
            for call_entry in urlopen_mock.call_args_list
        ]
        assert len(urls) == 3, f"expected Contents, root Git Trees, and pkg Git Trees API calls, got {urls}"
        assert urls[0].endswith(f"/contents/pkg/module.py?ref={pinned_ref}"), (
            f"expected Contents URL at pinned ref {pinned_ref}, got {urls[0]}"
        )
        assert urls[1].endswith(f"/git/trees/{pinned_ref}"), (
            f"expected root Git Trees URL at pinned ref {pinned_ref}, got {urls[1]}"
        )
        assert urls[2].endswith("/git/trees/pkg-tree-sha"), (
            f"expected child Git Trees URL for pkg tree SHA, got {urls[2]}"
        )

    @pytest.mark.parametrize(
        argnames="is_edited_rename",
        argvalues=[
            pytest.param(False, id="pure-rename-no-patch"),
            pytest.param(True, id="large-edited-rename-omitted-patch"),
        ],
    )
    def test_renamed_file_without_patch_classification_and_impact(
        self,
        tmp_path: Path,
        is_edited_rename: bool,
    ) -> None:
        """Pure renames return empty classification; large edited renames without patch fail closed and flag tests."""
        old_source = "def helper() -> int:\n    return 1\n"
        new_source = "def helper() -> int:\n    return 2\n" if is_edited_rename else old_source

        old_module_path = tmp_path / "libs" / "old_mod.py"
        new_module_path = tmp_path / "libs" / "new_mod.py"
        new_module_path.parent.mkdir(parents=True, exist_ok=True)
        new_module_path.write_text(data=new_source, encoding="utf-8")

        test_path = tmp_path / "tests" / "test_renamed.py"
        test_path.parent.mkdir(parents=True, exist_ok=True)
        test_path.write_text(
            data="import pytest\nfrom libs.new_mod import helper\n\n@pytest.mark.smoke\ndef test_helper() -> None:\n    assert helper() > 0\n",
            encoding="utf-8",
        )

        # Direct classification check on _extract_modified_symbols
        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=None,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            classification = _extract_modified_symbols(
                file_path=new_module_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
                file_status="renamed",
                previous_file_path=old_module_path,
            )

        if is_edited_rename:
            assert classification is None, (
                f"large edited rename with omitted patch must return None (fail closed), got {classification}"
            )
        else:
            assert classification == SymbolClassification(modified_symbols=set(), new_symbols=set()), (
                f"pure rename with identical base/head sources must return empty classification, got {classification}"
            )

        # End-to-end MarkerTestAnalyzer.analyze_impact in PR mode with omitted patch
        pr_files_response = build_pr_files_response(
            files_payload=[
                {
                    "filename": "libs/new_mod.py",
                    "previous_filename": "libs/old_mod.py",
                    "status": "renamed",
                    "contents_url": "https://api.github.com/repos/owner/repo/contents/libs/new_mod.py?ref=head-sha",
                }
            ]
        )
        old_contents_response = build_json_response(
            payload={
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(old_source.encode()).decode(),
            }
        )
        old_root_tree_response = build_json_response(
            payload={"tree": [{"path": "libs", "mode": "040000", "type": "tree", "sha": "old-libs-tree-sha"}]}
        )
        old_libs_tree_response = build_json_response(
            payload={"tree": [{"path": "old_mod.py", "mode": "100644", "type": "blob", "sha": "old-mod-blob-sha"}]}
        )
        new_contents_response = build_json_response(
            payload={
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(new_source.encode()).decode(),
            }
        )
        new_root_tree_response = build_json_response(
            payload={"tree": [{"path": "libs", "mode": "040000", "type": "tree", "sha": "new-libs-tree-sha"}]}
        )
        new_libs_tree_response = build_json_response(
            payload={"tree": [{"path": "new_mod.py", "mode": "100644", "type": "blob", "sha": "new-mod-blob-sha"}]}
        )

        node_id = "tests/test_renamed.py::test_helper"
        analyzer = MarkerTestAnalyzer(
            marker_expression="smoke",
            repo_root=tmp_path,
            base_branch="main",
            github_pr_info={"repo": "owner/repo", "pr_number": 7, "token": "token"},
        )
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path.resolve(),
                test_name="test_helper",
                node_id=node_id,
                dependencies={new_module_path.resolve()},
                fixtures=set(),
                symbol_imports={new_module_path.resolve(): {"helper"}},
            )
        }

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_pr_head_and_base_shas",
                return_value=("head-sha", "base-sha"),
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_merge_base_sha",
                return_value="merge-base-sha",
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                side_effect=[
                    pr_files_response,
                    old_contents_response,
                    old_root_tree_response,
                    old_libs_tree_response,
                    new_contents_response,
                    new_root_tree_response,
                    new_libs_tree_response,
                ],
            ) as urlopen_mock,
        ):
            impact = analyzer.analyze_impact(changed_files=[new_module_path])

        assert urlopen_mock.call_count == 7, (
            f"expected 7 GitHub API calls (PR files + old/new Contents and 2-level Git Trees walks), "
            f"got {urlopen_mock.call_count}"
        )

        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        if is_edited_rename:
            assert impact.should_run_tests is True, (
                f"large edited rename without patch must conservatively flag dependent test, got {impact}"
            )
            assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"
        else:
            assert impact.should_run_tests is False, (
                f"pure rename with identical base/head sources must not flag test, got {impact}"
            )
            assert affected_node_ids == set(), f"expected no affected tests for pure rename, got {affected_node_ids}"

    def test_staticmethod_forwarded_self_keeps_caller_in_modified_members_and_flags_test(
        self,
        git_repo: Path,
    ) -> None:
        """Forwarding self to a @staticmethod propagates @property edits to the caller and flags tests."""
        base_reader_source = textwrap.dedent("""\
            class Reader:
                @property
                def value(self) -> int:
                    return 1

                @staticmethod
                def read_value(instance) -> int:
                    return instance.value

                def read(self) -> int:
                    return self.read_value(self)

                def unrelated(self) -> int:
                    return 0
        """)
        updated_reader_source = base_reader_source.replace("return 1", "return 2")
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "reader.py": base_reader_source,
                "tests/test_reader.py": (
                    "import pytest\n"
                    "from reader import Reader\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_read() -> None:\n"
                    "    assert Reader().read() == 2\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"reader.py": updated_reader_source},
            message="modify property value",
        )
        reader_path = feature_paths["reader.py"].resolve()
        test_path = base_paths["tests/test_reader.py"].resolve()

        classification = _extract_modified_symbols(
            file_path=reader_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for modified property, got None"
        assert "Reader" in classification.modified_members, (
            f"expected member-level narrowing for Reader, got {classification.modified_members}"
        )
        assert {"value", "read_value", "read"} <= classification.modified_members["Reader"], (
            f"modifying @property value must propagate through staticmethod read_value to read, "
            f"got {classification.modified_members}"
        )
        assert "unrelated" not in classification.modified_members["Reader"], (
            f"unrelated method must stay excluded from modified_members, got {classification.modified_members}"
        )

        node_id = "tests/test_reader.py::test_read"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_read",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[reader_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"modifying @property value read via forwarded @staticmethod must flag Reader().read() test, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    @pytest.mark.parametrize(
        argnames="staticmethod_def",
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    @staticmethod
                    def read(self) -> int:
                        return self.value
                """),
                id="staticmethod-param-named-self",
            ),
            pytest.param(
                textwrap.dedent("""\
                    @staticmethod
                    def read(reader: Reader) -> int:
                        return reader.value
                """),
                id="staticmethod-class-annotated-param",
            ),
        ],
    )
    def test_staticmethod_self_or_class_annotated_param_tracks_modified_property(
        self,
        git_repo: Path,
        staticmethod_def: str,
    ) -> None:
        """@staticmethod with param named 'self' or annotated as class keeps 'read' in modified_members['Reader']."""
        indented_method = textwrap.indent(text=staticmethod_def, prefix="    ")
        base_reader_source = (
            "from __future__ import annotations\n\n\n"
            "class Reader:\n"
            "    @property\n"
            "    def value(self) -> int:\n"
            "        return 1\n\n"
            f"{indented_method}\n"
            "    def unrelated(self) -> int:\n"
            "        return 0\n"
        )
        updated_reader_source = base_reader_source.replace("return 1", "return 2")
        commit_repo_files(repo_path=git_repo, files={"reader.py": base_reader_source}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"reader.py": updated_reader_source},
            message="modify property value",
        )

        classification = _extract_modified_symbols(
            file_path=feature_paths["reader.py"].resolve(),
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for modified property, got None"
        assert "Reader" in classification.modified_members, (
            f"expected Reader in modified_members, got {classification.modified_members}"
        )
        assert {"value", "read"} <= classification.modified_members["Reader"], (
            f"modifying @property value must keep staticmethod 'read' in modified_members['Reader'], "
            f"got {classification.modified_members}"
        )
        assert "unrelated" not in classification.modified_members["Reader"], (
            f"unrelated method must stay excluded, got {classification.modified_members}"
        )

    @pytest.mark.parametrize(
        argnames="forwarding_body",
        argvalues=[
            pytest.param(
                "        args = (self,)\n        return Reader.read_value(*args)\n",
                id="starred-args-unpacking",
            ),
            pytest.param(
                "        fn = Reader.read_value\n        return fn(self)\n",
                id="first-class-staticmethod-reference",
            ),
        ],
    )
    def test_unresolvable_staticmethod_forwarding_falls_back_to_whole_class(
        self,
        git_repo: Path,
        forwarding_body: str,
    ) -> None:
        """Unresolvable staticmethod forwarding sets has_unresolved_staticmethod_forwarding and drops member narrowing."""
        base_reader_source = (
            "class Reader:\n"
            "    @property\n"
            "    def value(self) -> int:\n"
            "        return 1\n\n"
            "    @staticmethod\n"
            "    def read_value(instance) -> int:\n"
            "        return instance.value\n\n"
            "    def read(self) -> int:\n"
            f"{forwarding_body}\n"
            "    def unrelated(self) -> int:\n"
            "        return 0\n"
        )
        updated_reader_source = base_reader_source.replace("return 1", "return 2")

        parsed_tree = ast.parse(source=updated_reader_source)
        class_node = parsed_tree.body[0]
        assert isinstance(class_node, ast.ClassDef), f"expected ClassDef, got {type(class_node).__name__}"
        _, has_unresolved_forwarding = _analyze_intra_class_call_graph(class_node=class_node)
        assert has_unresolved_forwarding is True, (
            f"expected has_unresolved_staticmethod_forwarding=True for {forwarding_body!r}"
        )

        symbol_map = _build_line_to_symbol_map(source=updated_reader_source)
        assert symbol_map.class_members["Reader"].has_unresolved_staticmethod_forwarding is True, (
            "expected SymbolMap ClassMemberInfo to record has_unresolved_staticmethod_forwarding=True"
        )

        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "reader.py": base_reader_source,
                "tests/test_reader.py": (
                    "import pytest\n"
                    "from reader import Reader\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_unrelated_method() -> None:\n"
                    "    assert Reader().unrelated() == 0\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"reader.py": updated_reader_source},
            message="modify property value",
        )
        reader_path = feature_paths["reader.py"].resolve()
        test_path = base_paths["tests/test_reader.py"].resolve()

        classification = _extract_modified_symbols(
            file_path=reader_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for modified class, got None"
        assert "Reader" in classification.modified_symbols, (
            f"expected Reader in modified_symbols, got {classification.modified_symbols}"
        )
        assert "Reader" not in classification.modified_members, (
            f"unresolvable staticmethod forwarding must drop member narrowing for Reader, "
            f"got {classification.modified_members}"
        )

        node_id = "tests/test_reader.py::test_unrelated_method"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_unrelated_method",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[reader_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"dropping member narrowing for Reader must conservatively flag Reader().unrelated() test, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    @pytest.mark.parametrize(
        argnames=("tree_payloads", "expected_regular", "expected_suffixes"),
        argvalues=[
            pytest.param(
                [
                    {"tree": [{"path": "tests", "mode": "040000", "type": "tree", "sha": "tree-tests"}]},
                    {"tree": [{"path": "pkg", "mode": "040000", "type": "tree", "sha": "tree-pkg"}]},
                    {"tree": [{"path": "module.py", "mode": "100644", "type": "blob", "sha": "blob-mod"}]},
                ],
                True,
                ["/git/trees/pinned-sha", "/git/trees/tree-tests", "/git/trees/tree-pkg"],
                id="multi-level-regular-file-100644",
            ),
            pytest.param(
                [
                    {"tree": [{"path": "tests", "mode": "040000", "type": "tree", "sha": "tree-tests"}]},
                    {"tree": [{"path": "pkg", "mode": "040000", "type": "tree", "sha": "tree-pkg"}]},
                    {"tree": [{"path": "module.py", "mode": "120000", "type": "blob", "sha": "blob-symlink"}]},
                ],
                False,
                ["/git/trees/pinned-sha", "/git/trees/tree-tests", "/git/trees/tree-pkg"],
                id="multi-level-leaf-symlink-120000",
            ),
            pytest.param(
                [
                    {"tree": [{"path": "tests", "mode": "040000", "type": "tree", "sha": "tree-tests"}]},
                    {"tree": [{"path": "pkg", "mode": "120000", "type": "blob", "sha": "blob-dir-symlink"}]},
                ],
                False,
                ["/git/trees/pinned-sha", "/git/trees/tree-tests"],
                id="directory-symlink-on-pkg-rejected",
            ),
            pytest.param(
                [
                    {"tree": [{"path": "tests", "mode": "040000", "type": "tree", "sha": "tree-tests"}]},
                    {
                        "truncated": True,
                        "tree": [{"path": "pkg", "mode": "040000", "type": "tree", "sha": "tree-pkg"}],
                    },
                ],
                False,
                ["/git/trees/pinned-sha", "/git/trees/tree-tests"],
                id="truncated-tree-rejected",
            ),
        ],
    )
    def test_github_tree_walk_multi_level_symlinks_and_truncated_trees(
        self,
        tree_payloads: list[dict[str, object]],
        expected_regular: bool,
        expected_suffixes: list[str],
    ) -> None:
        """Multi-level Git Trees SHA walk validates every directory segment, leaf mode, and truncated flag."""
        responses = [build_json_response(payload=payload) for payload in tree_payloads]
        with patch(
            target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
            side_effect=responses,
        ) as urlopen_mock:
            is_regular = _is_github_regular_file_entry(
                repo="owner/repo",
                ref="pinned-sha",
                relative_path="tests/pkg/module.py",
                token="token",
            )

        assert is_regular is expected_regular, (
            f"expected _is_github_regular_file_entry={expected_regular}, got {is_regular}"
        )
        requested_urls = [
            (call_entry.args[0] if call_entry.args else call_entry.kwargs["url"]).full_url
            for call_entry in urlopen_mock.call_args_list
        ]
        assert len(requested_urls) == len(expected_suffixes), (
            f"expected {len(expected_suffixes)} Git Trees requests ({expected_suffixes}), got {requested_urls}"
        )
        for requested_url, expected_suffix in zip(requested_urls, expected_suffixes, strict=True):
            assert requested_url.endswith(expected_suffix), (
                f"expected Git Trees URL ending with {expected_suffix!r}, got {requested_url!r}"
            )

    def test_github_tree_check_mutable_ref_main_does_not_delegate_to_local_git(self, git_repo: Path) -> None:
        """Mutable ref 'main' must query GitHub Git Trees API instead of delegating to local git."""
        commit_repo_files(
            repo_path=git_repo,
            files={"tests/pkg/module.py": "def helper() -> int:\n    return 1\n"},
            message="commit regular file on local main",
        )
        tree_responses = [
            build_json_response(
                payload={"tree": [{"path": "tests", "mode": "040000", "type": "tree", "sha": "tree-tests"}]}
            ),
            build_json_response(
                payload={"tree": [{"path": "pkg", "mode": "040000", "type": "tree", "sha": "tree-pkg"}]}
            ),
            build_json_response(
                payload={"tree": [{"path": "module.py", "mode": "120000", "type": "blob", "sha": "blob-symlink"}]}
            ),
        ]

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._is_git_regular_file_entry",
                wraps=_is_git_regular_file_entry,
            ) as local_git_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer.urllib.request.urlopen",
                side_effect=tree_responses,
            ) as urlopen_mock,
        ):
            is_regular = _is_github_regular_file_entry(
                repo="owner/repo",
                ref="main",
                relative_path="tests/pkg/module.py",
                token="token",
                repo_root=git_repo,
            )

        assert local_git_mock.call_count == 0, (
            f"mutable ref 'main' must never delegate to local _is_git_regular_file_entry, "
            f"got {local_git_mock.call_count} call(s)"
        )
        assert is_regular is False, (
            "remote GitHub 120000 symlink on ref 'main' must be rejected despite local regular file on 'main'"
        )
        requested_urls = [
            (call_entry.args[0] if call_entry.args else call_entry.kwargs["url"]).full_url
            for call_entry in urlopen_mock.call_args_list
        ]
        assert requested_urls[0].endswith("/git/trees/main"), (
            f"expected GitHub Git Trees walk starting at ref 'main', got {requested_urls}"
        )

    def test_transitive_non_conftest_dependency_not_cleared_by_unrelated_conftest(self, git_repo: Path) -> None:
        """Unrelated conftest import from pkg must not clear test's transitive dependency via helpers -> pkg."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": (
                    'def settings() -> str:\n    return "v1"\n\ndef unrelated() -> int:\n    return 1\n'
                ),
                "helpers.py": "from pkg import settings\n\n\ndef run_settings() -> str:\n    return settings()\n",
                "tests/conftest.py": (
                    "import pytest\n"
                    "from pkg import unrelated\n\n"
                    "@pytest.fixture()\n"
                    "def unused_fixture() -> int:\n"
                    "    return unrelated()\n"
                ),
                "tests/test_pkg.py": (
                    "import pytest\n"
                    "from helpers import run_settings\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_transitive_settings() -> None:\n"
                    '    assert run_settings() == "v1"\n'
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": (
                    'def settings() -> str:\n    return "v2"\n\ndef unrelated() -> int:\n    return 1\n'
                ),
            },
            message="modify pkg settings",
        )
        pkg_init_path = feature_paths["pkg/__init__.py"].resolve()
        test_path = base_paths["tests/test_pkg.py"].resolve()
        node_id = "tests/test_pkg.py::test_transitive_settings"

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_transitive_settings",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        assert pkg_init_path in analyzer.marked_tests[node_id].test_file_dependencies, (
            f"expected pkg/__init__.py in test_file_dependencies, "
            f"got {analyzer.marked_tests[node_id].test_file_dependencies}"
        )

        impact = analyzer.analyze_impact(changed_files=[pkg_init_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"modifying pkg/__init__.py::settings() must flag tests/test_pkg.py via helpers.py, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    def test_direct_star_import_flags_additive_only_new_symbol(self, git_repo: Path) -> None:
        """Marked test doing 'from mod import *' must flag when mod.py adds a new symbol."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "mod.py": "def existing() -> int:\n    return 1\n",
                "tests/test_star.py": (
                    "import pytest\n"
                    "from mod import *\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_star_consumer() -> None:\n"
                    "    assert existing() == 1\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={
                "mod.py": "def existing() -> int:\n    return 1\ndef added_fn() -> int:\n    return 2\n",
            },
            message="add added_fn to mod",
        )
        mod_path = feature_paths["mod.py"].resolve()
        test_path = base_paths["tests/test_star.py"].resolve()
        node_id = "tests/test_star.py::test_star_consumer"

        classification = _extract_modified_symbols(
            file_path=mod_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for additive edit to mod.py, got None"
        assert classification.modified_symbols == set(), (
            f"expected additive-only edit with no modified_symbols, got {classification.modified_symbols}"
        )
        assert classification.has_unattributed_changes is False, (
            f"expected clean additive-only edit without unattributed changes, got {classification}"
        )
        assert classification.new_symbols == {"added_fn"}, (
            f"expected new_symbols={{'added_fn'}}, got {classification.new_symbols}"
        )

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_star_consumer",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        assert mod_path in analyzer.marked_tests[node_id].direct_star_imports, (
            f"expected mod.py in direct_star_imports, got {analyzer.marked_tests[node_id].direct_star_imports}"
        )

        impact = analyzer.analyze_impact(changed_files=[mod_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"adding a new symbol to star-imported mod.py must flag test, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"
        dependencies = impact.affected_tests[0]["dependencies"]
        assert any("direct opaque import" in dep for dep in dependencies), (
            f"expected 'direct opaque import' dependency reason, got {dependencies}"
        )

    @pytest.mark.parametrize(
        argnames=("added_symbol_name", "expected_affected"),
        argvalues=[
            pytest.param("settings", True, id="new-symbol-shadows-imported-submodule"),
            pytest.param("other_fn", False, id="unrelated-new-symbol-does-not-shadow"),
        ],
    )
    def test_direct_package_submodule_import_flags_only_shadowing_new_symbol(
        self,
        git_repo: Path,
        added_symbol_name: str,
        expected_affected: bool,
    ) -> None:
        """Adding 'settings' to pkg/__init__.py flags 'from pkg import settings', while 'other_fn' stays unflagged."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": "def existing() -> int:\n    return 1\n",
                "pkg/settings.py": "FLAG = True\n",
                "tests/test_pkg_submod.py": (
                    "import pytest\n"
                    "from pkg import settings\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_pkg_submodule() -> None:\n"
                    "    assert settings.FLAG is True\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={
                "pkg/__init__.py": (
                    f"def existing() -> int:\n    return 1\ndef {added_symbol_name}() -> int:\n    return 2\n"
                ),
            },
            message=f"add {added_symbol_name} to pkg/__init__.py",
        )
        pkg_init_path = feature_paths["pkg/__init__.py"].resolve()
        test_path = base_paths["tests/test_pkg_submod.py"].resolve()
        node_id = "tests/test_pkg_submod.py::test_pkg_submodule"

        classification = _extract_modified_symbols(
            file_path=pkg_init_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for additive edit to pkg/__init__.py"
        assert classification.modified_symbols == set(), (
            f"expected no modified_symbols for additive edit, got {classification.modified_symbols}"
        )
        assert classification.has_unattributed_changes is False, (
            f"expected clean additive-only edit without unattributed changes, got {classification}"
        )
        assert classification.new_symbols == {added_symbol_name}, (
            f"expected new_symbols={{{added_symbol_name!r}}}, got {classification.new_symbols}"
        )

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_pkg_submodule",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        assert analyzer.marked_tests[node_id].direct_package_submodule_imports.get(pkg_init_path) == {"settings"}, (
            f"expected pkg/__init__.py submodule import 'settings', "
            f"got {analyzer.marked_tests[node_id].direct_package_submodule_imports}"
        )

        impact = analyzer.analyze_impact(changed_files=[pkg_init_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is expected_affected, (
            f"expected should_run_tests={expected_affected} when adding {added_symbol_name!r} to pkg/__init__.py, "
            f"got {impact}"
        )
        expected_ids = {node_id} if expected_affected else set()
        assert affected_node_ids == expected_ids, (
            f"expected affected_node_ids={expected_ids} for added symbol {added_symbol_name!r}, got {affected_node_ids}"
        )

    def test_direct_opaque_import_of_conftest_flags_modified_helper(self, git_repo: Path) -> None:
        """Marked test doing 'import tests.conftest' flags when a non-fixture helper in tests/conftest.py changes."""
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "tests/conftest.py": (
                    "import pytest\n\n\n"
                    "def build_payload() -> int:\n"
                    "    return 1\n\n\n"
                    "@pytest.fixture()\n"
                    "def unused_fixture() -> int:\n"
                    "    return 10\n"
                ),
                "tests/test_conftest_opaque.py": (
                    "import pytest\n"
                    "import tests.conftest\n\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_uses_conftest_helper() -> None:\n"
                    "    assert tests.conftest.build_payload() == 1\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={
                "tests/conftest.py": (
                    "import pytest\n\n\n"
                    "def build_payload() -> int:\n"
                    "    return 2\n\n\n"
                    "@pytest.fixture()\n"
                    "def unused_fixture() -> int:\n"
                    "    return 10\n"
                ),
            },
            message="modify non-fixture helper in tests/conftest.py",
        )
        conftest_path = feature_paths["tests/conftest.py"].resolve()
        test_path = base_paths["tests/test_conftest_opaque.py"].resolve()
        node_id = "tests/test_conftest_opaque.py::test_uses_conftest_helper"

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_uses_conftest_helper",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        assert conftest_path in analyzer.marked_tests[node_id].direct_opaque_imports, (
            f"expected tests/conftest.py in direct_opaque_imports, "
            f"got {analyzer.marked_tests[node_id].direct_opaque_imports}"
        )

        impact = analyzer.analyze_impact(changed_files=[conftest_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"modifying non-fixture helper in opaquely imported tests/conftest.py must flag test, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"
        dependencies = impact.affected_tests[0]["dependencies"]
        assert any("direct opaque import" in dep for dep in dependencies), (
            f"expected 'direct opaque import' dependency reason, got {dependencies}"
        )

    def test_renamed_file_deletion_only_hunk_classifies_deleted_symbol(self, tmp_path: Path) -> None:
        """Renamed file with a deletion-only hunk must classify the deleted function instead of returning empty."""
        old_source = "def keep() -> int:\n    return 1\n\n\ndef removed_helper() -> int:\n    return 2\n"
        new_source = "def keep() -> int:\n    return 1\n"
        deletion_only_diff = (
            "@@ -1,6 +1,2 @@\n def keep() -> int:\n     return 1\n-\n-\n-def removed_helper() -> int:\n-    return 2\n"
        )
        old_file_path = tmp_path / "libs" / "old_mod.py"
        new_file_path = tmp_path / "libs" / "new_mod.py"
        new_file_path.parent.mkdir(parents=True, exist_ok=True)
        new_file_path.write_text(data=new_source, encoding="utf-8")

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=deletion_only_diff,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                return_value=old_source,
            ) as fetch_old_mock,
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._read_new_file_source",
                return_value=new_source,
            ),
        ):
            classification = _extract_modified_symbols(
                file_path=new_file_path,
                base_branch="main",
                repo_root=tmp_path,
                github_pr_info=None,
                file_status="renamed",
                previous_file_path=old_file_path,
            )

        assert fetch_old_mock.call_args is not None, "expected _fetch_old_file_source to be called for previous path"
        assert fetch_old_mock.call_args.kwargs["file_path"] == old_file_path, (
            f"expected old source lookup against previous_file_path={old_file_path}, "
            f"got {fetch_old_mock.call_args.kwargs}"
        )
        assert classification is not None, "expected SymbolClassification for deletion-only hunk on renamed file"
        assert "removed_helper" in classification.modified_symbols, (
            f"expected deleted function 'removed_helper' in modified_symbols, got {classification.modified_symbols}"
        )
        assert "keep" not in classification.modified_symbols, (
            f"unchanged function 'keep' must not be in modified_symbols, got {classification.modified_symbols}"
        )
        assert classification.new_symbols == set(), (
            f"expected empty new_symbols for pure deletion, got {classification.new_symbols}"
        )

    def test_renamed_file_without_previous_file_path_returns_none_from_old_source(self, git_repo: Path) -> None:
        """Renamed file with previous_file_path=None must return None from get_old_source without reading dest."""
        unrelated_prior_dest = "def unrelated_prior() -> int:\n    return 99\n"
        new_dest_source = "def keep() -> int:\n    return 1\n"
        commit_repo_files(
            repo_path=git_repo,
            files={"libs/dest.py": unrelated_prior_dest},
            message="base with unrelated file at destination path",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"libs/dest.py": new_dest_source},
            message="replace dest path via rename",
        )
        dest_path = feature_paths["libs/dest.py"].resolve()
        deletion_only_diff = (
            "@@ -1,5 +1,2 @@\n def keep() -> int:\n     return 1\n-\n-def dropped_fn() -> int:\n-    return 2\n"
        )
        sources_cache: dict[str, str | None] = {}

        with (
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._get_diff_content",
                return_value=deletion_only_diff,
            ),
            patch(
                target="scripts.tests_analyzer.pytest_marker_analyzer._fetch_old_file_source",
                wraps=_fetch_old_file_source,
            ) as fetch_old_mock,
        ):
            classification = _extract_modified_symbols(
                file_path=dest_path,
                base_branch="main",
                repo_root=git_repo,
                github_pr_info=None,
                sources_cache=sources_cache,
                file_status="renamed",
                previous_file_path=None,
            )

        assert fetch_old_mock.call_count == 0, (
            f"renamed file without previous_file_path must not call _fetch_old_file_source on dest path, "
            f"got {fetch_old_mock.call_count} call(s)"
        )
        assert "old" in sources_cache, (
            f"expected get_old_source() to populate sources_cache['old'], got {sources_cache}"
        )
        assert sources_cache["old"] is None, (
            f"expected get_old_source() to return None instead of reading unrelated dest file, got {sources_cache['old']!r}"
        )
        assert classification is not None, "expected SymbolClassification for deletion-only diff"
        assert "unrelated_prior" not in classification.modified_symbols, (
            f"unrelated prior file symbol at dest path must not leak into classification, got {classification}"
        )

    @pytest.mark.parametrize(
        argnames="staticmethod_def",
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    @staticmethod
                    def read(reader: Reader[int]) -> int:
                        return reader.value
                """),
                id="generic-subscript-annotation",
            ),
            pytest.param(
                textwrap.dedent("""\
                    @staticmethod
                    def read(reader: "Reader[T]") -> int:
                        return reader.value
                """),
                id="string-generic-subscript-annotation",
            ),
        ],
    )
    def test_staticmethod_generic_subscript_annotations_track_modified_property(
        self,
        git_repo: Path,
        staticmethod_def: str,
    ) -> None:
        """Generic class subscript annotations on @staticmethod parameters track @property edits."""
        indented_method = textwrap.indent(text=staticmethod_def, prefix="    ")
        base_reader_source = (
            "from __future__ import annotations\n\n\n"
            "class Reader:\n"
            "    @property\n"
            "    def value(self) -> int:\n"
            "        return 1\n\n"
            f"{indented_method}\n"
            "    def unrelated(self) -> int:\n"
            "        return 0\n"
        )
        updated_reader_source = base_reader_source.replace("return 1", "return 2")
        commit_repo_files(repo_path=git_repo, files={"reader.py": base_reader_source}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"reader.py": updated_reader_source},
            message="modify property value",
        )

        classification = _extract_modified_symbols(
            file_path=feature_paths["reader.py"].resolve(),
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for modified property, got None"
        assert "Reader" in classification.modified_members, (
            f"expected member-level narrowing for Reader, got {classification.modified_members}"
        )
        assert {"value", "read"} <= classification.modified_members["Reader"], (
            f"generic class subscript annotation must keep 'read' in modified_members['Reader'], "
            f"got {classification.modified_members}"
        )
        assert "unrelated" not in classification.modified_members["Reader"], (
            f"unrelated method must stay excluded from modified_members, got {classification.modified_members}"
        )

    @pytest.mark.parametrize(
        argnames="read_body",
        argvalues=[
            pytest.param("        return Reader().read_value(self)\n", id="instantiated-receiver-call"),
            pytest.param("        return type(self).read_value(self)\n", id="type-self-receiver-call"),
            pytest.param("        return super().read_value(self)\n", id="super-receiver-call"),
            pytest.param(
                "        target = self\n        return self.read_value(target)\n",
                id="local-receiver-alias",
            ),
            pytest.param(
                "        return self.read_value(self.clone())\n",
                id="receiver-containing-method-call-arg",
            ),
        ],
    )
    def test_staticmethod_receiver_forwarding_variants_keep_read_impacted(
        self,
        git_repo: Path,
        read_body: str,
    ) -> None:
        """Non-Name receiver calls, local receiver aliases, and receiver-containing args keep read impacted."""
        base_reader_source = (
            "class Reader:\n"
            "    @property\n"
            "    def value(self) -> int:\n"
            "        return 1\n\n"
            "    def clone(self):\n"
            "        return self\n\n"
            "    @staticmethod\n"
            "    def read_value(instance) -> int:\n"
            "        return instance.value\n\n"
            "    def read(self) -> int:\n"
            f"{read_body}\n"
            "    def unrelated(self) -> int:\n"
            "        return 0\n"
        )
        updated_reader_source = base_reader_source.replace("return 1", "return 2")
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "reader.py": base_reader_source,
                "tests/test_reader.py": (
                    "import pytest\n"
                    "from reader import Reader\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_read() -> None:\n"
                    "    assert Reader().read() == 2\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"reader.py": updated_reader_source},
            message="modify property value",
        )
        reader_path = feature_paths["reader.py"].resolve()
        test_path = base_paths["tests/test_reader.py"].resolve()

        classification = _extract_modified_symbols(
            file_path=reader_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for modified property, got None"
        assert "Reader" in classification.modified_symbols, (
            f"expected Reader in modified_symbols, got {classification.modified_symbols}"
        )
        assert "Reader" in classification.modified_members, (
            f"expected resolved member narrowing for Reader on {read_body!r}, got {classification.modified_members}"
        )
        assert {"value", "read_value", "read"} <= classification.modified_members["Reader"], (
            f"expected read_value and read impacted in modified_members['Reader'], got {classification.modified_members}"
        )

        node_id = "tests/test_reader.py::test_read"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_read",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[reader_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"modifying @property value must flag Reader().read() test for {read_body!r}, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    @pytest.mark.parametrize(
        argnames="methods_block",
        argvalues=[
            pytest.param(
                textwrap.dedent("""\
                    @staticmethod
                    def read_value(*readers: Reader) -> int:
                        return readers[0].value

                    def read(self) -> int:
                        return self.read_value(self)
                """),
                id="vararg-class-annotation",
            ),
            pytest.param(
                textwrap.dedent("""\
                    @staticmethod
                    def read_value(**readers: Reader) -> int:
                        return readers["primary"].value

                    def read(self) -> int:
                        return self.read_value(primary=self)
                """),
                id="kwarg-class-annotation",
            ),
            pytest.param(
                textwrap.dedent("""\
                    @staticmethod
                    def read_value(instance) -> int:
                        return instance.value

                    def read(self, fn=read_value) -> int:
                        return fn(self)
                """),
                id="method-default-bare-name-reference",
            ),
        ],
    )
    def test_staticmethod_vararg_kwarg_and_default_ref_fallback_to_whole_class(
        self,
        git_repo: Path,
        methods_block: str,
    ) -> None:
        """Vararg/kwarg class annotations and method-default staticmethod refs fall back to whole-class impact."""
        indented_methods = textwrap.indent(text=methods_block, prefix="    ")
        base_reader_source = (
            "from __future__ import annotations\n\n\n"
            "class Reader:\n"
            "    @property\n"
            "    def value(self) -> int:\n"
            "        return 1\n\n"
            f"{indented_methods}\n"
            "    def unrelated(self) -> int:\n"
            "        return 0\n"
        )
        updated_reader_source = base_reader_source.replace("return 1", "return 2")

        parsed_tree = ast.parse(source=updated_reader_source)
        class_node = parsed_tree.body[1]
        assert isinstance(class_node, ast.ClassDef), f"expected ClassDef, got {type(class_node).__name__}"
        _, has_unresolved_forwarding = _analyze_intra_class_call_graph(class_node=class_node)
        assert has_unresolved_forwarding is True, (
            f"expected has_unresolved_staticmethod_forwarding=True for {methods_block!r}"
        )

        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "reader.py": base_reader_source,
                "tests/test_reader.py": (
                    "import pytest\n"
                    "from reader import Reader\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_read() -> None:\n"
                    "    assert Reader().read() == 2\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"reader.py": updated_reader_source},
            message="modify property value",
        )
        reader_path = feature_paths["reader.py"].resolve()
        test_path = base_paths["tests/test_reader.py"].resolve()

        classification = _extract_modified_symbols(
            file_path=reader_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for modified class, got None"
        assert "Reader" in classification.modified_symbols, (
            f"expected Reader in modified_symbols, got {classification.modified_symbols}"
        )
        assert "Reader" not in classification.modified_members, (
            f"whole-class fallback must omit Reader from modified_members, got {classification.modified_members}"
        )

        node_id = "tests/test_reader.py::test_read"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_read",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[reader_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, f"whole-class fallback must keep Reader().read() impacted, got {impact}"
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    @pytest.mark.parametrize(
        argnames=(
            "base_files",
            "changed_rel_path",
            "updated_content",
            "added_symbol_name",
            "is_star_case",
            "expected_affected",
        ),
        argvalues=[
            pytest.param(
                {
                    "pkg/__init__.py": "def existing() -> int:\n    return 1\n",
                    "pkg/settings.py": "FLAG = True\n",
                    "helpers.py": "from pkg import settings\n\n\ndef run_it() -> bool:\n    return settings.FLAG\n",
                },
                "pkg/__init__.py",
                "def existing() -> int:\n    return 1\ndef settings() -> int:\n    return 2\n",
                "settings",
                False,
                True,
                id="transitive-pkg-submodule-shadowing-flagged",
            ),
            pytest.param(
                {
                    "pkg/__init__.py": "def existing() -> int:\n    return 1\n",
                    "pkg/settings.py": "FLAG = True\n",
                    "helpers.py": "from pkg import settings\n\n\ndef run_it() -> bool:\n    return settings.FLAG\n",
                },
                "pkg/__init__.py",
                "def existing() -> int:\n    return 1\ndef other_fn() -> int:\n    return 2\n",
                "other_fn",
                False,
                False,
                id="transitive-pkg-submodule-unrelated-addition-unflagged",
            ),
            pytest.param(
                {
                    "leaf.py": "def existing() -> int:\n    return 1\n",
                    "helpers.py": "from leaf import *\n\n\ndef run_it() -> int:\n    return existing()\n",
                },
                "leaf.py",
                "def existing() -> int:\n    return 1\ndef added_fn() -> int:\n    return 2\n",
                "added_fn",
                True,
                True,
                id="transitive-star-import-new-symbol-flagged",
            ),
        ],
    )
    def test_transitive_star_and_package_submodule_additive_shadowing(
        self,
        git_repo: Path,
        base_files: dict[str, str],
        changed_rel_path: str,
        updated_content: str,
        added_symbol_name: str,
        is_star_case: bool,
        expected_affected: bool,
    ) -> None:
        """Transitive star imports and shadowing package-submodule additions flag test_file_dependencies."""
        all_base_files = {
            **base_files,
            "tests/test_trans.py": (
                "import pytest\n"
                "from helpers import run_it\n\n\n"
                "@pytest.mark.smoke\n"
                "def test_trans() -> None:\n"
                "    assert run_it()\n"
            ),
        }
        base_paths = commit_repo_files(repo_path=git_repo, files=all_base_files, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={changed_rel_path: updated_content},
            message=f"add {added_symbol_name} to {changed_rel_path}",
        )
        changed_path = feature_paths[changed_rel_path].resolve()
        test_path = base_paths["tests/test_trans.py"].resolve()
        node_id = "tests/test_trans.py::test_trans"

        classification = _extract_modified_symbols(
            file_path=changed_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, f"expected SymbolClassification for additive edit to {changed_rel_path}"
        assert classification.modified_symbols == set(), (
            f"expected additive-only edit without modified_symbols, got {classification.modified_symbols}"
        )
        assert classification.has_unattributed_changes is False, (
            f"expected clean additive-only edit without unattributed changes, got {classification}"
        )
        assert classification.new_symbols == {added_symbol_name}, (
            f"expected new_symbols={{{added_symbol_name!r}}}, got {classification.new_symbols}"
        )

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_trans",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        marked_test = analyzer.marked_tests[node_id]
        assert changed_path in marked_test.test_file_dependencies, (
            f"expected {changed_rel_path} in test_file_dependencies, got {marked_test.test_file_dependencies}"
        )
        if is_star_case:
            assert changed_path in marked_test.transitive_star_imports, (
                f"expected {changed_rel_path} in transitive_star_imports, got {marked_test.transitive_star_imports}"
            )
        else:
            assert marked_test.transitive_package_submodule_imports.get(changed_path) == {"settings"}, (
                f"expected transitive package-submodule import 'settings' for {changed_rel_path}, "
                f"got {marked_test.transitive_package_submodule_imports}"
            )

        impact = analyzer.analyze_impact(changed_files=[changed_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is expected_affected, (
            f"expected should_run_tests={expected_affected} when adding {added_symbol_name!r} to {changed_rel_path}, "
            f"got {impact}"
        )
        expected_ids = {node_id} if expected_affected else set()
        assert affected_node_ids == expected_ids, (
            f"expected affected_node_ids={expected_ids} for {added_symbol_name!r}, got {affected_node_ids}"
        )

    @pytest.mark.parametrize(
        argnames=(
            "base_files",
            "updated_conftest",
            "expect_empty_conftest_items",
            "expected_reason_fragment",
        ),
        argvalues=[
            pytest.param(
                {
                    "other/__init__.py": "",
                    "other/conftest.py": (
                        "import pytest\n\n\n"
                        "def helper_value() -> int:\n"
                        "    return 1\n\n\n"
                        "@pytest.fixture()\n"
                        "def other_fixture() -> int:\n"
                        "    return 10\n"
                    ),
                    "helpers.py": (
                        "from other.conftest import helper_value\n\n\ndef compute() -> int:\n    return helper_value()\n"
                    ),
                    "tests/test_a.py": (
                        "import pytest\n"
                        "from helpers import compute\n\n\n"
                        "@pytest.mark.smoke\n"
                        "def test_conftest_case() -> None:\n"
                        "    assert compute() == 1\n"
                    ),
                },
                (
                    "import pytest\n\n\n"
                    "def helper_value() -> int:\n"
                    "    return 2\n\n\n"
                    "@pytest.fixture()\n"
                    "def other_fixture() -> int:\n"
                    "    return 10\n"
                ),
                False,
                "transitive import",
                id="transitive-non-fixture-conftest-helper-edit",
            ),
            pytest.param(
                {
                    "other/__init__.py": "",
                    "other/conftest.py": (
                        "import pytest\n\n\n"
                        "def existing_helper() -> int:\n"
                        "    return 1\n\n\n"
                        "@pytest.fixture()\n"
                        "def other_fixture() -> int:\n"
                        "    return 10\n"
                    ),
                    "tests/test_a.py": (
                        "import pytest\n"
                        "from other.conftest import *\n\n\n"
                        "@pytest.mark.smoke\n"
                        "def test_conftest_case() -> None:\n"
                        "    assert existing_helper() == 1\n"
                    ),
                },
                (
                    "import pytest\n\n\n"
                    "def existing_helper() -> int:\n"
                    "    return 1\n\n\n"
                    "def added_helper() -> int:\n"
                    "    return 2\n\n\n"
                    "@pytest.fixture()\n"
                    "def other_fixture() -> int:\n"
                    "    return 10\n"
                ),
                True,
                "star/opaque import",
                id="direct-star-import-conftest-purely-new-symbol",
            ),
        ],
    )
    def test_conftest_transitive_helper_edit_and_direct_star_additive_symbol(
        self,
        git_repo: Path,
        base_files: dict[str, str],
        updated_conftest: str,
        expect_empty_conftest_items: bool,
        expected_reason_fragment: str,
    ) -> None:
        """Transitive non-fixture edits and direct star-import additive edits on conftest.py flag dependent tests."""
        base_paths = commit_repo_files(repo_path=git_repo, files=base_files, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"other/conftest.py": updated_conftest},
            message="update other/conftest.py",
        )
        conftest_path = feature_paths["other/conftest.py"].resolve()
        test_path = base_paths["tests/test_a.py"].resolve()
        node_id = "tests/test_a.py::test_conftest_case"

        modified_fixtures, modified_functions = _extract_modified_items_from_conftest(
            changed_file=conftest_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        if expect_empty_conftest_items:
            assert (modified_fixtures, modified_functions) == (set(), set()), (
                f"purely new non-fixture symbol in other/conftest.py should yield (set(), set()), "
                f"got {(modified_fixtures, modified_functions)}"
            )
        else:
            assert modified_fixtures == set(), f"expected no modified fixtures, got {modified_fixtures}"
            assert modified_functions == {"helper_value"}, (
                f"expected modified_functions={{'helper_value'}}, got {modified_functions}"
            )

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_conftest_case",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        marked_test = analyzer.marked_tests[node_id]
        assert marked_test.fixtures == set(), (
            f"test_a.py must use no fixtures from other/conftest.py, got {marked_test.fixtures}"
        )
        if expect_empty_conftest_items:
            assert conftest_path in marked_test.direct_star_imports, (
                f"expected other/conftest.py in direct_star_imports, got {marked_test.direct_star_imports}"
            )
        else:
            assert conftest_path in marked_test.test_file_dependencies, (
                f"expected other/conftest.py in test_file_dependencies, got {marked_test.test_file_dependencies}"
            )

        impact = analyzer.analyze_impact(changed_files=[conftest_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"editing other/conftest.py must flag test_a.py ({expected_reason_fragment}), got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"
        dependencies = impact.affected_tests[0]["dependencies"]
        assert any(expected_reason_fragment in dependency for dependency in dependencies), (
            f"expected {expected_reason_fragment!r} dependency reason, got {dependencies}"
        )

    @pytest.mark.parametrize(
        argnames="read_body",
        argvalues=[
            pytest.param(
                "        alias = type(self)\n        return alias.read_value(self)\n",
                id="local-alias-type-self",
            ),
            pytest.param(
                "        alias = super()\n        return alias.read_value(self)\n",
                id="local-alias-super",
            ),
            pytest.param(
                "        alias = self.clone()\n        return self.read_value(alias)\n",
                id="local-alias-self-clone",
            ),
            pytest.param(
                "        alias = other or self\n        return self.read_value(alias)\n",
                id="local-alias-boolop-other-or-self",
            ),
            pytest.param(
                "        alias = self if flag else Reader()\n        return self.read_value(alias)\n",
                id="local-alias-conditional-ifexp",
            ),
        ],
    )
    def test_staticmethod_local_receiver_alias_expressions_keep_read_impacted(
        self,
        git_repo: Path,
        read_body: str,
    ) -> None:
        """Local aliases of type(self), super(), self.clone(), and conditional expressions keep read impacted."""
        base_reader_source = (
            "class Reader:\n"
            "    @property\n"
            "    def value(self) -> int:\n"
            "        return 1\n\n"
            "    def clone(self):\n"
            "        return self\n\n"
            "    @staticmethod\n"
            "    def read_value(instance) -> int:\n"
            "        return instance.value\n\n"
            "    def read(self, other=None, flag: bool = True) -> int:\n"
            f"{read_body}\n"
            "    def unrelated(self) -> int:\n"
            "        return 0\n"
        )
        updated_reader_source = base_reader_source.replace("return 1", "return 2")
        base_paths = commit_repo_files(
            repo_path=git_repo,
            files={
                "reader.py": base_reader_source,
                "tests/test_reader.py": (
                    "import pytest\n"
                    "from reader import Reader\n\n"
                    "@pytest.mark.smoke\n"
                    "def test_read() -> None:\n"
                    "    assert Reader().read() == 2\n"
                ),
            },
            message="base",
        )
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"reader.py": updated_reader_source},
            message="modify property value",
        )
        reader_path = feature_paths["reader.py"].resolve()
        test_path = base_paths["tests/test_reader.py"].resolve()

        classification = _extract_modified_symbols(
            file_path=reader_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for modified property, got None"
        assert "Reader" in classification.modified_symbols, (
            f"expected Reader in modified_symbols, got {classification.modified_symbols}"
        )
        assert "Reader" in classification.modified_members, (
            f"expected resolved member narrowing for Reader on {read_body!r}, got {classification.modified_members}"
        )
        assert {"value", "read_value", "read"} <= classification.modified_members["Reader"], (
            f"expected value, read_value, and read in modified_members['Reader'], got {classification.modified_members}"
        )
        assert "unrelated" not in classification.modified_members["Reader"], (
            f"unrelated method must stay excluded from modified_members, got {classification.modified_members}"
        )

        node_id = "tests/test_reader.py::test_read"
        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_read",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        impact = analyzer.analyze_impact(changed_files=[reader_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"modifying @property value must flag Reader().read() test for {read_body!r}, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    @pytest.mark.parametrize(
        argnames=(
            "base_files",
            "changed_rel_path",
            "updated_content",
            "added_symbol_name",
            "expect_direct_opaque",
        ),
        argvalues=[
            pytest.param(
                {
                    "pkg/__init__.py": "",
                    "pkg/helpers.py": "def existing() -> int:\n    return 1\n",
                    "helpers.py": "from pkg.helpers import *\n\n\ndef run_it() -> int:\n    return existing()\n",
                    "tests/test_mixed.py": (
                        "import pytest\n"
                        "import pkg.helpers\n"
                        "from helpers import run_it\n\n\n"
                        "@pytest.mark.smoke\n"
                        "def test_mixed() -> None:\n"
                        "    assert pkg.helpers.existing() == 1 and run_it() == 1\n"
                    ),
                },
                "pkg/helpers.py",
                "def existing() -> int:\n    return 1\ndef added_fn() -> int:\n    return 2\n",
                "added_fn",
                True,
                id="direct-opaque-plus-transitive-star",
            ),
            pytest.param(
                {
                    "pkg/__init__.py": "UNTOUCHED_CONST = 1\n",
                    "pkg/submod.py": "FLAG = True\n",
                    "helpers.py": "from pkg import submod\n\n\ndef run_it() -> bool:\n    return submod.FLAG\n",
                    "tests/test_mixed.py": (
                        "import pytest\n"
                        "from pkg import UNTOUCHED_CONST\n"
                        "from helpers import run_it\n\n\n"
                        "@pytest.mark.smoke\n"
                        "def test_mixed() -> None:\n"
                        "    assert UNTOUCHED_CONST == 1 and run_it() is True\n"
                    ),
                },
                "pkg/__init__.py",
                "UNTOUCHED_CONST = 1\ndef submod() -> int:\n    return 2\n",
                "submod",
                False,
                id="direct-symbol-plus-transitive-pkg-submod",
            ),
        ],
    )
    def test_mixed_direct_and_transitive_additive_shadowing_flags_test(
        self,
        git_repo: Path,
        base_files: dict[str, str],
        changed_rel_path: str,
        updated_content: str,
        added_symbol_name: str,
        expect_direct_opaque: bool,
    ) -> None:
        """Mixed direct opaque/symbol imports with transitive star or package-submodule imports flag additive edits."""
        base_paths = commit_repo_files(repo_path=git_repo, files=base_files, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={changed_rel_path: updated_content},
            message=f"add {added_symbol_name} to {changed_rel_path}",
        )
        changed_path = feature_paths[changed_rel_path].resolve()
        test_path = base_paths["tests/test_mixed.py"].resolve()
        node_id = "tests/test_mixed.py::test_mixed"

        classification = _extract_modified_symbols(
            file_path=changed_path,
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, f"expected SymbolClassification for additive edit to {changed_rel_path}"
        assert classification.modified_symbols == set(), (
            f"expected additive-only edit without modified_symbols, got {classification.modified_symbols}"
        )
        assert classification.has_unattributed_changes is False, (
            f"expected clean additive-only edit without unattributed changes, got {classification}"
        )
        assert classification.new_symbols == {added_symbol_name}, (
            f"expected new_symbols={{{added_symbol_name!r}}}, got {classification.new_symbols}"
        )

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_mixed",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        marked_test = analyzer.marked_tests[node_id]
        if expect_direct_opaque:
            assert changed_path in marked_test.direct_opaque_imports, (
                f"expected {changed_rel_path} in direct_opaque_imports, got {marked_test.direct_opaque_imports}"
            )
            assert changed_path not in marked_test.symbol_imports, (
                f"expected {changed_rel_path} excluded from symbol_imports, got {marked_test.symbol_imports}"
            )
            assert changed_path in marked_test.transitive_star_imports, (
                f"expected {changed_rel_path} in transitive_star_imports, got {marked_test.transitive_star_imports}"
            )
        else:
            assert marked_test.symbol_imports.get(changed_path) == {"UNTOUCHED_CONST"}, (
                f"expected symbol_imports[{changed_rel_path}]={{'UNTOUCHED_CONST'}}, got {marked_test.symbol_imports}"
            )
            assert changed_path not in marked_test.direct_opaque_imports, (
                f"expected {changed_rel_path} excluded from direct_opaque_imports, "
                f"got {marked_test.direct_opaque_imports}"
            )
            assert marked_test.transitive_package_submodule_imports.get(changed_path) == {"submod"}, (
                f"expected transitive package-submodule import 'submod' for {changed_rel_path}, "
                f"got {marked_test.transitive_package_submodule_imports}"
            )

        impact = analyzer.analyze_impact(changed_files=[changed_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"additive shadowing edit to {changed_rel_path} must flag {node_id}, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    @pytest.mark.parametrize(
        argnames=("base_files", "changed_rel_path", "updated_content"),
        argvalues=[
            pytest.param(
                {
                    "mod.py": "UNMODIFIED = 1\n\n\ndef changed_fn() -> int:\n    return 1\n",
                    "helpers.py": "from mod import changed_fn\n\n\ndef run_it() -> int:\n    return changed_fn()\n",
                    "tests/test_mixed_dep.py": (
                        "import pytest\n"
                        "from mod import UNMODIFIED\n"
                        "from helpers import run_it\n\n\n"
                        "@pytest.mark.smoke\n"
                        "def test_mixed_dep() -> None:\n"
                        "    assert UNMODIFIED == 1 and run_it() == 1\n"
                    ),
                },
                "mod.py",
                "UNMODIFIED = 1\n\n\ndef changed_fn() -> int:\n    return 2\n",
                id="regular-module",
            ),
            pytest.param(
                {
                    "other/__init__.py": "",
                    "other/conftest.py": (
                        "import pytest\n\n"
                        "UNMODIFIED = 1\n\n\n"
                        "def changed_fn() -> int:\n"
                        "    return 1\n\n\n"
                        "@pytest.fixture()\n"
                        "def unused_fixture() -> int:\n"
                        "    return 10\n"
                    ),
                    "helpers.py": (
                        "from other.conftest import changed_fn\n\n\ndef run_it() -> int:\n    return changed_fn()\n"
                    ),
                    "tests/test_mixed_dep.py": (
                        "import pytest\n"
                        "from other.conftest import UNMODIFIED\n"
                        "from helpers import run_it\n\n\n"
                        "@pytest.mark.smoke\n"
                        "def test_mixed_dep() -> None:\n"
                        "    assert UNMODIFIED == 1 and run_it() == 1\n"
                    ),
                },
                "other/conftest.py",
                (
                    "import pytest\n\n"
                    "UNMODIFIED = 1\n\n\n"
                    "def changed_fn() -> int:\n"
                    "    return 2\n\n\n"
                    "@pytest.fixture()\n"
                    "def unused_fixture() -> int:\n"
                    "    return 10\n"
                ),
                id="conftest-module",
            ),
        ],
    )
    def test_unrelated_direct_symbol_import_with_transitive_modified_helper_flags_test(
        self,
        git_repo: Path,
        base_files: dict[str, str],
        changed_rel_path: str,
        updated_content: str,
    ) -> None:
        """Unrelated direct symbol import combined with a transitive modified helper flags both regular and conftest modules."""
        base_paths = commit_repo_files(repo_path=git_repo, files=base_files, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={changed_rel_path: updated_content},
            message=f"modify changed_fn in {changed_rel_path}",
        )
        changed_path = feature_paths[changed_rel_path].resolve()
        test_path = base_paths["tests/test_mixed_dep.py"].resolve()
        node_id = "tests/test_mixed_dep.py::test_mixed_dep"

        analyzer = MarkerTestAnalyzer(marker_expression="smoke", repo_root=git_repo, base_branch="main")
        analyzer.marked_tests = {
            node_id: MarkedTest(
                file_path=test_path,
                test_name="test_mixed_dep",
                node_id=node_id,
            )
        }
        analyzer.analyze_dependencies()

        marked_test = analyzer.marked_tests[node_id]
        assert marked_test.symbol_imports.get(changed_path) == {"UNMODIFIED"}, (
            f"expected direct symbol_imports[{changed_rel_path}]={{'UNMODIFIED'}}, got {marked_test.symbol_imports}"
        )
        assert changed_path in marked_test.transitive_test_file_dependencies, (
            f"expected {changed_rel_path} in transitive_test_file_dependencies, "
            f"got {marked_test.transitive_test_file_dependencies}"
        )

        impact = analyzer.analyze_impact(changed_files=[changed_path])
        affected_node_ids = {entry["node_id"] for entry in impact.affected_tests}
        assert impact.should_run_tests is True, (
            f"modifying transitively imported changed_fn in {changed_rel_path} must flag {node_id}, got {impact}"
        )
        assert affected_node_ids == {node_id}, f"expected {node_id} to be flagged, got {affected_node_ids}"

    @pytest.mark.parametrize(
        argnames=("old_return", "new_return", "expected_members", "excluded_members"),
        argvalues=[
            pytest.param(
                "return 1\n",
                "return 2\n",
                {"value", "read"},
                {"_helper", "call_helper", "unrelated"},
                id="type-self-call-property",
            ),
            pytest.param(
                "return 10\n",
                "return 20\n",
                {"_helper", "call_helper"},
                {"value", "read", "unrelated"},
                id="type-self-call-helper",
            ),
        ],
    )
    def test_direct_type_self_call_tracks_property_and_helper_in_modified_members(
        self,
        git_repo: Path,
        old_return: str,
        new_return: str,
        expected_members: set[str],
        excluded_members: set[str],
    ) -> None:
        """Direct type(self)().value and type(self)()._helper() without local aliases track callers in modified_members."""
        base_reader_source = (
            "class Reader:\n"
            "    @property\n"
            "    def value(self) -> int:\n"
            "        return 1\n\n"
            "    def _helper(self) -> int:\n"
            "        return 10\n\n"
            "    def read(self) -> int:\n"
            "        return type(self)().value\n\n"
            "    def call_helper(self) -> int:\n"
            "        return type(self)()._helper()\n\n"
            "    def unrelated(self) -> int:\n"
            "        return 0\n"
        )
        parsed_tree = ast.parse(source=base_reader_source)
        class_node = parsed_tree.body[0]
        assert isinstance(class_node, ast.ClassDef), f"expected ClassDef, got {type(class_node).__name__}"
        call_graph, has_unresolved_forwarding = _analyze_intra_class_call_graph(class_node=class_node)
        assert has_unresolved_forwarding is False, (
            f"direct type(self)() calls must not trigger unresolved forwarding, got {has_unresolved_forwarding}"
        )
        assert "value" in call_graph["read"], f"expected 'value' in call_graph['read'], got {call_graph}"
        assert "_helper" in call_graph["call_helper"], (
            f"expected '_helper' in call_graph['call_helper'], got {call_graph}"
        )

        updated_reader_source = base_reader_source.replace(old_return, new_return)
        commit_repo_files(repo_path=git_repo, files={"reader.py": base_reader_source}, message="base")
        feature_paths = create_feature_commit(
            repo_path=git_repo,
            files={"reader.py": updated_reader_source},
            message=f"update {old_return} to {new_return}",
        )

        classification = _extract_modified_symbols(
            file_path=feature_paths["reader.py"].resolve(),
            base_branch="main",
            repo_root=git_repo,
            github_pr_info=None,
        )
        assert classification is not None, "expected SymbolClassification for modified Reader member, got None"
        assert "Reader" in classification.modified_members, (
            f"expected member-level narrowing for Reader, got {classification.modified_members}"
        )
        assert classification.modified_members["Reader"] == expected_members, (
            f"expected modified_members['Reader']={expected_members}, got {classification.modified_members}"
        )
        assert excluded_members.isdisjoint(classification.modified_members["Reader"]), (
            f"unrelated members {excluded_members} must stay excluded from {classification.modified_members}"
        )
