"""Construct the configured image provider from application settings."""

from __future__ import annotations

from assetgen.domain.errors import AssetGenError, ValidationFailed
from assetgen.domain.provider_config import (
    DEFAULT_OPENROUTER_BASE_URL,
    DEFAULT_PROVIDER,
    validate_provider,
)
from assetgen.generation.http import UrllibTransport
from assetgen.generation.models import ImageProvider
from assetgen.generation.openrouter import OpenRouterProvider
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings


def build_provider(
    settings: AppSettings | None, credentials: CredentialService
) -> ImageProvider:
    provider_id = settings.provider if settings is not None else DEFAULT_PROVIDER
    try:
        validate_provider(provider_id)
    except ValidationFailed as exc:
        raise AssetGenError(f"Unsupported image provider: {provider_id!r}") from exc
    key = credentials.get_openrouter_key()
    if not key:
        raise AssetGenError(
            "No OpenRouter API key configured. Set OPENROUTER_API_KEY, "
            "remember one in the OS keyring, or enter it in Settings."
        )
    base_url = settings.base_url if settings is not None else None
    return OpenRouterProvider(
        key, UrllibTransport(), base_url=base_url or DEFAULT_OPENROUTER_BASE_URL
    )


__all__ = ["build_provider"]
