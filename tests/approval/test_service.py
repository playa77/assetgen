"""Approval transactions, validators, drift reapproval, revocation, and rollback."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from io import BytesIO
from pathlib import PurePosixPath

import pytest
from PIL import Image

from assetgen.approval import ApprovalService
from assetgen.domain.approval import Approval
from assetgen.domain.errors import (
    ApprovalError,
    IntegrityError,
    ValidationFailed,
)
from assetgen.domain.models import Alpha, ImageFormat
from assetgen.domain.project import AssetStatus
from assetgen.export import ValidationFinding
from assetgen.generation import ProviderImage
from assetgen.generation.references import ReferenceLoader
from assetgen.project.inventory import InventoryService


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FindingValidator:
    """Deterministic validator recording every invocation."""

    def __init__(self, findings=()):
        self.findings = tuple(findings)
        self.calls: list[tuple[object, object]] = []

    def validate(self, master, asset):
        self.calls.append((master, asset))
        return self.findings


def failing_export(master, destination):
    raise IntegrityError("simulated disk full while staging export")


def change_to_webp(asset):
    return replace(
        asset,
        output=replace(
            asset.output,
            format=ImageFormat.WEBP,
            destination=PurePosixPath(f"assets/{asset.id}.webp"),
        ),
    )


def test_write_failure_rolls_back(approval_service, approved_attempt, monkeypatch):
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    export_path = approval_service.store.root / previous.export_path
    previous_export_bytes = export_path.read_bytes()
    events_before = approval_service.store.events.read()
    monkeypatch.setattr(approval_service.exporter, "export", failing_export)
    with pytest.raises(IntegrityError):
        approval_service.approve("original", "BG01", 2, actor="operator")
    assert approval_service.current_approval("original", "BG01") == previous
    assert export_path.read_bytes() == previous_export_bytes
    assert approval_service.store.events.read() == events_before
    assert sorted(
        path.name
        for path in approval_service.store.paths.exports_dir("original").iterdir()
    ) == ["BG01.png"]
    resolution = ReferenceLoader(approval_service.store).resolve("original", "CH-NI")
    assert [image.asset_id for image in resolution.attached] == ["BG01"]
    assert resolution.missing == ()


def test_primary_only_approval_uses_only_primary_image_and_keeps_masters(
    approval_service, approved_attempt, monkeypatch
):
    store = approval_service.store
    primary_bytes = (
        store.paths.attempt_dir("original", "BG01", 1) / "01.png"
    ).read_bytes()
    approval = approval_service.current_approval("original", "BG01")
    assert approval is not None
    assert approval.attempt_number == 1
    assert approval.export_path == "sets/original/exports/BG01.png"
    assert (store.root / approval.export_path).read_bytes() == primary_bytes
    assert approval.master_sha256 == sha256(primary_bytes)
    assert approval.export_sha256 == sha256(primary_bytes)
    assert approval.primary_image_index == 0
    assert approval.model == "test/model"
    assert approval.specification_revision == store.inventory_hash()


def test_older_attempt_with_primary_and_additional_image_uses_primary_only(
    approval_service, record_attempt, png_data, monkeypatch
):
    store = approval_service.store
    primary = png_data(color=(255, 0, 0, 255))
    extra = png_data(color=(0, 255, 0, 255))
    attempt = record_attempt(
        "BG01",
        images=(
            ProviderImage(primary, "image/png"),
            ProviderImage(extra, "image/png"),
        ),
        number=1,
    )
    newer = png_data(color=(0, 0, 255, 255))
    record_attempt(
        "BG01",
        images=(ProviderImage(newer, "image/png"),),
        number=2,
    )

    approval = approval_service.approve("original", "BG01", 1, actor="operator")

    assert isinstance(approval, Approval)
    assert approval.attempt_number == 1
    attempt_dir = store.paths.attempt_dir("original", "BG01", 1)
    assert (attempt_dir / attempt.primary_image_filename).read_bytes() == primary
    assert (attempt_dir / attempt.extra_images[0].filename).read_bytes() == extra
    assert (store.root / approval.export_path).read_bytes() == primary
    assert approval.master_sha256 == sha256(primary)
    assert approval.export_sha256 == sha256(primary)
    assert approval.export_path == "sets/original/exports/BG01.png"
    assert (store.root / approval.export_path).read_bytes() != newer
    assert (store.root / approval.export_path).read_bytes() != extra
    assert approval_service.current_approval("original", "BG01") == approval


def test_missing_master_blocks_without_changing_current_approval(
    approval_service, approved_attempt, record_attempt, png_data
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    export_path = store.root / previous.export_path
    export_bytes = export_path.read_bytes()
    third = record_attempt(
        "BG01",
        images=(ProviderImage(png_data(color=(1, 2, 3, 255)), "image/png"),),
        number=3,
    )
    master = (
        store.paths.attempt_dir("original", "BG01", 3)
        / third.primary_image_filename
    )
    master.unlink()
    events_before = store.events.read()

    with pytest.raises(IntegrityError):
        approval_service.approve("original", "BG01", 3, actor="operator")

    assert approval_service.current_approval("original", "BG01") == previous
    assert export_path.read_bytes() == export_bytes
    assert store.events.read() == events_before


def test_tampered_master_blocks_without_changing_current_approval(
    approval_service, approved_attempt, png_data
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    export_path = store.root / previous.export_path
    export_bytes = export_path.read_bytes()
    tampered_master = store.paths.attempt_dir("original", "BG01", 2) / "01.png"
    original = tampered_master.read_bytes()
    tampered_master.write_bytes(original + b"tampered")
    events_before = store.events.read()

    with pytest.raises(IntegrityError):
        approval_service.approve("original", "BG01", 2, actor="operator")

    assert approval_service.current_approval("original", "BG01") == previous
    assert export_path.read_bytes() == export_bytes
    assert store.events.read() == events_before


def test_attempt_specification_snapshot_identity_is_verified(
    approval_service, record_attempt, png_data
):
    store = approval_service.store
    record_attempt(
        "BG01",
        images=(ProviderImage(png_data(), "image/png"),),
        number=1,
        specification={"asset": {"id": "WRONG"}, "inventory_sha256": store.inventory_hash()},
    )
    with pytest.raises(IntegrityError):
        approval_service.approve("original", "BG01", 1, actor="operator")
    assert approval_service.current_approval("original", "BG01") is None
    assert not (store.paths.exports_dir("original") / "BG01.png").exists()


def test_warnings_require_explicit_acknowledgement_and_are_recorded(
    approval_service, record_attempt, png_data
):
    store = approval_service.store
    validator = FindingValidator(
        (ValidationFinding("soft_glow", "figure has a glow", "warning"),)
    )
    service = ApprovalService(store, validators=(validator,))
    record_attempt(
        "BG01",
        images=(ProviderImage(png_data(), "image/png"),),
        number=1,
    )
    events_before = store.events.read()

    check = service.inspect_attempt("original", "BG01", 1)
    assert [finding.code for finding in check.warnings] == ["soft_glow"]
    assert check.blocking_findings == ()
    assert check.primary_image_index == 0
    assert (check.width, check.height) == (8, 8)
    assert (check.media_type, check.has_alpha, check.has_transparency) == (
        "image/png",
        True,
        False,
    )

    with pytest.raises(ApprovalError) as excinfo:
        service.approve("original", "BG01", 1, actor="operator")
    assert "soft_glow" in str(excinfo.value)
    assert service.current_approval("original", "BG01") is None
    assert not (store.paths.exports_dir("original") / "BG01.png").exists()
    assert store.events.read() == events_before
    assert validator.calls

    approval = service.approve(
        "original",
        "BG01",
        1,
        actor="operator",
        acknowledged_warnings=frozenset({"soft_glow"}),
    )
    assert approval.attempt_number == 1
    approval_events = [
        event for event in store.events.read() if event.type == "approval.granted"
    ]
    assert len(approval_events) == 1
    assert approval_events[0].payload["warnings_acknowledged"] == ("soft_glow",)
    assert approval_events[0].payload["master_sha256"] == approval.master_sha256
    assert approval_events[0].payload["export_sha256"] == approval.export_sha256
    assert approval_events[0].payload["model"] == "test/model"
    assert (
        approval_events[0].payload["specification_revision"]
        == approval.specification_revision
    )
    assert approval_events[0].actor == "operator"
    assert approval_events[0].timestamp == approval.timestamp


def test_dimensions_warning_requires_acknowledgement_and_export_does_not_resize(
    approval_service, record_attempt, png_data
):
    store = approval_service.store
    small = png_data(size=(6, 4), color=(10, 20, 30, 255))
    record_attempt(
        "BG01",
        images=(ProviderImage(small, "image/png"),),
        number=1,
    )

    check = approval_service.inspect_attempt("original", "BG01", 1)
    assert [finding.code for finding in check.warnings] == ["dimensions_mismatch"]
    with pytest.raises(ApprovalError):
        approval_service.approve("original", "BG01", 1, actor="operator")
    assert approval_service.current_approval("original", "BG01") is None

    approval = approval_service.approve(
        "original",
        "BG01",
        1,
        actor="operator",
        acknowledged_warnings=frozenset({"dimensions_mismatch"}),
    )
    assert (store.root / approval.export_path).read_bytes() == small
    with Image.open(BytesIO((store.root / approval.export_path).read_bytes())) as image:
        assert image.size == (6, 4)
    event = [e for e in store.events.read() if e.type == "approval.granted"][-1]
    assert event.payload["warnings_acknowledged"] == ("dimensions_mismatch",)


def test_alpha_mismatch_warning_requires_acknowledgement(
    approval_service, record_attempt, png_data
):
    store = approval_service.store
    opaque_rgba = png_data(color=(10, 20, 30, 255))
    record_attempt(
        "BG01",
        images=(ProviderImage(opaque_rgba, "image/png"),),
        number=1,
    )
    inventory = InventoryService(store)
    asset = inventory.asset("BG01")
    inventory.update_asset(
        replace(asset, output=replace(asset.output, alpha=Alpha.TRANSPARENT)),
        expected_hash=store.inventory_hash(),
    )

    check = approval_service.inspect_attempt("original", "BG01", 1)
    assert [finding.code for finding in check.warnings] == ["alpha_mismatch"]
    with pytest.raises(ApprovalError):
        approval_service.approve("original", "BG01", 1, actor="operator")
    assert approval_service.current_approval("original", "BG01") is None

    approval = approval_service.approve(
        "original",
        "BG01",
        1,
        actor="operator",
        acknowledged_warnings=frozenset({"alpha_mismatch"}),
    )
    # Approval does not clean alpha or alter the master.
    assert (store.root / approval.export_path).read_bytes() == opaque_rgba
    assert (store.paths.attempt_dir("original", "BG01", 1) / "01.png").read_bytes() == opaque_rgba


def test_media_type_warning_for_mislabelled_master_suffix(
    approval_service, record_attempt, png_data
):
    store = approval_service.store
    png_bytes = png_data(color=(5, 6, 7, 255))
    record_attempt(
        "BG01",
        images=(ProviderImage(png_bytes, "image/png"),),
        number=1,
    )
    attempt_dir = store.paths.attempt_dir("original", "BG01", 1)
    (attempt_dir / "01.png").rename(attempt_dir / "01.jpg")
    metadata_path = attempt_dir / "attempt.json"
    raw = json.loads(metadata_path.read_text(encoding="utf-8"))
    raw["images"][0]["filename"] = "01.jpg"
    metadata_path.write_text(
        json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    check = approval_service.inspect_attempt("original", "BG01", 1)
    assert [finding.code for finding in check.warnings] == ["media_type_mismatch"]
    assert check.media_type == "image/png"
    with pytest.raises(ApprovalError):
        approval_service.approve("original", "BG01", 1, actor="operator")

    approval = approval_service.approve(
        "original",
        "BG01",
        1,
        actor="operator",
        acknowledged_warnings=frozenset({"media_type_mismatch"}),
    )
    assert approval.export_path == "sets/original/exports/BG01.png"
    assert (store.root / approval.export_path).read_bytes() == png_bytes


def test_hard_validator_failure_cannot_be_acknowledged_away(
    approval_service, approved_attempt, record_attempt, png_data
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    export_path = store.root / previous.export_path
    export_bytes = export_path.read_bytes()
    third = record_attempt(
        "BG01",
        images=(ProviderImage(png_data(color=(9, 8, 7, 255)), "image/png"),),
        number=3,
    )
    validator = FindingValidator(
        (ValidationFinding("sprite_reach", "figure floats above the floor", "error"),)
    )
    service = ApprovalService(store, validators=(validator,))
    events_before = store.events.read()

    with pytest.raises(ApprovalError) as excinfo:
        service.approve(
            "original",
            "BG01",
            3,
            actor="operator",
            acknowledged_warnings=frozenset({"sprite_reach"}),
        )
    assert "sprite_reach" in str(excinfo.value)
    assert approval_service.current_approval("original", "BG01") == previous
    assert export_path.read_bytes() == export_bytes
    assert store.events.read() == events_before
    assert validator.calls
    assert validator.calls[0][0] == (
        store.paths.attempt_dir("original", "BG01", 3)
        / third.primary_image_filename
    )
    assert validator.calls[0][1].id == "BG01"


def test_replacement_approval_replaces_active_and_retains_history(
    approval_service, record_attempt, png_data
):
    store = approval_service.store
    first_image = png_data(color=(10, 20, 30, 255))
    second_image = png_data(color=(200, 100, 50, 255))
    record_attempt(
        "BG01", images=(ProviderImage(first_image, "image/png"),), number=1
    )
    record_attempt(
        "BG01", images=(ProviderImage(second_image, "image/png"),), number=2
    )

    first = approval_service.approve("original", "BG01", 1, actor="operator")
    export_path = store.root / first.export_path
    assert export_path.read_bytes() == first_image

    second = approval_service.approve("original", "BG01", 2, actor="operator")
    assert second.attempt_number == 2
    assert second.master_sha256 == sha256(second_image)
    assert export_path.read_bytes() == second_image
    assert approval_service.current_approval("original", "BG01") == second
    assert (store.paths.attempt_dir("original", "BG01", 1) / "01.png").read_bytes() == first_image
    assert (store.paths.attempt_dir("original", "BG01", 2) / "01.png").read_bytes() == second_image

    approval_events = [
        event for event in store.events.read() if event.type == "approval.granted"
    ]
    assert len(approval_events) == 2
    latest = approval_events[-1]
    assert latest.payload["attempt_number"] == 2
    assert latest.payload["master_sha256"] == second.master_sha256
    assert latest.payload["export_sha256"] == second.export_sha256
    assert latest.payload["model"] == second.model
    assert latest.payload["specification_revision"] == second.specification_revision
    assert latest.payload["timestamp"] == second.timestamp
    assert latest.actor == "operator"
    assert latest.payload["previous_approval"]["attempt_number"] == 1
    assert latest.payload["previous_approval"]["master_sha256"] == first.master_sha256
    assert latest.payload["previous_approval"]["export_sha256"] == first.export_sha256


def test_reapproval_of_same_attempt_under_changed_specification(
    approval_service, record_attempt, png_data
):
    store = approval_service.store
    master = png_data(color=(25, 50, 75, 255))
    record_attempt("BG01", images=(ProviderImage(master, "image/png"),), number=1)
    first = approval_service.approve("original", "BG01", 1, actor="operator")
    assert first.export_path == "sets/original/exports/BG01.png"
    old_inventory_hash = store.inventory_hash()

    inventory = InventoryService(store)
    asset = inventory.asset("BG01")
    inventory.update_asset(change_to_webp(asset), expected_hash=old_inventory_hash)
    new_inventory_hash = store.inventory_hash()
    assert new_inventory_hash != old_inventory_hash

    drifted_state = store.load_state("original")
    assert drifted_state.assets["BG01"].specification_changed is True
    assert drifted_state.assets["BG01"].status is AssetStatus.APPROVED
    assert approval_service.current_approval("original", "BG01") == first
    resolution = ReferenceLoader(store).resolve("original", "CH-NI")
    assert [image.asset_id for image in resolution.attached] == ["BG01"]

    reports = approval_service.review_queue("original")
    assert [report.asset_id for report in reports] == ["BG01"]
    assert reports[0].specification_changed is True
    assert reports[0].is_approved is True

    reapproved = approval_service.approve("original", "BG01", 1, actor="operator")
    assert reapproved.attempt_number == 1
    assert reapproved.export_path == "sets/original/exports/BG01.webp"
    assert reapproved.specification_revision == new_inventory_hash
    assert reapproved.master_sha256 == first.master_sha256
    export_bytes = (store.root / reapproved.export_path).read_bytes()
    with Image.open(BytesIO(export_bytes)) as exported, Image.open(
        BytesIO(master)
    ) as original:
        assert exported.format == "WEBP"
        assert exported.convert("RGBA").tobytes() == original.convert("RGBA").tobytes()
    assert (store.paths.attempt_dir("original", "BG01", 1) / "01.png").read_bytes() == master

    final_state = store.load_state("original")
    assert final_state.assets["BG01"].specification_changed is False
    assert final_state.assets["BG01"].approval.specification_revision == new_inventory_hash
    assert approval_service.current_approval("original", "BG01") == reapproved
    assert approval_service.review_queue("original") == ()

    latest = [e for e in store.events.read() if e.type == "approval.granted"][-1]
    assert latest.payload["previous_approval"]["attempt_number"] == 1
    assert latest.payload["specification_changed_before"] is True
    assert latest.payload["attempt_inventory_sha256"] == old_inventory_hash
    assert latest.payload["specification_revision"] == new_inventory_hash


def test_failure_while_saving_state_restores_previous_export_and_state(
    approval_service, approved_attempt, monkeypatch
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    export_path = store.root / previous.export_path
    export_bytes = export_path.read_bytes()
    state_bytes = store.paths.state_file("original").read_bytes()
    events_before = store.events.read()

    def failing_save_state(set_id, state):
        raise IntegrityError("simulated state write failure")

    monkeypatch.setattr(store, "save_state", failing_save_state)

    with pytest.raises(IntegrityError):
        approval_service.approve("original", "BG01", 2, actor="operator")

    assert approval_service.current_approval("original", "BG01") == previous
    assert export_path.read_bytes() == export_bytes
    assert store.paths.state_file("original").read_bytes() == state_bytes
    assert store.events.read() == events_before
    assert sorted(
        path.name for path in store.paths.exports_dir("original").iterdir()
    ) == ["BG01.png"]


def test_failure_while_appending_approval_event_restores_state_and_export(
    approval_service, approved_attempt, record_attempt, png_data, monkeypatch
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    export_path = store.root / previous.export_path
    export_bytes = export_path.read_bytes()
    state_bytes = store.paths.state_file("original").read_bytes()
    events_before = store.events.read()

    def failing_append(event):
        raise IntegrityError("simulated event append failure")

    monkeypatch.setattr(store, "append_event", failing_append)

    with pytest.raises(IntegrityError):
        approval_service.approve("original", "BG01", 2, actor="operator")

    assert approval_service.current_approval("original", "BG01") == previous
    assert export_path.read_bytes() == export_bytes
    assert store.paths.state_file("original").read_bytes() == state_bytes
    assert store.events.read() == events_before
    assert sorted(
        path.name for path in store.paths.exports_dir("original").iterdir()
    ) == ["BG01.png"]
    # The previous approval remains usable for reference resolution.
    resolution = ReferenceLoader(store).resolve("original", "CH-NI")
    assert [image.asset_id for image in resolution.attached] == ["BG01"]


def test_staged_export_is_cleaned_when_exporter_fails_after_writing(
    approval_service, approved_attempt, monkeypatch
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    original_export = (store.root / previous.export_path).read_bytes()

    def failing_export(master, destination):
        destination.write_bytes(b"partial staged bytes")
        raise IntegrityError("simulated failure after writing staged export")

    monkeypatch.setattr(approval_service.exporter, "export", failing_export)

    with pytest.raises(IntegrityError):
        approval_service.approve("original", "BG01", 2, actor="operator")

    assert approval_service.current_approval("original", "BG01") == previous
    assert (store.root / previous.export_path).read_bytes() == original_export
    assert sorted(
        path.name for path in store.paths.exports_dir("original").iterdir()
    ) == ["BG01.png"]


def test_revocation_clears_active_approval_and_retains_master_and_export(
    approval_service, approved_attempt
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    attempt_dir = store.paths.attempt_dir("original", "BG01", previous.attempt_number)
    master = attempt_dir / "01.png"
    master_bytes = master.read_bytes()
    export_path = store.root / previous.export_path
    export_bytes = export_path.read_bytes()

    revoked = approval_service.revoke("original", "BG01", "operator")

    assert revoked == previous
    assert approval_service.current_approval("original", "BG01") is None
    state = store.load_state("original")
    asset_state = state.assets["BG01"]
    assert asset_state.status is AssetStatus.PENDING
    assert asset_state.approval is None
    assert asset_state.review_assignment is None
    assert asset_state.specification_changed is False
    assert master.read_bytes() == master_bytes
    assert export_path.read_bytes() == export_bytes

    events = [e for e in store.events.read() if e.type == "approval.revoked"]
    assert len(events) == 1
    event = events[0]
    assert event.actor == "operator"
    assert event.payload["asset_id"] == "BG01"
    assert event.payload["set_id"] == "original"
    assert event.payload["previous_approval"]["attempt_number"] == 1
    assert event.payload["previous_approval"]["master_sha256"] == previous.master_sha256
    assert event.payload["previous_approval"]["export_sha256"] == previous.export_sha256
    assert event.payload["timestamp"] == event.timestamp

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")
    assert resolution.attached == ()
    assert resolution.missing == ("BG01",)

    # The retained attempt and export can be approved again.
    reapproved = approval_service.approve("original", "BG01", 1, actor="operator")
    assert reapproved.attempt_number == 1
    assert (store.root / reapproved.export_path).read_bytes() == master_bytes


def test_revoke_without_active_approval_is_refused(approval_service, record_attempt):
    store = approval_service.store
    record_attempt(number=1)
    events_before = store.events.read()
    with pytest.raises(ApprovalError):
        approval_service.revoke("original", "BG01", "operator")
    assert approval_service.current_approval("original", "BG01") is None
    assert store.events.read() == events_before


def test_revocation_state_failure_rolls_back(approval_service, approved_attempt, monkeypatch):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    state_bytes = store.paths.state_file("original").read_bytes()
    events_before = store.events.read()

    def failing_save_state(set_id, state):
        raise IntegrityError("simulated state write failure")

    monkeypatch.setattr(store, "save_state", failing_save_state)

    with pytest.raises(IntegrityError):
        approval_service.revoke("original", "BG01", "operator")

    assert approval_service.current_approval("original", "BG01") == previous
    assert store.paths.state_file("original").read_bytes() == state_bytes
    assert store.events.read() == events_before


def test_disabled_validator_is_skipped_and_enabled_validator_runs(
    store, approval_service, record_attempt, png_data
):
    record_attempt(
        "BG01",
        images=(ProviderImage(png_data(), "image/png"),),
        number=1,
    )
    validator = FindingValidator(
        (ValidationFinding("blocked", "not permitted by project validator", "error"),)
    )
    config = store.load_config()
    store.save_config(
        replace(config, validation_capabilities={"sprite_check": {"enabled": False}})
    )
    service = ApprovalService(store, validators={"sprite_check": validator})

    approval = service.approve("original", "BG01", 1, actor="operator")
    assert approval.attempt_number == 1
    assert validator.calls == []

    store.save_config(
        replace(
            store.load_config(),
            validation_capabilities={"sprite_check": {"enabled": True}},
        )
    )
    with pytest.raises(ApprovalError):
        service.approve("original", "BG01", 1, actor="operator")
    assert validator.calls
    assert service.current_approval("original", "BG01") == approval


def test_approve_rejects_unknown_asset_and_invalid_arguments(
    approval_service, record_attempt, png_data
):
    store = approval_service.store
    record_attempt(
        "BG01",
        images=(ProviderImage(png_data(), "image/png"),),
        number=1,
    )
    with pytest.raises(ValidationFailed):
        approval_service.approve("original", "NOPE", 1, actor="operator")
    with pytest.raises(ValidationFailed):
        approval_service.approve("original", "BG01", 1, actor="")
    with pytest.raises(ValidationFailed):
        approval_service.approve(
            "original",
            "BG01",
            1,
            actor="operator",
            acknowledged_warnings="soft_glow",  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationFailed):
        approval_service.approve("unknown-set", "BG01", 1, actor="operator")
    assert approval_service.current_approval("original", "BG01") is None
