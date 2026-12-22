"""Tests for confirmed generation, model selection, dialogs, and controller flows."""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QProcess, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication

from assetgen.approval import ApprovalService
from assetgen.generation.service import AttemptRecorder
from assetgen.export import ValidationFinding
from assetgen.generation import (
    ModelCapabilities,
    ModelCatalog,
    ModelInfo,
    PreflightIssue,
    ProviderImage,
    ProviderResult,
)
from assetgen.generation.errors import (
    ProviderRefusal,
    ProviderResponseError,
    ProviderTransportError,
)
from assetgen.generation.preflight import PreflightResult
from assetgen.generation.service import GenerationService
from assetgen.project.inventory import InventoryService
from assetgen.project.settings import AppSettings
from assetgen.project.working import WorkingRepository
from assetgen.ui.production import viewer as viewer_module
from assetgen.ui.production.controller import ProductionController
from assetgen.ui.production.generation_dialog import GenerationDialog
from assetgen.ui.production.model_picker import ModelPicker, capability_summary
from assetgen.ui.production.workspace import ProductionWorkspace

BASE_CAPABILITIES = {
    "output_format": {"values": ["png", "jpeg", "webp"]},
    "background": {"values": ["auto", "transparent", "opaque"]},
    "aspect_ratio": {"values": ["1:1", "3:4", "16:9", "auto"]},
    "resolution": {"values": ["1K", "1.5K", "2K"]},
    "input_references": {"max": 10},
}


def _caps(*, remove=(), overrides=None):
    data = {k: v for k, v in BASE_CAPABILITIES.items() if k not in remove}
    if overrides:
        data.update(overrides)
    return ModelCapabilities.from_supported_parameters(data)


