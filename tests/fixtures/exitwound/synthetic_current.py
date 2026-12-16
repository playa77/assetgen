"""Builder for a synthetic current-state Exit Wound checkout."""

from __future__ import annotations

import json
from pathlib import Path

from synthetic_common import (
    ASSET_IDS,
    DESTINATIONS,
    jpeg_bytes,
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


def _blank_tool() -> dict:
    return {"status": "pending", "attempts": []}


def _manifest_entry(
    asset_id: str,
    export_sha: str,
    *,
    path: str | None = None,
    references: list[str] | None = None,
    figure: dict | None = None,
) -> dict:
    entries = {
        "REF-PC": ("REFERENCE", "assets/references/REF-PC.png", 8, 8, False, ["SC01"], []),
        "REF-NI": ("REFERENCE", "assets/references/REF-NI.png", 8, 8, False, ["SC02"], []),
        "BG01": (
            "BACKGROUND",
            "images/backgrounds/BG01.webp",
            16,
            9,
            False,
            ["SC01", "SC02"],
            ["REF-PC"],
        ),
        "CH-NI-neutral": (
            "SPRITE",
            "images/characters/CH-NI-neutral.png",
            8,
            8,
            True,
            ["SC02"],
            ["REF-NI"],
        ),
    }
    kind, default_path, width, height, alpha, scenes, refs = entries[asset_id]
    entry = {
        "id": asset_id,
        "kind": kind,
        "path": path or default_path,
        "width": width,
        "height": height,
        "alpha": alpha,
        "scene_uses": scenes,
        "references": list(references) if references is not None else refs,
        "approval": "APPROVED",
        "sha256": export_sha,
    }
    if figure is not None:
        entry.update(figure)
    return entry


def _approval_entry(
    asset_id: str,
    source_sha: str,
    export_sha: str,
    model: str,
    *,
    approved_by: str = "Operator (local imagegen approval)",
) -> dict:
    return {
        "asset_id": asset_id,
        "source_sha256": source_sha,
        "export_sha256": export_sha,
        "approved_by": approved_by,
        "approved_date": "2026-12-01",
        "source_tool": "exitwound_imagegen via OpenRouter",
        "source_version": model,
        "license_note": f"Generated for Exit Wound using {model}.",
        "prompt_id": asset_id,
        "reference_hashes": {},
    }


def _provenance_entry(
    asset_id: str,
    attempt_rel: str,
    attempt_number: int,
    selected_at: str,
) -> dict:
    return {
        "asset_id": asset_id,
        "path": f"assets/source/{asset_id}.png",
        "selected_attempt": attempt_rel,
        "attempt_number": attempt_number,
        "selected_at": selected_at,
        "attached_reference_hashes": {},
    }


def _license_entry(asset_id: str) -> dict:
    return {
        "asset_id": asset_id,
        "license_note": f"License note for {asset_id}.",
    }


def _registers_by_asset(
    manifests: dict[str, dict],
    approvals: dict[str, dict],
    provenance: dict[str, dict],
    licenses: dict[str, dict],
) -> dict[str, dict[str, dict | None]]:
    grouped: dict[str, dict[str, dict | None]] = {}
    for asset_id in ASSET_IDS:
        grouped[asset_id] = {
            "game/content/assets.json": manifests.get(asset_id),
            "assets/approvals.json": approvals.get(asset_id),
            "assets/source/provenance.json": provenance.get(asset_id),
            "licenses/assets.json": licenses.get(asset_id),
        }
    return grouped


def build_current_checkout(root: Path) -> dict:
    root = Path(root)
    doc_path = write_base_checkout(root)

    # Valid image bytes.
    source_bytes = {
        aid: png_bytes(color=(10 + i * 7, 20, 30, 255))
        for i, aid in enumerate(ASSET_IDS)
    }
    master_bytes = {
        "REF-PC-1": png_bytes(color=(1, 1, 1, 255)),
        "REF-PC-1-extra": jpeg_bytes(color=(2, 2, 2)),
        "REF-PC-2": png_bytes(color=(3, 3, 3, 255)),
        "REF-NI": png_bytes(color=(4, 4, 4, 255)),
        "BG01": png_bytes(size=(16, 9), color=(5, 5, 5, 255)),
        "CH": png_bytes(color=(7, 7, 7, 255)),
        "spare": png_bytes(color=(9, 9, 9, 255)),
    }
    export_bytes = {
        "REF-PC": png_bytes(color=(11, 11, 11, 255)),
        "REF-NI": png_bytes(color=(12, 12, 12, 255)),
        "BG01": webp_bytes(color=(13, 13, 13, 255)),
        "CH-NI-neutral": png_bytes(color=(14, 14, 14, 255)),
        "spare": png_bytes(color=(15, 15, 15, 255)),
    }
    spare_source = png_bytes(color=(16, 16, 16, 255))

    for aid, data in source_bytes.items():
        write_bytes(root / "assets/source" / f"{aid}.png", data)
    for aid, data in export_bytes.items():
        if aid != "spare":
            write_bytes(root / DESTINATIONS[aid], data)

    attempt_root = root / "tools/imagegen/attempts"
    write_bytes(attempt_root / "REF-PC/001-primary.png", master_bytes["REF-PC-1"])
    write_bytes(attempt_root / "REF-PC/001-extra.jpg", master_bytes["REF-PC-1-extra"])
    write_bytes(attempt_root / "REF-PC/002-primary.png", master_bytes["REF-PC-2"])
    write_bytes(attempt_root / "REF-PC/spare-001.png", master_bytes["spare"])
    write_bytes(attempt_root / "REF-NI/001-primary.png", master_bytes["REF-NI"])
    write_bytes(attempt_root / "BG01/001-primary.png", master_bytes["BG01"])
    write_bytes(attempt_root / "CH-NI-neutral/001-primary.png", master_bytes["CH"])

    # State records for the active set.
    ref_pc_attempt1 = {
        "n": 1,
        "file": str(attempt_root / "REF-PC/001-primary.png"),
        "model": "test/flux",
        "cost": 0.014,
        "ts": "2026-12-01T09:00:00",
        "media_type": "image/png",
        "refs_attached": [],
        "refs_missing": [],
        "width": 8,
        "height": 8,
        "extra_files": [str(attempt_root / "REF-PC/001-extra.jpg")],
        "elapsed_s": 12.5,
    }
    ref_pc_attempt2 = {
        "n": 2,
        "file": "tools/imagegen/attempts/REF-PC/002-primary.png",
        "model": "test/flux",
        "cost": None,
        "ts": "2026-12-01T09:05:00+00:00",
        "prompt": "Second REF-PC prompt text.",
        "media_type": "image/png",
        "refs_attached": ["REF-NI (REF-NI.png)"],
        "refs_missing": [],
        "width": 8,
        "height": 8,
        "extra_files": [],
        "elapsed_s": 8.0,
        "copied_from": "spare attempt #1",
    }
    ref_pc_approved = {
        "n": 1,
        "file": str(attempt_root / "REF-PC/001-primary.png"),
        "dest": str(root / DESTINATIONS["REF-PC"]),
        "sha256": sha(export_bytes["REF-PC"]),
        "master_sha256": sha(master_bytes["REF-PC-1"]),
        "export": "copied",
        "ts": "2026-12-01T09:02:00",
        "model": "test/flux",
        "reviewer": "Riley",
    }
    note_attempt = {
        "n": 1,
        "file": "tools/imagegen/attempts/REF-NI/001-primary.png",
        "model": "test/flux",
        "cost": None,
        "ts": "2026-12-01T09:10:00Z",
        "prompt": "REF-NI prompt text.",
        "media_type": "image/png",
        "refs_attached": [],
        "refs_missing": [],
        "width": 8,
        "height": 8,
        "extra_files": [],
        "elapsed_s": 5.0,
    }
    bg_attempt = {
        "n": 1,
        "file": "tools/imagegen/attempts/BG01/001-primary.png",
        "model": "test/bg",
        "cost": 0.02,
        "ts": "2026-12-01T10:00:00Z",
        "prompt": "BG01 prompt text.",
        "media_type": "image/png",
        "refs_attached": ["REF-PC (REF-PC.png)"],
        "refs_missing": [],
        "width": 16,
        "height": 9,
        "extra_files": [],
        "elapsed_s": 7.5,
    }
    ch_attempt = {
        "n": 1,
        "file": "tools/imagegen/attempts/CH-NI-neutral/001-primary.png",
        "model": "test/sprite",
        "cost": 0.03,
        "ts": "2026-12-01T10:20:00Z",
        "prompt": "CH-NI-neutral prompt text.",
        "media_type": "image/png",
        "refs_attached": ["REF-NI (REF-NI.png)"],
        "refs_missing": [],
        "width": 8,
        "height": 8,
        "extra_files": [],
        "elapsed_s": 6.0,
    }

    state = {
        "version": 1,
        "assets": {
            "REF-PC": {
                "status": "approved",
                "prompt_override": "Edited REF-PC prompt for active set.",
                "attempts": [ref_pc_attempt1, ref_pc_attempt2],
                "approved": ref_pc_approved,
            },
            "REF-NI": {
                "status": "approved",
                "attempts": [note_attempt],
                "approved": {
                    "n": 1,
                    "file": "tools/imagegen/attempts/REF-NI/001-primary.png",
                    "dest": str(root / DESTINATIONS["REF-NI"]),
                    "sha256": sha(export_bytes["REF-NI"]),
                    "master_sha256": sha(master_bytes["REF-NI"]),
                    "ts": "2026-12-01T09:11:00Z",
                    "model": "test/flux",
                },
            },
            "BG01": {
                "status": "approved",
                "attempts": [bg_attempt],
                "approved": {
                    "n": 1,
                    "file": "tools/imagegen/attempts/BG01/001-primary.png",
                    "dest": str(root / DESTINATIONS["BG01"]),
                    "sha256": sha(master_bytes["BG01"]),
                    "ts": "2026-12-01T10:02:00Z",
                    "model": "test/bg",
                },
                "second_review": {
                    "reviewer": "Alex",
                    "requested_at": "2026-12-01T10:05:00+00:00",
                },
            },
            "CH-NI-neutral": {
                "status": "approved",
                "attempts": [ch_attempt],
                "approved": {
                    "n": 1,
                    "file": "tools/imagegen/attempts/CH-NI-neutral/001-primary.png",
                    "dest": str(root / DESTINATIONS["CH-NI-neutral"]),
                    "sha256": sha(export_bytes["CH-NI-neutral"]),
                    "master_sha256": sha(master_bytes["CH"]),
                    "ts": "2026-12-01T10:22:00Z",
                    "model": "test/sprite",
                    "figure": {"crown_row": 1, "base_row": 6, "height": 8},
                },
            },
        },
        "log": [
            {
                "ts": "2026-12-01T09:00:00",
                "asset": "REF-PC",
                "model": "test/flux",
                "cost": 0.014,
                "file": str(attempt_root / "REF-PC/001-primary.png"),
            }
        ],
    }
    write_json(root / "tools/imagegen/state.json", state)

    # Root registers, with deliberate non-document entry ordering.
    manifests = {
        "REF-PC": _manifest_entry("REF-PC", sha(export_bytes["REF-PC"])),
        "REF-NI": _manifest_entry("REF-NI", sha(export_bytes["REF-NI"])),
        "BG01": _manifest_entry("BG01", sha(export_bytes["BG01"])),
        "CH-NI-neutral": _manifest_entry(
            "CH-NI-neutral",
            sha(export_bytes["CH-NI-neutral"]),
            figure={"crown_row": 1, "base_row": 6},
        ),
    }
    models = {
        "REF-PC": "test/flux",
        "REF-NI": "test/flux",
        "BG01": "test/bg",
        "CH-NI-neutral": "test/sprite",
    }
    approvals = {
        aid: _approval_entry(
            aid, sha(source_bytes[aid]), sha(export_bytes[aid]), models[aid]
        )
        for aid in ASSET_IDS
    }
    provenance = {
        "REF-PC": _provenance_entry(
            "REF-PC", "tools/imagegen/attempts/REF-PC/001-primary.png", 1, "2026-12-01T09:02:00Z"
        ),
        "REF-NI": _provenance_entry(
            "REF-NI", "tools/imagegen/attempts/REF-NI/001-primary.png", 1, "2026-12-01T09:11:00Z"
        ),
        "BG01": _provenance_entry(
            "BG01", "tools/imagegen/attempts/BG01/001-primary.png", 1, "2026-12-01T10:02:00Z"
        ),
        "CH-NI-neutral": _provenance_entry(
            "CH-NI-neutral",
            "tools/imagegen/attempts/CH-NI-neutral/001-primary.png",
            1,
            "2026-12-01T10:22:00Z",
        ),
    }
    licenses = {aid: _license_entry(aid) for aid in ASSET_IDS}
    manifest_order = ["BG01", "REF-PC", "REF-NI", "CH-NI-neutral"]
    approval_order = ["REF-NI", "REF-PC", "BG01", "CH-NI-neutral"]
    provenance_order = ["REF-PC", "BG01", "REF-NI", "CH-NI-neutral"]
    license_order = ["BG01", "REF-PC", "REF-NI", "CH-NI-neutral"]
    root_registers = {
        "game/content/assets.json": [manifests[i] for i in manifest_order],
        "assets/approvals.json": [approvals[i] for i in approval_order],
        "assets/source/provenance.json": [provenance[i] for i in provenance_order],
        "licenses/assets.json": [licenses[i] for i in license_order],
    }
    for rel, entries in root_registers.items():
        write_json(root / rel, entries)

    # Inactive "spare" set.
    grouped = _registers_by_asset(manifests, approvals, provenance, licenses)
    spare_records = {}
    for aid in ASSET_IDS:
        spare_records[aid] = {
            "tool": _blank_tool(),
            "registers": dict(grouped[aid]),
            "destination": {"path": DESTINATIONS[aid], "sha256": None},
            "source": {"path": f"assets/source/{aid}.png", "sha256": None},
        }
    spare_manifest_ref_pc = _manifest_entry("REF-PC", sha(export_bytes["spare"]))
    spare_approval_ref_pc = _approval_entry(
        "REF-PC",
        sha(spare_source),
        sha(export_bytes["spare"]),
        "test/spare-model",
        approved_by="Spare Operator",
    )
    spare_provenance_ref_pc = _provenance_entry(
        "REF-PC",
        "tools/imagegen/attempts/REF-PC/spare-001.png",
        1,
        "2026-12-02T11:21:00Z",
    )
    spare_license_ref_pc = _license_entry("REF-PC")
    spare_records["REF-PC"] = {
        "tool": {
            "status": "approved",
            "prompt_override": "Spare REF-PC prompt override.",
            "attempts": [
                {
                    "n": 1,
                    "file": "tools/imagegen/attempts/REF-PC/spare-001.png",
                    "model": "test/spare-model",
                    "cost": 0.02,
                    "ts": "2026-12-02T11:20:00Z",
                    "prompt": "Spare attempt prompt.",
                    "media_type": "image/png",
                    "refs_attached": [],
                    "refs_missing": [],
                    "width": 8,
                    "height": 8,
                    "extra_files": [],
                    "elapsed_s": 3.0,
                }
            ],
            "approved": {
                "n": 1,
                "file": "tools/imagegen/attempts/REF-PC/spare-001.png",
                "dest": DESTINATIONS["REF-PC"],
                "sha256": sha(export_bytes["spare"]),
                "master_sha256": sha(master_bytes["spare"]),
                "ts": "2026-12-02T11:21:00Z",
                "model": "test/spare-model",
            },
        },
        "registers": {
            "game/content/assets.json": spare_manifest_ref_pc,
            "assets/approvals.json": spare_approval_ref_pc,
            "assets/source/provenance.json": spare_provenance_ref_pc,
            "licenses/assets.json": spare_license_ref_pc,
        },
        "destination": {
            "path": DESTINATIONS["REF-PC"],
            "sha256": sha(export_bytes["spare"]),
        },
        "source": {"path": "assets/source/REF-PC.png", "sha256": sha(spare_source)},
    }
    spare_manifest_entries = {
        aid: (
            spare_manifest_ref_pc
            if aid == "REF-PC"
            else manifests[aid]
        )
        for aid in ASSET_IDS
    }
    spare_approval_entries = {"REF-PC": spare_approval_ref_pc}
    spare_provenance_entries = {"REF-PC": spare_provenance_ref_pc}
    spare_license_entries = {"REF-PC": spare_license_ref_pc}
    spare_manifest_order = ["REF-NI", "BG01", "CH-NI-neutral", "REF-PC"]
    spare_register_order = {
        "game/content/assets.json": spare_manifest_order,
        "assets/approvals.json": ["REF-PC"],
        "assets/source/provenance.json": ["REF-PC"],
        "licenses/assets.json": ["REF-PC"],
    }
    spare_registers = {
        "game/content/assets.json": [
            spare_manifest_entries[i] for i in spare_manifest_order
        ],
        "assets/approvals.json": [spare_approval_entries["REF-PC"]],
        "assets/source/provenance.json": [spare_provenance_entries["REF-PC"]],
        "licenses/assets.json": [spare_license_entries["REF-PC"]],
    }
    spare_records_ordered = {}
    for aid in ASSET_IDS:
        rec = spare_records[aid]
        rec["registers"] = {
            rel: next(
                (e for e in spare_registers[rel] if e.get(key) == aid), None
            )
            for rel, key in REGISTER_KEYS
        }
        spare_records_ordered[aid] = rec
    spare_dir = root / "tools/imagegen/asset-sets/spare"
    write_json(
        spare_dir / "set.json",
        {
            "format": 3,
            "name": "spare",
            "saved": "2026-12-02T11:30:00+00:00",
            "tool_revision": "test",
            "document": "doc.md",
            "register_order": spare_register_order,
            "assets": spare_records_ordered,
        },
    )
    write_bytes(
        spare_dir / "files" / DESTINATIONS["REF-PC"], export_bytes["spare"]
    )
    write_bytes(spare_dir / "files/assets/source/REF-PC.png", spare_source)

    # Inactive intentionally empty "empty" set.
    empty_records = {}
    for aid in ASSET_IDS:
        empty_records[aid] = {
            "tool": _blank_tool(),
            "registers": {
                "game/content/assets.json": manifests[aid],
                "assets/approvals.json": None,
                "assets/source/provenance.json": None,
                "licenses/assets.json": None,
            },
            "destination": {"path": DESTINATIONS[aid], "sha256": None},
            "source": {"path": f"assets/source/{aid}.png", "sha256": None},
        }
    empty_dir = root / "tools/imagegen/asset-sets/empty"
    write_json(
        empty_dir / "set.json",
        {
            "format": 3,
            "name": "empty",
            "saved": "2026-12-03T12:45:00+00:00",
            "tool_revision": "test",
            "document": "doc.md",
            "register_order": None,
            "assets": empty_records,
        },
    )
    (empty_dir / "files").mkdir(parents=True, exist_ok=True)
    write_json(
        root / "tools/imagegen/asset-sets/sets.json",
        {
            "format": 3,
            "active": "main",
            "sets": {
                "main": {"created": "2026-12-01T08:00:00+00:00"},
                "spare": {"created": "2026-12-02T11:30:00+00:00"},
                "empty": {"created": "2026-12-03T12:45:00+00:00"},
            },
        },
    )
    write_json(
        root / "tools/imagegen/config.local.json",
        {"model": "old/model", "api_key": "test-secret-key-do-not-import", "viewer": "xdg-open"},
    )

    return {
        "source_root": root,
        "document_path": doc_path,
        "asset_ids": list(ASSET_IDS),
        "active_set": "main",
        "created": {
            "main": "2026-12-01T08:00:00Z",
            "spare": "2026-12-02T11:30:00Z",
            "empty": "2026-12-03T12:45:00Z",
        },
        "main": {
            "REF-PC": {
                "master_sha": sha(master_bytes["REF-PC-1"]),
                "extra_sha": sha(master_bytes["REF-PC-1-extra"]),
                "second_sha": sha(master_bytes["REF-PC-2"]),
                "export_sha": sha(export_bytes["REF-PC"]),
                "source_sha": sha(source_bytes["REF-PC"]),
            },
            "REF-NI": {
                "master_sha": sha(master_bytes["REF-NI"]),
                "export_sha": sha(export_bytes["REF-NI"]),
                "source_sha": sha(source_bytes["REF-NI"]),
            },
            "BG01": {
                "master_sha": sha(master_bytes["BG01"]),
                "export_sha": sha(export_bytes["BG01"]),
                "source_sha": sha(source_bytes["BG01"]),
            },
            "CH-NI-neutral": {
                "master_sha": sha(master_bytes["CH"]),
                "export_sha": sha(export_bytes["CH-NI-neutral"]),
                "source_sha": sha(source_bytes["CH-NI-neutral"]),
            },
        },
        "spare": {
            "master_sha": sha(master_bytes["spare"]),
            "export_sha": sha(export_bytes["spare"]),
            "source_sha": sha(spare_source),
        },
        "registers": {
            rel: entries for rel, entries in root_registers.items()
        },
        "spare_registers": spare_registers,
        "spare_register_order": spare_register_order,
    }
