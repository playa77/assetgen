"""Tests for application settings persistence and external root storage."""

from __future__ import annotations

from pathlib import Path

import pytest

import assetgen.project.atomic as atomic
from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.formats.jsonio import dumps_json, loads_json
from assetgen.project.settings import AppSettings

PROJECT_UUID = "00000000-0000-4000-8000-000000000001"
PROJECT_UUID_2 = "00000000-0000-4000-8000-000000000002"
_SECRET_SAMPLE = "provider-credential-sample-42"


def test_load_missing_settings_returns_defaults_and_save_creates_file(tmp_path: Path):
    path = tmp_path / "config" / "settings.json"
    settings = AppSettings.load(path)
    assert settings.path == path
    assert settings.model_id is None
    assert settings.provider == "openrouter"
    assert settings.base_url is None
    assert settings.theme == "system"
    assert settings.viewer is None
    assert settings.window_state == {}
    assert settings.recent_projects == []
    assert settings.get_external_root(PROJECT_UUID, "exitwound") is None

    settings.model_id = "test/model"
    settings.provider = "openrouter"
    settings.base_url = "https://gateway.example.invalid/api/v1/"
    settings.theme = "dark"
    settings.viewer = "feh --fullscreen"
    settings.window_state = {"width": 1200, "height": 800, "panes": [240, 720, 320]}
    settings.recent_projects = ["/tmp/Example.assetgen"]
    settings.save()

    assert path.is_file()
    raw = path.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    data = loads_json(raw)
    assert data == {
        "base_url": "https://gateway.example.invalid/api/v1",
        "external_roots": {},
        "model_id": "test/model",
        "provider": "openrouter",
        "recent_projects": ["/tmp/Example.assetgen"],
        "theme": "dark",
        "viewer": "feh --fullscreen",
        "window_state": {"height": 800, "panes": [240, 720, 320], "width": 1200},
    }
    reloaded = AppSettings.load(path)
    assert reloaded.model_id == "test/model"
    assert reloaded.provider == "openrouter"
    assert reloaded.base_url == "https://gateway.example.invalid/api/v1"
    assert reloaded.theme == "dark"
    assert reloaded.viewer == "feh --fullscreen"
    assert reloaded.window_state == settings.window_state
    assert reloaded.recent_projects == ["/tmp/Example.assetgen"]


