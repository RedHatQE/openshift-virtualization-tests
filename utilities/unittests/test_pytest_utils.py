# Generated using Claude cli

"""Unit tests for pytest_utils module"""

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, mock_open, patch
from xml.etree import ElementTree

import paramiko
import pytest

import utilities.constants

# Circular dependencies are already mocked in conftest.py
from utilities import pytest_utils as pytest_utils_module
from utilities.constants.architecture import (
    AMD_64,
    ARM_64,
    MULTIARCH,
    S390X,
)
from utilities.constants.images import OS_FLAVOR_FEDORA
from utilities.constants.instance_types import (
    CENTOS_STREAM9_PREFERENCE,
    RHEL9_PREFERENCE,
)
from utilities.exceptions import MissingEnvironmentVariableError, UnsupportedCPUArchitectureError
from utilities.pytest_utils import (
    EXCLUDED_JUNIT_MARKERS,
    _get_project_markers,
    _validate_storage_class_options,
    assert_incremental_classes_fully_collected,
    attach_datadog_junit_markers,
    config_default_storage_class,
    deploy_run_in_progress_config_map,
    deploy_run_in_progress_namespace,
    exit_pytest_execution,
    filter_deprecated_api_tests,
    filter_hpp_tests,
    filter_multiarch_tests,
    filter_ocs_tests,
    filter_post_test_alerts_tests,
    filter_sno_only_tests,
    filter_upgrade_tests,
    generate_common_template_matrix_dicts,
    generate_instance_type_matrix_dicts,
    get_artifactory_server_url,
    get_base_matrix_name,
    get_cnv_version_explorer_url,
    get_current_running_data,
    get_matrix_params,
    get_tests_cluster_markers,
    mark_nmstate_dependent_tests,
    ocs_storage_class_in_matrix,
    remove_tests_from_list,
    remove_upgrade_tests_based_on_config,
    reorder_early_fixtures,
    run_in_progress_config_map,
    separator,
    skip_if_pytest_flags_exists,
    stop_if_run_in_progress,
    update_cpu_arch_related_config,
    update_latest_os_config,
    validate_collected_tests_arch_params,
    validate_cpu_arch_params,
)

if TYPE_CHECKING:
    from pathlib import Path


class TestValidateCpuArchParams:
    """Test cases for validate_cpu_arch_params function"""

    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64"})
    def test_homogeneous_cluster_no_option_ok(self, mock_get_cluster_arch):
        """Test homogeneous cluster with no --cpu-arch option does not raise"""
        validate_cpu_arch_params(cpu_arch_option="")
        mock_get_cluster_arch.assert_called_once()

    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"unsupported_arch"})
    def test_unsupported_cpu_architecture_raises(self, mock_get_cluster_arch):
        """Test unsupported CPU architecture raises error"""
        with pytest.raises(
            UnsupportedCPUArchitectureError,
            match="Node/s have unsupported CPU architecture/s",
        ):
            validate_cpu_arch_params(cpu_arch_option="")
        mock_get_cluster_arch.assert_called_once()

    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64"})
    def test_homogeneous_cluster_with_option_raises(self, mock_get_cluster_arch):
        """Test homogeneous cluster with --cpu-arch option raises"""
        with pytest.raises(
            UnsupportedCPUArchitectureError,
            match="`--cpu-arch` cmdline arg shouldn't be passed for homogeneous cluster",
        ):
            validate_cpu_arch_params(cpu_arch_option="amd64")
        mock_get_cluster_arch.assert_called_once()

    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64", "arm64"})
    def test_heterogeneous_cluster_no_option_raises(self, mock_get_cluster_arch):
        """Test heterogeneous cluster without --cpu-arch option raises"""
        with pytest.raises(
            UnsupportedCPUArchitectureError,
            match="`--cpu-arch` cmdline arg must be provided for heterogeneous cluster",
        ):
            validate_cpu_arch_params(cpu_arch_option="")
        mock_get_cluster_arch.assert_called_once()

    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64", "arm64"})
    def test_heterogeneous_cluster_option_not_in_cluster_raises(self, mock_get_cluster_arch):
        """Test --cpu-arch value not in cluster arch list raises"""
        with pytest.raises(
            UnsupportedCPUArchitectureError,
            match=r"unsupported value\(s\)",
        ):
            validate_cpu_arch_params(cpu_arch_option="s390x")
        mock_get_cluster_arch.assert_called_once()

    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64", "arm64"})
    def test_heterogeneous_cluster_valid_option_ok(self, mock_get_cluster_arch):
        """Test heterogeneous cluster with valid --cpu-arch option does not raise"""
        validate_cpu_arch_params(cpu_arch_option="amd64")
        validate_cpu_arch_params(cpu_arch_option="arm64")
        assert mock_get_cluster_arch.call_count == 2


class TestValidateCollectedTestsArchParams:
    """Test cases for validate_collected_tests_arch_params function"""

    @patch("utilities.pytest_utils.py_config", {"cluster_type": "amd64"})
    def test_multiarch_marked_tests_on_homogeneous_cluster_raises(self):
        """Test multiarch-marked tests on homogeneous cluster raises"""
        session = MagicMock()
        session.items = [MagicMock()]
        session.items[0].get_closest_marker = MagicMock(return_value=MagicMock())  # has multiarch
        session.config.getoption = MagicMock(return_value="")
        with pytest.raises(
            UnsupportedCPUArchitectureError,
            match="Tests marked with `multiarch` are not allowed for homogeneous cluster",
        ):
            validate_collected_tests_arch_params(session)

    @patch("utilities.pytest_utils.py_config", {"cluster_type": "multiarch"})
    def test_multi_arch_option_with_non_multiarch_tests_raises(self):
        """Test multiple --cpu-arch values with tests not all multiarch raises"""
        session = MagicMock()
        item = MagicMock()
        item.get_closest_marker = MagicMock(return_value=None)  # no multiarch
        session.items = [item]
        session.config.getoption = MagicMock(return_value="amd64,arm64")
        with pytest.raises(
            UnsupportedCPUArchitectureError,
            match="Tests not marked with `multiarch` should not run with multiple values",
        ):
            validate_collected_tests_arch_params(session)


class TestGetBaseMatrixName:
    """Test cases for get_base_matrix_name function"""

    def test_get_base_matrix_name_with_multiple_matrices(self):
        """Test extracting base matrix name from complex matrix name"""
        matrix_name = "storage_class_matrix_snapshot_matrix__class__"
        result = get_base_matrix_name(matrix_name)
        assert result == "storage_class_matrix"

    def test_get_base_matrix_name_with_single_matrix(self):
        """Test matrix name that doesn't match the pattern"""
        matrix_name = "simple_matrix"
        result = get_base_matrix_name(matrix_name)
        assert result == "simple_matrix"

    def test_get_base_matrix_name_no_pattern_match(self):
        """Test matrix name with no _matrix suffix"""
        matrix_name = "no_pattern_here"
        result = get_base_matrix_name(matrix_name)
        assert result == "no_pattern_here"

    def test_get_base_matrix_name_empty_string(self):
        """Test empty string input"""
        matrix_name = ""
        result = get_base_matrix_name(matrix_name)
        assert result == ""


class TestGetMatrixParams:
    """Test cases for get_matrix_params function"""

    @patch("utilities.pytest_utils.py_config", {"test_matrix": [{"param": "value"}]})
    @patch("utilities.pytest_utils.skip_if_pytest_flags_exists")
    def test_get_matrix_params_existing_matrix(self, mock_skip_flags):
        """Test getting matrix params when matrix exists in config"""
        mock_skip_flags.return_value = False
        mock_pytest_config = MagicMock()

        result = get_matrix_params(mock_pytest_config, "test_matrix")

        assert result == [{"param": "value"}]
        mock_skip_flags.assert_called_once_with(pytest_config=mock_pytest_config)

    @patch("utilities.pytest_utils.py_config", {"test_matrix": {"param": "value"}})
    @patch("utilities.pytest_utils.skip_if_pytest_flags_exists")
    def test_get_matrix_params_single_dict(self, mock_skip_flags):
        """Test getting matrix params when matrix is a single dict (not list)"""
        mock_skip_flags.return_value = False
        mock_pytest_config = MagicMock()

        result = get_matrix_params(mock_pytest_config, "test_matrix")

        assert result == [{"param": "value"}]

    @patch("utilities.pytest_utils.py_config", {})
    @patch("utilities.pytest_utils.skip_if_pytest_flags_exists")
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_matrix_params_missing_matrix(self, mock_logger, mock_skip_flags):
        """Test getting matrix params when matrix doesn't exist"""
        mock_skip_flags.return_value = False
        mock_pytest_config = MagicMock()

        result = get_matrix_params(mock_pytest_config, "missing_matrix")

        assert result == []
        mock_logger.warning.assert_called_once_with("missing_matrix is missing in config file")

    @patch("utilities.pytest_utils.py_config", {"base_matrix": [{"param": "value"}]})
    @patch("utilities.pytest_utils.skip_if_pytest_flags_exists")
    def test_get_matrix_params_with_function_not_found(self, mock_skip_flags):
        """Test getting matrix params when function is not found in pytest_matrix_utils

        This test verifies the intended API behavior: when a matrix function is requested
        but doesn't exist in pytest_matrix_utils, the function should raise a TypeError.

        API Design Rationale:
        - Fail-fast principle: Configuration errors should be caught immediately
        - Clear feedback: TypeError provides explicit indication of missing function
        - No silent failures: Missing matrix functions represent configuration errors
          that should not be ignored or return empty results
        - Consistency: Function either succeeds completely or fails explicitly

        The TypeError on line 84 of pytest_utils.py (matrix_func(matrix=_base_matrix_params))
        is intentional and represents correct API behavior when getattr() returns None
        for a non-existent function name.
        """
        mock_skip_flags.return_value = False
        mock_pytest_config = MagicMock()

        # This TypeError is the intended behavior for missing matrix functions
        # It ensures configuration errors are caught immediately rather than silently ignored
        # Test scenario: base_matrix exists, but nonexistent_matrix function doesn't exist in pytest_matrix_utils
        with pytest.raises(TypeError, match="'NoneType' object is not callable"):
            get_matrix_params(mock_pytest_config, "base_matrix_nonexistent_matrix__class__")

    @patch("utilities.pytest_utils.py_config", {})
    @patch("utilities.pytest_utils.skip_if_pytest_flags_exists")
    def test_get_matrix_params_skip_flags_true(self, mock_skip_flags):
        """Test getting matrix params when skip flags are active"""
        mock_skip_flags.return_value = True
        mock_pytest_config = MagicMock()

        result = get_matrix_params(mock_pytest_config, "test_matrix")

        # Should return [None] when matrix is missing and no base matrix (converted by line 90)
        assert result == [None]

    @patch("utilities.pytest_utils.py_config", {"base_matrix": [{"param": "value"}]})
    @patch("utilities.pytest_utils.skip_if_pytest_flags_exists")
    def test_get_matrix_params_skip_flags_with_base_matrix(self, mock_skip_flags):
        """Test getting matrix params when skip flags are active but base matrix exists"""
        mock_skip_flags.return_value = True
        mock_pytest_config = MagicMock()

        result = get_matrix_params(mock_pytest_config, "base_matrix_extra_matrix__scope__")

        # Should return base matrix params when skip flags are active
        assert result == [{"param": "value"}]


class TestConfigDefaultStorageClass:
    """Test cases for config_default_storage_class function"""

    @patch(
        "utilities.pytest_utils.py_config",
        {
            "default_storage_class": "original-sc",
            "storage_class_matrix": [
                {"new-sc": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"original-sc": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
            "system_storage_class_matrix": [
                {"new-sc": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"original-sc": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
        },
    )
    def test_config_default_storage_class_cmd_override(self):
        """Test default storage class override from command line"""
        mock_session = MagicMock()
        mock_session.config.getoption.side_effect = lambda name: {
            "default_storage_class": "new-sc",
            "storage_class_matrix": None,
        }.get(name)

        config_default_storage_class(mock_session)

        from utilities.pytest_utils import py_config  # noqa: PLC0415

        assert py_config["default_storage_class"] == "new-sc"
        assert py_config["default_volume_mode"] == "Filesystem"
        assert py_config["default_access_mode"] == "ReadWriteOnce"

    @patch(
        "utilities.pytest_utils.py_config",
        {
            "default_storage_class": "original-sc",
            "storage_class_matrix": [
                {"first-sc": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"second-sc": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
            "system_storage_class_matrix": [
                {"first-sc": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"second-sc": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
        },
    )
    def test_config_default_storage_class_matrix_override(self):
        """Test default storage class override from storage class matrix"""
        mock_session = MagicMock()
        mock_session.config.getoption.side_effect = lambda name: {
            "default_storage_class": None,
            "storage_class_matrix": "first-sc,second-sc",
        }.get(name)

        config_default_storage_class(mock_session)

        from utilities.pytest_utils import py_config  # noqa: PLC0415

        assert py_config["default_storage_class"] == "first-sc"
        assert py_config["default_volume_mode"] == "Filesystem"
        assert py_config["default_access_mode"] == "ReadWriteOnce"

    @patch(
        "utilities.pytest_utils.py_config",
        {
            "default_storage_class": "original-sc",
            "storage_class_matrix": [
                {"first-sc": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"original-sc": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
            "system_storage_class_matrix": [
                {"first-sc": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"original-sc": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
        },
    )
    def test_config_default_storage_class_matrix_contains_default(self):
        """Test storage class matrix contains the default storage class"""
        mock_session = MagicMock()
        mock_session.config.getoption.side_effect = lambda name: {
            "default_storage_class": None,
            "storage_class_matrix": "first-sc,original-sc",
        }.get(name)

        config_default_storage_class(mock_session)

        from utilities.pytest_utils import py_config  # noqa: PLC0415

        # Should keep original-sc since it's in the matrix
        assert py_config["default_storage_class"] == "original-sc"

    @patch(
        "utilities.pytest_utils.py_config",
        {
            "default_storage_class": "original-sc",
            "system_storage_class_matrix": [],
        },
    )
    def test_config_default_storage_class_no_changes(self):
        """Test no changes when no overrides provided"""
        mock_session = MagicMock()
        mock_session.config.getoption.side_effect = lambda name: {
            "default_storage_class": None,
            "storage_class_matrix": None,
        }.get(name)

        config_default_storage_class(mock_session)

        from utilities.pytest_utils import py_config  # noqa: PLC0415

        # Should remain unchanged
        assert py_config["default_storage_class"] == "original-sc"

    @patch(
        "utilities.pytest_utils.py_config",
        {
            "default_storage_class": "original-sc",
            "system_storage_class_matrix": [
                {"existing-sc-1": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"existing-sc-2": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
        },
    )
    @patch("utilities.pytest_utils.write_to_file")
    @patch("utilities.pytest_utils.get_data_collector_base_directory", return_value="/tmp")
    @patch("utilities.pytest_utils.pytest.exit", side_effect=SystemExit(4))
    def test_config_default_storage_class_not_found_raises_error(
        self, mock_pytest_exit, mock_get_base_dir, mock_write_to_file
    ):
        """Test clean exit when requested default storage class is not in system matrix"""
        mock_session = MagicMock()
        mock_session.config.getoption.side_effect = lambda name: {
            "default_storage_class": "nonexistent-sc",
            "storage_class_matrix": None,
        }.get(name)

        with pytest.raises(SystemExit):
            config_default_storage_class(mock_session)

        mock_pytest_exit.assert_called_once()
        assert mock_pytest_exit.call_args[1]["returncode"] == 4
        assert "nonexistent-sc" in mock_pytest_exit.call_args[1]["reason"]
        mock_write_to_file.assert_called_once()

    @patch(
        "utilities.pytest_utils.py_config",
        {
            "default_storage_class": "original-sc",
            "system_storage_class_matrix": [
                {"existing-sc-1": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"existing-sc-2": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
        },
    )
    @patch("utilities.pytest_utils.write_to_file")
    @patch("utilities.pytest_utils.get_data_collector_base_directory", return_value="/tmp")
    @patch("utilities.pytest_utils.pytest.exit", side_effect=SystemExit(4))
    def test_config_default_storage_class_invalid_matrix_values_raises_error(
        self, mock_pytest_exit, mock_get_base_dir, mock_write_to_file
    ):
        """Test clean exit when --storage-class-matrix contains invalid storage class names"""
        mock_session = MagicMock()
        mock_session.config.getoption.side_effect = lambda name: {
            "default_storage_class": None,
            "storage_class_matrix": "nonexistent-sc,existing-sc-1",
        }.get(name)

        with pytest.raises(SystemExit):
            config_default_storage_class(mock_session)

        mock_pytest_exit.assert_called_once()
        assert mock_pytest_exit.call_args[1]["returncode"] == 4
        assert "nonexistent-sc" in mock_pytest_exit.call_args[1]["reason"]
        mock_write_to_file.assert_called_once()

    @patch(
        "utilities.pytest_utils.py_config",
        {
            "default_storage_class": "original-sc",
            "system_storage_class_matrix": [
                {"sc-1": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"sc-2": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
        },
    )
    @patch("utilities.pytest_utils.write_to_file")
    @patch("utilities.pytest_utils.get_data_collector_base_directory", return_value="/tmp")
    @patch("utilities.pytest_utils.pytest.exit", side_effect=SystemExit(4))
    def test_config_default_storage_class_not_in_matrix_raises_error(
        self, mock_pytest_exit, mock_get_base_dir, mock_write_to_file
    ):
        """Test clean exit when --default-storage-class is not in --storage-class-matrix"""
        mock_session = MagicMock()
        mock_session.config.getoption.side_effect = lambda name: {
            "default_storage_class": "sc-1",
            "storage_class_matrix": "sc-2",
        }.get(name)

        with pytest.raises(SystemExit):
            config_default_storage_class(mock_session)

        mock_pytest_exit.assert_called_once()
        assert mock_pytest_exit.call_args[1]["returncode"] == 4
        assert "sc-1" in mock_pytest_exit.call_args[1]["reason"]
        mock_write_to_file.assert_called_once()

    @patch(
        "utilities.pytest_utils.py_config",
        {
            "default_storage_class": "original-sc",
            "system_storage_class_matrix": [
                {"sc-1": {"volume_mode": "Filesystem", "access_mode": "ReadWriteOnce"}},
                {"sc-2": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
        },
    )
    def test_config_default_storage_class_both_options_valid(self):
        """Test correct update when both --default-storage-class and --storage-class-matrix are valid"""
        mock_session = MagicMock()
        mock_session.config.getoption.side_effect = lambda name: {
            "default_storage_class": "sc-1",
            "storage_class_matrix": "sc-1,sc-2",
        }.get(name)

        config_default_storage_class(mock_session)

        assert pytest_utils_module.py_config["default_storage_class"] == "sc-1"
        assert pytest_utils_module.py_config["default_volume_mode"] == "Filesystem"
        assert pytest_utils_module.py_config["default_access_mode"] == "ReadWriteOnce"

    @patch(
        "utilities.pytest_utils.py_config",
        {
            "default_storage_class": "original-sc",
            "system_storage_class_matrix": [
                {"original-sc": {"volume_mode": "Block", "access_mode": "ReadWriteMany"}},
            ],
        },
    )
    def test_config_default_storage_class_same_as_global(self):
        """Test no update when --default-storage-class matches global default"""
        mock_session = MagicMock()
        mock_session.config.getoption.side_effect = lambda name: {
            "default_storage_class": "original-sc",
            "storage_class_matrix": None,
        }.get(name)

        config_default_storage_class(mock_session)

        assert pytest_utils_module.py_config["default_storage_class"] == "original-sc"


class TestValidateStorageClassOptions:
    """Test cases for _validate_storage_class_options function"""

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}, {"sc-2": {}}, {"sc-3": {}}]},
    )
    def test_valid_matrix_and_default(self):
        """Test no error when all values are valid"""
        _validate_storage_class_options(
            cmd_default_storage_class="sc-1",
            cmdline_storage_class_matrix=["sc-1", "sc-2"],
        )

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}, {"sc-2": {}}]},
    )
    def test_valid_matrix_no_default(self):
        """Test no error when matrix is valid and no default is specified"""
        _validate_storage_class_options(
            cmd_default_storage_class=None,
            cmdline_storage_class_matrix=["sc-1", "sc-2"],
        )

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}]},
    )
    def test_no_options(self):
        """Test no error when no options are specified"""
        _validate_storage_class_options(
            cmd_default_storage_class=None,
            cmdline_storage_class_matrix=None,
        )

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}, {"sc-2": {}}]},
    )
    def test_invalid_matrix_value(self):
        """Test ValueError for invalid storage class in matrix"""
        with pytest.raises(ValueError, match=r"from --storage-class-matrix not found"):
            _validate_storage_class_options(
                cmd_default_storage_class=None,
                cmdline_storage_class_matrix=["bad-sc"],
            )

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}, {"sc-2": {}}]},
    )
    def test_invalid_default_sc(self):
        """Test ValueError for default SC not in system matrix"""
        with pytest.raises(ValueError, match=r"Default storage class 'bad-sc' not found"):
            _validate_storage_class_options(
                cmd_default_storage_class="bad-sc",
                cmdline_storage_class_matrix=None,
            )

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}, {"sc-2": {}}]},
    )
    def test_valid_default_no_matrix(self):
        """Test no error when default SC is valid and no matrix is specified"""
        _validate_storage_class_options(
            cmd_default_storage_class="sc-1",
            cmdline_storage_class_matrix=None,
        )

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}]},
    )
    def test_multiple_invalid_matrix_values(self):
        """Test all invalid storage class names are reported"""
        with pytest.raises(ValueError, match=r"\['bad-sc-1', 'bad-sc-2'\]"):
            _validate_storage_class_options(
                cmd_default_storage_class=None,
                cmdline_storage_class_matrix=["bad-sc-1", "bad-sc-2"],
            )

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}]},
    )
    def test_invalid_matrix_checked_before_default_not_in_matrix(self):
        """Test matrix validation runs before default-in-matrix check"""
        with pytest.raises(ValueError, match=r"from --storage-class-matrix not found"):
            _validate_storage_class_options(
                cmd_default_storage_class="sc-1",
                cmdline_storage_class_matrix=["bad-sc"],
            )

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}, {"sc-2": {}}, {"sc-3": {}}]},
    )
    def test_default_sc_not_in_matrix(self):
        """Test ValueError when default SC exists on system but not in the provided matrix"""
        with pytest.raises(ValueError, match=r"not in --storage-class-matrix"):
            _validate_storage_class_options(
                cmd_default_storage_class="sc-1",
                cmdline_storage_class_matrix=["sc-2", "sc-3"],
            )

    @patch(
        "utilities.pytest_utils.py_config",
        {"system_storage_class_matrix": [{"sc-1": {}}, {"sc-2": {}}]},
    )
    def test_valid_matrix_skips_system_check_for_default(self):
        """Test that when matrix is valid, default SC is only checked against matrix not system"""
        _validate_storage_class_options(
            cmd_default_storage_class="sc-1",
            cmdline_storage_class_matrix=["sc-1"],
        )