GOOD_MODEL = ModelInfo(
    id="test/good",
    name="Good Model",
    capabilities=_caps(),
    input_modalities=("text", "image"),
    output_modalities=("image",),
)
WARN_MODEL = ModelInfo(
    id="test/warn",
    name="Warn Model",
    capabilities=_caps(remove=("aspect_ratio",)),
    input_modalities=("text",),
    output_modalities=("image",),
)
BLOCK_MODEL = ModelInfo(
    id="test/block",
    name="Block Model",
    capabilities=_caps(
        overrides={"output_format": {"values": ["jpeg"]}},
    ),
    input_modalities=("text",),
    output_modalities=("image",),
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
    """Recording in-process provider with controllable blocking and errors."""

    def __init__(self, models=(GOOD_MODEL, WARN_MODEL, BLOCK_MODEL), result_factory=None):
        self.models = tuple(models)
        self.result_factory = result_factory or self.default_result
        self.list_calls = 0
        self.calls = []
        self.error: BaseException | None = None
        self.block = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    @staticmethod
    def default_result(request):
        return ProviderResult(
            images=(ProviderImage(_png(), "image/png"),),
            cost_usd=Decimal("0.0125"),
            elapsed_s=1.25,
        )

    def list_models(self):
        with self._lock:
            self.list_calls += 1
        return self.models

    def generate(self, request):
        with self._lock:
            self.calls.append(request)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.entered.set()
            if self.block:
                if not self.release.wait(5):
                    raise AssertionError("test did not release provider")
            if self.error is not None:
                raise self.error
            return self.result_factory(request)
        finally:
            with self._lock:
                self.active -= 1


class FailingCatalogProvider(FakeProvider):
    def list_models(self):
        with self._lock:
            self.list_calls += 1
        raise ProviderTransportError("catalog boom")


class FailOnceCatalogProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self._failed = False

    def list_models(self):
        if not self._failed:
            self._failed = True
            with self._lock:
                self.list_calls += 1
            raise ProviderTransportError("catalog boom")
        return super().list_models()


class BlockingCatalogProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.list_entered = threading.Event()
        self.list_release = threading.Event()

    def list_models(self):
        self.list_entered.set()
        if not self.list_release.wait(5):
            raise AssertionError("test did not release catalog provider")
        return super().list_models()


class ModalDriver:
    """Drive modal dialogs from a timer while the GUI event loop is nested."""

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
            except BaseException as exc:  # pragma: no cover - surfaced in run()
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


def choose_model(model_id="test/good"):
    def action(picker: ModelPicker):
        ok = picker.choose_model(model_id, acknowledge_warnings=True)
        assert ok, picker.incompatibility_label.text()

    return action


def confirm_generation(action=None):
    def handler(dialog: GenerationDialog):
        if action is not None:
            action(dialog)
        dialog.acknowledge_all_warnings()
        if dialog.missing_references:
            dialog.missing_reference_checkbox.setChecked(True)
        dialog.continue_button.click()
        assert dialog.stack.currentIndex() == 1
        dialog.confirm_button.click()

    return handler


def make_controller(store, provider, workspace=None, **kwargs):
    if workspace is None:
        workspace = ProductionWorkspace(store=store)
    return ProductionController(store, provider, workspace=workspace, **kwargs)


# ---------------------------------------------------------------------------
# Model picker
# ---------------------------------------------------------------------------


def test_model_picker_reads_catalog_once_search_modalities_capabilities_no_default(
    qapp, asset_factory
):
    provider = FakeProvider()
    catalog = ModelCatalog(provider)
    asset = asset_factory("A")
    picker = ModelPicker(catalog, asset=asset, prompt="Prompt", references=())

    assert provider.list_calls == 1
    assert picker.selected_model_id is None
    assert picker.selected_model is None
    assert not picker.choose_button.isEnabled()
    assert [model.id for model in picker.filtered_models] == [
        "test/good",
        "test/warn",
        "test/block",
    ]

    picker.set_search("warn")
    assert [model.id for model in picker.filtered_models] == ["test/warn"]
    picker.set_search("GOOD MODEL")
    assert [model.id for model in picker.filtered_models] == ["test/good"]
    picker.set_search("test/block")
    assert [model.id for model in picker.filtered_models] == ["test/block"]
    picker.set_search("does-not-exist")
    assert picker.filtered_models == ()
    assert not picker.choose_button.isEnabled()
    picker.set_search("")
    assert len(picker.filtered_models) == 3

    picker.preview_model("test/good")
    assert "text" in picker.input_modalities_label.text()
    assert "image" in picker.input_modalities_label.text()
    assert "image" in picker.output_modalities_label.text()
    summary = picker.capability_label.text()
    assert "output_format" in summary
    assert "png" in summary
    assert "background" in summary
    assert "compatible" not in summary.casefold()
    assert "4K" not in summary

    summary_text = capability_summary(GOOD_MODEL)
    assert "output_format" in summary_text and "png" in summary_text
    assert "4K" not in summary_text
    assert "compatible" not in summary_text.casefold()

    # The catalog is session-scoped: another picker does not refetch.
    second = ModelPicker(catalog, asset=asset, prompt="Prompt", references=())
    assert provider.list_calls == 1
    assert second.selected_model_id is None


def test_model_picker_blocks_keep_previous_and_warning_requires_ack(
    qapp, asset_factory
):
    provider = FakeProvider()
    picker = ModelPicker(
        ModelCatalog(provider),
        asset=asset_factory("A"),
        prompt="Prompt",
        references=(),
    )
    assert picker.choose_model("test/good") is True
    assert picker.selected_model_id == "test/good"

    assert picker.choose_model("test/block") is False
    assert picker.selected_model_id == "test/good"
    assert picker.rejected_model_id == "test/block"
    assert "does not support PNG" in picker.incompatibility_label.text()
    assert picker.last_block_messages

    # Warning-only model remains available after explicit acknowledgement.
    assert picker.choose_model("test/warn") is False
    assert picker.selected_model_id == "test/good"
    assert picker.pending_model_id == "test/warn"
    assert "aspect_ratio" in picker.warnings_label.text()
    assert not picker.choose_button.isEnabled()
    picker.warning_checkbox.setChecked(True)
    assert picker.choose_button.isEnabled()
    assert picker.confirm_pending_choice() is True
    assert picker.selected_model_id == "test/warn"
    assert picker.pending_model_id is None
    assert "aspect_ratio_omitted" in picker.acknowledged_warning_codes

    # External explicit acknowledgement also accepts warnings.
    assert picker.choose_model("test/good") is True
    assert picker.choose_model("test/warn", acknowledge_warnings=True) is True
    assert picker.selected_model_id == "test/warn"


# ---------------------------------------------------------------------------
# Generation dialog details
# ---------------------------------------------------------------------------


def test_generation_dialog_preflight_sheet_missing_refs_warnings_and_blocks(
    qapp, make_store, asset_factory, tmp_path
):
    store = make_store(
        (
            asset_factory("A", references=("REF-1",)),
            asset_factory("REF-1", order=20),
        )
    )
    provider = FakeProvider()
    service = GenerationService(store, provider)
    prepared = service.prepare("original", "A", WARN_MODEL)
    assert prepared.blocks == ()
    assert {warning.code for warning in prepared.warnings} == {
        "aspect_ratio_omitted",
        "missing_references",
    }

    callback_calls = []
    dialog = GenerationDialog(
        confirm_callback=lambda prepared_arg: callback_calls.append(prepared_arg)
    )
    dialog.prepare(prepared)

    assert "test/warn" in dialog.model_label.text()
    assert dialog.prompt_view.toPlainText() == prepared.prompt
    output_text = dialog.output_request_label.text()
    assert "8x8" in output_text
    assert "1:1" in output_text
    assert "opaque" in output_text
    assert "png" in output_text
    assert "assets/A.png" in output_text
    assert "n = 1" in output_text
    assert "None" in dialog.attached_references_label.text()
    assert "REF-1" in dialog.missing_references_label.text()
    assert "may cost money" in dialog.paid_notice_label.text().casefold()
    assert len(dialog.warning_checkboxes) == 2
    assert "aspect_ratio_omitted" in dialog.warnings_label.text()
    assert "missing_references" in dialog.warnings_label.text()
    assert not dialog.continue_button.isEnabled()
    assert dialog.cancel_button.isDefault()
    assert not dialog.missing_reference_checkbox.isChecked()
    assert callback_calls == []

    for checkbox in dialog.warning_checkboxes:
        checkbox.setChecked(True)
    assert not dialog.continue_button.isEnabled()
    dialog.missing_reference_checkbox.setChecked(True)
    assert dialog.continue_button.isEnabled()
    assert dialog.can_confirm is True

    dialog.continue_button.click()
    assert dialog.stack.currentIndex() == 1
    assert "aspect_ratio_omitted" in dialog.confirm_warnings_label.text()
    assert "missing_references" in dialog.confirm_warnings_label.text()
    assert "may cost money" in dialog.confirm_paid_notice_label.text().casefold()
    assert "REF-1" in dialog.confirm_missing_label.text()
    dialog.reject()
    assert dialog.confirmation is None
    assert callback_calls == []

    # Hard blocks disable confirmation completely.
    blocked_preflight = replace(
        prepared.preflight,
        blocks=(
            PreflightIssue(
                code="background_unavailable",
                message="Selected model does not support transparent backgrounds.",
            ),
        ),
    )
    blocked_prepared = replace(prepared, preflight=blocked_preflight)
    blocked_dialog = GenerationDialog(confirm_callback=lambda p: callback_calls.append(p))
    blocked_dialog.prepare(blocked_prepared)
    assert "background_unavailable" in blocked_dialog.blocks_label.text()
    assert not blocked_dialog.continue_button.isEnabled()
    assert blocked_dialog.can_confirm is False
    blocked_dialog.acknowledge_all_warnings()
    if blocked_dialog.missing_references:
        blocked_dialog.missing_reference_checkbox.setChecked(True)
    blocked_dialog.continue_button.click()
    assert blocked_dialog.stack.currentIndex() == 0
    assert not blocked_dialog.confirm_button.isEnabled()
    blocked_dialog.reject()
    assert blocked_dialog.confirmation is None


# ---------------------------------------------------------------------------
# Controller: no call before choices, stale rejection, success/comparison
# ---------------------------------------------------------------------------


def test_controller_no_paid_call_before_model_choice_and_confirmation(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("A"),))
    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)

    assert controller.chosen_model_id is None
    assert provider.list_calls == 0
    assert provider.calls == []

    seen_dialogs = []
    driver = ModalDriver(qapp)
    driver.on(ModelPicker, lambda picker: picker.reject())
    submitted = driver.run(lambda: controller.request_generate("A"))
    assert submitted is False
    assert provider.calls == []
    assert controller.chosen_model_id is None
    assert controller.last_prepared is None
    assert AttemptRecorder(store).list("original", "A") == ()

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    driver.on(
        GenerationDialog,
        lambda dialog: (seen_dialogs.append(dialog), dialog.reject()),
    )
    submitted = driver.run(lambda: controller.request_generate("A"))
    assert submitted is False
    assert provider.calls == []
    assert controller.chosen_model_id == "test/good"
    assert len(seen_dialogs) == 1
    assert seen_dialogs[0].confirmation is None
    assert AttemptRecorder(store).list("original", "A") == ()
    assert not controller.is_generating


