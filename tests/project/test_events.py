"""Tests for append-only JSON Lines event history and recovery."""

from __future__ import annotations

import json

import pytest

from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.project import Event
from assetgen.formats.jsonio import dumps_jsonl_line
from assetgen.project.events import EventLog


def make_event(
    event_id: str = "evt-1",
    event_type: str = "project.created",
    payload: dict | None = None,
    *,
    actor: str | None = "operator",
    reviewer: str | None = None,
) -> Event:
    return Event(
        id=event_id,
        type=event_type,
        timestamp="2026-12-15T12:00:00.000000Z",
        actor=actor,
        reviewer=reviewer,
        payload=payload or {"n": 1},
    )


def test_event_round_trips_through_json_line():
    event = make_event(
        payload={
            "asset_id": "BG01",
            "attempt": 2,
            "nested": {"list": [1, "two", None, True]},
        }
    )
    assert event.format_version == 1
    encoded = dumps_jsonl_line(event.to_dict())
    assert "\n" not in encoded
    restored = Event.from_dict(json.loads(encoded))
    assert restored == event
    assert restored.payload["nested"]["list"] == (1, "two", None, True)


def test_event_validates_required_fields_and_payload():
    with pytest.raises(ValidationFailed):
        Event(id="", type="project.created")
    with pytest.raises(ValidationFailed):
        Event(id="evt-1", type="")
    with pytest.raises(ValidationFailed):
        Event(id="evt-1", type="bad type")
    with pytest.raises(ValidationFailed):
        Event(id="evt-1", type="project.created", timestamp="not-a-time")
    with pytest.raises(ValidationFailed):
        Event(
            id="evt-1",
            type="project.created",
            timestamp="2026-12-15T12:00:00+02:00",
        )
    with pytest.raises(ValidationFailed):
        Event(id="evt-1", type="project.created", payload={"bad": float("nan")})
    with pytest.raises(ValidationFailed):
        Event(id="evt-1", type="project.created", payload={"bad": object()})
    with pytest.raises(ValidationFailed):
        Event(id="evt-1", type="project.created", payload={1: "key"})  # type: ignore[dict-item]


def test_append_and_read_round_trip_is_append_only(tmp_path):
    log = EventLog(tmp_path / "events.jsonl")
    first = make_event(
        "evt-1",
        payload={"asset": "BG01", "nested": {"list": [1, "x"]}},
    )
    second = make_event(
        "evt-2",
        event_type="inventory.updated",
        actor="system",
        reviewer="Nika",
        payload={"hash": "a" * 64},
    )

    assert log.append(first) is first
    after_first = log.path.read_bytes()
    assert after_first.endswith(b"\n")
    log.append(second)
    raw = log.path.read_bytes()
    assert raw.startswith(after_first)
    assert raw.endswith(b"\n")
    assert len(raw.splitlines()) == 2
    assert log.read() == (first, second)
    assert log.read()[0] == first


def test_append_creates_missing_event_file(tmp_path):
    path = tmp_path / "events.jsonl"
    log = EventLog(path)
    event = make_event()
    log.append(event)
    assert path.is_file()
    assert log.read() == (event,)


def test_duplicate_event_id_is_rejected_on_append(tmp_path):
    log = EventLog(tmp_path / "events.jsonl")
    log.append(make_event("dup", "project.created"))
    before = log.path.read_bytes()

    with pytest.raises(IntegrityError):
        log.append(make_event("dup", "inventory.updated"))
    assert log.read() == (make_event("dup", "project.created"),)
    assert log.path.read_bytes() == before


def test_duplicate_event_id_in_file_is_rejected_on_read(tmp_path):
    path = tmp_path / "events.jsonl"
    line = dumps_jsonl_line(make_event("dup").to_dict())
    path.write_text(f"{line}\n{line}\n", encoding="utf-8")

    with pytest.raises(IntegrityError):
        EventLog(path).read()


