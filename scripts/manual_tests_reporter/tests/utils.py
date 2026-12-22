"""Test utilities for manual_tests_reporter tests."""

from __future__ import annotations

from ast import AnnAssign, Assign, Name, literal_eval, parse
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock
from xml.etree import ElementTree

from scripts.manual_tests_reporter.collector import ManualTestDetail
from scripts.manual_tests_reporter.junit_report import write_junit_report


def extract_ast_literal_assignment(source_path: Path, target_name: str) -> object:
    """Extract a top-level literal assignment from a Python file using AST without importing it.

    Args:
        source_path: Path to the Python source file to parse.
        target_name: Top-level variable name to look up.

    Returns:
        Python object produced by ``ast.literal_eval`` on the assigned expression.

    Raises:
        LookupError: If no top-level literal assignment to ``target_name`` exists.
    """
    tree = parse(source=source_path.read_text(encoding="utf-8"), filename=str(source_path))
    for node in tree.body:
        if isinstance(node, Assign):
            for target in node.targets:
                if isinstance(target, Name) and target.id == target_name:
                    return literal_eval(node_or_string=node.value)
        elif (
            isinstance(node, AnnAssign)
            and isinstance(node.target, Name)
            and node.target.id == target_name
            and node.value is not None
        ):
            return literal_eval(node_or_string=node.value)
    raise LookupError(f"Top-level assignment to {target_name!r} not found in {source_path}")


def make_cluster_node(
    labels: dict[str, object] | None,
    is_worker: bool = False,
) -> MagicMock:
    """Create a mock OpenShift Node with the given labels mapping.

    Args:
        labels: Node label dictionary, or None to simulate missing labels.
        is_worker: When True, include the ``node-role.kubernetes.io/worker`` label.

    Returns:
        MagicMock with ``.labels`` set to ``labels`` (augmented with the worker
        role label when ``is_worker`` is True).
    """
    node_mock = MagicMock()
    if is_worker:
        node_labels = dict(labels) if labels is not None else {}
        node_labels["node-role.kubernetes.io/worker"] = ""
        node_mock.labels = node_labels
    else:
        node_mock.labels = labels
    return node_mock


def make_subscription(
    name: str = "kubevirt-hyperconverged",
    channel: str | None = "stable",
    source: str | None = "iib-catalog",
    source_namespace: str | None = "openshift-marketplace",
    installed_csv: str | None = "kubevirt-hyperconverged-operator.v5.1.0",
) -> MagicMock:
    """Create a mock OpenShift Subscription with configurable spec and status fields.

    Args:
        name: Subscription ``spec.name`` package identifier.
        channel: Subscription ``spec.channel`` value.
        source: Subscription ``spec.source`` CatalogSource name.
        source_namespace: Subscription ``spec.sourceNamespace`` namespace.
        installed_csv: Subscription ``status.installedCSV`` value.

    Returns:
        MagicMock mimicking an ``ocp_resources.subscription.Subscription`` object.
    """
    subscription_mock = MagicMock()
    subscription_mock.instance.spec.name = name
    subscription_mock.instance.spec.channel = channel
    subscription_mock.instance.spec.source = source
    subscription_mock.instance.spec.sourceNamespace = source_namespace
    subscription_mock.instance.status.installedCSV = installed_csv
    return subscription_mock


def make_install_plan(bundle_lookups: object) -> MagicMock:
    """Create a mock OpenShift InstallPlan carrying ``status.bundleLookups``.

    Args:
        bundle_lookups: Sequence (or None) assigned to ``instance.status.bundleLookups``.

    Returns:
        MagicMock mimicking an ``ocp_resources.installplan.InstallPlan`` object.
    """
    install_plan_mock = MagicMock()
    install_plan_mock.instance.status.bundleLookups = bundle_lookups
    return install_plan_mock


def make_mcd_pod(
    phase: str = "Running",
    exec_output: str = "v5.1.0.rhel9-72\n",
    exec_side_effect: Exception | None = None,
) -> MagicMock:
    """Create a mock ``machine-config-daemon`` Pod for skopeo inspection tests.

    Args:
        phase: Pod ``status.phase`` value (e.g. ``"Running"``, ``"Pending"``).
        exec_output: Return value of ``pod.execute(...)`` when ``exec_side_effect`` is None.
        exec_side_effect: Optional exception raised by ``pod.execute(...)``.

    Returns:
        MagicMock mimicking an ``ocp_resources.pod.Pod`` object.
    """
    pod_mock = MagicMock()
    pod_mock.instance.status.phase = phase
    if exec_side_effect is not None:
        pod_mock.execute.side_effect = exec_side_effect
    else:
        pod_mock.execute.return_value = exec_output
    return pod_mock


