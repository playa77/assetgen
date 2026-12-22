"""Tests for shared provider/endpoint configuration validation."""

from __future__ import annotations

import pytest

from assetgen.domain.errors import ValidationFailed
from assetgen.domain.provider_config import (
    DEFAULT_OPENROUTER_BASE_URL,
    DEFAULT_PROVIDER,
    SUPPORTED_PROVIDERS,
    normalize_base_url,
    validate_provider,
)


def test_constants_and_provider_validation():
    assert DEFAULT_PROVIDER == "openrouter"
    assert SUPPORTED_PROVIDERS == ("openrouter",)
    assert DEFAULT_OPENROUTER_BASE_URL == "https://openrouter.ai/api/v1"
    assert validate_provider("openrouter") == "openrouter"
    for bad in ("", "   ", "other", "open\nrouter", 42, None):
        with pytest.raises(ValidationFailed):
            validate_provider(bad)


def test_normalize_base_url_normalizes_and_rejects_malformed_urls():
    assert (
        normalize_base_url("https://gateway.example.invalid/api/v1/")
        == "https://gateway.example.invalid/api/v1"
    )
    for bad in (
        "",
        "not-a-url",
        "ftp://example.invalid/api/v1",
        "http://example.invalid/api/v1?x=1",
        "http://example.invalid/api/v1#frag",
        "https://user:pw@example.invalid/api/v1",
        "https://example.invalid/api v1",
        "http://[bad",
        42,
        None,
    ):
        with pytest.raises(ValidationFailed):
            normalize_base_url(bad)
