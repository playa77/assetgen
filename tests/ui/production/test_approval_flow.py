"""Tests for approval dialog and controller approval flows."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from typing import Any

import pytest
from PIL import Image
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication

from assetgen.approval import ApprovalService
from assetgen.domain.attempts import AttemptRecord
from assetgen.export import ValidationFinding
from assetgen.generation import (
    ModelCapabilities,
    ModelInfo,
    ProviderImage,
    ProviderResult,
)
from assetgen.generation.service import AttemptRecorder
from assetgen.sets import SetService
from assetgen.ui.production.approval_dialog import ApprovalDecision, ApprovalDialog
from assetgen.ui.production.controller import ProductionController
from assetgen.ui.production.viewmodels import build_asset_items
from assetgen.ui.production.workspace import ProductionWorkspace

MODEL = ModelInfo(
    id="test/model",
    name="Test Model",
    capabilities=ModelCapabilities.from_supported_parameters(
        {
            "output_format": {"values": ["png", "webp"]},
            "background": {"values": ["auto", "transparent", "opaque"]},
            "aspect_ratio": {"values": ["1:1", "auto"]},
            "input_references": {"max": 4},
        }
    ),
)


def _png(size=(8, 8), color=(210, 40, 40, 255)) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _webp(size=(8, 8), color=(40, 210, 40, 255)) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="WEBP", lossless=True)
    return buffer.getvalue()


class FakeProvider:
    def __init__(self):
        self.list_calls = 0
        self.calls = []

    def list_models(self):
        self.list_calls += 1
        return (MODEL,)

    def generate(self, request):  # pragma: no cover - approval tests never call this
        self.calls.append(request)
        raise AssertionError("approval flow must not call generate")


class ModalDriver:
    def __init__(self, qapp):
        self.qapp = qapp
        self.timer = QTimer()
        self.timer.setInterval(4)
        self.timer.timeout.connect(self._poll)
        self._handlers = []
        self._seen: list[tuple[type, object]] = []
        self.error: BaseException | None = None

    def on(self, widget_type, handler):
        self._handlers.append((widget_type, handler))
        return self

    def _poll(self):
        self.qapp.processEvents()
        widget = QApplication.activeModalWidget()
        if widget is None:
            return
        for widget_type, handler in self._handlers:
            if not isinstance(widget, widget_type):
                continue
            if any(kind is widget_type and seen is widget for kind, seen in self._seen):
                return
            try:
                handler(widget)
            except BaseException as exc:
                self.error = exc
                self.timer.stop()
                try:
                    widget.reject()
                except Exception:
                    pass
                return
            self._seen.append((widget_type, widget))
            return

    def run(self, trigger):
        self.error = None
        self.timer.start()
        try:
            result = trigger()
        finally:
            self.timer.stop()
            self.qapp.processEvents()
        if self.error is not None:
            raise self.error
        return result


def approve_dialog(captured: list):
    def handler(dialog: ApprovalDialog):
        captured.append(dialog)
        assert not dialog.confirm_button.isEnabled() or not dialog.warning_checkboxes
        dialog.acknowledge_all_warnings()
        dialog.confirm_button.click()

    return handler


def test_approval_dialog_summary_primary_only_warning_ack_cancel_and_blocks(
    qapp, make_store, asset_factory, add_attempt, tmp_path
):
    # Target size 16x16 while the returned master is 8x8 -> warning.
    store = make_store((asset_factory("A", size=(16, 16)),))
    primary = _png((8, 8), (220, 30, 30, 255))
    extra = _png((8, 8), (30, 30, 220, 255))
    record = add_attempt(
        store,
        "A",
        number=2,
        images=(
            ProviderImage(primary, "image/png"),
            ProviderImage(extra, "image/png"),
        ),
        model="test/model",
        cost=Decimal("0.0125"),
    )
    service = ApprovalService(store)
    check = service.inspect_attempt("original", "A", 2)
    assert {finding.code for finding in check.warnings} == {"dimensions_mismatch"}
    assert check.blocking_findings == ()

    dialog = ApprovalDialog()
    dialog.prepare(check, record)
    assert "2" in dialog.attempt_label.text()
    assert "test/model" in dialog.model_label.text()
    assert "known" in dialog.cost_label.text() and "0.0125" in dialog.cost_label.text()
    assert "01.png" in dialog.primary_image_label.text()
    assert "index 0" in dialog.primary_image_label.text().lower()
    assert "additional" in dialog.primary_only_label.text().lower()
    assert "dimensions_mismatch" in dialog.warnings_label.text()
    assert set(dialog.warning_checkboxes) == {"dimensions_mismatch"}
    assert not dialog.confirm_button.isEnabled()
    assert dialog.cancel_button.isDefault()

    dialog.warning_checkboxes["dimensions_mismatch"].setChecked(True)
    assert dialog.confirm_button.isEnabled()
    dialog.confirm_button.click()
    assert dialog.decision == ApprovalDecision(
        attempt_number=2,
        primary_image_index=0,
        acknowledged_warnings=("dimensions_mismatch",),
    )
    assert dialog.result() == ApprovalDialog.DialogCode.Accepted

    # Cancel returns no decision.
    cancelled = ApprovalDialog()
    cancelled.prepare(check, record)
    cancelled.acknowledge_all_warnings()
    cancelled.cancel_button.click()
    assert cancelled.decision is None
    assert cancelled.result() == ApprovalDialog.DialogCode.Rejected

    # Blocking findings cannot be acknowledged away.
    blocking_check = replace(
        check,
        findings=check.findings
        + (ValidationFinding("integrity_failure", "pixel mismatch", "error"),),
    )
    blocked = ApprovalDialog()
    blocked.prepare(blocking_check, record)
    blocked.acknowledge_all_warnings()
    assert not blocked.confirm_button.isEnabled()
    assert "integrity_failure" in blocked.blocking_label.text()
    blocked.confirm_button.click()
    assert blocked.decision is None


def test_controller_approval_primary_only_warnings_earlier_attempt_and_history(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("A", size=(16, 16)),))
    first = _png((8, 8), (220, 20, 20, 255))
    second_primary = _png((8, 8), (20, 220, 20, 255))
    second_extra = _webp((8, 8), (20, 20, 220, 255))
    attempt1 = add_attempt(
        store,
        "A",
        number=1,
        images=(ProviderImage(first, "image/png"),),
        model="test/model",
        cost=Decimal("0.0100"),
    )
    attempt2 = add_attempt(
        store,
        "A",
        number=2,
        images=(
            ProviderImage(second_primary, "image/png"),
            ProviderImage(second_extra, "image/webp"),
        ),
        model="test/model",
        cost=Decimal("0.0200"),
    )

    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = ProductionController(
        store, provider, workspace=workspace, actor="Operator"
    )
    service = ApprovalService(store)

    # Approving an earlier attempt explicitly works and replaces history.
    captured: list[ApprovalDialog] = []
    driver = ModalDriver(qapp)
    driver.on(ApprovalDialog, approve_dialog(captured))
    assert driver.run(lambda: controller.request_approval("A", 1)) is True
    assert len(captured) == 1
    assert "1" in captured[0].attempt_label.text()
    assert "01.png" in captured[0].primary_image_label.text()
    approval1 = service.current_approval("original", "A")
    assert approval1 is not None
    assert approval1.attempt_number == 1
    assert approval1.master_sha256 == hashlib.sha256(first).hexdigest()
    assert approval1.actor == "Operator"
    assert controller.last_approval == approval1

    # Selecting an additional image in comparison/viewer must never redirect approval.
    controller.open_comparison("A", 2)
    comparison = controller.comparison
    extra_row = next(
        row
        for row, item in enumerate(comparison.filmstrip_items)
        if item.attempt_number == 2 and item.image_index == 1
    )
    comparison.select_filmstrip_index(extra_row)
    assert comparison.selected_image_index(2) == 1
    controller.viewer.show_attempt(store, "original", attempt2, image_index=1)
    assert controller.viewer.image_index == 1

    captured.clear()
    driver = ModalDriver(qapp)
    driver.on(ApprovalDialog, approve_dialog(captured))
    assert driver.run(lambda: controller.request_approval("A", 2)) is True
    assert len(captured) == 1
    assert "2" in captured[0].attempt_label.text()
    assert "01.png" in captured[0].primary_image_label.text()
    assert "02.webp" not in captured[0].primary_image_label.text()
    approval2 = service.current_approval("original", "A")
    assert approval2 is not None
    assert approval2.attempt_number == 2
    assert approval2.master_sha256 == hashlib.sha256(second_primary).hexdigest()
    assert approval2.master_sha256 != hashlib.sha256(second_extra).hexdigest()
    assert (store.root / approval2.export_path).read_bytes() == second_primary

    events = [event for event in store.events.read() if event.type == "approval.granted"]
    assert len(events) == 2
    assert events[-1].payload["previous_approval"]["attempt_number"] == 1
    assert events[-1].payload["primary_image_index"] == 0
    assert events[-1].payload["warnings_acknowledged"] == ("dimensions_mismatch",)
    # Event payloads freeze sequences in memory but serialize as JSON lists.
    assert events[-1].to_dict()["payload"]["warnings_acknowledged"] == [
        "dimensions_mismatch"
    ]

    # Earlier-attempt approval replaces the active approval again, preserving history.
    captured.clear()
    driver = ModalDriver(qapp)
    driver.on(ApprovalDialog, approve_dialog(captured))
    assert driver.run(lambda: controller.request_approval("A", 1)) is True
    assert "1" in captured[0].attempt_label.text()
    approval3 = service.current_approval("original", "A")
    assert approval3 is not None
    assert approval3.attempt_number == 1
    events = [event for event in store.events.read() if event.type == "approval.granted"]
    assert len(events) == 3
    assert events[-1].payload["previous_approval"]["attempt_number"] == 2

    # Approval never selects the latest implicitly when no attempt is given.
    assert controller.request_approval("A", None) is False
    assert service.current_approval("original", "A").attempt_number == 1
    assert controller.request_approval("A", 999) is False
    assert service.current_approval("original", "A").attempt_number == 1


def test_controller_revoke_confirmation_cancel_commit_read_only_and_refresh(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("A", title="Alpha", order=10),))
    add_attempt(store, "A", number=1)
    approval = approve_asset(store, "A", 1)
    export_path = store.root / approval.export_path
    export_bytes = export_path.read_bytes()
    responses: list[bool] = []
    prompts: list[str] = []
    workspace = ProductionWorkspace(store=store)
    workspace.show()
    qapp.processEvents()
    assert workspace.select_asset("A") is True
    controller = ProductionController(
        store,
        FakeProvider(),
        workspace=workspace,
        confirm=lambda message: (prompts.append(message), responses.pop(0))[1],
    )
    qapp.processEvents()
    assert controller.last_revoke_confirmation_text is None
    assert workspace.details.revoke_button.isEnabled()

    # Cancel: explicit confirmation, no change, status honest.
    responses.append(False)
    workspace.details.revoke_button.click()
    qapp.processEvents()
    assert prompts and "attempt 1" in prompts[-1]
    assert "A" in prompts[-1]
    assert controller.last_revoke_confirmation_text == prompts[-1]
    assert ApprovalService(store).current_approval("original", "A") is not None
    assert "cancelled" in (controller.status_text or "").lower()
    assert export_path.read_bytes() == export_bytes

    # Read-only refuses programmatic revocation.
    workspace.mutation_gate.set_read_only(True, "Another window holds the lock")
    qapp.processEvents()
    assert workspace.details.revoke_button.isEnabled() is False
    assert controller.request_revoke("A") is False
    assert "read-only" in (controller.last_error or "").lower()
    assert ApprovalService(store).current_approval("original", "A") is not None
    workspace.mutation_gate.set_read_only(False)
    qapp.processEvents()
    assert workspace.details.revoke_button.isEnabled()

    # Confirm commits revocation, refreshes details, and retains files.
    revoked_signals: list[tuple] = []
    controller.approval_revoked.connect(
        lambda set_id, asset_id, revoked: revoked_signals.append(
            (set_id, asset_id, revoked)
        )
    )
    responses.append(True)
    workspace.details.revoke_button.click()
    qapp.processEvents()
    assert ApprovalService(store).current_approval("original", "A") is None
    assert not store.load_state("original").asset_state("A").is_approved
    assert export_path.read_bytes() == export_bytes
    assert revoked_signals and revoked_signals[-1][0:2] == ("original", "A")
    assert controller.last_approval is not None
    assert "revoked" in (controller.status_text or "").lower()
    assert "Pending" in workspace.details.status_label.text()
    assert workspace.details.revoke_button.isEnabled() is False
    workspace.close()


def test_earlier_attempt_comparison_uses_approved_baseline_and_approval_warning_ack_records(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    # Asset output size matches images so there are no warnings; this test
    # exercises the comparison baseline and explicit approval decision.
    store = make_store((asset_factory("A", size=(8, 8)),))
    add_attempt(store, "A", number=1, model="test/model")
    add_attempt(store, "A", number=2, model="test/model")
    approve_asset(store, "A", 1)

    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = ProductionController(store, provider, workspace=workspace)
    assert controller.open_comparison("A", 2) is True
    comparison = controller.comparison
    assert comparison.left_attempt is not None
    assert comparison.left_attempt.attempt_number == 1
    assert comparison.right_attempt is not None
    assert comparison.right_attempt.attempt_number == 2
    items = [
        (item.attempt_number, item.image_index)
        for item in comparison.filmstrip_items
    ]
    assert items == [(1, 0), (2, 0)]

    captured: list[ApprovalDialog] = []
    driver = ModalDriver(qapp)
    driver.on(ApprovalDialog, approve_dialog(captured))
    assert driver.run(lambda: controller.request_approval("A", 2)) is True
    assert len(captured) == 1
    assert captured[0].warning_checkboxes == {}


def test_single_attempt_viewer_additional_image_does_not_change_approval_target(
    qapp, make_store, asset_factory, add_attempt, wait_until
):
    store = make_store((asset_factory("A", size=(8, 8)),))
    primary = _png((8, 8), (210, 40, 40, 255))
    extra = _webp((8, 8), (40, 210, 40, 255))
    add_attempt(
        store,
        "A",
        number=1,
        images=(
            ProviderImage(primary, "image/png"),
            ProviderImage(extra, "image/webp"),
        ),
        model="test/model",
    )
    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = ProductionController(
        store, provider, workspace=workspace, actor="Operator"
    )
    wait_until(lambda: controller.viewer.canvas.has_image)
    assert controller.viewer.filmstrip.count() == 2
    assert controller.comparison.filmstrip.count() == 0

    assert controller.viewer.select_filmstrip_index(1) is True
    wait_until(lambda: controller.viewer.canvas.image_path.endswith("02.webp"))
    wait_until(lambda: controller.viewer.canvas.has_image)
    assert controller.viewer.image_index == 1
    assert controller.viewer.metadata().filename == "02.webp"

    captured: list[ApprovalDialog] = []
    driver = ModalDriver(qapp)
    driver.on(ApprovalDialog, approve_dialog(captured))
    assert driver.run(lambda: controller.request_approval("A", 1)) is True
    assert len(captured) == 1
    assert "01.png" in captured[0].primary_image_label.text()
    assert "02.webp" not in captured[0].primary_image_label.text()
    approval = ApprovalService(store).current_approval("original", "A")
    assert approval is not None
    assert approval.attempt_number == 1
    assert approval.master_sha256 == hashlib.sha256(primary).hexdigest()


def test_right_click_candidate_set_as_approved_switches_approval_and_marks_strip(
    qapp, make_store, asset_factory, add_attempt, approve_asset, wait_until
):
    store = make_store((asset_factory("A", size=(8, 8)),))
    attempt1 = add_attempt(store, "A", number=1, model="test/model")
    attempt2 = add_attempt(store, "A", number=2, model="test/model")
    approve_asset(store, "A", 2)

    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = ProductionController(
        store, provider, workspace=workspace, actor="Operator"
    )
    qapp.processEvents()
    strip = workspace.candidate_strip
    assert strip.approved_attempt_number() == 2

    strip.select_attempt(1)
    wait_until(
        lambda: controller.viewer.metadata() is not None
        and controller.viewer.metadata().attempt_number == 1
        and controller.viewer.canvas.image_path is not None
        and "/001/" in controller.viewer.canvas.image_path
        and controller.viewer.canvas.image_path.endswith(
            attempt1.primary_image_filename
        )
    )
    assert controller.viewer_stack.currentWidget() is controller.viewer

    menu = strip.context_menu_for(1)
    approve_action = next(
        action
        for action in menu.actions()
        if action.objectName() == "candidateSetApprovedAction"
    )
    assert approve_action.isEnabled()

    captured: list[ApprovalDialog] = []
    driver = ModalDriver(qapp)
    driver.on(ApprovalDialog, approve_dialog(captured))
    # QAction.trigger() is a void slot (returns None); the modal loop still runs.
    driver.run(approve_action.trigger)
    assert driver.error is None
    assert len(captured) == 1 and "1" in captured[0].attempt_label.text()

    approval = ApprovalService(store).current_approval("original", "A")
    assert approval is not None
    assert approval.attempt_number == 1
    export_bytes = (store.root / approval.export_path).read_bytes()
    attempt1_bytes = (
        store.paths.attempt_dir("original", "A", 1)
        / attempt1.primary_image_filename
    ).read_bytes()
    attempt2_bytes = (
        store.paths.attempt_dir("original", "A", 2)
        / attempt2.primary_image_filename
    ).read_bytes()
    assert export_bytes == attempt1_bytes
    assert export_bytes != attempt2_bytes

    events = [
        event for event in store.events.read() if event.type == "approval.granted"
    ]
    assert events[-1].payload["previous_approval"]["attempt_number"] == 2

    assert strip.approved_attempt_number() == 1
    assert strip.selected_attempt_number() == 1
    assert workspace.selected_attempt_number == 1
    assert workspace.details.attempt_status_label.text() == "Approved candidate"
    assert workspace.viewer_status_badge.text() == "Approved"
    assert workspace.details.status_label.text().endswith("Approved")
    assert not workspace.approve_action.isEnabled()
    assert controller.viewer.metadata().attempt_number == 1
    item = next(
        item for item in build_asset_items(store, "original")
        if item.asset.id == "A"
    )
    assert item.approved_attempt_number == 1
    assert item.thumbnail_source == "approved"


def test_right_click_already_approved_and_read_only_never_call_service(
    qapp, make_store, asset_factory, add_attempt, approve_asset, wait_until
):
    store = make_store((asset_factory("A", size=(8, 8)),))
    add_attempt(store, "A", number=1, model="test/model")
    add_attempt(store, "A", number=2, model="test/model")
    approve_asset(store, "A", 2)

    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = ProductionController(
        store, FakeProvider(), workspace=workspace, actor="Operator"
    )
    qapp.processEvents()
    approve_calls: list[tuple] = []

    def guard(*args, **kwargs):
        approve_calls.append((args, kwargs))
        raise AssertionError("approval service must not be called")

    controller.approval_service.approve = guard  # type: ignore[method-assign]
    strip = workspace.candidate_strip

    menu = strip.context_menu_for(2)
    approved_action = next(
        action
        for action in menu.actions()
        if action.objectName() == "candidateSetApprovedAction"
    )
    assert approved_action.isEnabled() is False
    approved_action.trigger()
    qapp.processEvents()
    assert controller.last_approval_dialog is None
    assert (
        ApprovalService(store).current_approval("original", "A").attempt_number == 2
    )
    assert approve_calls == []

    workspace.mutation_gate.set_read_only(True, "read-only")
    qapp.processEvents()
    menu = strip.context_menu_for(1)
    read_only_action = next(
        action
        for action in menu.actions()
        if action.objectName() == "candidateSetApprovedAction"
    )
    assert read_only_action.isEnabled() is False
    read_only_action.trigger()
    qapp.processEvents()
    assert controller.last_approval_dialog is None
    assert (
        ApprovalService(store).current_approval("original", "A").attempt_number == 2
    )
    assert approve_calls == []

    strip.select_attempt(1)
    wait_until(
        lambda: controller.viewer.metadata() is not None
        and controller.viewer.metadata().attempt_number == 1
    )
    assert workspace.selected_attempt_number == 1
    assert controller.viewer_stack.currentWidget() is controller.viewer


def test_selection_and_set_switch_sync_viewer(
    qapp, make_store, asset_factory, add_attempt, approve_asset, wait_until
):
    store = make_store(
        (
            asset_factory("A", order=10, title="Alpha"),
            asset_factory("B", order=20, title="Beta"),
        )
    )
    add_attempt(store, "A", number=1)
    add_attempt(store, "A", number=2)
    approve_asset(store, "A", 1)
    add_attempt(store, "B", number=1)

    workspace = ProductionWorkspace(store=store)
    controller = ProductionController(
        store, FakeProvider(), workspace=workspace, actor="Operator"
    )

    workspace.select_asset("A")
    wait_until(
        lambda: controller.viewer.metadata() is not None
        and controller.viewer.metadata().asset_id == "A"
        and controller.viewer.metadata().attempt_number == 1
    )
    assert workspace.candidate_strip.selected_attempt_number() == 1
    assert controller.viewer_stack.currentWidget() is controller.viewer

    workspace.select_asset("B")
    wait_until(
        lambda: controller.viewer.metadata() is not None
        and controller.viewer.metadata().asset_id == "B"
        and controller.viewer.metadata().attempt_number == 1
    )
    assert controller.viewer.attempt is not None
    assert controller.viewer.attempt.asset_id == "B"
    assert "B" in workspace.viewer_heading_label.text()

    workspace.select_asset("A")
    wait_until(
        lambda: controller.viewer.metadata() is not None
        and controller.viewer.metadata().asset_id == "A"
        and controller.viewer.metadata().attempt_number == 1
    )
    strip = workspace.candidate_strip
    assert workspace.selected_attempt_number == 1

    # Select candidate 2 so clicking candidate 1 emits a real selection change
    # while the comparison is on screen.
    strip.select_attempt(2)
    wait_until(
        lambda: controller.viewer.metadata() is not None
        and controller.viewer.metadata().asset_id == "A"
        and controller.viewer.metadata().attempt_number == 2
    )
    assert controller.open_comparison("A", 2) is True
    assert controller.viewer_stack.currentWidget() is controller.comparison
    strip.select_attempt(1)
    wait_until(
        lambda: controller.viewer.metadata() is not None
        and controller.viewer.metadata().attempt_number == 1
    )
    assert controller.viewer_stack.currentWidget() is controller.viewer
    assert controller.comparison.left_attempt is None
    assert workspace.selected_attempt_number == 1

    backup = SetService(store).create_empty("Backup")
    assert backup.set_id == "backup"
    add_attempt(store, "A", number=1, set_id="backup")

    workspace.select_asset("B")
    wait_until(
        lambda: controller.viewer.metadata() is not None
        and controller.viewer.metadata().asset_id == "B"
    )
    workspace.switch_set("backup")
    qapp.processEvents()
    assert workspace.active_set_id == "backup"
    assert workspace.selected_asset_id is None
    assert controller.viewer.attempt is None

    workspace.select_asset("A")
    wait_until(
        lambda: controller.viewer.attempt is not None
        and controller.viewer.attempt.set_id == "backup"
        and controller.viewer.metadata().attempt_number == 1
    )
    workspace.switch_set("original")
    wait_until(
        lambda: controller.viewer.attempt is not None
        and controller.viewer.attempt.set_id == "original"
        and controller.viewer.attempt.asset_id == "B"
    )
    workspace.switch_set("backup")
    qapp.processEvents()
    assert controller.viewer.attempt is not None
    assert controller.viewer.attempt.set_id == "backup"
    assert controller.viewer.attempt.asset_id == "A"
    assert controller.viewer.metadata().attempt_number == 1
    assert workspace.selected_asset_id == "A"
    assert workspace.selected_attempt_number == 1
