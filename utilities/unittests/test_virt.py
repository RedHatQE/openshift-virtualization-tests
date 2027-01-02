"""Unit tests for utilities.virt helpers."""

import importlib
import json
import sys
from collections.abc import Callable
from json import JSONDecodeError
from threading import Event
from typing import Any
from unittest.mock import MagicMock, call, patch

from paramiko import SSHException
from pyhelper_utils.exceptions import CommandExecFailed
from pytest import mark, raises
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

# conftest.py mocks utilities.virt; clear and reload the real module for these tests.
if "utilities.virt" in sys.modules:
    del sys.modules["utilities.virt"]

virt = importlib.import_module("utilities.virt")
from utilities.constants.virt import (
    DESCHEDULER_PREFER_NO_EVICTION_ANNOTATION,
    ES_LIVE_MIGRATE_IF_POSSIBLE,
    ES_NONE,
    EVICTIONSTRATEGY,
)
from utilities.unittests.sampler_utils import retry_timeout_init, short_timeout_init
from utilities.virt import VirtualMachineForTests


def _build_vm_stub(
    eviction_strategy: str | None = None, *, exclude_from_descheduler: bool = False
) -> VirtualMachineForTests:
    """Create a minimal VirtualMachineForTests stub with enough state for _set_descheduler_exclusion."""
    vm = VirtualMachineForTests.__new__(VirtualMachineForTests)
    vm.name = "test-vm"
    vm.exclude_from_descheduler = exclude_from_descheduler
    template_spec = {"domain": {}}
    if eviction_strategy:
        template_spec[EVICTIONSTRATEGY] = eviction_strategy
    vm.res = {"spec": {"template": {"metadata": {}, "spec": template_spec}}}
    return vm


class TestDeschedulerExclusion:
    def test_explicit_true_sets_annotation(self):
        vm = _build_vm_stub(exclude_from_descheduler=True)
        vm._set_descheduler_exclusion()
        annotations = vm.res["spec"]["template"]["metadata"]["annotations"]
        assert annotations[DESCHEDULER_PREFER_NO_EVICTION_ANNOTATION] == "true", (
            "Annotation not set when explicitly requested"
        )

    def test_explicit_false_does_not_override_eviction_strategy(self):
        # False is the default (do not force exclusion); it must NOT suppress the
        # eviction-strategy-driven auto-exclusion for ES_NONE / ES_LIVE_MIGRATE_IF_POSSIBLE.
        vm = _build_vm_stub(exclude_from_descheduler=False, eviction_strategy=ES_NONE)
        vm._set_descheduler_exclusion()
        annotations = vm.res["spec"]["template"]["metadata"]["annotations"]
        assert annotations[DESCHEDULER_PREFER_NO_EVICTION_ANNOTATION] == "true", (
            "Annotation not auto-set for ES_NONE when False"
        )

    def test_auto_exclude_for_es_none(self):
        vm = _build_vm_stub(eviction_strategy=ES_NONE)
        vm._set_descheduler_exclusion()
        annotations = vm.res["spec"]["template"]["metadata"]["annotations"]
        assert annotations[DESCHEDULER_PREFER_NO_EVICTION_ANNOTATION] == "true", "Annotation not auto-set for ES_NONE"

    def test_auto_exclude_for_es_live_migrate_if_possible(self):
        vm = _build_vm_stub(eviction_strategy=ES_LIVE_MIGRATE_IF_POSSIBLE)
        vm._set_descheduler_exclusion()
        annotations = vm.res["spec"]["template"]["metadata"]["annotations"]
        assert annotations[DESCHEDULER_PREFER_NO_EVICTION_ANNOTATION] == "true", (
            "Annotation not auto-set for ES_LIVE_MIGRATE_IF_POSSIBLE"
        )

    def test_no_annotation_without_matching_eviction_strategy(self):
        vm = _build_vm_stub(eviction_strategy="LiveMigrate")
        vm._set_descheduler_exclusion()
        annotations = vm.res["spec"]["template"]["metadata"].get("annotations", {})
        assert DESCHEDULER_PREFER_NO_EVICTION_ANNOTATION not in annotations, (
            "Annotation set for non-excluded eviction strategy"
        )

    def test_no_annotation_when_no_eviction_strategy(self):
        vm = _build_vm_stub()
        vm._set_descheduler_exclusion()
        annotations = vm.res["spec"]["template"]["metadata"].get("annotations", {})
        assert DESCHEDULER_PREFER_NO_EVICTION_ANNOTATION not in annotations, (
            "Annotation set when no eviction strategy specified"
        )


