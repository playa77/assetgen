"""Portable project templates: save definitions and instantiate new projects."""

from __future__ import annotations

import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.models import AssetDefinition
from assetgen.domain.project import FORMAT_VERSION, ProjectConfig
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.formats.jsonio import dumps_json, read_json
from assetgen.project.atomic import atomic_write_text
from assetgen.project.paths import ProjectPaths
from assetgen.project.store import ProjectStore

TEMPLATE_MANIFEST_FILENAME = "template.json"
TEMPLATE_PROJECT_FILENAME = "project.json"
TEMPLATE_INVENTORY_FILENAME = "inventory.txt"
TEMPLATE_FILES = frozenset(
    {
        TEMPLATE_MANIFEST_FILENAME,
        TEMPLATE_PROJECT_FILENAME,
        TEMPLATE_INVENTORY_FILENAME,
    }
)

# A template project.json describes definitions only; instantiation always
# replaces this placeholder with a freshly generated project UUID.
TEMPLATE_PROJECT_UUID = "00000000-0000-0000-0000-000000000000"

_SECRET_KEY_NAMES = frozenset(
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
_ABSOLUTE_PATH_RE = re.compile(r"^(?:/|[A-Za-z]:[\\/]|\\\\|~[\\/]|file://)")


@dataclass(frozen=True, slots=True)
class TemplateManifest:
    """The strict ``template.json`` manifest inside a template directory."""

    format_version: int = FORMAT_VERSION
    name: str = "Template"

    def __post_init__(self) -> None:
        if (
            isinstance(self.format_version, bool)
            or not isinstance(self.format_version, int)
            or self.format_version != FORMAT_VERSION
        ):
            raise ValidationFailed(
                f"unsupported template format_version {self.format_version!r}: "
                f"expected {FORMAT_VERSION}"
            )
        if not isinstance(self.name, str) or self.name.strip() == "":
            raise ValidationFailed("template name must not be empty")
        if any(ord(character) < 32 or ord(character) == 127 for character in self.name):
            raise ValidationFailed("template name must not contain control characters")

    def to_dict(self) -> dict[str, Any]:
        return {"format_version": self.format_version, "name": self.name}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TemplateManifest:
        if not isinstance(data, Mapping):
            raise ValidationFailed("template.json must contain a JSON object")
        required = {"format_version", "name"}
        unknown = set(data) - required
        if unknown:
            raise ValidationFailed(
                "template.json has unknown fields: " + ", ".join(sorted(unknown))
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                "template.json is missing fields: " + ", ".join(sorted(missing))
            )
        return cls(format_version=data["format_version"], name=data["name"])


@dataclass(frozen=True, slots=True)
class TemplateDefinition:
    """A fully validated, definitions-only portable template."""

    manifest: TemplateManifest
    config: ProjectConfig
    assets: tuple[AssetDefinition, ...]
    inventory_text: str


class _Omitted:
    """Sentinel used while stripping non-portable template values."""


_OMIT = _Omitted()


def _is_secret_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_").replace(" ", "_")
    return (
        normalized in _SECRET_KEY_NAMES
        or normalized.endswith("_api_key")
        or normalized.endswith("_secret")
        or normalized.endswith("_password")
        or normalized.endswith("_token")
    )


def _sanitize_portable_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                continue
            if _is_secret_key(key):
                continue
            cleaned = _sanitize_portable_value(item)
            if cleaned is not _OMIT:
                sanitized[key] = cleaned
        return sanitized
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        for item in value:
            cleaned = _sanitize_portable_value(item)
            if cleaned is not _OMIT:
                items.append(cleaned)
        return items
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if _ABSOLUTE_PATH_RE.match(value):
            return _OMIT
        return value
    return _OMIT


def _sanitize_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = _sanitize_portable_value(value)
    return cleaned if isinstance(cleaned, dict) else {}


def _read_project_config(project_root: Path) -> ProjectConfig:
    project_path = ProjectPaths(project_root).project
    if not project_path.is_file():
        raise IntegrityError(f"project metadata is missing: {project_path}")
    raw = read_json(project_path)
    if not isinstance(raw, dict):
        raise IntegrityError(f"project metadata at {project_path} must contain a JSON object")
    try:
        return ProjectConfig.from_dict(raw)
    except IntegrityError:
        raise
    except (ValidationFailed, TypeError, ValueError, KeyError) as exc:
        raise IntegrityError(f"invalid project metadata at {project_path}: {exc}") from exc


def _read_inventory_text(project_root: Path, config: ProjectConfig) -> str:
    inventory_path = ProjectPaths(project_root).inventory
    try:
        raw = inventory_path.read_bytes()
    except OSError as exc:
        raise IntegrityError(f"cannot read inventory {inventory_path}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IntegrityError(f"inventory {inventory_path} is not valid UTF-8: {exc}") from exc
    result = parse_inventory(text, groups=config.groups)
    if result.diagnostics:
        first = result.diagnostics[0]
        raise IntegrityError(
            f"inventory {inventory_path} is invalid: {first.code}: {first.message}"
        )
    return write_inventory(result.assets)


def _read_template_file(template_root: Path, name: str) -> Path:
    path = template_root / name
    if path.is_symlink() or not path.is_file():
        raise IntegrityError(f"template file {name!r} is missing or not a regular file")
    return path


def _load_template_project_config(path: Path) -> ProjectConfig:
    raw = read_json(path)
    if not isinstance(raw, dict):
        raise IntegrityError(f"template project metadata at {path} must contain a JSON object")
    try:
        return ProjectConfig.from_dict(raw)
    except IntegrityError:
        raise
    except (ValidationFailed, TypeError, ValueError, KeyError) as exc:
        raise IntegrityError(f"invalid template project metadata at {path}: {exc}") from exc


class TemplateService:
    """Save and instantiate portable `.assetgen-template` directories."""

    @staticmethod
    def save_template(
        project_root: Path | str,
        template_root: Path | str,
        *,
        name: str | None = None,
    ) -> Path:
        source_root = Path(project_root).expanduser().resolve(strict=False)
        if not source_root.is_dir():
            raise IntegrityError(f"project root {source_root} is not a directory")
        config = _read_project_config(source_root)
        canonical_inventory = _read_inventory_text(source_root, config)
        manifest_name = name if name is not None else config.name
        manifest = TemplateManifest(format_version=FORMAT_VERSION, name=manifest_name)

        portable_config = ProjectConfig(
            project_uuid=TEMPLATE_PROJECT_UUID,
            name=manifest.name,
            active_set="original",
            format_version=config.format_version,
            groups=config.groups,
            reference_count_policy=_sanitize_mapping(config.reference_count_policy),
            validation_capabilities=_sanitize_mapping(config.validation_capabilities),
            export_adapters=_sanitize_mapping(config.export_adapters),
        )

        target = Path(template_root).expanduser()
        created_root = False
        if target.exists():
            if not target.is_dir():
                raise ConflictError(
                    f"template root {target} exists and is not a directory"
                )
            try:
                entries = list(target.iterdir())
            except OSError as exc:
                raise IntegrityError(
                    f"cannot inspect template root {target}: {exc}"
                ) from exc
            if entries:
                raise ConflictError(f"template root {target} is not empty")
        else:
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise IntegrityError(f"cannot create template root {target}: {exc}") from exc
            created_root = True

        writes = (
            (TEMPLATE_PROJECT_FILENAME, dumps_json(portable_config.to_dict())),
            (TEMPLATE_INVENTORY_FILENAME, canonical_inventory),
            (TEMPLATE_MANIFEST_FILENAME, dumps_json(manifest.to_dict())),
        )
        written: list[Path] = []
        try:
            for filename, text in writes:
                path = target / filename
                atomic_write_text(path, text)
                written.append(path)
        except BaseException:
            for path in written:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            if created_root:
                shutil.rmtree(target, ignore_errors=True)
            raise
        return target.resolve(strict=False)

    @staticmethod
    def load(template_root: Path | str) -> TemplateDefinition:
        """Read and fully validate a portable template without creating a project."""

        source = Path(template_root).expanduser().resolve(strict=False)
        if not source.is_dir():
            raise IntegrityError(f"template root {source} does not exist or is not a directory")
        try:
            entries = sorted(entry.name for entry in source.iterdir())
        except OSError as exc:
            raise IntegrityError(f"cannot inspect template root {source}: {exc}") from exc
        if set(entries) != set(TEMPLATE_FILES):
            missing = sorted(set(TEMPLATE_FILES) - set(entries))
            extra = sorted(set(entries) - set(TEMPLATE_FILES))
            details: list[str] = []
            if missing:
                details.append(f"missing {', '.join(missing)}")
            if extra:
                details.append(f"unexpected {', '.join(extra)}")
            raise IntegrityError(
                "template directory must contain only template.json, project.json, "
                "and inventory.txt: " + "; ".join(details)
            )

        manifest_path = _read_template_file(source, TEMPLATE_MANIFEST_FILENAME)
        project_path = _read_template_file(source, TEMPLATE_PROJECT_FILENAME)
        inventory_path = _read_template_file(source, TEMPLATE_INVENTORY_FILENAME)

        manifest_raw = read_json(manifest_path)
        if not isinstance(manifest_raw, dict):
            raise IntegrityError("template.json must contain a JSON object")
        try:
            manifest = TemplateManifest.from_dict(manifest_raw)
        except IntegrityError:
            raise
        except (ValidationFailed, TypeError, ValueError, KeyError) as exc:
            raise IntegrityError(f"invalid template manifest: {exc}") from exc

        config = _load_template_project_config(project_path)
        portable_config = config.to_dict()
        for field_name in (
            "reference_count_policy",
            "validation_capabilities",
            "export_adapters",
        ):
            raw_mapping = portable_config[field_name]
            if _sanitize_mapping(raw_mapping) != raw_mapping:
                raise ValidationFailed(
                    f"template {field_name} must contain only portable values; "
                    "secrets and absolute external paths are not permitted"
                )
        try:
            raw_inventory = inventory_path.read_bytes()
            inventory_text = raw_inventory.decode("utf-8")
        except OSError as exc:
            raise IntegrityError(f"cannot read template inventory: {exc}") from exc
        except UnicodeDecodeError as exc:
            raise IntegrityError(f"template inventory is not valid UTF-8: {exc}") from exc
        result = parse_inventory(inventory_text, groups=config.groups)
        if result.diagnostics:
            first = result.diagnostics[0]
            raise IntegrityError(
                f"template inventory is invalid at line {first.line}: "
                f"[{first.code}] {first.message}"
            )
        return TemplateDefinition(
            manifest=manifest,
            config=config,
            assets=result.assets,
            inventory_text=write_inventory(result.assets),
        )

    @staticmethod
    def instantiate(
        template_root: Path | str,
        project_root: Path | str,
        name: str,
    ) -> ProjectStore:
        definition = TemplateService.load(template_root)
        config = definition.config

        # Validate the new name before touching the destination directory.
        ProjectConfig(project_uuid=TEMPLATE_PROJECT_UUID, name=name)
        destination = Path(project_root).expanduser()
        existed_before = destination.exists()
        store = ProjectStore.create(destination, name)
        try:
            created_config = store.load_config()
            new_config = ProjectConfig(
                project_uuid=created_config.project_uuid,
                name=name,
                active_set="original",
                format_version=config.format_version,
                groups=config.groups,
                reference_count_policy=config.reference_count_policy,
                validation_capabilities=config.validation_capabilities,
                export_adapters=config.export_adapters,
            )
            store.save_config(new_config)
            atomic_write_text(store.paths.inventory, definition.inventory_text)
            return store
        except BaseException:
            store.close()
            if not existed_before:
                shutil.rmtree(destination, ignore_errors=True)
            else:
                paths = ProjectPaths(destination)
                for candidate in (
                    paths.sets,
                    paths.history,
                    paths.cache,
                    paths.quarantine,
                    paths.project,
                    paths.inventory,
                    paths.events,
                    paths.lock,
                ):
                    try:
                        if candidate.is_dir() and not candidate.is_symlink():
                            shutil.rmtree(candidate, ignore_errors=True)
                        elif candidate.exists() or candidate.is_symlink():
                            candidate.unlink(missing_ok=True)
                    except OSError:
                        pass
            raise
