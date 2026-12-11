"""Unit tests for utilities/storage.py"""

from __future__ import annotations

import importlib
import sys
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from requests import HTTPError

if TYPE_CHECKING:
    from pathlib import Path

# Other test modules (test_hco, test_ssp) mock utilities.storage in sys.modules.
# Clear the mock and reimport the real module to test actual behavior.
if "utilities.storage" in sys.modules:
    del sys.modules["utilities.storage"]

import utilities.storage

importlib.reload(utilities.storage)

from utilities.storage import construct_datavolume_source_dict, download_image_to_file


class TestConstructDatavolumeSourceDictHttp:
    @patch("utilities.storage.validate_file_exists_in_url")
    @patch("utilities.infra.url_excluded_from_validation", return_value=False)
    def test_http_source(self, mock_excluded, mock_validate):
        result = construct_datavolume_source_dict(source="http", url="https://example.com/image.qcow2")
        assert result == {"http": {"url": "https://example.com/image.qcow2"}}
        mock_validate.assert_called_once_with(url="https://example.com/image.qcow2")

    @patch("utilities.storage.validate_file_exists_in_url")
    @patch("utilities.infra.url_excluded_from_validation", return_value=True)
    def test_http_source_excluded_from_validation(self, mock_excluded, mock_validate):
        result = construct_datavolume_source_dict(source="http", url="https://internal.example.com/image.qcow2")
        assert result == {"http": {"url": "https://internal.example.com/image.qcow2"}}
        mock_validate.assert_not_called()

    @patch("utilities.storage.validate_file_exists_in_url")
    @patch("utilities.infra.url_excluded_from_validation", return_value=False)
    def test_http_source_with_secret(self, mock_excluded, mock_validate):
        result = construct_datavolume_source_dict(
            source="http",
            url="https://example.com/image.qcow2",
            secret_name="my-secret",
        )
        assert result == {"http": {"url": "https://example.com/image.qcow2", "secretRef": "my-secret"}}

    @patch("utilities.storage.validate_file_exists_in_url")
    @patch("utilities.infra.url_excluded_from_validation", return_value=False)
    def test_http_source_with_cert_configmap(self, mock_excluded, mock_validate):
        result = construct_datavolume_source_dict(
            source="http",
            url="https://example.com/image.qcow2",
            cert_configmap_name="my-cert-cm",
        )
        assert result == {"http": {"url": "https://example.com/image.qcow2", "certConfigMap": "my-cert-cm"}}

    @patch("utilities.storage.validate_file_exists_in_url")
    @patch("utilities.infra.url_excluded_from_validation", return_value=False)
    def test_http_source_with_secret_and_cert(self, mock_excluded, mock_validate):
        result = construct_datavolume_source_dict(
            source="http",
            url="https://example.com/image.qcow2",
            secret_name="my-secret",
            cert_configmap_name="my-cert-cm",
        )
        assert result == {
            "http": {"url": "https://example.com/image.qcow2", "secretRef": "my-secret", "certConfigMap": "my-cert-cm"}
        }


class TestConstructDatavolumeSourceDictRegistry:
    def test_registry_source(self):
        result = construct_datavolume_source_dict(source="registry", url="docker://registry.example.com/image:latest")
        assert result == {"registry": {"url": "docker://registry.example.com/image:latest"}}

    def test_registry_source_with_secret(self):
        result = construct_datavolume_source_dict(
            source="registry",
            url="docker://registry.example.com/image:latest",
            secret_name="registry-secret",
        )
        assert result == {
            "registry": {"url": "docker://registry.example.com/image:latest", "secretRef": "registry-secret"}
        }

    def test_registry_source_with_cert_configmap(self):
        result = construct_datavolume_source_dict(
            source="registry",
            url="docker://registry.example.com/image:latest",
            cert_configmap_name="registry-cert-cm",
        )
        assert result == {
            "registry": {"url": "docker://registry.example.com/image:latest", "certConfigMap": "registry-cert-cm"}
        }

    def test_registry_source_with_secret_and_cert(self):
        result = construct_datavolume_source_dict(
            source="registry",
            url="docker://registry.example.com/image:latest",
            secret_name="registry-secret",
            cert_configmap_name="registry-cert-cm",
        )
        assert result == {
            "registry": {
                "url": "docker://registry.example.com/image:latest",
                "secretRef": "registry-secret",
                "certConfigMap": "registry-cert-cm",
            }
        }

    @patch("utilities.storage.get_multiarch_cpu_arch", return_value="arm64")
    def test_registry_source_multiarch_with_cpu_arch(self, _mock_get_arch):
        result = construct_datavolume_source_dict(source="registry", url="docker://registry.example.com/image:latest")
        assert result == {
            "registry": {
                "url": "docker://registry.example.com/image:latest",
                "platform": {"architecture": "arm64"},
            }
        }

    @patch("utilities.storage.get_multiarch_cpu_arch", return_value=None)
    def test_registry_source_non_multiarch_no_platform(self, _mock_get_arch):
        result = construct_datavolume_source_dict(source="registry", url="docker://registry.example.com/image:latest")
        assert result == {"registry": {"url": "docker://registry.example.com/image:latest"}}
        assert "platform" not in result["registry"]


class TestConstructDatavolumeSourceDictPvc:
    def test_pvc_source_with_namespace(self):
        result = construct_datavolume_source_dict(
            source="pvc",
            source_pvc_name="my-pvc",
            source_pvc_namespace="my-namespace",
        )
        assert result == {"pvc": {"name": "my-pvc", "namespace": "my-namespace"}}

    def test_pvc_source_without_namespace(self):
        result = construct_datavolume_source_dict(source="pvc", source_pvc_name="my-pvc")
        assert result == {"pvc": {"name": "my-pvc"}}
        assert "namespace" not in result["pvc"]

    def test_pvc_source_with_empty_namespace(self):
        result = construct_datavolume_source_dict(
            source="pvc",
            source_pvc_name="my-pvc",
            source_pvc_namespace="",
        )
        assert result == {"pvc": {"name": "my-pvc", "namespace": ""}}


class TestConstructDatavolumeSourceDictBlank:
    def test_blank_source(self):
        result = construct_datavolume_source_dict(source="blank")
        assert result == {"blank": {}}


class TestConstructDatavolumeSourceDictUpload:
    def test_upload_source(self):
        result = construct_datavolume_source_dict(source="upload")
        assert result == {"upload": {}}


class TestConstructDatavolumeSourceDictUnsupported:
    def test_unsupported_source_raises_value_error(self):
        with pytest.raises(ValueError, match="Unsupported source type: ftp"):
            construct_datavolume_source_dict(source="ftp")


class TestDownloadImageToFile:
    @patch("utilities.storage.requests.get")
    def test_successful_download_returns_true(self, mock_get: MagicMock, tmp_path: Path) -> None:
        dest = str(tmp_path / "image.qcow2")
        mock_resp = MagicMock()
        mock_resp.iter_content.return_value = [b"chunk1", b"chunk2"]
        mock_get.return_value.__enter__.return_value = mock_resp

        assert download_image_to_file(url="http://example.com/image.qcow2", dest=dest) is True, (
            "download_image_to_file should return True on success"
        )
        assert open(dest, "rb").read() == b"chunk1chunk2", "file should contain concatenated response chunks"

    @patch("utilities.storage.requests.get")
    def test_http_error_propagates(self, mock_get: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = HTTPError("503")
        mock_get.return_value.__enter__.return_value = mock_resp

        with pytest.raises(HTTPError):
            download_image_to_file(url="http://example.com/image.qcow2", dest="/dev/null")