@mark.unit
class TestGetOcImageInfo:
    IMAGE_INFO = {"name": "quay.io/test/image", "digest": "sha256:abc123"}

    def setup_method(self) -> None:
        virt.get_oc_image_info.cache_clear()

    def test_returns_parsed_json(self) -> None:
        with patch.object(
            target=virt,
            attribute="run_command",
            return_value=(True, json.dumps(self.IMAGE_INFO), ""),
        ) as run_command:
            result = virt.get_oc_image_info(image="quay.io/test/image")

        assert result == self.IMAGE_INFO, "Expected parsed image info JSON"
        run_command.assert_called_once_with(
            command=["oc", "image", "-o", "json", "info", "quay.io/test/image", "--filter-by-os", "linux/amd64"],
            check=False,
            verify_stderr=False,
        )

    def test_stderr_warning_does_not_discard_valid_json(self) -> None:
        with patch.object(
            target=virt,
            attribute="run_command",
            return_value=(True, json.dumps(self.IMAGE_INFO), "warning on stderr"),
        ):
            result = virt.get_oc_image_info(image="quay.io/test/image")

        assert result == self.IMAGE_INFO, "Valid JSON discarded due to non-fatal stderr warning"

    def test_retries_transient_failure_then_succeeds(self) -> None:
        with (
            patch.object(
                target=virt,
                attribute="run_command",
                side_effect=[(False, "", "503 Service Unavailable"), (True, json.dumps(self.IMAGE_INFO), "")],
            ) as run_command,
            patch.object(TimeoutSampler, "__init__", new=retry_timeout_init),
        ):
            result = virt.get_oc_image_info(image="quay.io/test/image")

        assert result == self.IMAGE_INFO, "Transient Quay failure was not retried"
        assert run_command.call_count == 2, "Expected a single retry before success"

    def test_accepts_empty_dict_sample(self) -> None:
        with patch.object(
            target=virt,
            attribute="run_command",
            return_value=(True, "{}", ""),
        ) as run_command:
            result = virt.get_oc_image_info(image="quay.io/test/image")

        assert result == {}, "Empty JSON object should be accepted as a valid sample"
        assert run_command.call_count == 1, "Empty JSON object should not trigger a retry"

    def test_retries_unparseable_output_then_succeeds(self) -> None:
        with (
            patch.object(
                target=virt,
                attribute="run_command",
                side_effect=[(True, "not json", ""), (True, json.dumps(self.IMAGE_INFO), "")],
            ) as run_command,
            patch.object(TimeoutSampler, "__init__", new=retry_timeout_init),
        ):
            result = virt.get_oc_image_info(image="quay.io/test/image")

        assert result == self.IMAGE_INFO, "Unparseable output was not retried"
        assert run_command.call_count == 2, "Expected a single retry after unparseable output"

    def test_timeout_logs_unparseable_output(self) -> None:
        with (
            patch.object(
                target=virt,
                attribute="run_command",
                return_value=(True, "not json", ""),
            ),
            patch.object(TimeoutSampler, "__init__", new=short_timeout_init),
            patch.object(target=virt, attribute="LOGGER") as logger,
        ):
            with raises(TimeoutExpiredError):
                virt.get_oc_image_info(image="quay.io/test/image")

        timeout_log = logger.error.call_args.args[-1]
        assert "last error:" in timeout_log, "Timeout log lost the timeout diagnostic prefix"
        assert "unparseable output: not json" in timeout_log, "Timeout log lost the unparseable-output diagnostic"

    def test_timeout_logs_last_error(self) -> None:
        with (
            patch.object(
                target=virt,
                attribute="run_command",
                return_value=(False, "", "503 Service Unavailable"),
            ),
            patch.object(TimeoutSampler, "__init__", new=short_timeout_init),
            patch.object(target=virt, attribute="LOGGER") as logger,
        ):
            with raises(TimeoutExpiredError):
                virt.get_oc_image_info(image="quay.io/test/image")

        timeout_log = logger.error.call_args.args[-1]
        assert "last error:" in timeout_log, "Timeout log lost the timeout diagnostic prefix"
        assert "503 Service Unavailable" in timeout_log, "Timeout log lost the last underlying error"

    def test_caches_successful_result(self) -> None:
        with patch.object(
            target=virt,
            attribute="run_command",
            return_value=(True, json.dumps(self.IMAGE_INFO), ""),
        ) as run_command:
            first_result = virt.get_oc_image_info(image="quay.io/test/image")
            second_result = virt.get_oc_image_info(image="quay.io/test/image")

        assert first_result == second_result == self.IMAGE_INFO, "Cached result differs from direct result"
        assert run_command.call_count == 1, "Repeated call should hit the cache instead of running oc again"


