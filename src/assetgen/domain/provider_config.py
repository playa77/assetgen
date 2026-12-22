"""Shared provider and endpoint configuration constants and validators."""

from __future__ import annotations

from urllib.parse import urlsplit

from assetgen.domain.errors import ValidationFailed

DEFAULT_PROVIDER = "openrouter"
SUPPORTED_PROVIDERS = ("openrouter",)
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


def validate_provider(value: object) -> str:
    """Validate a provider identifier, returning it unchanged when supported."""

    if not isinstance(value, str) or value.strip() == "":
        raise ValidationFailed("provider must be a non-empty string")
    if any(
        character.isspace() or ord(character) < 32 or ord(character) == 127
        for character in value
    ):
        raise ValidationFailed(
            "provider must not contain whitespace or control characters"
        )
    if value not in SUPPORTED_PROVIDERS:
        supported = ", ".join(SUPPORTED_PROVIDERS)
        raise ValidationFailed(f"provider must be one of: {supported}")
    return value


def normalize_base_url(value: object, *, field_name: str = "base_url") -> str:
    """Validate an HTTP(S) endpoint base URL and strip trailing slashes."""

    if (
        not isinstance(value, str)
        or value.strip() == ""
        or any(char.isspace() for char in value)
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValidationFailed(f"{field_name} must be a non-empty HTTP(S) URL")
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ValidationFailed(
            f"{field_name} must be an HTTP(S) URL without query, "
            "fragment, or credentials"
        ) from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValidationFailed(
            f"{field_name} must be an HTTP(S) URL without query, "
            "fragment, or credentials"
        )
    return value.rstrip("/")
