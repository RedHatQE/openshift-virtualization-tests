"""Unit tests for the cluster binary download retry policy."""

import importlib
import sys

import pytest
import requests
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

_original_timeout_sampler_init = TimeoutSampler.__init__


def _short_timeout_init(self, *args, **kwargs):
    """Shorten the retry budget so tests do not wait the production two minutes."""
    kwargs["wait_timeout"] = 0.2
    kwargs["sleep"] = 0.01
    _original_timeout_sampler_init(self, *args, **kwargs)


class _Response:
    def __init__(self, chunks=(), error=None):
        self._chunks = chunks
        self._error = error

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        yield from self._chunks
        if self._error:
            raise self._error

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def real_infra():
    """Load the real utilities.infra module; the shared conftest replaces it with a mock."""
    import utilities

    original_module = sys.modules.get("utilities.infra")
    original_attribute = getattr(utilities, "infra", None)
    sys.modules.pop("utilities.infra", None)
    if original_attribute is not None:
        delattr(utilities, "infra")
    module = importlib.import_module("utilities.infra")
    try:
        yield module
    finally:
        sys.modules["utilities.infra"] = original_module
        if original_attribute is not None:
            utilities.infra = original_attribute


@pytest.fixture
def short_retry(monkeypatch):
    monkeypatch.setattr(TimeoutSampler, "__init__", _short_timeout_init)


def _download(infra_module, destination):
    return infra_module._download_file(url="https://example.test/virtctl.tar.gz", local_file_name=str(destination))


def _fake_get(responses):
    def get(*args, **kwargs):
        response = responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    return get


def test_download_retries_after_connection_error(real_infra, tmp_path, monkeypatch, short_retry):
    """A DNS/connection failure on the first attempt is retried and succeeds."""
    responses = [requests.exceptions.ConnectionError("Temporary failure in name resolution"), _Response([b"binary"])]
    monkeypatch.setattr(real_infra.requests, "get", _fake_get(responses))

    destination = tmp_path / "virtctl.tar.gz"

    assert _download(real_infra, destination) == str(destination)
    assert destination.read_bytes() == b"binary"
    assert responses == []


def test_download_raises_when_retries_are_exhausted(real_infra, tmp_path, monkeypatch, short_retry):
    """Persistent failures exhaust the retry budget and raise for the fixture to handle."""
    monkeypatch.setattr(
        real_infra.requests,
        "get",
        lambda *args, **kwargs: (_ for _ in ()).throw(requests.exceptions.ConnectionError("still failing")),
    )
    destination = tmp_path / "virtctl.tar.gz"

    with pytest.raises(TimeoutExpiredError):
        _download(real_infra, destination)

    assert not destination.exists()


def test_retry_replaces_partial_download(real_infra, tmp_path, monkeypatch, short_retry):
    """A connection dropped mid-stream is retried and the partial file is overwritten."""
    responses = [
        _Response(chunks=[b"partial"], error=requests.exceptions.ConnectionError("connection reset")),
        _Response([b"complete"]),
    ]
    monkeypatch.setattr(real_infra.requests, "get", _fake_get(responses))
    destination = tmp_path / "virtctl.tar.gz"

    assert _download(real_infra, destination) == str(destination)
    assert destination.read_bytes() == b"complete"
