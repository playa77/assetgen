"""OpenRouter Images API provider with bounded retries and typed failures."""

from __future__ import annotations

import base64
import binascii
import http.client
import json
import math
import time
import urllib.error
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

from assetgen import __version__
from assetgen.domain.errors import ValidationFailed
from assetgen.generation.errors import (
    ProviderRefusal,
    ProviderResponseError,
    ProviderTransportError,
)
from assetgen.generation.http import HttpRequest, HttpResponse, Transport
from assetgen.generation.models import (
    ModelInfo,
    ProviderImage,
    ProviderRequest,
    ProviderResult,
)

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_TOOL_TITLE = "AssetGen"
CATALOG_TIMEOUT_S = 60
GENERATION_TIMEOUT_S = 180
HTTP_TIMEOUT_S = GENERATION_TIMEOUT_S
MAX_HTTP_ATTEMPTS = 3
BACKOFF_BASE_S = 15
BACKOFF_CAP_S = 60


def _backoff_delay(failed_attempt: int) -> float:
    """Bounded exponential backoff after the given failed attempt number."""

    if isinstance(failed_attempt, bool) or not isinstance(failed_attempt, int):
        raise ValidationFailed("backoff attempt must be an integer")
    attempt = max(1, failed_attempt)
    return float(min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** (attempt - 1))))


def _sniff_media_type(data: bytes) -> str | None:
    """Minimal private PNG/JPEG/WebP signature check.

    Preflight ruling: Task 8 owns the canonical public
    ``assetgen.media.images.sniff_media_type``. Keep this check private and
    tiny so it can be replaced without introducing a competing media API.
    """

    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _reject_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant {value}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key")
        result[key] = value
    return result


def _decode_json_object(body: bytes, label: str) -> dict[str, Any]:
    """Decode strict UTF-8 JSON and require a top-level object."""

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is None:
        raise ProviderResponseError(f"{label} response is not valid UTF-8")

    try:
        value = json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        decode_error = str(exc)
        value = None
    else:
        decode_error = None
    if decode_error is not None:
        raise ProviderResponseError(
            f"{label} response is not valid JSON: {decode_error}"
        )
    if not isinstance(value, dict):
        raise ProviderResponseError(f"{label} response must be a JSON object")
    return value


def _encode_payload(payload: Mapping[str, Any]) -> bytes:
    try:
        text = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
        return text.encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        encode_error = str(exc)
    raise ValidationFailed(
        f"provider request cannot be encoded as JSON: {encode_error}"
    )


def _validate_api_key(api_key: object) -> str:
    if not isinstance(api_key, str) or api_key.strip() == "":
        raise ValidationFailed("OpenRouter API key must be a non-empty string")
    if any(ord(char) < 32 or ord(char) == 127 for char in api_key):
        raise ValidationFailed(
            "OpenRouter API key must not contain control characters"
        )
    return api_key


def _validate_tool_title(tool_title: object) -> str:
    if not isinstance(tool_title, str) or tool_title.strip() == "":
        raise ValidationFailed("tool_title must be a non-empty string")
    if any(ord(char) < 32 or ord(char) == 127 for char in tool_title):
        raise ValidationFailed("tool_title must not contain control characters")
    return tool_title


def _normalize_base_url(base_url: object) -> str:
    if (
        not isinstance(base_url, str)
        or base_url.strip() == ""
        or any(char.isspace() for char in base_url)
        or any(ord(char) < 32 or ord(char) == 127 for char in base_url)
    ):
        raise ValidationFailed("base_url must be a non-empty HTTP(S) URL")
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValidationFailed(
            "base_url must be an HTTP(S) URL without query, fragment, or credentials"
        )
    return base_url.rstrip("/")


def _validate_transport(transport: object) -> Transport:
    if not isinstance(transport, Transport) or not callable(
        getattr(transport, "send", None)
    ):
        raise ValidationFailed("transport must provide a callable send(request)")
    return transport


def _resolve_clock(clock: object | None):
    if clock is None:
        return time.sleep, time.monotonic
    if callable(clock) and not callable(getattr(clock, "sleep", None)):
        monotonic = getattr(clock, "monotonic", None)
        return clock, monotonic if callable(monotonic) else time.monotonic
    sleep = getattr(clock, "sleep", None)
    if not callable(sleep):
        raise ValidationFailed(
            "clock must be callable or provide a callable sleep(seconds)"
        )
    monotonic = getattr(clock, "monotonic", None)
    return sleep, monotonic if callable(monotonic) else time.monotonic


