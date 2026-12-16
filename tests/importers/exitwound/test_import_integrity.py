"""Tests for Exit Wound import preflight integrity markers and confirmation."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "exitwound"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))

from synthetic_common import png_bytes, sha_file, tree_manifest, write_bytes  # noqa: E402
from synthetic_current import build_current_checkout  # noqa: E402

from assetgen.domain.errors import ConflictError, ValidationFailed  # noqa: E402
from assetgen.domain.project import AssetStatus  # noqa: E402
from assetgen.formats.jsonio import read_json  # noqa: E402
from assetgen.generation.references import ReferenceLoader  # noqa: E402
from assetgen.generation.service import AttemptRecorder  # noqa: E402
from assetgen.importers import ExitWoundImporter  # noqa: E402
from assetgen.project.store import ProjectStore  # noqa: E402


def test_missing_and_mismatching_files_are_itemized_and_block_references(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)

    # Missing export, mismatched export bytes, missing source master, missing
    # attempt image.
    (source / "assets/references/REF-PC.png").unlink()
    write_bytes(
        source / "assets/references/REF-NI.png",
        png_bytes(color=(99, 98, 97, 255)),
    )
    (source / "assets/source/BG01.png").unlink()
    (source / "tools/imagegen/attempts/REF-PC/002-primary.png").unlink()
    before = tree_manifest(source)
    destination = tmp_path / "Damaged.assetgen"

    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)

    assert plan.can_execute is False
    assert plan.blocking_issues
    codes_by_asset = {}
    for issue in plan.blocking_issues:
        codes_by_asset.setdefault((issue.asset_id, issue.code), issue)
    assert ("REF-PC", "missing_export_file") in codes_by_asset
    assert ("REF-NI", "export_hash_mismatch") in codes_by_asset
    assert ("BG01", "missing_source_file") in codes_by_asset
    assert ("REF-PC", "missing_attempt_file") in codes_by_asset
    missing_issue = codes_by_asset[("REF-PC", "missing_export_file")]
    assert missing_issue.set_id == "main"
    assert missing_issue.path == "assets/references/REF-PC.png"
    assert missing_issue.is_blocking is True

    report = importer.execute(plan, plan.plan_hash)

    assert report.issues == plan.issues
    assert report.integrity_issues == plan.issues
    assert report.blocking_issues == plan.blocking_issues
    assert report.attempt_count == 5
    assert tree_manifest(source) == before

    store = ProjectStore.open(destination, writable=False)
    try:
        main_state = store.load_state("main")
        ref = main_state.asset_state("REF-PC")
        assert ref.status is AssetStatus.APPROVED
        assert ref.approval is not None
        assert ref.approval.export_sha256 == info["main"]["REF-PC"]["export_sha"]
        assert not store.paths.export_file("main", "REF-PC").exists()

        ref_ni = main_state.asset_state("REF-NI")
        assert ref_ni.approval is not None
        # The recorded hash is kept, so a mismatched export cannot be used.
        assert ref_ni.approval.export_sha256 == info["main"]["REF-NI"]["export_sha"]
        assert store.paths.export_file("main", "REF-NI").is_file()
        assert (
            sha_file(store.paths.export_file("main", "REF-NI"))
            != ref_ni.approval.export_sha256
        )

        # Readable records remain imported with blocking markers.
        assert main_state.asset_state("BG01").is_approved
        assert main_state.asset_state("CH-NI-neutral").is_approved
        assert store.load_state("spare").asset_state("REF-PC").is_approved
        recorder = AttemptRecorder(store)
        assert [a.attempt_number for a in recorder.list("main", "REF-PC")] == [1]
        assert recorder.list("main", "REF-PC")[0].prompt_unavailable_marker == (
            "prompt not recorded"
        )
        assert len(recorder.list("main", "BG01")) == 1

        # An approval with unavailable files cannot supply references.
        bg_resolution = ReferenceLoader(store).resolve("main", "BG01")
        assert [ref.asset_id for ref in bg_resolution.attached] == []
        assert "REF-PC" in bg_resolution.missing
        ch_resolution = ReferenceLoader(store).resolve("main", "CH-NI-neutral")
        assert [ref.asset_id for ref in ch_resolution.attached] == []
        assert "REF-NI" in ch_resolution.missing
        issue_codes = {issue.code for issue in ch_resolution.issues}
        assert "export_hash_mismatch" in issue_codes

        integration = read_json(store.paths.integration_file("main"))
        blocking_codes = {
            issue["code"] for issue in integration["integrity"]["blocking"]
        }
        assert {
            "missing_export_file",
            "export_hash_mismatch",
            "missing_source_file",
            "missing_attempt_file",
        } <= blocking_codes
        unresolved = integration["source"]["unresolved_attempts"]
        unresolved_item = next(
            item
            for item in unresolved
            if item["asset_id"] == "REF-PC" and item["attempt_number"] == 2
        )
        assert unresolved_item["prompt_text"] == "Second REF-PC prompt text."
        assert unresolved_item["record"]["prompt"] == "Second REF-PC prompt text."
        assert unresolved_item["prompt_path"] == "prompt.txt"
        assert unresolved_item["prompt_unavailable_marker"] is None
    finally:
        store.close()


def test_confirmation_hash_mismatch_is_refused_and_destination_not_created(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "Confirm.assetgen"
    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)

    with pytest.raises(ConflictError):
        importer.execute(plan, "0" * 64)
    assert not destination.exists()
    assert list(tmp_path.glob(f".{destination.name}.import-*")) == []

    with pytest.raises(ValidationFailed):
        importer.execute(plan, "not-a-hash")
    assert not destination.exists()
    assert list(tmp_path.glob(f".{destination.name}.import-*")) == []

    report = importer.execute(plan, plan.plan_hash)
    assert report.destination == destination.resolve()
    assert destination.is_dir()


def test_non_empty_destination_is_refused_and_temp_cleaned(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "Occupied.assetgen"
    destination.mkdir()
    existing = destination / "keep.txt"
    existing.write_text("keep me", encoding="utf-8")
    before = tree_manifest(source)

    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)
    with pytest.raises(ConflictError):
        importer.execute(plan, plan.plan_hash)

    assert existing.read_text(encoding="utf-8") == "keep me"
    assert list(destination.iterdir()) == [existing]
    assert list(tmp_path.glob(f".{destination.name}.import-*")) == []
    assert tree_manifest(source) == before


def test_failure_during_execution_cleans_temp_and_preserves_destination(tmp_path, monkeypatch):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "Failure.assetgen"
    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)

    import assetgen.importers.exitwound.service as service_module

    original = service_module._verify_copied_file

    def fail_on_second(path, expected_sha256):
        raise RuntimeError("injected failure")

    monkeypatch.setattr(service_module, "_verify_copied_file", fail_on_second)
    with pytest.raises(RuntimeError, match="injected failure"):
        importer.execute(plan, plan.plan_hash)
    assert not destination.exists()
    assert list(tmp_path.glob(f".{destination.name}.import-*")) == []
    monkeypatch.setattr(service_module, "_verify_copied_file", original)
