"""Unit tests for utilities.registry and libs.vm.factory.fedora_image."""

import json
import logging
from collections.abc import Generator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException
from kubernetes.dynamic.exceptions import ForbiddenError, NotFoundError, ResourceNotFoundError
from pytest_testconfig import config as py_config
from timeout_sampler import TimeoutExpiredError

from libs.vm import factory as factory_module
from utilities import constants as constants_module
from utilities import registry as registry_module
from utilities.constants.architecture import AMD_64, ARM_64, LINUX_AMD_64
from utilities.constants.images import ArchImages
from utilities.constants.namespaces import NamespacesNames
from utilities.unittests.sampler_utils import retry_timeout_init, short_timeout_init

INTERNAL_IMAGE_REF = "image-registry.openshift-image-registry.svc:5000/cnv-qe-images/qe-cnv-tests-fedora@sha256:abc123"
EXTERNAL_IMAGE = "quay.io/openshift-cnv/qe-cnv-tests-fedora:43"
EXPECTED_TAG_NAME = "qe-cnv-tests-fedora:43"


@pytest.fixture(autouse=True)
def clear_registry_caches() -> Generator[None]:
    """Clear registry function caches before and after each test to prevent cross-test leakage."""
    registry_module.get_oc_image_info.cache_clear()
    registry_module.get_internal_registry_image.cache_clear()
    registry_module.resolve_container_image.cache_clear()
    yield
    registry_module.get_oc_image_info.cache_clear()
    registry_module.get_internal_registry_image.cache_clear()
    registry_module.resolve_container_image.cache_clear()


@pytest.fixture(autouse=True)
def capture_registry_logs(caplog: pytest.LogCaptureFixture) -> Generator[None]:
    """Attach caplog handler to utilities.registry.LOGGER despite conftest.py's mock_logger."""
    with (
        patch.object(target=registry_module.LOGGER, attribute="handlers", new=[caplog.handler]),
        patch.object(target=registry_module.LOGGER, attribute="level", new=logging.DEBUG),
    ):
        yield


