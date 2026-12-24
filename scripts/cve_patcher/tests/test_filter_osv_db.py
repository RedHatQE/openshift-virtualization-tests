"""Unit tests for scripts.cve_patcher.filter_osv_db.

Co-authored-by: Gemini 4 Neon <noreply@google.com>
"""

from __future__ import annotations

from compression import zstd
from hashlib import sha256
from io import BytesIO
from json import dumps, loads
from logging import WARNING
from typing import TYPE_CHECKING
from unittest.mock import patch

from pytest import mark, raises

from scripts.cve_patcher.filter_osv_db import (
    INDEX_URL,
    OUTPUT_FILENAME,
    filter_pypi_database,
    is_high_or_critical_advisory,
    main,
)

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

    from pytest import LogCaptureFixture

MODULE = "scripts.cve_patcher.filter_osv_db"
BASE_URL = "https://renovatebot.github.io/osv-offline/v2/"
DB_FILENAME = "pypi.nedb.zst"

CVSS_V3_CRITICAL = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"  # 9.8
CVSS_V3_BOUNDARY = "CVSS:3.1/AV:N/AC:H/PR:N/UI:N/S:U/C:H/I:L/A:L"  # 7.0
CVSS_V3_MEDIUM = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:L/I:N/A:N"  # 5.3
CVSS_V4_HIGH = "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:N/VA:N/SC:N/SI:N/SA:N"  # 8.7
CVSS_V4_MEDIUM = "CVSS:4.0/AV:N/AC:L/AT:N/PR:L/UI:A/VC:L/VI:L/VA:N/SC:N/SI:N/SA:N"  # 4.8


class TestIsHighOrCriticalAdvisory:
    """Tests for severity and malware filtering in is_high_or_critical_advisory."""

    @mark.parametrize(
        argnames="advisory, expected",
        argvalues=[
            ({"id": "GHSA-v3-boundary", "severity": [{"type": "CVSS_V3", "score": CVSS_V3_BOUNDARY}]}, True),
            ({"id": "GHSA-v3-medium", "severity": [{"type": "CVSS_V3", "score": CVSS_V3_MEDIUM}]}, False),
            ({"id": "GHSA-v4-high", "severity": [{"type": "CVSS_V4", "score": CVSS_V4_HIGH}]}, True),
            (
                {
                    "id": "GHSA-v4-overrides-v3",
                    "severity": [
                        {"type": "CVSS_V3", "score": CVSS_V3_CRITICAL},
                        {"type": "CVSS_V4", "score": CVSS_V4_MEDIUM},
                    ],
                },
                False,
            ),
            ({"id": "MAL-2025-0001"}, True),
            (
                {
                    "id": "GHSA-withdrawn-critical",
                    "withdrawn": "2025-01-01T00:00:00Z",
                    "severity": [{"type": "CVSS_V3", "score": CVSS_V3_CRITICAL}],
                },
                False,
            ),
            ({"id": "MAL-2025-0002", "withdrawn": "2025-01-01T00:00:00Z"}, False),
            ({"id": "GHSA-fallback-high", "database_specific": {"severity": "HIGH"}}, True),
            ({"id": "GHSA-fallback-critical", "database_specific": {"severity": "CRITICAL"}}, True),
            ({"id": "GHSA-fallback-moderate", "database_specific": {"severity": "MODERATE"}}, False),
            ({"id": "GHSA-fallback-low", "database_specific": {"severity": "LOW"}}, False),
            ({"id": "GHSA-missing-severity", "severity": ["not-a-dict", {"type": "CVSS_V3", "score": 9.8}]}, False),
        ],
    )
    def test_advisory_classification(self, advisory: dict[str, Any], expected: bool) -> None:
        """Verify CVSS v3/v4, MAL-*, withdrawn, and fallback severity classification."""
        result = is_high_or_critical_advisory(advisory=advisory)
        assert result is expected, f"Expected {expected} for advisory {advisory['id']}, got {result}"

    def test_invalid_cvss_vector_logs_warning_and_falls_back(self, caplog: LogCaptureFixture) -> None:
        """Invalid CVSS vector logs a WARNING and falls back to database_specific.severity."""
        advisory = {
            "id": "GHSA-bad-vector",
            "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/INVALID"}],
            "database_specific": {"severity": "HIGH"},
        }
        with caplog.at_level(level=WARNING, logger=MODULE):
            result = is_high_or_critical_advisory(advisory=advisory)
        assert result is True, f"Expected fallback to keep advisory {advisory['id']}, got {result}"
        assert "Skipping invalid CVSS_V3 vector" in caplog.text, (
            f"Expected invalid CVSS warning in logs, got {caplog.text!r}"
        )