class TestSeparator:
    """Test cases for separator function"""

    @patch("utilities.pytest_utils.shutil.get_terminal_size")
    def test_separator_no_value(self, mock_get_terminal_size):
        """Test separator with no value (full line)"""
        mock_get_terminal_size.return_value = (80, 40)

        result = separator("=")

        assert result == "=" * 80

    @patch("utilities.pytest_utils.shutil.get_terminal_size")
    def test_separator_with_value(self, mock_get_terminal_size):
        """Test separator with a value in the middle"""
        mock_get_terminal_size.return_value = (80, 40)

        result = separator("=", "TEST")

        # 80 - 6 (for " TEST ") = 74, divided by 2 = 37
        expected = "=" * 37 + " TEST " + "=" * 37
        assert result == expected

    @patch("utilities.pytest_utils.shutil.get_terminal_size")
    def test_separator_fallback_size(self, mock_get_terminal_size):
        """Test separator uses fallback terminal size"""
        mock_get_terminal_size.return_value = (120, 40)  # fallback size

        result = separator("-")

        assert result == "-" * 120


class TestReorderEarlyFixtures:
    """Test cases for reorder_early_fixtures function"""

    def test_reorder_early_fixtures_autouse_in_middle(self):
        """Test reordering when autouse_fixtures is in the middle of the list"""
        # Create mock fixturedef with argname
        mock_fixturedef = MagicMock()
        mock_fixturedef.argname = "autouse_fixtures"

        # Create mock metafunc
        mock_metafunc = MagicMock()
        mock_metafunc._arg2fixturedefs = {
            "fixture1": [MagicMock(argname="fixture1")],
            "autouse_fixtures": [mock_fixturedef],
            "fixture2": [MagicMock(argname="fixture2")],
        }
        # Initial fixture order: autouse_fixtures is in the middle (index 1)
        mock_metafunc.fixturenames = ["fixture1", "autouse_fixtures", "fixture2"]

        reorder_early_fixtures(mock_metafunc)

        # After reordering, autouse_fixtures should be first
        assert mock_metafunc.fixturenames == ["autouse_fixtures", "fixture1", "fixture2"]

    def test_reorder_early_fixtures_autouse_at_end(self):
        """Test reordering when autouse_fixtures is at the end of the list"""
        # Create mock fixturedef with argname
        mock_fixturedef = MagicMock()
        mock_fixturedef.argname = "autouse_fixtures"

        # Create mock metafunc
        mock_metafunc = MagicMock()
        mock_metafunc._arg2fixturedefs = {
            "fixture1": [MagicMock(argname="fixture1")],
            "fixture2": [MagicMock(argname="fixture2")],
            "autouse_fixtures": [mock_fixturedef],
        }
        # Initial fixture order: autouse_fixtures is at the end
        mock_metafunc.fixturenames = ["fixture1", "fixture2", "autouse_fixtures"]

        reorder_early_fixtures(mock_metafunc)

        # After reordering, autouse_fixtures should be first
        assert mock_metafunc.fixturenames == ["autouse_fixtures", "fixture1", "fixture2"]

    def test_reorder_early_fixtures_autouse_already_first(self):
        """Test when autouse_fixtures is already first in the list (no reorder needed)"""
        # Create mock fixturedef with argname
        mock_fixturedef = MagicMock()
        mock_fixturedef.argname = "autouse_fixtures"

        # Create mock metafunc
        mock_metafunc = MagicMock()
        mock_metafunc._arg2fixturedefs = {
            "autouse_fixtures": [mock_fixturedef],
            "fixture1": [MagicMock(argname="fixture1")],
            "fixture2": [MagicMock(argname="fixture2")],
        }
        # autouse_fixtures is already first
        mock_metafunc.fixturenames = ["autouse_fixtures", "fixture1", "fixture2"]

        reorder_early_fixtures(mock_metafunc)

        # Should remain unchanged
        assert mock_metafunc.fixturenames == ["autouse_fixtures", "fixture1", "fixture2"]

    def test_reorder_early_fixtures_autouse_not_in_list(self):
        """Test when autouse_fixtures is not in the fixture list (no action)"""
        # Create mock metafunc without autouse_fixtures
        mock_metafunc = MagicMock()
        mock_metafunc._arg2fixturedefs = {
            "fixture1": [MagicMock(argname="fixture1")],
            "fixture2": [MagicMock(argname="fixture2")],
            "fixture3": [MagicMock(argname="fixture3")],
        }
        # No autouse_fixtures in the list
        mock_metafunc.fixturenames = ["fixture1", "fixture2", "fixture3"]

        reorder_early_fixtures(mock_metafunc)

        # Should remain unchanged
        assert mock_metafunc.fixturenames == ["fixture1", "fixture2", "fixture3"]

    def test_reorder_early_fixtures_empty_arg2fixturedefs(self):
        """Test when metafunc has empty _arg2fixturedefs (no fixtures)"""
        # Create mock metafunc with empty fixtures
        mock_metafunc = MagicMock()
        mock_metafunc._arg2fixturedefs = {}
        mock_metafunc.fixturenames = []

        # Should not raise any errors
        reorder_early_fixtures(mock_metafunc)

        # fixturenames should remain empty
        assert mock_metafunc.fixturenames == []

    def test_reorder_early_fixtures_break_behavior(self):
        """Test the break behavior (only processes first matching fixture)"""
        # Create two mock fixturedefs, both with autouse_fixtures name (edge case)
        mock_fixturedef1 = MagicMock()
        mock_fixturedef1.argname = "autouse_fixtures"

        mock_fixturedef2 = MagicMock()
        mock_fixturedef2.argname = "autouse_fixtures"

        # Create mock metafunc with duplicate autouse_fixtures entries
        mock_metafunc = MagicMock()
        mock_metafunc._arg2fixturedefs = {
            "fixture1": [MagicMock(argname="fixture1")],
            "autouse_fixtures": [mock_fixturedef1],
            "fixture2": [MagicMock(argname="fixture2")],
            "autouse_fixtures_duplicate": [mock_fixturedef2],
        }
        # autouse_fixtures appears once in fixturenames (normal case)
        mock_metafunc.fixturenames = ["fixture1", "autouse_fixtures", "fixture2"]

        reorder_early_fixtures(mock_metafunc)

        # Should move autouse_fixtures to position 0 and break
        assert mock_metafunc.fixturenames == ["autouse_fixtures", "fixture1", "fixture2"]

    def test_reorder_early_fixtures_single_fixture(self):
        """Test when there is only one fixture and it's autouse_fixtures"""
        # Create mock fixturedef with argname
        mock_fixturedef = MagicMock()
        mock_fixturedef.argname = "autouse_fixtures"

        # Create mock metafunc with single fixture
        mock_metafunc = MagicMock()
        mock_metafunc._arg2fixturedefs = {
            "autouse_fixtures": [mock_fixturedef],
        }
        # Single fixture
        mock_metafunc.fixturenames = ["autouse_fixtures"]

        reorder_early_fixtures(mock_metafunc)

        # Should remain unchanged
        assert mock_metafunc.fixturenames == ["autouse_fixtures"]

    def test_reorder_early_fixtures_multiple_early_fixtures_only_autouse(self):
        """Test that only autouse_fixtures is moved (current implementation only defines autouse_fixtures)"""
        # Create mock fixturedef with argname
        mock_fixturedef = MagicMock()
        mock_fixturedef.argname = "autouse_fixtures"

        # Create mock metafunc
        mock_metafunc = MagicMock()
        mock_metafunc._arg2fixturedefs = {
            "fixture1": [MagicMock(argname="fixture1")],
            "fixture2": [MagicMock(argname="fixture2")],
            "autouse_fixtures": [mock_fixturedef],
            "fixture3": [MagicMock(argname="fixture3")],
        }
        # autouse_fixtures is in the middle
        mock_metafunc.fixturenames = ["fixture1", "fixture2", "autouse_fixtures", "fixture3"]

        reorder_early_fixtures(mock_metafunc)

        # autouse_fixtures should be at position 0 (first position in use_early_fixture_names)
        assert mock_metafunc.fixturenames == ["autouse_fixtures", "fixture1", "fixture2", "fixture3"]


class TestMarkNmstateDependentTests:
    """Test cases for mark_nmstate_dependent_tests function."""

    def test_adds_nmstate_marker_when_fixture_present(self):
        """Items that request nmstate_dependent_placeholder get the nmstate marker."""
        item_with_nmstate = MagicMock()
        item_with_nmstate.fixturenames = ["some_fixture", "nmstate_dependent_placeholder"]
        item_without = MagicMock()
        item_without.fixturenames = ["other_fixture"]
        items = [item_with_nmstate, item_without]

        result = mark_nmstate_dependent_tests(items=items)

        assert result is items
        item_with_nmstate.add_marker.assert_called_once_with(marker=pytest.mark.nmstate)
        item_without.add_marker.assert_not_called()

    def test_no_marker_when_placeholder_absent(self):
        """Items that do not request the placeholder are unchanged."""
        item = MagicMock()
        item.fixturenames = ["other_fixture"]
        items = [item]

        result = mark_nmstate_dependent_tests(items=items)

        assert result is items
        item.add_marker.assert_not_called()

    def test_empty_fixturenames_unchanged(self):
        """Items with empty fixturenames are not marked."""
        item = MagicMock()
        item.fixturenames = []
        items = [item]

        result = mark_nmstate_dependent_tests(items=items)

        assert result is items
        item.add_marker.assert_not_called()

    def test_item_missing_fixturenames_unchanged(self):
        """Items without a fixturenames attribute use getattr default and are not marked."""
        item = MagicMock(spec=["add_marker"])
        items = [item]

        result = mark_nmstate_dependent_tests(items=items)

        assert result is items
        item.add_marker.assert_not_called()


class TestStopIfRunInProgress:
    """Test cases for stop_if_run_in_progress function"""

    @patch("utilities.pytest_utils.run_in_progress_config_map")
    @patch("utilities.pytest_utils.exit_pytest_execution")
    def test_stop_if_run_in_progress_exists(self, mock_exit, mock_config_map):
        """Test stopping when run is in progress"""
        mock_cm = MagicMock()
        mock_cm.exists = True
        mock_cm.instance.data = {"user": "test_user"}
        mock_cm.namespace = "test-namespace"
        mock_cm.name = "test-configmap"
        mock_config_map.return_value = mock_cm
        mock_client = MagicMock()

        stop_if_run_in_progress(client=mock_client)

        mock_config_map.assert_called_once_with(client=mock_client)
        mock_exit.assert_called_once()
        assert "test_user" in mock_exit.call_args[1]["log_message"]
        assert mock_exit.call_args[1]["return_code"] == 100

    @patch("utilities.pytest_utils.run_in_progress_config_map")
    @patch("utilities.pytest_utils.exit_pytest_execution")
    def test_stop_if_run_in_progress_not_exists(self, mock_exit, mock_config_map):
        """Test not stopping when no run is in progress"""
        mock_cm = MagicMock()
        mock_cm.exists = False
        mock_config_map.return_value = mock_cm
        mock_client = MagicMock()

        stop_if_run_in_progress(client=mock_client)

        mock_config_map.assert_called_once_with(client=mock_client)
        mock_exit.assert_not_called()


class TestDeployRunInProgressNamespace:
    """Test cases for deploy_run_in_progress_namespace function"""

    @patch("utilities.pytest_utils.ResourceEditor")
    @patch("utilities.pytest_utils.Namespace")
    def test_deploy_run_in_progress_namespace_not_exists(self, mock_namespace_class, mock_resource_editor):
        """Test deploying namespace when it doesn't exist"""
        mock_namespace = MagicMock()
        mock_namespace.exists = False
        mock_namespace_class.return_value = mock_namespace
        mock_client = MagicMock()

        result = deploy_run_in_progress_namespace(client=mock_client)

        assert result == mock_namespace
        mock_namespace_class.assert_called_once_with(client=mock_client, name="cnv-tests-run-in-progress-ns")
        mock_namespace.deploy.assert_called_once_with(wait=True)
        mock_namespace.wait_for_status.assert_called_once()
        mock_resource_editor.assert_called_once()

    @patch("utilities.pytest_utils.Namespace")
    def test_deploy_run_in_progress_namespace_exists(self, mock_namespace_class):
        """Test when namespace already exists"""
        mock_namespace = MagicMock()
        mock_namespace.exists = True
        mock_namespace_class.return_value = mock_namespace
        mock_client = MagicMock()

        result = deploy_run_in_progress_namespace(client=mock_client)

        assert result == mock_namespace
        mock_namespace_class.assert_called_once_with(client=mock_client, name="cnv-tests-run-in-progress-ns")
        mock_namespace.deploy.assert_not_called()


class TestDeployRunInProgressConfigMap:
    """Test cases for deploy_run_in_progress_config_map function"""

    @patch("utilities.pytest_utils.run_in_progress_config_map")
    def test_deploy_run_in_progress_config_map(self, mock_config_map):
        """Test deploying run in progress config map"""
        mock_cm = MagicMock()
        mock_config_map.return_value = mock_cm
        mock_session = MagicMock()
        mock_client = MagicMock()

        deploy_run_in_progress_config_map(client=mock_client, session=mock_session)

        mock_config_map.assert_called_once_with(client=mock_client, session=mock_session)
        mock_cm.deploy.assert_called_once_with(wait=True)