def test_controller_incompatible_model_keeps_previous_and_stale_confirmation_no_paid_call(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("A"),))
    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    driver.on(GenerationDialog, confirm_generation())
    assert driver.run(lambda: controller.request_generate("A")) is True
    wait_until(lambda: not controller.is_generating and controller.last_record is not None)
    assert controller.chosen_model_id == "test/good"

    pickers = []
    driver = ModalDriver(qapp)
    def retain_previous(picker):
        pickers.append(picker)
        assert picker.selected_model_id == "test/good"
        assert picker.choose_model("test/block") is False
        assert picker.selected_model_id == "test/good"
        assert "does not support PNG" in picker.incompatibility_label.text()
        picker.reject()

    driver.on(ModelPicker, retain_previous)
    assert driver.run(lambda: controller.open_model_picker("A")) is None
    assert controller.chosen_model_id == "test/good"
    assert len(pickers) == 1

    # Stale confirmation is rejected in the dialog without a paid call.
    dialogs = []
    stale_path = store.paths.inventory

    def stale_action(dialog):
        dialogs.append(dialog)
        WorkingRepository(store).save_prompt_override(
            "original", "A", "Changed prompt while dialog was open"
        )

    # Fresh store/controller to avoid the previous successful attempt.
    store2 = make_store((asset_factory("B"),))
    provider2 = FakeProvider()
    workspace2 = ProductionWorkspace(store=store2)
    workspace2.select_asset("B")
    controller2 = make_controller(store2, provider2, workspace=workspace2)
    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    driver.on(
        GenerationDialog,
        confirm_generation(action=lambda dialog: (
            dialogs.append(dialog),
            WorkingRepository(store2).save_prompt_override(
                "original", "B", "Changed prompt while dialog was open"
            ),
        )),
    )
    submitted = driver.run(lambda: controller2.request_generate("B"))
    assert submitted is False
    assert provider2.calls == []
    assert AttemptRecorder(store2).list("original", "B") == ()
    assert len(dialogs) == 1
    assert dialogs[0].confirmation is None
    assert dialogs[0].error_text is not None
    assert "stale" in dialogs[0].error_text.lower()
    assert controller2.last_error is not None
    assert "stale" in controller2.last_error.lower()
    assert not controller2.is_generating


