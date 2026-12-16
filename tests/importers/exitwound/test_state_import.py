"""Tests for Exit Wound current-state import and real checkout import."""

from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "exitwound"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))

from synthetic_common import sha_file, tree_manifest  # noqa: E402
from synthetic_current import build_current_checkout  # noqa: E402

from assetgen.domain.project import AssetStatus  # noqa: E402
from assetgen.project.store import ProjectStore  # noqa: E402
from assetgen.formats.jsonio import read_json  # noqa: E402
from assetgen.formats.inventory import parse_inventory  # noqa: E402
from assetgen.generation.references import ReferenceLoader  # noqa: E402
from assetgen.generation.service import AttemptRecorder  # noqa: E402
from assetgen.importers import (  # noqa: E402
    ExitWoundImporter,
    ImportReport,
    stable_plan_hash,
)

REAL_CHECKOUT = os.environ.get("EXITWOUND_CHECKOUT")
requires_checkout = pytest.mark.skipif(
    not REAL_CHECKOUT, reason="EXITWOUND_CHECKOUT is not set"
)


def test_current_state_import_preserves_sets_attempts_registers_and_source(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    before = tree_manifest(source)
    destination = tmp_path / "Imported.assetgen"

    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)

    assert plan.issues == ()
    assert plan.can_execute is True
    assert plan.details["tool_title"] == "Exit Wound"
    assert stable_plan_hash(plan) == plan.plan_hash
    assert [a.id for a in plan.document.assets] == info["asset_ids"]
    roles = {item.role for item in plan.files}
    assert {"attempt_image", "export", "source_master"} <= roles

    report = importer.execute(plan, plan.plan_hash)

    assert isinstance(report, ImportReport)
    assert report.destination == destination.resolve()
    assert report.new_project_location == destination.resolve()
    assert report.active_set == "main"
    assert report.asset_count == 4
    assert report.set_count == 3
    assert report.attempt_count == 6
    assert report.issues == ()
    assert report.skipped_legacy_snapshots == ()
    assert report.legacy_converted is False
    by_set = {item.set_id: item for item in report.sets}
    assert by_set["main"].asset_count == 4
    assert by_set["main"].approved_count == 4
    assert by_set["main"].attempt_count == 5
    assert by_set["main"].image_count == 6
    assert by_set["main"].prompt_override_count == 1
    assert by_set["spare"].approved_count == 1
    assert by_set["spare"].attempt_count == 1
    assert by_set["spare"].prompt_override_count == 1
    assert by_set["empty"].approved_count == 0
    assert by_set["empty"].attempt_count == 0
    assert tree_manifest(source) == before

    store = ProjectStore.open(destination, writable=False)
    try:
        config = store.load_config()
        assert config.active_set == "main"
        assert [group.id for group in config.groups] == [
            "character/protagonist",
            "character/nika",
        ]
        assert config.export_adapters["exitwound"]["tool_title"] == "Exit Wound"
        assert "model_id" not in (destination / "project.json").read_text(encoding="utf-8")
        assert "test-secret-key-do-not-import" not in (destination / "project.json").read_text(
            encoding="utf-8"
        )
        assert "old/model" not in (destination / "project.json").read_text(encoding="utf-8")

        parsed = parse_inventory(
            store.paths.inventory.read_text(encoding="utf-8"), groups=config.groups
        )
        assert not parsed.diagnostics
        assert [asset.id for asset in parsed.assets] == info["asset_ids"]

        for set_id in ("main", "spare", "empty"):
            metadata = store.load_set_metadata(set_id)
            assert metadata.created_at == info["created"][set_id]
        assert store.paths.prompt_file("main", "REF-PC").read_text(
            encoding="utf-8"
        ) == "Edited REF-PC prompt for active set."
        assert store.paths.prompt_file("spare", "REF-PC").read_text(
            encoding="utf-8"
        ) == "Spare REF-PC prompt override."
        assert not store.paths.prompt_file("main", "BG01").exists()

        main_state = store.load_state("main")
        ref_approval = main_state.asset_state("REF-PC").approval
        assert ref_approval is not None
        assert main_state.asset_state("REF-PC").status is AssetStatus.APPROVED
        assert ref_approval.attempt_number == 1
        assert ref_approval.master_sha256 == info["main"]["REF-PC"]["master_sha"]
        assert ref_approval.export_path == "sets/main/exports/REF-PC.png"
        assert ref_approval.export_sha256 == info["main"]["REF-PC"]["export_sha"]
        assert ref_approval.model == "test/flux"
        assert ref_approval.reviewer == "Riley"
        assert ref_approval.actor == "Operator (local imagegen approval)"
        assert ref_approval.timestamp == "2026-12-01T09:02:00Z"
        assert ref_approval.specification_revision == plan.details["inventory_sha256"]

        bg_state = main_state.asset_state("BG01")
        assert bg_state.approval is not None
        assert bg_state.approval.master_sha256 == info["main"]["BG01"]["master_sha"]
        assert bg_state.approval.export_sha256 == info["main"]["BG01"]["export_sha"]
        assert bg_state.review_assignment is not None
        assert bg_state.review_assignment.reviewer == "Alex"
        assert bg_state.review_assignment.assigned_by == "Exit Wound"
        assert bg_state.review_assignment.assigned_at == "2026-12-01T10:05:00Z"

        ch_state = main_state.asset_state("CH-NI-neutral")
        assert ch_state.approval is not None
        assert ch_state.approval.export_sha256 == info["main"]["CH-NI-neutral"]["export_sha"]

        recorder = AttemptRecorder(store)
        ref_attempts = recorder.list("main", "REF-PC")
        assert [a.attempt_number for a in ref_attempts] == [1, 2]
        first, second = ref_attempts
        assert first.model == "test/flux"
        assert first.cost_usd == Decimal("0.014")
        assert first.elapsed_s == 12.5
        assert first.completed_at == "2026-12-01T09:00:00Z"
        assert first.prompt_path is None
        assert first.prompt_unavailable_marker == "prompt not recorded"
        assert [i.filename for i in first.images] == ["01.png", "02.jpg"]
        assert [i.sha256 for i in first.images] == [
            info["main"]["REF-PC"]["master_sha"],
            info["main"]["REF-PC"]["extra_sha"],
        ]
        assert first.primary_image.width == 8 and first.primary_image.height == 8
        attempt_dir = store.paths.attempt_dir("main", "REF-PC", 1)
        assert not (attempt_dir / "prompt.txt").exists()
        assert (attempt_dir / "01.png").is_file()
        assert (attempt_dir / "02.jpg").is_file()
        assert second.prompt_path == "prompt.txt"
        assert (store.paths.attempt_dir("main", "REF-PC", 2) / "prompt.txt").read_text(
            encoding="utf-8"
        ) == "Second REF-PC prompt text."
        assert second.cost_usd is None
        assert dict(second.copied_from) == {
            "set_id": "spare",
            "asset_id": "REF-PC",
            "attempt_number": 1,
            "description": "spare attempt #1",
        }
        assert second.attached_references[0].asset_id == "REF-NI"
        assert (
            second.attached_references[0].sha256
            == info["main"]["REF-NI"]["export_sha"]
        )

        bg_attempts = recorder.list("main", "BG01")
        assert len(bg_attempts) == 1
        assert bg_attempts[0].attached_references[0].asset_id == "REF-PC"
        assert bg_attempts[0].attached_references[0].sha256 == info["main"]["REF-PC"][
            "export_sha"
        ]

        spare_state = store.load_state("spare")
        assert spare_state.asset_state("REF-PC").approval is not None
        assert (
            spare_state.asset_state("REF-PC").approval.export_sha256
            == info["spare"]["export_sha"]
        )
        spare_attempts = recorder.list("spare", "REF-PC")
        assert len(spare_attempts) == 1
        assert spare_attempts[0].images[0].sha256 == info["spare"]["master_sha"]
        assert (
            sha_file(store.paths.export_file("spare", "REF-PC"))
            == info["spare"]["export_sha"]
        )
        assert (
            sha_file(store.paths.set_dir("spare") / "sources" / "REF-PC.png")
            == info["spare"]["source_sha"]
        )
        assert (
            sha_file(store.paths.export_file("spare", "REF-PC"))
            != info["main"]["REF-PC"]["export_sha"]
        )

        empty_state = store.load_state("empty")
        assert sum(1 for s in empty_state.assets.values() if s.is_approved) == 0
        assert list(store.paths.exports_dir("empty").iterdir()) == []
        assert recorder.list("empty", "BG01") == ()

        main_integration = read_json(store.paths.integration_file("main"))
        assert main_integration["tool_title"] == "Exit Wound"
        assert main_integration["adapter"]["type"] == "exitwound"
        assert main_integration["adapter"]["id"] == "exitwound"
        assert main_integration["adapter"]["tool_title"] == "Exit Wound"
        assert main_integration["rules"]["stage_height"] == 1080
        assert "source_path" not in main_integration["rules"]
        for rel, entries in info["registers"].items():
            register = main_integration["registers"][rel]
            assert register["entries"] == entries
            key = "id" if rel == "game/content/assets.json" else "asset_id"
            assert register["order"] == [entry[key] for entry in entries]
            assert register["key"] == key
        assert main_integration["assets"]["REF-PC"]["export"]["sha256"] == info["main"][
            "REF-PC"
        ]["export_sha"]
        assert main_integration["assets"]["REF-PC"]["source_master"]["sha256"] == info[
            "main"
        ]["REF-PC"]["source_sha"]
        assert main_integration["assets"]["CH-NI-neutral"]["figure"]["crown_row"] == 1
        assert main_integration["assets"]["CH-NI-neutral"]["figure"]["base_row"] == 6
        assert main_integration["source"]["log"][0]["file"] == (
            "tools/imagegen/attempts/REF-PC/001-primary.png"
        )
        assert main_integration["source"]["active"] is True

        spare_integration = read_json(store.paths.integration_file("spare"))
        for rel, entries in info["spare_registers"].items():
            register = spare_integration["registers"][rel]
            assert register["entries"] == entries
            key = "id" if rel == "game/content/assets.json" else "asset_id"
            assert register["entries"] and register["order"] == info[
                "spare_register_order"
            ][rel]
        empty_integration = read_json(store.paths.integration_file("empty"))
        assert empty_integration["registers"]["assets/approvals.json"]["entries"] == []
        assert len(
            empty_integration["registers"]["game/content/assets.json"]["entries"]
        ) == 4

        resolution = ReferenceLoader(store).resolve("main", "BG01")
        assert [ref.asset_id for ref in resolution.attached] == ["REF-PC"]
        assert resolution.attached[0].sha256 == info["main"]["REF-PC"]["export_sha"]
        assert resolution.missing == ()

        events = store.events.read()
        event_types = [event.type for event in events]
        assert event_types.count("attempt.recorded") == 6
        assert event_types.count("approval.granted") == 5
        assert event_types.count("review.requested") == 1
        assert event_types.count("import.completed") == 1

        # No absolute source path, secret, or old model setting leaks into
        # portable project metadata.
        metadata_texts = []
        for path in sorted(destination.rglob("*")):
            if path.is_file() and path.suffix in {".json", ".jsonl", ".txt"}:
                metadata_texts.append(path.read_text(encoding="utf-8"))
        combined = "\n".join(metadata_texts)
        assert str(source) not in combined
        assert "test-secret-key-do-not-import" not in combined
        assert "old/model" not in combined
    finally:
        store.close()


