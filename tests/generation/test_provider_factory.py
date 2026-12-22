"""Tests for building the image provider from application settings."""

from __future__ import annotations

import pytest

from assetgen.domain.errors import AssetGenError
from assetgen.domain.provider_config import DEFAULT_OPENROUTER_BASE_URL
from assetgen.generation.openrouter import OpenRouterProvider
from assetgen.generation.provider_factory import build_provider
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings


def _credentials(key: str | None = "test-key") -> CredentialService:
    service = CredentialService(env={}, keyring_backend=None)
    if key is not None:
        service.set_openrouter_key(key, remember=False)
    return service


def test_build_provider_uses_default_and_custom_endpoint(tmp_path):
    settings = AppSettings(tmp_path / "settings.json")
    provider = build_provider(settings, _credentials())
    assert isinstance(provider, OpenRouterProvider)
    assert provider.base_url == DEFAULT_OPENROUTER_BASE_URL

    settings.base_url = "https://gateway.example.invalid/api/v1"
    provider = build_provider(settings, _credentials())
    assert provider.base_url == "https://gateway.example.invalid/api/v1"


def test_build_provider_rejects_missing_key_and_unsupported_provider(tmp_path):
    with pytest.raises(AssetGenError, match="Settings"):
        build_provider(AppSettings(tmp_path / "a.json"), _credentials(None))

    settings = AppSettings(tmp_path / "b.json", provider="other")
    with pytest.raises(AssetGenError, match="Unsupported image provider"):
        build_provider(settings, _credentials())