def test_controller_confirmed_generation_selects_attempt_offers_comparison_and_filmstrip(
    qapp, make_store, asset_factory, add_attempt, approve_asset, wait_until
):
    store = make_store((asset_factory("A"),))
    attempt1 = add_attempt(store, "A", number=1)
    approve_asset(store, "A", 1)

    primary = _png((32, 24), (220, 20, 20, 255))
    second = _webp((16, 16), (20, 220, 20, 255))
    third = _png((24, 24), (20, 20, 220, 255))

    def result_factory(request):
        return ProviderResult(
            images=(
                ProviderImage(primary, "image/png"),
                ProviderImage(second, "image/webp"),
                ProviderImage(third, "image/png"),
            ),
            cost_usd=Decimal("0.0250"),
            elapsed_s=1.75,
        )

    provider = FakeProvider(result_factory=result_factory)
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    driver.on(GenerationDialog, confirm_generation())
    # Trigger via the Task 16 workspace signal path; the modal driver must own
    # the trigger loop because the picker and confirmation dialogs nest exec().
    driver.run(lambda: workspace.generate_action.trigger())
    wait_until(lambda: controller.last_record is not None, timeout=5)
    assert controller.last_record.attempt_number == 2
    assert len(provider.calls) == 1
    assert provider.calls[0].n == 1

    assert workspace.selected_asset_id == "A"
    assert workspace.selected_attempt_number == 2
    assert controller.last_record.attempt_number == 2
    assert controller.viewer.image_index == 0
    wait_until(
        lambda: controller.viewer.canvas.has_image
        and controller.viewer.canvas.image_path.endswith("01.png")
    )
    meta = controller.viewer.metadata()
    assert meta.model == "test/good"
    assert meta.attempt_number == 2
    assert (meta.width, meta.height) == (32, 24)
    assert meta.cost_text == "known ($0.0250)"
    assert meta.timestamp == controller.last_record.completed_at
    assert "1.75" in controller.viewer.metadata_labels["Elapsed"].text()
    assert "32x24" in controller.viewer.metadata_labels["Actual dimensions"].text()
    assert "None" in controller.viewer.metadata_labels["Attached references"].text()
    assert "None" in controller.viewer.metadata_labels["Missing references"].text()

    # The generated attempt is selected; Compare offers the approved baseline.
    assert workspace.compare_action.isEnabled()
    workspace.compare_action.trigger()
    qapp.processEvents()
    assert controller.viewer_stack.currentWidget() is controller.comparison

    comparison = controller.comparison
    assert comparison.left_attempt is not None
    assert comparison.left_attempt.attempt_number == 1
    assert comparison.right_attempt is not None
    assert comparison.right_attempt.attempt_number == 2
    assert comparison.filmstrip.count() == 4
    items = [
        (item.attempt_number, item.image_index, item.filename)
        for item in comparison.filmstrip_items
    ]
    assert (1, 0, "01.png") in items
    assert (2, 0, "01.png") in items
    assert (2, 1, "02.webp") in items
    assert (2, 2, "03.png") in items
    row = next(
        row
        for row, item in enumerate(comparison.filmstrip_items)
        if item.attempt_number == 2 and item.image_index == 1
    )
    comparison.select_filmstrip_index(row)
    assert comparison.selected_image_index(2) == 1
    candidate = comparison.approval_candidate()
    assert candidate.attempt_number == 2
    assert candidate.primary_image_index == 0
    assert candidate.primary_image_filename == "01.png"
    assert attempt1.primary_image_filename == "01.png"

    attempt2 = AttemptRecorder(store).get("original", "A", 2)
    assert [image.filename for image in attempt2.images] == [
        "01.png",
        "02.webp",
        "03.png",
    ]
    assert attempt2.images[0].sha256 == hashlib.sha256(primary).hexdigest()


def test_selected_attempt_has_no_stale_compare_offer_button_and_compare_uses_approved_baseline(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("A"),))
    add_attempt(store, "A", number=1)
    add_attempt(store, "A", number=2)
    approve_asset(store, "A", 1)

    workspace = ProductionWorkspace(store=store)
    controller = make_controller(store, FakeProvider(), workspace=workspace)
    workspace.select_asset("A")
    workspace.select_attempt(2)
    qapp.processEvents()

    from PySide6.QtWidgets import QPushButton

    button_texts = [
        button.text()
        for button in controller.center_panel.findChildren(QPushButton)
    ]
    assert not any("Compare attempt" in text for text in button_texts)

    assert workspace.compare_action.isEnabled()
    workspace.compare_action.trigger()
    qapp.processEvents()
    assert controller.viewer_stack.currentWidget() is controller.comparison
    assert controller.comparison.left_attempt is not None
    assert controller.comparison.left_attempt.attempt_number == 1
    assert controller.comparison.right_attempt is not None
    assert controller.comparison.right_attempt.attempt_number == 2

    # Selecting a candidate leaves the comparison; the status row must not
    # keep claiming that a comparison is still on screen.
    workspace.candidate_strip.select_attempt(1)
    qapp.processEvents()
    assert controller.viewer_stack.currentWidget() is controller.viewer
    assert not controller.status_text.startswith("Comparing attempt")