class TestVirtualMachineForTestsLabel:
    def test_label_preserved_when_body_replaces_metadata(self):
        """Caller-provided label must survive generate_body() metadata overwrite."""
        vm = VirtualMachineForTests.__new__(VirtualMachineForTests)
        vm.name = "test-vm"
        body_labels = {"existing": "true"}
        vm.body = {
            "metadata": {"labels": body_labels},
            "spec": {"template": {"spec": {"domain": {}}}},
        }
        vm.label = {"changedBlockTracking": "true"}
        vm.annotations = None
        vm.res = {"metadata": {"name": "test-vm"}}

        vm.generate_body()

        assert vm.res["metadata"]["labels"]["changedBlockTracking"] == "true"
        assert vm.res["metadata"]["labels"]["existing"] == "true"
        assert body_labels == {"existing": "true"}
        assert vm.body["metadata"]["labels"] == {"existing": "true"}
        assert "name" not in vm.body["metadata"]
        assert vm.res["metadata"]["name"] == "test-vm"


@mark.unit
class TestWaitForWindowsVm:
    @mark.parametrize("version", ["2019", "2025"])
    def test_waits_for_expected_caption(self, mock_vm: MagicMock, version: str) -> None:
        samples = iter([
            {"Caption": None},
            {"Caption": ""},
            {"Caption": "Microsoft Windows Server 2016 Standard", "CSName": f"server-{version}"},
            {"Caption": f"Microsoft Windows Server {version} Standard"},
        ])
        with patch.object(target=virt, attribute="get_windows_os_properties") as cim_query:
            with patch.object(target=virt, attribute="TimeoutSampler", return_value=samples) as sampler:
                result = virt.wait_for_windows_vm(vm=mock_vm, version=version, timeout=30)

        assert result is True, "Expected Windows version was not recognized"
        with raises(StopIteration):
            next(samples)
        sampler.assert_called_once_with(
            wait_timeout=30,
            sleep=15,
            func=cim_query,
            exceptions_dict={CommandExecFailed: [], SSHException: [], OSError: [], JSONDecodeError: [], EOFError: []},
            ssh_exec=mock_vm.ssh_exec,
        )

    @mark.parametrize(
        "error",
        [
            SSHException("Guest SSH is starting"),
            OSError("Connection refused"),
            EOFError("SSH connection closed"),
            CommandExecFailed(name="CIM query", err="Guest is starting"),
            JSONDecodeError(msg="Incomplete output", doc="", pos=0),
        ],
    )
    def test_retries_transient_query_failures(self, mock_vm: MagicMock, error: Exception) -> None:
        with (
            patch.object(
                target=virt,
                attribute="get_windows_os_properties",
                autospec=True,
                side_effect=[error, {"Caption": "Microsoft Windows Server 2025"}],
            ) as query,
            patch("time.sleep"),
        ):
            assert virt.wait_for_windows_vm(vm=mock_vm, version="2025", timeout=1) is True, (
                "Transient failure was not retried"
            )
        assert query.call_count == 2, "Expected a single retry before the guest became ready"

    @mark.parametrize("error", [ValueError("Unexpected format"), TypeError("Invalid query implementation")])
    def test_stops_on_unexpected_query_failure(self, mock_vm: MagicMock, error: Exception) -> None:
        with patch.object(
            target=virt, attribute="get_windows_os_properties", autospec=True, side_effect=error
        ) as query:
            with raises(TimeoutExpiredError) as failure:
                virt.wait_for_windows_vm(vm=mock_vm, version="2025", timeout=1)
        assert failure.value.last_exp is error, "Readiness failure lost the original exception"
        query.assert_called_once()

    @mark.parametrize("sample,error_type", [({}, KeyError), (None, TypeError), ([], TypeError)])
    def test_rejects_malformed_os_properties(
        self, mock_vm: MagicMock, sample: object, error_type: type[Exception]
    ) -> None:
        with patch.object(target=virt, attribute="TimeoutSampler", return_value=iter([sample])):
            with raises(error_type):
                virt.wait_for_windows_vm(vm=mock_vm, version="2025", timeout=1)

    @mark.parametrize("last_exception", [None, OSError("Guest SSH unavailable")])
    def test_propagates_readiness_timeout(self, mock_vm: MagicMock, last_exception: Exception | None) -> None:
        samples = MagicMock()
        original_error = TimeoutExpiredError(value="Windows OS unavailable", last_exp=last_exception, elapsed_time=30)
        samples.__iter__.side_effect = original_error
        with patch.object(target=virt, attribute="TimeoutSampler", return_value=samples):
            with raises(TimeoutExpiredError) as failure:
                virt.wait_for_windows_vm(vm=mock_vm, version="2025", timeout=30)
        assert mock_vm.name in failure.value.value and "2025" in failure.value.value, (
            "Windows readiness context was lost"
        )
        assert original_error.value in failure.value.value, "Sampler diagnostics were lost"
        assert failure.value.__cause__ is original_error, "Original sampler failure was not chained"
        assert failure.value.last_exp is last_exception, "Last query exception was lost"
        assert failure.value.elapsed_time == 30, "Elapsed readiness wait was lost"

    def test_reports_exhausted_iterator(self, mock_vm: MagicMock) -> None:
        with patch.object(target=virt, attribute="TimeoutSampler", return_value=iter([])):
            with raises(TimeoutExpiredError, match="did not report Caption containing '2025'"):
                virt.wait_for_windows_vm(vm=mock_vm, version="2025", timeout=30)