class OpenRouterProvider:
    """Version-one OpenRouter Images API provider.

    Calls are sequential and ``n`` is always 1 (enforced by ProviderRequest).
    Only transport, 429, and 5xx failures are retried, for at most three total
    attempts with bounded exponential backoff and Retry-After support. Other
    4xx responses become ProviderRefusal errors and are never retried.
    """

    def __init__(
        self,
        api_key,
        transport,
        base_url=DEFAULT_BASE_URL,
        tool_title=DEFAULT_TOOL_TITLE,
        clock=None,
    ) -> None:
        self._api_key = _validate_api_key(api_key)
        self._transport = _validate_transport(transport)
        self._base_url = _normalize_base_url(base_url)
        self._tool_title = _validate_tool_title(tool_title)
        self._sleep, self._monotonic = _resolve_clock(clock)

    def __repr__(self) -> str:
        return (
            f"OpenRouterProvider(base_url={self._base_url!r}, "
            f"tool_title={self._tool_title!r})"
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def tool_title(self) -> str:
        return self._tool_title

    def _sanitize(self, text: str) -> str:
        if self._api_key:
            text = text.replace(self._api_key, "[REDACTED]")
        return text

    def _user_agent(self) -> str:
        return f"AssetGen/{__version__}"

    def _api_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "User-Agent": self._user_agent(),
            "X-OpenRouter-Title": self._tool_title,
        }

    def _response_from_http_error(
        self, exc: urllib.error.HTTPError
    ) -> HttpResponse:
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
        try:
            headers = {
                str(name): str(value)
                for name, value in (exc.headers.items() if exc.headers else ())
            }
        except Exception:
            headers = {}
        return HttpResponse(
            status_code=exc.code, headers=headers, body=body
        )

    def _retry_after_seconds(self, response: HttpResponse) -> float | None:
        raw = response.header("Retry-After")
        if raw is None:
            return None
        text = raw.strip()
        if text == "":
            return None
        try:
            value = float(text)
        except ValueError:
            return None
        if not math.isfinite(value) or value < 0:
            return None
        return min(value, float(BACKOFF_CAP_S))

    def _send(
        self, request: HttpRequest, *, label: str = "OpenRouter"
    ) -> HttpResponse:
        attempt = 1
        while True:
            response: HttpResponse | None = None
            network_message: str | None = None
            try:
                response = self._transport.send(request)
            except urllib.error.HTTPError as exc:
                response = self._response_from_http_error(exc)
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                http.client.HTTPException,
            ) as exc:
                network_message = self._sanitize(
                    str(exc) or exc.__class__.__name__
                )

            if network_message is not None:
                if attempt >= MAX_HTTP_ATTEMPTS:
                    raise ProviderTransportError(
                        f"network failure after {MAX_HTTP_ATTEMPTS} attempts: "
                        f"{network_message}",
                        attempts=MAX_HTTP_ATTEMPTS,
                    )
                self._sleep(_backoff_delay(attempt))
                attempt += 1
                continue

            assert response is not None
            status = response.status_code
            if 200 <= status < 300:
                return response

            body_text = self._sanitize(
                response.body.decode("utf-8", "replace")
            )
            if status == 429 or 500 <= status < 600:
                if attempt >= MAX_HTTP_ATTEMPTS:
                    raise ProviderTransportError(
                        f"{label} HTTP {status} after "
                        f"{MAX_HTTP_ATTEMPTS} attempts: {body_text}",
                        attempts=MAX_HTTP_ATTEMPTS,
                        status_code=status,
                    )
                delay = self._retry_after_seconds(response)
                if delay is None:
                    delay = _backoff_delay(attempt)
                self._sleep(delay)
                attempt += 1
                continue
            if 400 <= status < 500:
                raise ProviderRefusal(status, body_text)
            raise ProviderResponseError(
                self._sanitize(
                    f"{label} returned unexpected HTTP status {status}"
                )
            )

    def list_models(self) -> tuple[ModelInfo, ...]:
        request = HttpRequest(
            method="GET",
            url=f"{self._base_url}/images/models",
            headers=self._api_headers(),
            body=None,
            timeout_s=float(CATALOG_TIMEOUT_S),
        )
        response = self._send(request)
        payload = _decode_json_object(response.body, "catalog")
        data = payload.get("data")
        if not isinstance(data, list) or not data:
            raise ProviderResponseError(
                "OpenRouter image catalog response contained no models"
            )
        models: list[ModelInfo] = []
        for entry in data:
            if not isinstance(entry, Mapping):
                raise ProviderResponseError(
                    "OpenRouter image catalog entry must be an object"
                )
            try:
                model = ModelInfo.from_catalog_entry(entry)
            except ValidationFailed as exc:
                malformed = self._sanitize(str(exc))
            else:
                malformed = None
            if malformed is not None:
                raise ProviderResponseError(
                    f"malformed OpenRouter image catalog entry: {malformed}"
                )
            models.append(model)
        return tuple(models)

    def _parse_usage_cost(self, payload: Mapping[str, Any]) -> Decimal | None:
        usage = payload.get("usage")
        if usage is None:
            return None
        if not isinstance(usage, Mapping):
            raise ProviderResponseError(
                "OpenRouter response usage must be an object"
            )
        if "cost" not in usage or usage["cost"] is None:
            return None
        raw = usage["cost"]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ProviderResponseError(
                "OpenRouter response usage cost must be a number"
            )
        try:
            cost = Decimal(str(raw))
        except (InvalidOperation, ValueError):
            invalid = True
            cost = Decimal(0)
        else:
            invalid = False
        if invalid or not cost.is_finite() or cost < 0:
            raise ProviderResponseError(
                "OpenRouter response usage cost must be finite and non-negative"
            )
        return cost

    def _require_http_url(self, url: str) -> None:
        try:
            parsed = urlsplit(url)
        except ValueError:
            valid = False
        else:
            valid = parsed.scheme in ("http", "https") and bool(parsed.netloc)
        if not valid:
            raise ProviderResponseError(
                "OpenRouter image URL must be an HTTP(S) URL"
            )

    def _image_from_bytes(self, data: bytes) -> ProviderImage:
        media_type = _sniff_media_type(data)
        if media_type is None:
            raise ProviderResponseError(
                "OpenRouter returned image bytes with an unrecognized signature"
            )
        return ProviderImage(data=data, media_type=media_type)

    def _decode_image_entry(self, entry: object) -> ProviderImage:
        if not isinstance(entry, Mapping):
            raise ProviderResponseError(
                "OpenRouter image entry must be an object"
            )
        b64_value = entry.get("b64_json")
        if b64_value is not None:
            if not isinstance(b64_value, str) or b64_value == "":
                raise ProviderResponseError(
                    "OpenRouter image entry has invalid base64 data"
                )
            try:
                image_bytes = base64.b64decode(b64_value, validate=True)
            except (binascii.Error, ValueError, TypeError):
                invalid = True
                image_bytes = b""
            else:
                invalid = False
            if invalid or image_bytes == b"":
                raise ProviderResponseError(
                    "OpenRouter image entry has invalid base64 data"
                )
            return self._image_from_bytes(image_bytes)

        url = entry.get("url")
        if url is not None:
            if not isinstance(url, str) or url == "":
                raise ProviderResponseError(
                    "OpenRouter image entry has invalid URL"
                )
            self._require_http_url(url)
            download_request = HttpRequest(
                method="GET",
                url=url,
                headers={"User-Agent": self._user_agent()},
                body=None,
                timeout_s=float(GENERATION_TIMEOUT_S),
            )
            response = self._send(download_request, label="Image download")
            if response.body == b"":
                raise ProviderResponseError(
                    "OpenRouter image download returned no data"
                )
            return self._image_from_bytes(response.body)

        raise ProviderResponseError(
            "OpenRouter image entry has neither b64_json nor url"
        )

    def generate(self, request: ProviderRequest) -> ProviderResult:
        if not isinstance(request, ProviderRequest):
            raise ValidationFailed(
                "OpenRouterProvider.generate requires a ProviderRequest"
            )
        start = self._monotonic()
        http_request = HttpRequest(
            method="POST",
            url=f"{self._base_url}/images",
            headers=self._api_headers(),
            body=_encode_payload(request.to_payload()),
            timeout_s=float(GENERATION_TIMEOUT_S),
        )
        response = self._send(http_request)
        payload = _decode_json_object(response.body, "generation")
        data = payload.get("data")
        if not isinstance(data, list) or not data:
            raise ProviderResponseError(
                "OpenRouter image response contained no images"
            )
        cost_usd = self._parse_usage_cost(payload)
        images = tuple(self._decode_image_entry(entry) for entry in data)
        elapsed = self._monotonic() - start
        if not math.isfinite(elapsed) or elapsed < 0:
            elapsed = 0.0
        return ProviderResult(
            images=images,
            cost_usd=cost_usd,
            elapsed_s=elapsed,
        )


__all__ = [
    "BACKOFF_BASE_S",
    "BACKOFF_CAP_S",
    "CATALOG_TIMEOUT_S",
    "DEFAULT_BASE_URL",
    "DEFAULT_TOOL_TITLE",
    "GENERATION_TIMEOUT_S",
    "HTTP_TIMEOUT_S",
    "MAX_HTTP_ATTEMPTS",
    "OpenRouterProvider",
]