# ---------------------------------------------------------------------------
# Controller: errors/retry display
# ---------------------------------------------------------------------------


def test_controller_provider_refusal_shown_verbatim_and_retry_requires_confirmation(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("A"),))
    refusal = ProviderRefusal(400, "Moderation: explicit content blocked by provider")
    provider = FakeProvider()
    provider.error = refusal
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace, actor="Reviewer")

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    driver.on(GenerationDialog, confirm_generation())
    assert driver.run(lambda: controller.request_generate("A")) is True
    wait_until(lambda: controller.last_error is not None, timeout=5)

    assert len(provider.calls) == 1
    assert controller.last_error == str(refusal)
    assert "Moderation: explicit content blocked by provider" in controller.last_error
    assert controller.error_label.text() == str(refusal)
    assert not controller.is_generating
    assert AttemptRecorder(store).list("original", "A") == ()
    assert workspace.details.generate_button.isEnabled()
    assert workspace.generate_action.isEnabled()

    # No automatic second paid call.
    deadline = time.monotonic() + 0.15
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert len(provider.calls) == 1

    # Retrying requires another explicit confirmation.
    provider.error = None
    dialogs = []
    driver = ModalDriver(qapp)
    driver.on(GenerationDialog, confirm_generation(action=dialogs.append))
    assert driver.run(lambda: controller.request_generate("A")) is True
    assert len(dialogs) == 1
    wait_until(lambda: controller.last_record is not None and not controller.is_generating)
    assert len(provider.calls) == 2
    # The refused call reserved attempt number 1 as an incomplete diagnostic;
    # the successful retry is monotonic attempt 2.
    assert controller.last_record.attempt_number == 2
    assert controller.last_error is None
    assert controller.error_label.text() == ""


@pytest.mark.parametrize(
    "error",
    [
        ProviderTransportError(
            "connection reset after bounded retries", attempts=3, status_code=503
        ),
        ProviderResponseError("provider returned malformed image data"),
    ],
)
def test_controller_transport_and_typed_errors_are_shown_and_controls_reenable(
    qapp, make_store, asset_factory, wait_until, error
):
    store = make_store((asset_factory("A"),))
    provider = FakeProvider()
    provider.error = error
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    driver.on(GenerationDialog, confirm_generation())
    assert driver.run(lambda: controller.request_generate("A")) is True
    wait_until(lambda: controller.last_error is not None, timeout=5)

    assert len(provider.calls) == 1
    assert controller.last_error == str(error)
    assert controller.error_label.text() == str(error)
    assert not controller.is_generating
    assert workspace.details.generate_button.isEnabled()
    assert workspace.generate_action.isEnabled()
    assert AttemptRecorder(store).list("original", "A") == ()

    deadline = time.monotonic() + 0.1
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert len(provider.calls) == 1


# ---------------------------------------------------------------------------
# Controller: concurrency, queue cancellation, hiding is not cancelling
# ---------------------------------------------------------------------------


def test_controller_no_double_submission_queued_cancel_and_hide_not_cancel(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("A", order=10), asset_factory("B", order=20)))
    provider = FakeProvider()
    provider.block = True
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    driver.on(GenerationDialog, confirm_generation())
    assert driver.run(lambda: controller.request_generate("A")) is True
    wait_until(provider.entered.is_set, timeout=5)
    assert len(provider.calls) == 1
    assert controller.is_generating
    assert controller.running_generation_count == 1
    running_job = controller.generation_job_ids()[0]

    # Same asset cannot be submitted twice concurrently.
    assert controller.request_generate("A") is False
    assert len(provider.calls) == 1
    assert "already" in (controller.last_error or "").lower()
    assert controller.job_controller.is_running(running_job)
    assert not controller.cancel_queued_generation("A")

    # Hiding a running job never claims cancellation.
    controller.hide_generation_status()
    assert controller.is_generating
    assert controller.running_generation_count == 1
    assert not controller.cancel_queued_generation("A")
    assert controller.job_controller.is_running(running_job)

    # A different asset queues sequentially and can be cancelled before start.
    workspace.select_asset("B")
    driver = ModalDriver(qapp)
    driver.on(GenerationDialog, confirm_generation())
    assert driver.run(lambda: controller.request_generate("B")) is True
    assert len(provider.calls) == 1
    assert controller.queued_generation_count == 1
    assert controller.cancel_queued_generation("B") is True
    assert controller.queued_generation_count == 0

    provider.release.set()
    wait_until(lambda: controller.last_record is not None and not controller.is_generating)
    assert len(provider.calls) == 1
    assert controller.last_record.asset_id == "A"
    assert AttemptRecorder(store).list("original", "A")[0].attempt_number == 1
    assert AttemptRecorder(store).list("original", "B") == ()