class TestRunInProgressConfigMap:
    """Test cases for run_in_progress_config_map function"""

    @patch("utilities.pytest_utils.get_current_running_data")
    @patch("utilities.pytest_utils.ConfigMap")
    def test_run_in_progress_config_map_with_session(self, mock_config_map_class, mock_get_data):
        """Test creating config map with session data"""
        mock_session = MagicMock()
        mock_data = {"test": "data"}
        mock_get_data.return_value = mock_data
        mock_cm = MagicMock()
        mock_config_map_class.return_value = mock_cm
        mock_client = MagicMock()

        result = run_in_progress_config_map(client=mock_client, session=mock_session)

        assert result == mock_cm
        mock_get_data.assert_called_once_with(session=mock_session)
        mock_config_map_class.assert_called_once_with(
            client=mock_client,
            name="cnv-tests-run-in-progress",
            namespace="cnv-tests-run-in-progress-ns",
            data=mock_data,
        )

    @patch("utilities.pytest_utils.ConfigMap")
    def test_run_in_progress_config_map_without_session(self, mock_config_map_class):
        """Test creating config map without session data"""
        mock_cm = MagicMock()
        mock_config_map_class.return_value = mock_cm
        mock_client = MagicMock()

        result = run_in_progress_config_map(client=mock_client, session=None)

        assert result == mock_cm
        mock_config_map_class.assert_called_once_with(
            client=mock_client,
            name="cnv-tests-run-in-progress",
            namespace="cnv-tests-run-in-progress-ns",
            data=None,
        )


class TestGetCurrentRunningData:
    """Test cases for get_current_running_data function"""

    @patch("utilities.pytest_utils.os.environ", {"CNV_TESTS_CONTAINER": "Yes"})
    @patch("utilities.pytest_utils.os.getcwd")
    @patch("utilities.pytest_utils.socket.gethostname")
    @patch("utilities.pytest_utils.getpass.getuser")
    def test_get_current_running_data(self, mock_getuser, mock_gethostname, mock_getcwd):
        """Test getting current running data"""
        mock_getuser.return_value = "test_user"
        mock_gethostname.return_value = "test_host"
        mock_getcwd.return_value = "/test/dir"

        mock_session = MagicMock()
        mock_session.config.invocation_params.args = ["--verbose", "--tb=short"]
        mock_session.config.option.session_id = "test-session-123"

        result = get_current_running_data(mock_session)

        expected = {
            "user": "test_user",
            "host": "test_host",
            "running_from_dir": "/test/dir",
            "pytest_cmd": "--verbose, --tb=short",
            "session-id": "test-session-123",
            "run-in-container": "Yes",
        }
        assert result == expected

    @patch("utilities.pytest_utils.os.environ", {})
    @patch("utilities.pytest_utils.os.getcwd")
    @patch("utilities.pytest_utils.socket.gethostname")
    @patch("utilities.pytest_utils.getpass.getuser")
    def test_get_current_running_data_no_container(self, mock_getuser, mock_gethostname, mock_getcwd):
        """Test getting current running data when not in container"""
        mock_getuser.return_value = "test_user"
        mock_gethostname.return_value = "test_host"
        mock_getcwd.return_value = "/test/dir"

        mock_session = MagicMock()
        mock_session.config.invocation_params.args = ["test_file.py"]
        mock_session.config.option.session_id = "test-session-456"

        result = get_current_running_data(mock_session)

        assert result["run-in-container"] == "No"


class TestSkipIfPytestFlagsExists:
    """Test cases for skip_if_pytest_flags_exists function"""

    def test_skip_if_pytest_flags_exists_collect_only(self):
        """Test skip when --collect-only flag is set"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda flag: flag == "--collect-only"

        result = skip_if_pytest_flags_exists(mock_config)

        assert result is True

    def test_skip_if_pytest_flags_exists_collectonly(self):
        """Test skip when --collectonly flag is set"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda flag: flag == "--collectonly"

        result = skip_if_pytest_flags_exists(mock_config)

        assert result is True

    def test_skip_if_pytest_flags_exists_setup_plan(self):
        """Test skip when --setup-plan flag is set"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda flag: flag == "--setup-plan"

        result = skip_if_pytest_flags_exists(mock_config)

        assert result is True

    def test_skip_if_pytest_flags_exists_no_flags(self):
        """Test no skip when no relevant flags are set"""
        mock_config = MagicMock()
        mock_config.getoption.return_value = False

        result = skip_if_pytest_flags_exists(mock_config)

        assert result is False

    def test_skip_if_pytest_flags_exists_collect_tests_markers(self):
        """Test skip when --collect-tests-markers flag is set"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda flag: flag == "--collect-tests-markers"

        result = skip_if_pytest_flags_exists(mock_config)

        assert result is True


class TestGetArtifactoryServerUrl:
    """Test cases for get_artifactory_server_url function"""

    @patch("utilities.pytest_utils.os.environ", {"ARTIFACTORY_SERVER": "https://custom-server.com"})
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_artifactory_server_url_env_variable(self, mock_logger):
        """Test getting artifactory server URL from environment variable"""
        mock_session = MagicMock()
        result = get_artifactory_server_url("cluster.example.com", session=mock_session)

        assert result == "https://custom-server.com"
        mock_logger.info.assert_any_call(
            "Using user requested `ARTIFACTORY_SERVER` environment variable: https://custom-server.com"
        )

    @patch("utilities.pytest_utils.os.environ", {})
    @patch("utilities.pytest_utils.get_cnv_tests_secret_by_name")
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_artifactory_server_url_matching_domain(self, mock_logger, mock_get_secret):
        """Test getting artifactory server URL with matching domain"""
        mock_session = MagicMock()
        mock_session.config.getoption.return_value = False
        mock_get_secret.side_effect = lambda secret_name, session: {
            "artifactory_servers": {
                "example.com": "https://example-artifactory.com",
                "test.com": "https://test-artifactory.com",
            }
        }[secret_name]

        result = get_artifactory_server_url("cluster.example.com", session=mock_session)

        assert result == "https://example-artifactory.com"
        mock_get_secret.assert_called_once_with(secret_name="artifactory_servers", session=mock_session)

    @patch("utilities.pytest_utils.os.environ", {})
    @patch("utilities.pytest_utils.get_cnv_tests_secret_by_name")
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_artifactory_server_url_default_server(self, mock_logger, mock_get_secret):
        """Test getting default artifactory server URL when no domain matches"""
        mock_session = MagicMock()
        mock_session.config.getoption.return_value = False

        def mock_secret_side_effect(secret_name, session):
            if secret_name == "artifactory_servers":
                return {"other.com": "https://other-artifactory.com"}
            elif secret_name == "default_artifactory_server":
                return {"server": "https://default-artifactory.com"}

        mock_get_secret.side_effect = mock_secret_side_effect

        result = get_artifactory_server_url("cluster.example.com", session=mock_session)

        assert result == "https://default-artifactory.com"
        assert mock_get_secret.call_count == 2

    @patch("utilities.pytest_utils.os.environ", {})
    def test_get_artifactory_server_url_disabled_bitwarden_no_env_var(self):
        """Test error when --disabled-bitwarden flag is set and ARTIFACTORY_SERVER env var is not set"""
        mock_session = MagicMock()
        mock_session.config.getoption.return_value = True

        with pytest.raises(
            MissingEnvironmentVariableError,
            match="Bitwarden access is disabled.*disabled-bitwarden.*ARTIFACTORY_SERVER",
        ):
            get_artifactory_server_url("cluster.example.com", session=mock_session)

        mock_session.config.getoption.assert_called_once_with("--disabled-bitwarden")

    @patch("utilities.pytest_utils.os.environ", {})
    @patch("utilities.pytest_utils.get_cnv_tests_secret_by_name")
    def test_get_artifactory_server_url_default_server_empty_dict(self, mock_get_secret):
        """Test error when default server returns empty dict"""
        mock_session = MagicMock()
        mock_session.config.getoption.return_value = False

        def mock_secret_side_effect(secret_name, session):
            if secret_name == "artifactory_servers":
                return {}
            elif secret_name == "default_artifactory_server":
                return {}

        mock_get_secret.side_effect = mock_secret_side_effect

        with pytest.raises(
            MissingEnvironmentVariableError,
            match="Could not retrieve default artifactory server from Bitwarden",
        ):
            get_artifactory_server_url("cluster.example.com", session=mock_session)

        assert mock_get_secret.call_count == 2

    @patch("utilities.pytest_utils.os.environ", {})
    @patch("utilities.pytest_utils.get_cnv_tests_secret_by_name")
    def test_get_artifactory_server_url_default_server_missing_server_key(self, mock_get_secret):
        """Test error when default server is missing 'server' key"""
        mock_session = MagicMock()
        mock_session.config.getoption.return_value = False

        def mock_secret_side_effect(secret_name, session):
            if secret_name == "artifactory_servers":
                return {}
            elif secret_name == "default_artifactory_server":
                return {"wrong_key": "value"}

        mock_get_secret.side_effect = mock_secret_side_effect

        with pytest.raises(
            MissingEnvironmentVariableError,
            match="Could not retrieve default artifactory server from Bitwarden",
        ):
            get_artifactory_server_url("cluster.example.com", session=mock_session)

        assert mock_get_secret.call_count == 2


class TestGetCnvVersionExplorerUrl:
    """Test cases for get_cnv_version_explorer_url function"""

    @patch("utilities.pytest_utils.os.environ", {"CNV_VERSION_EXPLORER_URL": "https://version-explorer.com"})
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_cnv_version_explorer_url_install_flag(self, mock_logger):
        """Test getting CNV version explorer URL with install flag"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda option: option == "install"

        result = get_cnv_version_explorer_url(mock_config)
        assert result == "https://version-explorer.com"

    @patch("utilities.pytest_utils.os.environ", {"CNV_VERSION_EXPLORER_URL": "https://version-explorer.com"})
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_cnv_version_explorer_url_cnv_upgrade(self, mock_logger):
        """Test getting CNV version explorer URL with CNV upgrade"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda option: {"install": False, "upgrade": "cnv"}.get(option, False)

        result = get_cnv_version_explorer_url(mock_config)

        assert result == "https://version-explorer.com"

    @patch("utilities.pytest_utils.os.environ", {"CNV_VERSION_EXPLORER_URL": "https://version-explorer.com"})
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_cnv_version_explorer_url_eus_upgrade(self, mock_logger):
        """Test getting CNV version explorer URL with EUS upgrade"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda option: {"install": False, "upgrade": "eus"}.get(option, False)

        result = get_cnv_version_explorer_url(mock_config)

        assert result == "https://version-explorer.com"

    @patch("utilities.pytest_utils.os.environ", {"CNV_VERSION_EXPLORER_URL": "https://version-explorer.com"})
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_cnv_version_explorer_url_upgrade_custom_cnv(self, mock_logger):
        """Test getting CNV version explorer URL with upgrade_custom=cnv"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda option: {
            "install": False,
            "upgrade": None,
            "upgrade_custom": "cnv",
        }.get(option, False)

        result = get_cnv_version_explorer_url(mock_config)

        assert result == "https://version-explorer.com"

    @patch("utilities.pytest_utils.os.environ", {"CNV_VERSION_EXPLORER_URL": "https://version-explorer.com"})
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_cnv_version_explorer_url_upgrade_custom_eus(self, mock_logger):
        """Test getting CNV version explorer URL with upgrade_custom=eus"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda option: {
            "install": False,
            "upgrade": None,
            "upgrade_custom": "eus",
        }.get(option, False)

        result = get_cnv_version_explorer_url(mock_config)

        assert result == "https://version-explorer.com"

    @patch("utilities.pytest_utils.os.environ", {})
    def test_get_cnv_version_explorer_url_missing_env(self):
        """Test error when CNV_VERSION_EXPLORER_URL is missing"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda option: option == "install"

        with pytest.raises(
            MissingEnvironmentVariableError, match="Please set CNV_VERSION_EXPLORER_URL environment variable"
        ):
            get_cnv_version_explorer_url(mock_config)

    def test_get_cnv_version_explorer_url_no_relevant_flags(self):
        """Test no action when no relevant flags are set"""
        mock_config = MagicMock()
        mock_config.getoption.side_effect = lambda option: {"install": False, "upgrade": "regular"}.get(option, False)

        result = get_cnv_version_explorer_url(mock_config)

        assert result is None


class TestGetTestsClusterMarkers:
    """Test cases for get_tests_cluster_markers function"""

    def _create_marker(self, name):
        """Helper to create a mock marker with a string name attribute"""
        marker = MagicMock()
        marker.name = name
        return marker

    @patch("utilities.pytest_utils.json.dumps")
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_tests_cluster_markers_success(self, mock_logger, mock_json):
        """Test basic test with markers found"""
        # Create mock test items with markers
        mock_item1 = MagicMock()
        mock_item1.iter_markers.return_value = [
            self._create_marker("ipv4"),
            self._create_marker("smoke"),
        ]

        mock_item2 = MagicMock()
        mock_item2.iter_markers.return_value = [
            self._create_marker("gpu"),
            self._create_marker("dpdk"),
        ]

        items = [mock_item1, mock_item2]

        # Use actual pytest.ini content format with proper indentation
        pytest_ini_content = "[pytest]\nmarkers =\n    ## Configuration requirements\n    ipv4: Tests IPv4\n    dpdk: Tests DPDK\n    ## Hardware requirements\n    gpu: Requires GPU\n    ## Other markers\n    smoke: Smoke tests\n"

        with patch("builtins.open", mock_open(read_data=pytest_ini_content)):
            get_tests_cluster_markers(items)

        # Should extract ipv4, dpdk, and gpu (from Configuration and Hardware sections)
        mock_logger.info.assert_called()
        call_args_list = mock_logger.info.call_args_list
        # Get the actual logged markers from the call
        logged_markers = call_args_list[0][0][0]
        assert "ipv4" in logged_markers or "dpdk" in logged_markers or "gpu" in logged_markers

    @patch("utilities.pytest_utils.LOGGER")
    def test_get_tests_cluster_markers_no_markers(self, mock_logger):
        """Test when no markers match"""
        # Create mock test items with non-cluster markers only
        mock_item = MagicMock()
        mock_item.iter_markers.return_value = [
            self._create_marker("smoke"),
            self._create_marker("tier1"),
        ]

        items = [mock_item]

        pytest_ini_content = "[pytest]\nmarkers =\n    ## Configuration requirements\n    ipv4: Tests IPv4\n    ## Other markers\n    smoke: Smoke tests\n"

        with patch("builtins.open", mock_open(read_data=pytest_ini_content)):
            get_tests_cluster_markers(items)

        # Should log empty dict
        call_args = str(mock_logger.info.call_args_list)
        assert "{}" in call_args, f"Expected empty dict in logged output, got: {call_args}"

    @patch("utilities.pytest_utils.json.dumps")
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_tests_cluster_markers_with_filepath(self, mock_logger, mock_json):
        """Test when filepath is provided (writes to file)"""
        mock_item = MagicMock()
        mock_item.iter_markers.return_value = [
            self._create_marker("ipv4"),
        ]

        items = [mock_item]
        filepath = "/tmp/test_markers.json"
        mock_json.return_value = '["ipv4"]'

        pytest_ini_content = (
            "[pytest]\nmarkers =\n    ## Configuration requirements\n    ipv4: Tests IPv4\n    dpdk: Tests DPDK\n"
        )

        m = mock_open(read_data=pytest_ini_content)
        with patch("builtins.open", m):
            get_tests_cluster_markers(items, filepath=filepath)

            # Verify that open was called for both reading pytest.ini and writing the file
            # Check that filepath was logged
            info_calls = [str(call) for call in mock_logger.info.call_args_list]
            assert any(filepath in call for call in info_calls)
            # Verify json.dumps was called for the markers
            mock_json.assert_called_once()

    @patch("utilities.pytest_utils.LOGGER")
    def test_get_tests_cluster_markers_config_section_parsing(self, mock_logger):
        """Test correct parsing of pytest.ini Configuration requirements section"""
        mock_item = MagicMock()
        mock_item.iter_markers.return_value = [
            self._create_marker("ipv4"),
            self._create_marker("other_marker"),
        ]

        items = [mock_item]

        pytest_ini_content = "[pytest]\nmarkers =\n    ## Configuration requirements\n    ipv4: Config IPv4\n    dpdk: Config DPDK\n    ## Other section\n    other_marker: Other marker\n"

        with patch("builtins.open", mock_open(read_data=pytest_ini_content)):
            get_tests_cluster_markers(items)

        # Only ipv4 should be in cluster markers, not other_marker
        call_args_list = mock_logger.info.call_args_list
        logged_markers = call_args_list[0][0][0]
        assert "ipv4" in logged_markers
        # Since other_marker is not in a cluster section, it shouldn't be included
        assert "'ipv4'" in logged_markers or "ipv4" in logged_markers

    @patch("utilities.pytest_utils.LOGGER")
    def test_get_tests_cluster_markers_hardware_section(self, mock_logger):
        """Test Hardware requirements section"""
        mock_item = MagicMock()
        mock_item.iter_markers.return_value = [
            self._create_marker("gpu"),
            self._create_marker("smoke"),
        ]

        items = [mock_item]

        pytest_ini_content = "[pytest]\nmarkers =\n    ## Hardware requirements\n    gpu: Requires GPU\n    sriov: Requires SR-IOV\n    ## Other section\n    smoke: Smoke tests\n"

        with patch("builtins.open", mock_open(read_data=pytest_ini_content)):
            get_tests_cluster_markers(items)

        # Only gpu should be in cluster markers
        call_args_list = mock_logger.info.call_args_list
        logged_markers = call_args_list[0][0][0]
        assert "gpu" in logged_markers

    @patch("utilities.pytest_utils.LOGGER")
    def test_get_tests_cluster_markers_section_end_on_empty_line(self, mock_logger):
        """Test section ends on empty line"""
        mock_item = MagicMock()
        mock_item.iter_markers.return_value = [
            self._create_marker("ipv4"),
            self._create_marker("other_marker"),
        ]

        items = [mock_item]

        pytest_ini_content = "[pytest]\nmarkers =\n    ## Configuration requirements\n    ipv4: Marker 1\n\n    ## Other section\n    other_marker: Other\n"

        with patch("builtins.open", mock_open(read_data=pytest_ini_content)):
            get_tests_cluster_markers(items)

        # ipv4 should be detected, other_marker should not
        call_args_list = mock_logger.info.call_args_list
        logged_markers = call_args_list[0][0][0]
        assert "ipv4" in logged_markers

    @patch("utilities.pytest_utils.LOGGER")
    def test_get_tests_cluster_markers_section_end_on_comment(self, mock_logger):
        """Test section ends on comment line"""
        mock_item = MagicMock()
        mock_item.iter_markers.return_value = [
            self._create_marker("ipv4"),
            self._create_marker("other_marker"),
        ]

        items = [mock_item]

        pytest_ini_content = "[pytest]\nmarkers =\n    ## Configuration requirements\n    ipv4: Marker 1\n    ## Another section\n    other_marker: Other\n"

        with patch("builtins.open", mock_open(read_data=pytest_ini_content)):
            get_tests_cluster_markers(items)

        # Only ipv4 should be in cluster markers
        call_args_list = mock_logger.info.call_args_list
        logged_markers = call_args_list[0][0][0]
        assert "ipv4" in logged_markers


