"""Landing page and project open/create/import flow for the AssetGen shell."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError, ConflictError, ValidationFailed
from assetgen.domain.models import GroupDefinition
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.project.inventory import InventoryService
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import SettingsController
from assetgen.ui.main_window import MainWindow, READ_ONLY_EXPLANATION
from assetgen.ui.new_project import NewProjectDialog
from assetgen.ui.project.import_wizard import ExitWoundImportWizard


class ProjectLauncher(QObject):
    """Own the landing screen and single-writer project open/create behavior."""

    project_opened = Signal(object)
    project_closed = Signal()
    error_occurred = Signal(str)
    import_requested = Signal()

    def __init__(
        self,
        settings: AppSettings,
        credentials: CredentialService | None = None,
        window: MainWindow | None = None,
        parent: QObject | None = None,
        *,
        provider_factory: Callable[[], Any] | None = None,
        confirm: Callable[[str], bool] | None = None,
        import_source_chooser: Callable[[], Path | str | None] | None = None,
        import_document_chooser: Callable[[], Path | str | None] | None = None,
        import_destination_chooser: Callable[[], Path | str | None] | None = None,
        new_project_path_chooser: Callable[[], Path | str | None] | None = None,
        new_project_inventory_file_chooser: Callable[[], Path | str | None] | None = None,
        templates_dir: Path | str | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.settings_controller = SettingsController(settings)
        if credentials is None:
            credentials = (
                window.credentials if window is not None else CredentialService()
            )
        self.credentials = credentials
        self._import_source_chooser = import_source_chooser
        self._import_document_chooser = import_document_chooser
        self._import_destination_chooser = import_destination_chooser
        self._new_project_path_chooser = new_project_path_chooser
        self._new_project_inventory_file_chooser = new_project_inventory_file_chooser
        self._templates_dir = templates_dir
        if window is None:
            window = MainWindow(
                settings=settings,
                credentials=credentials,
                provider_factory=provider_factory,
                confirm=confirm,
            )
        else:
            window.set_credentials(credentials)
            if window.settings is None:
                window.settings = settings
                window.settings_controller = self.settings_controller
            if provider_factory is not None:
                window._provider_factory = provider_factory
            if confirm is not None:
                window.confirm = confirm
        self.window = window
        self.main_window = window
        self.window.launcher = self
        self.window.window_closed.connect(self._on_window_closed)
        self.window.project_instantiated.connect(self._on_project_instantiated)
        self.window.project_imported.connect(self._on_project_imported)

        self._store: ProjectStore | None = None
        self.new_project_dialog: NewProjectDialog | None = None
        self.import_wizard: ExitWoundImportWizard | None = None
        self.landing_page = self._build_landing_page()
        self.window.set_landing_widget(self.landing_page)
        self.refresh_recent_projects()
        if self.restore_last_project() is None:
            self.window.show_landing()

    # ------------------------------------------------------------------
    # Landing widgets
    # ------------------------------------------------------------------

    def _build_landing_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("projectLauncherPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(32, 32, 32, 32)
        layout.setSpacing(12)

        title = QLabel("AssetGen")
        title.setObjectName("launcherTitleLabel")
        font = QFont(title.font())
        font.setBold(True)
        font.setPointSize(max(font.pointSize() + 8, 18))
        title.setFont(font)
        layout.addWidget(title)

        subtitle = QLabel(
            "Create a new project, open an existing project, or continue a "
            "recent project."
        )
        subtitle.setObjectName("launcherSubtitleLabel")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        recent_label = QLabel("Recent projects")
        recent_label.setObjectName("recentProjectsLabel")
        layout.addWidget(recent_label)

        self.recent_list = QListWidget()
        self.recent_list.setObjectName("recentProjectsList")
        self.recent_list.setMinimumHeight(140)
        self.recent_list.itemDoubleClicked.connect(self._on_recent_double_clicked)
        self.recent_projects_list = self.recent_list
        layout.addWidget(self.recent_list)

        self.landing_error_label = QLabel("")
        self.landing_error_label.setObjectName("launcherErrorLabel")
        self.landing_error_label.setWordWrap(True)
        self.landing_error_label.setVisible(False)
        layout.addWidget(self.landing_error_label)

        buttons = QHBoxLayout()
        self.new_button = QPushButton("New")
        self.new_button.setObjectName("newProjectButton")
        self.new_button.setProperty("primary", True)
        self.new_button.setToolTip(
            "Create a new blank project, a project from a template, or a "
            "project from LLM-authored inventory text"
        )
        self.new_button.clicked.connect(self._on_new_clicked)
        self.open_button = QPushButton("Open")
        self.open_button.setObjectName("openProjectButton")
        self.open_button.setToolTip("Open an existing AssetGen project")
        self.open_button.clicked.connect(self._on_open_clicked)
        self.import_button = QPushButton("Import")
        self.import_button.setObjectName("importProjectButton")
        self.import_button.setToolTip("Import an Exit Wound checkout into a new project")
        self.import_button.clicked.connect(self._on_import_clicked)
        self.new_project_button = self.new_button
        self.open_project_button = self.open_button
        self.import_project_button = self.import_button
        buttons.addWidget(self.new_button)
        buttons.addWidget(self.open_button)
        buttons.addWidget(self.import_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addStretch(1)
        return page

    def refresh_recent_projects(self) -> None:
        self.recent_list.clear()
        for recent in self.settings.recent_projects:
            item = QListWidgetItem(recent)
            item.setData(Qt.ItemDataRole.UserRole, recent)
            item.setToolTip(recent)
            self.recent_list.addItem(item)

    @property
    def recent_projects(self) -> list[str]:
        return list(self.settings.recent_projects)

    def _report_error(self, message: str) -> None:
        self.landing_error_label.setText(message)
        self.landing_error_label.setVisible(True)
        self.error_occurred.emit(message)

    # ------------------------------------------------------------------
    # New project flows
    # ------------------------------------------------------------------

    def _on_new_clicked(self) -> None:
        self.open_new_project_dialog()

    def open_new_project_dialog(self) -> NewProjectDialog:
        if self.new_project_dialog is not None:
            try:
                self.new_project_dialog.close()
            except Exception:
                pass
        dialog = NewProjectDialog(
            self.settings,
            submit_callback=self._submit_new_project,
            path_chooser=self._new_project_path_chooser,
            inventory_file_chooser=self._new_project_inventory_file_chooser,
            templates_dir=self._templates_dir,
            parent=self.window,
        )
        dialog.template_picker.project_instantiated.connect(
            lambda path, picker=dialog.template_picker: self._on_template_instantiated(
                path, picker
            )
        )
        dialog.finished.connect(
            lambda _result, source=dialog: self._clear_new_project_dialog(source)
        )
        self.new_project_dialog = dialog
        dialog.open()
        return dialog

    def _clear_new_project_dialog(self, dialog: NewProjectDialog) -> None:
        if self.new_project_dialog is dialog:
            self.new_project_dialog = None

    def _submit_new_project(
        self, mode: str, name: str, path: Path, text: str
    ) -> str | None:
        try:
            if mode == "blank":
                self.create_project(path, name)
            elif mode == "llm":
                self.create_project_from_inventory_text(path, name, text)
            else:
                return f"unsupported new-project mode {mode!r}"
        except Exception as exc:  # noqa: BLE001 - returned as readable dialog error
            return str(exc) or type(exc).__name__
        return None

    def create_project_from_inventory_text(
        self, path: Path | str, name: str, text: str
    ) -> ProjectStore:
        """Validate LLM-authored text and create a project with canonical inventory."""

        if not isinstance(text, str) or text.strip() == "":
            raise ValidationFailed("inventory text must not be empty")
        result = parse_inventory(text)
        if result.diagnostics:
            details = "; ".join(
                f"[{diagnostic.code}] {diagnostic.message}"
                for diagnostic in result.diagnostics
            )
            raise ValidationFailed(f"inventory text is invalid: {details}")
        canonical = write_inventory(result.assets)
        project_path = Path(path)
        existed_before = project_path.exists()
        store = ProjectStore.create(project_path, name)
        try:
            group_ids: list[str] = []
            for asset in result.assets:
                for group_id in asset.groups:
                    if group_id not in group_ids:
                        group_ids.append(group_id)
            if group_ids:
                from dataclasses import replace as dataclass_replace

                config = store.load_config()
                store.save_config(
                    dataclass_replace(
                        config,
                        groups=tuple(
                            GroupDefinition(id=group_id, display_name=group_id)
                            for group_id in group_ids
                        ),
                    )
                )
            InventoryService(store).replace_inventory(
                canonical,
                expected_hash=store.inventory_hash(),
                actor="Operator",
            )
        except BaseException:
            try:
                store.close()
            except Exception:
                pass
            if not existed_before:
                shutil.rmtree(project_path, ignore_errors=True)
            raise
        self._attach_store(store, read_only=False, explanation="")
        self._record_opened_project(store)
        return store

    def _on_template_instantiated(self, path: str, picker: Any = None) -> None:
        store = getattr(picker, "last_instantiated_store", None) if picker is not None else None
        if picker is not None:
            picker.last_instantiated_store = None
        try:
            if (
                isinstance(store, ProjectStore)
                and not getattr(store, "_closed", False)
                and Path(store.root).resolve(strict=False)
                == Path(path).expanduser().resolve(strict=False)
            ):
                self.attach_store(store)
            else:
                if store is not None:
                    try:
                        store.close()
                    except Exception:
                        pass
                self.open_project(path)
        except Exception as exc:  # noqa: BLE001 - launcher error surface
            self._report_error(f"Could not open template project: {exc}")

    # ------------------------------------------------------------------
    # Import flow
    # ------------------------------------------------------------------

    def _on_open_clicked(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self.window, "Open AssetGen project"
        )
        if not selected:
            return
        try:
            self.open_project(Path(selected))
        except Exception as exc:
            self._report_error(str(exc))

    def _on_import_clicked(self) -> None:
        self.import_requested.emit()
        self.open_import_wizard()

    def open_import_wizard(self) -> ExitWoundImportWizard | None:
        if self.import_wizard is not None:
            try:
                if self.import_wizard.isVisible():
                    self.import_wizard.raise_()
                    self.import_wizard.activateWindow()
                    return self.import_wizard
            except RuntimeError:
                self.import_wizard = None
        wizard = ExitWoundImportWizard(
            self.window,
            job_controller=self.window.job_controller,
            mutation_gate=self.window.mutation_gate,
            source_chooser=self._import_source_chooser,
            document_chooser=self._import_document_chooser,
            destination_chooser=self._import_destination_chooser,
        )
        wizard.import_completed.connect(self._on_import_report)
        wizard.import_failed.connect(self._report_error)
        wizard.finished.connect(
            lambda _result=0, source=wizard: self._clear_import_wizard(source)
        )
        self.import_wizard = wizard
        wizard.show()
        return wizard

    def _clear_import_wizard(self, wizard: ExitWoundImportWizard) -> None:
        if self.import_wizard is wizard:
            self.import_wizard = None

    def _on_import_report(self, report: object) -> None:
        destination = getattr(report, "destination", None)
        if destination is None:
            self._report_error("Import completed without a project destination.")
            return
        try:
            self.open_project(destination)
        except Exception as exc:  # noqa: BLE001 - launcher error surface
            self._report_error(
                f"Import completed but the new project could not be opened: {exc}"
            )

    def _on_project_imported(self, report: object) -> None:
        self._on_import_report(report)

    def _on_project_instantiated(self, path: str) -> None:
        picker = None
        inventory = getattr(self.window, "inventory_workspace", None)
        if inventory is not None:
            picker = getattr(inventory, "template_picker", None)
        self._on_template_instantiated(path, picker)

    def _on_recent_double_clicked(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.ItemDataRole.UserRole) or item.text()
        try:
            self.open_recent(path)
        except Exception as exc:
            self._report_error(str(exc))

    # ------------------------------------------------------------------
    # Project lifecycle
    # ------------------------------------------------------------------

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def project_store(self) -> ProjectStore | None:
        return self._store

    @property
    def current_store(self) -> ProjectStore | None:
        return self._store

    def show(self) -> None:
        self.window.show()

    def _release_store(self) -> bool:
        store = self._store
        if store is None:
            return False
        self._store = None
        store.close()
        return True

    def _attach_store(
        self,
        store: ProjectStore,
        *,
        read_only: bool,
        explanation: str,
    ) -> None:
        previous = self._store
        self._store = store
        if previous is not None and previous is not store:
            try:
                previous.close()
            except Exception:
                pass
        self.window.set_project(
            store, read_only=read_only, explanation=explanation
        )
        self.window.navigate_to("Production")

    def attach_store(self, store: ProjectStore) -> ProjectStore:
        """Adopt an already-open store (for example a template instantiation)."""

        if not isinstance(store, ProjectStore):
            raise TypeError("attach_store requires a ProjectStore")
        if self._store is not store:
            self._attach_store(store, read_only=False, explanation="")
            self._record_opened_project(store)
        else:
            self.window.set_project(store, read_only=False, explanation="")
            self.window.navigate_to("Production")
        return store

    def _record_opened_project(self, store: ProjectStore) -> None:
        self.settings_controller.add_recent_project(store.root)
        self.settings_controller.set_last_project(store.root)
        self.refresh_recent_projects()
        self.project_opened.emit(store)

    def create_project(self, path: Path | str, name: str) -> ProjectStore:
        """Create a blank project and attach it to the shell."""

        project_path = Path(path)
        store = ProjectStore.create(project_path, name)
        self._attach_store(store, read_only=False, explanation="")
        self._record_opened_project(store)
        return store

    def open_project(
        self,
        path: Path | str,
        *,
        writable: bool = True,
        fallback_read_only: bool = True,
    ) -> ProjectStore:
        """Open a project, falling back to read-only when the writer lock is held."""

        project_path = Path(path)
        resolved = project_path.expanduser().resolve(strict=False)
        existing = self._store
        if existing is not None and existing.root == resolved:
            # Reuse the current attachment when the requested mode matches;
            # otherwise release our own lock before reopening it.
            if bool(writable) == existing.writable:
                self.window.set_project(
                    existing,
                    read_only=not existing.writable,
                    explanation=(
                        READ_ONLY_EXPLANATION if not existing.writable else ""
                    ),
                )
                self.window.navigate_to("Production")
                self._record_opened_project(existing)
                return existing
            self._release_store()

        read_only = not bool(writable)
        explanation = (
            "Project opened read-only: you cannot generate, edit, approve, or "
            "synchronize."
            if read_only
            else ""
        )
        try:
            store = ProjectStore.open(project_path, writable=bool(writable))
        except ConflictError:
            if not writable or not fallback_read_only:
                raise
            # Another instance holds the exclusive writer lock.  Open without
            # acquiring the lock and disable every mutating action; never try
            # a silent write.
            store = ProjectStore.open(project_path, writable=False)
            read_only = True
            explanation = READ_ONLY_EXPLANATION
        self._attach_store(store, read_only=read_only, explanation=explanation)
        self._record_opened_project(store)
        return store

    def open_recent(self, path: Path | str) -> ProjectStore:
        return self.open_project(Path(path))

    open_recent_project = open_recent

    def restore_last_project(self) -> ProjectStore | None:
        """Restore the last-open project if available and lock-safe."""

        last = self.settings_controller.last_project
        if not last:
            return None
        path = Path(last)
        if not path.is_dir():
            self.settings_controller.set_last_project(None)
            return None
        try:
            return self.open_project(path, fallback_read_only=False)
        except ConflictError:
            self._report_error(
                "The last project is open in another AssetGen window. "
                "Close that window or open the project here read-only."
            )
            self.window.show_landing()
            return None
        except Exception as exc:  # noqa: BLE001 - fallback to landing
            self._report_error(
                f"Could not restore the last project {path}: {exc}"
            )
            self.window.show_landing()
            return None

    def close_project(self) -> None:
        had_store = self._release_store()
        self.settings_controller.set_last_project(None)
        self.window.clear_project()
        self.window.show_landing()
        if had_store:
            self.project_closed.emit()

    def _on_window_closed(self) -> None:
        had_store = self._release_store()
        self.window.store = None
        if had_store:
            self.project_closed.emit()
