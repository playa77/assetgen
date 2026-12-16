"""Group copy isolation, provenance, hash verification, and rollback tests."""

from __future__ import annotations

import hashlib
from decimal import Decimal
from types import SimpleNamespace

import pytest

from assetgen.approval import ApprovalService
from assetgen.domain.attempts import AttemptReference
from assetgen.domain.errors import (
    ConflictError,
    IntegrityError,
    ValidationFailed,
)
from assetgen.domain.sets import GroupOperationConfirmation
from assetgen.generation import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.project.working import WorkingRepository
from assetgen.sets import SetService

from .conftest import png_bytes


def snapshot_tree(root) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            result[relative] = b"<symlink>"
        elif path.is_dir():
            result[relative] = b"<dir>"
        else:
            result[relative] = path.read_bytes()
    return result


@pytest.fixture
def prepared(store, record_attempt, approve):
    red = png_bytes((255, 0, 0, 255))
    green = png_bytes((0, 255, 0, 255))
    blue = png_bytes((0, 0, 255, 255))
    bg01_bytes = png_bytes((10, 20, 30, 255))
    attached = AttemptReference(
        asset_id="BG01",
        sha256=hashlib.sha256(bg01_bytes).hexdigest(),
        media_type="image/png",
        export_path="sets/original/exports/BG01.png",
    )
    specification = {
        "asset": {"id": "CH-NI"},
        "inventory_sha256": store.inventory_hash(),
        "request": {
            "model": "test/model",
            "references": [attached.to_dict()],
        },
    }
    source_attempt = record_attempt(
        "CH-NI",
        number=1,
        images=(
            ProviderImage(red, "image/png"),
            ProviderImage(green, "image/png"),
        ),
        prompt="source prompt",
        attached_references=(attached,),
        specification=specification,
        cost=Decimal("0.25"),
    )
    source_approval = approve("original", "CH-NI", 1)
    record_attempt("CH-NI", number=2, prompt="unapproved later attempt")

    source_alt_attempt = record_attempt(
        "CH-NI-ALT",
        number=1,
        images=(ProviderImage(blue, "image/png"),),
        prompt="alt prompt",
        cost=Decimal("0.10"),
    )
    approve("original", "CH-NI-ALT", 1)
    record_attempt("CH-NI-UN", number=1, prompt="unapproved source")
    record_attempt("CH-PR", number=1, prompt="nonmember")
    approve("original", "CH-PR", 1)
    WorkingRepository(store).save_prompt_override("original", "CH-NI", "Source override")

    service = SetService(store)
    alternate = service.create_empty("Alternate")
    service.switch(alternate.set_id)
    record_attempt(
        "CH-NI",
        set_id=alternate.set_id,
        number=3,
        prompt="destination existing",
    )
    record_attempt(
        "CH-NI-UN",
        set_id=alternate.set_id,
        number=1,
        prompt="destination unapproved",
    )
    WorkingRepository(store).save_prompt_override(
        alternate.set_id, "CH-NI-UN", "Destination override"
    )
    return SimpleNamespace(
        service=service,
        store=store,
        source_set="original",
        destination_set=alternate.set_id,
        alternate=alternate,
        source_attempt=source_attempt,
        source_approval=source_approval,
        source_alt_attempt=source_alt_attempt,
        attached=attached,
        red=red,
        green=green,
        blue=blue,
    )


def test_preview_copy_records_exact_scope_and_confirmation(prepared):
    service = prepared.service
    alt_before = snapshot_tree(prepared.store.paths.set_dir(prepared.destination_set))

    preview = service.preview_copy("Nika Voss", "original")
    assert preview.operation == "copy"
    assert preview.group_id == "character/nika"
    assert preview.display_name == "Nika"
    assert preview.aliases == ("Nika Voss", "NIKA")
    assert preview.members == ("CH-NI", "CH-NI-ALT", "CH-NI-UN")
    assert preview.approved_members == ("CH-NI", "CH-NI-ALT")
    assert preview.unapproved_members == ("CH-NI-UN",)
    assert preview.source_set == "original"
    assert preview.destination_set == prepared.destination_set
    assert len(preview.plan_hash) == 64

    copies = preview.details["copied_assets"]
    assert [
        (
            copy["asset_id"],
            copy["source_set"],
            copy["source_attempt_number"],
            copy["destination_set"],
            copy["destination_attempt_number"],
            copy["export_path"],
        )
        for copy in copies
    ] == [
        (
            "CH-NI",
            "original",
            1,
            prepared.destination_set,
            4,
            f"sets/{prepared.destination_set}/exports/CH-NI.png",
        ),
        (
            "CH-NI-ALT",
            "original",
            1,
            prepared.destination_set,
            1,
            f"sets/{prepared.destination_set}/exports/CH-NI-ALT.png",
        ),
    ]
    assert preview.details["skipped_unapproved"] == ("CH-NI-UN",)

    confirmation = preview.confirmation()
    assert isinstance(confirmation, GroupOperationConfirmation)
    assert confirmation.plan_hash == preview.plan_hash

    # Preview is read-only.
    assert snapshot_tree(prepared.store.paths.set_dir(prepared.destination_set)) == alt_before


