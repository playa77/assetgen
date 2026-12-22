"""Tests for OpenRouter credential resolution and fallback behavior."""

from __future__ import annotations

from pathlib import Path

import pytest

from assetgen.domain.errors import ValidationFailed
from assetgen.project.secrets import CredentialService


class FakeKeyring:
    def __init__(self, *, available: bool = True, initial: dict | None = None):
        self.available = available
        self.passwords: dict[tuple[str, str], str] = dict(initial or {})
        self.get_calls = 0
        self.set_calls = 0
        self.delete_calls = 0

    def get_password(self, service: str, username: str):
        self.get_calls += 1
        if not self.available:
            raise RuntimeError("keyring is unavailable")
        return self.passwords.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.set_calls += 1
        if not self.available:
            raise RuntimeError("keyring is unavailable")
        self.passwords[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.delete_calls += 1
        if not self.available:
            raise RuntimeError("keyring is unavailable")
        if (service, username) not in self.passwords:
            raise KeyError((service, username))
        del self.passwords[(service, username)]


_ENV_SAMPLE = "environment-sample-1"


def test_environment_key_takes_precedence_over_keyring_and_session():
    fake = FakeKeyring()
    service = CredentialService(env={}, keyring_backend=fake)
    service.set_openrouter_key("remembered-value", remember=True)
    service.set_openrouter_key("session-value", remember=False)
    env_service = CredentialService(
        env={CredentialService.ENV_VAR: _ENV_SAMPLE},
        keyring_backend=fake,
    )
    assert env_service.get_openrouter_key() == _ENV_SAMPLE
    assert service.get_openrouter_key() == "session-value"


def test_keyring_is_used_when_environment_is_absent():
    fake = FakeKeyring()
    service = CredentialService(env={}, keyring_backend=fake)
    service.set_openrouter_key("remembered-key", remember=True)
    assert ("AssetGen", "openrouter_api_key") in fake.passwords
    assert fake.passwords[("AssetGen", "openrouter_api_key")] == "remembered-key"
    assert service.get_openrouter_key() == "remembered-key"


def test_keyring_precedes_hidden_session_value():
    fake = FakeKeyring()
    service = CredentialService(env={}, keyring_backend=fake)
    service.set_openrouter_key("session-value", remember=False)
    fake.passwords[("AssetGen", "openrouter_api_key")] = "keyring-value"
    assert service.get_openrouter_key() == "keyring-value"


def test_remember_false_clears_keyring_and_uses_hidden_session_fallback():
    fake = FakeKeyring()
    service = CredentialService(env={}, keyring_backend=fake)
    service.set_openrouter_key("old-remembered", remember=True)
    assert fake.passwords

    service.set_openrouter_key("session-only", remember=False)
    assert ("AssetGen", "openrouter_api_key") not in fake.passwords
    assert service.get_openrouter_key() == "session-only"


def test_keyring_unavailable_falls_back_to_session_without_writing_files(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    fake = FakeKeyring(available=False)
    service = CredentialService(env={}, keyring_backend=fake)
    service.set_openrouter_key("ephemeral-key", remember=True)
    assert service.get_openrouter_key() == "ephemeral-key"
    assert list(tmp_path.iterdir()) == []
    # A new service instance is a new session and has no persisted secret.
    fresh = CredentialService(env={}, keyring_backend=FakeKeyring(available=False))
    assert fresh.get_openrouter_key() is None


def test_missing_keyring_dependency_falls_back_to_session(monkeypatch):
    monkeypatch.setattr("assetgen.project.secrets.keyring", None)
    service = CredentialService(env={})
    service.set_openrouter_key("no-keyring-key", remember=True)
    assert service.get_openrouter_key() == "no-keyring-key"


def test_openrouter_key_source_reports_precedence():
    fake = FakeKeyring()
    service = CredentialService(env={}, keyring_backend=fake)
    assert service.openrouter_key_source() is None
    service.set_openrouter_key("session-value", remember=False)
    assert service.openrouter_key_source() == "session"
    service.set_openrouter_key("remembered-value", remember=True)
    assert service.openrouter_key_source() == "keyring"
    env_service = CredentialService(
        env={CredentialService.ENV_VAR: _ENV_SAMPLE},
        keyring_backend=fake,
    )
    assert env_service.openrouter_key_source() == "environment"


def test_environment_is_read_dynamically(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    fake = FakeKeyring()
    service = CredentialService(env=None, keyring_backend=fake)
    assert service.get_openrouter_key() is None
    monkeypatch.setenv("OPENROUTER_API_KEY", "live-env-key")
    assert service.get_openrouter_key() == "live-env-key"
    monkeypatch.setenv("OPENROUTER_API_KEY", "   ")
    assert service.get_openrouter_key() is None


def test_empty_or_none_value_clears_session_and_keyring(tmp_path: Path):
    fake = FakeKeyring()
    service = CredentialService(env={}, keyring_backend=fake)
    service.set_openrouter_key("remembered", remember=True)
    assert service.get_openrouter_key() == "remembered"

    service.set_openrouter_key("", remember=True)
    assert service.get_openrouter_key() is None
    assert ("AssetGen", "openrouter_api_key") not in fake.passwords
    assert ("AssetGen", "openrouter_api_key") not in fake.passwords

    service.set_openrouter_key("session", remember=False)
    assert service.get_openrouter_key() == "session"
    service.set_openrouter_key(None, remember=False)  # type: ignore[arg-type]
    assert service.get_openrouter_key() is None

    with pytest.raises(ValidationFailed):
        service.set_openrouter_key(123, remember=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationFailed):
        service.set_openrouter_key("key", remember="yes")  # type: ignore[arg-type]


def test_credentials_never_enter_settings_json(tmp_path: Path):
    from assetgen.formats.jsonio import dumps_json
    from assetgen.project.settings import AppSettings

    settings_path = tmp_path / "settings.json"
    settings = AppSettings.load(settings_path)
    settings.model_id = "test/model"
    settings.save()

    fake = FakeKeyring()
    service = CredentialService(env={}, keyring_backend=fake)
    service.set_openrouter_key("remembered-secret-value", remember=True)
    service.set_openrouter_key("session-secret-value", remember=False)
    service.set_openrouter_key("remembered-secret-value", remember=True)

    text = settings_path.read_text(encoding="utf-8")
    assert "remembered-secret-value" not in text
    assert "session-secret-value" not in text
    assert "openrouter_api_key" not in text
    # Explicitly writing credentials to settings JSON is not supported by any field.
    assert "api_key" not in dumps_json({"model_id": "test/model"})