def test_malformed_event_line_is_rejected_on_read(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"format_version": 1, "id": "evt-1"\n', encoding="utf-8")
    with pytest.raises(IntegrityError):
        EventLog(path).read()

    path.write_text("not json\n", encoding="utf-8")
    with pytest.raises(IntegrityError):
        EventLog(path).read()

    path.write_text('{"a": 1, "a": 2}\n', encoding="utf-8")
    with pytest.raises(IntegrityError):
        EventLog(path).read()

    path.write_text("\n", encoding="utf-8")
    with pytest.raises(IntegrityError):
        EventLog(path).read()


def test_append_refuses_truncated_log_until_recovered(tmp_path):
    path = tmp_path / "events.jsonl"
    log = EventLog(path)
    first = make_event("evt-1")
    log.append(first)
    partial = b'{"format_version": 1, "id": "evt-2"'
    with path.open("ab") as handle:
        handle.write(partial)
    before = path.read_bytes()

    with pytest.raises(IntegrityError):
        log.append(make_event("evt-2"))
    assert path.read_bytes() == before


def test_truncated_trailing_event_is_quarantined_and_reported(tmp_path):
    path = tmp_path / "events.jsonl"
    log = EventLog(path)
    first = make_event("evt-1")
    log.append(first)
    partial = b'{"format_version": 1, "id": "evt-2", "type": "review'
    with path.open("ab") as handle:
        handle.write(partial)

    report = log.recover()
    assert report.has_findings
    assert len(report.quarantined) == 1
    quarantined = report.quarantined[0]
    assert quarantined.original_path == path
    assert quarantined.data == partial
    assert quarantined.reason
    assert quarantined.quarantine_path.is_file()
    assert quarantined.quarantine_path.read_bytes() == partial
    assert quarantined.quarantine_path.parent == tmp_path / "quarantine"
    assert any(str(quarantined.quarantine_path) in message for message in report.messages)

    # Recovery preserves the complete prefix and does not discard the partial bytes.
    assert log.read() == (first,)
    assert path.read_bytes().endswith(b"\n")

    second = make_event("evt-2", "review.requested")
    log.append(second)
    assert log.read() == (first, second)


def test_newline_terminated_invalid_final_line_is_quarantined_and_reported(tmp_path):
    path = tmp_path / "events.jsonl"
    log = EventLog(path)
    first = make_event("evt-1")
    log.append(first)
    broken = b'{"format_version": 1, "id": "evt-2"\n'
    with path.open("ab") as handle:
        handle.write(broken)

    report = log.recover()
    assert len(report.quarantined) == 1
    assert report.quarantined[0].data == broken
    assert report.quarantined[0].quarantine_path.read_bytes() == broken
    assert log.read() == (first,)


def test_middle_corruption_is_not_quarantined(tmp_path):
    path = tmp_path / "events.jsonl"
    line1 = dumps_jsonl_line(make_event("evt-1").to_dict()).encode("utf-8") + b"\n"
    broken = b'{"broken": \n'
    line2 = dumps_jsonl_line(make_event("evt-2").to_dict()).encode("utf-8") + b"\n"
    path.write_bytes(line1 + broken + line2)
    before = path.read_bytes()

    with pytest.raises(IntegrityError):
        EventLog(path).recover()
    assert path.read_bytes() == before


def test_recovery_without_findings_is_noop(tmp_path):
    path = tmp_path / "events.jsonl"
    log = EventLog(path)
    log.append(make_event("evt-1"))
    before = path.read_bytes()
    report = log.recover()
    assert not report.has_findings
    assert report.quarantined == ()
    assert report.messages == ()
    assert path.read_bytes() == before


def test_quarantine_filename_collisions_do_not_overwrite(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    log = EventLog(path)
    log.append(make_event("evt-1"))
    first_partial = b'{"partial": 1'
    with path.open("ab") as handle:
        handle.write(first_partial)
    fixed_time = "2026-12-15T12:00:00.000000Z"
    monkeypatch.setattr("assetgen.project.events.utc_now", lambda: fixed_time)
    report1 = log.recover()
    path.write_bytes(path.read_bytes() + b'{"partial": 2')
    report2 = log.recover()

    first_path = report1.quarantined[0].quarantine_path
    second_path = report2.quarantined[0].quarantine_path
    assert first_path != second_path
    assert first_path.read_bytes() == first_partial
    assert second_path.read_bytes() == b'{"partial": 2'


def test_readonly_event_log_refuses_append_and_recovery(tmp_path):
    path = tmp_path / "events.jsonl"
    log = EventLog(path)
    event = make_event("evt-1")
    log.append(event)
    with path.open("ab") as handle:
        handle.write(b'{"partial"')

    read_only = EventLog(path, writable=False)
    with pytest.raises(ConflictError):
        read_only.append(make_event("evt-2"))
    with pytest.raises(ConflictError):
        read_only.recover()
    assert path.read_bytes().endswith(b'{"partial"')