def test_workspace_cancel_queued_generation_action_cancels_only_queued_calls(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("A", order=10), asset_factory("B", order=20)))
    provider = FakeProvider()
    provider.block = True
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)
    assert not workspace.cancel_queued_action.isEnabled()

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    driver.on(GenerationDialog, confirm_generation())
    assert driver.run(lambda: controller.request_generate("A")) is True
    wait_until(provider.entered.is_set, timeout=5)
    assert controller.running_generation_count == 1
    assert not workspace.cancel_queued_action.isEnabled()

    workspace.select_asset("B")
    driver = ModalDriver(qapp)
    driver.on(GenerationDialog, confirm_generation())
    assert driver.run(lambda: controller.request_generate("B")) is True
    assert controller.queued_generation_count == 1
    assert workspace.cancel_queued_action.isEnabled()
    assert "Cancel queued (1)" in workspace.cancel_queued_action.text()
    assert workspace.cancel_queued_action.property("mutating") is True

    # Read-only disables cancellation; restoring writability restores the queue action.
    workspace.mutation_gate.set_read_only(True, "Another window holds the lock")
    qapp.processEvents()
    assert not workspace.cancel_queued_action.isEnabled()
    workspace.mutation_gate.set_read_only(False)
    qapp.processEvents()
    assert workspace.cancel_queued_action.isEnabled()

    workspace.cancel_queued_action.trigger()
    qapp.processEvents()
    assert controller.queued_generation_count == 0
    assert not workspace.cancel_queued_action.isEnabled()
    assert "Cancel queued" == workspace.cancel_queued_action.text()
    assert "cancelled" in (controller.status_text or "").lower()

    provider.release.set()
    wait_until(
        lambda: controller.last_record is not None and not controller.is_generating
    )
    assert controller.last_record.asset_id == "A"
    assert AttemptRecorder(store).list("original", "B") == ()


# ---------------------------------------------------------------------------
# Controller: alpha backgrounds and safe external viewer launch
# ---------------------------------------------------------------------------


def test_controller_alpha_backgrounds_and_external_viewer_launch_is_safe(
    qapp, make_store, asset_factory, add_attempt, wait_until, tmp_path, monkeypatch
):
    store = make_store((asset_factory("A"),))
    add_attempt(store, "A", number=1)
    settings = AppSettings(tmp_path / "settings.json", viewer="/usr/bin/desktop-viewer")
    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store, settings=settings)
    workspace.select_asset("A")
    controller = make_controller(
        store, provider, workspace=workspace, settings=settings
    )
    wait_until(lambda: controller.viewer.selected_image_path is not None)
    wait_until(lambda: controller.viewer.canvas.has_image)

    for mode in ("light", "dark", "checkerboard"):
        controller.set_viewer_background(mode)
        assert controller.viewer.canvas.background_mode == mode
        assert all(
            canvas.background_mode == mode for canvas in controller.comparison.canvases()
        )
    controller.set_viewer_background("custom", "#336699")
    assert controller.viewer.canvas.background_mode == "custom"
    assert controller.viewer.canvas.custom_background_color.name() == "#336699"
    assert all(
        canvas.custom_background_color.name() == "#336699"
        for canvas in controller.comparison.canvases()
    )

    starts = []
    opens = []

    def fake_start(program, args, *extra):
        starts.append((program, list(args)))
        return True

    def fake_open(url):
        opens.append(url)
        return True

    monkeypatch.setattr(
        viewer_module.QProcess, "startDetached", staticmethod(fake_start)
    )
    monkeypatch.setattr(
        viewer_module.QDesktopServices, "openUrl", staticmethod(fake_open)
    )

    expected_path = controller.viewer.selected_image_path
    assert expected_path is not None
    assert expected_path.name == "01.png"
    controller.viewer.open_externally_button.click()
    qapp.processEvents()
    assert starts == [("/usr/bin/desktop-viewer", [str(expected_path)])]
    assert opens == []

    # Shell metacharacters stay in the program path; no shell receives them.
    marker = tmp_path / "pwned"
    settings.viewer = f"/usr/bin/viewer; touch {marker}"
    starts.clear()
    assert controller.open_externally() is True
    assert starts == [(settings.viewer, [str(expected_path)])]
    assert not marker.exists()

    # Without a configured viewer, the desktop opens the file URL.
    settings.viewer = None
    starts.clear()
    assert controller.open_externally() is True
    assert starts == []
    assert opens == [QUrl.fromLocalFile(str(expected_path))]
    assert controller.open_externally(tmp_path / "missing.png") is False