def test_provider_and_base_url_defaults_migration_and_validation(tmp_path: Path):
    path = tmp_path / "old.json"
    path.write_text(dumps_json({"theme": "light"}), encoding="utf-8")
    settings = AppSettings.load(path)
    assert settings.provider == "openrouter"
    assert settings.base_url is None
    settings.save()
    data = loads_json(path.read_text(encoding="utf-8"))
    assert data["provider"] == "openrouter"
    assert data["base_url"] is None

    path.write_text(dumps_json({"provider": "other"}), encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    path.write_text(dumps_json({"base_url": "ftp://bad"}), encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    path.write_text(dumps_json({"base_url": "http://[bad"}), encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    blank_path = tmp_path / "blank.json"
    blank_path.write_text(dumps_json({"base_url": "   "}), encoding="utf-8")
    assert AppSettings.load(blank_path).base_url is None

    save_path = tmp_path / "save.json"
    settings = AppSettings.load(save_path)
    settings.base_url = "   "
    settings.save()
    assert AppSettings.load(save_path).base_url is None
    settings.base_url = "not-a-url"
    with pytest.raises(ValidationFailed):
        settings.save()
    settings.provider = "other"
    with pytest.raises(ValidationFailed):
        settings.save()


def test_unknown_fields_survive_save_merge_and_secrets_are_removed(tmp_path: Path):
    path = tmp_path / "settings.json"
    path.write_text(
        dumps_json(
            {
                "format_version": 99,
                "future_feature": {"enabled": True, "weights": [1, 2, 3]},
                "future_label": "keep me",
                "model_id": "old/model",
                "theme": "light",
                "api_key": _SECRET_SAMPLE,
                "openrouter_api_key": _SECRET_SAMPLE,
                "token": "token-secret-marker",
                "password": "password-secret-marker",
            }
        ),
        encoding="utf-8",
    )

    settings = AppSettings.load(path)
    assert settings.model_id == "old/model"
    assert settings.theme == "light"
    settings.model_id = "new/model"
    settings.recent_projects = ["/tmp/Project.assetgen"]
    settings.save()

    raw_text = path.read_text(encoding="utf-8")
    data = loads_json(raw_text)
    assert data["future_feature"] == {"enabled": True, "weights": [1, 2, 3]}
    assert data["future_label"] == "keep me"
    assert data["format_version"] == 99
    assert data["model_id"] == "new/model"
    assert data["recent_projects"] == ["/tmp/Project.assetgen"]
    for secret in ("api_key", "openrouter_api_key", "token", "password"):
        assert secret not in data
    assert _SECRET_SAMPLE not in raw_text
    for marker in ("token-secret-marker", "password-secret-marker"):
        assert marker not in raw_text

    # Unknown fields still survive after another load/save cycle.
    again = AppSettings.load(path)
    again.theme = "dark"
    again.save()
    assert loads_json(path.read_text(encoding="utf-8"))["future_feature"] == {
        "enabled": True,
        "weights": [1, 2, 3],
    }


def test_unknown_fields_written_after_load_are_merged_on_save(tmp_path: Path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        dumps_json({"future_merge": "kept", "theme": "light"}),
        encoding="utf-8",
    )
    settings.model_id = "chosen/model"
    settings.save()
    data = loads_json(path.read_text(encoding="utf-8"))
    assert data["future_merge"] == "kept"
    assert data["model_id"] == "chosen/model"


def test_set_get_remove_external_root_round_trip(tmp_path: Path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    root = tmp_path / "exitwound checkout"
    other_root = tmp_path / "other-export"
    settings.set_external_root(PROJECT_UUID, "exitwound", root)
    settings.set_external_root(PROJECT_UUID, "folder-export", other_root)
    settings.set_external_root(PROJECT_UUID_2, "exitwound", tmp_path / "second")
    settings.save()

    reloaded = AppSettings.load(path)
    assert reloaded.get_external_root(PROJECT_UUID, "exitwound") == str(root)
    assert reloaded.get_external_root(PROJECT_UUID, "folder-export") == str(other_root)
    assert reloaded.get_external_root(PROJECT_UUID_2, "exitwound") == str(tmp_path / "second")
    assert reloaded.get_external_root(PROJECT_UUID, "missing") is None
    assert reloaded.get_external_root("/not/a/project", "exitwound") is None

    raw = loads_json(path.read_text(encoding="utf-8"))
    assert raw["external_roots"][PROJECT_UUID]["exitwound"] == str(root)
    assert "sets/" not in path.read_text(encoding="utf-8")

    assert reloaded.remove_external_root(PROJECT_UUID, "exitwound") is True
    assert reloaded.get_external_root(PROJECT_UUID, "exitwound") is None
    assert reloaded.remove_external_root(PROJECT_UUID, "exitwound") is False
    reloaded.save()
    raw_after = loads_json(path.read_text(encoding="utf-8"))
    assert "exitwound" not in raw_after["external_roots"][PROJECT_UUID]
    assert raw_after["external_roots"][PROJECT_UUID]["folder-export"] == str(other_root)


def test_external_root_requires_absolute_root_and_valid_keys(tmp_path: Path):
    settings = AppSettings.load(tmp_path / "settings.json")
    with pytest.raises(ValidationFailed):
        settings.set_external_root(PROJECT_UUID, "exitwound", "relative/path")
    with pytest.raises(ValidationFailed):
        settings.set_external_root("", "exitwound", tmp_path)
    with pytest.raises(ValidationFailed):
        settings.set_external_root(PROJECT_UUID, "", tmp_path)
    with pytest.raises(ValidationFailed):
        settings.set_external_root(PROJECT_UUID, "bad\x00adapter", tmp_path)
    assert settings.get_external_root(PROJECT_UUID, "exitwound") is None


def test_settings_validation_rejects_malformed_values(tmp_path: Path):
    path = tmp_path / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    path.write_text("[]\n", encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    path.write_text(dumps_json({"theme": "purple"}), encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    path.write_text(dumps_json({"model_id": 42}), encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    path.write_text(dumps_json({"recent_projects": "not-a-list"}), encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    path.write_text(dumps_json({"window_state": []}), encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    path.write_text(
        dumps_json({"external_roots": {PROJECT_UUID: {"exitwound": "relative"}}}),
        encoding="utf-8",
    )
    with pytest.raises(IntegrityError):
        AppSettings.load(path)


def test_settings_save_failure_preserves_previous_file(tmp_path: Path, monkeypatch):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    settings.model_id = "first/model"
    settings.save()
    before = path.read_bytes()

    settings.model_id = "second/model"

    def fail_replace(source, destination):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(atomic.os, "replace", fail_replace)
    with pytest.raises(IntegrityError):
        settings.save()
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert loads_json(path.read_text(encoding="utf-8"))["model_id"] == "first/model"


def test_default_path_is_under_platform_configuration(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = AppSettings.default_path()
    assert path.is_absolute()
    assert str(tmp_path) in str(path)
    assert path.name == "settings.json"
