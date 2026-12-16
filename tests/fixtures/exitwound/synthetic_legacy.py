"""Builder for a synthetic legacy-snapshot Exit Wound checkout."""

from __future__ import annotations

import copy
from pathlib import Path

from synthetic_common import (
    ASSET_IDS,
    DESTINATIONS,
    png_bytes,
    sha,
    sha_file,
    webp_bytes,
    write_base_checkout,
    write_bytes,
    write_json,
)

REGISTER_KEYS = (
    ("game/content/assets.json", "id"),
    ("assets/approvals.json", "asset_id"),
    ("assets/source/provenance.json", "asset_id"),
    ("licenses/assets.json", "asset_id"),
)


def _entry_for(entries: list[dict], key: str, asset_id: str) -> dict | None:
    return next((entry for entry in entries if entry.get(key) == asset_id), None)


def _blank_tool() -> dict:
    return {"status": "pending", "attempts": []}


def _snapshot_records(
    root: Path,
    asset_id: str,
    live_assets: dict,
    registers: dict[str, list[dict]],
    *,
    override_approved: dict | None = None,
    clear_approvals: bool = False,
) -> dict:
    tool = copy.deepcopy(live_assets.get(asset_id) or _blank_tool())
    approved = None if clear_approvals else (tool.get("approved") or override_approved)
    if override_approved is not None and not clear_approvals:
        approved = override_approved
    legacy_tool = {"status": "approved" if approved else "pending", "approved": approved}
    entries = {
        rel: _entry_for(registers.get(rel, []), key, asset_id)
        for rel, key in REGISTER_KEYS
    }
    dest_path = DESTINATIONS[asset_id]
    dest_file = root / dest_path
    source_path = f"assets/source/{asset_id}.png"
    source_file = root / source_path
    return {
        "tool": legacy_tool,
        "registers": entries,
        "destination": {
            "path": dest_path,
            "sha256": sha_file(dest_file) if dest_file.is_file() else None,
        },
        "source": {
            "path": source_path,
            "sha256": sha_file(source_file) if source_file.is_file() else None,
        },
    }


def _write_snapshot(
    root: Path,
    name: str,
    note: str,
    created: str,
    records: dict[str, dict],
    *,
    files: dict[str, bytes] | None = None,
    copy_live: bool = True,
) -> None:
    folder = root / "tools/imagegen/sets/full" / name
    write_json(
        folder / "set.json",
        {
            "format": 2,
            "kind": "full",
            "name": name,
            "created": created,
            "note": note,
            "assets": records,
        },
    )
    if files:
        for rel, data in files.items():
            write_bytes(folder / "files" / rel, data)
    if copy_live:
        for record in records.values():
            for slot in ("destination", "source"):
                item = record.get(slot)
                if not item or not item.get("sha256"):
                    continue
                source = root / item["path"]
                if source.is_file():
                    write_bytes(folder / "files" / item["path"], source.read_bytes())