class _RaisingInstanceImageStreamTag:
    """Test double whose ``instance`` property raises a configured exception."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    @property
    def instance(self) -> Any:
        raise self._error


class TestNamespacesNames:
    """Test namespace constants used by internal registry resolution."""

    def test_cnv_qe_images_namespace_value(self) -> None:
        """Verify CNV_QE_IMAGES constant matches the mirrored images namespace name."""
        assert NamespacesNames.CNV_QE_IMAGES == "cnv-qe-images", (
            f"Expected NamespacesNames.CNV_QE_IMAGES to be 'cnv-qe-images', got {NamespacesNames.CNV_QE_IMAGES!r}"
        )


class TestGetInternalRegistryImage:
    """Test cases for get_internal_registry_image."""

    @staticmethod
    def _make_istag(image_data: dict[str, Any] | None) -> MagicMock:
        mock_istag_instance = MagicMock()
        mock_istag_instance.image = image_data
        mock_istag = MagicMock()
        mock_istag.instance = mock_istag_instance
        return mock_istag

    @pytest.mark.parametrize(
        argnames=("image", "architecture", "image_arch"),
        argvalues=[
            pytest.param(EXTERNAL_IMAGE, AMD_64, AMD_64, id="matching_arch"),
            pytest.param(f"docker://{EXTERNAL_IMAGE}", AMD_64, AMD_64, id="docker_prefix_stripped"),
            pytest.param(EXTERNAL_IMAGE, LINUX_AMD_64, AMD_64, id="platform_prefix_arch"),
            pytest.param(EXTERNAL_IMAGE, f"linux/{ARM_64}/v8", ARM_64, id="three_part_oci_platform"),
            pytest.param(EXTERNAL_IMAGE, None, AMD_64, id="no_arch_requested"),
        ],
    )
    def test_returns_internal_image_reference_on_match(
        self,
        image: str,
        architecture: str | None,
        image_arch: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Return dockerImageReference when ImageStreamTag exists and matches architecture."""
        mock_client = MagicMock()
        mock_istag = self._make_istag(
            image_data={
                "dockerImageReference": INTERNAL_IMAGE_REF,
                "dockerImageMetadata": {"Architecture": image_arch},
            }
        )

        with patch.object(
            target=registry_module,
            attribute="ImageStreamTag",
            return_value=mock_istag,
        ) as mock_istag_cls:
            resolved_image = registry_module.get_internal_registry_image(
                image=image,
                client=mock_client,
                architecture=architecture,
            )

        assert resolved_image == INTERNAL_IMAGE_REF, (
            f"Expected internal registry reference {INTERNAL_IMAGE_REF}, got {resolved_image}"
        )
        assert any(
            record.levelno == logging.INFO and INTERNAL_IMAGE_REF in record.message for record in caplog.records
        ), f"Expected INFO log containing {INTERNAL_IMAGE_REF}, got records: {caplog.records}"
        mock_istag_cls.assert_called_once_with(
            client=mock_client,
            name=EXPECTED_TAG_NAME,
            namespace=NamespacesNames.CNV_QE_IMAGES,
            ensure_exists=True,
        )

    @pytest.mark.parametrize(
        argnames=("metadata", "manifests", "requested_arch"),
        argvalues=[
            pytest.param(
                {"Architecture": AMD_64},
                [{"architecture": AMD_64}, {"architecture": ARM_64}],
                ARM_64,
                id="manifests_override_different_metadata_arch",
            ),
            pytest.param(
                None,
                [{"architecture": AMD_64}, {"architecture": ARM_64}],
                ARM_64,
                id="manifests_hit_without_metadata",
            ),
            pytest.param(
                {"Architecture": ARM_64},
                [{"digest": "sha256:noarch"}],
                ARM_64,
                id="manifests_without_architecture_entries_fall_through_to_matching_metadata",
            ),
            pytest.param(
                None,
                [{"digest": "sha256:noarch"}],
                ARM_64,
                id="manifests_without_architecture_entries_and_no_metadata_pass_through",
            ),
        ],
    )
    def test_multiarch_manifests_hit(
        self,
        metadata: dict[str, Any] | None,
        manifests: list[dict[str, Any]],
        requested_arch: str,
    ) -> None:
        """Return internal reference when multi-arch dockerImageManifests includes requested architecture."""
        mock_client = MagicMock()
        mock_istag = self._make_istag(
            image_data={
                "dockerImageReference": INTERNAL_IMAGE_REF,
                "dockerImageMetadata": metadata,
                "dockerImageManifests": manifests,
            }
        )

        with patch.object(target=registry_module, attribute="ImageStreamTag", return_value=mock_istag):
            resolved_image = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=requested_arch,
            )

        assert resolved_image == INTERNAL_IMAGE_REF, (
            f"Expected multi-arch hit to return {INTERNAL_IMAGE_REF}, got {resolved_image}"
        )

    @pytest.mark.parametrize(
        argnames=("metadata", "manifests"),
        argvalues=[
            pytest.param(None, [{"architecture": AMD_64}], id="manifest_arch_miss"),
            pytest.param(
                {"Architecture": AMD_64},
                [{"digest": "sha256:noarch"}],
                id="manifests_without_architecture_entries_fall_through_to_mismatched_metadata",
            ),
        ],
    )
    def test_multiarch_manifests_miss_logs_warning_and_returns_none(
        self,
        metadata: dict[str, Any] | None,
        manifests: list[dict[str, Any]],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Log WARNING and return None when requested arch is missing from manifests or fallback metadata."""
        mock_client = MagicMock()
        mock_istag = self._make_istag(
            image_data={
                "dockerImageReference": INTERNAL_IMAGE_REF,
                "dockerImageMetadata": metadata,
                "dockerImageManifests": manifests,
            }
        )

        with patch.object(target=registry_module, attribute="ImageStreamTag", return_value=mock_istag):
            resolved_image = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=ARM_64,
            )

        assert resolved_image is None, (
            f"Expected None when requested arch {ARM_64} is absent from manifests, got {resolved_image}"
        )
        assert any(record.levelno == logging.WARNING for record in caplog.records), (
            f"Expected a WARNING log on manifest architecture miss, got records: {caplog.records}"
        )

    @pytest.mark.parametrize(
        argnames=("metadata_arch", "expected_result", "expect_warning"),
        argvalues=[
            pytest.param(ARM_64, INTERNAL_IMAGE_REF, False, id="matching_metadata_arch"),
            pytest.param(AMD_64, None, True, id="mismatched_metadata_arch"),
        ],
    )
    def test_manifests_without_architecture_fall_through_to_metadata_validation(
        self,
        metadata_arch: str,
        expected_result: str | None,
        expect_warning: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Fall through to dockerImageMetadata.Architecture when dockerImageManifests entries lack architecture."""
        mock_client = MagicMock()
        mock_istag = self._make_istag(
            image_data={
                "dockerImageReference": INTERNAL_IMAGE_REF,
                "dockerImageMetadata": {"Architecture": metadata_arch},
                "dockerImageManifests": [{}],
            }
        )

        with patch.object(target=registry_module, attribute="ImageStreamTag", return_value=mock_istag):
            resolved_image = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=ARM_64,
            )

        assert resolved_image == expected_result, (
            f"Expected {expected_result!r} for metadata arch {metadata_arch} and requested {ARM_64}, "
            f"got {resolved_image!r}"
        )
        has_warning = any(record.levelno == logging.WARNING for record in caplog.records)
        assert has_warning is expect_warning, (
            f"Expected warning={expect_warning} for metadata arch {metadata_arch}, got records: {caplog.records}"
        )

    @pytest.mark.parametrize(
        argnames="image_metadata",
        argvalues=[
            pytest.param({}, id="empty_metadata"),
            pytest.param({"Architecture": ""}, id="empty_architecture"),
            pytest.param(None, id="none_metadata"),
            pytest.param({"Architecture": "unknown"}, id="sentinel_unknown"),
            pytest.param({"Architecture": "multiple"}, id="sentinel_multiple"),
            pytest.param({"Architecture": "all"}, id="sentinel_all"),
        ],
    )
    def test_empty_metadata_and_arch_agnostic_sentinels_pass_through(
        self,
        image_metadata: dict[str, Any] | None,
    ) -> None:
        """Pass through when dockerImageMetadata is absent/empty or reports an arch-agnostic sentinel."""
        mock_client = MagicMock()
        mock_istag = self._make_istag(
            image_data={
                "dockerImageReference": INTERNAL_IMAGE_REF,
                "dockerImageMetadata": image_metadata,
            }
        )

        with patch.object(target=registry_module, attribute="ImageStreamTag", return_value=mock_istag):
            resolved_image = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=ARM_64,
            )

        assert resolved_image == INTERNAL_IMAGE_REF, (
            f"Expected pass-through returning {INTERNAL_IMAGE_REF} for metadata {image_metadata!r}, "
            f"got {resolved_image}"
        )

    @pytest.mark.parametrize(
        argnames="requested_arch",
        argvalues=[
            pytest.param(ARM_64, id="plain_arm64"),
            pytest.param(f"linux/{ARM_64}", id="platform_linux_arm64"),
            pytest.param(f"linux/{ARM_64}/v8", id="oci_linux_arm64_v8"),
        ],
    )
    def test_single_arch_mismatch_logs_warning_and_returns_none(
        self,
        requested_arch: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Log WARNING and return None when single-arch ImageStreamTag does not match requested architecture."""
        mock_client = MagicMock()
        mock_istag = self._make_istag(
            image_data={
                "dockerImageReference": INTERNAL_IMAGE_REF,
                "dockerImageMetadata": {"Architecture": AMD_64},
            }
        )

        with patch.object(target=registry_module, attribute="ImageStreamTag", return_value=mock_istag):
            resolved_image = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=requested_arch,
            )

        assert resolved_image is None, (
            f"Expected None on architecture mismatch ({AMD_64} vs {requested_arch}), got {resolved_image}"
        )
        assert any(record.levelno == logging.WARNING for record in caplog.records), (
            f"Expected a WARNING log on architecture mismatch, got records: {caplog.records}"
        )

    @pytest.mark.parametrize(
        argnames=("error", "raise_on_instance"),
        argvalues=[
            pytest.param(ResourceNotFoundError("istag missing"), False, id="resource_not_found_on_init"),
            pytest.param(NotFoundError(ApiException(status=404, reason="Not Found")), False, id="not_found_on_init"),
            pytest.param(NotImplementedError("unsupported"), False, id="not_implemented_on_init"),
            pytest.param(ForbiddenError(ApiException(status=403, reason="Forbidden")), False, id="forbidden_on_init"),
            pytest.param(ResourceNotFoundError("istag missing"), True, id="resource_not_found_on_instance"),
            pytest.param(
                NotFoundError(ApiException(status=404, reason="Not Found")),
                True,
                id="not_found_on_instance",
            ),
            pytest.param(NotImplementedError("unsupported"), True, id="not_implemented_on_instance"),
            pytest.param(
                ForbiddenError(ApiException(status=403, reason="Forbidden")),
                True,
                id="forbidden_on_instance",
            ),
        ],
    )
    def test_istag_lookup_exceptions_log_warning_and_return_none(
        self,
        error: Exception,
        raise_on_instance: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Log WARNING and return None when ImageStreamTag lookup or .instance raises expected K8s errors."""
        mock_client = MagicMock()
        patch_kwargs: dict[str, Any] = (
            {"return_value": _RaisingInstanceImageStreamTag(error=error)}
            if raise_on_instance
            else {"side_effect": error}
        )

        with patch.object(target=registry_module, attribute="ImageStreamTag", **patch_kwargs):
            resolved_image = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=AMD_64,
            )

        assert resolved_image is None, (
            f"Expected None when ImageStreamTag raised {type(error).__name__}, got {resolved_image}"
        )
        assert any(record.levelno == logging.WARNING for record in caplog.records), (
            f"Expected a WARNING log for {type(error).__name__}, got records: {caplog.records}"
        )

    @pytest.mark.parametrize(
        argnames="image_data",
        argvalues=[
            pytest.param(None, id="istag_image_is_none"),
            pytest.param({}, id="missing_docker_image_reference"),
            pytest.param({"dockerImageReference": ""}, id="empty_docker_image_reference"),
            pytest.param({"dockerImageReference": None}, id="none_docker_image_reference"),
        ],
    )
    def test_missing_or_empty_docker_image_reference_logs_warning_and_returns_none(
        self,
        image_data: dict[str, Any] | None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Log WARNING and return None when ImageStreamTag image data lacks dockerImageReference."""
        mock_client = MagicMock()
        mock_istag = self._make_istag(image_data=image_data)

        with patch.object(target=registry_module, attribute="ImageStreamTag", return_value=mock_istag):
            resolved_image = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=AMD_64,
            )

        assert resolved_image is None, f"Expected None when image_data is {image_data!r}, got {resolved_image}"
        assert any(record.levelno == logging.WARNING for record in caplog.records), (
            f"Expected a WARNING log for missing dockerImageReference, got records: {caplog.records}"
        )

    @pytest.mark.parametrize(
        argnames="invalid_image",
        argvalues=[
            pytest.param("quay.io/org/repo@sha256:abc", id="digest_pinned"),
            pytest.param("docker://quay.io/org/repo@sha256:abc", id="docker_prefixed_digest_pinned"),
            pytest.param("quay.io/org/repo", id="untagged"),
            pytest.param(":43", id="missing_repo_name"),
            pytest.param("quay.io/org/repo:", id="empty_tag"),
            pytest.param("quay.io/org/repo:a:b", id="extra_colon_in_tag"),
        ],
    )
    def test_invalid_or_digest_pinned_image_skips_lookup_and_logs_warning(
        self,
        invalid_image: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Log WARNING and return None without calling ImageStreamTag for digest-pinned, untagged, or malformed refs."""
        mock_client = MagicMock()

        with patch.object(target=registry_module, attribute="ImageStreamTag") as mock_istag_cls:
            resolved_image = registry_module.get_internal_registry_image(
                image=invalid_image,
                client=mock_client,
                architecture=AMD_64,
            )

        assert resolved_image is None, f"Expected None for invalid image {invalid_image!r}, got {resolved_image}"
        mock_istag_cls.assert_not_called()
        assert any(record.levelno == logging.WARNING for record in caplog.records), (
            f"Expected a WARNING log for invalid image {invalid_image!r}, got records: {caplog.records}"
        )

    def test_memoizes_repeated_calls_with_same_arguments(self) -> None:
        """Instantiate ImageStreamTag only once across repeated calls with identical arguments."""
        mock_client = MagicMock()
        mock_istag = self._make_istag(
            image_data={
                "dockerImageReference": INTERNAL_IMAGE_REF,
                "dockerImageMetadata": {"Architecture": AMD_64},
            }
        )

        with patch.object(
            target=registry_module,
            attribute="ImageStreamTag",
            return_value=mock_istag,
        ) as mock_istag_cls:
            first_result = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=AMD_64,
            )
            second_result = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=AMD_64,
            )

        assert first_result == INTERNAL_IMAGE_REF, (
            f"Expected first call to return {INTERNAL_IMAGE_REF}, got {first_result}"
        )
        assert second_result == first_result, (
            f"Expected cached second call to match first result {first_result}, got {second_result}"
        )
        mock_istag_cls.assert_called_once_with(
            client=mock_client,
            name=EXPECTED_TAG_NAME,
            namespace=NamespacesNames.CNV_QE_IMAGES,
            ensure_exists=True,
        )

    def test_forwards_custom_namespace_to_imagestreamtag(self) -> None:
        """Forward a non-default namespace argument to ImageStreamTag."""
        mock_client = MagicMock()
        custom_namespace = "custom-images-ns"
        mock_istag = self._make_istag(
            image_data={
                "dockerImageReference": INTERNAL_IMAGE_REF,
                "dockerImageMetadata": {"Architecture": AMD_64},
            }
        )

        with patch.object(
            target=registry_module,
            attribute="ImageStreamTag",
            return_value=mock_istag,
        ) as mock_istag_cls:
            resolved_image = registry_module.get_internal_registry_image(
                image=EXTERNAL_IMAGE,
                client=mock_client,
                architecture=AMD_64,
                namespace=custom_namespace,
            )

        assert resolved_image == INTERNAL_IMAGE_REF, (
            f"Expected internal reference {INTERNAL_IMAGE_REF}, got {resolved_image}"
        )
        mock_istag_cls.assert_called_once_with(
            client=mock_client,
            name=EXPECTED_TAG_NAME,
            namespace=custom_namespace,
            ensure_exists=True,
        )


