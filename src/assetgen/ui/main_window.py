"""Main Qt shell for AssetGen with navigation, themes, settings, and API keys."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import MutationGate, SettingsController
from assetgen.ui.theme import ThemeManager
from assetgen.ui.workers import JobController, JobId

NAV_DESTINATIONS: tuple[str, ...] = (
    "Production",
    "Review",
    "Inventory",
    "Project",
)

READ_ONLY_EXPLANATION = (
    "This project is open for writing in another AssetGen window. It is open "
    "read-only here: you cannot generate, edit, approve, or synchronize until "
    "the other window closes."
)

_PLACEHOLDER_DESCRIPTIONS: dict[str, str] = {
    "Production": (
        "Production workspace placeholder: the asset browser, prompt editor, "
        "viewer, comparison, and approval actions arrive in later tasks."
    ),
    "Review": (
        "Review workspace placeholder: assigned reviewers, review queues, and "
        "attributable history arrive in later tasks."
    ),
    "Inventory": (
        "Inventory workspace placeholder: structured editing, raw text "
        "validation, dependencies, groups, and templates arrive in later tasks."
    ),
    "Project": (
        "Project workspace placeholder: sets, costs, import, export, and "
        "synchronization arrive in later tasks."
    ),
}

_PLACEHOLDER_ACTIONS: dict[str, tuple[str, ...]] = {
    "Production": ("Generate", "Compare", "Approve"),
    "Review": ("Request review", "Approve"),
    "Inventory": ("Save inventory", "Restore revision"),
    "Project": ("Switch set", "Preview sync"),
}


class CloseDuringJobDialog(QDialog):
    """Non-blocking confirmation shown when closing with an active job."""

    wait_requested = Signal()
    close_after_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("AssetGen")
        self.setModal(False)
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        self.message_label = QLabel(
            "A background job is still running.\n\n"
            "Wait for the response to be saved, or close automatically after "
            "the current call finishes."
        )
        self.message_label.setWordWrap(True)
        self.message_label.setObjectName("closeDuringJobMessage")
        layout.addWidget(self.message_label)

        buttons = QHBoxLayout()
        self.wait_button = QPushButton("Wait for the response to be saved")
        self.wait_button.setProperty("primary", True)
        self.wait_button.setObjectName("waitForResponseButton")
        self.close_after_button = QPushButton("Close after the current call")
        self.close_after_button.setObjectName("closeAfterCurrentCallButton")
        self.wait_button.clicked.connect(
            lambda checked=False: self.wait_requested.emit()
        )
        self.close_after_button.clicked.connect(
            lambda checked=False: self.close_after_requested.emit()
        )
        buttons.addWidget(self.wait_button)
        buttons.addWidget(self.close_after_button)
        layout.addLayout(buttons)


class MainWindow(QMainWindow):
    """The four-destination AssetGen shell ready for workspace widgets."""

    window_closed = Signal()
    destination_changed = Signal(str)
    theme_changed = Signal(str)

    def __init__(
        self,
        settings: AppSettings | None = None,
        credentials: CredentialService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.settings_controller = (
            SettingsController(settings) if settings is not None else None
        )
        self.credentials = (
            credentials if credentials is not None else CredentialService()
        )
        self.launcher: Any = None
        self.store: ProjectStore | None = None
        self._project_name: str | None = None
        self._restoring = True
        self._closed_emitted = False
        self._close_after_jobs = False
        self.close_confirmation_dialog: CloseDuringJobDialog | None = None

        self.job_controller = JobController(self)
        self.jobs = self.job_controller
        self.job_controller.busy_changed.connect(self._on_jobs_busy_changed)

        self.mutation_gate = MutationGate(self)
        self.mutation_gate.changed.connect(self._on_mutation_gate_changed)

        self.placeholder_actions: list[QPushButton] = []
        self.navigation_buttons: dict[str, QPushButton] = {}
        self.nav_buttons = self.navigation_buttons
        self.workspace_pages: dict[str, QWidget] = {}
        self.current_destination: str | None = None

        self._build_ui()
        self._restore_theme()
        self._restore_window_state()
        self._restoring = False
        self._refresh_api_key_status()
        self._sync_read_only_ui()
        self.navigate_to("Production")

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.setMinimumSize(900, 600)
        self.resize(1200, 800)
        central = QWidget(self)
        central.setObjectName("centralWidget")
        self.central_widget = central
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        self.title_label = QLabel("AssetGen")
        title_font = QFont(self.title_label.font())
        title_font.setBold(True)
        title_font.setPointSize(max(title_font.pointSize() + 4, 14))
        self.title_label.setFont(title_font)
        self.title_label.setObjectName("appTitleLabel")
        self.project_label = QLabel("No project open")
        self.project_label.setObjectName("projectLabel")
        header.addWidget(self.title_label)
        header.addSpacing(12)
        header.addWidget(self.project_label)
        header.addStretch(1)

        self.theme_selector = QComboBox()
        self.theme_selector.setObjectName("themeSelector")
        self.theme_selector.addItem("System", "system")
        self.theme_selector.addItem("Light", "light")
        self.theme_selector.addItem("Dark", "dark")
        self.theme_selector.setAccessibleName("Theme")
        self.theme_selector.setToolTip("Switch between system, light, and dark themes")
        header.addWidget(QLabel("Theme:"))
        header.addWidget(self.theme_selector)
        layout.addLayout(header)

        self.read_only_banner = QLabel(READ_ONLY_EXPLANATION)
        self.read_only_banner.setObjectName("readOnlyBanner")
        self.read_only_banner.setWordWrap(True)
        self.read_only_banner.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.read_only_banner.setVisible(False)
        layout.addWidget(self.read_only_banner)

        nav_layout = QHBoxLayout()
        nav_layout.setSpacing(6)
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        for index, name in enumerate(NAV_DESTINATIONS):
            button = QPushButton(name)
            button.setObjectName(f"nav{name}")
            button.setCheckable(True)
            button.setAccessibleName(f"{name} workspace")
            button.setToolTip(f"Open the {name} workspace")
            button.clicked.connect(
                lambda checked=False, destination=name: self.navigate_to(destination)
            )
            self._nav_group.addButton(button, index)
            self.navigation_buttons[name] = button
            nav_layout.addWidget(button)
        nav_layout.addStretch(1)
        layout.addLayout(nav_layout)

        self.content_stack = QStackedWidget()
        self.content_stack.setObjectName("contentStack")
        self.stack = self.content_stack
        layout.addWidget(self.content_stack, 1)

        default_landing = QWidget()
        default_landing.setObjectName("landingPage")
        landing_layout = QVBoxLayout(default_landing)
        landing_layout.addStretch(1)
        landing_title = QLabel("Welcome to AssetGen")
        landing_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        landing_title.setObjectName("landingTitleLabel")
        landing_title.setFont(title_font)
        landing_layout.addWidget(landing_title)
        landing_hint = QLabel("Open or create an AssetGen project to begin.")
        landing_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        landing_hint.setObjectName("landingHintLabel")
        landing_layout.addWidget(landing_hint)
        landing_layout.addStretch(1)
        self.landing_page = default_landing
        self.content_stack.addWidget(default_landing)

        for name in NAV_DESTINATIONS:
            page = self._build_workspace_page(name)
            self.workspace_pages[name] = page
            self.content_stack.addWidget(page)

        self.theme_selector.currentIndexChanged.connect(
            self._on_theme_index_changed
        )

    def _build_workspace_page(self, name: str) -> QWidget:
        page = QWidget()
        page.setObjectName(f"workspace{name}Page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        heading = QLabel(f"{name} workspace")
        heading.setObjectName(f"{name}WorkspaceTitle")
        heading_font = QFont(heading.font())
        heading_font.setBold(True)
        heading_font.setPointSize(max(heading_font.pointSize() + 2, 12))
        heading.setFont(heading_font)
        layout.addWidget(heading)

        description = QLabel(_PLACEHOLDER_DESCRIPTIONS[name])
        description.setObjectName(f"{name}WorkspaceDescription")
        description.setWordWrap(True)
        layout.addWidget(description)

        actions_row = QHBoxLayout()
        page_buttons: list[QPushButton] = []
        for label in _PLACEHOLDER_ACTIONS[name]:
            button = QPushButton(label)
            slug = "".join(part.capitalize() for part in label.split())
            button.setObjectName(f"{name}Action{slug}")
            button.setProperty("mutating", True)
            if label == "Generate":
                button.setProperty("primary", True)
            button.setToolTip(f"{label} (placeholder until the workspace is implemented)")
            self.register_mutating_action(button)
            self.placeholder_actions.append(button)
            page_buttons.append(button)
            actions_row.addWidget(button)
        actions_row.addStretch(1)
        layout.addLayout(actions_row)
        page.placeholder_buttons = page_buttons  # type: ignore[attr-defined]

        if name == "Project":
            layout.addWidget(self._build_api_key_group())
        layout.addStretch(1)
        return page

    def _build_api_key_group(self) -> QGroupBox:
        group = QGroupBox("OpenRouter API key")
        group.setObjectName("apiKeyGroup")
        layout = QVBoxLayout(group)

        info = QLabel(
            "OPENROUTER_API_KEY takes precedence when set, then an OS keyring "
            "entry if remembered, then this hidden session field. The key is "
            "never written into project files or the ordinary settings JSON."
        )
        info.setWordWrap(True)
        info.setObjectName("apiKeyInfoLabel")
        layout.addWidget(info)

        self.api_key_edit = QLineEdit()
        self.api_key_edit.setObjectName("apiKeyEdit")
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("OpenRouter API key")
        self.api_key_edit.setAccessibleName("OpenRouter API key")
        self.api_key_edit.setAccessibleDescription(
            "Hidden password field for the OpenRouter API key"
        )
        self.api_key_field = self.api_key_edit
        self.api_key_edit.returnPressed.connect(self.save_api_key)
        layout.addWidget(self.api_key_edit)

        self.api_key_remember = QCheckBox("Remember in system keyring")
        self.api_key_remember.setObjectName("apiKeyRemember")
        self.api_key_remember.setChecked(False)
        layout.addWidget(self.api_key_remember)

        button_row = QHBoxLayout()
        self.api_key_save_button = QPushButton("Save key")
        self.api_key_save_button.setObjectName("apiKeySaveButton")
        self.api_key_save_button.setProperty("primary", True)
        self.api_key_save_button.clicked.connect(self.save_api_key)
        self.api_key_clear_button = QPushButton("Clear key")
        self.api_key_clear_button.setObjectName("apiKeyClearButton")
        self.api_key_clear_button.clicked.connect(self.clear_api_key)
        button_row.addWidget(self.api_key_save_button)
        button_row.addWidget(self.api_key_clear_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        self.api_key_status_label = QLabel("No OpenRouter API key configured.")
        self.api_key_status_label.setObjectName("apiKeyStatusLabel")
        self.api_key_status_label.setWordWrap(True)
        layout.addWidget(self.api_key_status_label)
        return group

    # ------------------------------------------------------------------
    # Navigation and project state
    # ------------------------------------------------------------------

    def navigate_to(self, destination: str) -> QWidget:
        if destination not in self.workspace_pages:
            raise ValueError(f"unknown workspace destination: {destination!r}")
        page = self.workspace_pages[destination]
        self.content_stack.setCurrentWidget(page)
        button = self.navigation_buttons[destination]
        if not button.isChecked():
            button.setChecked(True)
        self.current_destination = destination
        self.destination_changed.emit(destination)
        return page

    def show_landing(self) -> None:
        self.content_stack.setCurrentWidget(self.landing_page)
        self._nav_group.setExclusive(False)
        for button in self.navigation_buttons.values():
            button.setChecked(False)
        self._nav_group.setExclusive(True)
        self.current_destination = None

    def set_landing_widget(self, widget: QWidget) -> None:
        old = self.landing_page
        index = self.content_stack.indexOf(old)
        if index < 0:
            index = 0
        was_current = self.content_stack.currentWidget() is old
        self.content_stack.insertWidget(index, widget)
        self.content_stack.removeWidget(old)
        old.setParent(None)
        old.deleteLater()
        self.landing_page = widget
        if was_current:
            self.content_stack.setCurrentWidget(widget)

    def set_project(
        self,
        store: ProjectStore,
        *,
        read_only: bool | None = None,
        explanation: str = "",
    ) -> None:
        if read_only is None:
            read_only = not store.writable
        self.store = store
        try:
            name = store.load_config().name
        except Exception:
            name = store.root.name
        self._project_name = name
        self.project_label.setText(f"Project: {name}")
        self.set_read_only(read_only, explanation)
        self._update_window_title()

    def clear_project(self) -> None:
        self.store = None
        self._project_name = None
        self.project_label.setText("No project open")
        self.set_read_only(False)
        self._update_window_title()

    def _update_window_title(self) -> None:
        title = "AssetGen"
        if self.store is not None:
            name = self._project_name or self.store.root.name
            title = f"{name} — AssetGen"
            if self.read_only:
                title = f"{title} (Read-only)"
        self.setWindowTitle(title)

    # ------------------------------------------------------------------
    # Read-only gate
    # ------------------------------------------------------------------

    @property
    def read_only(self) -> bool:
        return self.mutation_gate.read_only

    @property
    def is_read_only(self) -> bool:
        return self.mutation_gate.read_only

    @property
    def writable(self) -> bool:
        return not self.mutation_gate.read_only

    @property
    def can_mutate(self) -> bool:
        return self.mutation_gate.can_mutate

    def register_mutating_action(self, target: Any) -> Any:
        return self.mutation_gate.register(target)

    def mutating_actions(self) -> tuple[Any, ...]:
        return self.mutation_gate.registered_targets()

    def set_read_only(self, read_only: bool, explanation: str = "") -> None:
        reason = str(explanation) if explanation else ""
        if not read_only:
            reason = ""
        elif not reason:
            reason = READ_ONLY_EXPLANATION
        self.mutation_gate.set_read_only(bool(read_only), reason)
        # set_read_only emits on the gate when state/reason changed; ensure the
        # banner is synchronized even when set to the same value.
        self._sync_read_only_ui()

    def _on_mutation_gate_changed(self, read_only: bool) -> None:
        self._sync_read_only_ui()

    def _sync_read_only_ui(self) -> None:
        if self.mutation_gate.read_only:
            text = self.mutation_gate.reason or READ_ONLY_EXPLANATION
            self.read_only_banner.setText(text)
            self.read_only_banner.setVisible(True)
        else:
            self.read_only_banner.setVisible(False)
        self._update_window_title()

    # ------------------------------------------------------------------
    # Theme and window settings
    # ------------------------------------------------------------------

    def _restore_theme(self) -> None:
        mode = self.settings.theme if self.settings is not None else "system"
        try:
            ThemeManager.apply(mode)
        except ValueError:
            mode = "system"
            ThemeManager.apply(mode)
        index = self.theme_selector.findData(mode)
        if index >= 0:
            self.theme_selector.blockSignals(True)
            self.theme_selector.setCurrentIndex(index)
            self.theme_selector.blockSignals(False)

    def _on_theme_index_changed(self, index: int) -> None:
        mode = self.theme_selector.itemData(index)
        if isinstance(mode, str):
            self.set_theme(mode)

    def set_theme(self, mode: str) -> None:
        validated = ThemeManager.validate_mode(mode)
        ThemeManager.apply(validated)
        if self.settings_controller is not None:
            self.settings_controller.set_theme(validated)
        elif self.settings is not None:
            self.settings.theme = validated
            self.settings.save()
        index = self.theme_selector.findData(validated)
        if index >= 0 and self.theme_selector.currentIndex() != index:
            self.theme_selector.blockSignals(True)
            self.theme_selector.setCurrentIndex(index)
            self.theme_selector.blockSignals(False)
        self.theme_changed.emit(validated)

    def _restore_window_state(self) -> None:
        state = self.settings.window_state if self.settings is not None else {}
        width = state.get("width")
        height = state.get("height")
        if (
            isinstance(width, int)
            and not isinstance(width, bool)
            and width > 0
            and isinstance(height, int)
            and not isinstance(height, bool)
            and height > 0
        ):
            self.resize(
                max(width, self.minimumWidth()),
                max(height, self.minimumHeight()),
            )
        x = state.get("x")
        y = state.get("y")
        if (
            isinstance(x, int)
            and not isinstance(x, bool)
            and isinstance(y, int)
            and not isinstance(y, bool)
        ):
            self.move(x, y)

    def save_window_state(self) -> None:
        """Persist the current window geometry, merging unknown settings."""

        if self.settings_controller is None:
            return
        self.settings_controller.update_window_state(
            {
                "width": int(self.width()),
                "height": int(self.height()),
                "x": int(self.x()),
                "y": int(self.y()),
            }
        )

    def resize(self, *args, **kwargs) -> None:  # noqa: D401 - Qt override helper
        super().resize(*args, **kwargs)
        if not getattr(self, "_restoring", True):
            self.save_window_state()

    def move(self, *args, **kwargs) -> None:  # noqa: D401 - Qt override helper
        super().move(*args, **kwargs)
        if not getattr(self, "_restoring", True):
            self.save_window_state()

    def setGeometry(self, *args, **kwargs) -> None:  # noqa: N802 - Qt helper
        super().setGeometry(*args, **kwargs)
        if not getattr(self, "_restoring", True):
            self.save_window_state()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if not self._restoring:
            self.save_window_state()

    def moveEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().moveEvent(event)
        if not self._restoring:
            self.save_window_state()

    # ------------------------------------------------------------------
    # API key entry
    # ------------------------------------------------------------------

    def set_credentials(self, credentials: CredentialService) -> None:
        self.credentials = credentials
        self._refresh_api_key_status()

    def _refresh_api_key_status(self) -> None:
        try:
            configured = self.credentials.get_openrouter_key() is not None
        except Exception:
            configured = False
        if configured:
            self.api_key_status_label.setText(
                "OpenRouter API key configured (hidden; never saved in "
                "settings)."
            )
        else:
            self.api_key_status_label.setText(
                "No OpenRouter API key configured."
            )

    def api_key_status_text(self) -> str:
        return self.api_key_status_label.text()

    def save_api_key(self) -> None:
        value = self.api_key_edit.text()
        remember = bool(self.api_key_remember.isChecked())
        self.credentials.set_openrouter_key(value if value.strip() else None, remember)
        self.api_key_edit.clear()
        self._refresh_api_key_status()

    def clear_api_key(self) -> None:
        self.credentials.set_openrouter_key(None, remember=False)
        self.api_key_edit.clear()
        self._refresh_api_key_status()

    # ------------------------------------------------------------------
    # Background jobs and close handling
    # ------------------------------------------------------------------

    def submit_job(
        self,
        work: Callable[[], Any],
        on_success: Callable[[Any], None] | None = None,
        on_failure: Callable[[BaseException], None] | None = None,
        *,
        control: Any = None,
    ) -> JobId:
        if control is not None:
            return self.job_controller.run_with_control(
                control, work, on_success, on_failure
            )
        return self.job_controller.submit(work, on_success, on_failure)

    def _show_close_confirmation(self) -> None:
        dialog = self.close_confirmation_dialog
        if dialog is not None and dialog.isVisible():
            dialog.raise_()
            return
        dialog = CloseDuringJobDialog(self)
        dialog.wait_requested.connect(self.wait_for_running_job)
        dialog.close_after_requested.connect(self.close_after_running_job)
        dialog.finished.connect(
            lambda result, source=dialog: self._clear_close_dialog(source)
        )
        self.close_confirmation_dialog = dialog
        dialog.show()

    def _clear_close_dialog(self, dialog: CloseDuringJobDialog) -> None:
        if self.close_confirmation_dialog is dialog:
            self.close_confirmation_dialog = None

    def wait_for_running_job(self) -> None:
        self._close_after_jobs = False
        dialog = self.close_confirmation_dialog
        self.close_confirmation_dialog = None
        if dialog is not None and dialog.isVisible():
            dialog.close()

    def close_after_running_job(self) -> None:
        self._close_after_jobs = True
        dialog = self.close_confirmation_dialog
        self.close_confirmation_dialog = None
        if dialog is not None and dialog.isVisible():
            dialog.close()
        self.job_controller.cancel_queued_jobs()
        if self.job_controller.active_count == 0 and not self._closed_emitted:
            self._close_after_jobs = False
            self.close()

    def _on_jobs_busy_changed(self, busy: bool) -> None:
        if busy:
            return
        if self._close_after_jobs:
            self._close_after_jobs = False
            self.close()
            return
        dialog = self.close_confirmation_dialog
        if dialog is not None and dialog.isVisible():
            self.close_confirmation_dialog = None
            dialog.close()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self.job_controller.active_count > 0:
            event.ignore()
            if not self._close_after_jobs:
                self._show_close_confirmation()
            return
        self.save_window_state()
        event.accept()
        if not self._closed_emitted:
            self._closed_emitted = True
            self.window_closed.emit()
