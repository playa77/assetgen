"""Scripted in-memory transport for provider tests.

The fake never opens a socket: every response or exception comes from the
scripted reply queue, and every request is recorded for inspection.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from assetgen.generation.http import HttpRequest, HttpResponse


class ScriptedTransport:
    """Return scripted replies in order and record every request."""

    def __init__(self, replies: Iterable[HttpResponse | BaseException] = ()):
        self.replies: list[HttpResponse | BaseException] = list(replies)
        self.requests: list[HttpRequest] = []

    def send(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if not self.replies:
            raise AssertionError("unexpected transport call with no scripted reply")
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if not isinstance(reply, HttpResponse):
            raise AssertionError(
                "scripted reply must be HttpResponse or an exception, "
                f"got {type(reply).__name__}"
            )
        return reply


def raw_response(
    status_code: int,
    body: bytes = b"",
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(
        status_code=status_code,
        headers=dict(headers or {}),
        body=body,
    )


def json_response(
    status_code: int,
    payload: Any,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return raw_response(status_code, body, headers)