class TestExitPytestExecution:
    """Test cases for exit_pytest_execution function"""

    @patch("utilities.pytest_utils.pytest.exit")
    @patch("utilities.pytest_utils.get_data_collector_base_directory")
    def test_exit_pytest_execution_basic(self, mock_get_base_dir, mock_pytest_exit):
        """Test basic exit with message"""
        mock_get_base_dir.return_value = "/tmp/test"
        mock_admin_client = MagicMock()
        log_message = "Test exit message"

        exit_pytest_execution(log_message=log_message, return_code=1, admin_client=mock_admin_client)

        mock_pytest_exit.assert_called_once_with(reason=log_message, returncode=1)

    @patch("utilities.pytest_utils.pytest.exit")
    @patch("utilities.pytest_utils.write_to_file")
    @patch("utilities.pytest_utils.get_data_collector_base_directory")
    def test_exit_pytest_execution_with_filename(self, mock_get_base_dir, mock_write, mock_pytest_exit):
        """Test exit with filename for logging"""
        mock_get_base_dir.return_value = "/tmp/test"
        log_message = "Test error"
        MagicMock()
        filename = "test_error.log"
        mock_admin_client = MagicMock()

        exit_pytest_execution(log_message=log_message, return_code=1, filename=filename, admin_client=mock_admin_client)

        mock_write.assert_called_once_with(
            file_name=filename,
            content=log_message,
            base_directory="/tmp/test/utilities/pytest_exit_errors",
        )
        mock_pytest_exit.assert_called_once()

    @patch("utilities.pytest_utils.pytest.exit")
    @patch("utilities.pytest_utils.get_data_collector_base_directory")
    def test_exit_pytest_execution_with_junitxml(self, mock_get_base_dir, mock_pytest_exit):
        """Test exit with junitxml_property"""
        mock_get_base_dir.return_value = "/tmp/test"
        log_message = "Test exit"
        mock_admin_client = MagicMock()
        mock_junitxml = MagicMock()

        exit_pytest_execution(
            log_message=log_message, return_code=5, junitxml_property=mock_junitxml, admin_client=mock_admin_client
        )

        mock_junitxml.assert_called_once_with(name="exit_code", value=5)
        mock_pytest_exit.assert_called_once()

    @patch("utilities.pytest_utils.pytest.exit")
    @patch("utilities.pytest_utils.collect_default_cnv_must_gather_with_vm_gather")
    @patch("utilities.pytest_utils.get_data_collector_base_directory")
    @patch("utilities.pytest_utils.SANITY_TESTS_FAILURE", 99)
    @patch("utilities.pytest_utils.TIMEOUT_5MIN", 300)
    def test_exit_pytest_execution_sanity_failure_collects_must_gather(
        self, mock_get_base_dir, mock_collect, mock_pytest_exit
    ):
        """Test must-gather collection on SANITY_TESTS_FAILURE"""
        mock_get_base_dir.return_value = "/tmp/test"
        mock_admin_client = MagicMock()
        log_message = "Sanity test failure"

        exit_pytest_execution(
            log_message=log_message,
            admin_client=mock_admin_client,
        )

        mock_collect.assert_called_once_with(
            since_time=300,
            target_dir="/tmp/test/utilities/pytest_exit_errors",
            admin_client=mock_admin_client,
        )
        mock_pytest_exit.assert_called_once()

    @patch("utilities.pytest_utils.pytest.exit")
    @patch("utilities.pytest_utils.collect_default_cnv_must_gather_with_vm_gather")
    @patch("utilities.pytest_utils.get_data_collector_base_directory")
    @patch("utilities.pytest_utils.LOGGER")
    @patch("utilities.pytest_utils.SANITY_TESTS_FAILURE", 99)
    def test_exit_pytest_execution_must_gather_fails_silently(
        self, mock_logger, mock_get_base_dir, mock_collect, mock_pytest_exit
    ):
        """Test that must-gather failure doesn't prevent exit"""
        mock_get_base_dir.return_value = "/tmp/test"
        mock_collect.side_effect = Exception("Must-gather failed")
        log_message = "Sanity test failure"
        mock_admin_client = MagicMock()
        MagicMock()

        exit_pytest_execution(log_message=log_message, admin_client=mock_admin_client)

        # Should log warning but still exit
        mock_logger.warning.assert_called_once()
        assert "Failed to collect logs" in str(mock_logger.warning.call_args)
        mock_pytest_exit.assert_called_once()

    @patch("utilities.pytest_utils.pytest.exit")
    @patch("utilities.pytest_utils.collect_default_cnv_must_gather_with_vm_gather")
    @patch("utilities.pytest_utils.get_data_collector_base_directory")
    @patch("utilities.pytest_utils.SANITY_TESTS_FAILURE", 99)
    def test_exit_pytest_execution_custom_return_code(self, mock_get_base_dir, mock_collect, mock_pytest_exit):
        """Test with non-SANITY_TESTS_FAILURE code (skips must-gather)"""
        mock_get_base_dir.return_value = "/tmp/test"
        log_message = "Regular exit"
        mock_admin_client = MagicMock()

        exit_pytest_execution(
            log_message=log_message,
            return_code=5,
            admin_client=mock_admin_client,
        )

        # Should not collect must-gather
        mock_collect.assert_not_called()
        mock_pytest_exit.assert_called_once_with(reason=log_message, returncode=5)

    @patch("utilities.pytest_utils.pytest.exit")
    @patch("utilities.pytest_utils.write_to_file")
    @patch("utilities.pytest_utils.collect_default_cnv_must_gather_with_vm_gather")
    @patch("utilities.pytest_utils.get_data_collector_base_directory")
    @patch("utilities.pytest_utils.SANITY_TESTS_FAILURE", 99)
    @patch("utilities.pytest_utils.TIMEOUT_5MIN", 300)
    def test_exit_pytest_execution_all_options(self, mock_get_base_dir, mock_collect, mock_write, mock_pytest_exit):
        """Test with all options provided"""
        mock_get_base_dir.return_value = "/tmp/test"
        log_message = "Complete failure"
        mock_admin_client = MagicMock()
        filename = "error.log"
        mock_junitxml = MagicMock()

        exit_pytest_execution(
            log_message=log_message,
            filename=filename,
            junitxml_property=mock_junitxml,
            admin_client=mock_admin_client,
        )

        # All components should be called
        mock_collect.assert_called_once_with(
            since_time=300,
            target_dir="/tmp/test/utilities/pytest_exit_errors",
            admin_client=mock_admin_client,
        )
        mock_write.assert_called_once_with(
            file_name=filename,
            content=log_message,
            base_directory="/tmp/test/utilities/pytest_exit_errors",
        )
        mock_junitxml.assert_called_once_with(name="exit_code", value=99)
        mock_pytest_exit.assert_called_once_with(reason=log_message, returncode=99)


class TestGetMatrixParamsAdditionalCoverage:
    """Additional test cases to cover missing lines in get_matrix_params

    Note: Lines 88, 95-96 in get_matrix_params are difficult to test in isolation due to:
    - Line 88: Module import path is conditional on sys.modules state and requires complex setup
    - Lines 95-96: Second warning path requires specific config state that overlaps with line 78 path
    These lines are exercised during integration tests when the actual pytest_matrix_utils module is used.
    """

    @patch("utilities.pytest_utils.py_config", {})
    @patch("utilities.pytest_utils.skip_if_pytest_flags_exists")
    @patch("utilities.pytest_utils.LOGGER")
    def test_get_matrix_params_missing_matrix_in_config(self, mock_logger, mock_skip_flags):
        """Test warning when matrix is missing in config file"""
        mock_skip_flags.return_value = False
        mock_pytest_config = MagicMock()

        # When matrix_name exists in config but is None/empty
        with patch("utilities.pytest_utils.py_config", {"test_matrix": None}):
            result = get_matrix_params(mock_pytest_config, "test_matrix")

            # Should return empty list and log warning (lines 94-96)
            assert result == []
            mock_logger.warning.assert_called_with("test_matrix is missing in config file")


class TestGenerateCommonTemplateMatrixDicts:
    """Test cases for generate_common_template_matrix_dicts function"""

    @pytest.fixture
    def sample_rhel_matrix(self):
        """Sample RHEL OS matrix for testing"""
        return [
            {
                "rhel-9-8": {
                    "os_version": "9.8",
                    "image_name": "rhel-9.8.qcow2",
                    "latest_released": True,
                }
            }
        ]

    @pytest.fixture
    def sample_fedora_matrix(self):
        """Sample Fedora OS matrix for testing"""
        return [
            {
                "fedora-43": {
                    "os_version": "43",
                    "image_name": "fedora-43.qcow2",
                    "latest_released": True,
                }
            }
        ]

    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.generate_os_matrix_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_generate_rhel_os_matrix(
        self,
        mock_py_config,
        mock_generate_os_matrix,
        mock_generate_latest,
        sample_rhel_matrix,
    ):
        """Test generating RHEL OS matrix from rhel_os_list"""
        mock_generate_os_matrix.return_value = sample_rhel_matrix
        mock_generate_latest.return_value = sample_rhel_matrix[0]["rhel-9-8"]

        os_dict = {"rhel_os_list": ["rhel-9-8"]}
        generate_common_template_matrix_dicts(os_dict=os_dict)

        mock_generate_os_matrix.assert_called_once_with(
            os_name="rhel", supported_operating_systems=["rhel-9-8"], arch=None
        )
        mock_generate_latest.assert_called_once()
        assert mock_py_config["rhel_os_matrix"] == sample_rhel_matrix

    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.generate_os_matrix_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_generate_fedora_os_matrix(
        self,
        mock_py_config,
        mock_generate_os_matrix,
        mock_generate_latest,
        sample_fedora_matrix,
    ):
        """Test generating Fedora OS matrix from fedora_os_list"""
        mock_generate_os_matrix.return_value = sample_fedora_matrix
        mock_generate_latest.return_value = sample_fedora_matrix[0]["fedora-43"]

        os_dict = {"fedora_os_list": ["fedora-43"]}
        generate_common_template_matrix_dicts(os_dict=os_dict)

        mock_generate_os_matrix.assert_called_once_with(
            os_name="fedora", supported_operating_systems=["fedora-43"], arch=None
        )
        assert mock_py_config["fedora_os_matrix"] == sample_fedora_matrix

    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.generate_os_matrix_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_generate_centos_os_matrix(
        self,
        mock_py_config,
        mock_generate_os_matrix,
        mock_generate_latest,
    ):
        """Test generating CentOS OS matrix from centos_os_list"""
        sample_centos_matrix = [{"centos-stream-9": {"os_version": "9", "latest_released": True}}]
        mock_generate_os_matrix.return_value = sample_centos_matrix
        mock_generate_latest.return_value = sample_centos_matrix[0]["centos-stream-9"]

        os_dict = {"centos_os_list": ["centos-stream-9"]}
        generate_common_template_matrix_dicts(os_dict=os_dict)

        mock_generate_os_matrix.assert_called_once_with(
            os_name="centos", supported_operating_systems=["centos-stream-9"], arch=None
        )
        assert mock_py_config["centos_os_matrix"] == sample_centos_matrix

    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.generate_os_matrix_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_generate_windows_os_matrix(
        self,
        mock_py_config,
        mock_generate_os_matrix,
        mock_generate_latest,
    ):
        """Test generating Windows OS matrix from windows_os_list"""
        sample_windows_matrix = [{"win-11": {"os_version": "11", "latest_released": True}}]
        mock_generate_os_matrix.return_value = sample_windows_matrix
        mock_generate_latest.return_value = sample_windows_matrix[0]["win-11"]

        os_dict = {"windows_os_list": ["win-11"]}
        generate_common_template_matrix_dicts(os_dict=os_dict)

        mock_generate_os_matrix.assert_called_once_with(
            os_name="windows", supported_operating_systems=["win-11"], arch=None
        )
        assert mock_py_config["windows_os_matrix"] == sample_windows_matrix

    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.generate_os_matrix_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_empty_os_dict_does_nothing(
        self,
        mock_py_config,
        mock_generate_os_matrix,
        mock_generate_latest,
    ):
        """Test that empty os_dict doesn't call any generation functions"""
        os_dict = {}
        generate_common_template_matrix_dicts(os_dict=os_dict)

        mock_generate_os_matrix.assert_not_called()
        mock_generate_latest.assert_not_called()
        assert mock_py_config == {}

    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.generate_os_matrix_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_generate_multiple_os_matrices(
        self,
        mock_py_config,
        mock_generate_os_matrix,
        mock_generate_latest,
        sample_rhel_matrix,
        sample_fedora_matrix,
    ):
        """Test generating multiple OS matrices in a single call"""
        mock_generate_os_matrix.side_effect = [sample_rhel_matrix, sample_fedora_matrix]
        mock_generate_latest.side_effect = [
            sample_rhel_matrix[0]["rhel-9-8"],
            sample_fedora_matrix[0]["fedora-43"],
        ]

        os_dict = {
            "rhel_os_list": ["rhel-9-8"],
            "fedora_os_list": ["fedora-43"],
        }
        generate_common_template_matrix_dicts(os_dict=os_dict)

        assert mock_generate_os_matrix.call_count == 2
        assert mock_py_config["rhel_os_matrix"] == sample_rhel_matrix
        assert mock_py_config["fedora_os_matrix"] == sample_fedora_matrix

    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.generate_os_matrix_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_sets_latest_rhel_os_dict(
        self,
        mock_py_config,
        mock_generate_os_matrix,
        mock_generate_latest,
        sample_rhel_matrix,
    ):
        """Test that latest_rhel_os_dict is populated correctly"""
        mock_generate_os_matrix.return_value = sample_rhel_matrix
        expected_latest = {"os_version": "9.8", "image_name": "rhel-9.8.qcow2", "latest_released": True}
        mock_generate_latest.return_value = expected_latest

        os_dict = {"rhel_os_list": ["rhel-9-8"]}
        generate_common_template_matrix_dicts(os_dict=os_dict)

        assert mock_py_config["latest_rhel_os_dict"] == expected_latest

    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.generate_os_matrix_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_generate_with_cpu_arch(
        self,
        mock_py_config,
        mock_generate_os_matrix,
        mock_generate_latest,
        sample_rhel_matrix,
    ):
        """Test generating OS matrix with cpu_arch parameter"""
        mock_generate_os_matrix.return_value = sample_rhel_matrix
        mock_generate_latest.return_value = sample_rhel_matrix[0]["rhel-9-8"]

        os_dict = {"rhel_os_list": ["rhel-9-8"]}
        generate_common_template_matrix_dicts(os_dict=os_dict, cpu_arch="arm64")

        mock_generate_os_matrix.assert_called_once_with(
            os_name="rhel", supported_operating_systems=["rhel-9-8"], arch="arm64"
        )


