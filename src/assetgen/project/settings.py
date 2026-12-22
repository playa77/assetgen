"""Application-level settings stored outside projects in the config directory."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.domain.provider_config import (
    DEFAULT_PROVIDER,
    normalize_base_url,
    validate_provider,
)
from assetgen.formats.jsonio import dumps_json, loads_json, read_json
from assetgen.project.atomic import atomic_write_text

_KNOWN_FIELDS = frozenset(
    {
        "model_id",
        "provider",
        "base_url",
        "theme",
        "viewer",
        "window_state",
        "recent_projects",
        "external_roots",
    }
)
_SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "openrouter_api_key",
        "token",
        "secret",
        "password",
        "authorization",
        "bearer",
        "credentials",
        "access_token",
        "refresh_token",
    }
)
_ALLOWED_THEMES = frozenset({"system", "light", "dark"})


def _is_secret_field(key: str) -> bool:
    normalized = key.lower().replace("-", "_").replace(" ", "_")
    return (
        normalized in _SECRET_FIELD_NAMES
        or normalized.endswith("_api_key")
        or normalized.endswith("_secret")
        or normalized.endswith("_password")
        or normalized.endswith("_token")
    )


def _validate_model_id(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip() == "":
        raise ValidationFailed("model_id must be a non-empty string or None")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValidationFailed("model_id must not contain control characters")
    return value


def _validate_provider_setting(value: Any) -> str:
    return validate_provider(value)


def _validate_base_url_setting(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and value.strip() == "":
        return None
    return normalize_base_url(value, field_name="base_url")


def _validate_theme(value: Any) -> str:
    if not isinstance(value, str) or value not in _ALLOWED_THEMES:
        raise ValidationFailed(
            "theme must be one of: system, light, dark"
        )
    return value


def _validate_viewer(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Path):
        value = str(value)
    if not isinstance(value, str) or value.strip() == "":
        raise ValidationFailed("viewer must be a non-empty string or None")
    if any(ord(character) < 32 and character not in "\t" for character in value):
        raise ValidationFailed("viewer must not contain control characters")
    return value


def _to_json_value(name: str, value: Any) -> Any:
    try:
        rendered = dumps_json(value)
    except IntegrityError as exc:
        raise ValidationFailed(f"{name} must be JSON-compatible: {exc}") from exc
    return loads_json(rendered)


def _validate_window_state(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationFailed("window_state must be a JSON object")
    plain = _to_json_value("window_state", value)
    if not isinstance(plain, dict):
        raise ValidationFailed("window_state must be a JSON object")
    return plain


def _validate_recent_projects(value: Any) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValidationFailed("recent_projects must be a list of paths")
    normalized: list[str] = []
    for item in value:
        if isinstance(item, Path):
            item = str(item)
        if not isinstance(item, str) or item == "":
            raise ValidationFailed("recent_projects must contain non-empty strings")
        if any(ord(character) < 32 or ord(character) == 127 for character in item):
            raise ValidationFailed(
                "recent_projects must not contain control characters"
            )
        normalized.append(item)
    return normalized


def _validate_key(name: str, value: Any) -> str:
    if not isinstance(value, str) or value.strip() == "":
        raise ValidationFailed(f"{name} must be a non-empty string")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValidationFailed(f"{name} must not contain control characters")
    return value


def _validate_absolute_root(value: Any) -> str:
    if isinstance(value, Path):
        path = value
    elif isinstance(value, str):
        if value == "":
            raise ValidationFailed("external root must be an absolute directory path")
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValidationFailed(
                "external root must not contain control characters"
            )
        path = Path(value)
    else:
        raise ValidationFailed("external root must be an absolute directory path")
    if not path.is_absolute():
        raise ValidationFailed("external root must be an absolute directory path")
    return str(path)


def _validate_external_roots(value: Any) -> dict[str, dict[str, str]]:
    if not isinstance(value, Mapping):
        raise ValidationFailed("external_roots must be an object keyed by project UUID")
    normalized: dict[str, dict[str, str]] = {}
    for project_uuid, adapters in value.items():
        project_key = _validate_key("project_uuid", project_uuid)
        if not isinstance(adapters, Mapping):
            raise ValidationFailed(
                f"external_roots for project {project_key!r} must be an object"
            )
        adapter_roots: dict[str, str] = {}
        for adapter_id, root in adapters.items():
            adapter_key = _validate_key("adapter_id", adapter_id)
            adapter_roots[adapter_key] = _validate_absolute_root(root)
        normalized[project_key] = adapter_roots
    return normalized


class AppSettings:
    """Machine-specific application settings persisted as strict JSON."""

    def __init__(
        self,
        path: Path | str,
        *,
        model_id: str | None = None,
        provider: str = DEFAULT_PROVIDER,
        base_url: str | None = None,
        theme: str = "system",
        viewer: str | None = None,
        window_state: Mapping[str, Any] | None = None,
        recent_projects: list[str] | tuple[str, ...] | None = None,
        external_roots: Mapping[str, Mapping[str, str]] | None = None,
        unknown_fields: Mapping[str, Any] | None = None,
    ) -> None:
        self.path = Path(path)
        self.model_id = model_id
        self.provider = provider
        self.base_url = base_url
        self.theme = theme
        self.viewer = viewer
        self.window_state: dict[str, Any] = (
            dict(window_state) if window_state is not None else {}
        )
        self.recent_projects: list[str] = (
            list(recent_projects) if recent_projects is not None else []
        )
        self._external_roots: dict[str, dict[str, str]] = (
            {key: dict(value) for key, value in external_roots.items()}
            if external_roots is not None
            else {}
        )
        self._unknown: dict[str, Any] = dict(unknown_fields or {})

    @staticmethod
    def default_path() -> Path:
        from platformdirs import user_config_dir

        return Path(user_config_dir("AssetGen", appauthor=False)) / "settings.json"

    @classmethod
    def load(cls, path: Path | str) -> AppSettings:
        settings_path = Path(path)
        if not settings_path.exists():
            return cls(settings_path)
        if not settings_path.is_file():
            raise IntegrityError(f"settings path {settings_path} is not a file")
        raw = read_json(settings_path)
        if not isinstance(raw, dict):
            raise IntegrityError(
                f"settings file {settings_path} must contain a JSON object"
            )
        unknown: dict[str, Any] = {}
        for key, value in raw.items():
            if key in _KNOWN_FIELDS:
                continue
            if _is_secret_field(key):
                continue
            unknown[key] = value
        try:
            model_id = (
                _validate_model_id(raw["model_id"]) if "model_id" in raw else None
            )
            provider = (
                _validate_provider_setting(raw["provider"])
                if "provider" in raw
                else DEFAULT_PROVIDER
            )
            base_url = (
                _validate_base_url_setting(raw["base_url"])
                if "base_url" in raw
                else None
            )
            theme = (
                _validate_theme(raw["theme"])
                if "theme" in raw
                else "system"
            )
            viewer = (
                _validate_viewer(raw["viewer"]) if "viewer" in raw else None
            )
            window_state = (
                _validate_window_state(raw["window_state"])
                if "window_state" in raw
                else {}
            )
            recent_projects = (
                _validate_recent_projects(raw["recent_projects"])
                if "recent_projects" in raw
                else []
            )
            external_roots = (
                _validate_external_roots(raw["external_roots"])
                if "external_roots" in raw
                else {}
            )
        except ValidationFailed as exc:
            raise IntegrityError(
                f"invalid settings file {settings_path}: {exc}"
            ) from exc
        return cls(
            settings_path,
            model_id=model_id,
            provider=provider,
            base_url=base_url,
            theme=theme,
            viewer=viewer,
            window_state=window_state,
            recent_projects=recent_projects,
            external_roots=external_roots,
            unknown_fields=unknown,
        )

    @property
    def external_roots(self) -> dict[str, dict[str, str]]:
        return {
            project_uuid: dict(adapters)
            for project_uuid, adapters in self._external_roots.items()
        }

    def get_external_root(self, project_uuid: str, adapter_id: str) -> str | None:
        project_key = _validate_key("project_uuid", project_uuid)
        adapter_key = _validate_key("adapter_id", adapter_id)
        return self._external_roots.get(project_key, {}).get(adapter_key)

    def set_external_root(
        self,
        project_uuid: str,
        adapter_id: str,
        root: Path | str,
    ) -> None:
        project_key = _validate_key("project_uuid", project_uuid)
        adapter_key = _validate_key("adapter_id", adapter_id)
        absolute_root = _validate_absolute_root(root)
        self._external_roots.setdefault(project_key, {})[adapter_key] = absolute_root

    def remove_external_root(self, project_uuid: str, adapter_id: str) -> bool:
        project_key = _validate_key("project_uuid", project_uuid)
        adapter_key = _validate_key("adapter_id", adapter_id)
        adapters = self._external_roots.get(project_key)
        if adapters is None or adapter_key not in adapters:
            return False
        del adapters[adapter_key]
        if not adapters:
            del self._external_roots[project_key]
        return True

    def _merged_unknown_fields(self) -> dict[str, Any]:
        unknown = dict(self._unknown)
        if self.path.exists():
            if not self.path.is_file():
                raise IntegrityError(f"settings path {self.path} is not a file")
            raw = read_json(self.path)
            if not isinstance(raw, dict):
                raise IntegrityError(
                    f"settings file {self.path} must contain a JSON object"
                )
            for key, value in raw.items():
                if key in _KNOWN_FIELDS or _is_secret_field(key):
                    continue
                unknown[key] = value
        return {
            key: value
            for key, value in unknown.items()
            if key not in _KNOWN_FIELDS and not _is_secret_field(key)
        }

    def save(self) -> None:
        model_id = _validate_model_id(self.model_id)
        provider = _validate_provider_setting(self.provider)
        base_url = _validate_base_url_setting(self.base_url)
        theme = _validate_theme(self.theme)
        viewer = _validate_viewer(self.viewer)
        window_state = _validate_window_state(self.window_state)
        recent_projects = _validate_recent_projects(self.recent_projects)
        external_roots = _validate_external_roots(self._external_roots)
        unknown = self._merged_unknown_fields()

        payload: dict[str, Any] = dict(unknown)
        payload.update(
            {
                "model_id": model_id,
                "provider": provider,
                "base_url": base_url,
                "theme": theme,
                "viewer": viewer,
                "window_state": window_state,
                "recent_projects": recent_projects,
                "external_roots": external_roots,
            }
        )
        atomic_write_text(self.path, dumps_json(payload))
        self.model_id = model_id
        self.provider = provider
        self.base_url = base_url
        self.viewer = viewer
        self.window_state = window_state
        self.recent_projects = recent_projects
        self._external_roots = external_roots
        self._unknown = unknown
