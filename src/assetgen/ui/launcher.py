"""Landing page and project open/create flow for the AssetGen shell."""

from __future__ import annotations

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

from assetgen.domain.errors import ConflictError
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import SettingsController
from assetgen.ui.main_window import MainWindow, READ_ONLY_EXPLANATION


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
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.settings_controller = SettingsController(settings)
        if credentials is None:
            credentials = (
                window.credentials if window is not None else CredentialService()
            )
        self.credentials = credentials
        if window is None:
            window = MainWindow(settings=settings, credentials=credentials)
        else:
            window.set_credentials(credentials)
            if window.settings is None:
                window.settings = settings
                window.settings_controller = self.settings_controller
        self.window = window
        self.main_window = window
        self.window.launcher = self

        self._store: ProjectStore | None = None
        self.landing_page = self._build_landing_page()
        self.window.set_landing_widget(self.landing_page)
        self.window.window_closed.connect(self._on_window_closed)
        self.refresh_recent_projects()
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
        self.new_button.setToolTip("Create a new AssetGen project")
        self.new_button.clicked.connect(self._on_new_clicked)
        self.open_button = QPushButton("Open")
        self.open_button.setObjectName("openProjectButton")
        self.open_button.setToolTip("Open an existing AssetGen project")
        self.open_button.clicked.connect(self._on_open_clicked)
        self.import_button = QPushButton("Import")
        self.import_button.setObjectName("importProjectButton")
        self.import_button.setToolTip("Import an inventory into a project")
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

    def _on_new_clicked(self) -> None:
        selected, _selected_filter = QFileDialog.getSaveFileName(
            self.window,
            "New AssetGen project",
            "",
            "AssetGen project (*.assetgen)",
        )
        if not selected:
            return
        project_path = Path(selected)
        if project_path.suffix != ".assetgen":
            project_path = project_path.with_name(project_path.name + ".assetgen")
        name = project_path.stem or "Untitled"
        try:
            self.create_project(project_path, name)
        except Exception as exc:
            self._report_error(str(exc))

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
            previous.close()
        self.window.set_project(
            store, read_only=read_only, explanation=explanation
        )
        self.window.navigate_to("Production")

    def _record_opened_project(self, store: ProjectStore) -> None:
        self.settings_controller.add_recent_project(store.root)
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
        self, path: Path | str, *, writable: bool = True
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
            if not writable:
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

    def close_project(self) -> None:
        had_store = self._release_store()
        self.window.clear_project()
        self.window.show_landing()
        if had_store:
            self.project_closed.emit()

    def _on_window_closed(self) -> None:
        had_store = self._release_store()
        self.window.store = None
        if had_store:
            self.project_closed.emit()