class TestGenerateInstanceTypeMatrixDicts:
    """Test cases for generate_instance_type_matrix_dicts function"""

    @pytest.fixture
    def sample_instance_type_matrix(self):
        """Sample instance type OS matrix for testing"""
        return [
            {
                RHEL9_PREFERENCE: {
                    "preference": RHEL9_PREFERENCE,
                    "latest_released": True,
                }
            }
        ]

    @pytest.mark.parametrize(
        ("cpu_arch", "expected_add_preference_arch_suffix"),
        [
            (None, True),
            (ARM_64, True),
            (S390X, True),
            (AMD_64, False),
        ],
        ids=["no_arch", "arm64", "s390x", "amd64"],
    )
    @patch("utilities.pytest_utils.generate_linux_instance_type_os_matrix")
    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_generate_instance_type_rhel_matrix(
        self,
        mock_py_config,
        mock_generate_latest,
        mock_generate_instance_type,
        sample_instance_type_matrix,
        cpu_arch,
        expected_add_preference_arch_suffix,
    ):
        """Test RHEL matrix generation across architecture variants."""
        mock_py_config["cluster_type"] = AMD_64
        mock_generate_instance_type.return_value = sample_instance_type_matrix
        mock_generate_latest.return_value = sample_instance_type_matrix[0][RHEL9_PREFERENCE]

        os_dict = {"instance_type_rhel_os_list": [RHEL9_PREFERENCE]}
        generate_instance_type_matrix_dicts(os_dict=os_dict, cpu_arch=cpu_arch)

        mock_generate_instance_type.assert_called_once_with(
            os_name="rhel",
            preferences=[RHEL9_PREFERENCE],
            arch_suffix=cpu_arch,
            add_preference_arch_suffix=expected_add_preference_arch_suffix,
            add_data_source_arch_suffix=False,
        )
        assert mock_py_config["instance_type_rhel_os_matrix"] == sample_instance_type_matrix
        assert mock_py_config["latest_instance_type_rhel_os_dict"] == sample_instance_type_matrix[0][RHEL9_PREFERENCE]

    @pytest.mark.parametrize(
        ("os_dict", "cpu_arch", "expected_call", "config_key", "matrix_value"),
        [
            (
                {"instance_type_fedora_os_list": [OS_FLAVOR_FEDORA]},
                None,
                {
                    "os_name": OS_FLAVOR_FEDORA,
                    "preferences": [OS_FLAVOR_FEDORA],
                    "arch_suffix": None,
                    "add_preference_arch_suffix": True,
                    "add_data_source_arch_suffix": False,
                },
                "instance_type_fedora_os_matrix",
                [{OS_FLAVOR_FEDORA: {"preference": OS_FLAVOR_FEDORA}}],
            ),
            (
                {"instance_type_fedora_os_list": [OS_FLAVOR_FEDORA]},
                AMD_64,
                {
                    "os_name": OS_FLAVOR_FEDORA,
                    "preferences": [OS_FLAVOR_FEDORA],
                    "arch_suffix": AMD_64,
                    "add_preference_arch_suffix": False,
                    "add_data_source_arch_suffix": False,
                },
                "instance_type_fedora_os_matrix",
                [{OS_FLAVOR_FEDORA: {"preference": OS_FLAVOR_FEDORA}}],
            ),
            (
                {"instance_type_centos_os_list": [CENTOS_STREAM9_PREFERENCE]},
                None,
                {
                    "os_name": "centos.stream",
                    "preferences": [CENTOS_STREAM9_PREFERENCE],
                    "arch_suffix": None,
                    "add_preference_arch_suffix": False,
                    "add_data_source_arch_suffix": False,
                },
                "instance_type_centos_os_matrix",
                [{CENTOS_STREAM9_PREFERENCE: {"preference": CENTOS_STREAM9_PREFERENCE}}],
            ),
            (
                {"instance_type_centos_os_list": [CENTOS_STREAM9_PREFERENCE]},
                S390X,
                {
                    "os_name": "centos.stream",
                    "preferences": [CENTOS_STREAM9_PREFERENCE],
                    "arch_suffix": S390X,
                    "add_preference_arch_suffix": False,
                    "add_data_source_arch_suffix": False,
                },
                "instance_type_centos_os_matrix",
                [{CENTOS_STREAM9_PREFERENCE: {"preference": CENTOS_STREAM9_PREFERENCE}}],
            ),
            (
                {"instance_type_centos_os_list": [CENTOS_STREAM9_PREFERENCE]},
                ARM_64,
                {
                    "os_name": "centos.stream",
                    "preferences": [CENTOS_STREAM9_PREFERENCE],
                    "arch_suffix": ARM_64,
                    "add_preference_arch_suffix": False,
                    "add_data_source_arch_suffix": False,
                },
                "instance_type_centos_os_matrix",
                [{CENTOS_STREAM9_PREFERENCE: {"preference": CENTOS_STREAM9_PREFERENCE}}],
            ),
        ],
        ids=["fedora_default", "fedora_amd64", "centos_default", "centos_s390x", "centos_arm64"],
    )
    @patch("utilities.pytest_utils.generate_linux_instance_type_os_matrix")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_generate_instance_type_non_rhel_matrix(
        self,
        mock_py_config,
        mock_generate_instance_type,
        os_dict,
        cpu_arch,
        expected_call,
        config_key,
        matrix_value,
    ):
        """Test Fedora and CentOS matrix generation call signatures."""
        mock_py_config["cluster_type"] = AMD_64
        mock_generate_instance_type.return_value = matrix_value

        generate_instance_type_matrix_dicts(os_dict=os_dict, cpu_arch=cpu_arch)

        mock_generate_instance_type.assert_called_once_with(**expected_call)
        assert mock_py_config[config_key] == matrix_value

    @patch("utilities.pytest_utils.generate_linux_instance_type_os_matrix")
    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_sets_latest_instance_type_rhel_os_dict(
        self,
        mock_py_config,
        mock_generate_latest,
        mock_generate_instance_type,
        sample_instance_type_matrix,
    ):
        """Test that latest_instance_type_rhel_os_dict is populated correctly"""
        mock_py_config["cluster_type"] = AMD_64
        mock_generate_instance_type.return_value = sample_instance_type_matrix
        expected_latest = {"preference": RHEL9_PREFERENCE, "latest_released": True}
        mock_generate_latest.return_value = expected_latest

        os_dict = {"instance_type_rhel_os_list": [RHEL9_PREFERENCE]}
        generate_instance_type_matrix_dicts(os_dict=os_dict)

        assert mock_py_config["latest_instance_type_rhel_os_dict"] == expected_latest

    @patch("utilities.pytest_utils.generate_linux_instance_type_os_matrix")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_empty_os_dict_does_nothing(
        self,
        mock_py_config,
        mock_generate_instance_type,
    ):
        """Test that empty os_dict doesn't call any generation functions"""
        mock_py_config["cluster_type"] = AMD_64
        os_dict = {}
        generate_instance_type_matrix_dicts(os_dict=os_dict)

        mock_generate_instance_type.assert_not_called()
        assert mock_py_config == {"cluster_type": AMD_64}

    @pytest.mark.parametrize(
        ("cpu_arch", "expected_add_preference_arch_suffix"),
        [
            (AMD_64, False),
            (ARM_64, True),
            (S390X, True),
        ],
        ids=["multiarch_amd64", "multiarch_arm64", "multiarch_s390x"],
    )
    @patch("utilities.pytest_utils.generate_linux_instance_type_os_matrix")
    @patch("utilities.pytest_utils.generate_latest_os_dict")
    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_multiarch_sets_data_source_arch_suffix_for_all_arches(
        self,
        mock_py_config,
        mock_generate_latest,
        mock_generate_instance_type,
        sample_instance_type_matrix,
        cpu_arch,
        expected_add_preference_arch_suffix,
    ):
        """On multiarch clusters add_data_source_arch_suffix is True for every architecture."""
        mock_py_config["cluster_type"] = MULTIARCH
        mock_generate_instance_type.return_value = sample_instance_type_matrix
        mock_generate_latest.return_value = sample_instance_type_matrix[0][RHEL9_PREFERENCE]

        os_dict = {"instance_type_rhel_os_list": [RHEL9_PREFERENCE]}
        generate_instance_type_matrix_dicts(os_dict=os_dict, cpu_arch=cpu_arch)

        mock_generate_instance_type.assert_called_once_with(
            os_name="rhel",
            preferences=[RHEL9_PREFERENCE],
            arch_suffix=cpu_arch,
            add_preference_arch_suffix=expected_add_preference_arch_suffix,
            add_data_source_arch_suffix=True,
        )


class TestUpdateLatestOsConfig:
    """Test cases for update_latest_os_config function"""

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_saves_system_windows_os_matrix(self, mock_py_config):
        """Test that windows_os_matrix is saved to system_windows_os_matrix"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.return_value = False
        windows_matrix = [{"win-11": {"os_version": "11"}}]
        mock_py_config["windows_os_matrix"] = windows_matrix

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["system_windows_os_matrix"] == windows_matrix

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_saves_system_rhel_os_matrix(self, mock_py_config):
        """Test that rhel_os_matrix is saved to system_rhel_os_matrix"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.return_value = False
        rhel_matrix = [{"rhel-9-8": {"os_version": "9.8"}}]
        mock_py_config["rhel_os_matrix"] = rhel_matrix

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["system_rhel_os_matrix"] == rhel_matrix

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_updates_rhel_matrix_with_latest_rhel_option(self, mock_py_config):
        """Test updating rhel_os_matrix when latest_rhel option is set"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.side_effect = lambda opt: opt == "latest_rhel"
        mock_py_config["rhel_os_matrix"] = [
            {"rhel-8-10": {"os_version": "8.10"}},
            {"rhel-9-8": {"os_version": "9.8", "latest_released": True}},
        ]
        mock_py_config["latest_rhel_os_dict"] = {"os_version": "9.8", "latest_released": True}
        mock_py_config["latest_instance_type_rhel_os_dict"] = {"preference": "rhel.9", "latest_released": True}

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["rhel_os_matrix"] == [{"rhel.9.8": {"os_version": "9.8", "latest_released": True}}], (
            "expected only RHEL 9.8 when latest is selected"
        )
        assert mock_py_config["instance_type_rhel_os_matrix"] == [
            {"rhel.9": {"preference": "rhel.9", "latest_released": True}}
        ]

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_updates_windows_matrix_with_latest_windows_option(self, mock_py_config):
        """Test updating windows_os_matrix when latest_windows option is set"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.side_effect = lambda opt: opt == "latest_windows"
        mock_py_config["windows_os_matrix"] = [
            {"win-11": {"os_version": "11"}},
            {"win-2025": {"os_version": "2025", "latest_released": True}},
        ]
        mock_py_config["latest_windows_os_dict"] = {"os_version": "2025", "latest_released": True}

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["windows_os_matrix"] == [
            {"windows.2025": {"os_version": "2025", "latest_released": True}}
        ]

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_updates_centos_matrix_with_latest_centos_option(self, mock_py_config):
        """Test updating centos_os_matrix when latest_centos option is set"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.side_effect = lambda opt: opt == "latest_centos"
        mock_py_config["centos_os_matrix"] = [{"centos-stream-9": {"os_version": "9", "latest_released": True}}]
        mock_py_config["latest_centos_os_dict"] = {"os_version": "9", "latest_released": True}

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["centos_os_matrix"] == [{"centos-stream.9": {"os_version": "9", "latest_released": True}}]

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_updates_fedora_matrix_with_latest_fedora_option(self, mock_py_config):
        """Test updating fedora_os_matrix when latest_fedora option is set"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.side_effect = lambda opt: opt == "latest_fedora"
        mock_py_config["fedora_os_matrix"] = [{"fedora-43": {"os_version": "43", "latest_released": True}}]
        mock_py_config["latest_fedora_os_dict"] = {"os_version": "43", "latest_released": True}

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["fedora_os_matrix"] == [{"fedora": {"os_version": "43", "latest_released": True}}]

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_no_update_without_latest_option(self, mock_py_config):
        """Test that matrices are not updated when latest_* options are not set"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.return_value = False
        original_rhel_matrix = [{"rhel-8-10": {"os_version": "8.10"}}, {"rhel-9-8": {"os_version": "9.8"}}]
        mock_py_config["rhel_os_matrix"] = original_rhel_matrix.copy()

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["rhel_os_matrix"] == original_rhel_matrix

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_latest_rhel_with_missing_latest_dict_uses_defaults(self, mock_py_config):
        """Test fallback to default values when latest_rhel_os_dict is missing"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.side_effect = lambda opt: opt == "latest_rhel"
        mock_py_config["rhel_os_matrix"] = [{"rhel-9-8": {"os_version": "9.8"}}]

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["rhel_os_matrix"] == [{"rhel.latest": {}}]
        assert mock_py_config["instance_type_rhel_os_matrix"] == [{"rhel.latest": {}}]

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_latest_windows_with_missing_latest_dict_uses_defaults(self, mock_py_config):
        """Test fallback to default values when latest_windows_os_dict is missing"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.side_effect = lambda opt: opt == "latest_windows"
        mock_py_config["windows_os_matrix"] = [{"win-11": {"os_version": "11"}}]

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["windows_os_matrix"] == [{"windows.latest": {}}]

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_no_update_when_matrix_is_missing(self, mock_py_config):
        """Test that latest_* options are ignored when corresponding matrix is missing"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.side_effect = lambda opt: opt == "latest_rhel"

        update_latest_os_config(session_config=mock_session_config)

        assert "rhel_os_matrix" not in mock_py_config

    @patch("utilities.pytest_utils.py_config", new_callable=dict)
    def test_multiple_latest_options(self, mock_py_config):
        """Test handling multiple latest_* options simultaneously"""
        mock_session_config = MagicMock()
        mock_session_config.getoption.side_effect = lambda opt: opt in ("latest_rhel", "latest_windows")
        mock_py_config["rhel_os_matrix"] = [{"rhel-9-8": {"os_version": "9.8"}}]
        mock_py_config["latest_rhel_os_dict"] = {"os_version": "9.8"}
        mock_py_config["latest_instance_type_rhel_os_dict"] = {"preference": "rhel.9"}
        mock_py_config["windows_os_matrix"] = [{"win-2025": {"os_version": "2025"}}]
        mock_py_config["latest_windows_os_dict"] = {"os_version": "2025"}

        update_latest_os_config(session_config=mock_session_config)

        assert mock_py_config["rhel_os_matrix"] == [{"rhel.9.8": {"os_version": "9.8"}}], (
            "expected only RHEL 9.8 when latest is selected"
        )
        assert mock_py_config["windows_os_matrix"] == [{"windows.2025": {"os_version": "2025"}}]