def test_absolute_in_checkout_source_paths_stay_relative_in_integration(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)

    provenance_path = source / "assets/source/provenance.json"
    provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    for entry in provenance:
        if entry.get("asset_id") == "REF-PC":
            entry["path"] = str((source / "assets/source/REF-PC.png").resolve())
    provenance_path.write_text(
        json.dumps(provenance, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    spare_path = source / "tools/imagegen/asset-sets/spare/set.json"
    spare = json.loads(spare_path.read_text(encoding="utf-8"))
    spare_record = spare["assets"]["REF-PC"]
    spare_record["destination"]["path"] = str(
        (
            source
            / "tools/imagegen/asset-sets/spare/files/assets/references/REF-PC.png"
        ).resolve()
    )
    spare_record["source"]["path"] = str(
        (
            source
            / "tools/imagegen/asset-sets/spare/files/assets/source/REF-PC.png"
        ).resolve()
    )
    spare_path.write_text(
        json.dumps(spare, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    destination = tmp_path / "PortablePaths.assetgen"
    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)
    assert plan.issues == ()
    report = importer.execute(plan, plan.plan_hash)
    assert report.issues == ()

    store = ProjectStore.open(destination, writable=False)
    try:
        main_integration = read_json(store.paths.integration_file("main"))
        main_source = main_integration["assets"]["REF-PC"]["source_master"]
        assert main_source["source_path"] == "assets/source/REF-PC.png"
        assert not Path(main_source["source_path"]).is_absolute()
        assert str(source) not in json.dumps(main_integration)

        spare_integration = read_json(store.paths.integration_file("spare"))
        spare_meta = spare_integration["assets"]["REF-PC"]
        assert spare_meta["export"]["source_path"] == (
            "tools/imagegen/asset-sets/spare/files/assets/references/REF-PC.png"
        )
        assert spare_meta["source_master"]["source_path"] == (
            "tools/imagegen/asset-sets/spare/files/assets/source/REF-PC.png"
        )
        assert not Path(spare_meta["export"]["source_path"]).is_absolute()
        assert not Path(spare_meta["source_master"]["source_path"]).is_absolute()
        assert str(source) not in json.dumps(spare_integration)
    finally:
        store.close()


def test_old_attempt_without_prompt_is_marked_prompt_not_recorded(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "Old.assetgen"
    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)
    importer.execute(plan, plan.plan_hash)

    store = ProjectStore.open(destination, writable=False)
    try:
        record = AttemptRecorder(store).get("main", "REF-PC", 1)
        assert record.prompt_path is None
        assert record.prompt_sha256 is None
        assert record.prompt_unavailable_marker == "prompt not recorded"
        assert record.prompt_available is False
        assert not (store.paths.attempt_dir("main", "REF-PC", 1) / "prompt.txt").exists()
    finally:
        store.close()


def test_inactive_set_attempt_paths_resolve_against_checkout(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "Inactive.assetgen"
    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)
    importer.execute(plan, plan.plan_hash)

    store = ProjectStore.open(destination, writable=False)
    try:
        record = AttemptRecorder(store).get("spare", "REF-PC", 1)
        assert record.model == "test/spare-model"
        assert record.images[0].sha256 == info["spare"]["master_sha"]
        assert (
            sha_file(
                source
                / "tools/imagegen/asset-sets/spare/files"
                / "assets/references/REF-PC.png"
            )
            == info["spare"]["export_sha"]
        )
        assert (
            sha_file(store.paths.export_file("spare", "REF-PC"))
            == info["spare"]["export_sha"]
        )
    finally:
        store.close()


@requires_checkout
def test_real_checkout_import_113_assets(tmp_path):
    checkout = Path(REAL_CHECKOUT)
    before = tree_manifest(checkout)
    destination = tmp_path / "ExitWound.assetgen"
    document = (
        checkout / "docs" / "exit-wound-visual-asset-prompts-v0.12.0.md"
    )
    importer = ExitWoundImporter()
    plan = importer.plan(checkout, document, destination)

    assert len(plan.document.assets) == 113
    assert plan.document.declared_count == 113
    assert plan.blocking_issues == ()
    assert plan.details["tool_title"] == "Exit Wound"

    report = importer.execute(plan, plan.plan_hash)
    assert report.asset_count == 113
    assert report.set_count == 1
    assert report.active_set == "original"
    assert report.attempt_count == 176
    assert report.destination == destination.resolve()

    copied = 0
    for item in plan.files:
        copied_path = destination / item.destination_path
        assert copied_path.is_file()
        assert copied_path.stat().st_size == item.size
        assert sha_file(copied_path) == item.sha256
        copied += 1
    assert copied == len(plan.files)
    assert report.file_count == copied

    store = ProjectStore.open(destination, writable=False)
    try:
        state = store.load_state("original")
        assert sum(1 for asset in state.assets.values() if asset.is_approved) == 100
        recorder = AttemptRecorder(store)
        total_attempts = 0
        for asset in plan.document.assets:
            total_attempts += len(recorder.list("original", asset.id))
        assert total_attempts == 176
        integration = read_json(store.paths.integration_file("original"))
        assert integration["tool_title"] == "Exit Wound"
        assert integration["source"]["active"] is True
    finally:
        store.close()
    assert tree_manifest(checkout) == before
