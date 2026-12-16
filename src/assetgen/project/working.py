"""Per-set working prompt overrides with atomic writes and inventory fallback."""

from __future__ import annotations

from pathlib import Path

from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.models import AssetDefinition, validate_asset_id
from assetgen.domain.project import ProjectConfig, validate_set_id
from assetgen.formats.inventory import parse_inventory
from assetgen.project.atomic import atomic_write_text
from assetgen.project.store import ProjectStore


class WorkingRepository:
    """Read and edit per-set working prompts without touching attempts."""

    def __init__(self, store: ProjectStore) -> None:
        self.store = store

    def _require_writable(self) -> None:
        if not self.store.writable:
            raise ConflictError("project is open read-only")

    def _require_set(self, set_id: str) -> str:
        validated = validate_set_id(set_id)
        metadata_path = self.store.paths.set_metadata(validated)
        if not metadata_path.is_file():
            raise ValidationFailed(f"unknown set {validated!r}")
        return validated

    def _load_config(self) -> ProjectConfig:
        return self.store.load_config()

    def _load_inventory_assets(self, config: ProjectConfig) -> dict[str, AssetDefinition]:
        try:
            raw = self.store.paths.inventory.read_bytes()
        except OSError as exc:
            raise IntegrityError(
                f"cannot read inventory {self.store.paths.inventory}: {exc}"
            ) from exc
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IntegrityError(
                f"inventory {self.store.paths.inventory} is not valid UTF-8: {exc}"
            ) from exc
        result = parse_inventory(text, groups=config.groups)
        if result.diagnostics:
            first = result.diagnostics[0]
            raise IntegrityError(
                f"stored inventory is invalid: {first.code}: {first.message}"
            )
        return {asset.id: asset for asset in result.assets}

    def _require_asset(self, asset_id: str, config: ProjectConfig) -> AssetDefinition:
        validated = validate_asset_id(asset_id)
        assets = self._load_inventory_assets(config)
        asset = assets.get(validated)
        if asset is None:
            raise ValidationFailed(f"unknown asset {validated!r}")
        return asset

    def _read_override(self, path: Path) -> str:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise IntegrityError(f"cannot read prompt override {path}: {exc}") from exc
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IntegrityError(
                f"prompt override {path} is not valid UTF-8: {exc}"
            ) from exc

    def working_prompt(self, set_id: str, asset_id: str) -> str:
        """Return the set's override, or the asset's inventory prompt."""

        validated_set = self._require_set(set_id)
        config = self._load_config()
        asset = self._require_asset(asset_id, config)
        override_path = self.store.paths.prompt_file(validated_set, asset.id)
        if override_path.is_file():
            return self._read_override(override_path)
        return asset.prompt

    def save_prompt_override(self, set_id: str, asset_id: str, prompt: str) -> None:
        """Atomically store the complete working prompt for one set and asset."""

        self._require_writable()
        validated_set = self._require_set(set_id)
        config = self._load_config()
        asset = self._require_asset(asset_id, config)
        if not isinstance(prompt, str):
            raise ValidationFailed("working prompt must be a string")
        if prompt.strip() == "":
            raise ValidationFailed("working prompt must not be empty")
        target = self.store.paths.prompt_file(validated_set, asset.id)
        atomic_write_text(target, prompt)

    def clear_prompt_override(self, set_id: str, asset_id: str) -> None:
        """Remove a set override so the inventory prompt is used again."""

        self._require_writable()
        validated_set = self._require_set(set_id)
        config = self._load_config()
        asset = self._require_asset(asset_id, config)
        target = self.store.paths.prompt_file(validated_set, asset.id)
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            raise IntegrityError(f"cannot remove prompt override {target}: {exc}") from exc

    def has_prompt_override(self, set_id: str, asset_id: str) -> bool:
        """Return whether a working prompt override file exists."""

        validated_set = self._require_set(set_id)
        validated_asset = validate_asset_id(asset_id)
        return self.store.paths.prompt_file(validated_set, validated_asset).is_file()