def build_legacy_checkout(root: Path, *, matching_active: bool = True) -> dict:
    root = Path(root)
    doc_path = write_base_checkout(root)

    live_master = png_bytes(color=(21, 21, 21, 255))
    live_export = png_bytes(color=(22, 22, 22, 255))
    live_source = png_bytes(color=(23, 23, 23, 255))
    attempt_rel = "tools/imagegen/attempts/REF-PC/live-001.png"
    write_bytes(root / attempt_rel, live_master)
    write_bytes(root / DESTINATIONS["REF-PC"], live_export)
    write_bytes(root / "assets/source/REF-PC.png", live_source)

    live_attempt = {
        "n": 1,
        "file": attempt_rel,
        "model": "test/live-model",
        "cost": 0.01,
        "ts": "2026-12-02T08:10:00Z",
        "prompt": "Live REF-PC prompt.",
        "media_type": "image/png",
        "refs_attached": [],
        "refs_missing": [],
        "width": 8,
        "height": 8,
        "extra_files": [],
        "elapsed_s": 4.0,
    }
    live_state = {
        "version": 1,
        "assets": {
            "REF-PC": {
                "status": "approved",
                "attempts": [live_attempt],
                "approved": {
                    "n": 1,
                    "file": attempt_rel,
                    "dest": DESTINATIONS["REF-PC"],
                    "sha256": sha(live_export),
                    "master_sha256": sha(live_master),
                    "ts": "2026-12-02T08:11:00Z",
                    "model": "test/live-model",
                },
            }
        },
        "log": [],
    }
    write_json(root / "tools/imagegen/state.json", live_state)

    manifest = {
        "id": "REF-PC",
        "kind": "REFERENCE",
        "path": "assets/references/REF-PC.png",
        "width": 8,
        "height": 8,
        "alpha": False,
        "scene_uses": ["SC01"],
        "references": [],
        "approval": "APPROVED",
        "sha256": sha(live_export),
    }
    approval = {
        "asset_id": "REF-PC",
        "source_sha256": sha(live_source),
        "export_sha256": sha(live_export),
        "approved_by": "Operator (local imagegen approval)",
        "approved_date": "2026-12-02",
        "source_tool": "exitwound_imagegen via OpenRouter",
        "source_version": "test/live-model",
        "license_note": "Generated for Exit Wound using test/live-model.",
        "prompt_id": "REF-PC",
        "reference_hashes": {},
    }
    provenance = {
        "asset_id": "REF-PC",
        "path": "assets/source/REF-PC.png",
        "selected_attempt": attempt_rel,
        "attempt_number": 1,
        "selected_at": "2026-12-02T08:11:00Z",
        "attached_reference_hashes": {},
    }
    license_entry = {"asset_id": "REF-PC", "license_note": "License note REF-PC."}
    root_registers = {
        "game/content/assets.json": [manifest],
        "assets/approvals.json": [approval],
        "assets/source/provenance.json": [provenance],
        "licenses/assets.json": [license_entry],
    }
    for rel, entries in root_registers.items():
        write_json(root / rel, entries)

    records = {
        aid: _snapshot_records(root, aid, live_state["assets"], root_registers)
        for aid in ASSET_IDS
    }
    cleared_records = {
        aid: _snapshot_records(
            root, aid, live_state["assets"], root_registers, clear_approvals=True
        )
        for aid in ASSET_IDS
    }

    # The distinct "older" snapshot with one approved BG01 image.
    older_master = png_bytes(size=(16, 9), color=(41, 41, 41, 255))
    older_export = webp_bytes(color=(42, 42, 42, 255))
    older_source = png_bytes(size=(16, 9), color=(43, 43, 43, 255))
    older_attempt_rel = "tools/imagegen/attempts/BG01/older-001.png"
    write_bytes(root / older_attempt_rel, older_master)
    older_manifest = {
        "id": "BG01",
        "kind": "BACKGROUND",
        "path": "images/backgrounds/BG01.webp",
        "width": 16,
        "height": 9,
        "alpha": False,
        "scene_uses": ["SC01"],
        "references": [],
        "approval": "APPROVED",
        "sha256": sha(older_export),
    }
    older_approval = {
        "asset_id": "BG01",
        "source_sha256": sha(older_source),
        "export_sha256": sha(older_export),
        "approved_by": "Legacy Operator",
        "approved_date": "2026-12-01",
        "source_tool": "exitwound_imagegen via OpenRouter",
        "source_version": "test/legacy-model",
        "license_note": "Generated for Exit Wound using test/legacy-model.",
        "prompt_id": "BG01",
        "reference_hashes": {},
    }
    older_provenance = {
        "asset_id": "BG01",
        "path": "assets/source/BG01.png",
        "selected_attempt": older_attempt_rel,
        "attempt_number": 1,
        "selected_at": "2026-12-01T06:01:00Z",
        "attached_reference_hashes": {},
    }
    older_license = {"asset_id": "BG01", "license_note": "License note BG01."}
    older_records = {}
    for aid in ASSET_IDS:
        if aid == "BG01":
            older_records[aid] = {
                "tool": {
                    "status": "approved",
                    "approved": {
                        "n": 1,
                        "file": older_attempt_rel,
                        "dest": DESTINATIONS["BG01"],
                        "sha256": sha(older_export),
                        "master_sha256": sha(older_master),
                        "ts": "2026-12-01T06:01:00Z",
                        "model": "test/legacy-model",
                    },
                },
                "registers": {
                    "game/content/assets.json": older_manifest,
                    "assets/approvals.json": older_approval,
                    "assets/source/provenance.json": older_provenance,
                    "licenses/assets.json": older_license,
                },
                "destination": {
                    "path": DESTINATIONS["BG01"],
                    "sha256": sha(older_export),
                },
                "source": {
                    "path": "assets/source/BG01.png",
                    "sha256": sha(older_source),
                },
            }
        else:
            older_records[aid] = {
                "tool": {"status": "pending", "approved": None},
                "registers": {rel: None for rel, _ in REGISTER_KEYS},
                "destination": {
                    "path": DESTINATIONS[aid],
                    "sha256": None,
                },
                "source": {
                    "path": f"assets/source/{aid}.png",
                    "sha256": None,
                },
            }
    older_files = {
        DESTINATIONS["BG01"]: older_export,
        "assets/source/BG01.png": older_source,
    }
    _write_snapshot(
        root,
        "older",
        "",
        "2026-12-01T07:00:00+00:00",
        older_records,
        files=older_files,
        copy_live=False,
    )

    if matching_active:
        _write_snapshot(
            root,
            "firstset",
            "",
            "2026-12-02T08:49:01+00:00",
            records,
        )
        _write_snapshot(
            root,
            "secondset",
            "saved before starting a new set",
            "2026-12-02T08:49:30+00:00",
            records,
        )
        _write_snapshot(
            root,
            "set-001",
            "automatic backup before loading secondset",
            "2026-12-02T09:13:00+00:00",
            cleared_records,
        )
        _write_snapshot(
            root,
            "set-002",
            "automatic backup before loading secondset",
            "2026-12-02T10:00:00+00:00",
            records,
        )

    # Old character versions are never converted and must remain untouched.
    write_bytes(
        root / "tools/imagegen/sets/characters/nika-001/old.png",
        png_bytes(color=(44, 44, 44, 255)),
    )
    write_json(
        root / "tools/imagegen/config.local.json",
        {"model": "old/model", "api_key": "legacy-secret-key"},
    )

    return {
        "source_root": root,
        "document_path": doc_path,
        "live": {
            "master_sha": sha(live_master),
            "export_sha": sha(live_export),
            "source_sha": sha(live_source),
        },
        "older": {
            "master_sha": sha(older_master),
            "export_sha": sha(older_export),
            "source_sha": sha(older_source),
        },
    }