def test_preview_copy_refuses_same_set_and_unknown_source(prepared):
    service = prepared.service
    with pytest.raises(ConflictError):
        service.preview_copy("character/nika", prepared.destination_set)
    with pytest.raises(ValidationFailed):
        service.preview_copy("character/nika", "missing-set")
    with pytest.raises(ValidationFailed):
        service.preview_copy("unknown-group", "original")


def test_copy_group_copies_only_approved_assets_with_new_attempts_and_provenance(
    prepared,
):
    store = prepared.store
    service = prepared.service
    source_before = snapshot_tree(store.paths.set_dir("original"))
    dest_before_state = store.load_state(prepared.destination_set)

    preview = service.preview_copy("character/nika", "original")
    result = service.copy_group("character/nika", "original", preview.confirmation())
    assert result.plan_hash == preview.plan_hash
    assert result.members == preview.members
    assert result.approved_members == ("CH-NI", "CH-NI-ALT")

    recorder = AttemptRecorder(store)
    dest_attempts = recorder.list(prepared.destination_set, "CH-NI")
    assert [record.attempt_number for record in dest_attempts] == [3, 4]

    copied = recorder.get(prepared.destination_set, "CH-NI", 4)
    assert copied.set_id == prepared.destination_set
    assert copied.asset_id == "CH-NI"
    assert copied.attempt_number == 4
    assert dict(copied.copied_from) == {
        "set_id": "original",
        "asset_id": "CH-NI",
        "attempt_number": 1,
    }
    source = prepared.source_attempt
    assert copied.provider == source.provider
    assert copied.model == source.model
    assert copied.started_at == source.started_at
    assert copied.completed_at == source.completed_at
    assert copied.elapsed_s == source.elapsed_s
    assert copied.cost_usd == source.cost_usd
    assert copied.inventory_sha256 == source.inventory_sha256
    assert copied.specification["asset"] == source.specification["asset"]
    assert copied.images == source.images
    assert len(copied.images) == 2
    assert copied.primary_image.sha256 == hashlib.sha256(prepared.red).hexdigest()
    assert copied.extra_images[0].sha256 == hashlib.sha256(prepared.green).hexdigest()
    assert copied.prompt_path == "prompt.txt"
    copied_dir = store.paths.attempt_dir(prepared.destination_set, "CH-NI", 4)
    assert (copied_dir / "prompt.txt").read_text(encoding="utf-8") == "source prompt"
    assert (copied_dir / "01.png").read_bytes() == prepared.red
    assert (copied_dir / "02.png").read_bytes() == prepared.green

    # Cross-set reference paths in copied attempt metadata are re-rooted.
    assert (
        copied.attached_references[0].export_path
        == f"sets/{prepared.destination_set}/exports/BG01.png"
    )
    assert (
        copied.specification["request"]["references"][0]["export_path"]
        == f"sets/{prepared.destination_set}/exports/BG01.png"
    )
    assert copied.specification["request"]["model"] == "test/model"

    alt_copied = recorder.get(prepared.destination_set, "CH-NI-ALT", 1)
    assert dict(alt_copied.copied_from) == {
        "set_id": "original",
        "asset_id": "CH-NI-ALT",
        "attempt_number": 1,
    }
    assert alt_copied.images[0].sha256 == hashlib.sha256(prepared.blue).hexdigest()

    approvals = ApprovalService(store)
    dest_approval = approvals.current_approval(prepared.destination_set, "CH-NI")
    assert dest_approval is not None
    assert dest_approval.attempt_number == 4
    assert dest_approval.master_sha256 == prepared.source_approval.master_sha256
    assert dest_approval.export_sha256 == prepared.source_approval.export_sha256
    assert dest_approval.export_path == (
        f"sets/{prepared.destination_set}/exports/CH-NI.png"
    )
    assert dest_approval.model == prepared.source_approval.model
    assert dest_approval.specification_revision == (
        prepared.source_approval.specification_revision
    )
    assert dest_approval.actor == prepared.source_approval.actor
    assert dest_approval.timestamp == prepared.source_approval.timestamp
    assert dest_approval.reviewer == prepared.source_approval.reviewer

    dest_export = store.paths.export_file(prepared.destination_set, "CH-NI", ".png")
    source_export = store.paths.export_file("original", "CH-NI", ".png")
    assert dest_export.read_bytes() == source_export.read_bytes()
    assert (
        hashlib.sha256(dest_export.read_bytes()).hexdigest()
        == dest_approval.export_sha256
    )
    dest_alt_approval = approvals.current_approval(
        prepared.destination_set, "CH-NI-ALT"
    )
    assert dest_alt_approval is not None
    assert dest_alt_approval.attempt_number == 1
    assert dest_alt_approval.export_path == (
        f"sets/{prepared.destination_set}/exports/CH-NI-ALT.png"
    )

    # Unapproved source members stay unchanged in the destination.
    dest_state = store.load_state(prepared.destination_set)
    assert dest_state.asset_state("CH-NI-UN") == dest_before_state.asset_state(
        "CH-NI-UN"
    )
    assert approvals.current_approval(prepared.destination_set, "CH-NI-UN") is None
    assert [
        record.attempt_number
        for record in recorder.list(prepared.destination_set, "CH-NI-UN")
    ] == [1]
    unapproved_dir = store.paths.attempt_dir(prepared.destination_set, "CH-NI-UN", 1)
    assert (unapproved_dir / "attempt.json").is_file()
    assert (
        WorkingRepository(store).working_prompt(prepared.destination_set, "CH-NI-UN")
        == "Destination override"
    )
    assert not WorkingRepository(store).has_prompt_override(
        prepared.destination_set, "CH-NI"
    )

    # Non-members and unapproved source attempts are not copied.
    assert recorder.list(prepared.destination_set, "CH-PR") == ()
    assert approvals.current_approval(prepared.destination_set, "CH-PR") is None
    assert [
        record.attempt_number for record in recorder.list("original", "CH-NI")
    ] == [1, 2]
    assert [record.attempt_number for record in recorder.list("original", "CH-NI-UN")] == [1]

    # The source set is completely untouched.
    assert snapshot_tree(store.paths.set_dir("original")) == source_before

    # No destination file depends on or points into the source set.
    for path in store.paths.set_dir(prepared.destination_set).rglob("*"):
        assert not path.is_symlink()
        if path.is_file() and path.suffix in {".json", ".txt"}:
            text = path.read_text(encoding="utf-8")
            assert "sets/original" not in text
            assert "/original/" not in text

    event = store.events.read()[-1]
    assert event.type == "group.copied"
    payload = event.payload
    assert payload["operation"] == "copy"
    assert payload["group_id"] == "character/nika"
    assert payload["display_name"] == "Nika"
    assert list(payload["aliases"]) == ["Nika Voss", "NIKA"]
    assert payload["source_set"] == "original"
    assert payload["destination_set"] == prepared.destination_set
    assert list(payload["members"]) == ["CH-NI", "CH-NI-ALT", "CH-NI-UN"]
    assert list(payload["approved_members"]) == ["CH-NI", "CH-NI-ALT"]
    assert list(payload["unapproved_members"]) == ["CH-NI-UN"]
    assert payload["plan_hash"] == preview.plan_hash
    assert [
        (
            item["asset_id"],
            item["source_set"],
            item["source_attempt_number"],
            item["destination_set"],
            item["destination_attempt_number"],
        )
        for item in payload["copied_attempts"]
    ] == [
        ("CH-NI", "original", 1, prepared.destination_set, 4),
        ("CH-NI-ALT", "original", 1, prepared.destination_set, 1),
    ]
    assert payload["copied_attempts"][0]["export_sha256"] == (
        prepared.source_approval.export_sha256
    )


