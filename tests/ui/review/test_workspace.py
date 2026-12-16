"""Tests for the Review workspace, queue model, and review actions."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from io import BytesIO
from pathlib import PurePosixPath

from PIL import Image
from PySide6.QtCore import QAbstractTableModel, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QPushButton,
    QTableView,
)

from assetgen.approval import ApprovalService
from assetgen.domain.approval import Approval
from assetgen.domain.models import ImageFormat
from assetgen.domain.project import AssetStatus
from assetgen.generation import ProviderImage
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import MutationGate
from assetgen.ui.production.generation_dialog import GenerationDialog
from assetgen.ui.production.model_picker import ModelPicker
from assetgen.ui.production.viewer import AttemptViewer
from assetgen.ui.review import (
    FILTER_ALL,
    FILTER_ASSIGNED_REVIEWER,
    FILTER_AWAITING_REVIEW,
    FILTER_COMPLETED_REVIEW,
    FILTER_LABELS,
    FILTER_SPECIFICATION_CHANGED,
    QUEUE_COLUMN_APPROVAL_STATE,
    QUEUE_COLUMN_ASSET_ID,
    QUEUE_COLUMN_ASSIGNED_REVIEWER,
    QUEUE_COLUMN_CURRENT_APPROVAL,
    QUEUE_COLUMN_REVIEW_STATUS,
    QUEUE_COLUMN_SPECIFICATION_CHANGED,
    QUEUE_COLUMN_TITLE,
    QUEUE_COLUMNS,
    ReviewHistoryModel,
    ReviewQueueModel,
    ReviewWorkspace,
)
from assetgen.ui.review.history import MISSING_VALUE


def _image(color: tuple[int, ...]) -> ProviderImage:
    buffer = BytesIO()
    Image.new("RGBA", (8, 8), color).save(buffer, format="PNG")
    return ProviderImage(buffer.getvalue(), "image/png")


def _change_to_webp(asset):
    return replace(
        asset,
        output=replace(
            asset.output,
            format=ImageFormat.WEBP,
            destination=PurePosixPath(f"assets/{asset.id}.webp"),
        ),
    )


def _mark_specification_changed(store, asset_id: str) -> None:
    inventory = InventoryService(store)
    asset = inventory.asset(asset_id)
    inventory.update_asset(
        _change_to_webp(asset),
        expected_hash=store.inventory_hash(),
    )


def _cell(model, row: int, column: int) -> str:
    index = model.index(row, column)
    return str(model.data(index, Qt.ItemDataRole.DisplayRole))


def _set_filter(workspace: ReviewWorkspace, mode: str) -> None:
    index = workspace.filter_combo.findData(mode)
    assert index >= 0
    workspace.filter_combo.setCurrentIndex(index)


def _snapshot_review_state(store: ProjectStore) -> bytes:
    return store.paths.state_file("original").read_bytes()


def _snapshot_events(store: ProjectStore):
    return store.events.read()


def test_queue_filters_retained_approval_and_distinguishable_queues(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store(
        (
            asset_factory("BG01", title="Backdrop", order=10),
            asset_factory("BG02", title="Banner", order=20),
            asset_factory("BG03", title="Unreviewed", order=30),
        )
    )
    add_attempt(store, "BG01", number=1)
    add_attempt(store, "BG01", number=2)
    add_attempt(store, "BG02", number=1)
    add_attempt(store, "BG03", number=1)
    approve_asset(store, "BG01", 1)
    approve_asset(store, "BG02", 1)
    service = ApprovalService(store)
    service.request_review("original", "BG01", "Alice", actor="Lead")
    _mark_specification_changed(store, "BG02")
    prior_approval = service.current_approval("original", "BG01")
    assert prior_approval is not None
    export_before = (store.root / prior_approval.export_path).read_bytes()

    workspace = ReviewWorkspace(store=store)
    workspace.show()
    qapp.processEvents()

    # Exact filter labels copied from the specification.
    assert tuple(
        workspace.filter_combo.itemText(index)
        for index in range(workspace.filter_combo.count())
    ) == tuple(label for label, _mode in FILTER_LABELS)
    assert FILTER_LABELS == (
        ("All", FILTER_ALL),
        ("Assigned reviewer", FILTER_ASSIGNED_REVIEWER),
        ("Awaiting review", FILTER_AWAITING_REVIEW),
        ("Specification changed", FILTER_SPECIFICATION_CHANGED),
        ("Completed review", FILTER_COMPLETED_REVIEW),
    )
    assert isinstance(workspace.queue_model, ReviewQueueModel)
    assert isinstance(workspace.queue_model, QAbstractTableModel)
    assert isinstance(workspace.queue_table, QTableView)
    assert workspace.queue_table.model() is workspace.queue_model
    assert tuple(
        workspace.queue_model.headerData(
            column,
            Qt.Orientation.Horizontal,
            Qt.ItemDataRole.DisplayRole,
        )
        for column in range(workspace.queue_model.columnCount())
    ) == QUEUE_COLUMNS
    assert QUEUE_COLUMNS == (
        "Asset ID",
        "Title",
        "Approval state",
        "Assigned reviewer",
        "Specification changed",
        "Current approval",
        "Review status",
    )
    assert QUEUE_COLUMN_ASSET_ID == 0
    assert QUEUE_COLUMN_TITLE == 1
    assert QUEUE_COLUMN_APPROVAL_STATE == 2
    assert QUEUE_COLUMN_ASSIGNED_REVIEWER == 3
    assert QUEUE_COLUMN_SPECIFICATION_CHANGED == 4
    assert QUEUE_COLUMN_CURRENT_APPROVAL == 5
    assert QUEUE_COLUMN_REVIEW_STATUS == 6

    # All queue rows show the required fields.
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01", "BG02"]
    bg01 = workspace.queue_model.row_for_asset("BG01")
    bg02 = workspace.queue_model.row_for_asset("BG02")
    assert bg01 is not None and bg02 is not None
    assert bg01.title == "Backdrop"
    assert bg01.status is AssetStatus.APPROVED
    assert bg01.approval_state_text == "Approved"
    assert bg01.approval.attempt_number == 1
    assert bg01.approval_attempt_number == 1
    assert bg01.assigned_reviewer == "Alice"
    assert bg01.specification_changed is False
    assert bg01.specification_changed_marker == MISSING_VALUE
    assert bg01.approval_reviewer is None
    assert bg01.approval_retained is True
    assert bg01.review_status_text == "Awaiting review"
    assert bg01.asset_id == "BG01"
    row = workspace.queue_model.row_for_asset("BG01")
    row_index = workspace.queue_model.index_for_asset("BG01").row()
    assert _cell(workspace.queue_model, row_index, QUEUE_COLUMN_ASSET_ID) == "BG01"
    assert _cell(workspace.queue_model, row_index, QUEUE_COLUMN_TITLE) == "Backdrop"
    assert _cell(workspace.queue_model, row_index, QUEUE_COLUMN_APPROVAL_STATE) == "Approved"
    assert _cell(workspace.queue_model, row_index, QUEUE_COLUMN_ASSIGNED_REVIEWER) == "Alice"
    assert _cell(workspace.queue_model, row_index, QUEUE_COLUMN_SPECIFICATION_CHANGED) == MISSING_VALUE
    current = _cell(workspace.queue_model, row_index, QUEUE_COLUMN_CURRENT_APPROVAL)
    assert "Retained current approval" in current
    assert "Attempt 1" in current
    assert "reviewer" in current
    assert _cell(workspace.queue_model, row_index, QUEUE_COLUMN_REVIEW_STATUS) == "Awaiting review"

    assert bg02.title == "Banner"
    assert bg02.approval_state_text == "Approved"
    assert bg02.assigned_reviewer is None
    assert bg02.specification_changed is True
    assert bg02.specification_changed_marker == "Specification changed"
    assert bg02.approval_retained is False
    assert bg02.review_status_text == "Specification changed"
    assert bg02.asset_id == "BG02"
    bg02_index = workspace.queue_model.index_for_asset("BG02").row()
    assert _cell(workspace.queue_model, bg02_index, QUEUE_COLUMN_ASSIGNED_REVIEWER) == MISSING_VALUE
    assert (
        _cell(workspace.queue_model, bg02_index, QUEUE_COLUMN_SPECIFICATION_CHANGED)
        == "Specification changed"
    )
    assert _cell(workspace.queue_model, bg02_index, QUEUE_COLUMN_CURRENT_APPROVAL) == (
        "Attempt 1 · reviewer —"
    )
    assert (
        _cell(workspace.queue_model, bg02_index, QUEUE_COLUMN_REVIEW_STATUS)
        == "Specification changed"
    )
    # Unqueued pending asset is absent.
    assert workspace.queue_model.row_for_asset("BG03") is None

    # Assigned reviewer filter matches case-insensitively.
    _set_filter(workspace, FILTER_ASSIGNED_REVIEWER)
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]
    workspace.reviewer_filter_input.setText("alice")
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]
    workspace.reviewer_filter_input.setText("ALICE")
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]
    workspace.reviewer_filter_input.setText("  AlIcE  ")
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]
    workspace.reviewer_filter_input.setText("Bob")
    assert workspace.queue_model.rowCount() == 0
    workspace.reviewer_filter_input.clear()
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]

    # Awaiting review and specification-changed are distinct queues.
    _set_filter(workspace, FILTER_AWAITING_REVIEW)
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]
    _set_filter(workspace, FILTER_SPECIFICATION_CHANGED)
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG02"]
    workspace.reviewer_filter_input.setText("Alice")
    assert workspace.queue_model.rowCount() == 0
    workspace.reviewer_filter_input.clear()

    # Completed review is empty before any committed second review.
    _set_filter(workspace, FILTER_COMPLETED_REVIEW)
    assert workspace.queue_model.rowCount() == 0

    # Retained current approval is visible in the detail pane and is not
    # revoked by requesting/tagging review.
    _set_filter(workspace, FILTER_ALL)
    assert workspace.select_asset("BG01") is True
    assert workspace.selected_asset_label.text() == "BG01 — Backdrop"
    assert workspace.approval_state_label.text() == "Approval state: Approved"
    assert workspace.assigned_reviewer_label.text() == "Assigned reviewer: Alice"
    assert workspace.specification_changed_label.text() == "Specification changed: No"
    assert "Retained current approval" in workspace.current_approval_label.text()
    assert "Attempt 1" in workspace.current_approval_label.text()
    assert workspace.review_status_label.text() == "Review status: Awaiting review"
    assert service.current_approval("original", "BG01") == prior_approval
    assert (store.root / prior_approval.export_path).read_bytes() == export_before
    state = store.load_state("original")
    assert state.assets["BG01"].status is AssetStatus.APPROVED
    assert state.assets["BG01"].approval == prior_approval.to_asset_approval()
    assert state.assets["BG01"].review_assignment.reviewer == "Alice"


def test_operator_request_review_action_and_canonical_name(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("BG01", title="Backdrop"),))
    add_attempt(store, "BG01", number=1)
    add_attempt(store, "BG01", number=2)
    prior = approve_asset(store, "BG01", 1)
    workspace = ReviewWorkspace(store=store, actor="Lead Operator")
    workspace.show()
    qapp.processEvents()
    assert workspace.select_asset("BG01") is True
    assert workspace.request_review_button.text() == "Request review"
    assert workspace.approve_button.text() == "Approve"
    assert workspace.request_review_button.isEnabled()
    assert workspace.approve_button.isEnabled()

    workspace.reviewer_name_input.setText("  Alice  ")
    workspace.request_review_button.click()
    qapp.processEvents()

    assignment = store.load_state("original").assets["BG01"].review_assignment
    assert assignment is not None
    assert assignment.reviewer == "Alice"
    assert assignment.assigned_by == "Lead Operator"
    assert workspace.reviewer_name_input.text() == "Alice"
    # Retagging for review never revokes or replaces the current approval.
    assert ApprovalService(store).current_approval("original", "BG01") == prior
    state = store.load_state("original")
    assert state.assets["BG01"].status is AssetStatus.APPROVED
    assert state.assets["BG01"].approval == prior.to_asset_approval()
    assert state.assets["BG01"].review_assignment.reviewer == "Alice"

    row = workspace.queue_model.row_for_asset("BG01")
    assert row is not None
    assert row.assigned_reviewer == "Alice"
    assert row.approval_retained is True
    assert "Retained current approval" in row.current_approval_text
    assert row.review_status_text == "Awaiting review"
    assert workspace.assigned_reviewer_label.text() == "Assigned reviewer: Alice"
    assert "Retained current approval" in workspace.current_approval_label.text()

    history_rows = workspace.history_model.rows()
    assert [entry.event_type for entry in history_rows] == [
        "approval.granted",
        "review.requested",
    ]
    request_row = history_rows[-1]
    assert request_row.reviewer == "Alice"
    assert request_row.prior_attempt_number == 1
    assert request_row.prior_master_sha256 == prior.master_sha256
    assert request_row.prior_export_sha256 == prior.export_sha256
    assert request_row.actor == "Lead Operator"
    assert request_row.timestamp == assignment.assigned_at

    # Invalid blank assignment is surfaced from the core and changes nothing.
    events_before = _snapshot_events(store)
    state_before = _snapshot_review_state(store)
    workspace.reviewer_name_input.setText("   ")
    workspace.request_review_button.click()
    qapp.processEvents()
    assert workspace.last_error is not None
    assert "reviewer_name" in workspace.last_error
    assert not workspace.error_label.isHidden()
    assert _snapshot_events(store) == events_before
    assert _snapshot_review_state(store) == state_before
    assert workspace.reviewer_name_input.text() == "   "
    assert workspace.request_review_button.isEnabled()


def test_reviewer_required_mismatch_and_missing_assignment_change_nothing_and_recover(
    qapp, make_store, asset_factory, add_attempt, approve_asset, monkeypatch
):
    store = make_store(
        (
            asset_factory("BG01", title="Backdrop", order=10),
            asset_factory("BG02", title="Banner", order=20),
        )
    )
    add_attempt(store, "BG01", number=1)
    add_attempt(store, "BG01", number=2)
    add_attempt(store, "BG02", number=1)
    prior_bg01 = approve_asset(store, "BG01", 1)
    prior_bg02 = approve_asset(store, "BG02", 1)
    service = ApprovalService(store)
    service.request_review("original", "BG01", "Alice", actor="Lead")
    before_state = _snapshot_review_state(store)
    before_events = _snapshot_events(store)
    before_export = (store.root / prior_bg01.export_path).read_bytes()

    workspace = ReviewWorkspace(store=store, actor="Operator")
    workspace.show()
    qapp.processEvents()
    assert workspace.select_asset("BG01") is True
    assert workspace.select_attempt(2) is True
    assert workspace.viewer.attempt is not None
    assert workspace.viewer.attempt.attempt_number == 2
    assert workspace.selected_attempt_number == 2

    calls: list[tuple] = []
    original_approve = workspace.approval_service.approve

    def recording_approve(*args, **kwargs):
        calls.append((args, kwargs))
        return original_approve(*args, **kwargs)

    monkeypatch.setattr(workspace.approval_service, "approve", recording_approve)
    queue_before = tuple(workspace.queue_model.rows())
    history_before = tuple(workspace.history_model.rows())

    # Reviewer name is required before core approval is attempted.
    workspace.reviewer_name_input.clear()
    workspace.review_note_input.setPlainText("Keep this note")
    workspace.approve_button.click()
    qapp.processEvents()
    assert calls == []
    assert workspace.last_error == "Reviewer name is required."
    assert workspace.error_label.text() == "Reviewer name is required."
    assert not workspace.error_label.isHidden()
    assert _snapshot_review_state(store) == before_state
    assert _snapshot_events(store) == before_events
    assert (store.root / prior_bg01.export_path).read_bytes() == before_export
    assert ApprovalService(store).current_approval("original", "BG01") == prior_bg01
    assert store.load_state("original").assets["BG01"].review_assignment.reviewer == "Alice"
    assert tuple(workspace.queue_model.rows()) == queue_before
    assert tuple(workspace.history_model.rows()) == history_before
    assert workspace.approve_button.isEnabled()
    assert workspace.reviewer_name_input.text() == ""
    assert workspace.review_note_input.toPlainText() == "Keep this note"
    assert workspace.viewer.attempt.attempt_number == 2
    assert workspace.selected_attempt_number == 2

    # A mismatched reviewer must go through the core error path and change
    # nothing while leaving the controls recoverable.
    workspace.reviewer_name_input.setText("Bob")
    workspace.approve_button.click()
    qapp.processEvents()
    assert len(calls) == 1
    assert workspace.last_error is not None
    assert "does not match" in workspace.last_error
    assert "Alice" in workspace.last_error
    assert not workspace.error_label.isHidden()
    assert _snapshot_review_state(store) == before_state
    assert _snapshot_events(store) == before_events
    assert (store.root / prior_bg01.export_path).read_bytes() == before_export
    assert ApprovalService(store).current_approval("original", "BG01") == prior_bg01
    assert store.load_state("original").assets["BG01"].review_assignment.reviewer == "Alice"
    assert tuple(workspace.queue_model.rows()) == queue_before
    assert tuple(workspace.history_model.rows()) == history_before
    assert workspace.approve_button.isEnabled()
    assert workspace.reviewer_name_input.text() == "Bob"
    assert workspace.review_note_input.toPlainText() == "Keep this note"
    assert workspace.viewer.attempt.attempt_number == 2
    assert workspace.selected_attempt_number == 2

    # Approval with no pending assignment must call core, surface its error,
    # and change nothing.
    assert workspace.select_asset("BG02") is True
    workspace.reviewer_name_input.setText("Alice")
    workspace.review_note_input.clear()
    bg02_state_before = _snapshot_review_state(store)
    bg02_events_before = _snapshot_events(store)
    bg02_export_before = (store.root / prior_bg02.export_path).read_bytes()
    workspace.approve_button.click()
    qapp.processEvents()
    assert len(calls) == 2
    assert workspace.last_error is not None
    assert "no second review is assigned" in workspace.last_error
    assert not workspace.error_label.isHidden()
    assert _snapshot_review_state(store) == bg02_state_before
    assert _snapshot_events(store) == bg02_events_before
    assert (store.root / prior_bg02.export_path).read_bytes() == bg02_export_before
    assert ApprovalService(store).current_approval("original", "BG02") == prior_bg02
    assert store.load_state("original").assets["BG02"].review_assignment is None
    assert workspace.approve_button.isEnabled()
    assert workspace.viewer.attempt is not None
    assert workspace.viewer.attempt.attempt_number == 1

    # Recovery after both failures is possible using the same controls.
    assert workspace.select_asset("BG01") is True
    assert workspace.select_attempt(2) is True
    workspace.reviewer_name_input.setText("alice")
    workspace.review_note_input.clear()
    workspace.approve_button.click()
    qapp.processEvents()
    reviewed = ApprovalService(store).current_approval("original", "BG01")
    assert reviewed is not None
    assert reviewed.attempt_number == 2
    assert reviewed.reviewer == "Alice"
    assert workspace.last_error is None
    assert workspace.error_label.isHidden()
    assert workspace.reviewer_name_input.text() == "Alice"
    assert workspace.approve_button.isEnabled()


def test_successful_review_of_older_attempt_optional_note_assignment_clear_and_refresh(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("BG01", title="Backdrop"),))
    first_image = _image((30, 60, 90, 255))
    second_image = _image((200, 210, 220, 255))
    first_attempt = add_attempt(
        store, "BG01", number=1, images=(first_image,)
    )
    add_attempt(store, "BG01", number=2, images=(second_image,))
    service = ApprovalService(store)
    prior = service.approve("original", "BG01", 2, actor="Operator")
    assignment = service.request_review("original", "BG01", "Alice", actor="Lead")
    events_before_review = len(store.events.read())

    workspace = ReviewWorkspace(store=store, actor="Review Operator")
    workspace.show()
    qapp.processEvents()
    assert workspace.select_asset("BG01") is True
    # Two saved attempts are available; the older one can be selected and
    # displayed in the reused production viewer.
    assert [
        workspace.attempt_selector.itemData(index)
        for index in range(workspace.attempt_selector.count())
    ] == [1, 2]
    assert workspace.select_attempt(1) is True
    assert workspace.selected_attempt_number == 1
    assert isinstance(workspace.viewer, AttemptViewer)
    assert workspace.viewer.attempt is not None
    assert workspace.viewer.attempt.attempt_number == 1
    assert workspace.viewer.metadata() is not None
    assert workspace.viewer.metadata().attempt_number == 1
    assert workspace.viewer.metadata().filename == (
        first_attempt.primary_image.filename
    )

    # Optional note omitted: approve the older selected attempt with a
    # case-insensitive reviewer input. Canonical assigned spelling is stored
    # and presented.
    workspace.reviewer_name_input.setText("ALICE")
    workspace.review_note_input.clear()
    workspace.approve_button.click()
    qapp.processEvents()

    reviewed = service.current_approval("original", "BG01")
    assert reviewed is not None
    assert reviewed.attempt_number == 1
    assert reviewed.reviewer == "Alice"
    assert reviewed.master_sha256 == first_attempt.primary_image.sha256
    assert reviewed.master_sha256 != prior.master_sha256
    assert (store.root / reviewed.export_path).read_bytes() == first_image.data
    state = store.load_state("original")
    assert state.assets["BG01"].status is AssetStatus.APPROVED
    assert state.assets["BG01"].approval == reviewed.to_asset_approval()
    assert state.assets["BG01"].review_assignment is None
    assert state.assets["BG01"].specification_changed is False
    assert workspace.reviewer_name_input.text() == "Alice"
    assert workspace.review_note_input.toPlainText() == ""
    assert workspace.last_error is None
    assert not workspace.status_label.isHidden()
    assert "Approved attempt 1" in workspace.status_label.text()
    # Existing attempt archives remain untouched.
    assert (
        store.paths.attempt_dir("original", "BG01", 1) / "01.png"
    ).read_bytes() == first_image.data
    assert (
        store.paths.attempt_dir("original", "BG01", 2) / "01.png"
    ).read_bytes() == second_image.data

    # All affected models refresh from committed store state/events.
    committed = store.events.read()
    assert len(committed) == events_before_review + 1
    history_rows = workspace.history_model.rows()
    assert len(history_rows) == len(
        [
            event
            for event in committed
            if event.type in {"approval.granted", "review.requested", "approval.revoked"}
            and event.payload.get("set_id") == "original"
        ]
    )
    latest_history = history_rows[-1]
    assert latest_history.event_type == "approval.granted"
    assert latest_history.timestamp == reviewed.timestamp
    assert latest_history.reviewer == "Alice"
    assert latest_history.selected_attempt == 1
    assert latest_history.prior_attempt_number == 2
    assert latest_history.prior_master_sha256 == prior.master_sha256
    assert latest_history.prior_export_sha256 == prior.export_sha256
    assert latest_history.review_note is None
    assert latest_history.master_sha256 == reviewed.master_sha256
    assert latest_history.export_sha256 == reviewed.export_sha256
    assert latest_history.actor == "Review Operator"
    assert latest_history.reviewer == "Alice"

    # Completed review queue now surfaces the committed second review.
    _set_filter(workspace, FILTER_COMPLETED_REVIEW)
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]
    completed_row = workspace.queue_model.row_for_asset("BG01")
    assert completed_row is not None
    assert completed_row.review_status_text == "Completed review"
    assert completed_row.assigned_reviewer is None
    assert completed_row.approval_reviewer == "Alice"
    assert completed_row.approval_attempt_number == 1
    assert "Retained current approval" not in completed_row.current_approval_text
    assert completed_row.current_approval_text == "Attempt 1 · reviewer Alice"
    assert completed_row.approval_retained is False
    _set_filter(workspace, FILTER_ASSIGNED_REVIEWER)
    assert workspace.queue_model.rowCount() == 0
    _set_filter(workspace, FILTER_AWAITING_REVIEW)
    assert workspace.queue_model.rowCount() == 0
    _set_filter(workspace, FILTER_SPECIFICATION_CHANGED)
    assert workspace.queue_model.rowCount() == 0
    assert workspace.approval_state_label.text() == "Approval state: Approved"
    assert workspace.assigned_reviewer_label.text() == f"Assigned reviewer: {MISSING_VALUE}"
    assert workspace.review_status_label.text() == "Review status: Completed review"
    assert workspace.current_approval_label.text().startswith("Current approval: Attempt 1")
    assert "Retained current approval" not in workspace.current_approval_label.text()

    # A second review with an optional note and a different older attempt:
    # request + approve through the operator controls.
    _set_filter(workspace, FILTER_ALL)
    workspace.reviewer_name_input.setText("bob")
    workspace.request_review_button.click()
    qapp.processEvents()
    assignment2 = store.load_state("original").assets["BG01"].review_assignment
    assert assignment2 is not None
    assert assignment2.reviewer == "bob"  # self-reported spelling is canonical
    assert service.current_approval("original", "BG01") == reviewed
    assert workspace.select_attempt(2) is True
    assert workspace.viewer.attempt.attempt_number == 2
    workspace.review_note_input.setPlainText("Use later framing.")
    workspace.approve_button.click()
    qapp.processEvents()

    reviewed2 = service.current_approval("original", "BG01")
    assert reviewed2 is not None
    assert reviewed2.attempt_number == 2
    assert reviewed2.reviewer == "bob"
    assert reviewed2.master_sha256 == hashlib.sha256(second_image.data).hexdigest()
    assert reviewed2.master_sha256 != reviewed.master_sha256
    assert store.load_state("original").assets["BG01"].review_assignment is None
    final_event = store.events.read()[-1]
    assert final_event.type == "approval.granted"
    assert final_event.reviewer == "bob"
    assert final_event.payload["review_note"] == "Use later framing."
    assert final_event.payload["attempt_number"] == 2
    assert final_event.payload["previous_approval"]["attempt_number"] == 1
    assert final_event.payload["previous_approval"]["master_sha256"] == reviewed.master_sha256
    assert final_event.payload["previous_approval"]["export_sha256"] == reviewed.export_sha256
    final_history = workspace.history_model.rows()[-1]
    assert final_history.reviewer == "bob"
    assert final_history.selected_attempt == 2
    assert final_history.prior_attempt_number == 1
    assert final_history.prior_master_sha256 == reviewed.master_sha256
    assert final_history.review_note == "Use later framing."
    assert final_history.master_sha256 == reviewed2.master_sha256
    assert final_history.export_sha256 == reviewed2.export_sha256
    assert workspace.review_note_input.toPlainText() == ""
    assert workspace.reviewer_name_input.text() == "bob"
    assert workspace.approve_button.isEnabled()
    _set_filter(workspace, FILTER_COMPLETED_REVIEW)
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]


def test_completed_review_filter_and_refresh_from_committed_store_outside_ui(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("BG01", title="Backdrop"),))
    add_attempt(store, "BG01", number=1)
    add_attempt(store, "BG01", number=2)
    service = ApprovalService(store)
    service.approve("original", "BG01", 1, actor="Operator")
    service.request_review("original", "BG01", "Alice", actor="Lead")

    workspace = ReviewWorkspace(store=store)
    workspace.show()
    qapp.processEvents()
    assert workspace.select_asset("BG01") is True
    _set_filter(workspace, FILTER_COMPLETED_REVIEW)
    assert workspace.queue_model.rowCount() == 0
    _set_filter(workspace, FILTER_ASSIGNED_REVIEWER)
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]

    # Commit a successful second review directly through the core service;
    # the UI only reflects it after refresh from the committed store.
    reviewed = service.approve(
        "original",
        "BG01",
        2,
        actor="Operator",
        reviewer="alice",
        review_note="Committed directly.",
    )
    assert workspace.queue_model.row_for_asset("BG01") is not None
    assert workspace.queue_model.row_for_asset("BG01").review_status_text == "Awaiting review"
    assert workspace.history_model.rows()[-1].event_type == "review.requested"

    workspace.refresh()
    qapp.processEvents()
    _set_filter(workspace, FILTER_COMPLETED_REVIEW)
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01"]
    row = workspace.queue_model.row_for_asset("BG01")
    assert row.review_status_text == "Completed review"
    assert row.approval_reviewer == "Alice"
    assert row.approval_attempt_number == 2
    assert row.assigned_reviewer is None
    latest = workspace.history_model.rows()[-1]
    assert latest.event_type == "approval.granted"
    assert latest.reviewer == "Alice"
    assert latest.selected_attempt == 2
    assert latest.review_note == "Committed directly."
    assert latest.master_sha256 == reviewed.master_sha256
    assert latest.export_sha256 == reviewed.export_sha256
    assert latest.prior_attempt_number == 1
    assert workspace.review_status_label.text() == "Review status: Completed review"
    assert workspace.approval_state_label.text() == "Approval state: Approved"
    assert workspace.assigned_reviewer_label.text() == f"Assigned reviewer: {MISSING_VALUE}"


def test_models_refresh_from_committed_core_result_not_optimistic(
    qapp, make_store, asset_factory, add_attempt, monkeypatch
):
    store = make_store((asset_factory("BG01", title="Backdrop"),))
    add_attempt(store, "BG01", number=1)
    service = ApprovalService(store)
    prior = service.approve("original", "BG01", 1, actor="Operator")
    service.request_review("original", "BG01", "Alice", actor="Lead")
    workspace = ReviewWorkspace(store=store)
    workspace.show()
    qapp.processEvents()
    assert workspace.select_asset("BG01") is True
    events_before = store.events.read()
    state_before = _snapshot_review_state(store)
    history_before = tuple(workspace.history_model.rows())
    queue_before = tuple(workspace.queue_model.rows())

    fake_approval = Approval(
        set_id="original",
        asset_id="BG01",
        attempt_number=1,
        master_sha256="a" * 64,
        export_path="sets/original/exports/BG01.png",
        export_sha256="b" * 64,
        model="test/model",
        specification_revision=store.inventory_hash(),
        actor="Operator",
        timestamp="2026-02-01T00:00:00Z",
        reviewer="Alice",
    )

    def fake_approve(*args, **kwargs):
        return fake_approval

    monkeypatch.setattr(workspace.approval_service, "approve", fake_approve)
    workspace.reviewer_name_input.setText("alice")
    workspace.approve_button.click()
    qapp.processEvents()

    # The fake core result was not committed; no optimistic queue/history row
    # or replacement approval was invented from the returned object.
    assert store.events.read() == events_before
    assert _snapshot_review_state(store) == state_before
    assert tuple(workspace.history_model.rows()) == history_before
    assert tuple(workspace.queue_model.rows()) == queue_before
    assert workspace.history_model.rows()[-1].event_type == "review.requested"
    row = workspace.queue_model.row_for_asset("BG01")
    assert row is not None
    assert row.review_status_text == "Awaiting review"
    assert row.approval_retained is True
    assert row.assigned_reviewer == "Alice"
    assert row.approval_attempt_number == prior.attempt_number
    assert "Retained current approval" in workspace.current_approval_label.text()
    assert workspace.review_status_label.text() == "Review status: Awaiting review"
    assert ApprovalService(store).current_approval("original", "BG01") == prior


def test_read_only_mutation_gate_disables_mutators_but_keeps_viewing_filtering_and_navigation(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store(
        (
            asset_factory("BG01", title="Backdrop", order=10),
            asset_factory("BG02", title="Banner", order=20),
        )
    )
    add_attempt(store, "BG01", number=1)
    add_attempt(store, "BG01", number=2)
    add_attempt(store, "BG02", number=1)
    approve_asset(store, "BG01", 1)
    approve_asset(store, "BG02", 1)
    service = ApprovalService(store)
    service.request_review("original", "BG01", "Alice", actor="Lead")
    service.request_review("original", "BG02", "Bob", actor="Lead")
    state_before = _snapshot_review_state(store)
    events_before = _snapshot_events(store)

    gate = MutationGate()
    workspace = ReviewWorkspace(store=store, mutation_gate=gate)
    workspace.show()
    qapp.processEvents()
    assert workspace.select_asset("BG01") is True
    assert workspace.approve_button.isEnabled()
    assert workspace.request_review_button.isEnabled()
    assert not workspace.findChild(QPushButton, "reviewApproveButton") is None

    gate.set_read_only(True, "Another AssetGen window holds the write lock.")
    qapp.processEvents()
    assert workspace.approve_button.isEnabled() is False
    assert workspace.request_review_button.isEnabled() is False
    assert workspace.approve_button.toolTip() == "Another AssetGen window holds the write lock."
    assert not workspace.read_only_banner.isHidden()
    assert "read-only" in workspace.read_only_banner.text().lower()
    # Viewing, filtering, navigation, and inspection controls stay available.
    assert workspace.filter_combo.isEnabled()
    assert workspace.reviewer_filter_input.isEnabled()
    assert workspace.attempt_selector.isEnabled()
    assert workspace.queue_table.isEnabled()
    assert workspace.history_table.isEnabled()
    assert workspace.viewer.isEnabled()
    assert workspace.refresh_button.isEnabled()

    _set_filter(workspace, FILTER_ASSIGNED_REVIEWER)
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01", "BG02"]
    workspace.reviewer_filter_input.setText("bOb")
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG02"]
    workspace.reviewer_filter_input.clear()
    assert workspace.select_asset("BG01") is True
    assert workspace.select_attempt(2) is True
    assert workspace.viewer.attempt.attempt_number == 2
    assert workspace.select_asset("BG02") is True
    assert workspace.viewer.attempt.attempt_number == 1

    # Programmatic attempts also respect the gate and change nothing.
    workspace.reviewer_name_input.setText("Alice")
    result = workspace.approve_selected()
    assert result is None
    assert workspace.last_error is not None
    assert "read-only" in workspace.last_error.lower()
    result = workspace.request_review()
    assert result is None
    assert workspace.last_error is not None
    assert "read-only" in workspace.last_error.lower()
    assert _snapshot_review_state(store) == state_before
    assert _snapshot_events(store) == events_before

    # Restoring writability restores the mutating controls for the selection.
    gate.set_read_only(False)
    qapp.processEvents()
    assert workspace.approve_button.isEnabled()
    assert workspace.request_review_button.isEnabled()
    assert workspace.read_only_banner.isHidden()


def test_revoke_requires_confirmation_retains_files_and_respects_read_only_gate(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("BG01", title="Backdrop", order=10),))
    add_attempt(store, "BG01", number=1)
    approval = approve_asset(store, "BG01", 1)
    export_path = store.root / approval.export_path
    assert export_path.is_file()
    export_bytes = export_path.read_bytes()
    master_path = store.paths.asset_attempts_dir("original", "BG01") / "001" / "01.png"
    assert master_path.is_file()
    master_bytes = master_path.read_bytes()
    responses: list[bool] = []
    prompts: list[str] = []
    workspace = ReviewWorkspace(
        store=store,
        confirm=lambda message: (prompts.append(message), responses.pop(0))[1],
    )
    workspace.show()
    qapp.processEvents()
    assert workspace.select_asset("BG01") is True
    qapp.processEvents()
    assert workspace.revoke_button.isEnabled()
    assert "attempt 1" in workspace.revoke_button.toolTip()

    # Cancel leaves the committed approval and files untouched.
    responses.append(False)
    workspace.revoke_button.click()
    qapp.processEvents()
    assert prompts and "attempt 1" in prompts[-1]
    assert "BG01" in prompts[-1]
    assert "retained" in prompts[-1]
    assert ApprovalService(store).current_approval("original", "BG01") is not None
    assert store.load_state("original").asset_state("BG01").is_approved
    assert "cancelled" in workspace.status_label.text().lower()
    assert export_path.read_bytes() == export_bytes

    # Read-only disables the action and refuses programmatic calls.
    workspace.mutation_gate.set_read_only(True, "Another window holds the lock")
    qapp.processEvents()
    assert workspace.revoke_button.isEnabled() is False
    assert workspace.revoke_selected() is None
    assert ApprovalService(store).current_approval("original", "BG01") is not None
    workspace.mutation_gate.set_read_only(False)
    qapp.processEvents()
    assert workspace.revoke_button.isEnabled()

    # Confirm revokes the approval while retaining masters, export, and history.
    responses.append(True)
    workspace.revoke_button.click()
    qapp.processEvents()
    assert ApprovalService(store).current_approval("original", "BG01") is None
    assert not store.load_state("original").asset_state("BG01").is_approved
    assert export_path.read_bytes() == export_bytes
    assert master_path.read_bytes() == master_bytes
    assert "revoked" in workspace.status_label.text().lower()
    assert store.events.read()[-1].type == "approval.revoked"
    assert workspace.revoke_button.isEnabled() is False
    assert workspace.select_asset("BG01") is True


def test_read_only_store_disables_mutators_while_viewing_remains_available(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("BG01", title="Backdrop"),))
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    ApprovalService(store).request_review("original", "BG01", "Alice", actor="Lead")
    read_only_store = ProjectStore.open(store.root, writable=False)
    try:
        workspace = ReviewWorkspace(store=read_only_store)
        workspace.show()
        qapp.processEvents()
        assert workspace.select_asset("BG01") is True
        assert workspace.approve_button.isEnabled() is False
        assert workspace.request_review_button.isEnabled() is False
        assert workspace.filter_combo.isEnabled()
        assert workspace.queue_table.isEnabled()
        assert workspace.viewer.isEnabled()
        assert workspace.viewer.attempt is not None
        assert workspace.viewer.attempt.attempt_number == 1
        workspace.reviewer_name_input.setText("Alice")
        assert workspace.approve_selected() is None
        assert "read-only" in (workspace.last_error or "").lower()
        assert not workspace.read_only_banner.isHidden()
    finally:
        read_only_store.close()


def test_viewer_reused_without_generation_actions_and_queue_table_sorting_selection(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store(
        (
            asset_factory("BG01", title="Zebra", order=10),
            asset_factory("BG02", title="Alpha", order=20),
        )
    )
    first_record = add_attempt(store, "BG01", number=1)
    add_attempt(store, "BG01", number=2)
    add_attempt(store, "BG02", number=1)
    approve_asset(store, "BG01", 1)
    approve_asset(store, "BG02", 1)
    service = ApprovalService(store)
    service.request_review("original", "BG01", "Alice", actor="Lead")
    service.request_review("original", "BG02", "Bob", actor="Lead")

    workspace = ReviewWorkspace(store=store)
    workspace.resize(1100, 760)
    workspace.show()
    qapp.processEvents()

    # Model/view table with sorting and row selection.
    assert workspace.queue_table.model() is workspace.queue_model
    assert workspace.queue_table.selectionBehavior() == (
        QAbstractItemView.SelectionBehavior.SelectRows
    )
    assert workspace.queue_table.selectionMode() == (
        QAbstractItemView.SelectionMode.SingleSelection
    )
    assert workspace.queue_table.isSortingEnabled()
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01", "BG02"]
    workspace.queue_table.sortByColumn(QUEUE_COLUMN_TITLE, Qt.SortOrder.AscendingOrder)
    qapp.processEvents()
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG02", "BG01"]
    workspace.queue_table.sortByColumn(QUEUE_COLUMN_ASSET_ID, Qt.SortOrder.AscendingOrder)
    qapp.processEvents()
    assert [row.asset_id for row in workspace.queue_model.rows()] == ["BG01", "BG02"]

    # Selecting a queue row loads the asset detail and the production viewer.
    assert workspace.select_asset("BG01") is True
    qapp.processEvents()
    assert workspace.queue_table.currentIndex().row() == 0
    assert workspace.viewer is not None
    assert isinstance(workspace.viewer, AttemptViewer)
    assert [
        workspace.attempt_selector.itemData(index)
        for index in range(workspace.attempt_selector.count())
    ] == [1, 2]
    assert workspace.select_attempt(1) is True
    assert workspace.viewer.attempt is not None
    assert workspace.viewer.attempt.attempt_number == 1
    assert workspace.viewer.metadata().attempt_number == 1
    expected_path = str(
        store.paths.attempt_dir("original", "BG01", 1)
        / first_record.primary_image.filename
    )
    assert workspace.viewer.canvas.image_path == expected_path
    assert workspace.selected_attempt_number == 1
    assert workspace.viewer.filmstrip.count() >= 1

    # No generation actions, model picker, or generation signal/button are
    # exposed by the review workspace or the reused viewer.
    for attribute in (
        "generate_requested",
        "generate_action",
        "generate_button",
        "model_picker",
        "generation_dialog",
    ):
        assert not hasattr(workspace, attribute)
    assert not hasattr(workspace.viewer, "generate_requested")
    assert not hasattr(workspace.viewer, "generate_button")
    assert not hasattr(workspace.viewer, "model_picker")
    for button in workspace.findChildren(QPushButton):
        assert "generate" not in button.text().casefold()
    for action in workspace.findChildren(QAction):
        assert "generate" not in action.text().casefold()
    assert workspace.findChildren(ModelPicker) == []
    assert workspace.findChildren(GenerationDialog) == []
    for combo in workspace.findChildren(QComboBox):
        assert "model" not in combo.objectName().casefold()
        for index in range(combo.count()):
            assert "model" not in combo.itemText(index).casefold()
            assert "generate" not in combo.itemText(index).casefold()
    # No production controller/workspace generation imports are present in
    # the review workspace surface.
    assert not hasattr(workspace, "generate")
    assert workspace.history_table.model() is workspace.history_model
    assert isinstance(workspace.history_model, ReviewHistoryModel)
    assert workspace.history_model.rowCount() == 4
    # History row for the completed review remains absent until a review is
    # committed; rows are the two ordinary approvals and two requests.
    assert [row.event_type for row in workspace.history_model.rows()] == [
        "approval.granted",
        "approval.granted",
        "review.requested",
        "review.requested",
    ]
    assert workspace.history_model.rows()[-1].reviewer == "Bob"
    assert workspace.history_model.rows()[-1].timestamp != ""
