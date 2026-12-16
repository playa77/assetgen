"""Three-pane production workspace connecting browser, details, and actions."""

from __future__ import annotations

import copy
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QLabel,
    QMenuBar,
    QSplitter,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from assetgen.approval import ApprovalService
from assetgen.domain.errors import AssetGenError, ConflictError, ValidationFailed
from assetgen.domain.models import AssetDefinition
from assetgen.generation.references import ReferenceLoader
from assetgen.generation.service import AttemptRecorder
from assetgen.project.inventory import InventoryService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository
from assetgen.sets import SetService
from assetgen.ui.controllers import MutationGate, SettingsController
from assetgen.ui.production.asset_browser import AssetBrowser
from assetgen.ui.production.details import AssetDetailsPane
from assetgen.ui.production.viewmodels import (
    GENERATION_SORT,
    PRESENTATION_LIST,
    STATUS_ALL,
    VALID_PRESENTATIONS,
    VALID_SORT_MODES,
    VALID_STATUS_FILTERS,
    attempt_display,
)

WORKSPACE_STATE_KEY = "production_workspace"
STATE_SCHEMA_VERSION = 1
DEFAULT_SPLITTER_SIZES: tuple[int, int, int] = (280, 640, 380)
PROMPT_SAVE_CONFLICT_MESSAGE = (
    "Save conflict: the working prompt changed outside this editor. "
    "Your text is preserved; resolve the external change before saving again."
)

__all__ = [
    "DEFAULT_SPLITTER_SIZES",
    "ProductionWorkspace",
    "WORKSPACE_STATE_KEY",
]


def _default_set_state() -> dict[str, Any]:
    return {
        "selected_asset_id": None,
        "selected_attempt_number": None,
        "search": "",
        "status_filter": STATUS_ALL,
        "type_filter": STATUS_ALL,
        "group_filter": STATUS_ALL,
        "sort": GENERATION_SORT,
        "presentation": PRESENTATION_LIST,
        "splitter_sizes": None,
    }


def _sanitize_splitter_sizes(value: Any) -> list[int] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    sizes: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            return None
        sizes.append(item)
    return sizes


def _sanitize_set_state(value: Any) -> dict[str, Any]:
    state = _default_set_state()
    if not isinstance(value, dict):
        return state
    selected = value.get("selected_asset_id")
    if isinstance(selected, str) and selected != "":
        state["selected_asset_id"] = selected
    attempt = value.get("selected_attempt_number")
    if (
        isinstance(attempt, int)
        and not isinstance(attempt, bool)
        and attempt > 0
    ):
        state["selected_attempt_number"] = attempt
    search = value.get("search")
    if isinstance(search, str):
        state["search"] = search
    status = value.get("status_filter")
    if isinstance(status, str) and status in VALID_STATUS_FILTERS:
        state["status_filter"] = status
    kind = value.get("type_filter")
    if isinstance(kind, str) and kind:
        state["type_filter"] = kind
    group = value.get("group_filter")
    if isinstance(group, str) and group:
        state["group_filter"] = group
    sort = value.get("sort")
    if isinstance(sort, str) and sort in VALID_SORT_MODES:
        state["sort"] = sort
    presentation = value.get("presentation")
    if isinstance(presentation, str) and presentation in VALID_PRESENTATIONS:
        state["presentation"] = presentation
    state["splitter_sizes"] = _sanitize_splitter_sizes(value.get("splitter_sizes"))
    return state