class TestFilterPypiDatabase:
    """Tests for downloading, verifying, filtering, and writing pypi.nedb."""

    def test_writes_filtered_output_and_returns_counts(self, tmp_path: Path) -> None:
        """Downloads manifest + multi-frame zstd, verifies SHA-256, preserves U+2028, and writes 0o644 pypi.nedb."""
        kept_high = {
            "id": "GHSA-high-u2028",
            "summary": "line\u2028separator",
            "severity": [{"type": "CVSS_V3", "score": CVSS_V3_CRITICAL}],
        }
        kept_mal = {"id": "MAL-2025-9999"}
        dropped_med = {"id": "GHSA-med", "severity": [{"type": "CVSS_V3", "score": CVSS_V3_MEDIUM}]}
        dropped_withdrawn = {"id": "MAL-2025-0000", "withdrawn": "2025-02-01T00:00:00Z"}

        frame_one = zstd.compress(
            data=f"{dumps(obj=kept_high, ensure_ascii=False)}\n\n{dumps(obj=dropped_med)}\n".encode()
        )
        frame_two = zstd.compress(data=f"{dumps(obj=kept_mal)}\n{dumps(obj=dropped_withdrawn)}\n".encode())
        compressed_payload = frame_one + frame_two
        manifest = {
            "baseUrl": BASE_URL,
            "ecosystems": {
                "PyPI": {"database": {"file": DB_FILENAME, "sha256": sha256(compressed_payload).hexdigest()}},
            },
        }
        responses = {INDEX_URL: dumps(obj=manifest).encode(), f"{BASE_URL}{DB_FILENAME}": compressed_payload}
        output_dir = tmp_path / "nested-out"

        with patch(target=f"{MODULE}.urlopen", side_effect=lambda url, **_kwargs: BytesIO(responses[url])):
            kept_count, dropped_count = filter_pypi_database(output_dir=output_dir)

        assert (kept_count, dropped_count) == (2, 2), f"Expected (2, 2), got {(kept_count, dropped_count)}"
        output_path = output_dir / OUTPUT_FILENAME
        assert output_path.exists(), f"Expected filtered database at {output_path}"
        actual_mode = output_path.stat().st_mode & 0o7777
        assert actual_mode == 0o644, f"Expected file mode 0o644, got {oct(actual_mode)}"
        assert output_dir.stat().st_mode & 0o777 == 0o755, (
            "Output directory must be world-traversable for container user"
        )
        written_records = [loads(line) for line in output_path.read_text(encoding="utf-8").split("\n") if line]
        assert written_records == [kept_high, kept_mal], f"Unexpected written records: {written_records}"

    @mark.parametrize(
        argnames="base_url, payload, sha_override, error_match",
        argvalues=[
            ("http://insecure.example.com/", b"", None, "Expected https URL"),
            (BASE_URL, b'{"id": "MAL-1"}\n', "0" * 64, "SHA-256 mismatch"),
            (BASE_URL, b"not-valid-json\n", None, "Expecting value"),
            (BASE_URL, b'{"id": "GHSA-low", "database_specific": {"severity": "LOW"}}\n', None, "retained 0 of 1"),
            (BASE_URL, b"", None, "retained 0 of 0"),
        ],
        ids=["non-https-url", "sha256-mismatch", "invalid-json", "zero-kept", "empty-db"],
    )
    def test_error_paths_raise_value_error_without_writing(
        self,
        tmp_path: Path,
        base_url: str,
        payload: bytes,
        sha_override: str | None,
        error_match: str,
    ) -> None:
        """Invalid URLs, checksum mismatches, corrupt JSON, and empty results fail without creating pypi.nedb."""
        compressed_payload = zstd.compress(data=payload)
        expected_sha = sha_override if sha_override is not None else sha256(compressed_payload).hexdigest()
        manifest = {
            "baseUrl": base_url,
            "ecosystems": {"PyPI": {"database": {"file": DB_FILENAME, "sha256": expected_sha}}},
        }
        responses = {INDEX_URL: dumps(obj=manifest).encode(), f"{base_url}{DB_FILENAME}": compressed_payload}

        with (
            patch(target=f"{MODULE}.urlopen", side_effect=lambda url, **_kwargs: BytesIO(responses[url])),
            raises(expected_exception=ValueError, match=error_match),
        ):
            filter_pypi_database(output_dir=tmp_path)

        output_path = tmp_path / OUTPUT_FILENAME
        assert not output_path.exists(), f"Unexpected output file written on failure: {output_path}"


def test_main_parses_output_dir(tmp_path: Path) -> None:
    """main() parses --output-dir and delegates to filter_pypi_database."""
    with patch(target=f"{MODULE}.filter_pypi_database", return_value=(1, 0)) as mock_filter:
        main(argv=["--output-dir", str(tmp_path)])
    mock_filter.assert_called_once_with(output_dir=tmp_path)
