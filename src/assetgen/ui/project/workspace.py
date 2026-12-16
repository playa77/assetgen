"""Embeddable Project workspace: sets, costs, sync dialog, and import wizard."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError
from assetgen.importers import ImportReport
from assetgen.integrations import SyncReport
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import JobController, MutationGate
from assetgen.ui.project.import_wizard import ExitWoundImportWizard
from assetgen.ui.project.sets import SetManager
from assetgen.ui.project.statistics import StatisticsView
from assetgen.ui.project.sync_dialog import SyncDialog
from assetgen.ui.theme import ThemeManager

__all__ = ["ProjectWorkspace"]

READ_ONLY_FALLBACK_MESSAGE = (
    "This project is read-only in this window; mutating actions are disabled "
    "while inspection remains available."
)


class ProjectWorkspace(QWidget):
    """Embeddable Project destination hosting sets, costs, import, and sync."""

    active_set_changed = Signal(str)
    project_attached = Signal(object)
    import_completed = Signal(object)
    sync_completed = Signal(object)
    error_occurred = Signal(str)

    def __init__(
        self,
        store: ProjectStore | None = None,
        settings: AppSettings | None = None,
        mutation_gate: MutationGate | None = None,
        job_controller: JobController | None = None,
        parent: QWidget | None = None,
        *,
        folder_chooser: Callable[[], Path | str | None] | None = None,
        fingerprint: Callable[[Path], str] | None = None,
        source_chooser: Callable[[], Path | str | None] | None = None,
        document_chooser: Callable[[], Path | str | None] | None = None,
        destination_chooser: Callable[[], Path | str | None] | None = None,
        actor: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("projectWorkspace")
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self._owns_jobs = job_controller is None
        self._jobs = (
            job_controller if job_controller is not None else JobController(self)
        )
        self.settings = settings
        self._store: ProjectStore | None = None
        self._actor = actor
        self._folder_chooser = folder_chooser
        self._fingerprint = fingerprint
        self._source_chooser = source_chooser
        self._document_chooser = document_chooser
        self._destination_chooser = destination_chooser
        self.sync_dialog: SyncDialog | None = None
        self.import_wizard: ExitWoundImportWizard | None = None
        self.last_import_report: ImportReport | None = None
        self.last_sync_report: SyncReport | None = None

        self.set_manager = SetManager(
            store=None,
            mutation_gate=self._gate,
            job_controller=self._jobs,
            actor=actor,
        )
        self.set_manager_widget = self.set_manager
        self.statistics_view = StatisticsView()
        self.statistics = self.statistics_view

        self._build_ui()
        self._connect_signals()
        self._update_gate_banner()
        if store is not None:
            self.attach_project(store, settings=settings)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        self.heading_label = QLabel("Project")
        self.heading_label.setObjectName("projectHeadingLabel")
        font = self.heading_label.font()
        font.setBold(True)
        self.heading_label.setFont(font)
        header.addWidget(self.heading_label)
        header.addSpacing(12)
        self.project_label = QLabel("Project: none")
        self.project_label.setObjectName("projectNameLabel")
        header.addWidget(self.project_label)
        header.addSpacing(12)
        self.active_set_label = QLabel("Active set: none")
        self.active_set_label.setObjectName("projectActiveSetLabel")
        header.addWidget(self.active_set_label)
        header.addStretch(1)
        self.open_sync_button = QPushButton("Export / sync active set…")
        self.open_sync_button.setObjectName("openSyncButton")
        self.open_sync_button.setToolTip(
            "Open target connection and previewed sync / export"
        )
        self.open_import_button = QPushButton("Import Exit Wound…")
        self.open_import_button.setObjectName("openImportButton")
        self.open_import_button.setToolTip(
            "Open the one-time Exit Wound import planner and wizard"
        )
        header.addWidget(self.open_sync_button)
        header.addWidget(self.open_import_button)
        layout.addLayout(header)

        self.read_only_banner = QLabel("")
        self.read_only_banner.setObjectName("projectReadOnlyBanner")
        self.read_only_banner.setWordWrap(True)
        self.read_only_banner.setStyleSheet(
            f"background-color: {tokens['warning']}; "
            f"color: {tokens['on_warning']}; border-radius: 4px; padding: 6px;"
        )
        self.read_only_banner.setVisible(False)
        layout.addWidget(self.read_only_banner)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("projectTabs")
        self.tabs.addTab(self.set_manager, "Sets")
        self.tabs.addTab(self.statistics_view, "Progress and costs")
        self.sets_tab_index = 0
        self.statistics_tab_index = 1
        layout.addWidget(self.tabs, 1)

        self.status_label = QLabel("")
        self.status_label.setObjectName("projectStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.status_label.setStyleSheet(f"color: {tokens['text_muted']};")
        layout.addWidget(self.status_label)

    def _connect_signals(self) -> None:
        self._gate.changed.connect(self._on_gate_changed)
        self.open_sync_button.clicked.connect(
            lambda _checked=False: self.open_sync_dialog()
        )
        self.open_import_button.clicked.connect(
            lambda _checked=False: self.open_import_wizard()
        )
        self.set_manager.active_set_changed.connect(
            self._on_active_set_changed
        )
        self.set_manager.sets_changed.connect(self._on_sets_changed)
        self.set_manager.status_message.connect(self._on_child_status)
        self.set_manager.error_occurred.connect(self.error_occurred.emit)

    # ------------------------------------------------------------------
    # Context
    # ------------------------------------------------------------------

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def job_controller(self) -> Any:
        return self._jobs

    @property
    def mutation_gate(self) -> MutationGate:
        return self._gate

    @property
    def active_set(self) -> str | None:
        if self._store is None:
            return None
        try:
            return self._store.load_config().active_set
        except AssetGenError:
            return None

    def attach_project(
        self,
        store: ProjectStore,
        *,
        settings: AppSettings | None = None,
    ) -> None:
        if self.sync_dialog is not None:
            try:
                self.sync_dialog.close()
            except Exception:
                pass
            self.sync_dialog = None
        if self.import_wizard is not None:
            try:
                self.import_wizard.close()
            except Exception:
                pass
            self.import_wizard = None
        self._store = store
        if settings is not None:
            self.settings = settings
        self.set_manager.attach_project(store)
        self.statistics_view.attach_project(store)
        self.status_label.clear()
        self._update_context_labels()
        self.project_attached.emit(store)

    def refresh(self) -> None:
        self.set_manager.refresh()
        self.statistics_view.refresh()
        self._update_context_labels()

    def _update_context_labels(self) -> None:
        store = self._store
        if store is None:
            self.project_label.setText("Project: none")
            self.active_set_label.setText("Active set: none")
            return
        try:
            config = store.load_config()
            name = config.name
            active = config.active_set
        except AssetGenError:
            name = store.root.name
            active = None
        self.project_label.setText(f"Project: {name}")
        self.active_set_label.setText(f"Active set: {active or 'none'}")

    def _on_active_set_changed(self, set_id: str) -> None:
        self._update_context_labels()
        self.statistics_view.refresh()
        if self.sync_dialog is not None:
            try:
                self.sync_dialog.set_active_set(set_id)
            except Exception:
                pass
        self.active_set_changed.emit(set_id)

    def _on_sets_changed(self) -> None:
        self._update_context_labels()
        self.statistics_view.refresh()

    def _on_child_status(self, message: str) -> None:
        self.status_label.setText(message)

    # ------------------------------------------------------------------
    # Read-only gate
    # ------------------------------------------------------------------

    @property
    def read_only(self) -> bool:
        return self._gate.read_only

    def _on_gate_changed(self, _read_only: bool) -> None:
        self._update_gate_banner()

    def _update_gate_banner(self) -> None:
        if self._gate.read_only:
            reason = self._gate.reason or READ_ONLY_FALLBACK_MESSAGE
            self.read_only_banner.setText(reason)
            self.read_only_banner.setVisible(True)
        else:
            self.read_only_banner.setVisible(False)

    # ------------------------------------------------------------------
    # Sync and import access
    # ------------------------------------------------------------------

    def _report_error(self, message: str) -> None:
        self.status_label.setText(message)
        self.error_occurred.emit(message)

    def open_sync_dialog(self) -> SyncDialog | None:
        if self._store is None:
            self._report_error("Open a project before exporting or syncing.")
            return None
        if self.settings is None:
            self._report_error(
                "Application settings are required to connect external targets."
            )
            return None
        if self.sync_dialog is not None:
            existing = self.sync_dialog
            try:
                if not existing.isVisible():
                    existing.show()
                existing.raise_()
                existing.activateWindow()
                return existing
            except RuntimeError:
                self.sync_dialog = None
        dialog = SyncDialog(
            self._store,
            self.settings,
            job_controller=self._jobs,
            mutation_gate=self._gate,
            parent=self,
            set_id=self.active_set,
            folder_chooser=self._folder_chooser,
            fingerprint=self._fingerprint,
        )
        dialog.sync_completed.connect(self._on_sync_completed)
        dialog.sync_failed.connect(self._on_sync_failed)
        dialog.finished.connect(
            lambda _result=0, created=dialog: self._clear_sync_dialog(created)
        )
        self.sync_dialog = dialog
        dialog.show()
        return dialog

    def _clear_sync_dialog(self, dialog: SyncDialog) -> None:
        if self.sync_dialog is dialog:
            self.sync_dialog = None

    def open_import_wizard(self) -> ExitWoundImportWizard | None:
        if self._store is None:
            self._report_error("Open a project before importing a checkout.")
            return None
        if self.import_wizard is not None:
            existing = self.import_wizard
            try:
                if not existing.isVisible():
                    existing.show()
                existing.raise_()
                existing.activateWindow()
                return existing
            except RuntimeError:
                self.import_wizard = None
        wizard = ExitWoundImportWizard(
            self,
            job_controller=self._jobs,
            mutation_gate=self._gate,
            source_chooser=self._source_chooser,
            document_chooser=self._document_chooser,
            destination_chooser=self._destination_chooser,
        )
        wizard.import_completed.connect(self._on_import_completed)
        wizard.import_failed.connect(self._on_import_failed)
        wizard.finished.connect(
            lambda _result=0, created=wizard: self._clear_import_wizard(created)
        )
        self.import_wizard = wizard
        wizard.show()
        return wizard

    def _clear_import_wizard(self, wizard: ExitWoundImportWizard) -> None:
        if self.import_wizard is wizard:
            self.import_wizard = None

    def _on_sync_completed(self, report: object) -> None:
        if isinstance(report, SyncReport):
            self.last_sync_report = report
            self.status_label.setText(
                f"Sync committed for set {report.set_id} "
                f"(plan {report.plan_hash[:12]})."
            )
        self.sync_completed.emit(report)

    def _on_sync_failed(self, message: str) -> None:
        self.status_label.setText(f"Sync failed: {message}")
        self.error_occurred.emit(message)

    def _on_import_completed(self, report: object) -> None:
        if isinstance(report, ImportReport):
            self.last_import_report = report
            self.status_label.setText(
                f"Import complete: committed project at {report.destination}"
            )
        self.import_completed.emit(report)

    def _on_import_failed(self, message: str) -> None:
        self.status_label.setText(f"Import failed: {message}")
        self.error_occurred.emit(message)
