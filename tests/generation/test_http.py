"""HTTP request/response records and the urllib transport."""

from __future__ import annotations

import io
import urllib.error
import urllib.request
from email.message import Message

import pytest

from assetgen.domain.errors import ValidationFailed
from assetgen.generation.http import (
    HttpRequest,
    HttpResponse,
    Transport,
    UrllibTransport,
)


class _FakeUrlopenResponse:
    def __init__(self, status: int, headers, body: bytes):
        self.status = status
        self.headers = headers
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status


def test_http_request_freezes_headers_and_exposes_timeout_alias():
    source_headers = {"Authorization": "Bearer test", "X-Test": "one"}
    request = HttpRequest(
        method="POST",
        url="https://example.invalid/api/images",
        headers=source_headers,
        body=b"{}",
        timeout_s=180,
    )
    source_headers["X-Test"] = "changed"

    assert request.method == "POST"
    assert request.url == "https://example.invalid/api/images"
    assert dict(request.headers) == {
        "Authorization": "Bearer test",
        "X-Test": "one",
    }
    assert request.body == b"{}"
    assert request.timeout_s == 180.0
    assert request.timeout == 180.0
    with pytest.raises(TypeError):
        request.headers["X-Test"] = "nope"  # type: ignore[index]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"method": "", "url": "https://example.invalid"},
        {"method": "GET", "url": ""},
        {"method": "GET", "url": "https://example.invalid", "body": "text"},  # type: ignore[arg-type]
        {"method": "GET", "url": "https://example.invalid", "timeout_s": 0},
        {"method": "GET", "url": "https://example.invalid", "timeout_s": -1},
        {"method": "GET", "url": "https://example.invalid", "timeout_s": True},
        {"method": "GET", "url": "https://example.invalid", "timeout_s": float("inf")},
        {"method": "GET", "url": "https://example.invalid", "headers": {"Bad": "a\r\nb"}},
        {"method": "GET", "url": "https://example.invalid", "headers": {"Bad": "a\nb"}},
        {"method": "GET", "url": "https://example.invalid", "headers": {1: "x"}},
        {"method": "GET", "url": "https://example.invalid", "headers": {"X": 1}},
    ],
)
def test_http_request_validates_fields(kwargs):
    with pytest.raises(ValidationFailed):
        HttpRequest(**kwargs)


def test_http_response_provides_case_insensitive_header_lookup():
    response = HttpResponse(
        status_code=429,
        headers={"Retry-After": "2", "Content-Type": "application/json"},
        body=b"slow down",
    )

    assert response.status_code == 429
    assert response.status == 429
    assert response.body == b"slow down"
    assert response.header("Retry-After") == "2"
    assert response.header("retry-after") == "2"
    assert response.header("RETRY-AFTER") == "2"
    assert response.header("missing") is None
    assert dict(response.headers) == {
        "Retry-After": "2",
        "Content-Type": "application/json",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status_code": 99, "headers": {}, "body": b""},
        {"status_code": 600, "headers": {}, "body": b""},
        {"status_code": True, "headers": {}, "body": b""},
        {"status_code": 200, "headers": {}, "body": "text"},
        {"status_code": 200, "headers": {1: "x"}, "body": b""},
        {"status_code": 200, "headers": {"X": 1}, "body": b""},
    ],
)
def test_http_response_validates_fields(kwargs):
    with pytest.raises(ValidationFailed):
        HttpResponse(**kwargs)


def test_urllib_transport_sends_request_and_returns_response(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        headers = Message()
        headers["Content-Type"] = "application/json"
        headers["X-Trace"] = "abc"
        return _FakeUrlopenResponse(201, headers, b'{"data": []}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    request = HttpRequest(
        method="POST",
        url="http://127.0.0.1:43210/api/v1/images",
        headers={
            "Authorization": "Bearer test-only",
            "Content-Type": "application/json",
            "User-Agent": "AssetGen/0.1.0",
            "X-OpenRouter-Title": "AssetGen",
        },
        body=b'{"model": "test/model"}',
        timeout_s=180,
    )

    response = UrllibTransport().send(request)

    sent = captured["request"]
    assert isinstance(sent, urllib.request.Request)
    assert sent.full_url == "http://127.0.0.1:43210/api/v1/images"
    assert sent.get_method() == "POST"
    assert sent.data == b'{"model": "test/model"}'
    assert {
        key.lower(): value for key, value in sent.header_items()
    } == {
        "authorization": "Bearer test-only",
        "content-type": "application/json",
        "user-agent": "AssetGen/0.1.0",
        "x-openrouter-title": "AssetGen",
    }
    assert sent.get_header("User-agent") == "AssetGen/0.1.0"
    assert captured["timeout"] == 180.0
    assert response.status_code == 201
    assert response.body == b'{"data": []}'
    assert response.header("content-type") == "application/json"
    assert response.header("X-TRACE") == "abc"


def test_urllib_transport_returns_http_error_as_response(monkeypatch):
    headers = Message()
    headers["Retry-After"] = "7"
    headers["Content-Type"] = "application/json"

    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url,
            429,
            "Too Many Requests",
            headers,
            io.BytesIO(b'{"error": "slow down"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    request = HttpRequest(
        method="GET",
        url="https://example.invalid/api/v1/images/models",
        timeout_s=60,
    )

    response = UrllibTransport().send(request)

    assert response.status_code == 429
    assert response.body == b'{"error": "slow down"}'
    assert response.header("Retry-After") == "7"
    assert response.header("content-type") == "application/json"


def test_urllib_transport_lets_network_errors_propagate(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    request = HttpRequest(method="GET", url="https://example.invalid", timeout_s=60)

    with pytest.raises(urllib.error.URLError):
        UrllibTransport().send(request)


def test_urllib_transport_implements_transport_protocol():
    assert isinstance(UrllibTransport(), Transport)
