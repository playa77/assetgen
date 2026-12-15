"""Resolved project-owned path layout for an AssetGen project directory."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from assetgen.domain.errors import ValidationFailed
from assetgen.domain.models import validate_asset_id
from assetgen.domain.project import validate_set_id
from assetgen.project.atomic import safe_join

_EXPORT_SUFFIXES = frozenset({".png", ".webp"})


@dataclass(frozen=True, slots=True)
class ProjectPaths:
    """All paths owned by one project, resolved under the project root.

    Paths are recomputed through :func:`safe_join` on access so existing
    symlink ancestors are checked before a project file is read or written.
    External targets and machine-specific roots deliberately do not live here.
    """

    root: Path

    def __post_init__(self) -> None:
        resolved = Path(self.root).expanduser().resolve(strict=False)
        object.__setattr__(self, "root", resolved)

    def _path(self, relative: str) -> Path:
        return safe_join(self.root, relative)

    @property
    def project(self) -> Path:
        return self._path("project.json")

    @property
    def project_json(self) -> Path:
        return self.project

    @property
    def inventory(self) -> Path:
        return self._path("inventory.txt")

    @property
    def events(self) -> Path:
        return self._path("events.jsonl")

    @property
    def sets(self) -> Path:
        return self._path("sets")

    @property
    def sets_dir(self) -> Path:
        return self.sets

    @property
    def history(self) -> Path:
        return self._path("history")

    @property
    def history_dir(self) -> Path:
        return self.history

    @property
    def inventory_history(self) -> Path:
        return self._path("history/inventory")

    @property
    def cache(self) -> Path:
        return self._path(".cache")

    @property
    def cache_dir(self) -> Path:
        return self.cache

    @property
    def thumbnails(self) -> Path:
        return self._path(".cache/thumbnails")

    @property
    def lock(self) -> Path:
        return self._path(".lock")

    @property
    def quarantine(self) -> Path:
        return self._path("quarantine")

    @property
    def quarantine_dir(self) -> Path:
        return self.quarantine

    def set_dir(self, set_id: str) -> Path:
        validated = validate_set_id(set_id)
        return self._path(f"sets/{validated}")

    def set_metadata(self, set_id: str) -> Path:
        return self._path(f"sets/{validate_set_id(set_id)}/set.json")

    def set_file(self, set_id: str) -> Path:
        return self.set_metadata(set_id)

    def state_file(self, set_id: str) -> Path:
        return self._path(f"sets/{validate_set_id(set_id)}/state.json")

    def integration_file(self, set_id: str) -> Path:
        return self._path(f"sets/{validate_set_id(set_id)}/integration.json")

    def prompts_dir(self, set_id: str) -> Path:
        return self._path(f"sets/{validate_set_id(set_id)}/prompts")

    def prompt_file(self, set_id: str, asset_id: str) -> Path:
        validated_asset = validate_asset_id(asset_id)
        return self._path(
            f"sets/{validate_set_id(set_id)}/prompts/{validated_asset}.txt"
        )

    def attempts_dir(self, set_id: str) -> Path:
        return self._path(f"sets/{validate_set_id(set_id)}/attempts")

    def asset_attempts_dir(self, set_id: str, asset_id: str) -> Path:
        validated_asset = validate_asset_id(asset_id)
        return self._path(
            f"sets/{validate_set_id(set_id)}/attempts/{validated_asset}"
        )

    def attempt_dir(self, set_id: str, asset_id: str, attempt_number: int) -> Path:
        if (
            isinstance(attempt_number, bool)
            or not isinstance(attempt_number, int)
            or attempt_number <= 0
        ):
            raise ValidationFailed("attempt number must be a positive integer")
        validated_asset = validate_asset_id(asset_id)
        return self._path(
            f"sets/{validate_set_id(set_id)}/attempts/{validated_asset}/"
            f"{attempt_number:03d}"
        )

    def exports_dir(self, set_id: str) -> Path:
        return self._path(f"sets/{validate_set_id(set_id)}/exports")

    def export_file(self, set_id: str, asset_id: str, suffix: str = ".png") -> Path:
        validated_asset = validate_asset_id(asset_id)
        if suffix not in _EXPORT_SUFFIXES:
            raise ValidationFailed("export suffix must be '.png' or '.webp'")
        return self._path(
            f"sets/{validate_set_id(set_id)}/exports/{validated_asset}{suffix}"
        )
