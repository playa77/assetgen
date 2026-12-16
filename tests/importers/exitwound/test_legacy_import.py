"""Tests for in-memory Exit Wound legacy snapshot conversion import."""

from __future__ import annotations

import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "exitwound"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))

from synthetic_common import sha_file, tree_manifest  # noqa: E402
from synthetic_legacy import build_legacy_checkout  # noqa: E402

from assetgen.domain.project import AssetStatus  # noqa: E402
from assetgen.formats.jsonio import read_json  # noqa: E402
from assetgen.generation.service import AttemptRecorder  # noqa: E402
from assetgen.importers import ExitWoundImporter  # noqa: E402
from assetgen.project.store import ProjectStore  # noqa: E402


def test_legacy_conversion_sets_duplicates_empty_dates_and_keeps_source(tmp_path):
    source = tmp_path / "source"
    info = build_legacy_checkout(source)
    before = tree_manifest(source)
    destination = tmp_path / "Legacy.assetgen"

    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)

    assert plan.issues == ()
    assert plan.details["legacy"]["used"] is True
    assert list(plan.details["legacy"]["ignored_character_versions"]) == ["nika-001"]

    report = importer.execute(plan, plan.plan_hash)

    assert report.legacy_converted is True
    assert report.active_set == "firstset"
    assert report.set_count == 3
    assert report.asset_count == 4
    set_ids = {item.set_id for item in report.sets}
    assert set_ids == {"firstset", "secondset", "older"}
    skipped = {(item.name, item.code) for item in report.skipped_legacy_snapshots}
    assert ("set-001", "cleared_approvals") in skipped
    assert ("set-002", "duplicate_backup") in skipped
    assert ("secondset", "duplicate_copy") in skipped
    assert all(item.name not in {"set-001", "set-002"} for item in report.sets)
    assert tree_manifest(source) == before
    assert (source / "tools/imagegen/sets").is_dir()
    assert (source / "tools/imagegen/sets/characters/nika-001/old.png").is_file()

    store = ProjectStore.open(destination, writable=False)
    try:
        config = store.load_config()
        assert config.active_set == "firstset"
        assert config.export_adapters["exitwound"]["tool_title"] == "Exit Wound"
        created = {
            set_id: store.load_set_metadata(set_id).created_at
            for set_id in ("firstset", "secondset", "older")
        }
        assert created == {
            "firstset": "2026-12-02T08:49:01Z",
            "secondset": "2026-12-02T08:49:30Z",
            "older": "2026-12-01T07:00:00Z",
        }
        first_state = store.load_state("firstset")
        ref = first_state.asset_state("REF-PC")
        assert ref.status is AssetStatus.APPROVED
        assert ref.approval is not None
        assert ref.approval.export_sha256 == info["live"]["export_sha"]
        assert ref.approval.master_sha256 == info["live"]["master_sha"]
        assert (
            sha_file(store.paths.export_file("firstset", "REF-PC"))
            == info["live"]["export_sha"]
        )
        assert len(AttemptRecorder(store).list("firstset", "REF-PC")) == 1

        second_state = store.load_state("secondset")
        assert sum(
            1 for item in second_state.assets.values() if item.is_approved
        ) == 0
        assert list(store.paths.exports_dir("secondset").iterdir()) == []
        assert AttemptRecorder(store).list("secondset", "REF-PC") == ()

        older_state = store.load_state("older")
        bg = older_state.asset_state("BG01")
        assert bg.status is AssetStatus.APPROVED
        assert bg.approval is not None
        assert bg.approval.export_sha256 == info["older"]["export_sha"]
        assert bg.approval.master_sha256 == info["older"]["master_sha"]
        assert (
            sha_file(store.paths.export_file("older", "BG01", ".webp"))
            == info["older"]["export_sha"]
        )
        assert (
            sha_file(store.paths.set_dir("older") / "sources" / "BG01.png")
            == info["older"]["source_sha"]
        )
        older_attempts = AttemptRecorder(store).list("older", "BG01")
        assert len(older_attempts) == 1
        assert older_attempts[0].images[0].sha256 == info["older"]["master_sha"]
        assert older_attempts[0].prompt_unavailable_marker == "prompt not recorded"
        assert (
            older_attempts[0].model == "test/legacy-model"
        )

        older_integration = read_json(store.paths.integration_file("older"))
        approvals_register = older_integration["registers"]["assets/approvals.json"]
        assert approvals_register["entries"][0]["asset_id"] == "BG01"
        assert (
            approvals_register["entries"][0]["export_sha256"]
            == info["older"]["export_sha"]
        )
        assert older_integration["rules"]["stage_height"] == 1080
        assert str(source) not in (destination / "project.json").read_text(
            encoding="utf-8"
        )
    finally:
        store.close()


def test_legacy_fallback_current_set_when_no_snapshot_matches(tmp_path):
    source = tmp_path / "source"
    info = build_legacy_checkout(source, matching_active=False)
    before = tree_manifest(source)
    destination = tmp_path / "LegacyFallback.assetgen"

    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)
    report = importer.execute(plan, plan.plan_hash)

    assert report.legacy_converted is True
    assert report.active_set == "current"
    assert {item.set_id for item in report.sets} == {"current", "older"}
    assert report.skipped_legacy_snapshots == ()
    assert tree_manifest(source) == before

    store = ProjectStore.open(destination, writable=False)
    try:
        assert store.load_config().active_set == "current"
        current = store.load_state("current")
        assert current.asset_state("REF-PC").is_approved
        assert current.asset_state("REF-PC").approval is not None
        assert current.asset_state("REF-PC").approval.export_sha256 == info["live"][
            "export_sha"
        ]
        older = store.load_state("older")
        assert older.asset_state("BG01").is_approved
        assert older.asset_state("BG01").approval is not None
        assert older.asset_state("BG01").approval.export_sha256 == info["older"][
            "export_sha"
        ]
        assert (
            store.load_set_metadata("older").created_at
            == "2026-12-01T07:00:00Z"
        )
        assert (source / "tools/imagegen/sets/full/older/set.json").is_file()
    finally:
        store.close()