def make_detail(
    node_id: str = "tests/net/test_a.py::TestA::test_one",
    module_markers: list[str] | None = None,
    class_markers: list[str] | None = None,
    test_markers: list[str] | None = None,
    class_name: str | None = "TestA",
    class_fixtures: list[str] | None = None,
    polarion_id: str | None = None,
    module_docstring: str | None = None,
    class_docstring: str | None = None,
    test_docstring: str | None = None,
) -> ManualTestDetail:
    """Create a ManualTestDetail with configurable fields for testing.

    Args:
        node_id: Pytest node ID for the detail.
        module_markers: Module-level markers.
        class_markers: Class-level markers.
        test_markers: Test-level markers.
        class_name: Enclosing test class name, or None for standalone functions.
        class_fixtures: Fixtures declared via ``@pytest.mark.usefixtures`` on the class.
        polarion_id: Optional Polarion test case ID.
        module_docstring: Optional module-level docstring.
        class_docstring: Optional class-level docstring.
        test_docstring: Optional test function/method docstring.

    Returns:
        A ManualTestDetail populated with the given fields.
    """
    return ManualTestDetail(
        file_path="tests/net/test_a.py",
        class_name=class_name,
        method_name="test_one",
        node_id=node_id,
        module_markers=module_markers or [],
        class_markers=class_markers or [],
        test_markers=test_markers or [],
        class_fixtures=class_fixtures or [],
        polarion_id=polarion_id,
        module_docstring=module_docstring,
        class_docstring=class_docstring,
        test_docstring=test_docstring,
    )


def make_write_junit_failing_for(
    failed_path: Path,
    message: str = "disk full",
) -> Callable[[Path, str], None]:
    """Create a ``write_junit_report`` side effect that fails with OSError for one path.

    Args:
        failed_path: Output path that should trigger an ``OSError``.
        message: Error message passed to the raised ``OSError``.

    Returns:
        Callable matching ``write_junit_report`` that raises ``OSError(message)``
        when ``xml_path == failed_path`` and delegates to ``write_junit_report``
        for all other paths.
    """

    def _write_junit_report(xml_path: Path, xml_content: str) -> None:
        if xml_path == failed_path:
            raise OSError(message)
        write_junit_report(xml_path=xml_path, xml_content=xml_content)

    return _write_junit_report


def read_element_properties(parent: ElementTree.Element) -> dict[str, str]:
    """Read ``<properties><property name=... value=.../>`` children of an element.

    Args:
        parent: XML element expected to contain a direct ``<properties>`` child.

    Returns:
        Mapping of property ``name`` to ``value``.
    """
    properties = parent.find("properties")
    assert properties is not None, f"Expected a <properties> child under <{parent.tag}>"
    raw_props = {prop.get("name"): prop.get("value") for prop in properties.findall("property")}
    assert raw_props, f"Expected at least one <property> under <{parent.tag}>/properties"
    assert all(name is not None and value is not None for name, value in raw_props.items()), (
        f"Expected every <property> under <{parent.tag}> to have name and value, got {raw_props!r}"
    )
    return {str(name): str(value) for name, value in raw_props.items()}


def write_manual_tests_dir(
    tmp_path: Path,
    test_count: int = 1,
    polarion_id: str | None = None,
    marker: str | None = None,
) -> Path:
    """Create a tests directory containing ``@pytest.mark.manual`` tests.

    Args:
        tmp_path: Pytest temporary directory root.
        test_count: Number of manual test functions to generate.
        polarion_id: Optional Polarion ID decorator applied to the first test.
        marker: Optional extra pytest marker applied to all generated tests.

    Returns:
        Path to the created ``tests/network`` directory.
    """
    tests_dir = tmp_path / "tests" / "network"
    tests_dir.mkdir(parents=True)
    lines = ["import pytest", ""]
    for index in range(test_count):
        lines.append("")
        lines.append("@pytest.mark.manual")
        if marker:
            lines.append(f"@pytest.mark.{marker}")
        if polarion_id and index == 0:
            lines.append(f'@pytest.mark.polarion("{polarion_id}")')
        lines.append(f"def test_manual_{index}():")
        lines.append("    pass")
    lines.append("")
    (tests_dir / "test_manual_suite.py").write_text(
        data="\n".join(lines),
        encoding="utf-8",
    )
    return tests_dir