def test_controller_mutations_refused_when_workspace_read_only(
    qapp, make_store, asset_factory, add_attempt, wait_until
):
    store = make_store((asset_factory("A"),))
    add_attempt(store, "A", number=1)
    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)
    wait_until(lambda: controller.viewer.canvas.has_image)

    workspace.mutation_gate.set_read_only(True, "Project is read-only for this test")
    assert workspace.read_only
    assert controller.request_generate("A") is False
    assert controller.request_approval("A", 1) is False
    assert provider.calls == []
    assert ApprovalService(store).current_approval("original", "A") is None

    workspace.mutation_gate.set_read_only(False)
    assert not workspace.read_only
    assert workspace.details.generate_button.isEnabled()


def test_controller_asset_switch_exits_and_clears_stale_comparison(
    qapp, make_store, asset_factory, add_attempt, wait_until
):
    store = make_store(
        (
            asset_factory("A", order=10),
            asset_factory("B", order=20),
            asset_factory("C", order=30),
        )
    )
    add_attempt(store, "A", number=1)
    add_attempt(store, "A", number=2)
    add_attempt(store, "C", number=1)
    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)
    wait_until(lambda: controller.viewer.canvas.has_image)

    assert controller.open_comparison("A", 2) is True
    assert controller.viewer_stack.currentWidget() is controller.comparison
    wait_until(
        lambda: controller.comparison.left_canvas.has_image
        and controller.comparison.right_canvas.has_image
    )
    assert controller.comparison.filmstrip.count() == 2

    # B has no attempts: stale A comparison must disappear and B's viewer win.
    workspace.select_asset("B")
    qapp.processEvents()
    assert workspace.selected_asset_id == "B"
    assert controller.viewer_stack.currentWidget() is controller.viewer
    assert controller.comparison.left_attempt is None
    assert controller.comparison.right_attempt is None
    assert controller.comparison.filmstrip.count() == 0
    assert all(canvas.image_path is None for canvas in controller.comparison.canvases())
    assert controller.viewer.attempt is None
    assert controller.viewer.filmstrip.count() == 0

    # C has one attempt (no comparison baseline): viewer shows it, not Compare.
    workspace.select_asset("C")
    qapp.processEvents()
    wait_until(lambda: controller.viewer.canvas.has_image)
    assert controller.viewer_stack.currentWidget() is controller.viewer
    assert controller.viewer.attempt is not None
    assert controller.viewer.attempt.asset_id == "C"
    assert controller.comparison.filmstrip.count() == 0


def test_controller_hides_workspace_empty_label_after_set_switch_without_selection(
    qapp, make_store, asset_factory, add_attempt
):
    from assetgen.sets import SetService

    store = make_store((asset_factory("A"),))
    add_attempt(store, "A", number=1)
    workspace = ProductionWorkspace(store=store)
    workspace.show()
    qapp.processEvents()
    workspace.select_asset("A")
    controller = make_controller(store, FakeProvider(), workspace=workspace)
    qapp.processEvents()
    assert workspace.viewer_empty_label.isHidden()
    assert controller.selected_image is None

    SetService(store).create_empty("Empty")
    assert workspace.switch_set("empty") is True
    qapp.processEvents()
    assert workspace.selected_asset_id is None
    assert workspace.viewer_empty_label.isVisible() is False
    assert controller.selected_image is None
    controller.dispose()
    workspace.close()


def test_visible_workspace_choose_model_action_reopens_picker_after_choice(
    qapp, make_store, asset_factory
):
    store = make_store((asset_factory("A"),))
    provider = FakeProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    chosen = driver.run(lambda: controller.open_model_picker("A"))
    assert chosen is not None
    assert chosen.id == "test/good"
    assert controller.chosen_model_id == "test/good"
    assert provider.list_calls == 1

    action = next(
        candidate
        for candidate in workspace.production_menu.actions()
        if candidate.objectName() == "chooseModelAction"
    )
    assert action in workspace.toolbar.actions()
    assert action.isEnabled()
    assert "model" in action.text().casefold()

    seen: list[ModelPicker] = []

    def pick_another(picker: ModelPicker):
        seen.append(picker)
        assert picker.selected_model_id == "test/good"
        assert picker.choose_model("test/warn", acknowledge_warnings=True) is True

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, pick_another)
    driver.run(lambda: action.trigger())
    assert len(seen) == 1
    assert controller.chosen_model_id == "test/warn"
    assert provider.list_calls == 1


def test_open_model_picker_surfaces_provider_error_instead_of_silent_failure(
    qapp, make_store, asset_factory
):
    store = make_store((asset_factory("A"),))
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, FailingCatalogProvider(), workspace=workspace)
    assert controller.open_model_picker("A") is None
    assert controller.last_error is not None
    assert "catalog boom" in controller.last_error
    assert not controller.error_label.isHidden()
    assert "unavailable" in controller.status_text.lower()


