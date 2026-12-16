"""Close-during-generation handshake and restart/reopen duplicate-call tests."""

from __future__ import annotations

import threading
from decimal import Decimal
from io import BytesIO

from PIL import Image
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from assetgen.formats.inventory import write_inventory
from assetgen.generation import (
    ModelCapabilities,
    ModelInfo,
    ProviderImage,
    ProviderResult,
)
from assetgen.generation.service import AttemptRecorder
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from pathlib import PurePosixPath
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.ui.main_window import CloseDuringJobDialog, MainWindow
from assetgen.ui.production.controller import ProductionController
from assetgen.ui.production.generation_dialog import GenerationDialog
from assetgen.ui.production.model_picker import ModelPicker
from assetgen.ui.production.workspace import ProductionWorkspace

MODEL = ModelInfo(
    id="test/model",
    name="Test Model",
    capabilities=ModelCapabilities.from_supported_parameters(
        {
            "output_format": {"values": ["png"]},
            "background": {"values": ["auto", "transparent", "opaque"]},
            "aspect_ratio": {"values": ["1:1", "auto"]},
            "input_references": {"max": 4},
        }
    ),
)


def _png(size=(8, 8), color=(200, 50, 50, 255)) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


class BlockingProvider:
    def __init__(self):
        self.models = (MODEL,)
        self.list_calls = 0
        self.calls = []
        self.block = True
        self.entered = threading.Event()
        self.release = threading.Event()
        self.cost = Decimal("0.0125")

    def list_models(self):
        self.list_calls += 1
        return self.models

    def generate(self, request):
        self.calls.append(request)
        self.entered.set()
        if self.block:
            if not self.release.wait(5):
                raise AssertionError("test did not release provider")
        return ProviderResult(
            images=(ProviderImage(_png(), "image/png"),),
            cost_usd=self.cost,
            elapsed_s=1.0,
        )


class ModalDriver:
    def __init__(self, qapp):
        self.qapp = qapp
        self.timer = QTimer()
        self.timer.setInterval(4)
        self.timer.timeout.connect(self._poll)
        self._handlers = []
        self._seen = []
        self.error = None

    def on(self, widget_type, handler):
        self._handlers.append((widget_type, handler))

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


def _start_blocked_generation(qapp, tmp_path, store_root_name="CloseDemo"):
    store = ProjectStore.create(tmp_path / f"{store_root_name}.assetgen", "Close Demo")
    asset = AssetDefinition(
        id="A",
        title="A title",
        kind="sprite",
        order=1,
        generate=True,
        output=OutputSpec(
            size=(8, 8),
            aspect=(1, 1),
            alpha=Alpha.OPAQUE,
            format=ImageFormat.PNG,
            destination=PurePosixPath("assets/A.png"),
        ),
        prompt="Prompt for A",
    )
    store.paths.inventory.write_text(write_inventory((asset,)), encoding="utf-8")
    provider = BlockingProvider()
    settings = AppSettings(tmp_path / f"{store_root_name}-settings.json")
    credentials = CredentialService(env={}, keyring_backend=None)
    window = MainWindow(settings=settings, credentials=credentials)
    workspace = ProductionWorkspace(
        store=store,
        settings=settings,
        mutation_gate=window.mutation_gate,
    )
    workspace.select_asset("A")
    controller = ProductionController(
        store, provider, workspace=workspace, window=window, settings=settings
    )
    assert controller.job_controller is window.job_controller
    driver = ModalDriver(qapp)
    driver.on(ModelPicker, lambda picker: picker.choose_model("test/model"))
    driver.on(
        GenerationDialog,
        lambda dialog: (
            dialog.acknowledge_all_warnings(),
            dialog.continue_button.click(),
            dialog.confirm_button.click(),
        ),
    )
    assert driver.run(lambda: controller.request_generate("A")) is True
    deadline = 5.0
    import time

    end = time.monotonic() + deadline
    while time.monotonic() < end and not provider.entered.is_set():
        qapp.processEvents()
        time.sleep(0.01)
    assert provider.entered.is_set()
    return store, provider, window, workspace, controller