def test_copy_confirmation_must_match_current_preview_state(prepared):
    service = prepared.service
    store = prepared.store
    preview = service.preview_copy("Nika Voss", "original")
    alt_before = snapshot_tree(store.paths.set_dir(prepared.destination_set))

    ApprovalService(store).revoke("original", "CH-NI-ALT", "operator")
    events_before = store.paths.events.read_bytes()
    with pytest.raises(ConflictError):
        service.copy_group("Nika Voss", "original", preview.confirmation())
    assert snapshot_tree(store.paths.set_dir(prepared.destination_set)) == alt_before
    assert store.paths.events.read_bytes() == events_before

    fresh = service.preview_copy("Nika Voss", "original")
    assert fresh.approved_members == ("CH-NI",)
    assert fresh.unapproved_members == ("CH-NI-ALT", "CH-NI-UN")
    assert fresh.plan_hash != preview.plan_hash

    with pytest.raises(ConflictError):
        service.copy_group(
            "Nika Voss",
            "original",
            GroupOperationConfirmation(plan_hash="0" * 64),
        )
    with pytest.raises(ValidationFailed):
        service.copy_group("Nika Voss", "original", "not-a-confirmation")
    assert snapshot_tree(store.paths.set_dir(prepared.destination_set)) == alt_before

    service.copy_group("Nika Voss", "original", fresh.confirmation())
    assert AttemptRecorder(store).list(prepared.destination_set, "CH-NI-ALT") == ()
    assert ApprovalService(store).current_approval(
        prepared.destination_set, "CH-NI-ALT"
    ) is None


