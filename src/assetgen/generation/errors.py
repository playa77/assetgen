"""Typed provider failures with secret-free messages.

The OpenRouter provider redacts its API key before constructing any of these
errors and never chains an underlying exception whose message might contain it.
"""

from __future__ import annotations

from assetgen.domain.errors import AssetGenError, ValidationFailed


class ProviderError(AssetGenError):
    """Base class for provider-boundary failures."""


class ProviderRefusal(ProviderError):
    """A non-transient 4xx refusal, preserved verbatim and never retried."""

    def __init__(self, status_code: int, body: str) -> None:
        if (
            isinstance(status_code, bool)
            or not isinstance(status_code, int)
            or not 400 <= status_code < 500
        ):
            raise ValidationFailed(
                "provider refusal status_code must be a 4xx integer"
            )
        if not isinstance(body, str):
            raise ValidationFailed("provider refusal body must be a string")
        self.status_code = status_code
        self.body = body
        super().__init__(f"OpenRouter HTTP {status_code}: {body}")


class ProviderTransportError(ProviderError):
    """Network, timeout, or exhausted 429/5xx failure after bounded retries."""

    def __init__(
        self,
        message: str,
        *,
        attempts: int = 1,
        status_code: int | None = None,
    ) -> None:
        if not isinstance(message, str) or message == "":
            raise ValidationFailed("provider transport message must be non-empty")
        if (
            isinstance(attempts, bool)
            or not isinstance(attempts, int)
            or attempts < 1
        ):
            raise ValidationFailed("provider transport attempts must be positive")
        if status_code is not None and (
            isinstance(status_code, bool)
            or not isinstance(status_code, int)
            or not 100 <= status_code < 600
        ):
            raise ValidationFailed("provider transport status_code must be valid")
        self.attempts = attempts
        self.status_code = status_code
        super().__init__(message)


class ProviderResponseError(ProviderError):
    """A provider response that was unreadable, malformed, or incomplete."""

    def __init__(self, message: str) -> None:
        if not isinstance(message, str) or message == "":
            raise ValidationFailed("provider response error message must be non-empty")
        super().__init__(message)


__all__ = [
    "ProviderError",
    "ProviderRefusal",
    "ProviderResponseError",
    "ProviderTransportError",
]
