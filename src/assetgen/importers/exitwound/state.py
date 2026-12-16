"""Read-only inspection and conversion of Exit Wound state and asset sets."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Any

from assetgen.domain.attempts import PROMPT_NOT_RECORDED
from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.domain.models import AssetDefinition, validate_asset_id, validate_destination
from assetgen.domain.project import validate_set_id
from assetgen.formats.jsonio import loads_json
from assetgen.importers.exitwound.document import (
    Document4Import,
    ImportFile,
    ImportIssue,
    ImportPlan,
)
from assetgen.importers.exitwound.rules import ExitWoundRules
from assetgen.media.images import read_image_info
from assetgen.project.atomic import sha256_file

STATE_REL = "tools/imagegen/state.json"
SETS_REL = "tools/imagegen/asset-sets"
LEGACY_SETS_REL = "tools/imagegen/sets"
ATTEMPTS_REL = "tools/imagegen/attempts"
DEFAULT_DOCUMENT_REL = "docs/exit-wound-visual-asset-prompts-v0.12.0.md"

REGISTERS = (
    ("game/content/assets.json", "id"),
    ("assets/approvals.json", "asset_id"),
    ("assets/source/provenance.json", "asset_id"),
    ("licenses/assets.json", "asset_id"),
)
REGISTER_KEYS = {rel: key for rel, key in REGISTERS}

TOOL_TITLE = "Exit Wound"
ADAPTER_ID = "exitwound"
PROVIDER = "openrouter"
DEFAULT_ACTOR = "Exit Wound"
PLAN_FORMAT_VERSION = 1

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_MEDIA_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}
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


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _is_secret_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_").replace(" ", "_")
    return (
        normalized in _SECRET_FIELD_NAMES
        or normalized.endswith("_api_key")
        or normalized.endswith("_secret")
        or normalized.endswith("_password")
        or normalized.endswith("_token")
    )


def _iso_utc(value: datetime) -> str:
    utc = value.astimezone(timezone.utc)
    text = utc.isoformat()
    if text.endswith("+00:00"):
        return text[:-6] + "Z"
    return text


def normalize_timestamp(value: Any, *, fallback: str | None = None) -> str | None:
    if not isinstance(value, str) or value.strip() == "":
        return fallback
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return _iso_utc(parsed)


def timestamp_minus_seconds(timestamp: str, seconds: float) -> str:
    parsed = datetime.fromisoformat(timestamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return _iso_utc(parsed - timedelta(seconds=seconds))


def file_mtime_iso(path: Path, *, fallback: str = "1970-01-01T00:00:00Z") -> str:
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return fallback
    return _iso_utc(datetime.fromtimestamp(stamp, timezone.utc))


def display_path(source_root: Path, path: Path) -> str:
    try:
        return path.resolve(strict=False).relative_to(
            source_root.resolve(strict=False)
        ).as_posix()
    except (OSError, ValueError):
        return path.name


class IssueCollector:
    """Collect unique, readable ImportIssue records during preflight."""

    def __init__(self) -> None:
        self._issues: list[ImportIssue] = []
        self._seen: set[tuple[Any, ...]] = set()

    def add(
        self,
        code: str,
        message: str,
        *,
        severity: str = "error",
        path: str | None = None,
        line: int | None = None,
        asset_id: str | None = None,
        set_id: str | None = None,
        field: str | None = None,
    ) -> ImportIssue | None:
        if not isinstance(message, str) or message.strip() == "":
            message = code
        valid_asset = None
        if asset_id is not None:
            try:
                valid_asset = validate_asset_id(asset_id)
            except ValidationFailed:
                valid_asset = None
        try:
            issue = ImportIssue(
                code=code,
                message=message,
                severity=severity,
                path=path,
                line=line,
                asset_id=valid_asset,
                set_id=set_id,
                field=field,
            )
        except ValidationFailed:
            return None
        key = (
            issue.code,
            issue.message,
            issue.severity,
            issue.path,
            issue.line,
            issue.asset_id,
            issue.set_id,
            issue.field,
        )
        if key not in self._seen:
            self._seen.add(key)
            self._issues.append(issue)
        return issue

    def add_diagnostic(
        self,
        diagnostic: Any,
        *,
        path: str | None = None,
        set_id: str | None = None,
        severity: str = "error",
    ) -> None:
        self.add(
            diagnostic.code,
            diagnostic.message,
            severity=severity,
            path=path,
            line=diagnostic.line,
            asset_id=diagnostic.asset_id,
            set_id=set_id,
            field=diagnostic.field,
        )

    @property
    def issues(self) -> tuple[ImportIssue, ...]:
        return tuple(self._issues)


@dataclass(frozen=True, slots=True)
class SourceFileRecord:
    relation_path: str | None
    recorded_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class RegisterSnapshot:
    key: str
    entries: tuple[dict[str, Any], ...]
    order: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SourceSet:
    set_id: str
    name: str
    created_at: str
    active: bool
    origin: str
    tool_records: Mapping[str, Mapping[str, Any]]
    registers: Mapping[str, RegisterSnapshot]
    log: tuple[Mapping[str, Any], ...]
    export_files: Mapping[str, SourceFileRecord]
    source_files: Mapping[str, SourceFileRecord]
    file_base: Path | None
    source_name: str | None = None
    legacy_note: str | None = None


@dataclass(frozen=True, slots=True)
class LiveState:
    assets: Mapping[str, dict[str, Any]]
    log: tuple[dict[str, Any], ...]


def make_set_id(name: str, used: set[str]) -> str:
    try:
        candidate = validate_set_id(name)
    except ValidationFailed:
        normalized = (
            unicodedata.normalize("NFKD", name)
            .encode("ascii", "ignore")
            .decode("ascii")
            .lower()
        )
        slug = re.sub(r"[^a-z0-9._-]+", "-", normalized).strip("-._")
        if not slug:
            slug = "set"
        if not slug[0].isalnum():
            slug = f"set-{slug}"
        candidate = slug[:48]
    base = candidate
    counter = 2
    while candidate in used:
        candidate = f"{base}-{counter}"
        counter += 1
    used.add(candidate)
    return candidate


def load_json_file(
    path: Path,
    issues: IssueCollector,
    *,
    description: str,
    set_id: str | None = None,
    asset_id: str | None = None,
) -> Any | None:
    label = description
    try:
        raw = path.read_bytes()
    except OSError as exc:
        issues.add(
            "unreadable_json",
            f"cannot read {label}: {exc}",
            path=label,
            set_id=set_id,
            asset_id=asset_id,
        )
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        issues.add(
            "invalid_json_encoding",
            f"{label} is not valid UTF-8: {exc}",
            path=label,
            set_id=set_id,
            asset_id=asset_id,
        )
        return None
    try:
        return loads_json(text)
    except IntegrityError as exc:
        issues.add(
            "invalid_json",
            f"{label} is not valid JSON: {exc}",
            path=label,
            set_id=set_id,
            asset_id=asset_id,
        )
        return None


def resolve_source_path(
    source_root: Path,
    raw: Any,
    issues: IssueCollector,
    *,
    description: str,
    set_id: str | None = None,
    asset_id: str | None = None,
    field: str | None = None,
) -> tuple[str | None, Path | None]:
    root = Path(source_root).resolve(strict=False)
    if not isinstance(raw, str) or raw.strip() == "":
        issues.add(
            "invalid_source_path",
            f"{description} path must be a non-empty string",
            set_id=set_id,
            asset_id=asset_id,
            field=field,
        )
        return None, None
    text = raw.strip()
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            resolved = candidate
        if not resolved.is_relative_to(root):
            issues.add(
                "path_outside_source",
                f"{description} path resolves outside the source checkout",
                path=description,
                set_id=set_id,
                asset_id=asset_id,
                field=field,
            )
            return None, None
        return resolved.relative_to(root).as_posix(), resolved
    try:
        relative = validate_destination(text)
    except ValidationFailed as exc:
        issues.add(
            "invalid_source_path",
            f"{description} path is invalid: {exc}",
            set_id=set_id,
            asset_id=asset_id,
            field=field,
        )
        return None, None
    candidate = root.joinpath(*relative.parts)
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        resolved = candidate
    if not resolved.is_relative_to(root):
        issues.add(
            "path_outside_source",
            f"{description} path {str(relative)!r} escapes the source checkout",
            path=str(relative),
            set_id=set_id,
            asset_id=asset_id,
            field=field,
        )
        return None, None
    return resolved.relative_to(root).as_posix(), resolved


def resolve_under_base(
    source_root: Path,
    base: Path | None,
    raw: Any,
    issues: IssueCollector,
    *,
    description: str,
    set_id: str | None = None,
    asset_id: str | None = None,
    field: str | None = None,
) -> tuple[str | None, Path | None]:
    if isinstance(raw, str) and Path(raw).is_absolute():
        return resolve_source_path(
            source_root,
            raw,
            issues,
            description=description,
            set_id=set_id,
            asset_id=asset_id,
            field=field,
        )
    if not isinstance(raw, str) or raw.strip() == "":
        issues.add(
            "invalid_source_path",
            f"{description} path must be a non-empty string",
            set_id=set_id,
            asset_id=asset_id,
            field=field,
        )
        return None, None
    try:
        relative = validate_destination(raw.strip())
    except ValidationFailed as exc:
        issues.add(
            "invalid_source_path",
            f"{description} path is invalid: {exc}",
            set_id=set_id,
            asset_id=asset_id,
            field=field,
        )
        return None, None
    root = Path(source_root).resolve(strict=False)
    base_path = Path(base if base is not None else source_root).resolve(strict=False)
    if not base_path.is_relative_to(root):
        issues.add(
            "path_outside_source",
            f"{description} base resolves outside the source checkout",
            set_id=set_id,
            asset_id=asset_id,
            field=field,
        )
        return None, None
    candidate = base_path.joinpath(*relative.parts)
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        resolved = candidate
    if not resolved.is_relative_to(root):
        issues.add(
            "path_outside_source",
            f"{description} path {str(relative)!r} escapes the source checkout",
            path=str(relative),
            set_id=set_id,
            asset_id=asset_id,
            field=field,
        )
        return None, None
    return resolved.relative_to(root).as_posix(), resolved


def sanitize_portable(
    source_root: Path,
    value: Any,
    issues: IssueCollector,
    *,
    location: str,
    set_id: str | None = None,
) -> Any:
    root_text = str(Path(source_root).resolve(strict=False))
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        if value == root_text:
            return "."
        prefix = root_text + os.sep
        if value.startswith(prefix):
            return value[len(prefix) :].replace(os.sep, "/")
        if value.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", value) or value.startswith(
            "\\\\"
        ):
            issues.add(
                "unportable_absolute_path",
                f"absolute path omitted from {location}",
                severity="error",
                path=location,
                set_id=set_id,
            )
            name = PurePosixPath(value.replace("\\", "/")).name
            return name or "[redacted]"
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                issues.add(
                    "invalid_metadata_key",
                    f"non-string key omitted from {location}",
                    severity="warning",
                    path=location,
                    set_id=set_id,
                )
                continue
            if _is_secret_key(key):
                issues.add(
                    "secret_field_omitted",
                    f"secret field {key!r} omitted from {location}",
                    severity="warning",
                    path=location,
                    set_id=set_id,
                )
                continue
            result[key] = sanitize_portable(
                source_root,
                item,
                issues,
                location=f"{location}.{key}",
                set_id=set_id,
            )
        return result
    if isinstance(value, (list, tuple)):
        return [
            sanitize_portable(
                source_root,
                item,
                issues,
                location=f"{location}[{index}]",
                set_id=set_id,
            )
            for index, item in enumerate(value)
        ]
    issues.add(
        "invalid_metadata_value",
        f"non-JSON value omitted from {location}",
        severity="warning",
        path=location,
        set_id=set_id,
    )
    return None


def portable_rules(rules: ExitWoundRules) -> dict[str, Any]:
    return {
        "stage_height": rules.stage_height,
        "stage_px_per_cm": rules.stage_px_per_cm,
        "stage_cut_cm": rules.stage_cut_cm,
        "heads_per_height": rules.heads_per_height,
        "sprite_head_fraction": rules.sprite_head_fraction,
        "character_heights_cm": {
            key: rules.character_heights_cm[key]
            for key in sorted(rules.character_heights_cm)
        },
        "source_sha256": rules.source_sha256,
    }


def load_live_state(source_root: Path, issues: IssueCollector) -> LiveState:
    path = source_root / STATE_REL
    if not path.is_file():
        issues.add(
            "missing_state_file",
            "Exit Wound state.json is missing; importing the document only",
            severity="warning",
            path=STATE_REL,
        )
        return LiveState({}, ())
    raw = load_json_file(path, issues, description=STATE_REL)
    if raw is None:
        return LiveState({}, ())
    if not isinstance(raw, Mapping):
        issues.add(
            "invalid_state_json",
            "state.json must contain a JSON object",
            path=STATE_REL,
        )
        return LiveState({}, ())
    version = raw.get("version")
    if version not in (None, 1):
        issues.add(
            "unsupported_state_version",
            f"state.json version {version!r} is not supported; reading readable records",
            severity="warning",
            path=STATE_REL,
        )
    assets_raw = raw.get("assets", {})
    assets: dict[str, dict[str, Any]] = {}
    if not isinstance(assets_raw, Mapping):
        issues.add(
            "invalid_state_assets",
            "state.json assets must be a JSON object",
            path=STATE_REL,
        )
    else:
        for asset_id, record in assets_raw.items():
            if not isinstance(asset_id, str) or not isinstance(record, Mapping):
                issues.add(
                    "invalid_state_asset_record",
                    f"state.json asset record {asset_id!r} is malformed",
                    path=STATE_REL,
                )
                continue
            assets[asset_id] = dict(record)
    log_raw = raw.get("log", [])
    log: list[dict[str, Any]] = []
    if isinstance(log_raw, list):
        for entry in log_raw:
            if isinstance(entry, Mapping):
                log.append(dict(entry))
            else:
                issues.add(
                    "invalid_state_log_entry",
                    "state.json log entry is not an object",
                    severity="warning",
                    path=STATE_REL,
                )
    elif log_raw is not None:
        issues.add(
            "invalid_state_log",
            "state.json log must be a list",
            severity="warning",
            path=STATE_REL,
        )
    return LiveState(assets, tuple(log))


def load_root_registers(
    source_root: Path, issues: IssueCollector
) -> dict[str, RegisterSnapshot]:
    snapshots: dict[str, RegisterSnapshot] = {}
    for rel, key in REGISTERS:
        path = source_root / rel
        entries: list[dict[str, Any]] = []
        if not path.is_file():
            issues.add(
                "missing_register_file",
                f"register {rel} is missing",
                path=rel,
            )
            snapshots[rel] = RegisterSnapshot(key=key, entries=(), order=())
            continue
        data = load_json_file(path, issues, description=rel)
        if not isinstance(data, list):
            issues.add(
                "invalid_register_json",
                f"register {rel} must contain a JSON list",
                path=rel,
            )
            snapshots[rel] = RegisterSnapshot(key=key, entries=(), order=())
            continue
        for index, entry in enumerate(data):
            if not isinstance(entry, Mapping):
                issues.add(
                    "invalid_register_entry",
                    f"register {rel} entry {index} is not an object",
                    severity="warning",
                    path=rel,
                )
                continue
            entries.append(dict(entry))
        order = tuple(
            entry.get(key) if isinstance(entry.get(key), str) else ""
            for entry in entries
        )
        snapshots[rel] = RegisterSnapshot(
            key=key, entries=tuple(entries), order=order
        )
    return snapshots


def registers_from_records(
    records: Mapping[str, Any],
    register_order: Any,
    issues: IssueCollector,
    *,
    set_id: str,
) -> dict[str, RegisterSnapshot]:
    snapshots: dict[str, RegisterSnapshot] = {}
    for rel, key in REGISTERS:
        by_id: dict[str, dict[str, Any]] = {}
        record_order: list[str] = []
        for asset_id, record in records.items():
            if not isinstance(record, Mapping):
                continue
            registers = record.get("registers")
            if not isinstance(registers, Mapping):
                continue
            entry = registers.get(rel)
            if entry is None:
                continue
            if not isinstance(entry, Mapping):
                issues.add(
                    "invalid_register_entry",
                    f"set {set_id!r} has a malformed {rel} entry for {asset_id!r}",
                    severity="warning",
                    path=rel,
                    asset_id=asset_id if isinstance(asset_id, str) else None,
                    set_id=set_id,
                )
                continue
            by_id[asset_id] = dict(entry)
            if asset_id not in record_order:
                record_order.append(asset_id)
        ordered_ids: list[str] = []
        order_source = (
            register_order.get(rel) if isinstance(register_order, Mapping) else None
        )
        if isinstance(order_source, list):
            for asset_id in order_source:
                if (
                    isinstance(asset_id, str)
                    and asset_id in by_id
                    and asset_id not in ordered_ids
                ):
                    ordered_ids.append(asset_id)
        for asset_id in record_order:
            if asset_id not in ordered_ids:
                ordered_ids.append(asset_id)
        entries = tuple(by_id[asset_id] for asset_id in ordered_ids)
        order = tuple(
            entry.get(key) if isinstance(entry.get(key), str) else ""
            for entry in entries
        )
        snapshots[rel] = RegisterSnapshot(key=key, entries=entries, order=order)
    return snapshots


def _register_entry_map(
    snapshot: RegisterSnapshot | None,
) -> dict[str, dict[str, Any]]:
    if snapshot is None:
        return {}
    result: dict[str, dict[str, Any]] = {}
    for entry in snapshot.entries:
        value = entry.get(snapshot.key)
        if isinstance(value, str):
            result[value] = entry
    return result


def active_file_records(
    document: Document4Import, registers: Mapping[str, RegisterSnapshot]
) -> tuple[dict[str, SourceFileRecord], dict[str, SourceFileRecord]]:
    approvals = _register_entry_map(registers.get("assets/approvals.json"))
    provenance = _register_entry_map(registers.get("assets/source/provenance.json"))
    exports: dict[str, SourceFileRecord] = {}
    sources: dict[str, SourceFileRecord] = {}
    for asset in document.assets:
        exports[asset.id] = SourceFileRecord(str(asset.output.destination), None)
        provenance_entry = provenance.get(asset.id)
        if provenance_entry is not None and isinstance(
            provenance_entry.get("path"), str
        ):
            source_rel = provenance_entry["path"]
        else:
            source_rel = f"assets/source/{asset.id}.png"
        approval_entry = approvals.get(asset.id)
        recorded = None
        if approval_entry is not None and is_sha256(
            approval_entry.get("source_sha256")
        ):
            recorded = approval_entry["source_sha256"]
        sources[asset.id] = SourceFileRecord(source_rel, recorded)
    return exports, sources


def _file_records_from_slot(
    records: Mapping[str, Any], slot: str
) -> dict[str, SourceFileRecord]:
    result: dict[str, SourceFileRecord] = {}
    for asset_id, record in records.items():
        if not isinstance(asset_id, str) or not isinstance(record, Mapping):
            continue
        item = record.get(slot)
        if not isinstance(item, Mapping):
            continue
        path = item.get("path")
        if not isinstance(path, str) or path == "":
            continue
        sha = item.get("sha256") if is_sha256(item.get("sha256")) else None
        result[asset_id] = SourceFileRecord(path, sha)
    return result


def _timestamp_from_index_entry(
    value: Any, fallback: str
) -> str:
    normalized = normalize_timestamp(value)
    return normalized if normalized is not None else fallback


def load_current_sets(
    source_root: Path,
    document: Document4Import,
    live: LiveState,
    issues: IssueCollector,
) -> list[SourceSet]:
    sets_dir = source_root / SETS_REL
    index_path = sets_dir / "sets.json"
    root_registers = load_root_registers(source_root, issues)
    active_exports, active_sources = active_file_records(document, root_registers)
    state_path = source_root / STATE_REL
    default_created = file_mtime_iso(state_path)
    used_ids: set[str] = set()

    index = load_json_file(index_path, issues, description=f"{SETS_REL}/sets.json")
    if not isinstance(index, Mapping):
        issues.add(
            "invalid_sets_index",
            f"{SETS_REL}/sets.json must contain a JSON object",
            path=f"{SETS_REL}/sets.json",
        )
        active_name = "original"
        sets_meta: Mapping[str, Any] = {}
    else:
        active_raw = index.get("active")
        sets_meta_raw = index.get("sets")
        if not isinstance(sets_meta_raw, Mapping):
            issues.add(
                "invalid_sets_index",
                f"{SETS_REL}/sets.json sets must be a JSON object",
                path=f"{SETS_REL}/sets.json",
            )
            sets_meta = {}
        else:
            sets_meta = sets_meta_raw
        if isinstance(active_raw, str) and active_raw != "":
            active_name = active_raw
        elif sets_meta:
            active_name = next(iter(sets_meta))
        else:
            active_name = "original"
        if active_name not in sets_meta:
            issues.add(
                "missing_active_set_metadata",
                f"active set {active_name!r} is not listed in sets.json",
                severity="error",
                path=f"{SETS_REL}/sets.json",
            )

    active_meta = sets_meta.get(active_name) if isinstance(sets_meta, Mapping) else None
    active_created = default_created
    if isinstance(active_meta, Mapping):
        active_created = _timestamp_from_index_entry(
            active_meta.get("created"), active_created
        )
    active_id = make_set_id(active_name, used_ids)
    result = [
        SourceSet(
            set_id=active_id,
            name=active_name,
            created_at=active_created,
            active=True,
            origin="current-active",
            tool_records=live.assets,
            registers=root_registers,
            log=live.log,
            export_files=active_exports,
            source_files=active_sources,
            file_base=source_root,
            source_name=active_name,
        )
    ]

    other_names = [
        name
        for name in sets_meta
        if isinstance(name, str) and name != active_name
    ]
    def _sort_key(name: str) -> tuple[str, str]:
        meta = sets_meta.get(name)
        created = ""
        if isinstance(meta, Mapping):
            created = str(meta.get("created") or "")
        return created, name

    for name in sorted(other_names, key=_sort_key):
        set_id = make_set_id(name, used_ids)
        folder = sets_dir / name
        manifest_path = folder / "set.json"
        meta = sets_meta.get(name)
        created = default_created
        if isinstance(meta, Mapping):
            created = _timestamp_from_index_entry(meta.get("created"), created)
        records: dict[str, Any] = {}
        register_order: Any = None
        log: list[dict[str, Any]] = []
        if not manifest_path.is_file():
            issues.add(
                "missing_set_manifest",
                f"inactive set {name!r} has no set.json",
                path=f"{SETS_REL}/{name}/set.json",
                set_id=set_id,
            )
        else:
            manifest = load_json_file(
                manifest_path,
                issues,
                description=f"{SETS_REL}/{name}/set.json",
                set_id=set_id,
            )
            if isinstance(manifest, Mapping):
                created = _timestamp_from_index_entry(
                    manifest.get("saved"), created
                )
                assets_raw = manifest.get("assets")
                if isinstance(assets_raw, Mapping):
                    for asset_id, record in assets_raw.items():
                        if isinstance(asset_id, str) and isinstance(record, Mapping):
                            records[asset_id] = dict(record)
                        else:
                            issues.add(
                                "invalid_set_asset_record",
                                f"set {name!r} has a malformed asset record",
                                path=f"{SETS_REL}/{name}/set.json",
                                set_id=set_id,
                            )
                else:
                    issues.add(
                        "invalid_set_assets",
                        f"set {name!r} set.json assets must be a JSON object",
                        path=f"{SETS_REL}/{name}/set.json",
                        set_id=set_id,
                    )
                register_order = manifest.get("register_order")
                log_raw = manifest.get("log")
                if isinstance(log_raw, list):
                    log = [dict(item) for item in log_raw if isinstance(item, Mapping)]
            elif manifest is not None:
                issues.add(
                    "invalid_set_manifest",
                    f"set {name!r} set.json must contain a JSON object",
                    path=f"{SETS_REL}/{name}/set.json",
                    set_id=set_id,
                )
        tool_records: dict[str, dict[str, Any]] = {}
        for asset_id, record in records.items():
            tool = record.get("tool")
            if isinstance(tool, Mapping):
                tool_records[asset_id] = dict(tool)
            else:
                issues.add(
                    "invalid_set_tool_record",
                    f"set {name!r} has no tool record for {asset_id!r}",
                    severity="warning",
                    path=f"{SETS_REL}/{name}/set.json",
                    asset_id=asset_id,
                    set_id=set_id,
                )
                tool_records[asset_id] = {}
        result.append(
            SourceSet(
                set_id=set_id,
                name=name,
                created_at=created,
                active=False,
                origin="current-inactive",
                tool_records=tool_records,
                registers=registers_from_records(
                    records, register_order, issues, set_id=set_id
                ),
                log=tuple(log),
                export_files=_file_records_from_slot(records, "destination"),
                source_files=_file_records_from_slot(records, "source"),
                file_base=folder / "files",
                source_name=name,
            )
        )
    return result


def implicit_set(
    source_root: Path,
    document: Document4Import,
    live: LiveState,
    issues: IssueCollector,
) -> list[SourceSet]:
    root_registers = load_root_registers(source_root, issues)
    exports, sources = active_file_records(document, root_registers)
    created = file_mtime_iso(source_root / STATE_REL)
    used: set[str] = set()
    set_id = make_set_id("original", used)
    return [
        SourceSet(
            set_id=set_id,
            name="original",
            created_at=created,
            active=True,
            origin="implicit",
            tool_records=live.assets,
            registers=root_registers,
            log=live.log,
            export_files=exports,
            source_files=sources,
            file_base=source_root,
            source_name="original",
        )
    ]


def detect_source_mode(source_root: Path) -> str:
    if (source_root / SETS_REL / "sets.json").is_file():
        return "current"
    legacy = source_root / LEGACY_SETS_REL
    if (legacy / "full").is_dir() or (legacy / "characters").is_dir():
        return "legacy"
    return "implicit"


@dataclass(frozen=True, slots=True)
class ImageInspection:
    sha256: str
    size: int
    media_type: str | None
    width: int | None
    height: int | None
    error: str | None = None


def inspect_image_file(path: Path) -> ImageInspection | None:
    if not path.is_file():
        return None
    try:
        digest = sha256_file(path)
        size = path.stat().st_size
    except (IntegrityError, OSError):
        return None
    media_type = None
    width = None
    height = None
    error = None
    try:
        info = read_image_info(path)
    except IntegrityError as exc:
        error = str(exc)
    else:
        media_type = info.media_type
        width = info.width
        height = info.height
    return ImageInspection(digest, size, media_type, width, height, error)


def _queue_file(
    files_by_destination: dict[str, ImportFile],
    *,
    role: str,
    source_rel: str,
    destination_rel: str,
    sha256: str,
    size: int,
) -> None:
    import_file = ImportFile(
        role=role,
        source_path=source_rel,
        destination_path=destination_rel,
        sha256=sha256,
        size=size,
    )
    existing = files_by_destination.get(destination_rel)
    if existing is not None and existing != import_file:
        raise ValidationFailed(
            f"conflicting planned copies to {destination_rel!r}"
        )
    files_by_destination[destination_rel] = import_file


def _raw_entry_map(
    source_set: SourceSet, rel: str
) -> dict[str, dict[str, Any]]:
    snapshot = source_set.registers.get(rel)
    if snapshot is None:
        return {}
    result: dict[str, dict[str, Any]] = {}
    for entry in snapshot.entries:
        value = entry.get(snapshot.key)
        if isinstance(value, str):
            result[value] = entry
    return result


def _portable_registers(
    source_root: Path,
    source_set: SourceSet,
    issues: IssueCollector,
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for rel, key in REGISTERS:
        snapshot = source_set.registers.get(rel)
        entries = snapshot.entries if snapshot is not None else ()
        cleaned_entries: list[dict[str, Any]] = []
        for index, entry in enumerate(entries):
            cleaned = sanitize_portable(
                source_root,
                dict(entry),
                issues,
                location=f"sets/{source_set.set_id}/registers/{rel}[{index}]",
                set_id=source_set.set_id,
            )
            if isinstance(cleaned, dict):
                cleaned_entries.append(cleaned)
        order = [
            entry.get(key) if isinstance(entry.get(key), str) else ""
            for entry in cleaned_entries
        ]
        result[rel] = {
            "key": key,
            "order": order,
            "entries": cleaned_entries,
        }
    return result


def _portable_document_relative(
    source_root: Path, document_path: Path, issues: IssueCollector
) -> str:
    try:
        relative = Path(document_path).resolve(strict=False).relative_to(
            Path(source_root).resolve(strict=False)
        )
        return relative.as_posix()
    except (OSError, ValueError):
        return Path(document_path).name


def _inspect_media_file(path: Path) -> ImageInspection | None:
    if not path.is_file():
        return None
    try:
        digest = sha256_file(path)
        size = path.stat().st_size
        with path.open("rb") as handle:
            header = handle.read(12)
    except (IntegrityError, OSError):
        return None
    from assetgen.media.images import signature_media_type

    media_type = signature_media_type(header)
    error = None if media_type is not None else "unrecognized image signature"
    return ImageInspection(digest, size, media_type, None, None, error)


def _sha_candidate(*values: Any) -> str | None:
    for value in values:
        if is_sha256(value):
            return value
    return None


def _safe_model(value: Any, attempts: Sequence[Any], attempt_number: int) -> str | None:
    if isinstance(value, str) and value.strip() != "" and not any(
        ord(ch) < 32 or ord(ch) == 127 for ch in value
    ):
        return value
    for attempt in attempts:
        if isinstance(attempt, Mapping) and attempt.get("n") == attempt_number:
            candidate = attempt.get("model")
            if isinstance(candidate, str) and candidate.strip() != "" and not any(
                ord(ch) < 32 or ord(ch) == 127 for ch in candidate
            ):
                return candidate
    return None


def _attempt_for(tool_record: Mapping[str, Any], number: int) -> Mapping[str, Any] | None:
    attempts = tool_record.get("attempts")
    if not isinstance(attempts, list):
        return None
    for attempt in attempts:
        if isinstance(attempt, Mapping) and attempt.get("n") == number:
            return attempt
    return None


def _source_master_detail(
    source_root: Path,
    source_set: SourceSet,
    asset: AssetDefinition,
    approved_raw: Mapping[str, Any] | None,
    approval_register_raw: Mapping[str, Any] | None,
    issues: IssueCollector,
    files: dict[str, ImportFile],
) -> dict[str, Any] | None:
    set_id = source_set.set_id
    aid = asset.id
    record = source_set.source_files.get(aid)
    if record is not None and record.relation_path:
        relation = record.relation_path
    elif (
        approval_register_raw is not None
        and isinstance(approval_register_raw.get("source_path"), str)
    ):
        relation = approval_register_raw["source_path"]
    else:
        relation = f"assets/source/{aid}.png"
    expected = _sha_candidate(
        approval_register_raw.get("source_sha256") if approval_register_raw else None,
        record.recorded_sha256 if record else None,
    )
    if (
        record is not None
        and record.recorded_sha256 is not None
        and expected is None
    ):
        expected = record.recorded_sha256
    base = source_set.file_base if source_set.file_base is not None else source_root
    source_rel, path = resolve_under_base(
        source_root,
        base,
        relation,
        issues,
        description=f"source master for {aid}",
        set_id=set_id,
        asset_id=aid,
        field="source",
    )
    if path is None:
        return None
    if not path.is_file():
        if approved_raw is not None or expected is not None:
            issues.add(
                "missing_source_file",
                f"source master for {aid} is missing",
                path=source_rel or relation,
                set_id=set_id,
                asset_id=aid,
            )
        return None
    inspection = _inspect_media_file(path)
    if inspection is None:
        issues.add(
            "unreadable_source_file",
            f"source master for {aid} cannot be read",
            path=source_rel or relation,
            set_id=set_id,
            asset_id=aid,
        )
        return None
    if inspection.error:
        issues.add(
            "invalid_source_image",
            f"source master for {aid} is not a recognized image",
            path=source_rel or relation,
            set_id=set_id,
            asset_id=aid,
        )
    if expected is not None and expected != inspection.sha256:
        issues.add(
            "source_hash_mismatch",
            f"source master for {aid} does not match its recorded SHA-256",
            path=source_rel or relation,
            set_id=set_id,
            asset_id=aid,
        )
    suffix = PurePosixPath(relation).suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
        suffix = _MEDIA_EXTENSIONS.get(inspection.media_type or "", ".png")
    destination_rel = f"sets/{set_id}/sources/{aid}{suffix}"
    assert source_rel is not None
    _queue_file(
        files,
        role="source_master",
        source_rel=source_rel,
        destination_rel=destination_rel,
        sha256=inspection.sha256,
        size=inspection.size,
    )
    return {
        "path": destination_rel,
        "sha256": inspection.sha256,
        "size": inspection.size,
        "media_type": inspection.media_type,
        "width": inspection.width,
        "height": inspection.height,
        "source_path": source_rel,
        "expected_sha256": expected,
    }


def _approval_detail(
    source_root: Path,
    source_set: SourceSet,
    asset: AssetDefinition,
    tool_record: Mapping[str, Any],
    approval_register_raw: Mapping[str, Any] | None,
    manifest_entry_raw: Mapping[str, Any] | None,
    inventory_sha: str,
    issues: IssueCollector,
    files: dict[str, ImportFile],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    set_id = source_set.set_id
    aid = asset.id
    approved_raw = tool_record.get("approved")
    status = tool_record.get("status")
    if approved_raw is None:
        if status == "approved":
            issues.add(
                "missing_approval_record",
                f"asset {aid} is marked approved but has no approval record",
                path=f"sets/{set_id}/state",
                set_id=set_id,
                asset_id=aid,
            )
        return None, None, None
    if not isinstance(approved_raw, Mapping):
        issues.add(
            "invalid_approval_record",
            f"approval record for {aid} must be a JSON object",
            path=f"sets/{set_id}/state",
            set_id=set_id,
            asset_id=aid,
        )
        return None, None, None

    attempt_number = approved_raw.get("n")
    if (
        isinstance(attempt_number, bool)
        or not isinstance(attempt_number, int)
        or attempt_number <= 0
    ):
        issues.add(
            "invalid_approval_attempt",
            f"approval for {aid} has an invalid attempt number",
            path=f"sets/{set_id}/state",
            set_id=set_id,
            asset_id=aid,
        )
        return None, None, None
    attempts_raw = tool_record.get("attempts")
    attempts = attempts_raw if isinstance(attempts_raw, list) else []
    attempt_raw = _attempt_for(tool_record, attempt_number)
    model = _safe_model(approved_raw.get("model"), attempts, attempt_number)
    if model is None:
        issues.add(
            "invalid_approval_model",
            f"approval for {aid} has no valid model name",
            path=f"sets/{set_id}/state",
            set_id=set_id,
            asset_id=aid,
        )
        model = "unknown"
    raw_ts = approved_raw.get("ts")
    normalized_ts = normalize_timestamp(raw_ts)
    if normalized_ts is None:
        issues.add(
            "invalid_approval_timestamp",
            f"approval for {aid} has no valid timestamp; using set creation time",
            path=f"sets/{set_id}/state",
            set_id=set_id,
            asset_id=aid,
        )
        normalized_ts = source_set.created_at
    reviewer = None
    raw_reviewer = approved_raw.get("reviewer")
    if raw_reviewer is not None:
        if (
            isinstance(raw_reviewer, str)
            and raw_reviewer.strip() != ""
            and not any(
                ord(ch) < 32 or ord(ch) == 127
                for ch in raw_reviewer.strip()
            )
        ):
            reviewer = raw_reviewer.strip()
        else:
            issues.add(
                "invalid_approval_reviewer",
                f"approval for {aid} has an invalid reviewer name",
                severity="warning",
                path=f"sets/{set_id}/state",
                set_id=set_id,
                asset_id=aid,
            )
    actor = DEFAULT_ACTOR
    if approval_register_raw is not None:
        raw_actor = approval_register_raw.get("approved_by")
        if (
            isinstance(raw_actor, str)
            and raw_actor.strip() != ""
            and not any(
                ord(ch) < 32 or ord(ch) == 127 for ch in raw_actor.strip()
            )
        ):
            actor = raw_actor.strip()

    raw_master_file = approved_raw.get("file")
    if raw_master_file is None and attempt_raw is not None:
        raw_master_file = attempt_raw.get("file")
    master_rel = None
    master_actual = None
    if raw_master_file is not None:
        master_rel, master_path = resolve_source_path(
            source_root,
            raw_master_file,
            issues,
            description=f"approval master for {aid}",
            set_id=set_id,
            asset_id=aid,
            field="master",
        )
        if master_path is not None:
            if master_path.is_file():
                master_inspection = _inspect_media_file(master_path)
                if master_inspection is None:
                    issues.add(
                        "unreadable_master_file",
                        f"approval master for {aid} cannot be read",
                        path=master_rel,
                        set_id=set_id,
                        asset_id=aid,
                    )
                else:
                    master_actual = master_inspection.sha256
                    if master_inspection.error:
                        issues.add(
                            "invalid_master_image",
                            f"approval master for {aid} is not a recognized image",
                            path=master_rel,
                            set_id=set_id,
                            asset_id=aid,
                        )
            else:
                issues.add(
                    "missing_master_file",
                    f"approval master for {aid} is missing",
                    path=master_rel,
                    set_id=set_id,
                    asset_id=aid,
                )
    else:
        issues.add(
            "missing_master_file",
            f"approval for {aid} has no master file path",
            path=f"sets/{set_id}/state",
            set_id=set_id,
            asset_id=aid,
        )

    explicit_master = _sha_candidate(approved_raw.get("master_sha256"))
    if explicit_master is not None:
        master_sha = explicit_master
        if master_actual is not None and explicit_master != master_actual:
            issues.add(
                "master_hash_mismatch",
                f"approval master for {aid} does not match its recorded SHA-256",
                path=master_rel or f"sets/{set_id}/state",
                set_id=set_id,
                asset_id=aid,
            )
    elif master_actual is not None:
        master_sha = master_actual
    else:
        fallback_master = _sha_candidate(
            approved_raw.get("sha256"),
            approval_register_raw.get("source_sha256")
            if approval_register_raw
            else None,
        )
        if fallback_master is not None:
            master_sha = fallback_master
        else:
            issues.add(
                "missing_approval_master_hash",
                f"approval for {aid} has no usable master hash",
                path=f"sets/{set_id}/state",
                set_id=set_id,
                asset_id=aid,
            )
            return None, None, None

    export_record = source_set.export_files.get(aid)
    relation = (
        export_record.relation_path
        if export_record is not None and export_record.relation_path
        else str(asset.output.destination)
    )
    base = source_set.file_base if source_set.file_base is not None else source_root
    export_source_rel, export_source_path = resolve_under_base(
        source_root,
        base,
        relation,
        issues,
        description=f"export for {aid}",
        set_id=set_id,
        asset_id=aid,
        field="export",
    )
    inspection: ImageInspection | None = None
    actual_export_sha = None
    if export_source_rel is None or export_source_path is None:
        pass
    elif not export_source_path.is_file():
        issues.add(
            "missing_export_file",
            f"approved export for {aid} is missing",
            path=export_source_rel,
            set_id=set_id,
            asset_id=aid,
        )
    else:
        inspection = _inspect_media_file(export_source_path)
        if inspection is None:
            issues.add(
                "unreadable_export_file",
                f"approved export for {aid} cannot be read",
                path=export_source_rel,
                set_id=set_id,
                asset_id=aid,
            )
        else:
            actual_export_sha = inspection.sha256
            if inspection.error:
                issues.add(
                    "invalid_export_image",
                    f"approved export for {aid} is not a recognized image",
                    path=export_source_rel,
                    set_id=set_id,
                    asset_id=aid,
                )

    explicit_export = _sha_candidate(
        approval_register_raw.get("export_sha256") if approval_register_raw else None,
        approved_raw.get("export_sha256"),
    )
    if (
        explicit_export is None
        and is_sha256(approved_raw.get("sha256"))
        and approved_raw.get("sha256") != master_sha
    ):
        explicit_export = approved_raw["sha256"]
    if explicit_export is not None:
        recorded_export: str | None = explicit_export
        export_state_hash = explicit_export
        if actual_export_sha is not None and actual_export_sha != explicit_export:
            issues.add(
                "export_hash_mismatch",
                f"approved export for {aid} does not match its recorded SHA-256",
                path=export_source_rel or relation,
                set_id=set_id,
                asset_id=aid,
            )
    elif actual_export_sha is not None:
        recorded_export = None
        export_state_hash = actual_export_sha
    else:
        issues.add(
            "missing_export_hash",
            f"approval for {aid} has no usable export hash",
            path=export_source_rel or relation,
            set_id=set_id,
            asset_id=aid,
        )
        recorded_export = None
        export_state_hash = master_sha

    suffix = PurePosixPath(relation).suffix.lower()
    if suffix not in {".png", ".webp"}:
        suffix = f".{asset.output.format.value}"
    project_export_rel = f"sets/{set_id}/exports/{aid}{suffix}"
    export_file = None
    if (
        export_source_rel is not None
        and export_source_path is not None
        and inspection is not None
        and export_source_path.is_file()
    ):
        _queue_file(
            files,
            role="export",
            source_rel=export_source_rel,
            destination_rel=project_export_rel,
            sha256=inspection.sha256,
            size=inspection.size,
        )
        export_file = {
            "source_path": export_source_rel,
            "destination_path": project_export_rel,
            "sha256": inspection.sha256,
            "size": inspection.size,
            "media_type": inspection.media_type,
            "width": inspection.width,
            "height": inspection.height,
        }

    figure = None
    raw_figure = approved_raw.get("figure")
    if isinstance(raw_figure, Mapping):
        cleaned = sanitize_portable(
            source_root,
            dict(raw_figure),
            issues,
            location=f"sets/{set_id}/approvals/{aid}/figure",
            set_id=set_id,
        )
        if isinstance(cleaned, dict) and cleaned:
            figure = cleaned
    elif (
        manifest_entry_raw is not None
        and isinstance(manifest_entry_raw.get("crown_row"), int)
        and isinstance(manifest_entry_raw.get("base_row"), int)
    ):
        figure = {
            "crown_row": manifest_entry_raw["crown_row"],
            "base_row": manifest_entry_raw["base_row"],
        }
        if isinstance(manifest_entry_raw.get("height"), int):
            figure["height"] = manifest_entry_raw["height"]

    approval_detail = {
        "attempt_number": attempt_number,
        "master_sha256": master_sha,
        "export_path": project_export_rel,
        "export_sha256": export_state_hash,
        "model": model,
        "specification_revision": inventory_sha,
        "actor": actor,
        "reviewer": reviewer,
        "timestamp": normalized_ts,
        "export_file": export_file,
        "actual_export_sha256": actual_export_sha,
        "recorded_export_sha256": recorded_export,
        "figure": figure,
        "export_format": asset.output.format.value,
        "export_width": (
            inspection.width if inspection and inspection.width is not None else asset.output.size[0]
        ),
        "export_height": (
            inspection.height if inspection and inspection.height is not None else asset.output.size[1]
        ),
        "master_source_path": master_rel,
    }
    export_meta = {
        "path": project_export_rel,
        "sha256": actual_export_sha,
        "recorded_sha256": export_state_hash,
        "source_path": (
            export_source_rel
            if export_source_rel is not None
            else (
                relation
                if isinstance(relation, str) and not Path(relation).is_absolute()
                else PurePosixPath(str(relation).replace("\\", "/")).name
            )
        ),
        "media_type": inspection.media_type if inspection is not None else None,
        "width": inspection.width if inspection is not None else None,
        "height": inspection.height if inspection is not None else None,
        "file_copied": export_file is not None,
    }
    return approval_detail, export_meta, figure


def _pending_review_from_record(
    record: Mapping[str, Any],
    *,
    fallback_timestamp: str,
    issues: IssueCollector,
    set_id: str,
) -> dict[str, Any] | None:
    raw = record.get("second_review")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        issues.add(
            "invalid_review_assignment",
            "second_review must be a JSON object",
            severity="warning",
            path=f"sets/{set_id}/state",
            set_id=set_id,
        )
        return None
    reviewer = raw.get("reviewer")
    if (
        not isinstance(reviewer, str)
        or reviewer.strip() == ""
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in reviewer.strip())
    ):
        issues.add(
            "invalid_reviewer_name",
            "second review reviewer name is missing or invalid",
            path=f"sets/{set_id}/state",
            set_id=set_id,
        )
        return None
    assigned_at = normalize_timestamp(raw.get("requested_at"))
    if assigned_at is None:
        issues.add(
            "invalid_review_timestamp",
            "second review requested_at is not a valid timestamp; using set creation time",
            severity="warning",
            path=f"sets/{set_id}/state",
            set_id=set_id,
        )
        assigned_at = fallback_timestamp
    return {
        "reviewer": reviewer.strip(),
        "assigned_by": DEFAULT_ACTOR,
        "assigned_at": assigned_at,
    }


def _parse_reference_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    token = value.strip().split()[0] if value.strip() else ""
    token = token.rstrip(".,;:()")
    try:
        return validate_asset_id(token)
    except ValidationFailed:
        return None


def _asset_snapshot(asset: AssetDefinition) -> dict[str, Any]:
    return {
        "id": asset.id,
        "title": asset.title,
        "kind": asset.kind,
        "order": asset.order,
        "generate": asset.generate,
        "output": {
            "size": list(asset.output.size),
            "source_size": (
                list(asset.output.source_size)
                if asset.output.source_size is not None
                else None
            ),
            "aspect": list(asset.output.aspect),
            "alpha": asset.output.alpha.value,
            "format": asset.output.format.value,
            "destination": str(asset.output.destination),
        },
        "references": list(asset.references),
        "groups": list(asset.groups),
        "mood": asset.mood,
        "acceptance": asset.acceptance,
    }


def _reference_lookup(
    source_set: SourceSet,
    approvals: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    lookup: dict[str, dict[str, Any]] = {}
    raw_approvals = _raw_entry_map(source_set, "assets/approvals.json")
    for asset_id, entry in raw_approvals.items():
        sha = _sha_candidate(entry.get("export_sha256"), entry.get("source_sha256"))
        if sha is not None:
            lookup[asset_id] = {"sha256": sha, "export_path": None, "media_type": None}
    for asset_id, approval in approvals.items():
        lookup[asset_id] = {
            "sha256": approval["export_sha256"],
            "export_path": approval["export_path"],
            "media_type": None,
        }
    return lookup


def _plan_attempt_entry(
    source_root: Path,
    source_set: SourceSet,
    asset: AssetDefinition,
    raw: Mapping[str, Any],
    attempt_number: int,
    *,
    assets_by_id: Mapping[str, AssetDefinition],
    ref_lookup: Mapping[str, Mapping[str, Any]],
    inventory_sha: str,
    issues: IssueCollector,
    files: dict[str, ImportFile],
    synthetic: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    set_id = source_set.set_id
    aid = asset.id
    if "prompt" in raw:
        raw_prompt = raw["prompt"]
        if isinstance(raw_prompt, str):
            prompt_text: str | None = raw_prompt
            prompt_path: str | None = "prompt.txt"
            prompt_sha256: str | None = sha256_text(raw_prompt)
            prompt_marker: str | None = None
        else:
            issues.add(
                "invalid_attempt_prompt",
                f"attempt {attempt_number} for {aid} has a non-string prompt",
                path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
                set_id=set_id,
                asset_id=aid,
            )
            prompt_text = None
            prompt_path = None
            prompt_sha256 = None
            prompt_marker = PROMPT_NOT_RECORDED
    else:
        prompt_text = None
        prompt_path = None
        prompt_sha256 = None
        prompt_marker = PROMPT_NOT_RECORDED

    raw_ts = raw.get("ts")
    if synthetic:
        completed_at = normalize_timestamp(raw_ts, fallback=source_set.created_at)
    else:
        completed_at = normalize_timestamp(raw_ts)
        if completed_at is None:
            issues.add(
                "invalid_attempt_timestamp",
                f"attempt {attempt_number} for {aid} has no valid timestamp; using set creation time",
                path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
                set_id=set_id,
                asset_id=aid,
            )
            completed_at = source_set.created_at
    raw_elapsed = raw.get("elapsed_s")
    elapsed_s = 0.0
    if isinstance(raw_elapsed, (int, float)) and not isinstance(raw_elapsed, bool):
        if math.isfinite(float(raw_elapsed)) and float(raw_elapsed) >= 0:
            elapsed_s = float(raw_elapsed)
        elif raw_elapsed is not None:
            issues.add(
                "invalid_attempt_elapsed",
                f"attempt {attempt_number} for {aid} has an invalid elapsed time",
                path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
                set_id=set_id,
                asset_id=aid,
            )
    elif raw_elapsed is not None:
        issues.add(
            "invalid_attempt_elapsed",
            f"attempt {attempt_number} for {aid} has an invalid elapsed time",
            path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
            set_id=set_id,
            asset_id=aid,
        )
    started_at = (
        timestamp_minus_seconds(completed_at, elapsed_s)
        if elapsed_s > 0
        else completed_at
    )
    model = _safe_model(raw.get("model"), [raw], attempt_number)
    if model is None:
        issues.add(
            "invalid_attempt_model",
            f"attempt {attempt_number} for {aid} has no valid model name",
            path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
            set_id=set_id,
            asset_id=aid,
        )
        model = "unknown"
    raw_cost = raw.get("cost")
    cost_usd: str | None = None
    if raw_cost is not None:
        valid_cost = False
        cost_decimal: Decimal | None = None
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
            try:
                cost_decimal = Decimal(str(raw_cost))
            except InvalidOperation:
                cost_decimal = None
            if (
                cost_decimal is not None
                and cost_decimal.is_finite()
                and cost_decimal >= 0
            ):
                valid_cost = True
        if valid_cost and cost_decimal is not None:
            cost_usd = format(cost_decimal, "f")
        else:
            issues.add(
                "invalid_attempt_cost",
                f"attempt {attempt_number} for {aid} has an invalid cost; treating as unknown",
                path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
                set_id=set_id,
                asset_id=aid,
            )
    raw_paths: list[tuple[str, Any]] = [("primary", raw.get("file"))]
    extra_files = raw.get("extra_files", [])
    if isinstance(extra_files, list):
        for extra in extra_files:
            raw_paths.append(("extra", extra))
    elif extra_files is not None:
        issues.add(
            "invalid_attempt_extra_files",
            f"attempt {attempt_number} for {aid} extra_files must be a list",
            path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
            set_id=set_id,
            asset_id=aid,
        )
    images: list[dict[str, Any]] = []
    for role, raw_path in raw_paths:
        if raw_path is None:
            if role == "primary":
                issues.add(
                    "missing_attempt_file",
                    f"attempt {attempt_number} for {aid} has no primary image path",
                    path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
                    set_id=set_id,
                    asset_id=aid,
                )
            continue
        source_rel, source_path = resolve_source_path(
            source_root,
            raw_path,
            issues,
            description=f"attempt {attempt_number} {role} image for {aid}",
            set_id=set_id,
            asset_id=aid,
            field="file" if role == "primary" else "extra_files",
        )
        if source_rel is None or source_path is None:
            continue
        if not source_path.is_file():
            issues.add(
                "missing_attempt_file",
                f"attempt {attempt_number} {role} image for {aid} is missing",
                path=source_rel,
                set_id=set_id,
                asset_id=aid,
            )
            continue
        inspection = inspect_image_file(source_path)
        if inspection is None:
            issues.add(
                "unreadable_attempt_image",
                f"attempt {attempt_number} {role} image for {aid} cannot be read",
                path=source_rel,
                set_id=set_id,
                asset_id=aid,
            )
            continue
        if inspection.error:
            issues.add(
                "invalid_attempt_image",
                f"attempt {attempt_number} {role} image for {aid} is not a readable PNG, JPEG, or WebP image",
                path=source_rel,
                set_id=set_id,
                asset_id=aid,
            )
            continue
        if role == "primary":
            recorded_width = raw.get("width")
            recorded_height = raw.get("height")
            if (
                isinstance(recorded_width, int)
                and not isinstance(recorded_width, bool)
                and isinstance(recorded_height, int)
                and not isinstance(recorded_height, bool)
                and (
                    recorded_width != inspection.width
                    or recorded_height != inspection.height
                )
            ):
                issues.add(
                    "image_dimension_mismatch",
                    f"attempt {attempt_number} primary image for {aid} dimensions differ from recorded {recorded_width}x{recorded_height}",
                    path=source_rel,
                    set_id=set_id,
                    asset_id=aid,
                )
            recorded_media = raw.get("media_type")
            if (
                isinstance(recorded_media, str)
                and inspection.media_type is not None
                and recorded_media != inspection.media_type
            ):
                issues.add(
                    "image_media_type_mismatch",
                    f"attempt {attempt_number} primary image for {aid} media type differs from recorded {recorded_media}",
                    path=source_rel,
                    set_id=set_id,
                    asset_id=aid,
                )
        index = len(images) + 1
        extension = _MEDIA_EXTENSIONS.get(inspection.media_type or "", ".png")
        filename = f"{index:02d}{extension}"
        destination_rel = (
            f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}/{filename}"
        )
        _queue_file(
            files,
            role="attempt_image",
            source_rel=source_rel,
            destination_rel=destination_rel,
            sha256=inspection.sha256,
            size=inspection.size,
        )
        images.append(
            {
                "source_path": source_rel,
                "destination_path": destination_rel,
                "filename": filename,
                "role": role,
                "sha256": inspection.sha256,
                "size": inspection.size,
                "media_type": inspection.media_type,
                "width": inspection.width,
                "height": inspection.height,
                "original_path": source_rel,
            }
        )

    attached: list[dict[str, Any]] = []
    missing_references: list[str] = []
    notes: list[str] = []
    if synthetic:
        notes.append("attempt reconstructed from approval record")
    raw_attached = raw.get("refs_attached", [])
    if isinstance(raw_attached, list):
        for item in raw_attached:
            reference_id = _parse_reference_id(item)
            if reference_id is None or reference_id not in assets_by_id:
                issues.add(
                    "invalid_attempt_reference",
                    f"attempt {attempt_number} for {aid} names an unknown attached reference",
                    severity="warning",
                    path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
                    set_id=set_id,
                    asset_id=aid,
                )
                notes.append(f"attached reference omitted: {item!r}")
                continue
            lookup = ref_lookup.get(reference_id)
            if lookup is None or not is_sha256(lookup.get("sha256")):
                issues.add(
                    "unresolved_attempt_reference",
                    f"attempt {attempt_number} for {aid} attached reference {reference_id} has no known hash",
                    severity="warning",
                    path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
                    set_id=set_id,
                    asset_id=aid,
                )
                notes.append(f"attached reference {reference_id} hash unavailable")
                continue
            attached.append(
                {
                    "asset_id": reference_id,
                    "sha256": lookup["sha256"],
                    "media_type": lookup.get("media_type"),
                    "export_path": lookup.get("export_path"),
                }
            )
    elif raw_attached is not None:
        issues.add(
            "invalid_attempt_references",
            f"attempt {attempt_number} for {aid} refs_attached must be a list",
            severity="warning",
            path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
            set_id=set_id,
            asset_id=aid,
        )
    raw_missing = raw.get("refs_missing", [])
    if isinstance(raw_missing, list):
        for item in raw_missing:
            reference_id = _parse_reference_id(item)
            if (
                reference_id is not None
                and reference_id in assets_by_id
                and reference_id not in missing_references
            ):
                missing_references.append(reference_id)
    elif raw_missing is not None:
        issues.add(
            "invalid_attempt_missing_references",
            f"attempt {attempt_number} for {aid} refs_missing must be a list",
            severity="warning",
            path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
            set_id=set_id,
            asset_id=aid,
        )

    copied_from: dict[str, Any] | None = None
    raw_copied = raw.get("copied_from")
    if isinstance(raw_copied, Mapping):
        cleaned = sanitize_portable(
            source_root,
            dict(raw_copied),
            issues,
            location=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}/copied_from",
            set_id=set_id,
        )
        if isinstance(cleaned, dict):
            copied_from = cleaned
    elif isinstance(raw_copied, str) and raw_copied.strip() != "":
        text = raw_copied.strip()
        match = re.match(r"^(?P<set>.+?) attempt #(?P<number>\d+)$", text)
        if match is not None:
            copied_from = {
                "set_id": match.group("set"),
                "asset_id": aid,
                "attempt_number": int(match.group("number")),
                "description": text,
            }
        else:
            copied_from = {"description": text}
    elif raw_copied is not None:
        issues.add(
            "invalid_copied_from",
            f"attempt {attempt_number} for {aid} copied_from is malformed",
            severity="warning",
            path=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}",
            set_id=set_id,
            asset_id=aid,
        )

    portable_record = sanitize_portable(
        source_root,
        {key: value for key, value in raw.items() if key != "prompt"},
        issues,
        location=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}/source_record",
        set_id=set_id,
    )
    if not images:
        unresolved_record = sanitize_portable(
            source_root,
            dict(raw),
            issues,
            location=f"sets/{set_id}/attempts/{aid}/{attempt_number:03d}/source_record",
            set_id=set_id,
        )
        if (
            isinstance(unresolved_record, dict)
            and prompt_text is not None
            and "prompt" not in unresolved_record
        ):
            unresolved_record["prompt"] = prompt_text
        return None, {
            "asset_id": aid,
            "attempt_number": attempt_number,
            "prompt_text": prompt_text,
            "prompt_path": prompt_path,
            "prompt_sha256": prompt_sha256,
            "prompt_unavailable_marker": prompt_marker,
            "record": unresolved_record,
        }
    specification = {
        "source": "exitwound",
        "source_record": portable_record,
        "asset": _asset_snapshot(asset),
        "inventory_sha256": inventory_sha,
        "synthesized_from_approval": synthetic,
    }
    detail = {
        "attempt_number": attempt_number,
        "provider": PROVIDER,
        "model": model,
        "started_at": started_at,
        "completed_at": completed_at,
        "elapsed_s": elapsed_s,
        "cost_usd": cost_usd,
        "prompt_text": prompt_text,
        "prompt_path": prompt_path,
        "prompt_sha256": prompt_sha256,
        "prompt_unavailable_marker": prompt_marker,
        "images": images,
        "attached_references": attached,
        "missing_references": missing_references,
        "warnings": [],
        "notes": notes,
        "copied_from": copied_from,
        "specification": specification,
        "inventory_sha256": inventory_sha,
    }
    return detail, None


def _validate_register_paths(
    source_root: Path,
    source_set: SourceSet,
    assets: Sequence[AssetDefinition],
    raw_manifest: Mapping[str, Mapping[str, Any]],
    raw_provenance: Mapping[str, Mapping[str, Any]],
    issues: IssueCollector,
) -> None:
    set_id = source_set.set_id
    base = source_set.file_base if source_set.file_base is not None else source_root
    for asset in assets:
        aid = asset.id
        record = source_set.tool_records.get(aid)
        if not isinstance(record, Mapping):
            continue
        approved = record.get("approved")
        if not isinstance(approved, Mapping):
            continue
        manifest_entry = raw_manifest.get(aid)
        if isinstance(manifest_entry, Mapping) and isinstance(
            manifest_entry.get("path"), str
        ):
            raw_path = manifest_entry["path"]
            if manifest_entry.get("kind") == "REFERENCE":
                relation = raw_path
            elif raw_path.startswith("game/"):
                relation = raw_path
            else:
                relation = "game/" + raw_path
            source_rel, path = resolve_under_base(
                source_root,
                base,
                relation,
                issues,
                description=f"manifest entry for {aid}",
                set_id=set_id,
                asset_id=aid,
                field="path",
            )
            if path is not None:
                if not path.is_file():
                    issues.add(
                        "missing_manifest_file",
                        f"manifest entry path for {aid} is missing",
                        path=source_rel or relation,
                        set_id=set_id,
                        asset_id=aid,
                    )
                else:
                    try:
                        digest = sha256_file(path)
                    except IntegrityError:
                        digest = None
                    expected = manifest_entry.get("sha256")
                    if (
                        digest is not None
                        and is_sha256(expected)
                        and digest != expected
                    ):
                        issues.add(
                            "manifest_hash_mismatch",
                            f"manifest entry for {aid} does not match its recorded SHA-256",
                            path=source_rel or relation,
                            set_id=set_id,
                            asset_id=aid,
                        )
        provenance_entry = raw_provenance.get(aid)
        if isinstance(provenance_entry, Mapping) and isinstance(
            provenance_entry.get("selected_attempt"), str
        ):
            selected_rel, selected_path = resolve_source_path(
                source_root,
                provenance_entry["selected_attempt"],
                issues,
                description=f"provenance selected attempt for {aid}",
                set_id=set_id,
                asset_id=aid,
                field="selected_attempt",
            )
            if selected_path is not None and not selected_path.is_file():
                issues.add(
                    "missing_provenance_attempt_file",
                    f"provenance selected attempt for {aid} is missing",
                    path=selected_rel or "selected_attempt",
                    set_id=set_id,
                    asset_id=aid,
                )


def build_set_details(
    source_root: Path,
    document: Document4Import,
    rules: ExitWoundRules,
    inventory_sha: str,
    source_set: SourceSet,
    issues: IssueCollector,
    files_by_destination: dict[str, ImportFile],
) -> dict[str, Any]:
    set_id = source_set.set_id
    assets = document.assets
    assets_by_id = {asset.id: asset for asset in assets}
    raw_approvals = _raw_entry_map(source_set, "assets/approvals.json")
    raw_manifest = _raw_entry_map(source_set, "game/content/assets.json")
    raw_provenance = _raw_entry_map(source_set, "assets/source/provenance.json")
    portable_registers = _portable_registers(source_root, source_set, issues)
    _validate_register_paths(
        source_root,
        source_set,
        assets,
        raw_manifest,
        raw_provenance,
        issues,
    )

    approvals_detail: dict[str, dict[str, Any]] = {}
    source_assets: dict[str, dict[str, Any]] = {}
    review_assignments: dict[str, dict[str, Any]] = {}
    prompt_overrides: dict[str, str] = {}

    for asset in assets:
        aid = asset.id
        raw_record = source_set.tool_records.get(aid)
        tool_record = raw_record if isinstance(raw_record, Mapping) else {}
        review = _pending_review_from_record(
            tool_record,
            fallback_timestamp=source_set.created_at,
            issues=issues,
            set_id=set_id,
        )
        if review is not None:
            review_assignments[aid] = review
            source_assets.setdefault(aid, {})["review"] = review
        approval_detail, export_meta, figure = _approval_detail(
            source_root,
            source_set,
            asset,
            tool_record,
            raw_approvals.get(aid),
            raw_manifest.get(aid),
            inventory_sha,
            issues,
            files_by_destination,
        )
        if approval_detail is not None:
            approvals_detail[aid] = approval_detail
            approved_source = tool_record.get("approved")
            if isinstance(approved_source, Mapping):
                cleaned_approval = sanitize_portable(
                    source_root,
                    dict(approved_source),
                    issues,
                    location=f"sets/{set_id}/approvals/{aid}/source_record",
                    set_id=set_id,
                )
                if isinstance(cleaned_approval, dict) and cleaned_approval:
                    source_assets.setdefault(aid, {})[
                        "approval_record"
                    ] = cleaned_approval
        if export_meta is not None:
            source_assets.setdefault(aid, {})["export"] = export_meta
        if figure is not None:
            source_assets.setdefault(aid, {})["figure"] = figure
        source_master = _source_master_detail(
            source_root,
            source_set,
            asset,
            tool_record.get("approved")
            if isinstance(tool_record.get("approved"), Mapping)
            else None,
            raw_approvals.get(aid),
            issues,
            files_by_destination,
        )
        if source_master is not None:
            source_assets.setdefault(aid, {})["source_master"] = source_master
        if "prompt_override" in tool_record:
            override = tool_record["prompt_override"]
            if isinstance(override, str) and override.strip() != "":
                prompt_overrides[aid] = override
            elif override is not None:
                issues.add(
                    "invalid_prompt_override",
                    f"prompt override for {aid} must be a non-empty string",
                    path=f"sets/{set_id}/prompts/{aid}.txt",
                    set_id=set_id,
                    asset_id=aid,
                )

    ref_lookup = _reference_lookup(source_set, approvals_detail)
    attempts_by_asset: dict[str, list[dict[str, Any]]] = {}
    unresolved_attempts: list[dict[str, Any]] = []
    for asset in assets:
        aid = asset.id
        raw_record = source_set.tool_records.get(aid)
        tool_record = raw_record if isinstance(raw_record, Mapping) else {}
        raw_attempts = tool_record.get("attempts")
        if raw_attempts is None:
            attempts_list: list[Any] = []
        elif isinstance(raw_attempts, list):
            attempts_list = raw_attempts
        else:
            issues.add(
                "invalid_attempts_list",
                f"attempts for {aid} must be a list",
                path=f"sets/{set_id}/attempts",
                set_id=set_id,
                asset_id=aid,
            )
            attempts_list = []
        seen_numbers: set[int] = set()
        asset_attempts: list[dict[str, Any]] = []
        for raw_attempt in attempts_list:
            if not isinstance(raw_attempt, Mapping):
                issues.add(
                    "invalid_attempt_record",
                    f"attempt record for {aid} must be a JSON object",
                    severity="warning",
                    path=f"sets/{set_id}/attempts",
                    set_id=set_id,
                    asset_id=aid,
                )
                continue
            number = raw_attempt.get("n")
            if (
                isinstance(number, bool)
                or not isinstance(number, int)
                or number <= 0
            ):
                issues.add(
                    "invalid_attempt_number",
                    f"attempt for {aid} has an invalid attempt number",
                    path=f"sets/{set_id}/attempts",
                    set_id=set_id,
                    asset_id=aid,
                )
                continue
            if number in seen_numbers:
                issues.add(
                    "duplicate_attempt_number",
                    f"duplicate attempt number {number} for {aid}",
                    path=f"sets/{set_id}/attempts/{aid}/{number:03d}",
                    set_id=set_id,
                    asset_id=aid,
                )
                continue
            seen_numbers.add(number)
            detail, unresolved = _plan_attempt_entry(
                source_root,
                source_set,
                asset,
                raw_attempt,
                number,
                assets_by_id=assets_by_id,
                ref_lookup=ref_lookup,
                inventory_sha=inventory_sha,
                issues=issues,
                files=files_by_destination,
            )
            if detail is not None:
                asset_attempts.append(detail)
            if unresolved is not None:
                unresolved_attempts.append(unresolved)
        if aid in approvals_detail:
            approved_number = approvals_detail[aid]["attempt_number"]
            if approved_number not in seen_numbers:
                approved_raw = tool_record.get("approved")
                approved_map = (
                    approved_raw if isinstance(approved_raw, Mapping) else {}
                )
                synthetic_raw = {
                    "n": approved_number,
                    "file": approved_map.get("file"),
                    "model": approved_map.get("model"),
                    "cost": None,
                    "ts": approved_map.get("ts"),
                    "media_type": None,
                    "refs_attached": [],
                    "refs_missing": [],
                    "width": None,
                    "height": None,
                    "extra_files": [],
                    "elapsed_s": 0.0,
                }
                detail, unresolved = _plan_attempt_entry(
                    source_root,
                    source_set,
                    asset,
                    synthetic_raw,
                    approved_number,
                    assets_by_id=assets_by_id,
                    ref_lookup=ref_lookup,
                    inventory_sha=inventory_sha,
                    issues=issues,
                    files=files_by_destination,
                    synthetic=True,
                )
                if detail is not None:
                    asset_attempts.append(detail)
                if unresolved is not None:
                    unresolved_attempts.append(unresolved)
        if asset_attempts:
            asset_attempts.sort(key=lambda item: item["attempt_number"])
            attempts_by_asset[aid] = asset_attempts

    log_cleaned = sanitize_portable(
        source_root,
        list(source_set.log),
        issues,
        location=f"sets/{set_id}/log",
        set_id=set_id,
    )
    log = log_cleaned if isinstance(log_cleaned, list) else []

    unknown_records: dict[str, Any] = {}
    for aid, record in source_set.tool_records.items():
        if aid in assets_by_id or not isinstance(record, Mapping):
            continue
        cleaned = sanitize_portable(
            source_root,
            dict(record),
            issues,
            location=f"sets/{set_id}/unknown_assets/{aid}",
            set_id=set_id,
        )
        if isinstance(cleaned, dict) and cleaned:
            unknown_records[aid] = cleaned
            issues.add(
                "unknown_asset_record",
                f"set {set_id!r} contains a record for unknown asset {aid!r}",
                path=f"sets/{set_id}/state",
                set_id=set_id,
            )

    return {
        "set_id": set_id,
        "name": source_set.name,
        "created_at": source_set.created_at,
        "active": source_set.active,
        "origin": source_set.origin,
        "source_name": source_set.source_name or source_set.name,
        "legacy_note": source_set.legacy_note,
        "prompt_overrides": prompt_overrides,
        "approvals": approvals_detail,
        "review_assignments": review_assignments,
        "attempts": attempts_by_asset,
        "registers": portable_registers,
        "assets": {
            aid: meta for aid, meta in sorted(source_assets.items()) if meta
        },
        "log": log,
        "unresolved_attempts": unresolved_attempts,
        "unknown_asset_records": unknown_records,
    }