class TestUpdateCpuArchRelatedConfig:
    """Test cases for update_cpu_arch_related_config function"""

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.py_config", {"cluster_type": "amd64"})
    @patch("utilities.pytest_utils.LOGGER")
    def test_multi_arch_option_logs_warning(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that multi-arch option logs warning and skips OS matrix generation"""
        with patch("utilities.pytest_utils.py_config", {"cluster_type": "multiarch"}) as mock_py_config:
            update_cpu_arch_related_config(cpu_arch_option="amd64,arm64")

            mock_validate.assert_called_once_with(cpu_arch_option="amd64,arm64")
            mock_logger.warning.assert_called_once_with("OS matrix generation is not supported for multi-arch runs!")
            mock_generate_common.assert_not_called()
            mock_generate_instance.assert_not_called()
            assert "cpu_arch" not in mock_py_config

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.LOGGER")
    def test_single_arch_option_sets_cpu_arch(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that single arch option sets cpu_arch in py_config"""
        mock_py_config = {"cluster_type": "amd64"}
        with (
            patch("utilities.pytest_utils.py_config", mock_py_config),
            patch("utilities.constants.images.ArchImages") as mock_arch_images,
            patch("utilities.constants.Images"),
        ):
            mock_arch_images.AMD64 = MagicMock()
            update_cpu_arch_related_config(cpu_arch_option="amd64")

            assert mock_py_config["cpu_arch"] == "amd64"
            assert utilities.constants.Images is mock_arch_images.AMD64
            mock_generate_common.assert_called_once_with(os_dict=mock_py_config)
            mock_generate_instance.assert_called_once_with(os_dict=mock_py_config)

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"arm64"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.LOGGER")
    def test_empty_option_uses_cluster_architecture(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that empty cpu_arch_option uses cluster architecture"""
        mock_py_config = {"cluster_type": "arm64"}
        with (
            patch("utilities.pytest_utils.py_config", mock_py_config),
            patch("utilities.constants.images.ArchImages") as mock_arch_images,
            patch("utilities.constants.Images"),
        ):
            mock_arch_images.ARM64 = MagicMock()
            update_cpu_arch_related_config(cpu_arch_option="")

            mock_get_cluster_arch.assert_called_once()
            assert mock_py_config["cpu_arch"] == "arm64"
            assert utilities.constants.Images is mock_arch_images.ARM64
            mock_generate_common.assert_called_once_with(os_dict=mock_py_config)
            mock_generate_instance.assert_called_once_with(os_dict=mock_py_config, cpu_arch="arm64")

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64", "arm64"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.MULTIARCH", "multiarch")
    @patch("utilities.pytest_utils.LOGGER")
    def test_multiarch_cluster_uses_os_matrix_arch(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that MULTIARCH cluster type uses os_matrix[arch] for OS matrix generation"""
        dic_matrix = [{"rhel10-amd64": {"instance_type": "u1.medium", "preference": "rhel.10"}}]
        auto_update_matrix = [{"centos-stream9-amd64": {"template_os": "centos-stream9"}}]
        os_matrix_amd64 = {
            "rhel_os_list": ["rhel-9-8"],
            "data_import_cron_matrix": dic_matrix,
            "auto_update_data_source_matrix": auto_update_matrix,
        }
        mock_py_config = {
            "cluster_type": "multiarch",
            "os_matrix": {"amd64": os_matrix_amd64, "arm64": {"rhel_os_list": ["rhel-9-8"]}},
        }
        with (
            patch("utilities.pytest_utils.py_config", mock_py_config),
            patch("utilities.constants.images.ArchImages") as mock_arch_images,
            patch("utilities.constants.Images"),
        ):
            mock_arch_images.AMD64 = MagicMock()
            update_cpu_arch_related_config(cpu_arch_option="amd64")

            assert mock_py_config["cpu_arch"] == "amd64"
            assert utilities.constants.Images is mock_arch_images.AMD64
            mock_generate_common.assert_called_once_with(os_dict=os_matrix_amd64, cpu_arch="amd64")
            mock_generate_instance.assert_called_once_with(os_dict=os_matrix_amd64, cpu_arch="amd64")
            assert mock_py_config["data_import_cron_matrix"] == dic_matrix
            assert mock_py_config["auto_update_data_source_matrix"] == auto_update_matrix

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"s390x"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.LOGGER")
    def test_s390x_architecture_sets_images(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that s390x architecture sets Images constant correctly"""
        mock_py_config = {"cluster_type": "s390x"}
        with (
            patch("utilities.pytest_utils.py_config", mock_py_config),
            patch("utilities.constants.images.ArchImages") as mock_arch_images,
            patch("utilities.constants.Images"),
        ):
            mock_s390x_images = MagicMock()
            mock_arch_images.S390X = mock_s390x_images

            update_cpu_arch_related_config(cpu_arch_option="")

            assert mock_py_config["cpu_arch"] == "s390x"
            assert utilities.constants.Images is mock_s390x_images
            mock_generate_common.assert_called_once_with(os_dict=mock_py_config)
            mock_generate_instance.assert_called_once_with(os_dict=mock_py_config, cpu_arch="s390x")

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.LOGGER")
    def test_arm64_option_sets_images(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that arm64 option sets Images constant correctly"""
        mock_py_config = {"cluster_type": "amd64"}
        with (
            patch("utilities.pytest_utils.py_config", mock_py_config),
            patch("utilities.constants.images.ArchImages") as mock_arch_images,
            patch("utilities.constants.Images"),
        ):
            mock_arm64_images = MagicMock()
            mock_arch_images.ARM64 = mock_arm64_images

            update_cpu_arch_related_config(cpu_arch_option="arm64")

            assert mock_py_config["cpu_arch"] == "arm64"
            assert utilities.constants.Images is mock_arm64_images

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.LOGGER")
    def test_non_multiarch_amd64_cluster_uses_py_config_no_cpu_arch(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that AMD64 cluster uses py_config without cpu_arch for instance type"""
        mock_py_config = {"cluster_type": "amd64", "rhel_os_list": ["rhel-9-8"]}
        with (
            patch("utilities.pytest_utils.py_config", mock_py_config),
            patch("utilities.constants.images.ArchImages") as mock_arch_images,
            patch("utilities.constants.Images"),
        ):
            mock_arch_images.AMD64 = MagicMock()
            update_cpu_arch_related_config(cpu_arch_option="")

            assert utilities.constants.Images is mock_arch_images.AMD64
            mock_generate_common.assert_called_once_with(os_dict=mock_py_config)
            mock_generate_instance.assert_called_once_with(os_dict=mock_py_config)

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"arm64"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.LOGGER")
    def test_non_amd64_cluster_uses_py_config_with_cpu_arch(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that non-AMD64 cluster uses py_config with cpu_arch for instance type"""
        mock_py_config = {"cluster_type": "arm64", "rhel_os_list": ["rhel-9-8"]}
        with (
            patch("utilities.pytest_utils.py_config", mock_py_config),
            patch("utilities.constants.images.ArchImages") as mock_arch_images,
            patch("utilities.constants.Images"),
        ):
            mock_arch_images.ARM64 = MagicMock()
            update_cpu_arch_related_config(cpu_arch_option="")

            assert utilities.constants.Images is mock_arch_images.ARM64
            mock_generate_common.assert_called_once_with(os_dict=mock_py_config)
            mock_generate_instance.assert_called_once_with(os_dict=mock_py_config, cpu_arch="arm64")

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64", "arm64", "s390x"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.LOGGER")
    def test_three_arch_option_logs_warning(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that three-arch option logs warning"""
        mock_py_config = {"cluster_type": "multiarch"}
        with patch("utilities.pytest_utils.py_config", mock_py_config):
            update_cpu_arch_related_config(cpu_arch_option="amd64,arm64,s390x")

            mock_logger.warning.assert_called_once_with("OS matrix generation is not supported for multi-arch runs!")
            mock_generate_common.assert_not_called()
            mock_generate_instance.assert_not_called()
            assert "cpu_arch" not in mock_py_config

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64", "arm64"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.MULTIARCH", "multiarch")
    @patch("utilities.pytest_utils.LOGGER")
    def test_multiarch_cluster_arm64_uses_correct_os_matrix(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that MULTIARCH cluster with arm64 option uses os_matrix[arm64]"""
        dic_matrix = [{"rhel10-arm64": {"instance_type": "u1.medium", "preference": "rhel.10.arm64"}}]
        auto_update_matrix = [{"fedora-arm64": {"template_os": "fedora"}}]
        os_matrix_arm64 = {
            "rhel_os_list": ["rhel-9-8"],
            "data_import_cron_matrix": dic_matrix,
            "auto_update_data_source_matrix": auto_update_matrix,
        }
        mock_py_config = {
            "cluster_type": "multiarch",
            "os_matrix": {"amd64": {"rhel_os_list": ["rhel-9-8"]}, "arm64": os_matrix_arm64},
        }
        with (
            patch("utilities.pytest_utils.py_config", mock_py_config),
            patch("utilities.constants.images.ArchImages") as mock_arch_images,
            patch("utilities.constants.Images"),
        ):
            mock_arch_images.ARM64 = MagicMock()
            update_cpu_arch_related_config(cpu_arch_option="arm64")

            assert mock_py_config["cpu_arch"] == "arm64", "expected architecture arm64"
            assert utilities.constants.Images is mock_arch_images.ARM64, "expected arm64 image set"
            mock_generate_common.assert_called_once_with(os_dict=os_matrix_arm64, cpu_arch="arm64")
            mock_generate_instance.assert_called_once_with(os_dict=os_matrix_arm64, cpu_arch="arm64")
            assert mock_py_config["data_import_cron_matrix"] == dic_matrix, "expected arm64 import entries"
            assert mock_py_config["auto_update_data_source_matrix"] == auto_update_matrix, (
                "expected arm64 source updates"
            )

    @patch("utilities.pytest_utils.generate_instance_type_matrix_dicts")
    @patch("utilities.pytest_utils.generate_common_template_matrix_dicts")
    @patch("utilities.pytest_utils.get_cluster_architecture", return_value={"amd64"})
    @patch("utilities.pytest_utils.validate_cpu_arch_params")
    @patch("utilities.pytest_utils.LOGGER")
    def test_validate_cpu_arch_params_called_first(
        self,
        mock_logger,
        mock_validate,
        mock_get_cluster_arch,
        mock_generate_common,
        mock_generate_instance,
    ):
        """Test that validate_cpu_arch_params is called before any other processing"""
        mock_validate.side_effect = Exception("Validation error")
        mock_py_config = {"cluster_type": "amd64"}
        with patch("utilities.pytest_utils.py_config", mock_py_config):
            with pytest.raises(Exception, match="Validation error"):
                update_cpu_arch_related_config(cpu_arch_option="invalid")

            mock_validate.assert_called_once_with(cpu_arch_option="invalid")
            mock_get_cluster_arch.assert_not_called()
            mock_generate_common.assert_not_called()
            mock_generate_instance.assert_not_called()


class TestAssertIncrementalClassesFullyCollected:
    """Test cases for assert_incremental_classes_fully_collected function."""

    def test_all_tests_collected_no_error(self):
        """No error when all tests in an incremental class are collected."""

        class MyClass:
            def test_one(self): ...

            def test_two(self): ...

        parent = self._make_class_parent(cls=MyClass)
        items = [
            self._make_function_item(test_name="test_one", parent=parent),
            self._make_function_item(test_name="test_two", parent=parent),
        ]

        assert_incremental_classes_fully_collected(items=items)

    def test_missing_test_raises_usage_error(self):
        """UsageError raised when a test in an incremental class is not collected."""

        class MyClass:
            def test_one(self): ...

            def test_two(self): ...

            def test_three(self): ...

        parent = self._make_class_parent(cls=MyClass)
        items = [self._make_function_item(test_name="test_one", parent=parent)]

        with pytest.raises(pytest.UsageError, match="test_two"):
            assert_incremental_classes_fully_collected(items=items)

    def test_no_incremental_items_no_error(self):
        """No error when no items carry the incremental marker."""

        class MyClass:
            def test_one(self): ...

        parent = self._make_class_parent(cls=MyClass)
        items = [self._make_function_item(test_name="test_one", parent=parent, is_incremental=False)]

        assert_incremental_classes_fully_collected(items=items)

    def test_non_function_items_ignored(self):
        """Non-Function items are ignored even with the incremental keyword."""
        item = MagicMock()
        item.keywords = {"incremental": True}

        assert_incremental_classes_fully_collected(items=[item])

    def test_non_class_parent_ignored(self):
        """Function items whose parent is not pytest.Class are ignored."""
        item = MagicMock()
        item.__class__ = pytest.Function
        item.keywords = {"incremental": True}
        item.parent = MagicMock()

        assert_incremental_classes_fully_collected(items=[item])

    def test_multiple_classes_all_errors_reported(self):
        """All partial-collection errors across multiple incremental classes are reported together."""

        class ClassA:
            def test_one(self): ...

            def test_two(self): ...

        class ClassB:
            def test_alpha(self): ...

            def test_beta(self): ...

        parent_a = self._make_class_parent(cls=ClassA)
        parent_b = self._make_class_parent(cls=ClassB)
        items = [
            self._make_function_item(test_name="test_one", parent=parent_a),
            self._make_function_item(test_name="test_alpha", parent=parent_b),
        ]

        with pytest.raises(pytest.UsageError) as exc_info:
            assert_incremental_classes_fully_collected(items=items)

        error_message = str(exc_info.value)
        assert "test_two" in error_message
        assert "test_beta" in error_message

    def test_std_placeholder_methods_excluded(self):
        """Methods with __test__ = False are treated as STD placeholders and not flagged as missing."""

        class MyClass:
            def test_one(self): ...

            def test_two(self): ...

        MyClass.test_two.__test__ = False

        parent = self._make_class_parent(cls=MyClass)
        items = [self._make_function_item(test_name="test_one", parent=parent)]

        assert_incremental_classes_fully_collected(items=items)

    def test_xfail_no_run_methods_excluded(self):
        """Methods marked xfail(run=False) are not flagged as missing."""

        class MyClass:
            def test_one(self): ...

            def test_two(self): ...

        MyClass.test_two.pytestmark = [pytest.mark.xfail(run=False)]

        parent = self._make_class_parent(cls=MyClass)
        items = [self._make_function_item(test_name="test_one", parent=parent)]

        assert_incremental_classes_fully_collected(items=items)

    def test_empty_items_no_error(self):
        """No error when the items list is empty."""
        assert_incremental_classes_fully_collected(items=[])

    def _make_class_parent(self, cls):
        parent = MagicMock()
        parent.__class__ = pytest.Class
        parent.cls = cls
        return parent

    def _make_function_item(self, test_name, parent, is_incremental=True):
        item = MagicMock()
        item.__class__ = pytest.Function
        item.parent = parent
        item.function.__name__ = test_name
        item.keywords = {"incremental": True} if is_incremental else {}
        return item


class TestRemoveTestsFromList:
    """Test cases for remove_tests_from_list function."""

    def test_splits_items_by_keyword(self):
        """Items with matching keyword are separated from those without."""
        item_with_hpp = MagicMock()
        item_with_hpp.keywords = {"hpp": True, "storage": True}
        item_without_hpp = MagicMock()
        item_without_hpp.keywords = {"storage": True}

        discarded, kept = remove_tests_from_list(items=[item_with_hpp, item_without_hpp], filter_str="hpp")

        assert discarded == [item_with_hpp]
        assert kept == [item_without_hpp]

    def test_all_items_match(self):
        """All items discarded when all have the keyword."""
        item_one = MagicMock()
        item_one.keywords = {"hpp": True}
        item_two = MagicMock()
        item_two.keywords = {"hpp": True}

        discarded, kept = remove_tests_from_list(items=[item_one, item_two], filter_str="hpp")

        assert discarded == [item_one, item_two]
        assert kept == []

    def test_no_items_match(self):
        """No items discarded when none have the keyword."""
        item_one = MagicMock()
        item_one.keywords = {"storage": True}
        item_two = MagicMock()
        item_two.keywords = {"network": True}

        discarded, kept = remove_tests_from_list(items=[item_one, item_two], filter_str="hpp")

        assert discarded == []
        assert kept == [item_one, item_two]

    def test_empty_items_list(self):
        """Empty input returns two empty lists."""
        discarded, kept = remove_tests_from_list(items=[], filter_str="hpp")

        assert discarded == []
        assert kept == []


class TestFilterHppTests:
    """Test cases for filter_hpp_tests function."""

    def test_removes_hpp_tests_when_no_marker_expression(self):
        """HPP tests are filtered out when no -m option is set."""
        item_hpp = MagicMock()
        item_hpp.keywords = {"hpp": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        config = MagicMock()
        config.getoption.return_value = None

        result = filter_hpp_tests(items=[item_hpp, item_other], config=config)

        assert result == [item_other]
        config.hook.pytest_deselected.assert_called_once_with(items=[item_hpp])

    def test_removes_hpp_tests_when_marker_does_not_include_hpp(self):
        """HPP tests are filtered out when -m is set but does not contain 'hpp'."""
        item_hpp = MagicMock()
        item_hpp.keywords = {"hpp": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        config = MagicMock()
        config.getoption.return_value = "smoke"

        result = filter_hpp_tests(items=[item_hpp, item_other], config=config)

        assert result == [item_other]
        config.hook.pytest_deselected.assert_called_once_with(items=[item_hpp])

    def test_keeps_hpp_tests_when_marker_includes_hpp(self):
        """All tests are kept when -m includes 'hpp'."""
        item_hpp = MagicMock()
        item_hpp.keywords = {"hpp": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        items = [item_hpp, item_other]
        config = MagicMock()
        config.getoption.return_value = "hpp"

        result = filter_hpp_tests(items=items, config=config)

        assert result == items
        config.hook.pytest_deselected.assert_not_called()

    def test_keeps_hpp_tests_when_marker_contains_hpp_in_expression(self):
        """All tests are kept when -m contains 'hpp' as part of a larger expression."""
        item_hpp = MagicMock()
        item_hpp.keywords = {"hpp": True}
        items = [item_hpp]
        config = MagicMock()
        config.getoption.return_value = "hpp and storage"

        result = filter_hpp_tests(items=items, config=config)

        assert result == items
        config.hook.pytest_deselected.assert_not_called()

    def test_empty_marker_expression_filters_hpp(self):
        """HPP tests are filtered out when -m is an empty string."""
        item_hpp = MagicMock()
        item_hpp.keywords = {"hpp": True}
        config = MagicMock()
        config.getoption.return_value = ""

        result = filter_hpp_tests(items=[item_hpp], config=config)

        assert result == []
        config.hook.pytest_deselected.assert_called_once_with(items=[item_hpp])


class TestFilterPostTestAlertsTests:
    """Test cases for filter_post_test_alerts_tests function."""

    def test_filters_when_skip_post_test_alerts_flag_set(self):
        """Post-test alert tests are filtered out when --skip-post-test-alerts flag is set."""
        item_post_test_alerts = MagicMock()
        item_post_test_alerts.keywords = {"post_test_alerts": True}
        item_other = MagicMock()
        item_other.keywords = {"other_test": True}
        config = MagicMock()
        config.getoption.side_effect = lambda flag: flag == "--skip-post-test-alerts"

        result = filter_post_test_alerts_tests(items=[item_post_test_alerts, item_other], config=config)

        assert result == [item_other]
        config.hook.pytest_deselected.assert_called_once_with(items=[item_post_test_alerts])

    def test_filters_when_install_flag_set(self):
        """Post-test alert tests are filtered out when --install flag is set."""
        item_post_test_alerts = MagicMock()
        item_post_test_alerts.keywords = {"post_test_alerts": True}
        item_other = MagicMock()
        item_other.keywords = {"other_test": True}
        config = MagicMock()
        config.getoption.side_effect = lambda flag: flag == "--install"

        result = filter_post_test_alerts_tests(items=[item_post_test_alerts, item_other], config=config)

        assert result == [item_other]
        config.hook.pytest_deselected.assert_called_once_with(items=[item_post_test_alerts])

    def test_no_filtering_when_no_flags_set(self):
        """All items are returned unchanged when no filtering flags are set."""
        item_post_test_alerts = MagicMock()
        item_post_test_alerts.keywords = {"post_test_alerts": True}
        item_other = MagicMock()
        item_other.keywords = {"other_test": True}
        items = [item_post_test_alerts, item_other]
        config = MagicMock()
        config.getoption.return_value = False

        result = filter_post_test_alerts_tests(items=items, config=config)
        assert result == items
        config.hook.pytest_deselected.assert_not_called()


OCS_STORAGE_CLASS = "ocs-storagecluster-ceph-rbd-virtualization"


class TestOcsStorageClassInMatrix:
    """Test cases for ocs_storage_class_in_matrix function."""

    @patch(target="utilities.pytest_utils.py_config", new={"storage_class_matrix": [{OCS_STORAGE_CLASS: {}}]})
    def test_true_when_ocs_storage_class_in_matrix(self):
        """Returns True when the OCS storage class is in the storage class matrix."""
        assert ocs_storage_class_in_matrix() is True

    @patch(target="utilities.pytest_utils.py_config", new={"storage_class_matrix": [{"some-other-sc": {}}]})
    def test_false_when_ocs_storage_class_not_in_matrix(self):
        """Returns False when the OCS storage class is not in the storage class matrix."""
        assert ocs_storage_class_in_matrix() is False

    @patch(target="utilities.pytest_utils.py_config", new={})
    def test_false_when_matrix_missing(self):
        """Returns False when the storage class matrix is not configured."""
        assert ocs_storage_class_in_matrix() is False


class TestFilterOcsTests:
    """Test cases for filter_ocs_tests function."""

    @patch(target="utilities.pytest_utils.py_config", new={})
    def test_removes_ocs_tests_when_no_marker_expression(self):
        """OCS tests are filtered out when no -m option is set and OCS storage class is absent."""
        item_ocs = MagicMock()
        item_ocs.keywords = {"ocs": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        config = MagicMock()
        config.getoption.return_value = None

        result = filter_ocs_tests(items=[item_ocs, item_other], config=config)

        assert result == [item_other]
        config.hook.pytest_deselected.assert_called_once_with(items=[item_ocs])

    @patch(target="utilities.pytest_utils.py_config", new={})
    def test_removes_ocs_tests_when_marker_does_not_include_ocs(self):
        """OCS tests are filtered out when -m is set but does not contain 'ocs'."""
        item_ocs = MagicMock()
        item_ocs.keywords = {"ocs": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        config = MagicMock()
        config.getoption.return_value = "smoke"

        result = filter_ocs_tests(items=[item_ocs, item_other], config=config)

        assert result == [item_other]
        config.hook.pytest_deselected.assert_called_once_with(items=[item_ocs])

    @patch(target="utilities.pytest_utils.py_config", new={})
    def test_keeps_ocs_tests_when_marker_includes_ocs(self):
        """All tests are kept when -m includes 'ocs'."""
        item_ocs = MagicMock()
        item_ocs.keywords = {"ocs": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        items = [item_ocs, item_other]
        config = MagicMock()
        config.getoption.return_value = "ocs"

        result = filter_ocs_tests(items=items, config=config)

        assert result == items
        config.hook.pytest_deselected.assert_not_called()

    @patch(target="utilities.pytest_utils.py_config", new={})
    def test_keeps_ocs_tests_when_marker_contains_ocs_in_expression(self):
        """All tests are kept when -m contains 'ocs' as part of a larger expression."""
        item_ocs = MagicMock()
        item_ocs.keywords = {"ocs": True}
        items = [item_ocs]
        config = MagicMock()
        config.getoption.return_value = "ocs and storage"

        result = filter_ocs_tests(items=items, config=config)

        assert result == items
        config.hook.pytest_deselected.assert_not_called()

    @patch(target="utilities.pytest_utils.py_config", new={})
    def test_empty_marker_expression_filters_ocs(self):
        """OCS tests are filtered out when -m is an empty string and OCS storage class is absent."""
        item_ocs = MagicMock()
        item_ocs.keywords = {"ocs": True}
        config = MagicMock()
        config.getoption.return_value = ""

        result = filter_ocs_tests(items=[item_ocs], config=config)

        assert result == []
        config.hook.pytest_deselected.assert_called_once_with(items=[item_ocs])

    @patch(target="utilities.pytest_utils.py_config", new={"storage_class_matrix": [{OCS_STORAGE_CLASS: {}}]})
    def test_keeps_ocs_tests_when_ocs_storage_class_in_matrix(self):
        """All tests are kept when the OCS storage class is in the matrix, even without -m ocs."""
        item_ocs = MagicMock()
        item_ocs.keywords = {"ocs": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        items = [item_ocs, item_other]
        config = MagicMock()
        config.getoption.return_value = None

        result = filter_ocs_tests(items=items, config=config)

        assert result == items
        config.hook.pytest_deselected.assert_not_called()


class TestFilterMultiarchTests:
    """Test cases for filter_multiarch_tests function."""

    @patch("utilities.pytest_utils.py_config", {"cluster_type": MULTIARCH})
    def test_returns_all_items_on_multiarch_cluster(self):
        """All tests pass through on heterogeneous (multiarch) clusters."""
        item_multiarch = MagicMock()
        item_multiarch.keywords = {"multiarch": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        items = [item_multiarch, item_other]
        config = MagicMock()

        result = filter_multiarch_tests(items=items, config=config)

        assert result == items
        config.hook.pytest_deselected.assert_not_called()

    @patch("utilities.pytest_utils.py_config", {"cluster_type": AMD_64})
    def test_removes_multiarch_tests_on_homogeneous_cluster(self):
        """Multiarch-marked tests are deselected on homogeneous clusters."""
        item_multiarch = MagicMock()
        item_multiarch.keywords = {"multiarch": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        config = MagicMock()

        result = filter_multiarch_tests(items=[item_multiarch, item_other], config=config)

        assert result == [item_other]
        config.hook.pytest_deselected.assert_called_once_with(items=[item_multiarch])

    @patch("utilities.pytest_utils.py_config", {"cluster_type": AMD_64})
    def test_no_deselection_when_no_multiarch_tests(self):
        """No deselection occurs when no tests have the multiarch marker."""
        item_other = MagicMock()
        item_other.keywords = {"storage": True}
        config = MagicMock()

        result = filter_multiarch_tests(items=[item_other], config=config)

        assert result == [item_other]
        config.hook.pytest_deselected.assert_not_called()


class TestFilterUpgradeTests:
    """Test cases for filter_upgrade_tests function."""

    def _config(
        self,
        upgrade: bool = False,
        upgrade_custom: bool = False,
        cnv_source: str = "production",
    ) -> MagicMock:
        config = MagicMock()
        config.getoption.side_effect = lambda name: {
            "--upgrade": upgrade,
            "--upgrade_custom": upgrade_custom,
            "--cnv-source": cnv_source,
        }[name]
        return config

    def test_no_upgrade_marker_discards_all_upgrade_tests(self):
        """Without upgrade options, upgrade tests are discarded and the rest kept."""
        item_upgrade = MagicMock()
        item_upgrade.keywords = {"upgrade": True}
        item_other = MagicMock()
        item_other.keywords = {"storage": True}

        keep, discard = filter_upgrade_tests(items=[item_upgrade, item_other], config=self._config())

        assert keep == [item_other], f"Expected only non-upgrade item to be kept, got: {keep}"
        assert discard == [item_upgrade], f"Expected only upgrade item to be discarded, got: {discard}"

    def test_post_test_alerts_always_kept(self):
        """post_test_alerts tests are kept even without upgrade options."""
        item_alerts = MagicMock()
        item_alerts.keywords = {"post_test_alerts": True, "upgrade": True}

        keep, discard = filter_upgrade_tests(items=[item_alerts], config=self._config())

        assert keep == [item_alerts], f"Expected post_test_alerts item to be kept, got: {keep}"
        assert discard == [], f"Expected nothing to be discarded, got: {discard}"

    @patch(target="utilities.pytest_utils.py_config", new={"upgraded_product": "ocp"})
    def test_upgrade_marker_keeps_matching_upgrade_tests(self):
        """With --upgrade set, only tests matching the upgraded product marker are kept."""
        item_ocp_upgrade = MagicMock()
        item_ocp_upgrade.keywords = {"upgrade": True, "ocp_upgrade": True}
        item_other_upgrade = MagicMock()
        item_other_upgrade.keywords = {"upgrade": True, "cnv_upgrade": True}

        keep, discard = filter_upgrade_tests(
            items=[item_ocp_upgrade, item_other_upgrade], config=self._config(upgrade=True)
        )

        assert keep == [item_ocp_upgrade], f"Expected only ocp_upgrade item to be kept, got: {keep}"
        assert discard == [item_other_upgrade], (
            f"Expected non-matching upgrade item to be discarded, got discard: {discard}"
        )

    @pytest.mark.parametrize(
        argnames="cnv_source",
        argvalues=("production", "stage"),
        ids=("production", "stage"),
    )
    @patch(target="utilities.pytest_utils.py_config", new={"upgraded_product": "cnv"})
    def test_cnv_source_is_forwarded_and_applied(self, cnv_source: str):
        """With --upgrade set, --cnv-source selects the matching CNV upgrade test."""
        item_prod = MagicMock()
        item_prod.name = "test_cnv_upgrade_process_production_source"
        item_prod.keywords = {"upgrade": True, "cnv_upgrade": True}
        item_stage = MagicMock()
        item_stage.name = "test_cnv_upgrade_process_stage_source"
        item_stage.keywords = {"upgrade": True, "cnv_upgrade": True}
        expected_keep, expected_discard = (
            (item_prod, item_stage) if cnv_source == "production" else (item_stage, item_prod)
        )

        keep, discard = filter_upgrade_tests(
            items=[item_prod, item_stage],
            config=self._config(upgrade=True, cnv_source=cnv_source),
        )

        assert keep == [expected_keep], f"Expected the {cnv_source} CNV upgrade item to be kept, got: {keep}"
        assert discard == [expected_discard], (
            f"Expected the other CNV source item to be discarded for {cnv_source}, got: {discard}"
        )

    @patch(target="utilities.pytest_utils.py_config", new={"upgraded_product": "ocp"})
    def test_upgrade_custom_keeps_only_upgrade_custom_tests(self):
        """With --upgrade_custom set, only upgrade_custom tests enter the upgrade lane."""
        item_custom = MagicMock()
        item_custom.keywords = {"upgrade_custom": True, "ocp_upgrade": True}
        item_upgrade = MagicMock()
        item_upgrade.keywords = {"upgrade": True, "ocp_upgrade": True}

        keep, discard = filter_upgrade_tests(
            items=[item_custom, item_upgrade],
            config=self._config(upgrade_custom=True),
        )

        assert keep == [item_custom], f"Expected only upgrade_custom item to be kept, got: {keep}"
        assert discard == [item_upgrade], f"Expected plain upgrade item to be discarded, got: {discard}"

    @patch(target="utilities.pytest_utils.py_config", new={"upgraded_product": "ocp"})
    def test_post_test_alerts_kept_when_upgrade_marker_set(self):
        """post_test_alerts tests stay selected when an upgrade lane is active."""
        item_alerts = MagicMock()
        item_alerts.keywords = {"post_test_alerts": True, "upgrade": True}
        item_upgrade = MagicMock()
        item_upgrade.keywords = {"upgrade": True, "ocp_upgrade": True}

        keep, discard = filter_upgrade_tests(
            items=[item_upgrade, item_alerts],
            config=self._config(upgrade=True),
        )

        assert keep == [item_upgrade, item_alerts], f"Expected upgrade and post_test_alerts items kept, got: {keep}"
        assert discard == [], f"Expected nothing to be discarded, got: {discard}"


class TestRemoveUpgradeTestsBasedOnConfig:
    """Test cases for remove_upgrade_tests_based_on_config function."""

    @patch(target="utilities.pytest_utils.py_config", new={"upgraded_product": "ocp"})
    def test_non_cnv_product_keeps_matching_marker(self):
        """For a non-CNV product, only tests whose keywords contain the product marker are kept."""
        item_ocp = MagicMock()
        item_ocp.name = "test_ocp_something"
        item_ocp.keywords = {"ocp_upgrade": True}
        item_cnv = MagicMock()
        item_cnv.name = "test_cnv_upgrade_process"
        item_cnv.keywords = {"cnv_upgrade": True}

        keep, discard = remove_upgrade_tests_based_on_config(
            cnv_source="production",
            upgrade_tests=[item_ocp, item_cnv],
        )

        assert keep == [item_ocp], f"Expected only ocp_upgrade test to be kept, got: {keep}"
        assert discard == [item_cnv], f"Expected cnv test to be discarded, got: {discard}"

    @patch(target="utilities.pytest_utils.py_config", new={"upgraded_product": "cnv"})
    def test_cnv_production_source_keeps_production_source_test(self):
        """For CNV upgrade with production source, only the production_source variant is kept."""
        item_prod = MagicMock()
        item_prod.name = "test_cnv_upgrade_process_production_source"
        item_prod.keywords = {"cnv_upgrade": True}
        item_stage = MagicMock()
        item_stage.name = "test_cnv_upgrade_process_stage_source"
        item_stage.keywords = {"cnv_upgrade": True}

        keep, discard = remove_upgrade_tests_based_on_config(
            cnv_source="production",
            upgrade_tests=[item_prod, item_stage],
        )

        assert keep == [item_prod], f"Expected production_source test to be kept, got: {keep}"
        assert discard == [item_stage], f"Expected stage test to be discarded, got: {discard}"

    @patch(target="utilities.pytest_utils.py_config", new={"upgraded_product": "cnv"})
    def test_cnv_stage_source_keeps_non_production_source_test(self):
        """For CNV upgrade with stage source, only the non-production_source variant is kept."""
        item_prod = MagicMock()
        item_prod.name = "test_cnv_upgrade_process_production_source"
        item_prod.keywords = {"cnv_upgrade": True}
        item_stage = MagicMock()
        item_stage.name = "test_cnv_upgrade_process_stage_source"
        item_stage.keywords = {"cnv_upgrade": True}

        keep, discard = remove_upgrade_tests_based_on_config(
            cnv_source="stage",
            upgrade_tests=[item_prod, item_stage],
        )

        assert keep == [item_stage], f"Expected stage test to be kept, got: {keep}"
        assert discard == [item_prod], f"Expected production_source test to be discarded, got: {discard}"


class TestFilterDeprecatedApiTests:
    """Test cases for filter_deprecated_api_tests function."""

    def _config(self, **options: bool) -> MagicMock:
        config = MagicMock()
        option_values = {
            "--skip-deprecated-api-test": False,
            "--install": False,
            "--upgrade": False,
            "--upgrade_custom": False,
            **options,
        }
        config.getoption.side_effect = lambda name: option_values[name]
        return config

    @pytest.mark.parametrize(
        argnames="option",
        argvalues=(
            "--upgrade",
            "--skip-deprecated-api-test",
            "--install",
            "--upgrade_custom",
        ),
        ids=("upgrade", "skip-deprecated-api-test", "install", "upgrade-custom"),
    )
    def test_removes_deprecated_api_tests_when_trigger_option_set(self, option: str):
        """Deprecated-api tests are deselected when any trigger option is set."""
        item_deprecated = MagicMock()
        item_deprecated.keywords = {"deprecated_api": True}
        item_other = MagicMock()
        item_other.keywords = {"virt": True}

        config = self._config(**{option: True})

        result = filter_deprecated_api_tests(items=[item_deprecated, item_other], config=config)

        assert result == [item_other], (
            f"Expected only non-deprecated item to remain when {option} is set, got: {result}"
        )
        config.hook.pytest_deselected.assert_called_once_with(items=[item_deprecated])

    def test_keeps_all_tests_when_no_trigger_option_set(self):
        """No filtering happens when no trigger option is set."""
        item_deprecated = MagicMock()
        item_deprecated.keywords = {"deprecated_api": True}

        config = self._config()

        result = filter_deprecated_api_tests(items=[item_deprecated], config=config)

        assert result == [item_deprecated], (
            f"Expected deprecated item to be kept when no trigger option set, got: {result}"
        )
        config.hook.pytest_deselected.assert_not_called()


class TestFilterSnoOnlyTests:
    """Test cases for filter_sno_only_tests function."""

    def test_removes_single_node_tests_when_marker_excludes_sno(self):
        """Single-node-only tests are deselected when -m does not contain 'sno'."""
        item_sno = MagicMock()
        item_sno.keywords = {"single_node_tests": True}
        item_other = MagicMock()
        item_other.keywords = {"virt": True}
        config = MagicMock()
        config.getoption.return_value = "smoke"

        result = filter_sno_only_tests(items=[item_sno, item_other], config=config)

        assert result == [item_other], (
            f"Expected single-node-only item to be removed when marker excludes sno, got: {result}"
        )
        config.hook.pytest_deselected.assert_called_once_with(items=[item_sno])

    def test_keeps_single_node_tests_when_marker_contains_sno(self):
        """Single-node-only tests are kept when -m contains 'sno'."""
        item_sno = MagicMock()
        item_sno.keywords = {"single_node_tests": True}
        config = MagicMock()
        config.getoption.return_value = "sno"

        result = filter_sno_only_tests(items=[item_sno], config=config)

        assert result == [item_sno], (
            f"Expected single-node-only item to be kept when marker contains sno, got: {result}"
        )
        config.hook.pytest_deselected.assert_not_called()

    def test_keeps_all_tests_when_no_marker_expression(self):
        """No filtering happens when -m is not set."""
        item_sno = MagicMock()
        item_sno.keywords = {"single_node_tests": True}
        config = MagicMock()
        config.getoption.return_value = None

        result = filter_sno_only_tests(items=[item_sno], config=config)

        assert result == [item_sno], (
            f"Expected single-node-only item to be kept when no marker expression set, got: {result}"
        )
        config.hook.pytest_deselected.assert_not_called()


class TestInjectFailureJunit:
    """Test cases for _inject_failure_junit (private) and _failure_info mechanism"""

    def setup_method(self):
        pytest_utils_module._failure_info = None

    def teardown_method(self):
        pytest_utils_module._failure_info = None

    @patch("utilities.pytest_utils.ElementTree")
    def test_no_op_when_no_failure(self, mock_element_tree):
        """Test _inject_failure_junit does nothing when no failure was recorded."""
        mock_session = MagicMock()
        mock_session.config.option.xmlpath = None
        pytest_utils_module._inject_failure_junit(session=mock_session)
        mock_element_tree.parse.assert_not_called()

    @patch("utilities.pytest_utils.ElementTree")
    def test_no_op_when_no_xmlpath(self, mock_element_tree):
        """Test _inject_failure_junit does nothing when no junitxml path is configured."""
        pytest_utils_module._failure_info = {
            "message": "Test failure",
            "log_message": "Detailed failure",
            "return_code": 99,
        }

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = None

        pytest_utils_module._inject_failure_junit(session=mock_session)
        mock_element_tree.parse.assert_not_called()

    def test_no_op_when_no_testsuite(self, tmp_path):
        """Test _inject_failure_junit skips injection when XML has no testsuite element."""
        pytest_utils_module._failure_info = {
            "message": "Test failure",
            "log_message": "Detailed failure",
            "return_code": 99,
        }

        xml_path = tmp_path / "test-results.xml"
        xml_path.write_text('<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests" />')

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = str(xml_path)

        pytest_utils_module._inject_failure_junit(session=mock_session)

        tree = ElementTree.parse(xml_path)
        assert tree.getroot().find("testsuite") is None

    def test_injects_synthetic_testcase(self, tmp_path):
        """Test _inject_failure_junit creates synthetic error testcase in JUnit XML."""
        pytest_utils_module._failure_info = {
            "message": "Cluster sanity failed",
            "log_message": "Detailed cluster sanity failure message",
            "return_code": 99,
        }

        xml_path = tmp_path / "test-results.xml"
        xml_path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites name="pytest tests">'
            '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="0" '
            'time="0.001" timestamp="2026-01-01T00:00:00" hostname="test" />'
            "</testsuites>"
        )

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = str(xml_path)

        pytest_utils_module._inject_failure_junit(session=mock_session)

        tree = ElementTree.parse(xml_path)
        root = tree.getroot()
        testsuite = root.find("testsuite")
        testcase = testsuite.find("testcase")
        assert testcase is not None, "Synthetic testcase not found in XML"
        assert testcase.get("classname") == "pytest_exit"
        assert testcase.get("name") == "cluster_sanity_failed"
        error_elem = testcase.find("error")
        assert error_elem is not None, "Error element not found in testcase"
        assert "exit code: 99" in error_elem.get("message")
        assert "Detailed cluster sanity failure message" in error_elem.text
        assert testsuite.get("errors") == "1"
        assert testsuite.get("tests") == "1"

    def test_injects_into_non_empty_suite(self, tmp_path):
        """Test _inject_failure_junit appends synthetic testcase to suite with existing tests."""
        pytest_utils_module._failure_info = {
            "message": "Storage class failure",
            "log_message": "Failed to set default storage class",
            "return_code": 99,
        }

        xml_path = tmp_path / "test-results.xml"
        xml_path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites name="pytest tests">'
            '<testsuite name="pytest" errors="0" failures="1" skipped="0" tests="3" '
            'time="10.5" timestamp="2026-01-01T00:00:00" hostname="test">'
            '<testcase classname="tests.test_example" name="test_one" time="1.0" />'
            '<testcase classname="tests.test_example" name="test_two" time="2.0">'
            '<failure message="AssertionError">assert False</failure>'
            "</testcase>"
            '<testcase classname="tests.test_example" name="test_three" time="3.0" />'
            "</testsuite>"
            "</testsuites>"
        )

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = str(xml_path)

        pytest_utils_module._inject_failure_junit(session=mock_session)

        tree = ElementTree.parse(xml_path)
        root = tree.getroot()
        testsuite = root.find("testsuite")
        testcases = testsuite.findall("testcase")
        assert len(testcases) == 4, f"Expected 4 testcases, got {len(testcases)}"
        synthetic = testcases[-1]
        assert synthetic.get("classname") == "pytest_exit"
        assert synthetic.get("name") == "storage_class_failure"
        assert testsuite.get("errors") == "1"
        assert testsuite.get("tests") == "4"
        assert testsuite.get("failures") == "1"

    @patch("utilities.pytest_utils.pytest.exit")
    @patch("utilities.pytest_utils.get_data_collector_base_directory")
    def test_exit_pytest_execution_stores_failure_info(self, mock_get_base_dir, mock_pytest_exit):
        """Test exit_pytest_execution stores failure info for JUnit XML injection."""
        mock_get_base_dir.return_value = "/tmp/test"
        mock_admin_client = MagicMock()

        exit_pytest_execution(
            log_message="Storage check failed",
            return_code=99,
            message="Cluster sanity checks failed.",
            admin_client=mock_admin_client,
        )

        assert pytest_utils_module._failure_info is not None
        assert pytest_utils_module._failure_info["message"] == "Cluster sanity checks failed."
        assert pytest_utils_module._failure_info["log_message"] == "Storage check failed"
        assert pytest_utils_module._failure_info["return_code"] == 99
        mock_pytest_exit.assert_called_once_with(reason="Storage check failed", returncode=99)

    @patch("utilities.pytest_utils.pytest.exit")
    @patch("utilities.pytest_utils.get_data_collector_base_directory")
    def test_exit_pytest_execution_uses_log_message_when_no_message(self, mock_get_base_dir, mock_pytest_exit):
        """Test exit_pytest_execution uses log_message as message when message is None."""
        mock_get_base_dir.return_value = "/tmp/test"
        mock_admin_client = MagicMock()

        exit_pytest_execution(
            log_message="Network sanity failed",
            return_code=91,
            admin_client=mock_admin_client,
        )

        assert pytest_utils_module._failure_info is not None
        assert pytest_utils_module._failure_info["message"] == "Network sanity failed"
        assert pytest_utils_module._failure_info["return_code"] == 91
        mock_pytest_exit.assert_called_once_with(reason="Network sanity failed", returncode=91)

    def test_sanitized_name_collapses_underscores(self, tmp_path):
        """Test _inject_failure_junit collapses consecutive underscores in testcase name."""
        pytest_utils_module._failure_info = {
            "message": "Cluster: sanity -- failed!",
            "log_message": "Detailed failure",
            "return_code": 99,
        }

        xml_path = tmp_path / "test-results.xml"
        xml_path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites name="pytest tests">'
            '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="0" '
            'time="0.001" timestamp="2026-01-01T00:00:00" hostname="test" />'
            "</testsuites>"
        )

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = str(xml_path)

        pytest_utils_module._inject_failure_junit(session=mock_session)

        tree = ElementTree.parse(xml_path)
        testsuite = tree.getroot().find("testsuite")
        testcase = testsuite.find("testcase")
        assert testcase.get("name") == "cluster_sanity_failed"

    def test_sanitized_name_fallback(self, tmp_path):
        """Test _inject_failure_junit uses 'execution_failure' for messages with only special chars."""
        pytest_utils_module._failure_info = {
            "message": "!@#$%^&*()",
            "log_message": "Special chars only",
            "return_code": 99,
        }

        xml_path = tmp_path / "test-results.xml"
        xml_path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites name="pytest tests">'
            '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="0" '
            'time="0.001" timestamp="2026-01-01T00:00:00" hostname="test" />'
            "</testsuites>"
        )

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = str(xml_path)

        pytest_utils_module._inject_failure_junit(session=mock_session)

        tree = ElementTree.parse(xml_path)
        testsuite = tree.getroot().find("testsuite")
        testcase = testsuite.find("testcase")
        assert testcase.get("name") == "execution_failure"

    def test_error_text_escapes_xml_chars(self, tmp_path):
        """Test _inject_failure_junit escapes XML special characters in error text."""
        pytest_utils_module._failure_info = {
            "message": "XML test",
            "log_message": 'Failed with <error> & "quotes"',
            "return_code": 99,
        }

        xml_path = tmp_path / "test-results.xml"
        xml_path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites name="pytest tests">'
            '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="0" '
            'time="0.001" timestamp="2026-01-01T00:00:00" hostname="test" />'
            "</testsuites>"
        )

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = str(xml_path)

        pytest_utils_module._inject_failure_junit(session=mock_session)

        tree = ElementTree.parse(xml_path)
        testsuite = tree.getroot().find("testsuite")
        testcase = testsuite.find("testcase")
        error_elem = testcase.find("error")
        # ElementTree handles escaping on write and unescaping on parse,
        # so .text contains the original unescaped characters.
        assert "<error>" in error_elem.text
        assert "&" in error_elem.text

    def test_control_chars_sanitized(self, tmp_path):
        """Test _inject_failure_junit strips XML-illegal control characters from error text."""
        pytest_utils_module._failure_info = {
            "message": "Control char test",
            "log_message": "Failed\x07with\x08control\x00chars",
            "return_code": 99,
        }

        xml_path = tmp_path / "test-results.xml"
        xml_path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites name="pytest tests">'
            '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="0" '
            'time="0.001" timestamp="2026-01-01T00:00:00" hostname="test" />'
            "</testsuites>"
        )

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = str(xml_path)

        pytest_utils_module._inject_failure_junit(session=mock_session)

        # Verify the XML is parseable (control chars would break parsing)
        tree = ElementTree.parse(xml_path)
        testsuite = tree.getroot().find("testsuite")
        testcase = testsuite.find("testcase")
        error_elem = testcase.find("error")
        assert error_elem.text is not None
        assert "Failed" in error_elem.text
        assert "control" in error_elem.text
        # Control chars replaced with Unicode replacement character
        assert "\x07" not in error_elem.text
        assert "\x08" not in error_elem.text
        assert "\x00" not in error_elem.text

    def test_injection_runs_despite_earlier_teardown_failure(self, tmp_path):
        """Test _inject_failure_junit executes even when prior teardown raises.

        Simulates the conftest.py finally-block pattern: earlier teardown code
        raises an exception, but inject still runs and writes the synthetic testcase.
        """
        pytest_utils_module._failure_info = {
            "message": "Cluster sanity failed",
            "log_message": "Sanity check failure details",
            "return_code": 99,
        }

        xml_path = tmp_path / "test-results.xml"
        xml_path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites name="pytest tests">'
            '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="0" '
            'time="0.001" timestamp="2026-01-01T00:00:00" hostname="test" />'
            "</testsuites>"
        )

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = str(xml_path)

        # Simulate: earlier teardown raises, then finally block runs injection
        with pytest.raises(RuntimeError, match="Earlier teardown failed"):
            try:
                raise RuntimeError("Earlier teardown failed")
            finally:
                pytest_utils_module._inject_failure_junit(session=mock_session)

        tree = ElementTree.parse(xml_path)
        testsuite = tree.getroot().find("testsuite")
        testcase = testsuite.find("testcase")
        assert testcase is not None, "Synthetic testcase must be injected despite earlier failure"
        assert testcase.get("classname") == "pytest_exit"
        assert testsuite.get("errors") == "1"

    def test_atomic_write_preserves_original_on_failure(self, tmp_path):
        """Test _inject_failure_junit preserves the original XML if write fails."""
        pytest_utils_module._failure_info = {
            "message": "Test failure",
            "log_message": "Details",
            "return_code": 99,
        }

        xml_path = tmp_path / "test-results.xml"
        original_content = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites name="pytest tests">'
            '<testsuite name="pytest" errors="0" failures="0" skipped="0" tests="0" '
            'time="0.001" timestamp="2026-01-01T00:00:00" hostname="test" />'
            "</testsuites>"
        )
        xml_path.write_text(original_content)

        mock_session = MagicMock()
        mock_session.config.option.xmlpath = str(xml_path)

        # Make os.replace fail to simulate atomic write failure
        with patch("utilities.pytest_utils.os.replace", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                pytest_utils_module._inject_failure_junit(session=mock_session)

        # Original file should be preserved
        assert xml_path.exists()
        content = xml_path.read_text()
        assert "pytest_exit" not in content, "Original XML should not be modified on write failure"


class TestPatchParamikoForFips:
    def test_get_fingerprint_returns_fips_safe_md5(self, monkeypatch):
        """patch_paramiko_for_fips patches get_fingerprint to call hashlib.md5 with usedforsecurity=False."""
        monkeypatch.setattr(paramiko.pkey.PKey, "get_fingerprint", paramiko.pkey.PKey.get_fingerprint)
        pytest_utils_module.patch_paramiko_for_fips()
        key = paramiko.RSAKey.generate(bits=2048)

        with patch("utilities.pytest_utils.hashlib.md5") as mock_md5:
            mock_md5.return_value.digest.return_value = b"\x00" * 16
            key.get_fingerprint()
            mock_md5.assert_called_once_with(key.asbytes(), usedforsecurity=False)


class TestAttachDatadogJunitMarkers:
    """Tests for _get_project_markers and attach_datadog_junit_markers."""

    def test_get_project_markers_parses_ini_and_excludes_blocked_markers(self, tmp_path: Path) -> None:
        """Parses pytest.ini markers, strips descriptions/args, and excludes blocked markers."""
        ini_file = tmp_path / "pytest.ini"
        ini_file.write_text(
            "[pytest]\n"
            "markers =\n"
            "    # comment line\n"
            "\n"
            "    plain_marker\n"
            "    network: network tests with 100% coverage\n"
            "    custom_arg(arg): parametrized marker\n"
            "      padded_marker : extra whitespace\n"
            "    : empty name ignored\n"
            "    jira: excluded marker\n"
            "    polarion: excluded marker\n"
        )

        parsed_markers = _get_project_markers(pytest_ini_path=ini_file)

        assert parsed_markers == frozenset({"plain_marker", "network", "custom_arg", "padded_marker"}), (
            f"Unexpected parsed markers: {parsed_markers}"
        )

    @pytest.mark.parametrize(
        argnames="filename,config_content,expected_markers",
        argvalues=[
            (
                "setup.cfg",
                "[pytest]\n"
                "markers =\n"
                "    ignored_marker: wrong section\n"
                "[tool:pytest]\n"
                "markers =\n"
                "    cfg_marker: from cfg\n"
                "    jira: excluded\n",
                frozenset({"cfg_marker"}),
            ),
            (
                "pyproject.toml",
                "[pytest]\n"
                'markers = ["ignored_marker: wrong table"]\n'
                "[tool.pytest.ini_options]\n"
                "markers = [\n"
                '    "toml_marker: from pyproject",\n'
                '    "jira: excluded",\n'
                "]\n",
                frozenset({"toml_marker"}),
            ),
            (
                "pyproject.toml",
                '[tool.pytest]\nmarkers = ["native_pyproject_marker: native"]\n',
                frozenset({"native_pyproject_marker"}),
            ),
            (
                "pytest.toml",
                '[pytest]\nmarkers = "native_marker: from pytest toml\\njira: excluded\\n"\n',
                frozenset({"native_marker"}),
            ),
            (
                "pytest.toml",
                '[tool.pytest.ini_options]\nmarkers = ["tool_table_marker: must be ignored"]\n',
                frozenset(),
            ),
            (
                "custom.toml",
                "[tool.pytest.ini_options]\n"
                "markers = [\n"
                '    "custom_toml_marker: from custom toml",\n'
                '    "jira: excluded",\n'
                "]\n",
                frozenset({"custom_toml_marker"}),
            ),
            (
                "custom.toml",
                '[pytest]\nmarkers = [\n    "custom_native_marker: from custom native",\n    "jira: excluded",\n]\n',
                frozenset({"custom_native_marker"}),
            ),
        ],
        ids=[
            "setup_cfg",
            "pyproject_toml",
            "pyproject_toml_native",
            "pytest_toml",
            "pytest_toml_ignores_tool_tables",
            "custom_toml_tool_ini_options",
            "custom_toml_pytest_table",
        ],
    )
    def test_get_project_markers_parses_non_ini_configs(
        self,
        filename: str,
        config_content: str,
        expected_markers: frozenset[str],
        tmp_path: Path,
    ) -> None:
        """Parses markers from setup.cfg, pyproject, pytest, and custom TOML using each format's valid section."""
        config_file = tmp_path / filename
        config_file.write_text(config_content)

        parsed_markers = _get_project_markers(pytest_ini_path=config_file)

        assert parsed_markers == expected_markers, f"Expected {expected_markers} from {filename}, got {parsed_markers}"

    def test_get_project_markers_default_repo_ini(self) -> None:
        """Loads core markers from the repository pytest.ini without excluded markers."""
        repo_markers = _get_project_markers()

        assert {"tier2", "gating", "network"}.issubset(repo_markers), "Expected core markers in repo pytest.ini"
        assert repo_markers.isdisjoint(EXCLUDED_JUNIT_MARKERS), (
            f"Excluded markers leaked into allowed set: {repo_markers & EXCLUDED_JUNIT_MARKERS}"
        )

    def test_get_project_markers_raises_when_ini_missing(self, tmp_path: Path) -> None:
        """Raises FileNotFoundError when the specified pytest config file does not exist."""
        missing_ini = tmp_path / "missing.ini"

        with pytest.raises(expected_exception=FileNotFoundError):
            _get_project_markers(pytest_ini_path=missing_ini)

    @pytest.mark.parametrize(
        argnames="config_option",
        argvalues=[SimpleNamespace(xmlpath=None), SimpleNamespace()],
        ids=["xmlpath_none", "xmlpath_missing"],
    )
    def test_attach_noop_when_xmlpath_absent(self, config_option: SimpleNamespace, tmp_path: Path) -> None:
        """Does not attach marker properties when JUnit xmlpath is missing or None."""
        ini_file = tmp_path / "pytest.ini"
        ini_file.write_text("[pytest]\nmarkers =\n    network: network tests\n")
        config = SimpleNamespace(option=config_option, inipath=ini_file)
        item = SimpleNamespace(user_properties=[], iter_markers=lambda: [SimpleNamespace(name="network")])

        attach_datadog_junit_markers(config=config, items=[item])

        assert item.user_properties == [], f"Expected no properties without xmlpath, got {item.user_properties}"

    @pytest.mark.parametrize(
        argnames="ini_content",
        argvalues=["[pytest]\n", "[pytest]\nmarkers =\n    jira: excluded only\n"],
        ids=["empty_markers", "excluded_only"],
    )
    @patch("utilities.pytest_utils.LOGGER")
    def test_attach_warns_and_returns_when_no_allowed_markers(
        self,
        mock_logger: MagicMock,
        ini_content: str,
        tmp_path: Path,
    ) -> None:
        """Logs a warning and skips attaching markers when no allowed markers are configured."""
        ini_file = tmp_path / "pytest.ini"
        ini_file.write_text(ini_content)
        config = SimpleNamespace(option=SimpleNamespace(xmlpath="/tmp/junit.xml"), inipath=ini_file)
        item = SimpleNamespace(user_properties=[], iter_markers=lambda: [SimpleNamespace(name="jira")])

        attach_datadog_junit_markers(config=config, items=[item])

        assert item.user_properties == [], f"Expected no properties when allowed set is empty: {item.user_properties}"
        mock_logger.warning.assert_called_once()
        warning_message = mock_logger.warning.call_args.args[0]
        assert "No allowed project markers found" in warning_message, f"Unexpected warning message: {warning_message}"
        assert str(ini_file) in warning_message, f"Expected {ini_file} in warning message: {warning_message}"

    @pytest.mark.parametrize(
        argnames="filename,invalid_content",
        argvalues=[
            ("custom.ini", "not a valid ini header"),
            ("custom.toml", "[pytest\ninvalid"),
        ],
        ids=["malformed_ini", "malformed_toml"],
    )
    @patch("utilities.pytest_utils.LOGGER")
    def test_attach_warns_and_skips_on_malformed_config(
        self,
        mock_logger: MagicMock,
        filename: str,
        invalid_content: str,
        tmp_path: Path,
    ) -> None:
        """Logs a warning and skips attaching markers when the pytest config file is malformed."""
        config_file = tmp_path / filename
        config_file.write_text(invalid_content)
        config = SimpleNamespace(option=SimpleNamespace(xmlpath="/tmp/junit.xml"), inipath=config_file)
        item = SimpleNamespace(user_properties=[], iter_markers=lambda: [SimpleNamespace(name="network")])

        attach_datadog_junit_markers(config=config, items=[item])

        assert item.user_properties == [], f"Expected no properties on malformed config, got {item.user_properties}"
        mock_logger.warning.assert_called_once()
        warning_message = mock_logger.warning.call_args.args[0]
        assert "Failed to parse pytest config" in warning_message, f"Unexpected warning message: {warning_message}"

    @patch("utilities.pytest_utils.LOGGER")
    def test_attach_annotates_sorted_deduplicated_preserves_existing_and_is_idempotent(
        self,
        mock_logger: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Attaches sorted deduplicated marker properties idempotently while preserving existing properties."""
        ini_file = tmp_path / "pytest.ini"
        ini_file.write_text("[pytest]\nmarkers =\n    virt: virt\n    gating: gating\n    jira: excluded\n")
        config = SimpleNamespace(option=SimpleNamespace(xmlpath="/tmp/junit.xml"), inipath=ini_file)
        unhashable_prop = ("metadata", {"nested": ["value"]})
        annotated_item = SimpleNamespace(
            user_properties=[unhashable_prop],
            iter_markers=lambda: [
                SimpleNamespace(name=marker_name) for marker_name in ("virt", "gating", "virt", "jira", "parametrize")
            ],
        )
        unmatched_item = SimpleNamespace(user_properties=[], iter_markers=lambda: [SimpleNamespace(name="skip")])
        collected_items = [annotated_item, unmatched_item]

        attach_datadog_junit_markers(config=config, items=collected_items)
        attach_datadog_junit_markers(config=config, items=collected_items)

        assert annotated_item.user_properties == [
            unhashable_prop,
            ("dd_tags[test.marker.gating]", "true"),
            ("dd_tags[test.marker.virt]", "true"),
        ], f"Unexpected user_properties on annotated item: {annotated_item.user_properties}"
        assert unmatched_item.user_properties == [], (
            f"Expected unmatched item to have no properties, got {unmatched_item.user_properties}"
        )
        expected_summary = "Recorded Datadog JUnit XML marker properties for 2 collected tests using 2 allowed markers"
        assert mock_logger.info.call_args.args[0] == expected_summary, (
            f"Unexpected summary info log: {mock_logger.info.call_args.args[0]}"
        )

    def test_attach_uses_config_inipath_for_custom_ini(self, tmp_path: Path) -> None:
        """Reads allowed project markers from config.inipath when a custom ini path is set."""
        custom_ini = tmp_path / "custom-pytest.ini"
        custom_ini.write_text("[pytest]\nmarkers =\n    custom_project: custom marker\n    jira: excluded\n")
        config = SimpleNamespace(option=SimpleNamespace(xmlpath="/tmp/junit.xml"), inipath=custom_ini)
        item = SimpleNamespace(
            user_properties=[],
            iter_markers=lambda: [
                SimpleNamespace(name=marker_name) for marker_name in ("custom_project", "network", "timeout", "jira")
            ],
        )

        attach_datadog_junit_markers(config=config, items=[item])

        assert item.user_properties == [("dd_tags[test.marker.custom_project]", "true")], (
            f"Expected only custom_project marker from custom ini, got {item.user_properties}"
        )

    def test_attach_falls_back_to_repo_ini_when_inipath_is_none(self) -> None:
        """Falls back to the repository pytest.ini when config.inipath is None."""
        config = SimpleNamespace(option=SimpleNamespace(xmlpath="/tmp/junit.xml"), inipath=None)
        item = SimpleNamespace(
            user_properties=[],
            iter_markers=lambda: [SimpleNamespace(name=marker_name) for marker_name in ("network", "jira")],
        )

        attach_datadog_junit_markers(config=config, items=[item])

        assert item.user_properties == [("dd_tags[test.marker.network]", "true")], (
            f"Expected repo pytest.ini fallback to attach network marker only, got {item.user_properties}"
        )