class TestRunSshCommandWithDeadline:
    @staticmethod
    def _build_vm_with_blocked_session(blocked_command_event: Event) -> MagicMock:
        """Create a VM stub whose SSH session blocks until the given event is set."""
        vm = MagicMock()
        session = MagicMock()
        session.__enter__.return_value = session
        # An exec request that is never acknowledged blocks the command thread.
        session.run_cmd.side_effect = lambda *args, **kwargs: blocked_command_event.wait(timeout=30)
        vm.ssh_exec.executor.return_value.session.return_value = session
        return vm

    def test_deadline_expiration_closes_session(self) -> None:
        blocked_command_event = Event()
        vm = self._build_vm_with_blocked_session(blocked_command_event=blocked_command_event)
        try:
            with patch.object(target=virt, attribute="TIMEOUT_30SEC", new=0):
                with raises(TimeoutExpiredError, match="did not finish within"):
                    virt._run_ssh_command_with_deadline(vm=vm, command=["exit"], tcp_timeout=0, io_timeout=0)
            vm.ssh_exec.executor.return_value.session.return_value.close.assert_called_once()
        finally:
            blocked_command_event.set()

    def test_session_created_with_tcp_timeout_and_command_with_io_timeout(self) -> None:
        vm = MagicMock()
        session = MagicMock()
        session.__enter__.return_value = session
        session.run_cmd.return_value = (0, "", "")
        vm.ssh_exec.executor.return_value.session.return_value = session
        result = virt._run_ssh_command_with_deadline(vm=vm, command=["exit"], tcp_timeout=12, io_timeout=34)
        vm.ssh_exec.executor.return_value.session.assert_called_once_with(timeout=12)
        session.run_cmd.assert_called_once_with(["exit"], timeout=34)
        assert result == (0, "", ""), f"Expected the command result, got {result}"

    def test_command_exception_is_reraised(self) -> None:
        vm = MagicMock()
        session = MagicMock()
        session.__enter__.return_value = session
        session.run_cmd.side_effect = SSHException("guest is starting")
        vm.ssh_exec.executor.return_value.session.return_value = session
        with raises(SSHException, match="guest is starting"):
            virt._run_ssh_command_with_deadline(vm=vm, command=["exit"], tcp_timeout=0, io_timeout=0)


