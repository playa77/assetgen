"""Tests for the application Settings dialog."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QLineEdit

from assetgen.formats.jsonio import dumps_json, loads_json
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.ui.controllers import SettingsController
from assetgen.ui.settings_dialog import SettingsDialog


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


def test_settings_dialog_loads_values_and_key_source_status(qapp, tmp_path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    settings.provider = "openrouter"
    settings.base_url = "https://gateway.example.invalid/api/v1"
    settings.model_id = "default/model"
    settings.theme = "dark"
    settings.viewer = "feh"
    settings.save()
    fake = FakeKeyring()
    fake.passwords[("AssetGen", "openrouter_api_key")] = "keyring-secret"
    credentials = CredentialService(env={}, keyring_backend=fake)
    dialog = SettingsDialog(settings, credentials)
    assert dialog.provider_combo.currentData() == "openrouter"
    assert dialog.base_url_edit.text() == "https://gateway.example.invalid/api/v1"
    assert dialog.default_model_edit.text() == "default/model"
    assert dialog.theme_combo.currentData() == "dark"
    assert dialog.viewer_edit.text() == "feh"
    assert dialog.api_key_edit.echoMode() == QLineEdit.EchoMode.Password
    assert dialog.api_key_edit.text() == ""
    assert "OS keyring" in dialog.api_key_status_text()
    assert "keyring-secret" not in dialog.api_key_status_text()
    env_dialog = SettingsDialog(
        settings,
        CredentialService(
            env={"OPENROUTER_API_KEY": "env-secret"}, keyring_backend=FakeKeyring()
        ),
    )
    assert "environment" in env_dialog.api_key_status_text().lower()
    empty_dialog = SettingsDialog(
        settings, CredentialService(env={}, keyring_backend=None)
    )
    assert "not configured" in empty_dialog.api_key_status_text().lower()


def test_settings_dialog_save_persists_normalizes_and_signals(qapp, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(dumps_json({"future_keep": "yes", "theme": "system"}), encoding="utf-8")
    settings = AppSettings.load(path)
    applied, provider_changed, credentials_changed = [], [], []
    dialog = SettingsDialog(settings, CredentialService(env={}, keyring_backend=None))
    dialog.settings_applied.connect(lambda: applied.append(True))
    dialog.provider_settings_changed.connect(lambda: provider_changed.append(True))
    dialog.credentials_changed.connect(lambda: credentials_changed.append(True))
    dialog.base_url_edit.setText("https://gateway.example.invalid/api/v1/")
    dialog.default_model_edit.setText("  new/model  ")
    dialog.theme_combo.setCurrentIndex(dialog.theme_combo.findData("light"))
    dialog.viewer_edit.setText("feh")
    dialog.save_button.click()
    assert dialog.error_label.isHidden()
    saved = AppSettings.load(path)
    assert saved.provider == "openrouter"
    assert saved.base_url == "https://gateway.example.invalid/api/v1"
    assert saved.model_id == "new/model"
    assert saved.theme == "light"
    assert saved.viewer == "feh"
    data = loads_json(path.read_text(encoding="utf-8"))
    assert data["future_keep"] == "yes"
    assert applied == [True] and provider_changed == [True]
    assert credentials_changed == []
    dialog.save_button.click()
    assert provider_changed == [True]
    assert len(applied) == 2


def test_settings_dialog_invalid_endpoint_writes_nothing(qapp, tmp_path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    settings.model_id = "old/model"
    settings.save()
    before = path.read_bytes()
    dialog = SettingsDialog(settings, CredentialService(env={}, keyring_backend=None))
    applied = []
    dialog.settings_applied.connect(lambda: applied.append(True))
    dialog.base_url_edit.setText("ftp://bad")
    dialog.save_button.click()
    assert not dialog.error_label.isHidden()
    assert "base_url" in dialog.error_label.text() or "HTTP(S)" in dialog.error_label.text()
    assert path.read_bytes() == before
    assert settings.base_url is None
    assert applied == []
    dialog.base_url_edit.setText("   ")
    dialog.save_button.click()
    assert dialog.error_label.isHidden()
    assert AppSettings.load(path).base_url is None


def test_settings_dialog_malformed_url_shows_inline_error(qapp, tmp_path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    settings.save()
    before = path.read_bytes()
    dialog = SettingsDialog(settings, CredentialService(env={}, keyring_backend=None))
    applied = []
    dialog.settings_applied.connect(lambda: applied.append(True))
    dialog.base_url_edit.setText("http://[bad")
    assert dialog.save_settings() is False
    assert not dialog.error_label.isHidden()
    assert dialog.error_label.text()
    assert path.read_bytes() == before
    assert settings.base_url is None
    assert applied == []


def test_settings_dialog_load_values_clears_previous_error(qapp, tmp_path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    settings.save()
    dialog = SettingsDialog(settings, CredentialService(env={}, keyring_backend=None))
    dialog.base_url_edit.setText("ftp://bad")
    assert dialog.save_settings() is False
    assert not dialog.error_label.isHidden()
    assert dialog.error_label.text()
    dialog.load_values()
    assert dialog.error_label.isHidden()
    assert dialog.error_label.text() == ""


def test_settings_dialog_api_key_save_clear_and_precedence(qapp, tmp_path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    fake = FakeKeyring()
    credentials = CredentialService(env={}, keyring_backend=fake)
    dialog = SettingsDialog(settings, credentials)
    changed = []
    dialog.credentials_changed.connect(lambda: changed.append(True))
    dialog.api_key_edit.setText("remembered-secret")
    dialog.api_key_remember.setChecked(True)
    dialog.api_key_save_button.click()
    assert fake.passwords[("AssetGen", "openrouter_api_key")] == "remembered-secret"
    assert dialog.api_key_edit.text() == ""
    assert "remembered-secret" not in dialog.api_key_status_text()
    assert changed == [True]
    dialog.api_key_clear_button.click()
    assert credentials.get_openrouter_key() is None
    assert "not configured" in dialog.api_key_status_text().lower()
    assert changed == [True, True]

    dialog.api_key_edit.setText("session-secret")
    dialog.api_key_remember.setChecked(False)
    dialog.save_button.click()
    assert credentials.get_openrouter_key() == "session-secret"
    assert ("AssetGen", "openrouter_api_key") not in fake.passwords
    assert "session" in dialog.api_key_status_text().lower()
    assert "session-secret" not in path.read_text(encoding="utf-8")

    env_credentials = CredentialService(
        env={"OPENROUTER_API_KEY": "env-secret"}, keyring_backend=FakeKeyring()
    )
    env_dialog = SettingsDialog(settings, env_credentials)
    env_dialog.api_key_edit.setText("session-below-env")
    env_dialog.api_key_save_button.click()
    assert env_credentials.get_openrouter_key() == "env-secret"
    assert "environment" in env_dialog.api_key_status_text().lower()
    env_dialog.api_key_clear_button.click()
    assert env_credentials.get_openrouter_key() == "env-secret"


def test_settings_dialog_sync_respects_dirty_fields(qapp, tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    settings.model_id = "old/model"
    settings.viewer = "old-viewer"
    settings.theme = "light"
    dialog = SettingsDialog(settings, CredentialService(env={}, keyring_backend=None))
    dialog.sync_default_model("picked/model")
    dialog.sync_viewer("new-viewer")
    dialog.sync_theme("dark")
    assert dialog.default_model_edit.text() == "picked/model"
    assert dialog.viewer_edit.text() == "new-viewer"
    assert dialog.theme_combo.currentData() == "dark"

    dialog.default_model_edit.setText("typed/model")
    dialog.sync_default_model("picked/other")
    assert dialog.default_model_edit.text() == "typed/model"
    dialog.viewer_edit.setText("typed-viewer")
    dialog.sync_viewer("external-viewer")
    assert dialog.viewer_edit.text() == "typed-viewer"
    assert dialog.save_settings() is True
    assert AppSettings.load(tmp_path / "settings.json").model_id == "typed/model"
    assert AppSettings.load(tmp_path / "settings.json").viewer == "typed-viewer"
    dialog.sync_default_model("post-save/model")
    assert dialog.default_model_edit.text() == "post-save/model"
