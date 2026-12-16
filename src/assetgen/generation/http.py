"""Minimal HTTP request/response contract and urllib transport."""

from __future__ import annotations

import math
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from assetgen.domain.errors import ValidationFailed


def _freeze_headers(headers: Mapping[str, str] | None) -> Mapping[str, str]:
    if headers is None:
        return MappingProxyType({})
    if not isinstance(headers, Mapping):
        raise ValidationFailed("HTTP headers must be a mapping")
    frozen: dict[str, str] = {}
    for name, value in headers.items():
        if not isinstance(name, str) or name == "" or not isinstance(value, str):
            raise ValidationFailed(
                "HTTP header names and values must be strings and names non-empty"
            )
        if any(char in name for char in "\r\n") or any(
            char in value for char in "\r\n"
        ):
            raise ValidationFailed("HTTP headers must not contain CR or LF")
        frozen[name] = value
    return MappingProxyType(frozen)


@dataclass(frozen=True, slots=True)
class HttpRequest:
    """One HTTP request handed to a Transport."""

    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = None
    timeout_s: float = 180.0

    def __post_init__(self) -> None:
        if (
            not isinstance(self.method, str)
            or self.method.strip() == ""
            or any(ord(char) < 33 for char in self.method)
        ):
            raise ValidationFailed("HTTP method must be a non-empty token string")
        if not isinstance(self.url, str) or self.url == "":
            raise ValidationFailed("HTTP url must be a non-empty string")
        if any(ord(char) < 32 or ord(char) == 127 for char in self.url):
            raise ValidationFailed("HTTP url must not contain control characters")
        if self.body is not None and not isinstance(self.body, bytes):
            raise ValidationFailed("HTTP request body must be bytes or None")
        if (
            isinstance(self.timeout_s, bool)
            or not isinstance(self.timeout_s, (int, float))
            or not math.isfinite(float(self.timeout_s))
            or float(self.timeout_s) <= 0
        ):
            raise ValidationFailed("HTTP timeout_s must be a finite positive number")
        object.__setattr__(self, "headers", _freeze_headers(self.headers))
        object.__setattr__(self, "timeout_s", float(self.timeout_s))

    @property
    def timeout(self) -> float:
        """Alias used by callers naming the field ``timeout``."""

        return self.timeout_s


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """One HTTP response returned by a Transport."""

    status_code: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""

    def __post_init__(self) -> None:
        if (
            isinstance(self.status_code, bool)
            or not isinstance(self.status_code, int)
            or not 100 <= self.status_code < 600
        ):
            raise ValidationFailed("HTTP status_code must be an integer from 100 to 599")
        if not isinstance(self.body, bytes):
            raise ValidationFailed("HTTP response body must be bytes")
        object.__setattr__(self, "headers", _freeze_headers(self.headers))

    @property
    def status(self) -> int:
        """Alias used by callers naming the field ``status``."""

        return self.status_code

    def header(self, name: str) -> str | None:
        """Return a header value using case-insensitive lookup."""

        if not isinstance(name, str):
            raise ValidationFailed("HTTP header name must be a string")
        target = name.lower()
        for header_name, value in self.headers.items():
            if header_name.lower() == target:
                return value
        return None


@runtime_checkable
class Transport(Protocol):
    """Injectable HTTP boundary so provider tests never open sockets."""

    def send(self, request: HttpRequest) -> HttpResponse:
        ...


def _response_headers(message) -> dict[str, str]:
    if message is None:
        return {}
    items = getattr(message, "items", None)
    if items is None:
        return {}
    return {str(name): str(value) for name, value in items()}


class UrllibTransport:
    """Standard-library urllib transport with explicit request headers."""

    def send(self, request: HttpRequest) -> HttpResponse:
        if not isinstance(request, HttpRequest):
            raise ValidationFailed("UrllibTransport.send requires an HttpRequest")
        prepared = urllib.request.Request(
            request.url,
            data=request.body,
            headers=dict(request.headers),
            method=request.method,
        )
        try:
            with urllib.request.urlopen(
                prepared, timeout=request.timeout_s
            ) as raw_response:
                status = getattr(raw_response, "status", None)
                if status is None:
                    status = raw_response.getcode()
                headers = _response_headers(getattr(raw_response, "headers", None))
                body = raw_response.read()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except (OSError, ValueError):
                body = b""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            if not isinstance(body, bytes):
                body = bytes(body) if isinstance(body, bytearray) else b""
            return HttpResponse(
                status_code=exc.code,
                headers=_response_headers(exc.headers),
                body=body,
            )
        if not isinstance(body, bytes):
            if isinstance(body, bytearray):
                body = bytes(body)
            else:
                raise ValidationFailed("urllib response body must be bytes")
        return HttpResponse(status_code=status, headers=headers, body=body)


__all__ = [
    "HttpRequest",
    "HttpResponse",
    "Transport",
    "UrllibTransport",
]
