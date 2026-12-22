"""Production controller connecting core services, jobs, and workspace UI."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from assetgen.approval import ApprovalService
from assetgen.domain.approval import Approval
from assetgen.domain.attempts import (
    PreparedGeneration,
    GenerationConfirmation,
    AttemptRecord,
)
from assetgen.domain.errors import (
    AssetGenError,
    CapabilityError,
    ConflictError,
    IntegrityError,
    ValidationFailed,
)
from assetgen.generation.models import ImageProvider, ModelCatalog, ModelInfo
from assetgen.generation.references import ReferenceLoader, ReferenceResolution
from assetgen.generation.service import AttemptRecorder, GenerationService
from assetgen.project.inventory import InventoryService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository
from assetgen.ui.controllers import JobController, JobId
from assetgen.ui.production.approval_dialog import ApprovalDecision, ApprovalDialog
from assetgen.ui.production.comparison import (
    ApprovalCandidate,
    AttemptComparison,
)
from assetgen.ui.production.generation_dialog import GenerationDialog
from assetgen.ui.production.model_picker import ModelPicker
from assetgen.ui.production.viewer import AttemptViewer, launch_external_viewer
from assetgen.ui.production.workspace import ProductionWorkspace

__all__ = ["ComparisonOffer", "ProductionController"]


@dataclass(frozen=True, slots=True)
class ComparisonOffer:
    """Comparison against the closest earlier or approved attempt."""

    asset_id: str
    attempt_number: int
    baseline_attempt_number: int
    baseline_kind: str  # "approved" or "earlier"


@dataclass
class _GenerationJob:
    set_id: str
    asset_id: str
    prepared: PreparedGeneration
    confirmation: GenerationConfirmation
    job_id: JobId | None = None


@dataclass
class _ModelPickerContext:
    asset: Any
    prompt: str
    references: Any
    initial_model_id: str | None


class ProductionController(QObject):
    """Connect generation, approval, viewer, and workspace signals."""

    status_changed = Signal(str)
    error_occurred = Signal(str)
    error_cleared = Signal()
    generation_started = Signal(str, str)
    generation_finished = Signal(str, str, int)
    generation_failed = Signal(str, str, object)
    generation_cancelled = Signal(str, str)
    approval_completed = Signal(str, str, object)
    approval_revoked = Signal(str, str, object)
    comparison_offered = Signal(str, int, int)
    comparison_opened = Signal(str, int)
    image_selected = Signal(str, int, int)
    model_changed = Signal(str)
    close_requested = Signal()

    def __init__(
        self,
        store: ProjectStore,
        provider: ImageProvider | None = None,
        *,
        workspace: ProductionWorkspace | None = None,
        window: Any = None,
        job_controller: JobController | None = None,
        settings: AppSettings | None = None,
        catalog: ModelCatalog | None = None,
        generation_service: GenerationService | None = None,
        approval_service: ApprovalService | None = None,
        viewer: AttemptViewer | None = None,
        comparison: AttemptComparison | None = None,
        actor: str = "Operator",
        clock: object | None = None,
        approval_validators: object = (),
        model_picker_factory: Any = None,
        generation_dialog_factory: Any = None,
        approval_dialog_factory: Any = None,
        provider_factory: Any = None,
        external_launcher: Any = None,
        confirm: Any = None,
    ) -> None:
        super().__init__()
        if not isinstance(store, ProjectStore):
            raise TypeError("ProductionController requires a ProjectStore")
        self.store = store
        self._provider = provider
        self._provider_factory = provider_factory
        self._catalog = catalog
        self._generation_service = generation_service
        self._clock = clock
        self.approval_service = (
            approval_service
            if approval_service is not None
            else ApprovalService(store, approval_validators, clock=clock)
        )
        self.workspace = workspace
        self.window = window
        self.settings = settings
        if self.settings is None and workspace is not None:
            self.settings = getattr(workspace, "settings", None)
        self.actor = str(actor) if str(actor).strip() else "Operator"

        self._owns_job_controller = False
        if job_controller is not None:
            self.job_controller = job_controller
        elif window is not None and getattr(window, "job_controller", None) is not None:
            self.job_controller = window.job_controller
        else:
            self.job_controller = JobController(self)
            self._owns_job_controller = True

        self.viewer = viewer if viewer is not None else AttemptViewer()
        self.comparison = comparison if comparison is not None else AttemptComparison()
        self._catalog_jobs = JobController(window if window is not None else self)
        self._model_picker_pending: _ModelPickerContext | None = None
        self._catalog_job_id: JobId | None = None
        self._catalog_request_token = 0
        self._disposed = False
        self.center_panel = self._build_center_panel()
        self.viewer_stack: QStackedWidget = self.center_panel.viewer_stack

        self.choose_model_action = QAction("Choose model…", self)
        self.choose_model_action.setObjectName("chooseModelAction")
        self.choose_model_action.setToolTip(
            "Choose or change the model used for the next confirmed generation"
        )
        self.choose_model_action.triggered.connect(
            lambda _checked=False: self.request_model_picker()
        )

        self._model_picker_factory = model_picker_factory or ModelPicker
        self._generation_dialog_factory = (
            generation_dialog_factory or GenerationDialog
        )
        self._approval_dialog_factory = approval_dialog_factory or ApprovalDialog
        self._external_launcher = external_launcher or launch_external_viewer
        self.confirm = confirm or self._default_confirm
        self.last_revoke_confirmation_text: str | None = None

        self._chosen_model: ModelInfo | None = None
        self._chosen_model_id: str | None = (
            settings.model_id if settings is not None else None
        )
        self._applying_viewer_preferences = False
        self._jobs_by_id: dict[JobId, _GenerationJob] = {}
        self._asset_jobs: dict[tuple[str, str], JobId] = {}
        self._status_hidden = False
        self._updating_workspace = False
        self._close_after_current = False
        self._window_close_delegated = False
        self._selected_asset_id: str | None = None
        self._current_attempt: AttemptRecord | None = None
        self._comparison_asset_id: str | None = None
        self._comparison_attempt_number: int | None = None

        self.last_prepared: PreparedGeneration | None = None
        self.last_confirmation: GenerationConfirmation | None = None
        self.last_record: AttemptRecord | None = None
        self.last_error: str | None = None
        self.last_approval: Approval | None = None
        self.last_approval_check: Any = None
        self.comparison_offer: ComparisonOffer | None = None
        self.last_model_picker: ModelPicker | None = None
        self.last_generation_dialog: GenerationDialog | None = None
        self.last_approval_dialog: ApprovalDialog | None = None
        self.last_approval_decision: ApprovalDecision | None = None
        self.selected_image: tuple[int, int] | None = None
        self.status_text = "Ready"

        self.viewer.open_external_requested.connect(
            lambda path: self.open_externally(Path(path))
        )
        self.comparison.image_selected.connect(self._on_comparison_image_selected)
        self.viewer.background_changed.connect(self._on_viewer_background_changed)
        self.viewer.canvas.zoom_changed.connect(self._on_viewer_zoom_changed)
        self.comparison.mode_changed.connect(self._on_comparison_mode_changed)
        self.job_controller.job_cancelled.connect(self._on_job_cancelled)
        self.job_controller.job_started.connect(self._on_job_started)
        self.job_controller.busy_changed.connect(self._on_jobs_busy)
        if self.workspace is not None:
            self._attach_workspace(self.workspace)

    def dispose(self) -> None:
        """Detach from shared controllers before this project shell is replaced."""

        self._disposed = True
        self._cancel_pending_catalog_load()
        try:
            self._catalog_jobs.cancel_queued_jobs()
        except Exception:
            pass
        self._schedule_catalog_jobs_cleanup()
        try:
            self.job_controller.job_cancelled.disconnect(self._on_job_cancelled)
        except Exception:
            pass
        try:
            self.job_controller.job_started.disconnect(self._on_job_started)
        except Exception:
            pass
        try:
            self.job_controller.busy_changed.disconnect(self._on_jobs_busy)
        except Exception:
            pass
        workspace = self.workspace
        self.workspace = None
        if workspace is not None:
            for signal, slot in (
                (getattr(workspace, "generate_requested", None), self._on_generate_requested),
                (getattr(workspace, "approve_requested", None), self._on_approve_requested_signal),
                (getattr(workspace, "revoke_requested", None), self._on_revoke_requested_signal),
                (getattr(workspace, "cancel_queued_requested", None), self._on_cancel_queued_requested),
                (getattr(workspace, "compare_requested", None), self.open_comparison),
                (getattr(workspace, "asset_selected", None), self._on_asset_selected),
                (getattr(workspace, "attempt_selected", None), self._on_attempt_selected),
                (getattr(workspace, "next_requested", None), self._on_next_requested),
                (getattr(workspace, "set_loaded", None), self._on_workspace_set_loaded),
            ):
                if signal is not None and slot is not None:
                    try:
                        signal.disconnect(slot)
                    except Exception:
                        pass
        try:
            self.viewer.close()
        except Exception:
            pass
        try:
            self.comparison.close()
        except Exception:
            pass
        self.deleteLater()

    # ------------------------------------------------------------------
    # Center panel and workspace integration
    # ------------------------------------------------------------------

    def _build_center_panel(self) -> QWidget:
        panel = QWidget()
        panel.setObjectName("productionCenterPanel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        top_row = QHBoxLayout()
        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("productionStatusLabel")
        self.status_label.setWordWrap(True)
        top_row.addWidget(self.status_label, 1)
        self.compare_offer_button = QPushButton("")
        self.compare_offer_button.setObjectName("compareOfferButton")
        self.compare_offer_button.setVisible(False)
        self.compare_offer_button.clicked.connect(self._open_offered_comparison)
        top_row.addWidget(self.compare_offer_button)
        layout.addLayout(top_row)

        self.error_label = QLabel("")
        self.error_label.setObjectName("productionErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        self.viewer_stack = QStackedWidget()
        self.viewer_stack.setObjectName("productionViewerStack")
        self.viewer_stack.addWidget(self.viewer)
        self.viewer_stack.addWidget(self.comparison)
        layout.addWidget(self.viewer_stack, 1)
        panel.viewer_stack = self.viewer_stack  # type: ignore[attr-defined]
        return panel

    def _attach_workspace(self, workspace: ProductionWorkspace) -> None:
        host = getattr(workspace, "viewer_host", None)
        if host is not None:
            host_layout = host.layout()
            if host_layout is not None:
                # The host ships with empty-state stretches and a placeholder
                # label; the controller's center panel is its only child.
                while host_layout.count():
                    item = host_layout.takeAt(0)
                    widget = item.widget() if item is not None else None
                    if widget is not None and widget is not self.center_panel:
                        widget.setVisible(False)
                host_layout.addWidget(self.center_panel, 1)
                self.center_panel.show()
            empty_label = getattr(workspace, "viewer_empty_label", None)
            if empty_label is not None:
                empty_label.setVisible(False)
        else:
            layout = workspace.viewer_pane.layout()
            if layout is not None:
                layout.insertWidget(1, self.center_panel, 1)
            placeholder = getattr(workspace, "viewer_placeholder_label", None)
            if placeholder is not None:
                placeholder.setVisible(False)
        workspace.generate_requested.connect(self._on_generate_requested)
        workspace.approve_requested.connect(self._on_approve_requested_signal)
        workspace.revoke_requested.connect(self._on_revoke_requested_signal)
        workspace.cancel_queued_requested.connect(
            self._on_cancel_queued_requested
        )
        workspace.compare_requested.connect(self.open_comparison)
        workspace.asset_selected.connect(self._on_asset_selected)
        if hasattr(workspace, "attempt_selected"):
            workspace.attempt_selected.connect(self._on_attempt_selected)
        workspace.next_requested.connect(self._on_next_requested)
        if hasattr(workspace, "set_loaded"):
            workspace.set_loaded.connect(self._on_workspace_set_loaded)
        menu = getattr(workspace, "production_menu", None)
        toolbar = getattr(workspace, "toolbar", None)
        if menu is not None and self.choose_model_action not in menu.actions():
            menu.addAction(self.choose_model_action)
        if toolbar is not None and self.choose_model_action not in toolbar.actions():
            toolbar.addAction(self.choose_model_action)
        if not hasattr(workspace, "choose_model_action"):
            setattr(workspace, "choose_model_action", self.choose_model_action)
        selected = getattr(workspace, "selected_asset_id", None)
        if selected:
            self._on_asset_selected(selected)
        self._apply_workspace_viewer_preferences()
        self._sync_queue_controls()

    def _default_confirm(self, message: str) -> bool:
        from PySide6.QtWidgets import QMessageBox

        parent = self.window if self.window is not None else None
        result = QMessageBox.question(
            parent,
            "AssetGen",
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return result == QMessageBox.StandardButton.Yes

    def _on_workspace_set_loaded(self, _set_id: str) -> None:
        self._apply_workspace_viewer_preferences()
        workspace = self.workspace
        empty_label = (
            getattr(workspace, "viewer_empty_label", None)
            if workspace is not None
            else None
        )
        if empty_label is not None:
            empty_label.setVisible(False)
        selected = (
            getattr(workspace, "selected_asset_id", None)
            if workspace is not None
            else None
        )
        if selected:
            self._selected_asset_id = selected
            self._on_asset_selected(selected)
            return
        self._selected_asset_id = None
        self._current_attempt = None
        self.selected_image = None
        self.comparison.clear()
        self.viewer_stack.setCurrentWidget(self.viewer)
        self._comparison_asset_id = None
        self._comparison_attempt_number = None
        self.viewer.clear()
        self.comparison_offer = None
        self.compare_offer_button.setVisible(False)
        self.compare_offer_button.setText("")

    def _apply_workspace_viewer_preferences(self) -> None:
        if self.workspace is None:
            return
        getter = getattr(self.workspace, "viewer_preferences", None)
        if not callable(getter):
            return
        try:
            prefs = getter()
        except Exception:
            prefs = {}
        if not isinstance(prefs, dict):
            return
        self._applying_viewer_preferences = True
        try:
            mode = prefs.get("viewer_background")
            if isinstance(mode, str):
                self.set_viewer_background(mode)
            zoom = prefs.get("viewer_zoom")
            fit = prefs.get("viewer_fit")
            if not isinstance(fit, bool):
                fit = not (
                    isinstance(zoom, (int, float))
                    and not isinstance(zoom, bool)
                    and float(zoom) != 1.0
                )
            if fit:
                fit_to_window = getattr(self.viewer.canvas, "fit_to_window", None)
                if callable(fit_to_window):
                    fit_to_window()
            elif isinstance(zoom, (int, float)) and not isinstance(zoom, bool):
                try:
                    self.viewer.canvas.set_zoom(float(zoom), emit=False)
                except ValueError:
                    pass
            comparison_mode = prefs.get("comparison_mode")
            if isinstance(comparison_mode, str):
                try:
                    self.comparison.set_mode(comparison_mode)
                except ValueError:
                    pass
        finally:
            self._applying_viewer_preferences = False

    def _on_viewer_background_changed(self, mode: str) -> None:
        for canvas in self.comparison.canvases():
            canvas.set_background_mode(mode)
        if self._applying_viewer_preferences:
            return
        if self.workspace is not None and hasattr(
            self.workspace, "set_viewer_preferences"
        ):
            self.workspace.set_viewer_preferences(background=mode)

    def _on_viewer_zoom_changed(self, scale: float) -> None:
        if self._applying_viewer_preferences:
            return
        if self.workspace is not None and hasattr(
            self.workspace, "set_viewer_preferences"
        ):
            if bool(getattr(self.viewer.canvas, "is_fit_mode", False)):
                self.workspace.set_viewer_preferences(fit=True)
            else:
                self.workspace.set_viewer_preferences(
                    fit=False, zoom=float(scale)
                )

    def _on_comparison_mode_changed(self, mode: str) -> None:
        if self._applying_viewer_preferences:
            return
        if self.workspace is not None and hasattr(
            self.workspace, "set_viewer_preferences"
        ):
            self.workspace.set_viewer_preferences(comparison_mode=mode)

    def _sync_queue_controls(self) -> None:
        if self.workspace is None:
            return
        setter = getattr(self.workspace, "set_queued_generation_count", None)
        if callable(setter):
            setter(self.queued_generation_count)

    def _on_job_started(self, _job_id: JobId) -> None:
        self._sync_queue_controls()

    def _on_next_requested(self) -> None:
        selected = self._workspace_selected_asset()
        if selected:
            self._on_asset_selected(selected)

    def _workspace_selected_asset(self) -> str | None:
        if self.workspace is not None:
            selected = getattr(self.workspace, "selected_asset_id", None)
            if selected:
                return selected
        return self._selected_asset_id

    def _active_set_id(self) -> str:
        try:
            return self.store.load_config().active_set
        except Exception:
            return "original"

    # ------------------------------------------------------------------
    # Status and properties
    # ------------------------------------------------------------------

    @property
    def chosen_model_id(self) -> str | None:
        return self._chosen_model_id

    @property
    def chosen_model(self) -> ModelInfo | None:
        return self._chosen_model

    @property
    def model_catalog(self) -> ModelCatalog:
        if self._catalog is None:
            self._catalog = ModelCatalog(self._ensure_provider())
        return self._catalog

    @property
    def generation_service(self) -> GenerationService:
        if self._generation_service is None:
            self._generation_service = GenerationService(
                self.store, self._ensure_provider(), clock=self._clock
            )
        return self._generation_service

    @property
    def is_generating(self) -> bool:
        return bool(self._asset_jobs)

    @property
    def has_running_generation(self) -> bool:
        return self.active_generation_count > 0

    @property
    def active_generation_count(self) -> int:
        return len(self._asset_jobs)

    @property
    def running_generation_count(self) -> int:
        count = 0
        for job_id in self._jobs_by_id:
            if self.job_controller.status(job_id) == "running":
                count += 1
        return count

    @property
    def queued_generation_count(self) -> int:
        count = 0
        for job_id in self._jobs_by_id:
            if self.job_controller.status(job_id) == "queued":
                count += 1
        return count

    def generation_job_ids(self) -> list[JobId]:
        return list(self._jobs_by_id.keys())

    def _ensure_provider(self) -> ImageProvider:
        if self._provider is None:
            if self._provider_factory is not None:
                self._provider = self._provider_factory()
            else:
                raise AssetGenError("No image provider is configured.")
        return self._provider

    def invalidate_provider(self) -> None:
        """Drop cached provider, catalog, and service after settings change."""

        self._cancel_pending_catalog_load()
        if self._provider_factory is not None:
            self._provider = None
        self._catalog = None
        self._generation_service = None

    def apply_default_model(self, model_id: str | None) -> None:
        """Adopt a settings-provided default model without re-saving it."""

        if model_id == self._chosen_model_id:
            return
        self._chosen_model_id = model_id
        if self._chosen_model is not None and self._chosen_model.id != model_id:
            self._chosen_model = None
        self.model_changed.emit(model_id or "")

    def _set_status(self, text: str, *, show: bool = True) -> None:
        self.status_text = str(text)
        self.status_label.setText(self.status_text)
        if show:
            self._status_hidden = False
            self.status_label.setVisible(True)
        self.status_changed.emit(self.status_text)

    def _set_error(self, message: str) -> None:
        text = str(message)
        self.last_error = text
        self.error_label.setText(text)
        self.error_label.setVisible(True)
        self.error_occurred.emit(text)

    def _clear_error(self) -> None:
        self.last_error = None
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.error_cleared.emit()

    def hide_generation_status(self) -> None:
        """Hide the progress/status surface without cancelling any job."""

        self._status_hidden = True
        self.status_label.setVisible(False)

    def show_generation_status(self) -> None:
        self._status_hidden = False
        self.status_label.setVisible(True)

    def _require_writable(self) -> bool:
        read_only = not self.store.writable
        if self.workspace is not None:
            read_only = read_only or bool(getattr(self.workspace, "read_only", False))
        return not read_only

    # ------------------------------------------------------------------
    # Model selection
    # ------------------------------------------------------------------

    def open_model_picker(
        self,
        asset_id: str | None = None,
        *,
        initial_model_id: str | None = None,
    ) -> ModelInfo | None:
        if not self._require_writable():
            self._set_error("Project is read-only; model selection is disabled.")
            return None
        if self._model_picker_pending is not None:
            self._set_status("Model catalog is already loading.")
            return None
        context = self._prepare_model_picker_context(asset_id, initial_model_id)
        if context is None:
            return None
        try:
            catalog = self.model_catalog
        except Exception as exc:
            self._set_error(f"Model selection unavailable: {exc}")
            self._set_status("Model catalog unavailable.")
            return None
        return self._present_model_picker(context, catalog=catalog)

    def _prepare_model_picker_context(
        self, asset_id: str | None, initial_model_id: str | None
    ) -> _ModelPickerContext | None:
        set_id = self._active_set_id()
        asset_id = asset_id or self._workspace_selected_asset()
        asset = None
        prompt = ""
        references: Any = ()
        if asset_id:
            try:
                asset = InventoryService(self.store).asset(asset_id)
            except (AssetGenError, ValidationFailed) as exc:
                self._set_error(str(exc))
                return None
            try:
                prompt = WorkingRepository(self.store).working_prompt(
                    set_id, asset.id
                )
            except (AssetGenError, OSError, IntegrityError) as exc:
                self._set_error(str(exc))
                return None
            try:
                references = ReferenceLoader(self.store).resolve(
                    set_id, asset.id
                )
            except (AssetGenError, OSError, IntegrityError):
                references = ()
        return _ModelPickerContext(
            asset=asset,
            prompt=prompt,
            references=references,
            initial_model_id=(
                initial_model_id
                if initial_model_id is not None
                else self._chosen_model_id
            ),
        )

    def _present_model_picker(
        self,
        context: _ModelPickerContext,
        *,
        catalog: ModelCatalog | None = None,
    ) -> ModelInfo | None:
        try:
            resolved_catalog = (
                catalog if catalog is not None else self.model_catalog
            )
            picker = self._model_picker_factory(
                resolved_catalog,
                asset=context.asset,
                prompt=context.prompt,
                references=context.references,
                initial_model_id=context.initial_model_id,
            )
            self.last_model_picker = picker
            model = picker.present_model()
        except Exception as exc:
            self._set_error(f"Model selection unavailable: {exc}")
            self._set_status("Model catalog unavailable.")
            return None
        if model is None:
            self._set_status("Model selection cancelled.")
            return None
        self._chosen_model = model
        self._chosen_model_id = model.id
        if self.settings is not None:
            try:
                self.settings.model_id = model.id
                self.settings.save()
            except Exception:
                pass
        self._clear_error()
        self.model_changed.emit(model.id)
        self._set_status(f"Model selected: {model.id}")
        return model

    def request_model_picker(
        self,
        asset_id: str | None = None,
        *,
        initial_model_id: str | None = None,
    ) -> bool:
        """Open the picker, loading the catalog in a dedicated background job."""

        if not self._require_writable():
            self._set_error("Project is read-only; model selection is disabled.")
            return False
        if self._model_picker_pending is not None:
            self._set_status("Model catalog is already loading.")
            return False
        context = self._prepare_model_picker_context(asset_id, initial_model_id)
        if context is None:
            return False
        if self._catalog is not None and self._catalog.is_loaded:
            self._present_model_picker(context, catalog=self._catalog)
            return True
        try:
            catalog = self.model_catalog
        except Exception as exc:
            self._set_error(f"Model catalog unavailable: {exc}")
            self._set_status("Model catalog unavailable.")
            return False
        self._catalog_request_token += 1
        token = self._catalog_request_token
        self._model_picker_pending = context
        self._set_status("Loading model catalog…")

        def on_success(_models: Any) -> None:
            if (
                self._disposed
                or token != self._catalog_request_token
                or self._model_picker_pending is not context
            ):
                return
            self._model_picker_pending = None
            self._catalog_job_id = None
            self._present_model_picker(context, catalog=catalog)

        def on_failure(exc: BaseException) -> None:
            if (
                self._disposed
                or token != self._catalog_request_token
                or self._model_picker_pending is not context
            ):
                return
            self._model_picker_pending = None
            self._catalog_job_id = None
            self._set_error(f"Model catalog unavailable: {exc}")
            self._set_status("Model catalog unavailable.")

        try:
            job_id = self._catalog_jobs.run_with_control(
                self.choose_model_action,
                catalog.models,
                on_success,
                on_failure,
            )
        except Exception as exc:
            self._model_picker_pending = None
            self._catalog_job_id = None
            self._set_error(f"Model catalog unavailable: {exc}")
            self._set_status("Model catalog unavailable.")
            return False
        self._catalog_job_id = job_id
        return True

    def _cancel_pending_catalog_load(self) -> None:
        self._catalog_request_token += 1
        self._model_picker_pending = None
        job_id = self._catalog_job_id
        self._catalog_job_id = None
        if job_id is not None:
            try:
                self._catalog_jobs.cancel_queued(job_id)
            except Exception:
                pass

    def _schedule_catalog_jobs_cleanup(self) -> None:
        jobs = self._catalog_jobs

        def clean_up(*_args: Any, jobs: JobController = jobs) -> None:
            jobs.deleteLater()

        try:
            if jobs.active_count == 0:
                jobs.deleteLater()
                return
            jobs.job_succeeded.connect(clean_up)
            jobs.job_failed.connect(clean_up)
        except RuntimeError:
            pass

    # ------------------------------------------------------------------
    # Generation flow
    # ------------------------------------------------------------------

    def _on_generate_requested(self) -> None:
        self.request_generate()

    def _confirm_prepared(
        self, prepared: PreparedGeneration
    ) -> GenerationConfirmation:
        """The controller is the only place that converts confirmation input."""

        return self.generation_service.confirm(prepared)

    def request_generate(self, asset_id: str | None = None) -> bool:
        if not self._require_writable():
            self._set_error("Project is read-only; generation is disabled.")
            return False
        asset_id = asset_id or self._workspace_selected_asset()
        if not asset_id:
            self._set_error("No asset selected for generation.")
            return False
        try:
            asset = InventoryService(self.store).asset(asset_id)
        except (AssetGenError, ValidationFailed) as exc:
            self._set_error(str(exc))
            return False
        if not asset.generate:
            self._set_error(
                f"Asset {asset.id!r} is marked Generate: no and cannot be generated."
            )
            return False
        set_id = self._active_set_id()
        key = (set_id, asset.id)
        existing = self._asset_jobs.get(key)
        if existing is not None and self.job_controller.status(existing) in (
            "queued",
            "running",
        ):
            self._set_error(
                f"Generation is already running for asset {asset.id!r}."
            )
            return False
        self._clear_error()

        model = self._chosen_model
        if self._chosen_model_id is None or model is None:
            model = self.open_model_picker(
                asset.id, initial_model_id=self._chosen_model_id
            )
            if model is None:
                return False
        try:
            service = self.generation_service
            prepared = service.prepare(set_id, asset.id, model)
        except (AssetGenError, OSError, Exception) as exc:
            self._set_error(str(exc) or type(exc).__name__)
            self._set_status("Generation blocked during preflight.")
            return False
        self.last_prepared = prepared
        self.last_confirmation = None

        try:
            dialog = self._generation_dialog_factory(
                confirm_callback=self._confirm_prepared
            )
        except TypeError:
            dialog = self._generation_dialog_factory(self._confirm_prepared)
        self.last_generation_dialog = dialog
        confirmation = dialog.present(prepared)
        if confirmation is None:
            if dialog.error_text:
                self._set_error(dialog.error_text)
                self._set_status("Generation confirmation rejected.")
            else:
                self._set_status("Generation cancelled before confirmation.")
            return False
        self.last_confirmation = confirmation

        if not self._require_writable():
            self._set_error("Project is read-only; generation is disabled.")
            return False
        existing = self._asset_jobs.get(key)
        if existing is not None and self.job_controller.status(existing) in (
            "queued",
            "running",
        ):
            self._set_error(
                f"Generation is already running for asset {asset.id!r}."
            )
            return False

        job_ctx = _GenerationJob(
            set_id=set_id,
            asset_id=asset.id,
            prepared=prepared,
            confirmation=confirmation,
        )

        def work() -> AttemptRecord:
            return service.generate(prepared, confirmation)

        def on_success(record: AttemptRecord) -> None:
            self._on_generation_success(job_ctx, record)

        def on_failure(exc: BaseException) -> None:
            self._on_generation_failure(job_ctx, exc)

        control = None
        if self.workspace is not None:
            control = getattr(self.workspace, "generate_button", None)
        try:
            job_id = self.job_controller.run_with_control(
                control, work, on_success, on_failure
            )
        except Exception as exc:
            self._set_error(str(exc) or type(exc).__name__)
            return False
        job_ctx.job_id = job_id
        self._jobs_by_id[job_id] = job_ctx
        self._asset_jobs[key] = job_id
        self._sync_queue_controls()
        if self.job_controller.status(job_id) == "queued" and len(
            self._jobs_by_id
        ) > 1:
            self._set_status(f"Queued generation for {asset.id}.")
        else:
            self._set_status(f"Generating {asset.id}…")
        self.generation_started.emit(set_id, asset.id)
        return True

    request_generation = request_generate

    def _remove_job(self, job_id: JobId) -> _GenerationJob | None:
        ctx = self._jobs_by_id.pop(job_id, None)
        if ctx is not None:
            key = (ctx.set_id, ctx.asset_id)
            if self._asset_jobs.get(key) == job_id:
                self._asset_jobs.pop(key, None)
        return ctx

    def _on_generation_success(
        self, ctx: _GenerationJob, record: AttemptRecord
    ) -> None:
        if ctx.job_id is not None:
            self._remove_job(ctx.job_id)
        self._sync_queue_controls()
        self.last_record = record
        self._clear_error()
        self._set_status(
            f"Attempt {record.attempt_number} saved for {record.asset_id}."
        )
        self.generation_finished.emit(
            ctx.set_id, ctx.asset_id, record.attempt_number
        )
        self._updating_workspace = True
        try:
            if self.workspace is not None:
                self.workspace.refresh()
                self.workspace.select_asset(ctx.asset_id)
                self.workspace.select_attempt(record.attempt_number)
        finally:
            self._updating_workspace = False
        self._selected_asset_id = ctx.asset_id
        self._current_attempt = record
        self.viewer.show_attempt(
            self.store, ctx.set_id, record, image_index=0
        )
        self.viewer_stack.setCurrentWidget(self.viewer)
        attempts: tuple[AttemptRecord, ...] = ()
        try:
            attempts = AttemptRecorder(self.store).list(
                ctx.set_id, ctx.asset_id
            )
        except AssetGenError:
            attempts = (record,)
        self._offer_comparison_for(ctx.asset_id, record, attempts)

    def _on_generation_failure(
        self, ctx: _GenerationJob, exc: BaseException
    ) -> None:
        if ctx.job_id is not None:
            self._remove_job(ctx.job_id)
        self._sync_queue_controls()
        message = str(exc) or type(exc).__name__
        self._set_error(message)
        self._set_status("Generation failed.")
        self.generation_failed.emit(ctx.set_id, ctx.asset_id, exc)
        self._updating_workspace = True
        try:
            if self.workspace is not None:
                self.workspace.refresh()
        finally:
            self._updating_workspace = False
        if self._close_after_current and not self._window_close_delegated:
            self._close_after_current = False
            self.close_requested.emit()

    def _on_job_cancelled(self, job_id: JobId) -> None:
        ctx = self._remove_job(job_id)
        if ctx is None:
            return
        self._sync_queue_controls()
        self._set_status(
            f"Queued generation cancelled for {ctx.asset_id}."
        )
        self.generation_cancelled.emit(ctx.set_id, ctx.asset_id)
        if self.workspace is not None:
            self._updating_workspace = True
            try:
                self.workspace.refresh()
            finally:
                self._updating_workspace = False

    def cancel_queued_generation(
        self, asset_id: str | None = None, *, set_id: str | None = None
    ) -> bool:
        set_id = set_id or self._active_set_id()
        asset_id = asset_id or self._workspace_selected_asset()
        if not asset_id:
            return False
        job_id = self._asset_jobs.get((set_id, asset_id))
        if job_id is None:
            return False
        status = self.job_controller.status(job_id)
        if status == "running":
            self._set_status(
                "A running provider call cannot be cancelled; wait for its response."
            )
            return False
        if status != "queued":
            self._remove_job(job_id)
            return False
        if self.job_controller.cancel_queued(job_id):
            if job_id in self._jobs_by_id:
                self._on_job_cancelled(job_id)
            return True
        return False

    def _on_cancel_queued_requested(self) -> None:
        cancelled = self.cancel_all_queued_generations()
        if cancelled == 0:
            self._set_status(
                "No queued generations to cancel; a running provider call cannot be cancelled."
            )

    def cancel_all_queued_generations(self) -> int:
        cancelled = 0
        for job_id in list(self._jobs_by_id):
            if self.job_controller.status(job_id) == "queued":
                if self.job_controller.cancel_queued(job_id):
                    if job_id in self._jobs_by_id:
                        self._on_job_cancelled(job_id)
                    cancelled += 1
        self._sync_queue_controls()
        return cancelled

    def _on_jobs_busy(self, busy: bool) -> None:
        if busy:
            return
        if self._close_after_current and not self._window_close_delegated:
            self._close_after_current = False
            self.close_requested.emit()

    # ------------------------------------------------------------------
    # Comparison and viewer
    # ------------------------------------------------------------------

    def _on_asset_selected(self, asset_id: str) -> None:
        if self._updating_workspace:
            return
        self._selected_asset_id = asset_id
        # Selecting another asset always exits the previous comparison: stale
        # comparison images must never linger in the center pane, and offered
        # comparisons for the new asset stay behind an explicit user action.
        self.comparison.clear()
        self.viewer_stack.setCurrentWidget(self.viewer)
        self._comparison_asset_id = None
        self._comparison_attempt_number = None
        set_id = self._active_set_id()
        recorder = AttemptRecorder(self.store)
        try:
            attempts = recorder.list(set_id, asset_id)
        except AssetGenError:
            attempts = ()
        if not attempts:
            self._current_attempt = None
            self.viewer.clear()
            self.comparison_offer = None
            self.compare_offer_button.setVisible(False)
            self.compare_offer_button.setText("")
            return
        target_number = getattr(self.workspace, "selected_attempt_number", None)
        target = next(
            (a for a in attempts if a.attempt_number == target_number), None
        )
        if target is None:
            try:
                approved = self.approval_service.current_approval(set_id, asset_id)
            except (AssetGenError, OSError):
                approved = None
            if approved is not None:
                target = next(
                    (
                        a
                        for a in attempts
                        if a.attempt_number == approved.attempt_number
                    ),
                    None,
                )
        if target is None:
            target = attempts[-1]
        self._current_attempt = target
        self.viewer.show_attempt(self.store, set_id, target, image_index=0)
        self._offer_comparison_for(asset_id, target, attempts)

    def _on_attempt_selected(self, attempt_number: int) -> None:
        if self._updating_workspace or self._disposed:
            return
        asset_id = self._workspace_selected_asset()
        if not asset_id:
            return
        set_id = self._active_set_id()
        try:
            attempts = AttemptRecorder(self.store).list(set_id, asset_id)
        except AssetGenError:
            return
        target = next(
            (
                attempt
                for attempt in attempts
                if attempt.attempt_number == attempt_number
            ),
            None,
        )
        if target is None:
            return
        self._selected_asset_id = asset_id
        self._current_attempt = target
        self.comparison.clear()
        self.viewer_stack.setCurrentWidget(self.viewer)
        self._comparison_asset_id = None
        self._comparison_attempt_number = None
        self.viewer.show_attempt(self.store, set_id, target, image_index=0)
        self._offer_comparison_for(asset_id, target, attempts)

    def _on_comparison_image_selected(
        self, attempt_number: int, image_index: int
    ) -> None:
        self.selected_image = (attempt_number, image_index)
        self.image_selected.emit(
            self._comparison_asset_id or self._selected_asset_id or "",
            attempt_number,
            image_index,
        )

    def _choose_baseline(
        self, asset_id: str, target: AttemptRecord, attempts: tuple[AttemptRecord, ...]
    ) -> tuple[AttemptRecord, str] | None:
        approved = self.approval_service.current_approval(
            target.set_id, asset_id
        )
        by_number = {attempt.attempt_number: attempt for attempt in attempts}
        if (
            approved is not None
            and approved.attempt_number != target.attempt_number
            and approved.attempt_number in by_number
        ):
            return by_number[approved.attempt_number], "approved"
        earlier = [
            attempt
            for attempt in attempts
            if attempt.attempt_number < target.attempt_number
        ]
        if earlier:
            return earlier[-1], "earlier"
        return None

    def _offer_comparison_for(
        self, asset_id: str, target: AttemptRecord, attempts: tuple[AttemptRecord, ...]
    ) -> None:
        baseline = self._choose_baseline(asset_id, target, attempts)
        if baseline is None:
            self.comparison.clear()
            self.comparison_offer = None
            self._comparison_asset_id = None
            self._comparison_attempt_number = None
            self.compare_offer_button.setVisible(False)
            self.compare_offer_button.setText("")
            return
        baseline_attempt, kind = baseline
        self.comparison_offer = ComparisonOffer(
            asset_id=asset_id,
            attempt_number=target.attempt_number,
            baseline_attempt_number=baseline_attempt.attempt_number,
            baseline_kind=kind,
        )
        if kind == "approved":
            text = (
                f"Compare attempt {target.attempt_number} with approved attempt "
                f"{baseline_attempt.attempt_number}"
            )
        else:
            text = (
                f"Compare attempt {target.attempt_number} with attempt "
                f"{baseline_attempt.attempt_number}"
            )
        self.compare_offer_button.setText(text)
        self.compare_offer_button.setVisible(True)
        self.comparison.set_attempts(
            self.store,
            baseline_attempt,
            target,
            history=attempts,
        )
        self._comparison_asset_id = asset_id
        self._comparison_attempt_number = target.attempt_number
        self.comparison_offered.emit(
            asset_id, target.attempt_number, baseline_attempt.attempt_number
        )

    def _open_offered_comparison(self) -> None:
        offer = self.comparison_offer
        if offer is None:
            return
        self.open_comparison(
            offer.asset_id,
            offer.attempt_number,
            offer.baseline_attempt_number,
        )

    def open_comparison(
        self,
        asset_id: str,
        attempt_number: int,
        baseline_attempt_number: int | None = None,
    ) -> bool:
        set_id = self._active_set_id()
        recorder = AttemptRecorder(self.store)
        try:
            attempts = recorder.list(set_id, asset_id)
        except (AssetGenError, ValidationFailed) as exc:
            self._set_error(str(exc))
            return False
        by_number = {attempt.attempt_number: attempt for attempt in attempts}
        target = by_number.get(attempt_number)
        if target is None:
            self._set_error(
                f"Attempt {attempt_number} is not available for {asset_id}."
            )
            return False
        baseline: AttemptRecord | None
        kind = "earlier"
        if baseline_attempt_number is not None:
            baseline = by_number.get(baseline_attempt_number)
            if baseline is None:
                self._set_error(
                    f"Baseline attempt {baseline_attempt_number} is not available."
                )
                return False
            approved = self.approval_service.current_approval(set_id, asset_id)
            kind = (
                "approved"
                if approved is not None
                and approved.attempt_number == baseline.attempt_number
                else "earlier"
            )
        else:
            chosen = self._choose_baseline(asset_id, target, attempts)
            if chosen is None:
                self._set_status("No earlier attempt or approval to compare against.")
                return False
            baseline, kind = chosen
        self.comparison_offer = ComparisonOffer(
            asset_id=asset_id,
            attempt_number=target.attempt_number,
            baseline_attempt_number=baseline.attempt_number,
            baseline_kind=kind,
        )
        if kind == "approved":
            text = (
                f"Compare attempt {target.attempt_number} with approved attempt "
                f"{baseline.attempt_number}"
            )
        else:
            text = (
                f"Compare attempt {target.attempt_number} with attempt "
                f"{baseline.attempt_number}"
            )
        self.compare_offer_button.setText(text)
        self.compare_offer_button.setVisible(True)
        self.comparison.set_attempts(
            self.store,
            baseline,
            target,
            history=attempts,
        )
        self._comparison_asset_id = asset_id
        self._comparison_attempt_number = target.attempt_number
        self.viewer_stack.setCurrentWidget(self.comparison)
        self._set_status(
            f"Comparing attempt {target.attempt_number} with "
            f"{'approved ' if kind == 'approved' else ''}attempt "
            f"{baseline.attempt_number}."
        )
        self.comparison_opened.emit(asset_id, target.attempt_number)
        return True

    def set_viewer_background(
        self, mode: str, color: str | None = None
    ) -> None:
        self.viewer.set_background(mode, color)
        for canvas in self.comparison.canvases():
            canvas.set_background_mode(mode, color=color)

    def open_externally(self, path: Path | str | None = None) -> bool:
        if path is None:
            path = self.viewer.selected_image_path
        if path is None:
            self._set_error("No image is selected to open externally.")
            return False
        source = Path(path)
        if not source.is_file():
            self._set_error(f"Image file does not exist: {source}")
            return False
        viewer_setting = self.settings.viewer if self.settings is not None else None
        try:
            opened = bool(self._external_launcher(source, viewer_setting))
        except Exception as exc:
            self._set_error(str(exc) or type(exc).__name__)
            return False
        if not opened:
            self._set_error("Could not open the image externally.")
            return False
        self._set_status(f"Opened {source.name} externally.")
        return True

    # ------------------------------------------------------------------
    # Approval flow
    # ------------------------------------------------------------------

    def _on_approve_requested_signal(self, attempt_number: int) -> None:
        self.request_approval(
            self._workspace_selected_asset(), int(attempt_number)
        )

    def _on_revoke_requested_signal(self) -> None:
        self.request_revoke()

    def request_revoke(self, asset_id: str | None = None) -> bool:
        """Revoke the active approval after explicit confirmation."""

        if not self._require_writable():
            self._set_error("Project is read-only; revoking approval is disabled.")
            return False
        asset_id = asset_id or self._workspace_selected_asset()
        if not asset_id:
            self._set_error("No asset selected for approval revocation.")
            return False
        set_id = self._active_set_id()
        try:
            asset = InventoryService(self.store).asset(asset_id)
            approval = self.approval_service.current_approval(set_id, asset.id)
        except (AssetGenError, ValidationFailed) as exc:
            self._set_error(str(exc))
            return False
        if approval is None:
            self._set_error(
                f"Asset {asset.id!r} has no active approval to revoke."
            )
            return False
        message = (
            f"Revoke the approval of attempt {approval.attempt_number} for "
            f"asset {asset.id}?\n\n"
            "The master image, approved export, and any external files are "
            "retained; only the active approval is cleared."
        )
        self.last_revoke_confirmation_text = message
        try:
            confirmed = bool(self.confirm(message))
        except Exception as exc:
            self._set_error(str(exc) or type(exc).__name__)
            return False
        if not confirmed:
            self._set_status("Approval revocation cancelled.")
            return False
        try:
            revoked = self.approval_service.revoke(
                set_id, asset.id, self.actor
            )
        except (AssetGenError, OSError, Exception) as exc:
            self._set_error(str(exc) or type(exc).__name__)
            self._set_status("Approval revocation failed.")
            return False
        self._clear_error()
        self.last_approval = revoked
        self._set_status(
            f"Revoked approval of attempt {approval.attempt_number} for {asset.id}."
        )
        self.approval_revoked.emit(set_id, asset.id, revoked)
        self._updating_workspace = True
        try:
            if self.workspace is not None:
                self.workspace.refresh()
                self.workspace.select_asset(asset.id)
        finally:
            self._updating_workspace = False
        self._on_asset_selected(asset.id)
        return True

    def request_approval(
        self, asset_id: str | None = None, attempt_number: int | None = None
    ) -> bool:
        if not self._require_writable():
            self._set_error("Project is read-only; approval is disabled.")
            return False
        asset_id = asset_id or self._workspace_selected_asset()
        if not asset_id:
            self._set_error("No asset selected for approval.")
            return False
        if (
            attempt_number is None
            or isinstance(attempt_number, bool)
            or not isinstance(attempt_number, int)
            or attempt_number <= 0
        ):
            self._set_error(
                "A specific saved attempt number is required for approval."
            )
            return False
        set_id = self._active_set_id()
        try:
            asset = InventoryService(self.store).asset(asset_id)
            attempt = AttemptRecorder(self.store).get(
                set_id, asset.id, attempt_number
            )
        except (AssetGenError, ValidationFailed) as exc:
            self._set_error(str(exc))
            return False
        try:
            check = self.approval_service.inspect_attempt(
                set_id, asset.id, attempt.attempt_number
            )
        except (AssetGenError, OSError, Exception) as exc:
            self._set_error(str(exc) or type(exc).__name__)
            self._set_status("Approval inspection failed.")
            return False
        self.last_approval_check = check
        dialog = self._approval_dialog_factory()
        self.last_approval_dialog = dialog
        decision = dialog.present(check, attempt)
        if decision is None:
            self._set_status("Approval cancelled.")
            return False
        self.last_approval_decision = decision
        if (
            not isinstance(decision, ApprovalDecision)
            or decision.attempt_number != attempt.attempt_number
            or decision.primary_image_index != 0
        ):
            self._set_error(
                "Approval decision must identify the chosen attempt's primary image."
            )
            return False
        try:
            approval = self.approval_service.approve(
                set_id,
                asset.id,
                decision.attempt_number,
                self.actor,
                acknowledged_warnings=decision.acknowledged_warnings,
            )
        except (AssetGenError, OSError, Exception) as exc:
            self._set_error(str(exc) or type(exc).__name__)
            self._set_status("Approval failed.")
            return False
        self._clear_error()
        self.last_approval = approval
        self._set_status(
            f"Approved attempt {approval.attempt_number} for {asset.id}."
        )
        self.approval_completed.emit(set_id, asset.id, approval)
        self._updating_workspace = True
        try:
            if self.workspace is not None:
                self.workspace.refresh()
                self.workspace.select_asset(asset.id)
                self.workspace.select_attempt(approval.attempt_number)
        finally:
            self._updating_workspace = False
        self._selected_asset_id = asset.id
        self._current_attempt = attempt
        self.viewer_stack.setCurrentWidget(self.viewer)
        self.viewer.show_attempt(self.store, set_id, attempt, image_index=0)
        self._sync_queue_controls()
        attempts: tuple[AttemptRecord, ...] = ()
        try:
            attempts = AttemptRecorder(self.store).list(set_id, asset.id)
        except AssetGenError:
            attempts = (attempt,)
        if attempts:
            self._offer_comparison_for(asset.id, attempt, attempts)
        return True

    # ------------------------------------------------------------------
    # Close handshake hooks (compatible with Task 15 MainWindow)
    # ------------------------------------------------------------------

    def wait_for_running_generation(self) -> None:
        """Choose to wait for the in-flight response to be saved."""

        self._close_after_current = False
        self._window_close_delegated = False
        if self.window is not None and hasattr(self.window, "wait_for_running_job"):
            self.window.wait_for_running_job()
        self._set_status("Waiting for the running response to be saved.")

    wait_for_running_job = wait_for_running_generation

    def close_after_current_call(self) -> None:
        """Close automatically once the running call's attempt is saved."""

        self._close_after_current = True
        if self.window is not None and hasattr(
            self.window, "close_after_running_job"
        ):
            self._window_close_delegated = True
            self.window.close_after_running_job()
            return
        self._window_close_delegated = False
        self.job_controller.cancel_queued_jobs()
        if self.job_controller.active_count == 0:
            self._close_after_current = False
            self.close_requested.emit()

    def request_window_close(self, window: Any = None) -> bool:
        target = window if window is not None else self.window
        if target is None:
            return False
        target.close()
        return not target.isVisible()