def test_successful_model_pick_clears_previous_catalog_error(
    qapp, make_store, asset_factory
):
    store = make_store((asset_factory("A"),))
    provider = FailOnceCatalogProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)
    assert controller.open_model_picker("A") is None
    assert controller.last_error is not None
    assert not controller.error_label.isHidden()

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose_model("test/good"))
    chosen = driver.run(lambda: controller.open_model_picker("A"))
    assert chosen is not None
    assert chosen.id == "test/good"
    assert controller.last_error is None
    assert controller.error_label.isHidden()
    assert controller.error_label.text() == ""


def test_choose_model_action_surfaces_missing_api_key_error(qapp, tmp_path):
    from assetgen.project.settings import AppSettings
    from assetgen.project.secrets import CredentialService
    from assetgen.ui.launcher import ProjectLauncher

    settings = AppSettings.load(tmp_path / "settings.json")
    credentials = CredentialService(env={}, keyring_backend=None)
    launcher = ProjectLauncher(settings, credentials=credentials)
    window = launcher.window
    try:
        launcher.create_project(tmp_path / "MissingKey.assetgen", "MissingKey")
        controller = window.production_controller
        assert controller is not None
        action = controller.choose_model_action
        action.trigger()
        qapp.processEvents()
        assert controller.last_error is not None
        assert "No OpenRouter API key configured" in controller.last_error
        assert "Settings" in controller.last_error
        assert not controller.error_label.isHidden()
        assert "unavailable" in controller.status_text.lower()
        assert action.isEnabled()
    finally:
        launcher.close_project()
        window.close()


def test_choose_model_action_loads_catalog_in_background_and_opens_picker(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("A"),))
    provider = BlockingCatalogProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)
    seen: list[ModelPicker] = []

    def choose(picker: ModelPicker):
        seen.append(picker)
        assert picker.choose_model("test/good") is True

    action = next(
        candidate
        for candidate in workspace.production_menu.actions()
        if candidate.objectName() == "chooseModelAction"
    )
    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose)
    driver.timer.start()
    try:
        action.trigger()
        assert controller.status_text == "Loading model catalog…"
        assert not action.isEnabled()
        assert provider.list_entered.wait(2)
        provider.list_release.set()
        wait_until(lambda: controller.chosen_model_id == "test/good", timeout=5.0)
    finally:
        driver.timer.stop()
        qapp.processEvents()
    if driver.error is not None:
        raise driver.error
    assert len(seen) == 1
    assert provider.list_calls == 1
    assert action.isEnabled()


def test_stale_catalog_result_after_dispose_or_invalidate_is_ignored(
    qapp, make_store, asset_factory
):
    from PySide6.QtWidgets import QApplication

    for action_name in ("dispose", "invalidate"):
        store = make_store((asset_factory("A"),))
        provider = BlockingCatalogProvider()
        workspace = ProductionWorkspace(store=store)
        workspace.select_asset("A")
        controller = make_controller(store, provider, workspace=workspace)
        assert controller.request_model_picker("A") is True
        assert provider.list_entered.wait(2)
        if action_name == "dispose":
            controller.dispose()
        else:
            controller.invalidate_provider()
        provider.list_release.set()
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert QApplication.activeModalWidget() is None
        assert controller._model_picker_pending is None


def test_generate_during_pending_catalog_load_does_not_open_second_picker(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("A"),))
    provider = BlockingCatalogProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)
    assert controller.request_model_picker("A") is True
    assert provider.list_entered.wait(2)
    seen: list[ModelPicker] = []

    def choose(picker: ModelPicker):
        seen.append(picker)
        assert picker.choose_model("test/good") is True

    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose)
    driver.timer.start()
    try:
        assert controller.open_model_picker("A") is None
        assert controller.request_generate("A") is False
        assert controller.status_text == "Model catalog is already loading."
        assert provider.list_calls == 0
        assert controller.chosen_model_id is None
        provider.list_release.set()
        wait_until(lambda: controller.chosen_model_id == "test/good", timeout=5.0)
    finally:
        provider.list_release.set()
        driver.timer.stop()
        qapp.processEvents()
    if driver.error is not None:
        raise driver.error
    assert len(seen) == 1
    assert provider.list_calls == 1


def test_dispose_with_window_parented_catalog_job_cleans_up_without_restore_error(
    qapp, make_store, asset_factory, caplog
):
    import logging

    from PySide6.QtCore import QEvent, QObject
    from shiboken6 import isValid

    store = make_store((asset_factory("A"),))
    provider = BlockingCatalogProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    window = QObject()
    controller = ProductionController(
        store, provider, workspace=workspace, window=window
    )
    assert controller.request_model_picker("A") is True
    assert provider.list_entered.wait(2)
    catalog_jobs = controller._catalog_jobs
    assert catalog_jobs.parent() is window

    with caplog.at_level(logging.ERROR, logger="assetgen.ui.workers"):
        controller.dispose()
        qapp.processEvents()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
        provider.list_release.set()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            time.sleep(0.01)
            if not isValid(catalog_jobs):
                break

    assert not [
        record
        for record in caplog.records
        if "job success callback failed" in record.getMessage()
    ]
    assert qapp.activeModalWidget() is None
    assert not isValid(catalog_jobs)