class TestGetOcImageInfo:
    """Test cases for get_oc_image_info."""

    IMAGE_INFO = {"name": "quay.io/test/image", "digest": "sha256:abc123"}

    @pytest.mark.parametrize(
        argnames=("pull_secret", "expected_extra_args"),
        argvalues=[
            pytest.param(None, [], id="without_pull_secret"),
            pytest.param(
                "/tmp/pull-secret.json",
                ["--registry-config=/tmp/pull-secret.json"],
                id="with_pull_secret",
            ),
        ],
    )
    def test_returns_parsed_json(self, pull_secret: str | None, expected_extra_args: list[str]) -> None:
        """Return parsed JSON output and include --registry-config when pull_secret is provided."""
        with patch.object(
            target=registry_module,
            attribute="run_command",
            return_value=(True, json.dumps(self.IMAGE_INFO), ""),
        ) as mock_run_command:
            result = registry_module.get_oc_image_info(image="quay.io/test/image", pull_secret=pull_secret)

        assert result == self.IMAGE_INFO, f"Expected parsed image info {self.IMAGE_INFO}, got {result}"
        mock_run_command.assert_called_once_with(
            command=[
                "oc",
                "image",
                "-o",
                "json",
                "info",
                "quay.io/test/image",
                "--filter-by-os",
                LINUX_AMD_64,
                *expected_extra_args,
            ],
            check=False,
            verify_stderr=False,
        )

    def test_stderr_warning_does_not_discard_valid_json(self) -> None:
        """Preserve parsed JSON even when oc writes non-fatal warnings to stderr."""
        with patch.object(
            target=registry_module,
            attribute="run_command",
            return_value=(True, json.dumps(self.IMAGE_INFO), "warning on stderr"),
        ):
            result = registry_module.get_oc_image_info(image="quay.io/test/image")

        assert result == self.IMAGE_INFO, f"Valid JSON discarded due to stderr warning; got {result}"

    def test_retries_transient_failure_then_succeeds(self) -> None:
        """Retry transient oc failures until a valid JSON response is returned."""
        with (
            patch.object(
                target=registry_module,
                attribute="run_command",
                side_effect=[(False, "", "503 Service Unavailable"), (True, json.dumps(self.IMAGE_INFO), "")],
            ) as mock_run_command,
            patch.object(target=registry_module.TimeoutSampler, attribute="__init__", new=retry_timeout_init),
        ):
            result = registry_module.get_oc_image_info(image="quay.io/test/image")

        assert result == self.IMAGE_INFO, f"Transient failure was not retried; got {result}"
        assert mock_run_command.call_count == 2, (
            f"Expected 2 attempts before success, got {mock_run_command.call_count}"
        )

    def test_accepts_empty_dict_sample(self) -> None:
        """Accept an empty JSON object without retrying."""
        with patch.object(
            target=registry_module,
            attribute="run_command",
            return_value=(True, "{}", ""),
        ) as mock_run_command:
            result = registry_module.get_oc_image_info(image="quay.io/test/image")

        assert result == {}, f"Expected empty dict to be accepted as a valid sample, got {result}"
        assert mock_run_command.call_count == 1, (
            f"Empty JSON object should not trigger a retry, got {mock_run_command.call_count} calls"
        )

    def test_retries_unparseable_output_then_succeeds(self) -> None:
        """Retry JSON decode failures until valid JSON is returned."""
        with (
            patch.object(
                target=registry_module,
                attribute="run_command",
                side_effect=[(True, "not json", ""), (True, json.dumps(self.IMAGE_INFO), "")],
            ) as mock_run_command,
            patch.object(target=registry_module.TimeoutSampler, attribute="__init__", new=retry_timeout_init),
        ):
            result = registry_module.get_oc_image_info(image="quay.io/test/image")

        assert result == self.IMAGE_INFO, f"Unparseable output was not retried; got {result}"
        assert mock_run_command.call_count == 2, (
            f"Expected 2 attempts after unparseable output, got {mock_run_command.call_count}"
        )

    @pytest.mark.parametrize(
        argnames=("run_result", "expected_detail"),
        argvalues=[
            pytest.param((True, "not json", ""), "unparseable output: not json", id="unparseable_output"),
            pytest.param((False, "", "503 Service Unavailable"), "503 Service Unavailable", id="command_error"),
        ],
    )
    def test_timeout_logs_last_error(
        self,
        run_result: tuple[bool, str, str],
        expected_detail: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Log diagnostic last-error context when polling times out."""
        with (
            patch.object(
                target=registry_module,
                attribute="run_command",
                return_value=run_result,
            ),
            patch.object(target=registry_module.TimeoutSampler, attribute="__init__", new=short_timeout_init),
        ):
            with pytest.raises(TimeoutExpiredError):
                registry_module.get_oc_image_info(image="quay.io/test/image")

        error_logs = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
        assert any("last error:" in msg and expected_detail in msg for msg in error_logs), (
            f"Expected timeout error log containing {expected_detail!r}, got {error_logs}"
        )

    def test_caches_successful_result(self) -> None:
        """Memoize successful image info lookups across repeated calls."""
        with patch.object(
            target=registry_module,
            attribute="run_command",
            return_value=(True, json.dumps(self.IMAGE_INFO), ""),
        ) as mock_run_command:
            first_result = registry_module.get_oc_image_info(image="quay.io/test/image")
            second_result = registry_module.get_oc_image_info(image="quay.io/test/image")

        assert first_result == second_result == self.IMAGE_INFO, (
            f"Cached result {second_result} differs from direct result {first_result}"
        )
        assert mock_run_command.call_count == 1, (
            f"Repeated call should hit cache instead of running oc again; got {mock_run_command.call_count} calls"
        )


class TestResolveContainerImage:
    """Test cases for resolve_container_image."""

    def test_returns_internal_registry_image_without_external_fallback(self) -> None:
        """Return internal registry ref directly without generating pull secret or calling get_oc_image_info."""
        mock_client = MagicMock()

        with (
            patch.object(
                target=registry_module,
                attribute="get_internal_registry_image",
                return_value=INTERNAL_IMAGE_REF,
            ) as mock_internal_lookup,
            patch.object(
                target=registry_module.utilities.infra,
                attribute="generate_openshift_pull_secret_file",
            ) as mock_pull_secret,
            patch.object(
                target=registry_module,
                attribute="get_oc_image_info",
            ) as mock_oc_image_info,
        ):
            resolved_image = registry_module.resolve_container_image(
                image=EXTERNAL_IMAGE,
                architecture=AMD_64,
                client=mock_client,
            )

        assert resolved_image == INTERNAL_IMAGE_REF, (
            f"Expected internal registry image {INTERNAL_IMAGE_REF}, got {resolved_image}"
        )
        mock_internal_lookup.assert_called_once_with(
            image=EXTERNAL_IMAGE,
            client=mock_client,
            architecture=AMD_64,
        )
        mock_pull_secret.assert_not_called()
        mock_oc_image_info.assert_not_called()

    def test_falls_back_to_external_digest_when_internal_unavailable(self) -> None:
        """Fall back to pull secret and get_oc_image_info when internal registry lookup returns None."""
        mock_client = MagicMock()
        pull_secret_path = "/tmp/pull-secret.json"
        image_digest = "sha256:quay456"

        with (
            patch.object(
                target=registry_module,
                attribute="get_internal_registry_image",
                return_value=None,
            ) as mock_internal_lookup,
            patch.object(
                target=registry_module.utilities.infra,
                attribute="generate_openshift_pull_secret_file",
                return_value=pull_secret_path,
            ) as mock_pull_secret,
            patch.object(
                target=registry_module,
                attribute="get_oc_image_info",
                return_value={"digest": image_digest},
            ) as mock_oc_image_info,
        ):
            resolved_image = registry_module.resolve_container_image(
                image=EXTERNAL_IMAGE,
                architecture=ARM_64,
                client=mock_client,
            )

        expected_image = f"{EXTERNAL_IMAGE}@{image_digest}"
        assert resolved_image == expected_image, (
            f"Expected digest-pinned fallback image {expected_image}, got {resolved_image}"
        )
        mock_internal_lookup.assert_called_once_with(
            image=EXTERNAL_IMAGE,
            client=mock_client,
            architecture=ARM_64,
        )
        mock_pull_secret.assert_called_once_with()
        mock_oc_image_info.assert_called_once_with(
            image=EXTERNAL_IMAGE,
            pull_secret=pull_secret_path,
            architecture=ARM_64,
        )

    def test_returns_digest_pinned_image_unchanged_without_lookups(self) -> None:
        """Return an already digest-pinned image without internal lookup or external image-info fallback."""
        mock_client = MagicMock()
        digest_pinned_image = "quay.io/org/repo@sha256:abc"

        with (
            patch.object(
                target=registry_module,
                attribute="get_internal_registry_image",
            ) as mock_internal_lookup,
            patch.object(
                target=registry_module.utilities.infra,
                attribute="generate_openshift_pull_secret_file",
            ) as mock_pull_secret,
            patch.object(
                target=registry_module,
                attribute="get_oc_image_info",
            ) as mock_oc_image_info,
        ):
            resolved_image = registry_module.resolve_container_image(
                image=digest_pinned_image,
                architecture=AMD_64,
                client=mock_client,
            )

        assert resolved_image == digest_pinned_image, (
            f"Expected digest-pinned image {digest_pinned_image}, got {resolved_image}"
        )
        mock_internal_lookup.assert_not_called()
        mock_pull_secret.assert_not_called()
        mock_oc_image_info.assert_not_called()

    def test_strips_docker_prefix_for_internal_lookup_and_external_fallback(self) -> None:
        """Normalize a docker:// image before lookup and preserve the stripped reference in the result."""
        mock_client = MagicMock()
        docker_image = "docker://quay.io/org/repo:tag"
        stripped_image = "quay.io/org/repo:tag"
        pull_secret_path = "/tmp/pull-secret.json"
        image_digest = "sha256:quay456"

        with (
            patch.object(
                target=registry_module,
                attribute="get_internal_registry_image",
                return_value=None,
            ) as mock_internal_lookup,
            patch.object(
                target=registry_module.utilities.infra,
                attribute="generate_openshift_pull_secret_file",
                return_value=pull_secret_path,
            ) as mock_pull_secret,
            patch.object(
                target=registry_module,
                attribute="get_oc_image_info",
                return_value={"digest": image_digest},
            ) as mock_oc_image_info,
        ):
            resolved_image = registry_module.resolve_container_image(
                image=docker_image,
                architecture=ARM_64,
                client=mock_client,
            )

        expected_image = f"{stripped_image}@{image_digest}"
        assert resolved_image == expected_image, (
            f"Expected normalized digest-pinned image {expected_image}, got {resolved_image}"
        )
        mock_internal_lookup.assert_called_once_with(
            image=stripped_image,
            client=mock_client,
            architecture=ARM_64,
        )
        mock_pull_secret.assert_called_once_with()
        mock_oc_image_info.assert_called_once_with(
            image=stripped_image,
            pull_secret=pull_secret_path,
            architecture=ARM_64,
        )

    def test_raises_contextual_value_error_when_image_info_lacks_digest(self) -> None:
        """Raise a contextual ValueError naming the image when image info has no digest."""
        mock_client = MagicMock()
        pull_secret_path = "/tmp/pull-secret.json"

        with (
            patch.object(
                target=registry_module,
                attribute="get_internal_registry_image",
                return_value=None,
            ),
            patch.object(
                target=registry_module.utilities.infra,
                attribute="generate_openshift_pull_secret_file",
                return_value=pull_secret_path,
            ),
            patch.object(
                target=registry_module,
                attribute="get_oc_image_info",
                return_value={},
            ),
        ):
            with pytest.raises(ValueError) as exc_info:
                registry_module.resolve_container_image(
                    image=EXTERNAL_IMAGE,
                    architecture=AMD_64,
                    client=mock_client,
                )

        error_message = str(exc_info.value)
        assert EXTERNAL_IMAGE in error_message, f"Expected error to name image {EXTERNAL_IMAGE}, got: {error_message}"
        assert "digest" in error_message.lower(), f"Expected error to mention the missing digest, got: {error_message}"

    def test_memoizes_repeated_calls_with_same_arguments(self) -> None:
        """Call get_internal_registry_image only once across repeated calls with identical arguments."""
        mock_client = MagicMock()

        with patch.object(
            target=registry_module,
            attribute="get_internal_registry_image",
            return_value=INTERNAL_IMAGE_REF,
        ) as mock_internal_lookup:
            first_result = registry_module.resolve_container_image(
                image=EXTERNAL_IMAGE,
                architecture=AMD_64,
                client=mock_client,
            )
            second_result = registry_module.resolve_container_image(
                image=EXTERNAL_IMAGE,
                architecture=AMD_64,
                client=mock_client,
            )

        assert first_result == INTERNAL_IMAGE_REF, (
            f"Expected first call to return {INTERNAL_IMAGE_REF}, got {first_result}"
        )
        assert second_result == first_result, (
            f"Expected cached second call to return {first_result}, got {second_result}"
        )
        mock_internal_lookup.assert_called_once_with(
            image=EXTERNAL_IMAGE,
            client=mock_client,
            architecture=AMD_64,
        )


class TestFedoraImage:
    """Test cases for libs.vm.factory.fedora_image."""

    @pytest.mark.parametrize(
        argnames=("arch", "configured_cpu_arch", "expected_image", "expected_architecture"),
        argvalues=[
            pytest.param(
                None,
                AMD_64,
                constants_module.Images.Fedora.FEDORA_CONTAINER_IMAGE,
                AMD_64,
                id="default_arch_uses_py_config_cpu_arch",
            ),
            pytest.param(
                AMD_64,
                ARM_64,
                ArchImages.AMD64.Fedora.FEDORA_CONTAINER_IMAGE,
                AMD_64,
                id="explicit_amd64",
            ),
            pytest.param(
                ARM_64,
                AMD_64,
                ArchImages.ARM64.Fedora.FEDORA_CONTAINER_IMAGE,
                ARM_64,
                id="explicit_arm64",
            ),
        ],
    )
    def test_fedora_image_delegates_to_resolve_container_image(
        self,
        arch: str | None,
        configured_cpu_arch: str,
        expected_image: str,
        expected_architecture: str,
    ) -> None:
        """Delegate Fedora container image resolution to resolve_container_image with mandatory client."""
        mock_client = MagicMock()

        with (
            patch.dict(in_dict=py_config, values={"cpu_arch": configured_cpu_arch}),
            patch.object(
                target=factory_module,
                attribute="resolve_container_image",
                return_value=INTERNAL_IMAGE_REF,
            ) as mock_resolve_image,
        ):
            resolved_image = factory_module.fedora_image(client=mock_client, arch=arch)

        assert resolved_image == INTERNAL_IMAGE_REF, (
            f"Expected fedora_image to return {INTERNAL_IMAGE_REF}, got {resolved_image}"
        )
        mock_resolve_image.assert_called_once_with(
            image=expected_image,
            architecture=expected_architecture,
            client=mock_client,
        )