def test_close_waits_for_running_generation(qapp, tmp_path, wait_until):
    store, provider, window, workspace, controller = _start_blocked_generation(
        qapp, tmp_path
    )
    window.show()
    qapp.processEvents()
    assert window.job_controller.active_count >= 1
    assert controller.is_generating
    assert AttemptRecorder(store).list("original", "A") == ()

    window.close()
    qapp.processEvents()
    dialog = window.close_confirmation_dialog
    assert isinstance(dialog, CloseDuringJobDialog)
    assert dialog.isVisible()
    assert "Wait for the response to be saved" in dialog.wait_button.text()
    assert "Close after the current call" in dialog.close_after_button.text()
    assert window.isVisible()

    # Choosing to wait hides the dialog and keeps the app open while the call
    # finishes and its attempt is saved.
    dialog.wait_button.click()
    qapp.processEvents()
    assert not dialog.isVisible()
    assert window.isVisible()
    assert provider.calls and len(provider.calls) == 1
    assert AttemptRecorder(store).list("original", "A") == ()

    provider.release.set()
    wait_until(lambda: controller.last_record is not None, timeout=5)
    wait_until(lambda: window.job_controller.active_count == 0, timeout=5)
    record = controller.last_record
    assert record.attempt_number == 1
    attempts = AttemptRecorder(store).list("original", "A")
    assert [attempt.attempt_number for attempt in attempts] == [1]
    attempt_dir = store.paths.attempt_dir("original", "A", 1)
    assert (attempt_dir / "attempt.json").is_file()
    assert (attempt_dir / "01.png").is_file()
    assert (attempt_dir / "completion.json").exists() or (
        (attempt_dir / "attempt.json").is_file()
    )
    assert len(provider.calls) == 1

    window.close()
    qapp.processEvents()
    assert not window.isVisible()
    root = store.root
    store.close()

    # Reopening the project must not replay or duplicate the call.
    reopened = ProjectStore.open(root)
    try:
        reopened_provider = BlockingProvider()
        reopened_provider.block = False
        workspace2 = ProductionWorkspace(store=reopened)
        workspace2.select_asset("A")
        controller2 = ProductionController(
            reopened, reopened_provider, workspace=workspace2
        )
        qapp.processEvents()
        assert reopened_provider.calls == []
        assert reopened_provider.list_calls == 0
        assert controller2.is_generating is False
        assert controller2.last_record is None
        assert [
            attempt.attempt_number
            for attempt in AttemptRecorder(reopened).list("original", "A")
        ] == [1]
        wait_until(lambda: controller2.viewer.canvas.has_image, timeout=5)
        qapp.processEvents()
        assert reopened_provider.calls == []
        controller2.viewer.close()
        workspace2.close()
    finally:
        reopened.close()


def test_close_after_current_call_saves_attempt_before_exit(
    qapp, tmp_path, wait_until
):
    store, provider, window, workspace, controller = _start_blocked_generation(
        qapp, tmp_path, "CloseAfterDemo"
    )
    window.show()
    qapp.processEvents()
    window.close()
    qapp.processEvents()
    dialog = window.close_confirmation_dialog
    assert dialog is not None and dialog.isVisible()
    dialog.close_after_button.click()
    qapp.processEvents()
    assert not dialog.isVisible()
    # Still running; the window stays alive until the attempt is saved.
    assert provider.calls and len(provider.calls) == 1
    assert AttemptRecorder(store).list("original", "A") == ()

    provider.release.set()
    wait_until(lambda: not window.isVisible() or window._closed_emitted, timeout=5)
    assert window._closed_emitted
    attempts = AttemptRecorder(store).list("original", "A")
    assert [attempt.attempt_number for attempt in attempts] == [1]
    assert store.paths.attempt_dir("original", "A", 1).joinpath("attempt.json").is_file()
    assert len(provider.calls) == 1
    store.close()