class TestWaitForSshConnectivity:
    @staticmethod
    def _probe_results_stub(results: list[tuple[int, str, str]]) -> tuple[Callable[..., Any], list[Any]]:
        """Build a real-function stub for the SSH probe, recording calls and returning queued results.

        A real function (not a MagicMock) is required: TimeoutSampler introspects its func
        (timeout_sampler._get_func_info unwraps `func` attributes), and on a MagicMock that
        introspection recurses until RecursionError, which pytest's traceback handling then
        amplifies into unbounded memory growth.
        """
        attempts: list[Any] = []

        def probe(vm: Any, command: list[str], tcp_timeout: int, io_timeout: int) -> tuple[int, str, str]:
            attempts.append(call(vm=vm, command=command, tcp_timeout=tcp_timeout, io_timeout=io_timeout))
            return results[min(len(attempts) - 1, len(results) - 1)]

        return probe, attempts

    def test_nonzero_result_is_retried_until_zero(self) -> None:
        vm = MagicMock()
        probe, attempts = self._probe_results_stub(results=[(1, "err", ""), (0, "", "")])
        with patch.object(target=virt, attribute="_run_ssh_command_with_deadline", new=probe):
            with patch.object(target=virt, attribute="TIMEOUT_5SEC", new=1):
                virt.wait_for_ssh_connectivity(vm=vm, timeout=10, tcp_timeout=1)
        assert len(attempts) == 2, f"Expected a retry after the nonzero result, got {len(attempts)}"
        assert attempts == [call(vm=vm, command=["exit"], tcp_timeout=1, io_timeout=virt.TIMEOUT_30SEC)] * len(
            attempts
        ), f"Expected the probe to use the bounded io timeout, got {attempts}"

    def test_repeated_nonzero_results_raise_timeout(self) -> None:
        vm = MagicMock()
        probe, attempts = self._probe_results_stub(results=[(1, "err", "")])
        with patch.object(target=virt, attribute="_run_ssh_command_with_deadline", new=probe):
            with patch.object(target=virt, attribute="TIMEOUT_5SEC", new=1):
                with raises(TimeoutExpiredError):
                    virt.wait_for_ssh_connectivity(vm=vm, timeout=2, tcp_timeout=1)


class TestStartVmAndWaitForSshConnectivity:
    def test_without_expected_addresses_skips_ifaces_wait(self) -> None:
        vm = MagicMock()
        with patch.object(target=virt, attribute="wait_for_ssh_connectivity") as mock_wait_for_ssh:
            with patch.object(target=virt, attribute="wait_for_ifaces_status") as mock_wait_for_ifaces:
                virt.start_vm_and_wait_for_ssh_connectivity(vm=vm)
        vm.start.assert_called_once_with(wait=True)
        vm.wait_for_agent_connected.assert_called_once_with()
        mock_wait_for_ssh.assert_called_once_with(vm=vm)
        mock_wait_for_ifaces.assert_not_called()

    def test_with_expected_addresses_waits_for_ifaces_status(self) -> None:
        vm = MagicMock()
        ip_addresses_by_spec_net_name = {"bridge-net": ["172.16.0.2"]}
        with patch.object(target=virt, attribute="wait_for_ssh_connectivity") as mock_wait_for_ssh:
            with patch.object(target=virt, attribute="wait_for_ifaces_status") as mock_wait_for_ifaces:
                ordered_calls = MagicMock()
                ordered_calls.attach_mock(vm.start, "vm_start")
                ordered_calls.attach_mock(vm.wait_for_agent_connected, "agent_connected")
                ordered_calls.attach_mock(mock_wait_for_ssh, "ssh_connectivity")
                ordered_calls.attach_mock(mock_wait_for_ifaces, "ifaces_status")
                virt.start_vm_and_wait_for_ssh_connectivity(
                    vm=vm,
                    ip_addresses_by_spec_net_name=ip_addresses_by_spec_net_name,
                )
        assert ordered_calls.mock_calls == [
            call.vm_start(wait=True),
            call.agent_connected(),
            call.ssh_connectivity(vm=vm),
            call.ifaces_status(
                vm=vm,
                ip_addresses_by_spec_net_name=ip_addresses_by_spec_net_name,
            ),
        ], f"Expected the startup sequence in order, got {ordered_calls.mock_calls}"
        mock_wait_for_ifaces.assert_called_once_with(
            vm=vm,
            ip_addresses_by_spec_net_name=ip_addresses_by_spec_net_name,
        )
