"""In-memory conversion of legacy Exit Wound snapshot sets."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from assetgen.domain.models import AssetDefinition
from assetgen.importers.exitwound.document import Document4Import
from assetgen.importers.exitwound.state import (
    LEGACY_SETS_REL,
    REGISTERS,
    IssueCollector,
    LiveState,
    RegisterSnapshot,
    SourceFileRecord,
    SourceSet,
    active_file_records,
    file_mtime_iso,
    is_sha256,
    load_json_file,
    load_root_registers,
    normalize_timestamp,
    registers_from_records,
)
from assetgen.project.atomic import sha256_file

LEGACY_NEW_NOTE = "saved before starting a new set"
LEGACY_AUTO_PREFIX = "automatic backup before"


@dataclass(frozen=True, slots=True)
class LegacySkip:
    name: str
    reason: str
    code: str


@dataclass(frozen=True, slots=True)
class LegacyConversion:
    sets: tuple[SourceSet, ...]
    skipped: tuple[LegacySkip, ...]
    decisions: tuple[dict[str, Any], ...]
    ignored_character_versions: tuple[str, ...]


def _manifest_approved(manifest: Mapping[str, Any], asset_id: str) -> Mapping[str, Any] | None:
    assets = manifest.get("assets")
    if not isinstance(assets, Mapping):
        return None
    record = assets.get(asset_id)
    if not isinstance(record, Mapping):
        return None
    tool = record.get("tool")
    if not isinstance(tool, Mapping):
        return None
    approved = tool.get("approved")
    return approved if isinstance(approved, Mapping) else None


def _approved_count(
    manifest: Mapping[str, Any], assets_by_id: Mapping[str, AssetDefinition]
) -> int:
    assets = manifest.get("assets")
    if not isinstance(assets, Mapping):
        return 0
    return sum(
        1
        for asset_id in assets
        if asset_id in assets_by_id and _manifest_approved(manifest, asset_id)
    )


def _fingerprint(records: Mapping[str, Any]) -> dict[str, tuple[Any, ...]]:
    result: dict[str, tuple[Any, ...]] = {}
    for asset_id, record in records.items():
        if not isinstance(record, Mapping):
            continue
        tool = record.get("tool")
        approved = (
            tool.get("approved")
            if isinstance(tool, Mapping) and isinstance(tool.get("approved"), Mapping)
            else {}
        )
        destination = record.get("destination")
        source = record.get("source")
        result[asset_id] = (
            approved.get("sha256") if isinstance(approved, Mapping) else None,
            destination.get("sha256") if isinstance(destination, Mapping) else None,
            source.get("sha256") if isinstance(source, Mapping) else None,
            json.dumps(record.get("registers"), sort_keys=True),
        )
    return result


def _key(fingerprint: Mapping[str, Any]) -> str:
    return json.dumps(fingerprint, sort_keys=True)


def _manifest_fingerprint(manifest: Mapping[str, Any]) -> dict[str, tuple[Any, ...]]:
    assets = manifest.get("assets")
    if not isinstance(assets, Mapping):
        return {}
    return _fingerprint(assets)


def _register_entry(
    snapshot: RegisterSnapshot, asset_id: str
) -> dict[str, Any] | None:
    for entry in snapshot.entries:
        if entry.get(snapshot.key) == asset_id:
            return dict(entry)
    return None


def _live_records(
    source_root: Path,
    document: Document4Import,
    live: LiveState,
    registers: Mapping[str, RegisterSnapshot],
) -> tuple[dict[str, Any], list[str]]:
    assets_by_id = {asset.id: asset for asset in document.assets}
    manifest_entries = {
        entry.get(snapshot.key): entry
        for snapshot in (registers.get("game/content/assets.json"),)
        if snapshot is not None
        for entry in snapshot.entries
        if isinstance(entry.get(snapshot.key), str)
    }
    provenance_entries = {
        entry.get(snapshot.key): entry
        for snapshot in (registers.get("assets/source/provenance.json"),)
        if snapshot is not None
        for entry in snapshot.entries
        if isinstance(entry.get(snapshot.key), str)
    }
    ids = [asset.id for asset in document.assets]
    for asset_id in live.assets:
        if asset_id not in ids:
            ids.append(asset_id)
    for rel, key in REGISTERS:
        snapshot = registers.get(rel)
        if snapshot is None:
            continue
        for entry in snapshot.entries:
            asset_id = entry.get(key)
            if isinstance(asset_id, str) and asset_id not in ids:
                ids.append(asset_id)

    records: dict[str, Any] = {}
    for asset_id in ids:
        if asset_id in live.assets:
            tool = copy.deepcopy(live.assets[asset_id])
        else:
            tool = {"status": "pending", "attempts": []}
        entry_map = {}
        for rel, _key_name in REGISTERS:
            snapshot = registers.get(rel)
            entry_map[rel] = (
                _register_entry(snapshot, asset_id) if snapshot is not None else None
            )
        if asset_id in assets_by_id:
            destination_path: str | None = str(
                assets_by_id[asset_id].output.destination
            )
        else:
            manifest_entry = manifest_entries.get(asset_id)
            if isinstance(manifest_entry, Mapping) and isinstance(
                manifest_entry.get("path"), str
            ):
                if manifest_entry.get("kind") == "REFERENCE":
                    destination_path = manifest_entry["path"]
                else:
                    destination_path = "game/" + manifest_entry["path"]
            else:
                destination_path = None
        destination_file = (
            source_root / destination_path if destination_path is not None else None
        )
        destination_sha = None
        if destination_file is not None and destination_file.is_file():
            destination_sha = sha256_file(destination_file)
        provenance_entry = provenance_entries.get(asset_id)
        if (
            isinstance(provenance_entry, Mapping)
            and isinstance(provenance_entry.get("path"), str)
        ):
            source_path = provenance_entry["path"]
        else:
            source_path = f"assets/source/{asset_id}.png"
        source_file = source_root / source_path
        source_sha = None
        if source_file.is_file():
            source_sha = sha256_file(source_file)
        records[asset_id] = {
            "tool": tool,
            "registers": entry_map,
            "destination": (
                {"path": destination_path, "sha256": destination_sha}
                if destination_path is not None
                else None
            ),
            "source": {"path": source_path, "sha256": source_sha},
        }
    return records, ids


def _empty_set_records(
    ids: list[str],
    document: Document4Import,
    registers: Mapping[str, RegisterSnapshot],
) -> dict[str, Any]:
    assets_by_id = {asset.id: asset for asset in document.assets}
    manifest_snapshot = registers.get("game/content/assets.json")
    manifest_map: dict[str, dict[str, Any]] = {}
    if manifest_snapshot is not None:
        for entry in manifest_snapshot.entries:
            value = entry.get(manifest_snapshot.key)
            if isinstance(value, str):
                manifest_map[value] = dict(entry)
    records: dict[str, Any] = {}
    for asset_id in ids:
        manifest_entry = manifest_map.get(asset_id)
        if asset_id in assets_by_id:
            destination_path: str | None = str(
                assets_by_id[asset_id].output.destination
            )
        elif manifest_entry is not None and isinstance(
            manifest_entry.get("path"), str
        ):
            destination_path = (
                manifest_entry["path"]
                if manifest_entry.get("kind") == "REFERENCE"
                else "game/" + manifest_entry["path"]
            )
        else:
            destination_path = None
        records[asset_id] = {
            "tool": {"status": "pending", "attempts": []},
            "registers": {
                rel: manifest_entry if rel == "game/content/assets.json" else None
                for rel, _key_name in REGISTERS
            },
            "destination": (
                {"path": destination_path, "sha256": None}
                if destination_path is not None
                else None
            ),
            "source": {"path": f"assets/source/{asset_id}.png", "sha256": None},
        }
    return records


def convert_legacy_sets(
    source_root: Path,
    document: Document4Import,
    live: LiveState,
    issues: IssueCollector,
) -> LegacyConversion:
    legacy_dir = source_root / LEGACY_SETS_REL
    full_dir = legacy_dir / "full"
    chars_dir = legacy_dir / "characters"
    manifests: list[tuple[str, dict[str, Any]]] = []
    if full_dir.is_dir():
        try:
            entries = sorted(full_dir.iterdir(), key=lambda path: path.name)
        except OSError:
            entries = []
        for folder in entries:
            if folder.name.startswith(".") or not folder.is_dir():
                continue
            path = folder / "set.json"
            if not path.is_file():
                continue
            data = load_json_file(
                path,
                issues,
                description=f"{LEGACY_SETS_REL}/full/{folder.name}/set.json",
            )
            if not isinstance(data, Mapping):
                if data is not None:
                    issues.add(
                        "invalid_legacy_manifest",
                        f"legacy snapshot {folder.name!r} set.json must be a JSON object",
                        path=f"{LEGACY_SETS_REL}/full/{folder.name}/set.json",
                    )
                continue
            if not isinstance(data.get("name"), str) or data["name"] == "":
                issues.add(
                    "invalid_legacy_manifest",
                    f"legacy snapshot {folder.name!r} has no name",
                    path=f"{LEGACY_SETS_REL}/full/{folder.name}/set.json",
                )
                continue
            if not isinstance(data.get("assets"), Mapping):
                issues.add(
                    "invalid_legacy_manifest",
                    f"legacy snapshot {folder.name!r} has no assets object",
                    path=f"{LEGACY_SETS_REL}/full/{folder.name}/set.json",
                )
                continue
            manifests.append((folder.name, dict(data)))
    manifests.sort(
        key=lambda pair: (str(pair[1].get("created") or ""), str(pair[1].get("name")))
    )
    character_versions: tuple[str, ...] = ()
    if chars_dir.is_dir():
        try:
            character_versions = tuple(
                sorted(
                    child.name
                    for child in chars_dir.iterdir()
                    if not child.name.startswith(".") and child.is_dir()
                )
            )
        except OSError:
            character_versions = ()

    assets_by_id = {asset.id: asset for asset in document.assets}
    registers = load_root_registers(source_root, issues)
    active_exports, active_sources = active_file_records(document, registers)
    live_records, all_ids = _live_records(
        source_root, document, live, registers
    )
    live_key = _key(_fingerprint(live_records))

    used_names: set[str] = set()
    skipped: list[LegacySkip] = []
    decisions: list[dict[str, Any]] = []
    created: dict[str, str | None] = {}

    def unique(name: str) -> str:
        base = name
        counter = 2
        candidate = name
        while candidate in used_names:
            candidate = f"{base}-{counter}"
            counter += 1
        used_names.add(candidate)
        return candidate

    named: list[tuple[str, dict[str, Any]]] = []
    new_sets: list[tuple[str, dict[str, Any]]] = []
    automatic: list[tuple[str, dict[str, Any]]] = []
    for folder_name, manifest in manifests:
        note = manifest.get("note")
        note_text = note if isinstance(note, str) else ""
        if note_text == LEGACY_NEW_NOTE:
            new_sets.append((folder_name, manifest))
        elif note_text.startswith(LEGACY_AUTO_PREFIX):
            automatic.append((folder_name, manifest))
        else:
            named.append((folder_name, manifest))

    active_name: str | None = None
    active_created: str | None = None
    kept: list[tuple[str, str, dict[str, Any]]] = []
    holder: dict[str, str] = {}

    for folder_name, manifest in named:
        fingerprint = _manifest_fingerprint(manifest)
        key = _key(fingerprint)
        source_name = manifest["name"]
        if active_name is None and key == live_key:
            chosen = unique(source_name)
            active_name = chosen
            active_created = manifest.get("created")
            created[chosen] = active_created
            holder.setdefault(key, chosen)
            decisions.append(
                {
                    "source_name": source_name,
                    "action": "active",
                    "set_id": chosen,
                    "created": active_created,
                    "reason": "matches the current working images",
                }
            )
        else:
            chosen = unique(source_name)
            kept.append((chosen, folder_name, manifest))
            created[chosen] = manifest.get("created")
            holder.setdefault(key, chosen)
            decisions.append(
                {
                    "source_name": source_name,
                    "action": "kept",
                    "set_id": chosen,
                    "created": manifest.get("created"),
                    "reason": "named snapshot",
                }
            )
    holder.setdefault(live_key, "your current images")

    empty_sets: list[str] = []
    for folder_name, manifest in new_sets:
        source_name = manifest["name"]
        chosen = unique(source_name)
        empty_sets.append(chosen)
        created[chosen] = manifest.get("created")
        decisions.append(
            {
                "source_name": source_name,
                "action": "empty",
                "set_id": chosen,
                "created": manifest.get("created"),
                "reason": "intentionally empty set created with new",
            }
        )
        fingerprint = _manifest_fingerprint(manifest)
        key = _key(fingerprint)
        same = holder.get(key)
        if same is not None:
            reason = (
                "the copy of the images stored under this snapshot duplicating "
                f"the images already held by {same}"
            )
            skipped.append(LegacySkip(source_name, reason, "duplicate_copy"))
            decisions.append(
                {
                    "source_name": source_name,
                    "action": "skipped",
                    "set_id": None,
                    "created": manifest.get("created"),
                    "reason": reason,
                }
            )
        else:
            extra = unique(source_name + "-before-new")
            kept.append((extra, folder_name, manifest))
            created[extra] = manifest.get("created")
            holder[key] = extra
            decisions.append(
                {
                    "source_name": source_name,
                    "action": "kept_before_new",
                    "set_id": extra,
                    "created": manifest.get("created"),
                    "reason": "distinct copy stored before starting a new set",
                }
            )

    named_or_new_ids = {id(manifest) for _, manifest in named + new_sets}
    for folder_name, manifest in manifests:
        if id(manifest) in named_or_new_ids:
            continue
        source_name = manifest["name"]
        fingerprint = _manifest_fingerprint(manifest)
        key = _key(fingerprint)
        same = holder.get(key)
        if new_sets and _approved_count(manifest, assets_by_id) == 0:
            empty_target = empty_sets[0] if empty_sets else ""
            reason = (
                "automatic backup with every approval cleared, replaced by "
                f"the empty set {empty_target}"
            )
            skipped.append(LegacySkip(source_name, reason, "cleared_approvals"))
            decisions.append(
                {
                    "source_name": source_name,
                    "action": "skipped",
                    "set_id": None,
                    "created": manifest.get("created"),
                    "reason": reason,
                }
            )
        elif same is not None:
            reason = (
                "automatic backup duplicating the images already held by "
                f"{same}"
            )
            skipped.append(LegacySkip(source_name, reason, "duplicate_backup"))
            decisions.append(
                {
                    "source_name": source_name,
                    "action": "skipped",
                    "set_id": None,
                    "created": manifest.get("created"),
                    "reason": reason,
                }
            )
        else:
            chosen = unique(source_name)
            kept.append((chosen, folder_name, manifest))
            created[chosen] = manifest.get("created")
            holder.setdefault(key, chosen)
            decisions.append(
                {
                    "source_name": source_name,
                    "action": "kept",
                    "set_id": chosen,
                    "created": manifest.get("created"),
                    "reason": "distinct automatic backup",
                }
            )

    if active_name is None:
        active_name = unique("current")
        active_created = file_mtime_iso(source_root / "tools/imagegen/state.json")
        created[active_name] = active_created
        decisions.append(
            {
                "source_name": "current",
                "action": "active",
                "set_id": active_name,
                "created": active_created,
                "reason": "no legacy snapshot matched the current working images",
            }
        )

    def _created_for(name: str) -> str:
        value = created.get(name)
        if isinstance(value, str) and value != "":
            return value
        return file_mtime_iso(source_root / "tools/imagegen/state.json")

    sets: list[SourceSet] = []
    # Active set uses the live working state and root files.
    active_created_normalized = (
        normalize_timestamp(active_created)
        or _created_for(active_name)
    )
    sets.append(
        SourceSet(
            set_id=active_name,
            name=active_name,
            created_at=active_created_normalized,
            active=True,
            origin="legacy-active",
            tool_records=live.assets,
            registers=registers,
            log=live.log,
            export_files=active_exports,
            source_files=active_sources,
            file_base=source_root,
            source_name=active_name,
            legacy_note=None,
        )
    )

    for chosen, folder_name, manifest in kept:
        records = manifest.get("assets")
        records_map = records if isinstance(records, Mapping) else {}
        tool_records: dict[str, dict[str, Any]] = {}
        for asset_id, record in records_map.items():
            if isinstance(asset_id, str) and isinstance(record, Mapping):
                tool = record.get("tool")
                tool_records[asset_id] = dict(tool) if isinstance(tool, Mapping) else {}
        export_files = {
            asset_id: item
            for asset_id, item in _slot_records(records_map, "destination").items()
        }
        source_files = _slot_records(records_map, "source")
        sets.append(
            SourceSet(
                set_id=chosen,
                name=chosen,
                created_at=normalize_timestamp(created.get(chosen))
                or _created_for(chosen),
                active=False,
                origin="legacy-kept",
                tool_records=tool_records,
                registers=registers_from_records(
                    records_map, manifest.get("register_order"), issues, set_id=chosen
                ),
                log=tuple(
                    item
                    for item in (manifest.get("log") or [])
                    if isinstance(item, Mapping)
                )
                if isinstance(manifest.get("log"), list)
                else (),
                export_files=export_files,
                source_files=source_files,
                file_base=legacy_dir / "full" / folder_name / "files",
                source_name=manifest.get("name"),
                legacy_note=manifest.get("note")
                if isinstance(manifest.get("note"), str)
                else None,
            )
        )

    for set_name in empty_sets:
        empty_records = _empty_set_records(all_ids, document, registers)
        sets.append(
            SourceSet(
                set_id=set_name,
                name=set_name,
                created_at=normalize_timestamp(created.get(set_name))
                or _created_for(set_name),
                active=False,
                origin="legacy-empty",
                tool_records={
                    asset_id: record["tool"]
                    for asset_id, record in empty_records.items()
                },
                registers=registers_from_records(
                    empty_records, None, issues, set_id=set_name
                ),
                log=(),
                export_files={},
                source_files={},
                file_base=None,
                source_name=set_name,
                legacy_note=LEGACY_NEW_NOTE,
            )
        )

    return LegacyConversion(
        sets=tuple(sets),
        skipped=tuple(skipped),
        decisions=tuple(decisions),
        ignored_character_versions=character_versions,
    )


def _slot_records(records: Mapping[str, Any], slot: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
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
