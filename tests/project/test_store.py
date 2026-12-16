"""Tests for the atomic project store, locking, state, and strict JSON."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

import assetgen.project.atomic as atomic
from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.models import GroupDefinition
from assetgen.domain.project import (
    AssetApproval,
    AssetState,
    AssetStatus,
    Event,
    ProjectConfig,
    ReviewAssignment,
    SetMetadata,
    SetState,
)
from assetgen.formats.jsonio import dumps_json, dumps_jsonl_line, loads_json
from assetgen.project import ProjectPaths, ProjectStore, safe_join


TIMESTAMP = "2026-12-15T12:00:00.000000Z"
REVIEW_TIMESTAMP = "2026-12-15T12:05:00.000000Z"


def sample_state(set_id: str = "original") -> SetState:
    approval = AssetApproval(
        attempt_number=2,
        master_sha256="b" * 64,
        export_path=f"sets/{set_id}/exports/BG01.png",
        export_sha256="c" * 64,
        model="test/model",
        specification_revision="d" * 64,
        actor="operator",
        reviewer="Nika",
        timestamp=TIMESTAMP,
    )
    review = ReviewAssignment(
        reviewer="Nika",
        assigned_by="operator",
        assigned_at=REVIEW_TIMESTAMP,
    )
    return SetState(
        set_id=set_id,
        assets={
            "BG01": AssetState(
                status=AssetStatus.APPROVED,
                approval=approval,
                review_assignment=None,
                specification_changed=False,
            ),
            "CH-NI": AssetState(
                status=AssetStatus.PENDING,
                approval=None,
                review_assignment=review,
                specification_changed=True,
            ),
        },
    )


def test_create_makes_required_project_files_and_original_set(tmp_path):
    root = tmp_path / "Demo.assetgen"
    store = ProjectStore.create(root, "Demo")
    try:
        assert store.root == root.resolve()
        assert store.writable is True
        assert store.paths.root == root.resolve()
        assert store.recovery.quarantined == ()

        for relative in (
            "project.json",
            "inventory.txt",
            "events.jsonl",
            "sets/original/set.json",
            "sets/original/state.json",
        ):
            path = store.root / relative
            assert path.is_file()
            assert path.resolve().is_relative_to(store.root)
            path.read_text(encoding="utf-8")  # strict UTF-8 text metadata

        config = store.load_config()
        assert config.format_version == 1
        assert config.name == "Demo"
        assert config.active_set == "original"
        assert str(UUID(config.project_uuid)) == config.project_uuid
        assert config.groups == ()
        assert dict(config.reference_count_policy) == {}
        assert dict(config.validation_capabilities) == {}
        assert dict(config.export_adapters) == {}

        metadata = store.load_set_metadata("original")
        assert metadata.set_id == "original"
        assert metadata.name == "original"
        assert metadata.display_name == "original"
        assert metadata.format_version == 1

        state = store.load_state("original")
        assert state.set_id == "original"
        assert state.assets == {}
        assert state.format_version == 1

        assert (
            store.paths.inventory.read_text(encoding="utf-8")
            == "# AssetGen Inventory 1\n"
        )
        assert store.paths.events.read_bytes() == b""
        assert store.events.read() == ()
    finally:
        store.close()


def test_create_refuses_nonempty_root_without_changing_it(tmp_path):
    root = tmp_path / "Existing.assetgen"
    root.mkdir()
    keep = root / "keep.txt"
    keep.write_text("keep", encoding="utf-8")

    with pytest.raises(ConflictError):
        ProjectStore.create(root, "Demo")

    assert keep.read_text(encoding="utf-8") == "keep"
    assert sorted(path.name for path in root.iterdir()) == ["keep.txt"]


def test_create_accepts_existing_empty_directory(tmp_path):
    root = tmp_path / "Empty.assetgen"
    root.mkdir()
    store = ProjectStore.create(root, "Empty")
    try:
        assert store.root == root.resolve()
        assert store.load_config().name == "Empty"
    finally:
        store.close()


def test_reopen_persists_config_state_and_events(tmp_path):
    root = tmp_path / "Persist.assetgen"
    store = ProjectStore.create(root, "Persist")
    group = GroupDefinition(
        id="character/nika",
        display_name="Nika",
        aliases=("Nika Voss", "NIKA"),
        description="Protagonist character assets.",
    )
    config = replace(
        store.load_config(),
        groups=(group,),
        reference_count_policy={"max_references": 3},
        validation_capabilities={"exit_wound_sprite": {"enabled": True}},
        export_adapters={"exitwound": {"type": "exitwound", "target": "exitwound"}},
    )
    store.save_config(config)
    state = sample_state()
    store.save_state("original", state)
    event = Event(
        id="evt-1",
        type="approval.granted",
        timestamp=TIMESTAMP,
        actor="operator",
        reviewer="Nika",
        payload={"asset_id": "BG01", "attempt": 2},
    )
    store.events.append(event)
    state_text = store.paths.state_file("original").read_text(encoding="utf-8")
    assert '"approval"' in state_text
    assert '"review_assignment"' in state_text
    assert '"status": "approved"' in state_text
    store.close()

    reopened = ProjectStore.open(root, writable=False)
    try:
        loaded_config = reopened.load_config()
        assert loaded_config == config
        assert loaded_config.groups == (group,)
        assert loaded_config.reference_count_policy["max_references"] == 3
        assert loaded_config.validation_capabilities["exit_wound_sprite"]["enabled"] is True
        assert loaded_config.export_adapters["exitwound"]["type"] == "exitwound"

        loaded_state = reopened.load_state("original")
        assert loaded_state == state
        assert loaded_state.assets["BG01"].status is AssetStatus.APPROVED
        assert loaded_state.assets["BG01"].approved_export_path == (
            "sets/original/exports/BG01.png"
        )
        assert loaded_state.assets["BG01"].approved_export_sha256 == "c" * 64
        assert loaded_state.assets["BG01"].approved_attempt_number == 2
        assert loaded_state.assets["CH-NI"].review_assignment.reviewer == "Nika"
        assert loaded_state.assets["CH-NI"].specification_changed is True

        assert reopened.events.read() == (event,)
        assert reopened.load_set_metadata("original").set_id == "original"
        assert not reopened.writable

        with pytest.raises(ConflictError):
            reopened.save_state("original", state)
        with pytest.raises(ConflictError):
            reopened.save_config(config)
        with pytest.raises(ConflictError):
            reopened.save_set_metadata(reopened.load_set_metadata("original"))
        with pytest.raises(ConflictError):
            reopened.events.append(Event(id="evt-2", type="review.requested"))
    finally:
        reopened.close()

    reopened_writable = ProjectStore.open(root, writable=True)
    try:
        reopened_writable.save_state(
            "original",
            sample_state_with_review(),
        )
        assert reopened_writable.load_state("original").assets["BG01"].approval.attempt_number == 3
    finally:
        reopened_writable.close()


def sample_state_with_review() -> SetState:
    state = sample_state()
    changed = state.assets["BG01"].approval
    assert changed is not None
    return SetState(
        set_id="original",
        assets={
            **dict(state.assets),
            "BG01": replace(
                state.assets["BG01"],
                approval=replace(changed, attempt_number=3),
            ),
        },
    )


def test_second_writer_is_refused_while_read_only_open_succeeds(tmp_path):
    root = tmp_path / "Lock.assetgen"
    first = ProjectStore.create(root, "Lock")
    try:
        with pytest.raises(ConflictError):
            ProjectStore.open(root, writable=True)

        reader = ProjectStore.open(root, writable=False)
        reader_two = ProjectStore.open(root, writable=False)
        try:
            assert reader.load_config().name == "Lock"
            assert reader.load_state("original").set_id == "original"
            assert reader.events.read() == ()
            assert not reader.writable
        finally:
            reader.close()
            reader_two.close()
    finally:
        first.close()

    reopened = ProjectStore.open(root, writable=True)
    reopened.close()


def test_close_is_idempotent_and_releases_lock(tmp_path):
    root = tmp_path / "Close.assetgen"
    store = ProjectStore.create(root, "Close")
    store.close()
    store.close()
    writer = ProjectStore.open(root, writable=True)
    try:
        assert writer.load_config().name == "Close"
    finally:
        writer.close()


def test_events_append_after_store_close_is_refused(tmp_path):
    root = tmp_path / "ClosedEvents.assetgen"
    store = ProjectStore.create(root, "ClosedEvents")
    first = Event(id="evt-1", type="project.created", timestamp=TIMESTAMP)
    store.events.append(first)
    events_path = store.paths.events
    before = events_path.read_bytes()
    retained_log = store.events
    store.close()

    closed_event = Event(id="evt-2", type="review.requested", timestamp=TIMESTAMP)
    with pytest.raises(ConflictError):
        store.events.append(closed_event)
    with pytest.raises(ConflictError):
        retained_log.append(closed_event)
    with pytest.raises(ConflictError):
        retained_log.recover()
    assert events_path.read_bytes() == before

    writer = ProjectStore.open(root, writable=True)
    try:
        with pytest.raises(ConflictError):
            retained_log.append(closed_event)
        assert events_path.read_bytes() == before
        writer.events.append(closed_event)
        assert writer.events.read() == (first, closed_event)
    finally:
        writer.close()


def test_symlink_escape_is_refused(tmp_path):
    root = tmp_path / "Demo.assetgen"
    store = ProjectStore.create(root, "Demo")
    try:
        link = store.root / "escape"
        link.symlink_to(tmp_path, target_is_directory=True)
        with pytest.raises(IntegrityError):
            safe_join(store.root, Path("escape/outside.txt"))
        assert not (tmp_path / "outside.txt").exists()
    finally:
        store.close()


def test_symlinked_state_file_cannot_escape_store(tmp_path):
    root = tmp_path / "SymlinkState.assetgen"
    store = ProjectStore.create(root, "SymlinkState")
    try:
        outside = tmp_path / "outside-state.json"
        outside.write_text("sentinel", encoding="utf-8")
        state_path = store.paths.state_file("original")
        state_path.unlink()
        state_path.symlink_to(outside)

        with pytest.raises(IntegrityError):
            store.load_state("original")
        with pytest.raises(IntegrityError):
            store.save_state("original", sample_state())
        assert outside.read_text(encoding="utf-8") == "sentinel"
    finally:
        store.close()


def test_write_failure_rolls_back(tmp_path, monkeypatch):
    root = tmp_path / "Rollback.assetgen"
    store = ProjectStore.create(root, "Rollback")
    try:
        initial = sample_state()
        store.save_state("original", initial)
        assert store.load_state("original") == initial

        updated = sample_state_with_review()
        assert updated != initial

        def fail_replace(source, destination):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(atomic.os, "replace", fail_replace)
        with pytest.raises(IntegrityError):
            store.save_state("original", updated)

        assert store.load_state("original") == initial
        state_dir = store.paths.state_file("original").parent
        files = sorted(p.name for p in state_dir.iterdir() if p.is_file())
        assert files == ["set.json", "state.json"]
        monkeypatch.undo()
        store.save_state("original", updated)
        assert store.load_state("original") == updated
    finally:
        store.close()


def test_write_failure_during_temp_write_rolls_back(tmp_path, monkeypatch):
    root = tmp_path / "WriteRollback.assetgen"
    store = ProjectStore.create(root, "WriteRollback")
    try:
        initial = sample_state()
        store.save_state("original", initial)

        def fail_write(fd, data):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(atomic.os, "write", fail_write)
        with pytest.raises(IntegrityError):
            store.save_state("original", sample_state_with_review())

        assert store.load_state("original") == initial
        state_dir = store.paths.state_file("original").parent
        files = sorted(p.name for p in state_dir.iterdir() if p.is_file())
        assert files == ["set.json", "state.json"]
    finally:
        store.close()


def test_events_append_failure_leaves_prior_events_intact(tmp_path, monkeypatch):
    root = tmp_path / "EventRollback.assetgen"
    store = ProjectStore.create(root, "EventRollback")
    try:
        first = Event(id="evt-1", type="project.created", timestamp=TIMESTAMP)
        store.events.append(first)
        before = store.paths.events.read_bytes()

        def fail_write(fd, data):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("assetgen.project.events.os.write", fail_write)
        with pytest.raises(IntegrityError):
            store.events.append(Event(id="evt-2", type="review.requested", timestamp=TIMESTAMP))

        assert store.paths.events.read_bytes() == before
        assert store.events.read() == (first,)
    finally:
        store.close()


def test_open_recovers_truncated_trailing_event_and_reports(tmp_path):
    root = tmp_path / "Recovery.assetgen"
    store = ProjectStore.create(root, "Recovery")
    first = Event(id="evt-1", type="project.created", timestamp=TIMESTAMP)
    store.events.append(first)
    partial = b'{"format_version": 1, "id": "evt-2"'
    events_path = store.paths.events
    with events_path.open("ab") as handle:
        handle.write(partial)
    store.close()

    with pytest.raises(IntegrityError):
        ProjectStore.open(root, writable=False)
    assert events_path.read_bytes().endswith(partial)

    recovered = ProjectStore.open(root, writable=True)
    try:
        assert recovered.recovery.has_findings
        assert len(recovered.recovery.quarantined) == 1
        quarantined = recovered.recovery.quarantined[0]
        assert quarantined.data == partial
        assert quarantined.quarantine_path.read_bytes() == partial
        assert any(
            str(quarantined.quarantine_path) in message
            for message in recovered.recovery.messages
        )
        assert recovered.events.read() == (first,)

        second = Event(id="evt-2", type="review.requested", timestamp=TIMESTAMP)
        recovered.events.append(second)
        assert recovered.events.read() == (first, second)
    finally:
        recovered.close()


def test_open_rejects_corrupt_project_json(tmp_path):
    root = tmp_path / "CorruptProject.assetgen"
    store = ProjectStore.create(root, "CorruptProject")
    store.close()
    project_path = root / "project.json"
    project_path.write_text(
        '{"format_version": 1, "format_version": 1}\n', encoding="utf-8"
    )

    with pytest.raises(IntegrityError):
        ProjectStore.open(root, writable=False)


def test_load_state_rejects_duplicate_json_keys_and_invalid_shape(tmp_path):
    root = tmp_path / "CorruptState.assetgen"
    store = ProjectStore.create(root, "CorruptState")
    try:
        state_path = store.paths.state_file("original")
        state_path.write_text(
            '{"format_version": 1, "format_version": 1, "set_id": "original", "assets": {}}\n',
            encoding="utf-8",
        )
        with pytest.raises(IntegrityError):
            store.load_state("original")

        state_path.write_text(
            '{"format_version": 1, "set_id": "other", "assets": {}}\n',
            encoding="utf-8",
        )
        with pytest.raises(IntegrityError):
            store.load_state("original")

        state_path.write_text(
            '{"format_version": 1, "set_id": "original", "assets": {}, "extra": true}\n',
            encoding="utf-8",
        )
        with pytest.raises(IntegrityError):
            store.load_state("original")
    finally:
        store.close()


def test_missing_set_is_reported_as_integrity_error(tmp_path):
    root = tmp_path / "MissingSet.assetgen"
    store = ProjectStore.create(root, "MissingSet")
    try:
        with pytest.raises(IntegrityError):
            store.load_state("missing")
        with pytest.raises(IntegrityError):
            store.load_set_metadata("missing")
    finally:
        store.close()


def test_project_paths_are_project_owned_and_resolved(tmp_path):
    root = tmp_path / "Paths.assetgen"
    store = ProjectStore.create(root, "Paths")
    try:
        paths = store.paths
        assert isinstance(paths, ProjectPaths)
        assert paths.root == root.resolve()
        candidates = [
            paths.project,
            paths.inventory,
            paths.events,
            paths.sets,
            paths.history,
            paths.inventory_history,
            paths.cache,
            paths.thumbnails,
            paths.lock,
            paths.set_dir("original"),
            paths.set_metadata("original"),
            paths.state_file("original"),
            paths.integration_file("original"),
            paths.prompts_dir("original"),
            paths.prompt_file("original", "BG01"),
            paths.attempts_dir("original"),
            paths.asset_attempts_dir("original", "BG01"),
            paths.attempt_dir("original", "BG01", 1),
            paths.exports_dir("original"),
            paths.export_file("original", "BG01"),
            paths.export_file("original", "BG01", suffix=".webp"),
        ]
        for candidate in candidates:
            assert candidate.is_absolute()
            assert candidate == candidate.resolve()
            assert candidate.resolve().is_relative_to(paths.root)
        assert paths.export_file("original", "BG01") == paths.root / "sets/original/exports/BG01.png"
        assert paths.prompt_file("original", "BG01") == paths.root / "sets/original/prompts/BG01.txt"
        assert paths.attempt_dir("original", "BG01", 3) == (
            paths.root / "sets/original/attempts/BG01/003"
        )

        with pytest.raises(ValidationFailed):
            paths.set_dir("../escape")
        with pytest.raises(ValidationFailed):
            paths.prompt_file("original", "../escape")
        with pytest.raises(ValidationFailed):
            paths.attempt_dir("original", "BG01", 0)
        with pytest.raises(ValidationFailed):
            paths.export_file("original", "BG01", suffix="png")
    finally:
        store.close()


def test_set_metadata_round_trip_and_validation(tmp_path):
    root = tmp_path / "Meta.assetgen"
    store = ProjectStore.create(root, "Meta")
    try:
        metadata = SetMetadata(
            set_id="original",
            name="Original Set",
            created_at=TIMESTAMP,
        )
        store.save_set_metadata(metadata)
        assert store.load_set_metadata("original") == metadata

        with pytest.raises(ValidationFailed):
            SetMetadata(set_id="../escape", name="Bad", created_at=TIMESTAMP)
        with pytest.raises(ValidationFailed):
            SetMetadata(set_id="original", name="", created_at=TIMESTAMP)
        with pytest.raises(ValidationFailed):
            SetMetadata(set_id="original", name="Bad", created_at="not-a-time")
    finally:
        store.close()


def test_state_domain_validation_rejects_inconsistent_status_and_bad_fields():
    approval = AssetApproval(
        attempt_number=1,
        master_sha256="a" * 64,
        export_path="sets/original/exports/BG01.png",
        export_sha256="b" * 64,
        model="test/model",
        specification_revision="c" * 64,
        actor="operator",
        timestamp=TIMESTAMP,
    )
    with pytest.raises(ValidationFailed):
        AssetState(status=AssetStatus.APPROVED, approval=None)
    with pytest.raises(ValidationFailed):
        AssetState(status=AssetStatus.PENDING, approval=approval)
    with pytest.raises(ValidationFailed):
        AssetState(status="bogus")  # type: ignore[arg-type]
    with pytest.raises(ValidationFailed):
        AssetApproval(
            attempt_number=0,
            master_sha256="a" * 64,
            export_path="sets/original/exports/BG01.png",
            export_sha256="b" * 64,
            model="test/model",
            specification_revision="c" * 64,
            actor="operator",
            timestamp=TIMESTAMP,
        )
    with pytest.raises(ValidationFailed):
        AssetApproval(
            attempt_number=1,
            master_sha256="not-a-hash",
            export_path="sets/original/exports/BG01.png",
            export_sha256="b" * 64,
            model="test/model",
            specification_revision="c" * 64,
            actor="operator",
            timestamp=TIMESTAMP,
        )
    with pytest.raises(ValidationFailed):
        AssetApproval(
            attempt_number=1,
            master_sha256="a" * 64,
            export_path="../escape.png",
            export_sha256="b" * 64,
            model="test/model",
            specification_revision="c" * 64,
            actor="operator",
            timestamp=TIMESTAMP,
        )
    with pytest.raises(ValidationFailed):
        AssetState(
            status=AssetStatus.APPROVED,
            approval=approval,
            review_assignment=ReviewAssignment(
                reviewer="Nika",
                assigned_by="operator",
                assigned_at="bad",
            ),
        )


def test_config_domain_validation_and_defaults():
    config = ProjectConfig(project_uuid="00000000-0000-4000-8000-000000000001", name="Demo")
    assert config.active_set == "original"
    assert config.format_version == 1
    with pytest.raises(ValidationFailed):
        ProjectConfig(project_uuid="not-a-uuid", name="Demo")
    with pytest.raises(ValidationFailed):
        ProjectConfig(
            project_uuid="00000000-0000-4000-8000-000000000001",
            name="Demo",
            active_set="../escape",
        )
    with pytest.raises(ValidationFailed):
        ProjectConfig(
            project_uuid="00000000-0000-4000-8000-000000000001",
            name="",
        )
    with pytest.raises(ValidationFailed):
        ProjectConfig(
            project_uuid="00000000-0000-4000-8000-000000000001",
            name="Demo",
            format_version=2,
        )
    with pytest.raises(ValidationFailed):
        ProjectConfig(
            project_uuid="00000000-0000-4000-8000-000000000001",
            name="Demo",
            groups=(
                GroupDefinition(id="g", display_name="G"),
                GroupDefinition(id="g", display_name="Again"),
            ),
        )
    with pytest.raises(ValidationFailed):
        ProjectConfig(
            project_uuid="00000000-0000-4000-8000-000000000001",
            name="Demo",
            reference_count_policy={"bad": float("inf")},
        )


def test_inventory_and_config_hashes_track_file_content(tmp_path):
    root = tmp_path / "Hashes.assetgen"
    store = ProjectStore.create(root, "Hashes")
    try:
        inventory_hash = store.inventory_hash()
        config_hash = store.config_hash()
        assert len(inventory_hash) == 64
        assert len(config_hash) == 64

        store.paths.inventory.write_text(
            "# AssetGen Inventory 1\n\n", encoding="utf-8"
        )
        assert store.inventory_hash() != inventory_hash

        config = replace(store.load_config(), name="Renamed")
        store.save_config(config)
        assert store.config_hash() != config_hash
    finally:
        store.close()


def test_strict_json_codec_rejects_duplicates_and_nonfinite_numbers():
    with pytest.raises(IntegrityError):
        loads_json('{"a": 1, "a": 2}')
    with pytest.raises(IntegrityError):
        loads_json('{"nested": {"x": 1, "x": 2}}')
    with pytest.raises(IntegrityError):
        loads_json('{"a": NaN}')
    with pytest.raises(IntegrityError):
        loads_json('{"a": Infinity}')
    with pytest.raises(IntegrityError):
        loads_json('{"a": -Infinity}')
    with pytest.raises(IntegrityError):
        loads_json('{"a": 1e999}')
    with pytest.raises(IntegrityError):
        loads_json("not json")

    with pytest.raises(IntegrityError):
        dumps_json({"a": float("nan")})
    with pytest.raises(IntegrityError):
        dumps_json({"a": float("inf")})
    with pytest.raises(IntegrityError):
        dumps_json({1: "non-string key"})
    with pytest.raises(IntegrityError):
        dumps_jsonl_line({"a": float("-inf")})

    assert loads_json('{"b": 2, "a": 1}') == {"b": 2, "a": 1}


def test_strict_json_codec_serializes_canonically_with_utf8_and_newlines():
    assert dumps_json({"b": "é", "a": (1, 2)}) == (
        "{\n"
        '  "a": [\n'
        "    1,\n"
        "    2\n"
        "  ],\n"
        '  "b": "é"\n'
        "}\n"
    )
    assert dumps_jsonl_line({"b": 2, "a": 1}) == '{"a":1,"b":2}'
    assert "\n" not in dumps_jsonl_line({"a": "line\nbreak"})
    assert "\\n" in dumps_jsonl_line({"a": "line\nbreak"})


def test_project_json_contents_are_strict_and_portable(tmp_path):
    root = tmp_path / "Portable.assetgen"
    store = ProjectStore.create(root, "Portable")
    try:
        raw = store.paths.project.read_text(encoding="utf-8")
        data = json.loads(raw)
        assert data["format_version"] == 1
        assert data["name"] == "Portable"
        assert data["active_set"] == "original"
        assert data["groups"] == []
        assert "project_uuid" in data
        assert "/" not in data["project_uuid"]
        assert raw.endswith("\n")
    finally:
        store.close()
