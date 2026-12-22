"""Embeddable Project workspace: sets, costs, sync dialog, and import wizard."""

from __future__ import annotations

import hashlib
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError
from assetgen.domain.project import Event, utc_now
from assetgen.formats.jsonio import dumps_json, read_json
from assetgen.importers import ImportReport
from assetgen.integrations import SyncReport
from assetgen.integrations.generic import (
    GENERIC_FOLDER_ADAPTER_ID,
    GenericFolderExporter,
    ZipExportResult,
)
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
    sets_changed = Signal()
    viewer_preference_changed = Signal(str)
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
        zip_chooser: Callable[[], Path | str | None] | None = None,
        folder_opener: Callable[[Path], Any] | None = None,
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
        self._zip_chooser = zip_chooser
        self._folder_opener = folder_opener
        self.sync_dialog: SyncDialog | None = None
        self.import_wizard: ExitWoundImportWizard | None = None
        self.last_import_report: ImportReport | None = None
        self.last_sync_report: SyncReport | None = None
        self.last_zip_result: ZipExportResult | None = None
        self.zip_export_error: str | None = None
        self.zip_export_ok = False
        self._zip_pending: tuple[str, Path] | None = None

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
        self.export_zip_button = QPushButton("Export zip…")
        self.export_zip_button.setObjectName("exportZipButton")
        self.export_zip_button.setToolTip(
            "Export approved exports and a plain-text manifest to a zip archive"
        )
        self.open_exports_button = QPushButton("Open exports folder")
        self.open_exports_button.setObjectName("openExportsFolderButton")
        self.open_exports_button.setToolTip(
            "Open the active set's internal exports folder"
        )
        header.addWidget(self.open_sync_button)
        header.addWidget(self.open_import_button)
        header.addWidget(self.export_zip_button)
        header.addWidget(self.open_exports_button)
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
        self.tabs.addTab(self._build_activity_tab(), "Activity")
        self.tabs.addTab(self._build_settings_tab(), "Settings")
        self.sets_tab_index = 0
        self.statistics_tab_index = 1
        self.activity_tab_index = 2
        self.settings_tab_index = 3
        layout.addWidget(self.tabs, 1)

        self.status_label = QLabel("")
        self.status_label.setObjectName("projectStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.status_label.setStyleSheet(f"color: {tokens['text_muted']};")
        layout.addWidget(self.status_label)

    def _build_activity_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("projectActivityTab")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.activity_heading = QLabel("Project activity")
        row.addWidget(self.activity_heading)
        row.addStretch(1)
        self.refresh_activity_button = QPushButton("Refresh activity")
        self.refresh_activity_button.setObjectName("refreshActivityButton")
        row.addWidget(self.refresh_activity_button)
        layout.addLayout(row)
        self.activity_table = QTableWidget(0, 4, page)
        self.activity_table.setObjectName("projectActivityTable")
        self.activity_table.setHorizontalHeaderLabels(
            ["Timestamp", "Event", "Actor", "Details"]
        )
        self.activity_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.activity_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.activity_table.verticalHeader().setVisible(False)
        self.activity_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.activity_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.activity_table, 1)
        self.activity_view = self.activity_table
        self._gate.register(self.export_zip_button)
        return page

    def _build_settings_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("projectSettingsTab")
        layout = QVBoxLayout(page)
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        self.project_name_edit = QLineEdit()
        self.project_name_edit.setObjectName("projectNameEdit")
        self.project_name_edit.setAccessibleName("Project name")
        self.rename_project_button = QPushButton("Rename project")
        self.rename_project_button.setObjectName("renameProjectButton")
        self.rename_project_button.setProperty("mutating", True)
        grid.addWidget(QLabel("Project name:"), 0, 0)
        grid.addWidget(self.project_name_edit, 0, 1)
        grid.addWidget(self.rename_project_button, 0, 2)

        self.viewer_edit = QLineEdit()
        self.viewer_edit.setObjectName("viewerCommandEdit")
        self.viewer_edit.setAccessibleName("External viewer command")
        self.viewer_edit.setPlaceholderText(
            "Optional desktop viewer executable path (blank uses the system opener)"
        )
        self.save_viewer_button = QPushButton("Save viewer preference")
        self.save_viewer_button.setObjectName("saveViewerButton")
        grid.addWidget(QLabel("External viewer:"), 1, 0)
        grid.addWidget(self.viewer_edit, 1, 1)
        grid.addWidget(self.save_viewer_button, 1, 2)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        self.viewer_status_label = QLabel("")
        self.viewer_status_label.setObjectName("viewerPreferenceStatusLabel")
        self.viewer_status_label.setWordWrap(True)
        layout.addWidget(self.viewer_status_label)
        layout.addStretch(1)
        self._gate.register(self.rename_project_button)
        return page

    def _connect_signals(self) -> None:
        self._gate.changed.connect(self._on_gate_changed)
        self.open_sync_button.clicked.connect(
            lambda _checked=False: self.open_sync_dialog()
        )
        self.open_import_button.clicked.connect(
            lambda _checked=False: self.open_import_wizard()
        )
        self.export_zip_button.clicked.connect(
            lambda _checked=False: self.export_zip()
        )
        self.open_exports_button.clicked.connect(
            lambda _checked=False: self.open_internal_exports_folder()
        )
        self.refresh_activity_button.clicked.connect(
            lambda _checked=False: self.refresh_activity()
        )
        self.rename_project_button.clicked.connect(
            lambda _checked=False: self.rename_project()
        )
        self.save_viewer_button.clicked.connect(
            lambda _checked=False: self.save_viewer_preference()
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
        self.last_zip_result = None
        self.zip_export_error = None
        self.zip_export_ok = False
        self._zip_pending = None
        self.set_manager.attach_project(store)
        self.statistics_view.attach_project(store)
        self.status_label.clear()
        self._update_context_labels()
        self.refresh_activity()
        self._update_mutation_controls()
        if self.settings is not None:
            self.viewer_edit.setText(self.settings.viewer or "")
        self.project_name_edit.setText(
            self._store.load_config().name
        )
        self.project_attached.emit(store)

    def refresh(self) -> None:
        self.set_manager.refresh()
        self.statistics_view.refresh()
        self._update_context_labels()
        self.refresh_activity()
        self._update_mutation_controls()

    def _update_mutation_controls(self) -> None:
        store_ok = self._store is not None
        writable = bool(store_ok and self._store.writable)
        self._gate.set_writable_enabled(self.export_zip_button, writable)
        self._gate.set_writable_enabled(self.rename_project_button, writable)
        self.open_exports_button.setEnabled(store_ok)

    def refresh_activity(self) -> None:
        table = self.activity_table
        table.setRowCount(0)
        if self._store is None:
            return
        try:
            events = self._store.events.read()
        except AssetGenError as exc:
            self.status_label.setText(f"Activity unavailable: {exc}")
            return
        table.setRowCount(len(events))
        for row, event in enumerate(events):
            try:
                detail = dumps_json(event.payload)
            except Exception:
                detail = str(event.payload)
            values = (
                event.timestamp,
                event.type,
                event.actor or "—",
                detail,
            )
            for column, value in enumerate(values):
                table.setItem(row, column, QTableWidgetItem(value))

    def rename_project(self, name: str | None = None) -> bool:
        if self._store is None:
            self._report_error("No project is open.")
            return False
        if self._gate.read_only or not self._store.writable:
            self._report_error("Project is read-only; rename is disabled.")
            return False
        new_name = (
            name.strip()
            if isinstance(name, str)
            else self.project_name_edit.text().strip()
        )
        if not new_name:
            self._report_error("Project name must not be empty.")
            return False
        config = self._store.load_config()
        old_name = config.name
        if new_name == old_name:
            self.status_label.setText("Project name is unchanged.")
            return True
        try:
            new_config = replace(config, name=new_name)
            self._store.save_config(new_config)
            self._store.append_event(
                Event(
                    id=f"evt-{uuid4().hex}",
                    type="project.renamed",
                    actor=self._actor or "Operator",
                    payload={
                        "old_name": old_name,
                        "new_name": new_name,
                        "timestamp": utc_now(),
                    },
                )
            )
        except (AssetGenError, OSError) as exc:
            self._report_error(str(exc))
            return False
        self.project_name_edit.setText(new_name)
        self._update_context_labels()
        self.refresh_activity()
        self.status_label.setText(f"Renamed project to {new_name!r}.")
        self.sets_changed.emit()
        return True

    def save_viewer_preference(self, viewer: str | None = None) -> bool:
        if self.settings is None:
            self._report_error(
                "Application settings are unavailable for viewer configuration."
            )
            return False
        if viewer is None:
            text = self.viewer_edit.text().strip()
            value = text if text else None
        else:
            value = viewer.strip() if isinstance(viewer, str) and viewer.strip() else None
        try:
            self.settings.viewer = value
            self.settings.save()
        except (AssetGenError, OSError, ValueError) as exc:
            self._report_error(f"Cannot save viewer preference: {exc}")
            return False
        self.viewer_edit.setText(value or "")
        self.viewer_status_label.setText(
            f"External viewer: {value}" if value else "External viewer: system default"
        )
        self.status_label.setText("Saved external viewer preference.")
        self.viewer_preference_changed.emit(value or "")
        return True

    def open_internal_exports_folder(self) -> bool:
        if self._store is None:
            self._report_error("Open a project before opening the exports folder.")
            return False
        set_id = self.active_set
        if not set_id:
            self._report_error("No active set is available.")
            return False
        try:
            folder = self._store.paths.exports_dir(set_id)
        except AssetGenError as exc:
            self._report_error(str(exc))
            return False
        if not folder.is_dir():
            self._report_error(
                f"No exports folder exists yet for set {set_id!r}."
            )
            return False
        try:
            if self._folder_opener is not None:
                opened = self._folder_opener(folder)
            else:
                opened = QDesktopServices.openUrl(
                    QUrl.fromLocalFile(str(folder))
                )
        except Exception as exc:  # noqa: BLE001 - terminal UI error path
            self._report_error(f"Cannot open exports folder: {exc}")
            return False
        if opened is False:
            self._report_error("Could not open the exports folder.")
            return False
        self.status_label.setText(f"Opened exports folder {folder}.")
        return True

    def _choose_zip_path(self) -> Path | None:
        if self._zip_chooser is not None:
            selected = self._zip_chooser()
        else:
            selected, _filter = QFileDialog.getSaveFileName(
                self,
                "Export approved set as zip",
                "approved-exports.zip",
                "Zip archives (*.zip)",
            )
        if selected is None or str(selected) == "":
            return None
        path = Path(selected)
        if path.suffix.lower() != ".zip":
            path = path.with_name(path.name + ".zip")
        return path

    def export_zip(self, path: Path | str | None = None) -> bool:
        if self._store is None:
            self._report_error("No project is open.")
            return False
        if self._gate.read_only or not self._store.writable:
            self._report_error("Project is read-only; zip export is disabled.")
            return False
        set_id = self.active_set
        if not set_id:
            self._report_error("No active set is available.")
            return False
        target = Path(path) if path is not None else self._choose_zip_path()
        if target is None:
            self.status_label.setText("Zip export cancelled.")
            return False
        if target.suffix.lower() != ".zip":
            target = target.with_name(target.name + ".zip")
        self.last_zip_result = None
        self.zip_export_error = None
        self.zip_export_ok = False
        self._zip_pending = (set_id, target)
        self.status_label.setText(f"Exporting zip to {target}…")
        exporter = GenericFolderExporter(self._store)
        store = self._store

        def work() -> Any:
            return exporter.export_zip(set_id, target)

        def on_success(result: Any) -> None:
            pending = self._zip_pending
            self._zip_pending = None
            if pending is None:
                self._on_zip_failure("Zip export completed without a pending target.")
                return
            pending_set, pending_path = pending
            error = self._verify_zip_committed(
                result, pending_set, pending_path
            )
            if error:
                self._on_zip_failure(error)
                return
            self.last_zip_result = result
            self.zip_export_ok = True
            self.status_label.setText(
                f"Exported {len(result.entries)} approved asset(s) to "
                f"{pending_path} with manifest {result.manifest_name}."
            )

        def on_failure(exc: BaseException) -> None:
            self._zip_pending = None
            self._on_zip_failure(str(exc) or type(exc).__name__)

        try:
            self._jobs.submit(work, on_success, on_failure)
        except Exception as exc:  # noqa: BLE001 - terminal UI error path
            self._zip_pending = None
            self._on_zip_failure(str(exc) or type(exc).__name__)
            return False
        return True

    def _verify_zip_committed(
        self, result: Any, set_id: str, target: Path
    ) -> str | None:
        if not isinstance(result, ZipExportResult):
            return "Zip worker returned no valid export result."
        if result.set_id != set_id:
            return "Zip export result belongs to a different set."
        try:
            reported = Path(result.zip_path).expanduser().resolve(strict=False)
        except OSError as exc:
            return f"Zip result path is invalid: {exc}"
        if reported != target.expanduser().resolve(strict=False):
            return "Zip export result path does not match the requested target."
        if not target.is_file() or target.is_symlink():
            return f"Committed zip file is missing: {target}"
        try:
            with zipfile.ZipFile(target, "r") as archive:
                names = set(archive.namelist())
                if archive.testzip() is not None:
                    return "Committed zip archive failed CRC verification."
                if result.manifest_name not in names:
                    return "Committed zip archive is missing its manifest."
                manifest_text = archive.read(result.manifest_name).decode("utf-8")
                for entry in result.entries:
                    if entry.destination not in names:
                        return (
                            f"Committed zip archive is missing {entry.destination}."
                        )
                    data = archive.read(entry.destination)
                    digest = hashlib.sha256(data).hexdigest()
                    if digest != entry.sha256:
                        return (
                            f"Committed zip entry {entry.destination} does not "
                            "match its recorded SHA-256."
                        )
                    if entry.sha256 not in manifest_text:
                        return (
                            f"Committed zip manifest is missing {entry.destination}."
                        )
        except (OSError, zipfile.BadZipFile, UnicodeDecodeError, KeyError) as exc:
            return f"Committed zip verification failed: {exc}"
        return None

    def _on_zip_failure(self, message: str) -> None:
        self.zip_export_ok = False
        self.zip_export_error = message
        self.last_zip_result = None
        self.status_label.setText(f"Zip export failed: {message}")
        self.error_occurred.emit(message)

    def detect_sync_adapter_id(self) -> str | None:
        if self._store is None:
            return None
        try:
            config = self._store.load_config()
            adapters = config.export_adapters
            if isinstance(adapters, Mapping):
                for key, value in adapters.items():
                    if isinstance(key, str) and key == "exitwound":
                        return "exitwound"
                    if isinstance(value, Mapping) and (
                        value.get("adapter_id") == "exitwound"
                        or value.get("type") == "exitwound"
                    ):
                        return "exitwound"
            set_id = config.active_set
            integration_path = self._store.paths.integration_file(set_id)
            if integration_path.is_file() and not integration_path.is_symlink():
                raw = read_json(integration_path)
                if isinstance(raw, Mapping):
                    adapter = raw.get("adapter")
                    if (
                        isinstance(adapter, Mapping)
                        and adapter.get("id") == "exitwound"
                    ):
                        return "exitwound"
        except (AssetGenError, OSError):
            return None
        return None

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
        self.sets_changed.emit()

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
        self._update_mutation_controls()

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
            adapter_id=self.detect_sync_adapter_id(),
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
