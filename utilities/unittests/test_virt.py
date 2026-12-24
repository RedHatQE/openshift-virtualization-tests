"""Unit tests for utilities.virt helpers."""

import importlib
import json
import sys
from json import JSONDecodeError
from unittest.mock import MagicMock, patch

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


class TestWaitForCloudInitNetworkAddresses:
    @staticmethod
    def _build_vm(ethernets: dict, ip_address_output: str, rc: int = 0) -> MagicMock:
        """Create a VM stub whose SSH command returns the given `ip -j address` output."""
        vm = MagicMock()
        vm.name = "test-vm"
        vm.cloud_init_data = {"networkData": {"version": 2, "ethernets": ethernets}}
        vm.ssh_exec.run_command.return_value = (rc, ip_address_output, "")
        return vm

    def test_returns_when_all_configured_addresses_present(self) -> None:
        vm = self._build_vm(
            ethernets={"eth1": {"addresses": ["172.16.0.2/24"]}},
            ip_address_output='[{"ifname": "eth1", "addr_info": [{"local": "172.16.0.2"}]}]',
        )
        virt.wait_for_cloud_init_network_addresses(vm=vm)
        vm.ssh_exec.run_command.assert_called_once()

    @mark.parametrize(
        "guest_iface_name",
        ["eth0", "enp1s0"],
    )
    def test_alternative_primary_interface_names(self, guest_iface_name: str) -> None:
        # _apply_ipv6_masquerade_cloud_init configures both eth0 and enp1s0 as alternative names
        # for the same primary NIC; only the name the guest uses must be verified.
        vm = self._build_vm(
            ethernets={
                "eth0": {"match": {"name": "eth0"}, "addresses": ["fd00:0:0::2"]},
                "enp1s0": {"match": {"name": "enp1s0"}, "addresses": ["fd00:0:0::2"]},
            },
            ip_address_output=f'[{{"ifname": "{guest_iface_name}", "addr_info": [{{"local": "fd00::2"}}]}}]',
        )
        virt.wait_for_cloud_init_network_addresses(vm=vm)

    def test_equivalent_ipv6_representations(self) -> None:
        vm = self._build_vm(
            ethernets={"eth1": {"addresses": ["fd00:0:0::2/64"]}},
            ip_address_output='[{"ifname": "eth1", "addr_info": [{"local": "fd00::2"}]}]',
        )
        virt.wait_for_cloud_init_network_addresses(vm=vm)

    def test_addressless_interfaces_do_not_trigger_a_wait(self) -> None:
        vm = self._build_vm(
            ethernets={"eth3": {"dhcp4": False}},
            ip_address_output="[]",
        )
        virt.wait_for_cloud_init_network_addresses(vm=vm)
        vm.ssh_exec.run_command.assert_not_called()

    def test_missing_required_address_times_out(self) -> None:
        vm = self._build_vm(
            ethernets={"eth1": {"addresses": ["172.16.0.2/24"]}},
            ip_address_output='[{"ifname": "eth1", "addr_info": []}]',
        )
        with patch.object(target=virt, attribute="TIMEOUT_2MIN", new=1):
            with patch.object(target=virt, attribute="TIMEOUT_5SEC", new=1):
                with raises(TimeoutExpiredError):
                    virt.wait_for_cloud_init_network_addresses(vm=vm)

    def test_nonzero_command_result_times_out(self) -> None:
        vm = self._build_vm(ethernets={"eth1": {"addresses": ["172.16.0.2/24"]}}, ip_address_output="", rc=1)
        with patch.object(target=virt, attribute="TIMEOUT_2MIN", new=1):
            with patch.object(target=virt, attribute="TIMEOUT_5SEC", new=1):
                with raises(TimeoutExpiredError):
                    virt.wait_for_cloud_init_network_addresses(vm=vm)
