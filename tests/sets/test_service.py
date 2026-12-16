"""Isolated set management, deletion, and group redo tests."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from decimal import Decimal

import pytest

from assetgen.approval import ApprovalService
from assetgen.domain.errors import (
    ConflictError,
    IntegrityError,
    ValidationFailed,
)
from assetgen.domain.sets import (
    GroupOperationConfirmation,
    GroupOperationPreview,
    GroupSummary,
    SetSummary,
)
from assetgen.formats.jsonio import dumps_json, loads_json
from assetgen.generation.service import AttemptRecorder
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository
from assetgen.sets import SetService

from .conftest import GROUPS, make_asset, png_bytes


def snapshot_tree(root) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def test_active_set_selection_persists_and_display_names_are_preserved(tmp_path):
    root = tmp_path / "Persist.assetgen"
    project = ProjectStore.create(root, "Persist")
    try:
        service = SetService(project)
        created = service.create_empty("Nika Concept")
        assert isinstance(created, SetSummary)
        assert created.set_id == "nika-concept"
        assert created.name == "Nika Concept"
        assert created.active is False
        # Creating an empty set does not change the persisted active selection.
        assert project.load_config().active_set == "original"

        switched = service.switch(created.set_id)
        assert switched.active is True
        assert project.load_config().active_set == "nika-concept"
    finally:
        project.close()

    reopened = ProjectStore.open(root, writable=True)
    try:
        service = SetService(reopened)
        assert reopened.load_config().active_set == "nika-concept"
        summaries = service.summaries()
        by_id = {summary.set_id: summary for summary in summaries}
        assert set(by_id) == {"original", "nika-concept"}
        active = by_id["nika-concept"]
        assert active.active is True
        assert active.name == "Nika Concept"
        assert active.created_at == created.created_at
        assert by_id["original"].active is False

        # Switching back also persists across a further reopen.
        service.switch("original")
        assert reopened.load_config().active_set == "original"
    finally:
        reopened.close()

    reopened_again = ProjectStore.open(root, writable=True)
    try:
        assert reopened_again.load_config().active_set == "original"
        assert any(
            summary.set_id == "original" and summary.active
            for summary in SetService(reopened_again).summaries()
        )
    finally:
        reopened_again.close()


def test_create_empty_generates_unique_stable_ids_and_rejects_empty_names(store):
    service = SetService(store)
    first = service.create_empty("Nika Concept")
    second = service.create_empty("Nika Concept")
    assert first.set_id == "nika-concept"
    assert second.set_id == "nika-concept-2"
    assert second.name == "Nika Concept"
    assert first.created_at
    assert store.load_set_metadata(first.set_id).name == "Nika Concept"

    with pytest.raises(ValidationFailed):
        service.create_empty("   ")
    with pytest.raises(ValidationFailed):
        service.create_empty("Bad\nName")

    unicode_summary = service.create_empty("Café — Nika")
    assert unicode_summary.name == "Café — Nika"
    assert unicode_summary.set_id == "cafe-nika"


def test_new_empty_set_has_no_production_data_or_cross_set_references(
    store, record_attempt, approve
):
    WorkingRepository(store).save_prompt_override("original", "CH-NI", "Special")
    record_attempt("CH-NI", number=1)
    approve("original", "CH-NI", 1)

    service = SetService(store)
    created = service.create_empty("Clean Slate")
    set_dir = store.paths.set_dir(created.set_id)
    assert list((set_dir / "prompts").iterdir()) == []
    assert list((set_dir / "attempts").iterdir()) == []
    assert list((set_dir / "exports").iterdir()) == []
    assert not store.paths.integration_file(created.set_id).exists()
    assert dict(store.load_state(created.set_id).assets) == {}
    assert ApprovalService(store).current_approval(created.set_id, "CH-NI") is None
    assert AttemptRecorder(store).list(created.set_id, "CH-NI") == ()

    working = WorkingRepository(store)
    assert not working.has_prompt_override(created.set_id, "CH-NI")
    assert working.working_prompt(created.set_id, "CH-NI") == "Inventory prompt for CH-NI"

    # Nothing in the new set refers back to the source set's production data.
    for path in set_dir.rglob("*"):
        assert not path.is_symlink()
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert "sets/original" not in text
            assert "Special" not in text

    summary = next(s for s in service.summaries() if s.set_id == created.set_id)
    assert summary.asset_count == 6
    assert summary.approved_count == 0
    assert summary.attempt_count == 0
    assert summary.known_cost_usd == 0
    assert summary.has_unknown_cost is False

    # The source set is untouched.
    assert store.load_state("original").asset_state("CH-NI").is_approved


def test_delete_refuses_active_set_and_requires_exact_typed_name(store):
    service = SetService(store)
    created = service.create_empty("Disposable")
    events_before = store.paths.events.read_bytes()

    with pytest.raises(ConflictError):
        service.delete("original", "original")
    assert store.paths.set_dir("original").is_dir()
    assert store.load_config().active_set == "original"
    assert store.paths.events.read_bytes() == events_before

    with pytest.raises(ValidationFailed):
        service.delete(created.set_id, "Wrong Name")
    with pytest.raises(ValidationFailed):
        service.delete(created.set_id, " Disposable")
    with pytest.raises(ValidationFailed):
        service.delete(created.set_id, "disposable")
    assert store.paths.set_dir(created.set_id).is_dir()
    assert store.paths.events.read_bytes() == events_before
    assert store.paths.set_metadata(created.set_id).is_file()

    # Switching to the new set protects it from deletion as the active set.
    service.switch(created.set_id)
    events_after_switch = store.paths.events.read_bytes()
    with pytest.raises(ConflictError):
        service.delete(created.set_id, "Disposable")
    assert store.paths.set_dir(created.set_id).is_dir()
    assert store.paths.events.read_bytes() == events_after_switch

    service.switch("original")
    deleted = service.delete(created.set_id, "Disposable")
    assert isinstance(deleted, SetSummary)
    assert deleted.set_id == created.set_id
    assert deleted.name == "Disposable"
    assert not store.paths.set_dir(created.set_id).exists()
    assert not any(s.set_id == created.set_id for s in service.summaries())

    events = store.events.read()
    assert events[-1].type == "set.deleted"
    assert events[-1].payload["set_id"] == created.set_id
    assert events[-1].payload["name"] == "Disposable"
    assert any(
        path.endswith(f"sets/{created.set_id}/state.json")
        for path in events[-1].payload["affected_files"]
    )
    assert events[-1].payload["file_count"] == len(
        events[-1].payload["affected_files"]
    )


def test_summaries_list_progress_creation_date_attempts_and_known_cost(
    store, record_attempt, approve
):
    record_attempt("CH-NI", number=1, cost=Decimal("0.25"))
    record_attempt("CH-NI", number=2, cost=Decimal("0.10"))
    record_attempt("BG01", number=1, cost=None)
    approve("original", "CH-NI", 1)

    service = SetService(store)
    service.create_empty("Alternate")
    summaries = service.summaries()
    by_id = {summary.set_id: summary for summary in summaries}
    assert set(by_id) == {"original", "alternate"}

    original = by_id["original"]
    assert original.active is True
    assert original.name == "original"
    assert original.created_at
    assert original.asset_count == 6
    assert original.approved_count == 1
    assert original.attempt_count == 3
    assert str(original.known_cost_usd) == "0.35"
    assert original.has_unknown_cost is True

    alternate = by_id["alternate"]
    assert alternate.active is False
    assert alternate.asset_count == 6
    assert alternate.approved_count == 0
    assert alternate.attempt_count == 0
    assert str(alternate.known_cost_usd) == "0"
    assert alternate.has_unknown_cost is False


def test_group_aliases_and_character_style_membership_resolution(store):
    service = SetService(store)
    groups = {summary.group_id: summary for summary in service.groups()}
    assert set(groups) == {
        "character/nika",
        "character/protagonist",
        "props",
    }
    nika = groups["character/nika"]
    assert isinstance(nika, GroupSummary)
    assert nika.display_name == "Nika"
    assert nika.aliases == ("Nika Voss", "NIKA")
    assert nika.description == "Nika character assets."
    assert nika.members == ("CH-NI", "CH-NI-ALT", "CH-NI-UN")
    assert groups["character/protagonist"].members == ("CH-NI", "CH-PR")
    assert groups["props"].members == ("BG01", "BG02")

    for reference in (
        "character/nika",
        "Nika",
        "nika",
        "NIKA",
        "Nika Voss",
        " nika voss ",
    ):
        preview = service.preview_redo(reference)
        assert isinstance(preview, GroupOperationPreview)
        assert preview.group_id == "character/nika"
        assert preview.display_name == "Nika"
        assert preview.aliases == ("Nika Voss", "NIKA")
        assert preview.members == ("CH-NI", "CH-NI-ALT", "CH-NI-UN")
        assert preview.source_set == "original"
        assert preview.destination_set == "original"

    hero_preview = service.preview_redo("Hero")
    assert hero_preview.group_id == "character/protagonist"
    assert hero_preview.members == ("CH-NI", "CH-PR")

    with pytest.raises(ValidationFailed):
        service.preview_redo("missing-group")
    with pytest.raises(ValidationFailed):
        service.preview_redo("   ")

    # Ambiguous aliases are refused rather than resolving silently.
    duplicate = replace(
        GROUPS[1],
        id="character/rival",
        display_name="Rival",
        aliases=("Hero",),
    )
    store.save_config(replace(store.load_config(), groups=(*GROUPS, duplicate)))
    with pytest.raises(ValidationFailed):
        service.preview_redo("Hero")


def _seed_integration(store, set_id: str) -> None:
    payload = {
        "format_version": 1,
        "target_fingerprint": "abc123",
        "assets": {
            "CH-NI": {"member": True, "export_sha256": "a" * 64},
            "CH-NI-ALT": {"member": True, "export_sha256": "b" * 64},
            "CH-PR": {"member": True, "export_sha256": "c" * 64},
        },
        "register": [
            {"asset_id": "CH-NI", "order": 1},
            {"asset_id": "CH-NI-ALT", "order": 2},
            {"asset_id": "CH-PR", "order": 3},
        ],
        "members": ["CH-NI", "CH-NI-ALT", "CH-PR"],
        "rules": {"stage_height": 1080},
    }
    path = store.paths.integration_file(set_id)
    path.write_text(dumps_json(payload), encoding="utf-8")


def _assert_no_asset_mentions(value, asset_ids: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            assert key not in asset_ids
            _assert_no_asset_mentions(item, asset_ids)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                assert item not in asset_ids
            else:
                _assert_no_asset_mentions(item, asset_ids)
    elif isinstance(value, str):
        assert value not in asset_ids


def test_redo_retains_attempts_and_clears_approvals_and_integration_membership(
    store, record_attempt, approve
):
    WorkingRepository(store).save_prompt_override("original", "CH-NI", "Keep prompt")
    record_attempt("CH-NI", number=1, prompt="first")
    approve("original", "CH-NI", 1)
    record_attempt("CH-NI-ALT", number=1)
    approve("original", "CH-NI-ALT", 1)
    record_attempt("CH-NI-UN", number=1)
    record_attempt("CH-PR", number=1)
    approve("original", "CH-PR", 1)
    _seed_integration(store, "original")

    attempts_before = snapshot_tree(store.paths.attempts_dir("original"))
    exports_before = snapshot_tree(store.paths.exports_dir("original"))

    service = SetService(store)
    preview = service.preview_redo("Nika Voss")
    assert preview.operation == "redo"
    assert preview.source_set == "original"
    assert preview.destination_set == "original"
    assert preview.members == ("CH-NI", "CH-NI-ALT", "CH-NI-UN")
    assert preview.approved_members == ("CH-NI", "CH-NI-ALT")
    assert preview.unapproved_members == ("CH-NI-UN",)
    assert len(preview.plan_hash) == 64
    confirmation = preview.confirmation()
    assert isinstance(confirmation, GroupOperationConfirmation)
    assert confirmation.plan_hash == preview.plan_hash

    result = service.redo_group("Nika Voss", confirmation)
    assert result.plan_hash == preview.plan_hash

    approvals = ApprovalService(store)
    assert approvals.current_approval("original", "CH-NI") is None
    assert approvals.current_approval("original", "CH-NI-ALT") is None
    # Non-members and unapproved members are unaffected.
    assert approvals.current_approval("original", "CH-PR") is not None
    assert approvals.current_approval("original", "CH-NI-UN") is None
    state = store.load_state("original")
    assert "CH-NI" not in state.assets
    assert "CH-NI-ALT" not in state.assets
    assert "CH-PR" in state.assets
    assert state.asset_state("CH-PR").is_approved

    # Attempts and exports are retained byte-for-byte.
    assert snapshot_tree(store.paths.attempts_dir("original")) == attempts_before
    assert snapshot_tree(store.paths.exports_dir("original")) == exports_before
    assert WorkingRepository(store).working_prompt("original", "CH-NI") == "Keep prompt"

    integration = loads_json(
        store.paths.integration_file("original").read_text(encoding="utf-8")
    )
    _assert_no_asset_mentions(integration, {"CH-NI", "CH-NI-ALT"})
    assert "CH-PR" in integration["assets"]
    assert integration["assets"]["CH-PR"]["member"] is True
    assert integration["register"] == [{"asset_id": "CH-PR", "order": 3}]
    assert integration["members"] == ["CH-PR"]
    assert integration["rules"] == {"stage_height": 1080}
    assert integration["target_fingerprint"] == "abc123"

    event = store.events.read()[-1]
    assert event.type == "group.redone"
    assert event.payload["operation"] == "redo"
    assert event.payload["set_id"] == "original"
    assert event.payload["source_set"] == "original"
    assert event.payload["destination_set"] == "original"
    assert event.payload["group_id"] == "character/nika"
    assert event.payload["display_name"] == "Nika"
    assert list(event.payload["aliases"]) == ["Nika Voss", "NIKA"]
    assert list(event.payload["members"]) == ["CH-NI", "CH-NI-ALT", "CH-NI-UN"]
    assert list(event.payload["approved_members"]) == ["CH-NI", "CH-NI-ALT"]
    assert list(event.payload["unapproved_members"]) == ["CH-NI-UN"]
    assert event.payload["plan_hash"] == preview.plan_hash
    assert list(event.payload["cleared_approvals"]) == ["CH-NI", "CH-NI-ALT"]
    assert list(event.payload["integration_membership"]) == ["CH-NI", "CH-NI-ALT"]


def test_redo_confirmation_must_match_current_preview_state(
    store, record_attempt, approve
):
    service = SetService(store)
    record_attempt("CH-NI", number=1)
    approve("original", "CH-NI", 1)
    record_attempt("CH-NI-UN", number=1)

    preview = service.preview_redo("character/nika")
    stale_confirmation = preview.confirmation()
    assert preview.approved_members == ("CH-NI",)

    # Approving another member changes the scope and invalidates the preview.
    approve("original", "CH-NI-UN", 1)
    state_before = (store.paths.state_file("original")).read_bytes()
    events_before = store.paths.events.read_bytes()
    with pytest.raises(ConflictError):
        service.redo_group("character/nika", stale_confirmation)
    assert (store.paths.state_file("original")).read_bytes() == state_before
    assert store.paths.events.read_bytes() == events_before
    assert ApprovalService(store).current_approval("original", "CH-NI") is not None

    with pytest.raises(ValidationFailed):
        service.redo_group("character/nika", "not-a-confirmation")
    with pytest.raises(ConflictError):
        service.redo_group(
            "character/nika", GroupOperationConfirmation(plan_hash="0" * 64)
        )

    fresh = service.preview_redo("character/nika")
    assert fresh.approved_members == ("CH-NI", "CH-NI-UN")
    assert fresh.plan_hash != preview.plan_hash
    assert fresh.confirmation().plan_hash == fresh.plan_hash
    service.redo_group("character/nika", fresh.confirmation())
    assert ApprovalService(store).current_approval("original", "CH-NI") is None
    assert ApprovalService(store).current_approval("original", "CH-NI-UN") is None


def test_redo_rolls_back_state_integration_and_event_on_failure(
    store, record_attempt, approve, monkeypatch
):
    record_attempt("CH-NI", number=1)
    approve("original", "CH-NI", 1)
    _seed_integration(store, "original")
    service = SetService(store)
    preview = service.preview_redo("character/nika")

    state_before = store.paths.state_file("original").read_bytes()
    events_before = store.paths.events.read_bytes()
    integration_before = store.paths.integration_file("original").read_bytes()

    def broken_append(event):
        raise IntegrityError("injected event failure")

    monkeypatch.setattr(store, "append_event", broken_append)
    with pytest.raises(IntegrityError):
        service.redo_group("character/nika", preview.confirmation())

    assert store.paths.state_file("original").read_bytes() == state_before
    assert store.paths.events.read_bytes() == events_before
    assert store.paths.integration_file("original").read_bytes() == integration_before
    assert ApprovalService(store).current_approval("original", "CH-NI") is not None


def test_preview_redo_does_not_modify_project(store, record_attempt, approve):
    record_attempt("CH-NI", number=1)
    approve("original", "CH-NI", 1)
    service = SetService(store)
    before = snapshot_tree(store.root)
    service.preview_redo("character/nika")
    assert snapshot_tree(store.root) == before


def test_read_only_service_allows_reads_and_refuses_mutations(store, record_attempt, approve):
    record_attempt("CH-NI", number=1)
    approve("original", "CH-NI", 1)
    service = SetService(store)
    alternate = service.create_empty("Alternate")
    service.switch(alternate.set_id)
    preview = service.preview_copy("character/nika", "original")

    read_only = ProjectStore.open(store.root, writable=False)
    try:
        reader = SetService(read_only)
        summaries = reader.summaries()
        assert {summary.set_id for summary in summaries} == {
            "original",
            alternate.set_id,
        }
        reader.preview_redo("character/nika")
        reader.preview_copy("character/nika", "original")
        reader.groups()

        with pytest.raises(ConflictError):
            reader.create_empty("Nope")
        with pytest.raises(ConflictError):
            reader.switch(alternate.set_id)
        with pytest.raises(ConflictError):
            reader.delete(alternate.set_id, "Alternate")
        with pytest.raises(ConflictError):
            reader.redo_group("character/nika", reader.preview_redo("character/nika").confirmation())
        with pytest.raises(ConflictError):
            reader.copy_group("character/nika", "original", preview.confirmation())
    finally:
        read_only.close()


def test_switch_rejects_unknown_set_and_invalid_state(store):
    service = SetService(store)
    with pytest.raises(ValidationFailed):
        service.switch("missing")
    with pytest.raises(ValidationFailed):
        service.switch("bad/id")
    assert store.load_config().active_set == "original"
