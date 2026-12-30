"""Download and filter the osv-offline PyPI database to High/Critical advisories.

Co-authored-by: Gemini 4 Neon <noreply@google.com>
"""

from __future__ import annotations

from argparse import ArgumentParser
from compression import zstd
from hashlib import sha256
from io import BytesIO
from json import loads
from logging import INFO, basicConfig, getLogger
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin
from urllib.request import urlopen

from cvss import CVSS3, CVSS4
from cvss.exceptions import CVSSError

if TYPE_CHECKING:
    from typing import Any

LOGGER = getLogger(name=__name__)

INDEX_URL = "https://renovatebot.github.io/osv-offline/v2/index.json"
MIN_CVSS = 7.0
HIGH_SEVERITY_LABELS = frozenset({"HIGH", "CRITICAL"})
HTTP_TIMEOUT_SECONDS = 60
OUTPUT_FILENAME = "pypi.nedb"


def is_high_or_critical_advisory(advisory: dict[str, Any]) -> bool:
    """Return whether an OSV advisory is High/Critical (CVSS >= 7.0) or MAL-*."""
    if advisory.get("withdrawn"):
        return False
    advisory_id = advisory.get("id")
    if advisory_id and str(advisory_id).startswith("MAL-"):
        return True

    cvss_v4_scores: list[float] = []
    cvss_v3_scores: list[float] = []
    for entry in advisory.get("severity") or []:
        if not isinstance(entry, dict) or not isinstance(vector := entry.get("score"), str):
            continue
        severity_type = entry.get("type")
        try:
            if severity_type == "CVSS_V4":
                cvss_v4_scores.append(float(CVSS4(vector).base_score))
            elif severity_type == "CVSS_V3":
                cvss_v3_scores.append(float(CVSS3(vector).scores()[0]))
        except (CVSSError, ValueError, TypeError) as exc:
            LOGGER.warning(f"Skipping invalid {severity_type} vector {vector!r} for advisory {advisory_id}: {exc}")

    if scores := cvss_v4_scores or cvss_v3_scores:
        return max(scores) >= MIN_CVSS
    database_specific = advisory.get("database_specific")
    if not isinstance(database_specific, dict):
        return False
    return str(database_specific.get("severity") or "").upper() in HIGH_SEVERITY_LABELS


def filter_pypi_database(output_dir: Path) -> tuple[int, int]:
    """Download, verify, filter, and write ``pypi.nedb`` into ``output_dir``.

    Args:
        output_dir: Target directory for ``pypi.nedb``.

    Returns:
        Tuple of ``(kept_count, dropped_count)``.

    Raises:
        ValueError: If the database URL is not HTTPS, the SHA-256 digest does not match,
            or zero advisories are retained after filtering.
    """
    with urlopen(url=INDEX_URL, timeout=HTTP_TIMEOUT_SECONDS) as response:
        index_data = loads(response.read().decode("utf-8"))
    pypi_database = index_data["ecosystems"]["PyPI"]["database"]
    download_url = urljoin(base=index_data["baseUrl"], url=pypi_database["file"])
    if not download_url.startswith("https://"):
        raise ValueError(f"Expected https URL for OSV database, got {download_url!r}")

    with urlopen(url=download_url, timeout=HTTP_TIMEOUT_SECONDS) as response:
        compressed_bytes = response.read()
    expected_sha256 = str(pypi_database["sha256"]).lower()
    actual_sha256 = sha256(compressed_bytes).hexdigest().lower()
    if actual_sha256 != expected_sha256:
        raise ValueError(f"SHA-256 mismatch for {download_url}: expected {expected_sha256}, got {actual_sha256}")

    with zstd.ZstdFile(BytesIO(compressed_bytes)) as zstd_stream:
        decompressed_text = zstd_stream.read().decode("utf-8")
    non_empty_lines = [stripped for raw_line in decompressed_text.split("\n") if (stripped := raw_line.strip())]
    kept_lines = [line for line in non_empty_lines if is_high_or_critical_advisory(advisory=loads(line))]
    kept_count, dropped_count = len(kept_lines), len(non_empty_lines) - len(kept_lines)
    if not kept_lines:
        raise ValueError(f"Filtered OSV database retained 0 of {dropped_count} advisories")

    output_dir.mkdir(parents=True, exist_ok=True)
    output_dir.chmod(mode=0o755)
    output_path = output_dir / OUTPUT_FILENAME
    output_path.write_text(data="".join(f"{line}\n" for line in kept_lines), encoding="utf-8")
    output_path.chmod(mode=0o644)
    LOGGER.info(f"Filtered OSV PyPI database: kept {kept_count}, dropped {dropped_count}, wrote {output_path}")
    return kept_count, dropped_count


def main(argv: list[str] | None = None) -> None:
    """Parse CLI arguments and build the filtered PyPI OSV database."""
    basicConfig(level=INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = ArgumentParser(description="Download and filter the osv-offline PyPI database to High/Critical CVEs.")
    parser.add_argument("--output-dir", required=True, type=Path, help="Output directory for pypi.nedb.")
    filter_pypi_database(output_dir=parser.parse_args(argv).output_dir)


if __name__ == "__main__":
    main()
