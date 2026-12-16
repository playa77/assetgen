"""Tests for the committed-event review history table model."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt

from assetgen.approval import ApprovalService
from assetgen.domain.errors import ApprovalError
from assetgen.domain.project import Event
from assetgen.ui.review.history import (
    COLUMN_ACTOR,
    COLUMN_ASSET,
    COLUMN_ATTEMPT,
    COLUMN_EVENT,
    COLUMN_EXPORT_SHA256,
    COLUMN_MASTER_SHA256,
    COLUMN_NOTE,
    COLUMN_PRIOR_APPROVAL,
    COLUMN_REVIEWER,
    COLUMN_TIMESTAMP,
    COLUMNS,
    MISSING_VALUE,
    NO_PRIOR_APPROVAL,
    ReviewHistoryModel,
    ReviewHistoryRow,
)


def _event_query() -> Event:
    return Event(
        id="evt-other-set",
        type="approval.granted",
        timestamp="2026-01-01T00:00:00Z",
        actor="Other",
        reviewer="Other Reviewer",
        payload={
            "set_id": "other",
            "asset_id": "BG01",
            "attempt_number": 9,
            "master_sha256": "a" * 64,
            "export_sha256": "b" * 64,
            "review_note": "must not appear",
        },
    )


def test_history_model_columns_and_empty_history(store_without_events):
    model = ReviewHistoryModel()
    assert model.columnCount() == len(COLUMNS)
    assert tuple(
        model.headerData(column, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole)
        for column in range(model.columnCount())
    ) == COLUMNS
    assert COLUMNS == (
        "Timestamp",
        "Event / review type",
        "Asset",
        "Selected attempt",
        "Reviewer",
        "Prior approval",
        "Review note",
        "Master SHA-256",
        "Export SHA-256",
        "Actor",
    )
    assert COLUMN_TIMESTAMP == 0
    assert COLUMN_EVENT == 1
    assert COLUMN_ASSET == 2
    assert COLUMN_ATTEMPT == 3
    assert COLUMN_REVIEWER == 4
    assert COLUMN_PRIOR_APPROVAL == 5
    assert COLUMN_NOTE == 6
    assert COLUMN_MASTER_SHA256 == 7
    assert COLUMN_EXPORT_SHA256 == 8
    assert COLUMN_ACTOR == 9
    assert model.rowCount() == 0
    model.refresh()
    assert model.rowCount() == 0


def test_history_rows_contain_reviewer_attempt_prior_approval_hashes_timestamp_and_note(
    make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("BG01", title="Backdrop"),))
    first_image = add_attempt(
        store, "BG01", number=1, images=(_image((30, 60, 90, 255)),)
    )
    second_image = add_attempt(
        store, "BG01", number=2, images=(_image((200, 210, 220, 255)),)
    )
    service = ApprovalService(store)
    first = service.approve("original", "BG01", 2, actor="Operator")
    assignment = service.request_review("original", "BG01", "Alice", actor="Lead")
    reviewed = service.approve(
        "original",
        "BG01",
        1,
        actor="Operator",
        reviewer="alice",
        review_note="Use the earlier framing.",
    )
    assert reviewed.reviewer == "Alice"
    assert reviewed.attempt_number == 1
    assert reviewed.master_sha256 == first_image.primary_image.sha256
    assert first.master_sha256 == second_image.primary_image.sha256
    # The committed event log contains non-review events too; they are not
    # part of the attributable review history.
    store.events.append(_event_query())

    model = ReviewHistoryModel()
    model.load(store, "original")
    rows = model.rows()
    assert len(rows) == 3
    assert model.rowCount() == 3
    assert all(isinstance(row, ReviewHistoryRow) for row in rows)
    assert [row.event_type for row in rows] == [
        "approval.granted",
        "review.requested",
        "approval.granted",
    ]

    first_row = rows[0]
    assert first_row.timestamp == first.timestamp
    assert first_row.asset_id == "BG01"
    assert first_row.asset_title == "Backdrop"
    assert first_row.selected_attempt == 2
    assert first_row.reviewer is None
    assert first_row.prior_attempt_number is None
    assert first_row.review_note is None
    assert first_row.master_sha256 == first.master_sha256
    assert first_row.export_sha256 == first.export_sha256
    assert first_row.export_sha256 == second_image.primary_image.sha256
    assert first_row.actor == "Operator"
    assert _cell(model, 0, COLUMN_ASSET) == "BG01 — Backdrop"
    assert _cell(model, 0, COLUMN_ATTEMPT) == "2"
    assert _cell(model, 0, COLUMN_REVIEWER) == MISSING_VALUE
    assert _cell(model, 0, COLUMN_PRIOR_APPROVAL) == NO_PRIOR_APPROVAL
    assert _cell(model, 0, COLUMN_NOTE) == MISSING_VALUE
    assert _cell(model, 0, COLUMN_MASTER_SHA256) == first.master_sha256
    assert _cell(model, 0, COLUMN_EXPORT_SHA256) == first.export_sha256
    assert _cell(model, 0, COLUMN_TIMESTAMP) == first.timestamp
    assert _cell(model, 0, COLUMN_EVENT) == "approval.granted"
    assert _cell(model, 0, COLUMN_ACTOR) == "Operator"

    request_row = rows[1]
    assert request_row.timestamp == assignment.assigned_at
    assert request_row.event_type == "review.requested"
    assert request_row.selected_attempt is None
    assert request_row.reviewer == "Alice"
    assert request_row.prior_attempt_number == 2
    assert request_row.prior_master_sha256 == first.master_sha256
    assert request_row.prior_export_sha256 == first.export_sha256
    assert request_row.prior_export_path == first.export_path
    assert request_row.master_sha256 is None
    assert request_row.export_sha256 is None
    assert request_row.review_note is None
    assert request_row.actor == "Lead"
    assert _cell(model, 1, COLUMN_REVIEWER) == "Alice"
    assert "Attempt 2" in _cell(model, 1, COLUMN_PRIOR_APPROVAL)
    assert first.master_sha256 in _cell(model, 1, COLUMN_PRIOR_APPROVAL)
    assert first.export_sha256 in _cell(model, 1, COLUMN_PRIOR_APPROVAL)
    assert _cell(model, 1, COLUMN_ATTEMPT) == MISSING_VALUE
    assert _cell(model, 1, COLUMN_MASTER_SHA256) == MISSING_VALUE
    assert _cell(model, 1, COLUMN_EXPORT_SHA256) == MISSING_VALUE
    assert _cell(model, 1, COLUMN_NOTE) == MISSING_VALUE
    assert _cell(model, 1, COLUMN_EVENT) == "review.requested"

    review_row = rows[2]
    assert review_row.timestamp == reviewed.timestamp
    assert review_row.event_type == "approval.granted"
    assert review_row.asset_id == "BG01"
    assert review_row.asset_title == "Backdrop"
    assert review_row.selected_attempt == 1
    assert review_row.reviewer == "Alice"
    assert review_row.prior_attempt_number == 2
    assert review_row.prior_master_sha256 == first.master_sha256
    assert review_row.prior_export_sha256 == first.export_sha256
    assert review_row.prior_export_path == first.export_path
    assert review_row.review_note == "Use the earlier framing."
    assert review_row.master_sha256 == reviewed.master_sha256
    assert review_row.export_sha256 == reviewed.export_sha256
    assert review_row.actor == "Operator"
    assert _cell(model, 2, COLUMN_REVIEWER) == "Alice"
    assert _cell(model, 2, COLUMN_ATTEMPT) == "1"
    assert "Attempt 2" in _cell(model, 2, COLUMN_PRIOR_APPROVAL)
    assert first.master_sha256 in _cell(model, 2, COLUMN_PRIOR_APPROVAL)
    assert first.export_sha256 in _cell(model, 2, COLUMN_PRIOR_APPROVAL)
    assert _cell(model, 2, COLUMN_NOTE) == "Use the earlier framing."
    assert _cell(model, 2, COLUMN_MASTER_SHA256) == reviewed.master_sha256
    assert _cell(model, 2, COLUMN_EXPORT_SHA256) == reviewed.export_sha256
    assert _cell(model, 2, COLUMN_TIMESTAMP) == reviewed.timestamp
    assert _cell(model, 2, COLUMN_EVENT) == "approval.granted"

    # No optimistic row and no other-set event leaked into the table.
    assert all("other" not in str(row.event_id).lower() for row in rows)
    assert all(row.event_id != "evt-other-set" for row in rows)
    # Display values are rendered for every column and missing values are
    # explicit rather than blank.
    for row in range(model.rowCount()):
        for column in range(model.columnCount()):
            assert _cell(model, row, column) not in ("", None)


def test_history_model_refreshes_from_committed_store_after_operations(
    make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("BG01", title="Backdrop"),))
    attempt = add_attempt(
        store, "BG01", number=1, images=(_image((10, 20, 30, 255)),)
    )
    service = ApprovalService(store)
    model = ReviewHistoryModel()
    model.load(store, "original")
    # Only attempt.recorded has been committed; it is not review history.
    assert model.rowCount() == 0

    assignment = service.request_review("original", "BG01", "Alice", actor="Lead")
    model.refresh()
    assert model.rowCount() == 1
    request_row = model.row_at(0)
    assert request_row.event_type == "review.requested"
    assert request_row.reviewer == "Alice"
    assert request_row.timestamp == assignment.assigned_at
    assert request_row.prior_attempt_number is None
    assert _cell(model, 0, COLUMN_PRIOR_APPROVAL) == NO_PRIOR_APPROVAL

    # A refused approval commits nothing, so refreshing adds/changes nothing.
    with pytest.raises(ApprovalError):
        service.approve(
            "original", "BG01", 1, actor="Operator", reviewer="Bob", review_note="no"
        )
    model.refresh()
    assert model.rowCount() == 1
    assert model.row_at(0).event_type == "review.requested"

    reviewed = service.approve(
        "original",
        "BG01",
        1,
        actor="Operator",
        reviewer="alice",
    )
    model.refresh()
    assert model.rowCount() == 2
    approval_row = model.row_at(1)
    assert approval_row.event_type == "approval.granted"
    assert approval_row.reviewer == "Alice"
    assert approval_row.selected_attempt == attempt.attempt_number
    assert approval_row.review_note is None
    assert _cell(model, 1, COLUMN_NOTE) == MISSING_VALUE
    assert approval_row.master_sha256 == reviewed.master_sha256
    assert approval_row.export_sha256 == reviewed.export_sha256
    assert approval_row.timestamp == reviewed.timestamp
    assert approval_row.actor == "Operator"
    # The prior approval was absent, not silently copied from the request row.
    assert approval_row.prior_attempt_number is None
    assert _cell(model, 1, COLUMN_PRIOR_APPROVAL) == NO_PRIOR_APPROVAL

    # A later committed operation is the only source of rows.
    committed_events = [
        event
        for event in store.events.read()
        if event.type in {"approval.granted", "review.requested", "approval.revoked"}
        and event.payload.get("set_id") == "original"
    ]
    assert model.rowCount() == len(committed_events)
    assert [row.event_id for row in model.rows()] == [
        event.id for event in committed_events
    ]


def _image(color):
    from io import BytesIO

    from PIL import Image

    from assetgen.generation import ProviderImage

    buffer = BytesIO()
    Image.new("RGBA", (8, 8), color).save(buffer, format="PNG")
    return ProviderImage(buffer.getvalue(), "image/png")


def _cell(model, row: int, column: int) -> str:
    index = model.index(row, column)
    return str(model.data(index, Qt.ItemDataRole.DisplayRole))


@pytest.fixture
def store_without_events(make_store, asset_factory):
    return make_store((asset_factory("BG01", title="Backdrop"),))