class ProductionWorkspace(QWidget):
    """Three-pane production workspace ready for controller wiring."""

    asset_selected = Signal(str)
    next_requested = Signal()
    generate_requested = Signal()
    approve_requested = Signal(int)
    prompt_save_requested = Signal(str)
    compare_requested = Signal(str, int)
    reference_navigate_requested = Signal(str)
    group_copy_requested = Signal(str, str)
    search_requested = Signal()

    def __init__(
        self,
        store: ProjectStore | None = None,
        settings: AppSettings | None = None,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
        *,
        settings_controller: SettingsController | None = None,
        working_repository: WorkingRepository | None = None,
    ) -> None:
        super().__init__(parent)
        self._owns_gate = mutation_gate is None
        self._gate = (
            mutation_gate if mutation_gate is not None else MutationGate(self)
        )
        if settings_controller is not None:
            self._settings_controller: SettingsController | None = settings_controller
            if settings is None:
                settings = settings_controller.settings
        elif settings is not None:
            self._settings_controller = SettingsController(settings)
        else:
            self._settings_controller = None
        self.settings: AppSettings | None = settings
        self.mutation_gate = self._gate

        self._store: ProjectStore | None = None
        self._active_set: str | None = None
        self._project_uuid: str | None = None
        self._all_workspace_state: dict[str, Any] = {"projects": {}}
        self._project_state: dict[str, Any] = {
            "schema_version": STATE_SCHEMA_VERSION,
            "sets": {},
        }
        self._selected_asset_id: str | None = None
        self._selected_attempt_number: int | None = None
        self._selected_asset: AssetDefinition | None = None
        self._selected_attempts: tuple[Any, ...] = ()
        self._selected_attempt: Any = None
        self._prompt_baseline_present = False
        self._prompt_baseline_text: str | None = None
        self._last_prompt_save_ok = True
        self._restoring_state = False
        self._loading_set = False
        self._last_splitter_sizes: list[int] = list(DEFAULT_SPLITTER_SIZES)

        # Public service handles; populated when a project is attached.
        self.inventory_service: InventoryService | None = None
        self.approval_service: ApprovalService | None = None
        self.reference_loader: ReferenceLoader | None = None
        self.attempt_recorder: AttemptRecorder | None = None
        self.set_service: SetService | None = None
        self.working_repository: WorkingRepository | None = None
        self._working_repository_override = working_repository

        self._build_ui()
        self._connect_signals()
        self._apply_read_only_state()
        if store is not None:
            self.attach_project(store)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.setObjectName("productionWorkspace")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self._build_actions()

        self.menu_bar = QMenuBar(self)
        self.menu_bar.setObjectName("productionMenuBar")
        self.menu_bar.setNativeMenuBar(False)
        self.production_menu = self.menu_bar.addMenu("Production")
        self.production_menu.setObjectName("productionMenu")
        for action in (
            self.search_action,
            self.previous_asset_action,
            self.next_asset_action,
            self.next_action,
        ):
            self.production_menu.addAction(action)
        self.production_menu.addSeparator()
        for action in (
            self.compare_action,
            self.generate_action,
            self.approve_action,
        ):
            self.production_menu.addAction(action)
        layout.addWidget(self.menu_bar)

        self.toolbar = QToolBar("Production", self)
        self.toolbar.setObjectName("productionToolbar")
        self.toolbar.setMovable(False)
        self.toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        for action in (
            self.search_action,
            self.previous_asset_action,
            self.next_asset_action,
            self.next_action,
        ):
            self.toolbar.addAction(action)
        self.toolbar.addSeparator()
        for action in (
            self.compare_action,
            self.generate_action,
            self.approve_action,
        ):
            self.toolbar.addAction(action)
        layout.addWidget(self.toolbar)

        self.asset_browser = AssetBrowser(parent=self, mutation_gate=self._gate)
        self.browser = self.asset_browser
        self.viewer_pane = QWidget()
        self.viewer_pane.setObjectName("productionViewerPane")
        viewer_layout = QVBoxLayout(self.viewer_pane)
        viewer_layout.setContentsMargins(12, 12, 12, 12)
        viewer_heading = QLabel("Viewer")
        viewer_font = viewer_heading.font()
        viewer_font.setBold(True)
        viewer_heading.setFont(viewer_font)
        viewer_heading.setObjectName("viewerHeadingLabel")
        viewer_placeholder = QLabel(
            "The image viewer, attempt filmstrip, and comparison canvas arrive "
            "with the generation workflow. Select an asset to inspect its "
            "requirements, references, and prompt."
        )
        viewer_placeholder.setObjectName("viewerPlaceholderLabel")
        viewer_placeholder.setWordWrap(True)
        viewer_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        viewer_layout.addWidget(viewer_heading)
        viewer_layout.addStretch(1)
        viewer_layout.addWidget(viewer_placeholder)
        viewer_layout.addStretch(1)
        self.center_pane = self.viewer_pane
        self.viewer_placeholder_label = viewer_placeholder

        self.details_pane = AssetDetailsPane(self._gate, self)
        self.details = self.details_pane

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setObjectName("productionSplitter")
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self.browser)
        self.splitter.addWidget(self.viewer_pane)
        self.splitter.addWidget(self.details)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setStretchFactor(2, 0)
        self.splitter.setSizes(list(DEFAULT_SPLITTER_SIZES))
        layout.addWidget(self.splitter, 1)

    def _build_actions(self) -> None:
        self.next_action = QAction("Next suggested", self)
        self.next_action.setObjectName("nextSuggestedAction")
        self.next_action.setShortcut(QKeySequence("N"))
        self.next_action.setShortcutContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.next_action.setToolTip(
            "Next suggested (N): select the first eligible pending asset in inventory order"
        )
        self.next_suggested_action = self.next_action

        self.search_action = QAction("Search", self)
        self.search_action.setObjectName("searchAction")
        self.search_action.setShortcut(QKeySequence("Ctrl+F"))
        self.search_action.setShortcutContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.search_action.setToolTip("Search assets (Ctrl+F)")

        self.previous_asset_action = QAction("Previous asset", self)
        self.previous_asset_action.setObjectName("previousAssetAction")
        self.previous_asset_action.setShortcut(QKeySequence("Alt+Up"))
        self.previous_asset_action.setShortcutContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.previous_asset_action.setToolTip("Select previous asset (Alt+Up)")

        self.next_asset_action = QAction("Next asset", self)
        self.next_asset_action.setObjectName("nextAssetAction")
        self.next_asset_action.setShortcut(QKeySequence("Alt+Down"))
        self.next_asset_action.setShortcutContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.next_asset_action.setToolTip("Select next asset (Alt+Down)")

        self.compare_action = QAction("Compare", self)
        self.compare_action.setObjectName("compareAction")
        self.compare_action.setShortcut(QKeySequence("C"))
        self.compare_action.setShortcutContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.compare_action.setToolTip("Compare attempts (C)")

        self.generate_action = QAction("Generate", self)
        self.generate_action.setObjectName("generateAction")
        self.generate_action.setShortcut(QKeySequence("G"))
        self.generate_action.setShortcutContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.generate_action.setToolTip(
            "Prepare and confirm a generation for the selected asset (G)"
        )

        self.approve_action = QAction("Approve", self)
        self.approve_action.setObjectName("approveAction")
        self.approve_action.setShortcut(QKeySequence("A"))
        self.approve_action.setShortcutContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self.approve_action.setToolTip(
            "Approve the selected or latest attempt (A)"
        )

        self._action_map = {
            "next": self.next_action,
            "search": self.search_action,
            "previous_asset": self.previous_asset_action,
            "next_asset": self.next_asset_action,
            "compare": self.compare_action,
            "generate": self.generate_action,
            "approve": self.approve_action,
        }
        for action in self._action_map.values():
            self.addAction(action)
        # Only mutating actions participate in the gate; inspection actions
        # (search/compare/next/previous) stay independent so repeated
        # read-only gate calls can never disable them.
        for action in (self.generate_action, self.approve_action):
            self._gate.register(action)
        self.generate_action.setProperty("mutating", True)
        self.approve_action.setProperty("mutating", True)

    def _connect_signals(self) -> None:
        self.browser.asset_selected.connect(self._on_browser_asset_selected)
        self.browser.next_requested.connect(self._on_browser_next_requested)
        self.browser.previous_asset_requested.connect(
            lambda: self._select_adjacent_asset(-1)
        )
        self.browser.next_asset_requested.connect(
            lambda: self._select_adjacent_asset(1)
        )
        self.browser.filters_changed.connect(self._on_filters_changed)
        self.browser.presentation_changed.connect(self._on_presentation_changed)

        self.details.prompt_save_requested.connect(self._on_prompt_save_requested)
        self.details.prompt_reset_requested.connect(
            self._reset_prompt_to_inventory
        )
        self.details.generate_requested.connect(self._request_generate)
        self.details.approve_requested.connect(self._request_approve)
        self.details.compare_requested.connect(self._request_compare)
        self.details.reference_navigate_requested.connect(
            self._on_reference_navigate_requested
        )
        self.details.group_copy_requested.connect(self._on_group_copy_requested)

        self.next_action.triggered.connect(
            lambda checked=False: self.browser.request_next_suggested()
        )
        self.search_action.triggered.connect(
            lambda checked=False: self._focus_search()
        )
        self.previous_asset_action.triggered.connect(
            lambda checked=False: self._select_adjacent_asset(-1)
        )
        self.next_asset_action.triggered.connect(
            lambda checked=False: self._select_adjacent_asset(1)
        )
        self.compare_action.triggered.connect(
            lambda checked=False: self._request_compare()
        )
        self.generate_action.triggered.connect(
            lambda checked=False: self._request_generate()
        )
        self.approve_action.triggered.connect(
            lambda checked=False: self._request_approve()
        )

        self.splitter.splitterMoved.connect(self._on_splitter_moved)
        self._gate.changed.connect(self._on_gate_changed)

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def active_set_id(self) -> str | None:
        return self._active_set

    @property
    def current_set_id(self) -> str | None:
        return self._active_set

    @property
    def active_set(self) -> str | None:
        return self._active_set

    @property
    def selected_asset_id(self) -> str | None:
        return self._selected_asset_id

    @property
    def current_asset_id(self) -> str | None:
        return self._selected_asset_id

    @property
    def selected_attempt_number(self) -> int | None:
        return self._selected_attempt_number

    @property
    def read_only(self) -> bool:
        return bool(self._gate.read_only) or (
            self._store is not None and not self._store.writable
        )

    @property
    def generate_button(self):
        return self.details.generate_button

    @property
    def approve_button(self):
        return self.details.approve_button

    @property
    def compare_button(self):
        return self.details.compare_button

    @property
    def prompt_editor(self):
        return self.details.prompt_editor

    @property
    def next_suggested_button(self):
        return self.browser.next_suggested_button

    # ------------------------------------------------------------------
    # Project attachment and state restoration
    # ------------------------------------------------------------------

    def attach_project(self, store: ProjectStore) -> None:
        if store is None:
            raise ValueError("attach_project requires a ProjectStore")
        if self._store is not None:
            self._record_current_state(persist=False)
        self._store = store
        self.inventory_service = InventoryService(store)
        self.approval_service = ApprovalService(store)
        self.reference_loader = ReferenceLoader(store)
        self.attempt_recorder = AttemptRecorder(store)
        self.set_service = SetService(store)
        self.working_repository = (
            self._working_repository_override
            if self._working_repository_override is not None
            else WorkingRepository(store)
        )
        self._read_workspace_settings()
        try:
            config = store.load_config()
            self._project_uuid = config.project_uuid
            active_set = config.active_set
        except Exception:
            self._project_uuid = str(store.root)
            active_set = "original"
        self._load_project_state(self._project_uuid)
        self._load_set(active_set)
        self._apply_read_only_state()

    set_project = attach_project
    set_store = attach_project
    load_project = attach_project

    def clear_project(self) -> None:
        if self._store is not None:
            self._record_current_state(persist=False)
            self._persist_project_state()
        self._store = None
        self._active_set = None
        self._selected_asset_id = None
        self._selected_attempt_number = None
        self._selected_asset = None
        self._selected_attempts = ()
        self._selected_attempt = None
        self._project_uuid = None
        self.inventory_service = None
        self.approval_service = None
        self.reference_loader = None
        self.attempt_recorder = None
        self.set_service = None
        self.working_repository = None
        self._restoring_state = True
        try:
            self.browser.clear()
            self.details.clear_asset()
        finally:
            self._restoring_state = False
        self._update_actions()
        self._apply_read_only_state()

    # ------------------------------------------------------------------
    # Settings persistence
    # ------------------------------------------------------------------

    def _read_workspace_settings(self) -> None:
        self._all_workspace_state = {"projects": {}}
        if self.settings is None:
            return
        raw = self.settings.window_state.get(WORKSPACE_STATE_KEY)
        if not isinstance(raw, dict):
            return
        projects = raw.get("projects")
        if not isinstance(projects, dict):
            return
        normalized: dict[str, Any] = {}
        for key, value in projects.items():
            if isinstance(key, str) and isinstance(value, dict):
                normalized[key] = copy.deepcopy(value)
        self._all_workspace_state = {"projects": normalized}

    def _load_project_state(self, project_uuid: str) -> None:
        raw = self._all_workspace_state.get("projects", {}).get(project_uuid)
        project_state: dict[str, Any] = {
            "schema_version": STATE_SCHEMA_VERSION,
            "sets": {},
        }
        if isinstance(raw, dict):
            raw_sets = raw.get("sets")
            if isinstance(raw_sets, dict):
                for set_id, set_state in raw_sets.items():
                    if isinstance(set_id, str) and set_id:
                        project_state["sets"][set_id] = _sanitize_set_state(
                            set_state
                        )
        self._project_state = project_state

    def _persist_project_state(self) -> None:
        if self._project_uuid is None:
            return
        projects = self._all_workspace_state.setdefault("projects", {})
        projects[self._project_uuid] = copy.deepcopy(self._project_state)
        if self._settings_controller is not None:
            self._settings_controller.update_window_state(
                {
                    WORKSPACE_STATE_KEY: {
                        "projects": copy.deepcopy(
                            self._all_workspace_state["projects"]
                        )
                    }
                }
            )

    def _saved_set_state(self, set_id: str) -> dict[str, Any]:
        raw = self._project_state.get("sets", {}).get(set_id)
        return _sanitize_set_state(raw)

    def _current_splitter_sizes(self) -> list[int]:
        sizes = [int(value) for value in self.splitter.sizes()]
        if len(sizes) == 3 and all(value > 0 for value in sizes):
            self._last_splitter_sizes = sizes
            return sizes
        return list(self._last_splitter_sizes)

    def _snapshot_current_set_state(self) -> dict[str, Any]:
        browser_state = self.browser.state()
        return {
            "selected_asset_id": self._selected_asset_id,
            "selected_attempt_number": self._selected_attempt_number,
            "search": browser_state["search"],
            "status_filter": browser_state["status_filter"],
            "type_filter": browser_state["type_filter"],
            "group_filter": browser_state["group_filter"],
            "sort": browser_state["sort"],
            "presentation": browser_state["presentation"],
            "splitter_sizes": self._current_splitter_sizes(),
        }

    def _record_current_state(self, *, persist: bool = True) -> None:
        if self._store is None or self._active_set is None:
            return
        if self._loading_set or self._restoring_state:
            return
        sets = self._project_state.setdefault("sets", {})
        sets[self._active_set] = self._snapshot_current_set_state()
        if persist:
            self._persist_project_state()

    def persist_state(self) -> None:
        self._record_current_state(persist=True)

    def state_for_set(self, set_id: str) -> dict[str, Any] | None:
        raw = self._project_state.get("sets", {}).get(set_id)
        return copy.deepcopy(raw) if isinstance(raw, dict) else None

    # ------------------------------------------------------------------
    # Set loading / switching / refresh
    # ------------------------------------------------------------------

    def _load_set(self, set_id: str) -> None:
        if self._store is None:
            return
        self._loading_set = True
        self._restoring_state = True
        try:
            self._active_set = set_id
            self._selected_asset_id = None
            self._selected_attempt_number = None
            self._selected_asset = None
            self._selected_attempts = ()
            self._selected_attempt = None
            self._prompt_baseline_present = False
            self._prompt_baseline_text = None
            self.browser.load(self._store, set_id)
            state = self._saved_set_state(set_id)
            self.browser.apply_state(
                {
                    "search": state["search"],
                    "status_filter": state["status_filter"],
                    "type_filter": state["type_filter"],
                    "group_filter": state["group_filter"],
                    "sort": state["sort"],
                    "presentation": state["presentation"],
                }
            )
            sizes = state.get("splitter_sizes")
            if sizes is None:
                sizes = list(DEFAULT_SPLITTER_SIZES)
            self.splitter.setSizes(list(sizes))
            self._last_splitter_sizes = [int(value) for value in sizes]
            selected_asset = state.get("selected_asset_id")
            attempt_number = state.get("selected_attempt_number")
            if (
                isinstance(selected_asset, str)
                and self.browser.model.item_for_id(selected_asset) is not None
            ):
                self._load_asset_details(
                    selected_asset,
                    attempt_number=attempt_number,
                    emit=False,
                )
            else:
                self.details.clear_asset()
        finally:
            self._loading_set = False
            self._restoring_state = False
        self._update_actions()
        self._apply_read_only_state()

    def switch_set(self, set_id: str) -> bool:
        if self._store is None:
            return False
        if not self._store.writable:
            raise ConflictError("project is open read-only")
        if set_id == self._active_set:
            return True
        if not self._flush_prompt_before_change():
            return False
        self._record_current_state(persist=False)
        self._persist_project_state()
        SetService(self._store).switch(set_id)
        self._load_set(set_id)
        return True

    def refresh(self) -> None:
        if self._store is None or self._active_set is None:
            return
        active_set = self._store.load_config().active_set
        if active_set != self._active_set:
            if not self._flush_prompt_before_change():
                return
            self._record_current_state(persist=False)
            self._persist_project_state()
            self._load_set(active_set)
            return
        if not self._flush_prompt_before_change():
            return
        selected_asset = self._selected_asset_id
        selected_attempt = self._selected_attempt_number
        browser_state = self.browser.state()
        self._loading_set = True
        self._restoring_state = True
        try:
            self.browser.refresh()
            self.browser.apply_state(browser_state)
            if selected_asset is not None and self.browser.model.item_for_id(
                selected_asset
            ) is not None:
                self._load_asset_details(
                    selected_asset,
                    attempt_number=selected_attempt,
                    emit=False,
                )
            else:
                self._selected_asset_id = None
                self._selected_attempt_number = None
                self._selected_asset = None
                self._selected_attempts = ()
                self._selected_attempt = None
                self.details.clear_asset()
        finally:
            self._loading_set = False
            self._restoring_state = False
        self._update_actions()
        self._apply_read_only_state()

    reload = refresh

    # ------------------------------------------------------------------
    # Asset / attempt selection
    # ------------------------------------------------------------------

    def _active_working_repository(self) -> WorkingRepository | None:
        if self._working_repository_override is not None:
            return self._working_repository_override
        if self.working_repository is not None:
            return self.working_repository
        if self._store is not None:
            self.working_repository = WorkingRepository(self._store)
            return self.working_repository
        return None

    def _load_asset_details(
        self,
        asset_id: str,
        *,
        attempt_number: int | None = None,
        emit: bool = False,
    ) -> bool:
        if self._store is None or self._active_set is None:
            return False
        try:
            asset = InventoryService(self._store).asset(asset_id)
        except (AssetGenError, ValidationFailed):
            return False
        recorder = AttemptRecorder(self._store)
        try:
            attempts = recorder.list(self._active_set, asset_id)
        except AssetGenError:
            attempts = ()
        repository = self._active_working_repository()
        if repository is None:
            return False
        try:
            prompt = repository.working_prompt(self._active_set, asset_id)
            edited = repository.has_prompt_override(self._active_set, asset_id)
        except AssetGenError:
            return False
        baseline_text: str | None = None
        if edited:
            try:
                baseline_text = (
                    self._store.paths.prompt_file(self._active_set, asset_id)
                    .read_bytes()
                    .decode("utf-8")
                )
            except (OSError, UnicodeDecodeError):
                baseline_text = prompt

        previous_id = self._selected_asset_id
        self._selected_asset_id = asset.id
        self._selected_asset = asset
        self._selected_attempts = attempts
        self._selected_attempt_number = None
        self._selected_attempt = None
        self._prompt_baseline_present = bool(edited)
        self._prompt_baseline_text = baseline_text
        self.browser.select_asset(asset.id, emit=False)
        self.details.set_asset(
            self._store,
            self._active_set,
            asset,
            prompt=prompt,
            edited=bool(edited),
        )
        if attempt_number is not None:
            self._display_attempt_number(attempt_number)
        if not self._loading_set:
            self._update_actions()
        if emit and not self._restoring_state and asset.id != previous_id:
            self.asset_selected.emit(asset.id)
        return True

    def select_asset(self, asset_id: str) -> bool:
        if self._store is None or self._active_set is None:
            return False
        if asset_id == self._selected_asset_id:
            return True
        if not self._flush_prompt_before_change():
            return False
        previous = self._selected_asset_id
        if not self._load_asset_details(asset_id, emit=False):
            return False
        if not self._loading_set:
            self._update_actions()
            self._record_current_state()
            if asset_id != previous:
                self.asset_selected.emit(asset_id)
        return True

    def _on_browser_asset_selected(self, asset_id: str) -> None:
        if self._loading_set or self._restoring_state:
            return
        if not self.select_asset(asset_id):
            if self._selected_asset_id is not None:
                self.browser.select_asset(self._selected_asset_id, emit=False)

    def _visible_asset_ids(self) -> list[str]:
        proxy = self.browser.proxy_model
        ids: list[str] = []
        for row in range(proxy.rowCount()):
            value = proxy.data(
                proxy.index(row, 0), self.browser.model.AssetIdRole
            )
            if value:
                ids.append(str(value))
        return ids

    def _select_adjacent_asset(self, delta: int) -> bool:
        if self._store is None:
            return False
        visible = self._visible_asset_ids()
        if not visible:
            return False
        current = self._selected_asset_id
        if current in visible:
            index = visible.index(current) + delta
            if index < 0 or index >= len(visible):
                return False
        else:
            index = 0 if delta > 0 else len(visible) - 1
        return self.select_asset(visible[index])

    def next_suggested_asset_id(self) -> str | None:
        return self.browser.next_suggested_asset_id()

    def select_next_suggested(self) -> str | None:
        if self._store is None:
            return None
        if not self._flush_prompt_before_change():
            return None
        return self.browser.request_next_suggested()

    def _on_browser_next_requested(self) -> None:
        if self._loading_set or self._restoring_state:
            return
        self.next_requested.emit()

    def _display_attempt_number(self, attempt_number: int) -> bool:
        if self._store is None or self._selected_asset is None:
            return False
        record = next(
            (
                candidate
                for candidate in self._selected_attempts
                if candidate.attempt_number == attempt_number
            ),
            None,
        )
        if record is None:
            return False
        display = attempt_display(self._store, record)
        self._selected_attempt = record
        self._selected_attempt_number = record.attempt_number
        self.details.set_attempt(display)
        return True

    def select_attempt(self, attempt_number: int | None) -> bool:
        if self._selected_asset is None or self._store is None:
            return False
        if attempt_number is None:
            self._selected_attempt_number = None
            self._selected_attempt = None
            self.details.set_attempt(None)
            if not self._loading_set:
                self._update_actions()
                self._record_current_state()
            return True
        if not self._display_attempt_number(attempt_number):
            return False
        if not self._loading_set:
            self._update_actions()
            self._record_current_state()
        return True

    def _on_reference_navigate_requested(self, asset_id: str) -> None:
        if self._store is None:
            return
        self.reference_navigate_requested.emit(asset_id)
        if asset_id != self._selected_asset_id:
            self.select_asset(asset_id)
        if self._selected_asset_id == asset_id:
            # Reveal the asset in the browser even when filters hide it.
            self.browser.reveal_asset(asset_id, emit=False)

    # ------------------------------------------------------------------
    # Prompt saving and reset
    # ------------------------------------------------------------------

    def _flush_prompt_before_change(self) -> bool:
        if self.details.prompt_dirty:
            self._last_prompt_save_ok = True
            self.details.flush_prompt()
            return self._last_prompt_save_ok
        return True

    def flush_prompt(self) -> bool:
        """Flush pending prompt editing immediately."""

        if self._store is None or self._active_set is None:
            return False
        return self._flush_prompt_before_change()

    def save_prompt_now(self) -> bool:
        return self.flush_prompt()

    def _read_prompt_override_text(self) -> tuple[bool, str | None]:
        if self._store is None or self._active_set is None or self._selected_asset is None:
            return False, None
        path = self._store.paths.prompt_file(
            self._active_set, self._selected_asset.id
        )
        if not path.is_file():
            return False, None
        try:
            return True, path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise AssetGenError(f"cannot read working prompt {path}: {exc}") from exc

    def _on_prompt_save_requested(self, text: str) -> None:
        if (
            self._store is None
            or self._active_set is None
            or self._selected_asset is None
        ):
            self._last_prompt_save_ok = False
            return
        if self.read_only:
            self._last_prompt_save_ok = False
            self.details.notify_prompt_save_failed(
                "Save failed: the project is open read-only; the prompt was not saved."
            )
            return
        self.prompt_save_requested.emit(text)
        repository = self._active_working_repository()
        if repository is None:
            self._last_prompt_save_ok = False
            self.details.notify_prompt_save_failed("Save failed: no project is open.")
            return
        asset_id = self._selected_asset.id
        try:
            present, current_text = self._read_prompt_override_text()
        except AssetGenError as exc:
            message = f"Save failed: {exc}"
            self._last_prompt_save_ok = False
            self.details.notify_prompt_save_failed(message)
            return
        if self._prompt_baseline_present:
            if not present:
                self._last_prompt_save_ok = False
                self.details.notify_prompt_save_failed(PROMPT_SAVE_CONFLICT_MESSAGE)
                return
            if current_text != self._prompt_baseline_text and current_text != text:
                self._last_prompt_save_ok = False
                self.details.notify_prompt_save_failed(PROMPT_SAVE_CONFLICT_MESSAGE)
                return
        else:
            if present and current_text != text:
                self._last_prompt_save_ok = False
                self.details.notify_prompt_save_failed(PROMPT_SAVE_CONFLICT_MESSAGE)
                return
        try:
            repository.save_prompt_override(self._active_set, asset_id, text)
        except ConflictError as exc:
            self._last_prompt_save_ok = False
            self.details.notify_prompt_save_failed(f"Save conflict: {exc}")
            return
        except (AssetGenError, OSError) as exc:
            self._last_prompt_save_ok = False
            self.details.notify_prompt_save_failed(f"Save failed: {exc}")
            return
        self._prompt_baseline_present = True
        self._prompt_baseline_text = text
        self._last_prompt_save_ok = True
        self.details.notify_prompt_saved(
            edited=True, saved_text=text, status="Saved"
        )
        self._update_actions()

    def _reset_prompt_to_inventory(self) -> None:
        if (
            self._store is None
            or self._active_set is None
            or self._selected_asset is None
            or self.read_only
        ):
            return
        repository = self._active_working_repository()
        if repository is None:
            return
        asset = self._selected_asset
        try:
            repository.clear_prompt_override(self._active_set, asset.id)
        except (AssetGenError, OSError) as exc:
            self.details.notify_prompt_save_failed(f"Reset failed: {exc}")
            return
        self._prompt_baseline_present = False
        self._prompt_baseline_text = None
        self.details.set_prompt(asset.prompt, edited=False, status="Saved")
        self._update_actions()

    # ------------------------------------------------------------------
    # Action requests (signals for controller wiring)
    # ------------------------------------------------------------------

    def _request_generate(self) -> None:
        if self.read_only or self._store is None or self._selected_asset is None:
            return
        if not self._selected_asset.generate:
            return
        self.generate_requested.emit()

    def _request_approve(self) -> None:
        if self.read_only or self._store is None or self._selected_asset is None:
            return
        if not self._selected_attempts:
            return
        attempt_number: int | None = None
        if self._selected_attempt_number is not None:
            for record in self._selected_attempts:
                if record.attempt_number == self._selected_attempt_number:
                    attempt_number = record.attempt_number
                    break
        if attempt_number is None:
            attempt_number = self._selected_attempts[-1].attempt_number
        self.approve_requested.emit(int(attempt_number))

    def _request_compare(self) -> None:
        if (
            self._store is None
            or self._selected_asset is None
            or not self._selected_attempts
        ):
            return
        attempt_number: int | None = None
        if self._selected_attempt_number is not None:
            for record in self._selected_attempts:
                if record.attempt_number == self._selected_attempt_number:
                    attempt_number = record.attempt_number
                    break
        if attempt_number is None:
            attempt_number = self._selected_attempts[-1].attempt_number
        self.compare_requested.emit(self._selected_asset.id, int(attempt_number))

    def _on_group_copy_requested(self, group_id: str, source_set: str) -> None:
        if self.read_only or self._store is None:
            return
        self.group_copy_requested.emit(group_id, source_set)

    def _focus_search(self) -> None:
        if self._store is None:
            return
        self.browser.focus_search()
        self.search_requested.emit()

    # ------------------------------------------------------------------
    # State-change handlers and action availability
    # ------------------------------------------------------------------

    def _on_filters_changed(self) -> None:
        if self._loading_set or self._restoring_state:
            return
        self._update_actions()
        self._record_current_state()

    def _on_presentation_changed(self, mode: str) -> None:
        if self._loading_set or self._restoring_state:
            return
        self._record_current_state()

    def _on_splitter_moved(self, pos: int, index: int) -> None:
        if self._loading_set or self._restoring_state:
            return
        sizes = self.splitter.sizes()
        if len(sizes) == 3 and all(value > 0 for value in sizes):
            self._last_splitter_sizes = [int(value) for value in sizes]
        self._record_current_state()

    def set_pane_sizes(self, sizes: list[int] | tuple[int, int, int]) -> None:
        values = [int(value) for value in sizes]
        if len(values) != 3 or any(value <= 0 for value in values):
            raise ValueError("pane sizes must be three positive integers")
        self.splitter.setSizes(values)
        actual = [int(value) for value in self.splitter.sizes()]
        self._last_splitter_sizes = (
            actual if len(actual) == 3 and all(value > 0 for value in actual) else values
        )
        if not self._loading_set and not self._restoring_state:
            self._record_current_state()

    def pane_sizes(self) -> list[int]:
        sizes = [int(value) for value in self.splitter.sizes()]
        if len(sizes) == 3 and all(value > 0 for value in sizes):
            return sizes
        return list(self._last_splitter_sizes)

    def set_presentation(self, mode: str) -> None:
        self.browser.set_presentation(mode)

    def _on_gate_changed(self, read_only: bool) -> None:
        self._apply_read_only_state()

    def _apply_read_only_state(self) -> None:
        effective = self.read_only
        self.details.set_read_only(effective)
        self._update_actions()

    def _update_actions(self) -> None:
        has_store = self._store is not None
        has_asset = self._selected_asset is not None
        generate_valid = has_asset and bool(self._selected_asset.generate)
        approve_valid = has_asset and bool(self._selected_attempts)
        compare_valid = has_asset and bool(self._selected_attempts)
        next_valid = has_store and self.next_suggested_asset_id() is not None

        # Mutating actions/buttons participate in the gate.
        self._set_mutating_action(self.generate_action, generate_valid)
        self._set_mutating_action(self.approve_action, approve_valid)
        self.details.set_generate_enabled(generate_valid)
        self.details.set_approve_enabled(approve_valid)

        self.compare_action.setEnabled(compare_valid)
        self.details.set_compare_enabled(compare_valid)

        self.search_action.setEnabled(has_store)
        self.next_action.setEnabled(next_valid)
        self.browser.next_suggested_button.setEnabled(next_valid)

        visible = self._visible_asset_ids()
        current = self._selected_asset_id
        if current in visible:
            index = visible.index(current)
            previous_valid = index > 0
            next_asset_valid = index + 1 < len(visible)
        else:
            previous_valid = False
            next_asset_valid = False
        self.previous_asset_action.setEnabled(previous_valid)
        self.next_asset_action.setEnabled(next_asset_valid)
        self.browser.previous_asset_button.setEnabled(previous_valid)
        self.browser.next_asset_button.setEnabled(next_asset_valid)

    def _set_mutating_action(self, action: QAction, intended: bool) -> None:
        allowed = bool(intended) and not self.read_only
        self._gate.set_writable_enabled(action, allowed)