def test_copy_preview_refuses_tampered_source_export(prepared):
    source_export = prepared.store.paths.export_file("original", "CH-NI", ".png")
    source_export.write_bytes(b"tampered export")
    with pytest.raises(IntegrityError):
        prepared.service.preview_copy("character/nika", "original")


def test_copy_preview_refuses_tampered_source_master(prepared):
    master = (
        prepared.store.paths.attempt_dir("original", "CH-NI", 1) / "01.png"
    )
    master.write_bytes(b"tampered master")
    with pytest.raises(IntegrityError):
        prepared.service.preview_copy("character/nika", "original")


def test_copy_reverifies_hashes_at_execution_and_leaves_destination_unchanged(
    prepared,
):
    service = prepared.service
    store = prepared.store
    preview = service.preview_copy("character/nika", "original")
    alt_before = snapshot_tree(store.paths.set_dir(prepared.destination_set))
    events_before = store.paths.events.read_bytes()

    source_export = store.paths.export_file("original", "CH-NI", ".png")
    source_export.write_bytes(b"tampered after preview")

    with pytest.raises(IntegrityError):
        service.copy_group("character/nika", "original", preview.confirmation())
    assert snapshot_tree(store.paths.set_dir(prepared.destination_set)) == alt_before
    assert store.paths.events.read_bytes() == events_before
    assert ApprovalService(store).current_approval(
        prepared.destination_set, "CH-NI"
    ) is None


def test_copy_rolls_back_completely_on_injected_copy_failure(
    prepared, monkeypatch
):
    service = prepared.service
    store = prepared.store
    preview = service.preview_copy("character/nika", "original")
    alt_before = snapshot_tree(store.paths.set_dir(prepared.destination_set))
    events_before = store.paths.events.read_bytes()

    original_copy = service._copy_verified_file

    def failing_copy(source, destination, expected_sha256):
        if "CH-NI-ALT" in str(destination):
            raise IntegrityError("injected copy failure")
        return original_copy(source, destination, expected_sha256)

    monkeypatch.setattr(service, "_copy_verified_file", failing_copy)
    with pytest.raises(IntegrityError):
        service.copy_group("character/nika", "original", preview.confirmation())

    # No staged directories, exports, state, or events survive the failure.
    assert snapshot_tree(store.paths.set_dir(prepared.destination_set)) == alt_before
    assert store.paths.events.read_bytes() == events_before


def test_copy_rolls_back_completely_on_event_append_failure(
    prepared, monkeypatch
):
    service = prepared.service
    store = prepared.store
    preview = service.preview_copy("character/nika", "original")
    alt_before = snapshot_tree(store.paths.set_dir(prepared.destination_set))
    events_before = store.paths.events.read_bytes()

    def failing_append(event):
        raise IntegrityError("injected event failure")

    monkeypatch.setattr(store, "append_event", failing_append)
    with pytest.raises(IntegrityError):
        service.copy_group("character/nika", "original", preview.confirmation())

    assert snapshot_tree(store.paths.set_dir(prepared.destination_set)) == alt_before
    assert store.paths.events.read_bytes() == events_before
    assert ApprovalService(store).current_approval(
        prepared.destination_set, "CH-NI"
    ) is None


def test_copy_rolls_back_completely_on_state_save_failure(
    prepared, monkeypatch
):
    service = prepared.service
    store = prepared.store
    preview = service.preview_copy("character/nika", "original")
    alt_before = snapshot_tree(store.paths.set_dir(prepared.destination_set))
    events_before = store.paths.events.read_bytes()

    def failing_save_state(set_id, state):
        raise IntegrityError("injected state failure")

    monkeypatch.setattr(store, "save_state", failing_save_state)
    with pytest.raises(IntegrityError):
        service.copy_group("character/nika", "original", preview.confirmation())

    assert snapshot_tree(store.paths.set_dir(prepared.destination_set)) == alt_before
    assert store.paths.events.read_bytes() == events_before
