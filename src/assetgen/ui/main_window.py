"""Main Qt shell for AssetGen with real workspaces, themes, and persistence."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.sets import SetService
from assetgen.ui.controllers import MutationGate, SettingsController
from assetgen.ui.inventory.workspace import InventoryWorkspace
from assetgen.ui.production.controller import ProductionController
from assetgen.ui.production.workspace import ProductionWorkspace
from assetgen.ui.project.statistics import collect_statistics, format_usd
from assetgen.ui.project.workspace import ProjectWorkspace
from assetgen.ui.review.workspace import ReviewWorkspace
from assetgen.ui.settings_dialog import SettingsDialog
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
    """The four-destination AssetGen shell hosting the real workspaces."""

    window_closed = Signal()
    destination_changed = Signal(str)
    theme_changed = Signal(str)
    project_instantiated = Signal(str)
    project_imported = Signal(object)

    def __init__(
        self,
        settings: AppSettings | None = None,
        credentials: CredentialService | None = None,
        parent: QWidget | None = None,
        *,
        provider_factory: Callable[[], Any] | None = None,
        confirm: Callable[[str], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.settings_controller = (
            SettingsController(settings) if settings is not None else None
        )
        self.credentials = (
            credentials if credentials is not None else CredentialService()
        )
        self._provider_factory = provider_factory or self._default_provider_factory
        self.confirm = confirm
        self.launcher: Any = None
        self.store: ProjectStore | None = None
        self._project_name: str | None = None
        self._restoring = True
        self._closed_emitted = False
        self._close_after_jobs = False
        self.close_confirmation_dialog: CloseDuringJobDialog | None = None
        self._syncing_set = False
        self._updating_top_bar = False
        self._session_cost = Decimal("0")
        self._session_unknown_count = 0
        self._window_save_timer = QTimer(self)
        self._window_save_timer.setSingleShot(True)
        self._window_save_timer.setInterval(250)
        self._window_save_timer.timeout.connect(self.save_window_state)

        self.mutation_gate = MutationGate(self)
        self.mutation_gate.changed.connect(self._on_mutation_gate_changed)
        self.job_controller = JobController(self, mutation_gate=self.mutation_gate)
        self.jobs = self.job_controller
        self.job_controller.busy_changed.connect(self._on_jobs_busy_changed)

        self.placeholder_actions: list[QPushButton] = []
        self.navigation_buttons: dict[str, QPushButton] = {}
        self.nav_buttons = self.navigation_buttons
        self.workspace_pages: dict[str, QWidget] = {}
        self.current_destination: str | None = None
        self.workspaces: dict[str, QWidget] = {}
        self._workspace_hosts: dict[str, QWidget] = {}
        self.production_workspace: ProductionWorkspace | None = None
        self.review_workspace: ReviewWorkspace | None = None
        self.inventory_workspace: InventoryWorkspace | None = None
        self.project_workspace: ProjectWorkspace | None = None
        self.production_controller: ProductionController | None = None
        self.settings_dialog: SettingsDialog | None = None

        self._build_ui()
        if self.settings is not None:
            dialog = SettingsDialog(
                self.settings,
                self.credentials,
                self.settings_controller,
                parent=self,
            )
            dialog.hide()
            dialog.settings_applied.connect(self._on_settings_applied)
            dialog.provider_settings_changed.connect(
                self._on_provider_settings_changed
            )
            dialog.credentials_changed.connect(self._on_provider_settings_changed)
            self.settings_dialog = dialog
        self._restore_theme()
        self._restore_window_state()
        self._restoring = False
        self._refresh_api_key_status()
        self._sync_read_only_ui()
        self._install_workspaces(None)
        self._update_top_bar()
        self.navigate_to("Production")

    # ------------------------------------------------------------------
    # Provider factory
    # ------------------------------------------------------------------

    def _default_provider_factory(self) -> Any:
        from assetgen.generation.provider_factory import build_provider

        return build_provider(self.settings, self.credentials)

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
        self.open_settings_button = QPushButton("Settings…")
        self.open_settings_button.setObjectName("openSettingsButton")
        self.open_settings_button.setAccessibleName("Settings")
        self.open_settings_button.setToolTip(
            "Open application settings for provider, endpoint, model, theme, "
            "and external viewer"
        )
        self.open_settings_button.clicked.connect(
            lambda _checked=False: self.open_settings_dialog()
        )
        self.open_settings_shortcut = QShortcut(QKeySequence("Ctrl+,"), self)
        self.open_settings_shortcut.setContext(
            Qt.ShortcutContext.ApplicationShortcut
        )
        self.open_settings_shortcut.activated.connect(self.open_settings_dialog)
        header.addWidget(QLabel("Theme:"))
        header.addWidget(self.theme_selector)
        header.addWidget(self.open_settings_button)
        layout.addLayout(header)

        self.top_bar = QWidget(self)
        self.top_bar.setObjectName("persistentTopBar")
        top_layout = QHBoxLayout(self.top_bar)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(10)
        top_layout.addWidget(QLabel("Set:"))
        self.set_selector = QComboBox()
        self.set_selector.setObjectName("activeSetSelector")
        self.set_selector.setAccessibleName("Active asset set")
        self.set_selector.setMinimumWidth(160)
        self.set_selector.currentIndexChanged.connect(self._on_set_selector_changed)
        self.mutation_gate.register(self.set_selector)
        top_layout.addWidget(self.set_selector)
        self.progress_label = QLabel("Approved: —")
        self.progress_label.setObjectName("topBarProgressLabel")
        top_layout.addWidget(self.progress_label)
        self.model_label = QLabel("No model chosen")
        self.model_label.setObjectName("topBarModelLabel")
        top_layout.addWidget(self.model_label)
        self.activity_label = QLabel("Generation: idle")
        self.activity_label.setObjectName("topBarActivityLabel")
        top_layout.addWidget(self.activity_label)
        self.session_cost_label = QLabel("Session cost: $0.00")
        self.session_cost_label.setObjectName("topBarSessionCostLabel")
        top_layout.addWidget(self.session_cost_label)
        self.project_cost_label = QLabel("Project cost: —")
        self.project_cost_label.setObjectName("topBarProjectCostLabel")
        top_layout.addWidget(self.project_cost_label, 1)
        layout.addWidget(self.top_bar)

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
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        host = QWidget(page)
        host.setObjectName(f"workspace{name}Host")
        host_layout = QVBoxLayout(host)
        host_layout.setContentsMargins(0, 0, 0, 0)
        host_layout.setSpacing(0)
        layout.addWidget(host, 1)
        self._workspace_hosts[name] = host
        return page

    # ------------------------------------------------------------------
    # Workspace installation and wiring
    # ------------------------------------------------------------------

    def _dispose_controller(self) -> None:
        controller = self.production_controller
        if controller is None:
            return
        self.production_controller = None
        try:
            controller.dispose()
        except Exception:
            pass

    def _clear_workspace_host(self, name: str) -> None:
        host = self._workspace_hosts[name]
        layout = host.layout()
        if layout is None:
            return
        while layout.count():
            item = layout.takeAt(0)
            if item is None:
                continue
            widget = item.widget()
            if widget is not None:
                if isinstance(widget, ProductionWorkspace):
                    widget.clear_project()
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def _install_workspaces(self, store: ProjectStore | None) -> None:
        self._dispose_controller()
        for name in NAV_DESTINATIONS:
            self._clear_workspace_host(name)
        gate = self.mutation_gate
        settings = self.settings
        production = ProductionWorkspace(
            store=store,
            settings=settings,
            mutation_gate=gate,
            settings_controller=self.settings_controller,
        )
        review = ReviewWorkspace(
            store=store,
            mutation_gate=gate,
            confirm=self.confirm,
        )
        inventory = InventoryWorkspace(
            store=store,
            mutation_gate=gate,
            settings=settings,
        )
        project = ProjectWorkspace(
            store=store,
            settings=settings,
            mutation_gate=gate,
            job_controller=self.job_controller,
        )
        self.production_workspace = production
        self.review_workspace = review
        self.inventory_workspace = inventory
        self.project_workspace = project
        self.workspaces = {
            "Production": production,
            "Review": review,
            "Inventory": inventory,
            "Project": project,
        }
        for name, widget in self.workspaces.items():
            layout = self._workspace_hosts[name].layout()
            assert layout is not None
            layout.addWidget(widget)

        inventory.inventory_changed.connect(self._on_inventory_changed)
        inventory.project_instantiated.connect(self.project_instantiated.emit)
        project.active_set_changed.connect(self._on_project_set_changed)
        project.sets_changed.connect(self._on_project_sets_changed)
        project.import_completed.connect(self._on_project_imported)
        project.sync_completed.connect(lambda _report: self._update_top_bar())
        dialog = self.settings_dialog
        if dialog is not None:
            project.viewer_preference_changed.connect(
                lambda value, dialog=dialog: dialog.sync_viewer(value or None)
            )
        review.approval_revoked.connect(self._on_review_approval_revoked)
        review.review_completed.connect(self._on_review_completed)
        production.set_changed.connect(self._on_production_set_changed)

        if store is not None:
            controller = ProductionController(
                store,
                provider_factory=self._provider_factory,
                workspace=production,
                window=self,
                job_controller=self.job_controller,
                settings=settings,
                confirm=self.confirm,
            )
            self.production_controller = controller
            controller.status_changed.connect(lambda _text: self._update_top_bar())
            controller.model_changed.connect(self._on_model_changed)
            controller.generation_started.connect(self._on_generation_started)
            controller.generation_finished.connect(self._on_generation_finished)
            controller.generation_failed.connect(self._on_generation_failed)
            controller.generation_cancelled.connect(self._on_generation_cancelled)
            controller.approval_completed.connect(self._on_controller_approval)
            controller.approval_revoked.connect(self._on_controller_approval_revoked)
            project.set_manager.operation_completed.connect(
                lambda _result: self._update_top_bar()
            )
        self._populate_set_selector()
        self._update_top_bar()

    def _on_inventory_changed(self, _hash: str) -> None:
        if self.store is None:
            return
        try:
            if self.production_workspace is not None:
                self.production_workspace.refresh()
            if self.review_workspace is not None:
                self.review_workspace.attach_project(self.store)
            if self.project_workspace is not None:
                self.project_workspace.refresh()
        finally:
            self._update_top_bar()

    def _on_project_imported(self, report: object) -> None:
        self.project_imported.emit(report)

    def _on_project_set_changed(self, set_id: str) -> None:
        if self._syncing_set:
            return
        self._syncing_set = True
        try:
            if self.production_workspace is not None:
                self.production_workspace.refresh()
            if self.review_workspace is not None and self.store is not None:
                self.review_workspace.attach_project(self.store, set_id=set_id)
            if self.project_workspace is not None:
                self.project_workspace.refresh()
        finally:
            self._syncing_set = False
        self._populate_set_selector()
        self._update_top_bar()

    def _on_production_set_changed(self, set_id: str) -> None:
        if self._syncing_set:
            return
        self._syncing_set = True
        try:
            if self.project_workspace is not None:
                self.project_workspace.refresh()
            if self.review_workspace is not None and self.store is not None:
                self.review_workspace.attach_project(self.store, set_id=set_id)
        finally:
            self._syncing_set = False
        self._populate_set_selector()
        self._update_top_bar()

    def _on_project_sets_changed(self) -> None:
        if self.store is not None:
            try:
                name = self.store.load_config().name
            except Exception:
                name = self._project_name
            if isinstance(name, str) and name:
                self._project_name = name
                self.project_label.setText(f"Project: {name}")
                self._update_window_title()
        self._populate_set_selector()
        self._update_top_bar()

    def _on_review_approval_revoked(
        self, _set_id: str, _asset_id: str, _approval: object
    ) -> None:
        if self.production_workspace is not None:
            self.production_workspace.refresh()
        if self.project_workspace is not None:
            self.project_workspace.refresh()
        self._update_top_bar()

    def _on_review_completed(
        self, _set_id: str, _asset_id: str, _attempt: int, _reviewer: str
    ) -> None:
        if self.production_workspace is not None:
            self.production_workspace.refresh()
        if self.project_workspace is not None:
            self.project_workspace.refresh()
        self._update_top_bar()

    def _on_controller_approval(
        self, _set_id: str, _asset_id: str, _approval: object
    ) -> None:
        if self.review_workspace is not None:
            self.review_workspace.refresh()
        if self.project_workspace is not None:
            self.project_workspace.refresh()
        self._update_top_bar()

    def _on_controller_approval_revoked(
        self, _set_id: str, _asset_id: str, _approval: object
    ) -> None:
        if self.review_workspace is not None:
            self.review_workspace.refresh()
        if self.project_workspace is not None:
            self.project_workspace.refresh()
        self._update_top_bar()

    # ------------------------------------------------------------------
    # Persistent top bar
    # ------------------------------------------------------------------

    def _populate_set_selector(self) -> None:
        self._updating_top_bar = True
        try:
            self.set_selector.blockSignals(True)
            self.set_selector.clear()
            active = None
            if self.store is not None:
                try:
                    stats = collect_statistics(self.store)
                    for item in stats.sets:
                        self.set_selector.addItem(
                            f"{item.set_id} — {item.name}", item.set_id
                        )
                        if item.active:
                            active = item.set_id
                    active = active or stats.active_set_id
                except Exception:
                    active = None
                if self.set_selector.count() == 0:
                    try:
                        active = self.store.load_config().active_set
                    except Exception:
                        active = None
                    if active:
                        self.set_selector.addItem(active, active)
            if active is not None:
                index = self.set_selector.findData(active)
                if index >= 0:
                    self.set_selector.setCurrentIndex(index)
            writable = self.store is not None and self.store.writable
            self.mutation_gate.set_writable_enabled(self.set_selector, writable)
        finally:
            self.set_selector.blockSignals(False)
            self._updating_top_bar = False

    def _on_set_selector_changed(self, index: int) -> None:
        if self._updating_top_bar or self.store is None:
            return
        set_id = self.set_selector.itemData(index)
        if not isinstance(set_id, str) or not set_id:
            return
        if not self.store.writable:
            self._populate_set_selector()
            return
        try:
            current = self.store.load_config().active_set
        except Exception:
            current = None
        if current != set_id:
            production = self.production_workspace
            if (
                production is not None
                and getattr(production, "store", None) is self.store
            ):
                # switch_set persists the previous set's UI state and refreshes
                # the workspace through its normal set_changed signal.
                self._syncing_set = True
                try:
                    switched = production.switch_set(set_id)
                finally:
                    self._syncing_set = False
                if not switched:
                    self._populate_set_selector()
                    return
                if self.review_workspace is not None:
                    self.review_workspace.attach_project(self.store, set_id=set_id)
                if self.project_workspace is not None:
                    self.project_workspace.refresh()
                self._populate_set_selector()
                self._update_top_bar()
                return
            try:
                SetService(self.store).switch(set_id)
            except AssetGenError:
                pass
        self._syncing_set = True
        try:
            if self.production_workspace is not None:
                self.production_workspace.refresh()
            if self.review_workspace is not None:
                self.review_workspace.attach_project(self.store, set_id=set_id)
            if self.project_workspace is not None:
                self.project_workspace.refresh()
        finally:
            self._syncing_set = False
        self._populate_set_selector()
        self._update_top_bar()

    def _update_top_bar(self) -> None:
        if self._updating_top_bar:
            return
        self._updating_top_bar = True
        try:
            controller = self.production_controller
            model_id = (
                controller.chosen_model_id
                if controller is not None and controller.chosen_model_id
                else (self.settings.model_id if self.settings is not None else None)
            )
            self.model_label.setText(
                f"Model: {model_id}" if model_id else "No model chosen"
            )
            cost_text = f"Session cost: {format_usd(self._session_cost)}"
            if self._session_unknown_count:
                noun = (
                    "attempt"
                    if self._session_unknown_count == 1
                    else "attempts"
                )
                cost_text += (
                    f" · {self._session_unknown_count} {noun} with unknown cost"
                )
            self.session_cost_label.setText(cost_text)
            if controller is not None and controller.is_generating:
                running = controller.running_generation_count
                queued = controller.queued_generation_count
                busy_total = controller.active_generation_count
                if running:
                    text = f"Generation: running {running}"
                    if queued:
                        text += f", queued {queued}"
                else:
                    text = f"Generation: queued {busy_total}"
                self.activity_label.setText(text)
            else:
                self.activity_label.setText("Generation: idle")
            if self.store is None:
                self.progress_label.setText("Approved: —")
                self.project_cost_label.setText("Project cost: —")
                return
            try:
                stats = collect_statistics(self.store)
            except Exception as exc:  # pragma: no cover - defensive UI
                self.progress_label.setText("Approved: —")
                self.project_cost_label.setText(f"Project cost unavailable: {exc}")
                return
            active = stats.active_set
            if active is not None:
                self.progress_label.setText(
                    f"Approved: {active.approved_count}/{active.asset_count}"
                )
            else:
                self.progress_label.setText("Approved: —")
            self.project_cost_label.setText(stats.project_cost_text)
        finally:
            self._updating_top_bar = False

    def _on_generation_started(self, _set_id: str, _asset_id: str) -> None:
        self._update_top_bar()

    def _on_generation_finished(
        self, _set_id: str, _asset_id: str, _attempt_number: int
    ) -> None:
        controller = self.production_controller
        record = controller.last_record if controller is not None else None
        if record is not None:
            if record.cost_usd is not None:
                self._session_cost += Decimal(str(record.cost_usd))
            else:
                self._session_unknown_count += 1
        if self.project_workspace is not None:
            self.project_workspace.statistics_view.refresh()
        self._update_top_bar()

    def _on_generation_failed(self, _set_id: str, _asset_id: str, _exc: object) -> None:
        self._update_top_bar()

    def _on_generation_cancelled(self, _set_id: str, _asset_id: str) -> None:
        self._update_top_bar()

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
        reason = str(explanation) if explanation else ""
        if not read_only:
            reason = ""
        elif not reason:
            reason = READ_ONLY_EXPLANATION
        self.mutation_gate.set_read_only(bool(read_only), reason)
        self.store = store
        try:
            name = store.load_config().name
        except Exception:
            name = store.root.name
        self._project_name = name
        self.project_label.setText(f"Project: {name}")
        self._install_workspaces(store)
        self._sync_read_only_ui()
        self._update_window_title()

    def clear_project(self) -> None:
        self._dispose_controller()
        self.store = None
        self._project_name = None
        self.project_label.setText("No project open")
        self.set_read_only(False)
        self._install_workspaces(None)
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
        if self.settings_dialog is not None:
            self.settings_dialog.sync_theme(validated)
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

        self._window_save_timer.stop()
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

    def _schedule_window_save(self) -> None:
        if self._restoring or self.settings_controller is None:
            return
        self._window_save_timer.start()

    def resize(self, *args, **kwargs) -> None:  # noqa: D401 - Qt override helper
        super().resize(*args, **kwargs)
        if not getattr(self, "_restoring", True):
            self._schedule_window_save()

    def move(self, *args, **kwargs) -> None:  # noqa: D401 - Qt override helper
        super().move(*args, **kwargs)
        if not getattr(self, "_restoring", True):
            self._schedule_window_save()

    def setGeometry(self, *args, **kwargs) -> None:  # noqa: N802 - Qt helper
        super().setGeometry(*args, **kwargs)
        if not getattr(self, "_restoring", True):
            self._schedule_window_save()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if not self._restoring:
            self._schedule_window_save()

    def moveEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().moveEvent(event)
        if not self._restoring:
            self._schedule_window_save()

    def focusOutEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().focusOutEvent(event)
        if not self._restoring:
            self.save_window_state()

    # ------------------------------------------------------------------
    # Settings dialog
    # ------------------------------------------------------------------

    def open_settings_dialog(self) -> SettingsDialog | None:
        dialog = self.settings_dialog
        if dialog is None:
            return None
        dialog.load_values()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _on_settings_applied(self) -> None:
        settings = self.settings
        if settings is None:
            return
        previous_theme = ThemeManager.current_mode()
        previous_selector = self.theme_selector.currentData()
        try:
            mode = ThemeManager.validate_mode(settings.theme)
        except ValueError:
            mode = "system"
        ThemeManager.apply(mode)
        index = self.theme_selector.findData(mode)
        if index >= 0 and self.theme_selector.currentIndex() != index:
            self.theme_selector.blockSignals(True)
            self.theme_selector.setCurrentIndex(index)
            self.theme_selector.blockSignals(False)
        if mode != previous_theme or mode != previous_selector:
            self.theme_changed.emit(mode)
        workspace = self.project_workspace
        if workspace is not None:
            viewer = settings.viewer
            workspace.viewer_edit.setText(viewer or "")
            workspace.viewer_status_label.setText(
                f"External viewer: {viewer}"
                if viewer
                else "External viewer: system default"
            )
        controller = self.production_controller
        if controller is not None:
            controller.apply_default_model(settings.model_id)
        self._update_top_bar()

    def _on_provider_settings_changed(self) -> None:
        controller = self.production_controller
        if controller is not None:
            controller.invalidate_provider()

    def _on_model_changed(self, model_id: str) -> None:
        dialog = self.settings_dialog
        if dialog is not None:
            dialog.sync_default_model(model_id or None)
        self._update_top_bar()

    # ------------------------------------------------------------------
    # API key entry
    # ------------------------------------------------------------------

    def set_credentials(self, credentials: CredentialService) -> None:
        self.credentials = credentials
        if self.settings_dialog is not None:
            self.settings_dialog.set_credentials(credentials)
        self._refresh_api_key_status()

    def _refresh_api_key_status(self) -> None:
        if self.settings_dialog is not None:
            self.settings_dialog.refresh_api_key_status()

    def api_key_status_text(self) -> str:
        if self.settings_dialog is not None:
            return self.settings_dialog.api_key_status_text()
        return "OpenRouter API key not configured."

    def save_api_key(self) -> None:
        if self.settings_dialog is not None:
            self.settings_dialog.save_api_key()

    def clear_api_key(self) -> None:
        if self.settings_dialog is not None:
            self.settings_dialog.clear_api_key()
            return
        self.credentials.set_openrouter_key(None, remember=False)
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
            self._update_top_bar()
            return
        self._update_top_bar()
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
        if self.production_workspace is not None:
            self.production_workspace.persist_state()
        self.save_window_state()
        event.accept()
        if not self._closed_emitted:
            self._closed_emitted = True
            self.window_closed.emit()
