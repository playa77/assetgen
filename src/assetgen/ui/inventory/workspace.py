"""Embeddable Inventory workspace coordinate structured, raw, dependency, and template UI."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    Qt,
    Signal,
)
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSplitter,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError, ConflictError, ValidationFailed
from assetgen.domain.history import InventoryRevision
from assetgen.domain.models import AssetDefinition, Diagnostic, GroupDefinition
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.project.inventory import InventoryService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import MutationGate
from assetgen.ui.inventory.dependencies import DependencyView
from assetgen.ui.inventory.editor import (
    AssetEditor,
    AssetFilterProxyModel,
    AssetTableModel,
)
from assetgen.ui.inventory.raw_editor import RawInventoryEditor
from assetgen.ui.inventory.templates import TemplatePicker
from assetgen.ui.theme import ThemeManager

__all__ = [
    "HISTORY_COLUMNS",
    "InventoryHistoryModel",
    "InventoryWorkspace",
]

ConfirmFn = Callable[[str], bool]

HISTORY_COLUMNS: tuple[str, ...] = ("Revision", "Created", "SHA-256")


class InventoryHistoryModel(QAbstractTableModel):
    """Table model exposing committed inventory history revisions."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._revisions: tuple[InventoryRevision, ...] = ()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._revisions)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(HISTORY_COLUMNS)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._revisions)):
            return None
        revision = self._revisions[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            if index.column() == 0:
                return revision.revision_id
            if index.column() == 1:
                return revision.created_at
            if index.column() == 2:
                return revision.sha256
        if role == Qt.ItemDataRole.UserRole:
            return revision.revision_id
        return None

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ):
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
            and 0 <= section < len(HISTORY_COLUMNS)
        ):
            return HISTORY_COLUMNS[section]
        return None

    def load(self, revisions: Sequence[InventoryRevision]) -> None:
        self.beginResetModel()
        self._revisions = tuple(revisions)
        self.endResetModel()

    def revisions(self) -> tuple[InventoryRevision, ...]:
        return self._revisions

    def revision_at(self, row: int) -> InventoryRevision | None:
        if 0 <= row < len(self._revisions):
            return self._revisions[row]
        return None

    def row_for_id(self, revision_id: str) -> int:
        for row, revision in enumerate(self._revisions):
            if revision.revision_id == revision_id:
                return row
        return -1


class InventoryWorkspace(QWidget):
    """Full Inventory destination: structured editor, raw text, deps, templates."""

    inventory_changed = Signal(str)
    project_instantiated = Signal(str)
    error_occurred = Signal(str)
    status_message = Signal(str)

    def __init__(
        self,
        store: ProjectStore | None = None,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
        *,
        settings: AppSettings | None = None,
        templates_dir: Path | str | None = None,
        confirm: ConfirmFn | None = None,
        actor: str = "Operator",
    ) -> None:
        super().__init__(parent)
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self.mutation_gate = self._gate
        self._confirm_fn: ConfirmFn = (
            confirm if confirm is not None else self._default_confirm
        )
        self.actor = actor if isinstance(actor, str) and actor.strip() else "Operator"
        self._store: ProjectStore | None = None
        self._service: InventoryService | None = None
        self._assets: tuple[AssetDefinition, ...] = ()
        self._groups: tuple[GroupDefinition, ...] = ()
        self._diagnostics: tuple[Diagnostic, ...] = ()
        self._revisions: tuple[InventoryRevision, ...] = ()
        self._inventory_hash = ""
        self._config_hash = ""
        self._selected_asset_id: str | None = None
        self._syncing_selection = False
        self._conflict_source: str | None = None
        self.export_path_provider: Callable[[], Path | str | None] | None = None
        self.canonical_export_path_provider: Callable[[], Path | str | None] | None = None

        self._build_ui(settings=settings, templates_dir=templates_dir)
        self._connect_signals()
        self._update_read_only_banner()
        self._update_action_state()
        if store is not None:
            self.attach_project(store)

    # ------------------------------------------------------------------
    # Confirm and UI build
    # ------------------------------------------------------------------

    @property
    def confirm(self) -> ConfirmFn:
        return self._confirm_fn

    @confirm.setter
    def confirm(self, value: ConfirmFn | None) -> None:
        self._confirm_fn = value if value is not None else self._default_confirm

    def _default_confirm(self, message: str) -> bool:
        from PySide6.QtWidgets import QMessageBox

        result = QMessageBox.question(
            self,
            "AssetGen",
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return result == QMessageBox.StandardButton.Yes

    def _confirm_message(self, message: str) -> bool:
        return bool(self._confirm_fn(message))

    def _build_ui(
        self,
        *,
        settings: AppSettings | None,
        templates_dir: Path | str | None,
    ) -> None:
        tokens = ThemeManager.current_tokens()
        self.setObjectName("inventoryWorkspace")
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(6)

        header = QHBoxLayout()
        self.heading_label = QLabel("Inventory")
        heading_font = self.heading_label.font()
        heading_font.setBold(True)
        self.heading_label.setFont(heading_font)
        self.heading_label.setObjectName("inventoryHeadingLabel")
        header.addWidget(self.heading_label)
        header.addSpacing(12)
        self.validation_summary_label = QLabel("0 validation errors — valid")
        self.validation_summary_label.setObjectName("inventoryValidationSummaryLabel")
        self.validation_summary_label.setWordWrap(True)
        header.addWidget(self.validation_summary_label)
        header.addStretch(1)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setObjectName("inventoryRefreshButton")
        self.copy_canonical_button = QPushButton("Copy canonical inventory")
        self.copy_canonical_button.setObjectName("copyCanonicalInventoryButton")
        self.export_canonical_button = QPushButton("Export canonical text")
        self.export_canonical_button.setObjectName("exportCanonicalInventoryButton")
        self.copy_format_help_button = QPushButton("Copy format help")
        self.copy_format_help_button.setObjectName("copyFormatHelpButton")
        header.addWidget(self.refresh_button)
        header.addWidget(self.copy_canonical_button)
        header.addWidget(self.export_canonical_button)
        header.addWidget(self.copy_format_help_button)
        root.addLayout(header)

        self.read_only_banner = QLabel("")
        self.read_only_banner.setObjectName("inventoryReadOnlyBanner")
        self.read_only_banner.setWordWrap(True)
        self.read_only_banner.setStyleSheet(
            f"background-color: {tokens['warning']}; "
            f"color: {tokens['on_warning']}; border-radius: 4px; padding: 6px;"
        )
        self.read_only_banner.setVisible(False)
        root.addWidget(self.read_only_banner)

        self.conflict_banner = QFrame(self)
        self.conflict_banner.setObjectName("inventoryConflictBanner")
        self.conflict_banner.setFrameShape(QFrame.Shape.StyledPanel)
        self.conflict_banner.setStyleSheet(
            f"QFrame#inventoryConflictBanner {{ background-color: {tokens['surface_alt']}; "
            f"border: 1px solid {tokens['warning']}; border-radius: 4px; }}"
        )
        conflict_layout = QVBoxLayout(self.conflict_banner)
        conflict_layout.setContentsMargins(8, 6, 8, 6)
        conflict_layout.setSpacing(4)
        self.conflict_label = QLabel("")
        self.conflict_label.setObjectName("inventoryConflictLabel")
        self.conflict_label.setWordWrap(True)
        conflict_layout.addWidget(self.conflict_label)
        conflict_buttons = QHBoxLayout()
        conflict_buttons.setSpacing(6)
        self.keep_mine_button = QPushButton("Keep my edits")
        self.keep_mine_button.setObjectName("keepMyEditsButton")
        self.use_external_button = QPushButton("Use external version")
        self.use_external_button.setObjectName("useExternalVersionButton")
        self.export_pending_button = QPushButton("Export my pending version")
        self.export_pending_button.setObjectName("exportPendingVersionButton")
        conflict_buttons.addWidget(self.keep_mine_button)
        conflict_buttons.addWidget(self.use_external_button)
        conflict_buttons.addWidget(self.export_pending_button)
        conflict_buttons.addStretch(1)
        conflict_layout.addLayout(conflict_buttons)
        self.conflict_banner.setVisible(False)
        root.addWidget(self.conflict_banner)
        self._gate.register(self.keep_mine_button)

        self.error_label = QLabel("")
        self.error_label.setObjectName("inventoryErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)
        self.status_label = QLabel("")
        self.status_label.setObjectName("inventoryStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {tokens['success']};")
        self.status_label.setVisible(False)
        root.addWidget(self.status_label)

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("inventoryTabs")
        root.addWidget(self.tabs, 1)

        # Structured tab -------------------------------------------------
        structured_tab = QWidget(self)
        structured_tab.setObjectName("inventoryStructuredTab")
        structured_layout = QHBoxLayout(structured_tab)
        structured_layout.setContentsMargins(6, 6, 6, 6)
        structured_layout.setSpacing(8)
        splitter = QSplitter(Qt.Orientation.Horizontal, structured_tab)
        splitter.setObjectName("inventorySplitter")
        splitter.setChildrenCollapsible(False)

        list_panel = QWidget(splitter)
        list_panel.setObjectName("inventoryListPanel")
        list_layout = QVBoxLayout(list_panel)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.setSpacing(4)
        filter_row = QHBoxLayout()
        filter_row.setSpacing(4)
        filter_row.addWidget(QLabel("Filter:"))
        self.filter_input = QLineEdit()
        self.filter_input.setObjectName("inventoryFilterInput")
        self.filter_input.setAccessibleName("Filter assets")
        self.filter_input.setPlaceholderText("Filter by ID, title, kind, groups…")
        filter_row.addWidget(self.filter_input, 1)
        list_layout.addLayout(filter_row)

        self.asset_model = AssetTableModel(self)
        self.asset_proxy = AssetFilterProxyModel(self)
        self.asset_proxy.setSourceModel(self.asset_model)
        self.asset_table = QTableView(list_panel)
        self.asset_table.setObjectName("inventoryAssetTable")
        self.asset_table.setModel(self.asset_proxy)
        self.asset_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.asset_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.asset_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.asset_table.setSortingEnabled(True)
        self.asset_table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.asset_table.verticalHeader().setVisible(False)
        self.asset_table.horizontalHeader().setStretchLastSection(True)
        list_layout.addWidget(self.asset_table, 1)

        reorder_row = QHBoxLayout()
        reorder_row.setSpacing(6)
        self.move_up_button = QPushButton("Move up")
        self.move_up_button.setObjectName("inventoryMoveUpButton")
        self.move_down_button = QPushButton("Move down")
        self.move_down_button.setObjectName("inventoryMoveDownButton")
        reorder_row.addWidget(self.move_up_button)
        reorder_row.addWidget(self.move_down_button)
        reorder_row.addStretch(1)
        list_layout.addLayout(reorder_row)

        self.asset_editor = AssetEditor(
            store=None,
            mutation_gate=self._gate,
            parent=splitter,
            confirm=self._confirm_message,
            actor=self.actor,
        )
        self.editor = self.asset_editor
        self.group_editor = self.asset_editor.group_editor
        splitter.addWidget(list_panel)
        splitter.addWidget(self.asset_editor)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        structured_layout.addWidget(splitter)
        self.tabs.addTab(structured_tab, "Structured")

        # Raw tab --------------------------------------------------------
        self.raw_editor = RawInventoryEditor(
            store=None,
            mutation_gate=self._gate,
            parent=self,
            confirm=self._confirm_message,
            actor=self.actor,
        )
        self.tabs.addTab(self.raw_editor, "Raw text")

        # Dependencies and history tab ----------------------------------
        deps_tab = QWidget(self)
        deps_tab.setObjectName("inventoryDependenciesTab")
        deps_layout = QVBoxLayout(deps_tab)
        deps_layout.setContentsMargins(6, 6, 6, 6)
        deps_layout.setSpacing(6)
        self.dependencies = DependencyView(
            store=None,
            mutation_gate=self._gate,
            parent=deps_tab,
        )
        self.dependency_view = self.dependencies
        deps_layout.addWidget(self.dependencies, 3)

        history_heading = QLabel("Inventory revisions")
        history_heading.setObjectName("inventoryHistoryHeading")
        deps_layout.addWidget(history_heading)
        self.history_model = InventoryHistoryModel(self)
        self.history_table = QTableView(deps_tab)
        self.history_table.setObjectName("inventoryHistoryTable")
        self.history_table.setModel(self.history_model)
        self.history_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.history_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.history_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.horizontalHeader().setStretchLastSection(True)
        deps_layout.addWidget(self.history_table, 2)
        history_actions = QHBoxLayout()
        history_actions.addStretch(1)
        self.restore_button = QPushButton("Restore revision")
        self.restore_button.setObjectName("restoreRevisionButton")
        history_actions.addWidget(self.restore_button)
        deps_layout.addLayout(history_actions)
        self.tabs.addTab(deps_tab, "Dependencies & history")

        # Templates tab --------------------------------------------------
        templates_tab = QWidget(self)
        templates_tab.setObjectName("inventoryTemplatesTab")
        templates_layout = QVBoxLayout(templates_tab)
        templates_layout.setContentsMargins(6, 6, 6, 6)
        self.template_picker = TemplatePicker(
            store=None,
            mutation_gate=self._gate,
            parent=templates_tab,
            templates_dir=templates_dir,
            settings=settings,
            confirm=self._confirm_message,
            actor=self.actor,
        )
        self.templates = self.template_picker
        self.templates_list_widget = self.template_picker.templates_list_widget
        templates_layout.addWidget(self.template_picker, 1)
        self.tabs.addTab(templates_tab, "Templates")

        self._gate.register(self.move_up_button)
        self._gate.register(self.move_down_button)
        self._gate.register(self.restore_button)

    # ------------------------------------------------------------------
    # Signal wiring
    # ------------------------------------------------------------------

    def _connect_signals(self) -> None:
        self.refresh_button.clicked.connect(lambda _checked=False: self.refresh())
        self.copy_canonical_button.clicked.connect(
            lambda _checked=False: self.copy_canonical_text()
        )
        self.export_canonical_button.clicked.connect(
            lambda _checked=False: self.export_canonical_text()
        )
        self.copy_format_help_button.clicked.connect(
            lambda _checked=False: self.copy_format_help()
        )
        self.filter_input.textChanged.connect(self._on_filter_changed)
        self.asset_table.selectionModel().currentRowChanged.connect(
            self._on_table_selection_changed
        )
        self.move_up_button.clicked.connect(
            lambda _checked=False: self.move_asset_up()
        )
        self.move_down_button.clicked.connect(
            lambda _checked=False: self.move_asset_down()
        )
        self.restore_button.clicked.connect(
            lambda _checked=False: self._restore_selected_revision()
        )
        self.history_table.selectionModel().currentRowChanged.connect(
            lambda _current, _previous: self._update_action_state()
        )
        self.keep_mine_button.clicked.connect(
            lambda _checked=False: self.keep_my_edits()
        )
        self.use_external_button.clicked.connect(
            lambda _checked=False: self.use_external_version()
        )
        self.export_pending_button.clicked.connect(
            lambda _checked=False: self.export_pending_version()
        )
        self.asset_editor.inventory_committed.connect(
            self._on_inventory_committed
        )
        self.asset_editor.config_committed.connect(self._on_config_committed)
        self.asset_editor.conflict_detected.connect(self._on_conflict_detected)
        self.asset_editor.selection_changed.connect(
            self._on_editor_selection_changed
        )
        self.asset_editor.error_occurred.connect(self._on_child_error)
        self.raw_editor.inventory_committed.connect(self._on_inventory_committed)
        self.raw_editor.conflict_detected.connect(self._on_conflict_detected)
        self.template_picker.project_instantiated.connect(
            self._on_project_instantiated
        )
        self._gate.changed.connect(self._on_gate_changed)

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def service(self) -> InventoryService | None:
        return self._service

    @property
    def assets(self) -> tuple[AssetDefinition, ...]:
        return self._assets

    @property
    def groups(self) -> tuple[GroupDefinition, ...]:
        return self._groups

    @property
    def inventory_hash(self) -> str:
        return self._inventory_hash

    @property
    def config_hash(self) -> str:
        return self._config_hash

    @property
    def selected_asset_id(self) -> str | None:
        return self._selected_asset_id

    @property
    def conflict_source(self) -> str | None:
        return self._conflict_source

    @property
    def conflict_expected_hash(self) -> str | None:
        return self._inventory_hash if self._conflict_source else None

    def validation_diagnostics(self) -> tuple[Diagnostic, ...]:
        return self._diagnostics

    def history(self) -> tuple[InventoryRevision, ...]:
        return self._revisions

    # ------------------------------------------------------------------
    # Message helpers
    # ------------------------------------------------------------------

    def _set_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))
        self.status_label.clear()
        self.status_label.setVisible(False)
        if message:
            self.error_occurred.emit(message)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.status_label.setVisible(bool(message))

    def _clear_messages(self) -> None:
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.status_label.clear()
        self.status_label.setVisible(False)

    def _on_child_error(self, message: str) -> None:
        if message:
            self._set_error(message)

    def _on_gate_changed(self, _read_only: bool) -> None:
        self._update_read_only_banner()
        self._update_action_state()

    def _update_read_only_banner(self) -> None:
        if self._store is None:
            self.read_only_banner.clear()
            self.read_only_banner.setVisible(False)
            return
        read_only = self._gate.read_only or not self._store.writable
        if read_only:
            reason = (
                self._gate.reason.strip()
                if isinstance(self._gate.reason, str)
                else ""
            )
            text = "Project is open read-only. Inventory editing actions are disabled."
            if reason:
                text = f"{text} {reason}"
            self.read_only_banner.setText(text)
            self.read_only_banner.setVisible(True)
        else:
            self.read_only_banner.clear()
            self.read_only_banner.setVisible(False)

    def _update_action_state(self) -> None:
        mutable = (
            self._store is not None
            and self._store.writable
            and self._service is not None
        )
        has_selection = self._selected_asset_id is not None
        self._gate.set_writable_enabled(
            self.move_up_button, bool(mutable and has_selection)
        )
        self._gate.set_writable_enabled(
            self.move_down_button, bool(mutable and has_selection)
        )
        self._gate.set_writable_enabled(
            self.restore_button, bool(mutable and bool(self._revisions))
        )
        self._gate.set_writable_enabled(
            self.keep_mine_button, bool(mutable and self._conflict_source is not None)
        )
        conflict = self._conflict_source is not None
        self.use_external_button.setEnabled(bool(conflict and self._store is not None))
        self.export_pending_button.setEnabled(bool(conflict))

    # ------------------------------------------------------------------
    # Validation summary
    # ------------------------------------------------------------------

    def _update_validation_summary(self) -> None:
        tokens = ThemeManager.current_tokens()
        count = len(self._diagnostics)
        if count == 0:
            self.validation_summary_label.setText("0 validation errors — valid")
            self.validation_summary_label.setStyleSheet(
                f"color: {tokens['success']};"
            )
        else:
            self.validation_summary_label.setText(
                f"{count} validation error{'s' if count != 1 else ''} — see raw diagnostics"
            )
            self.validation_summary_label.setStyleSheet(
                f"color: {tokens['danger']};"
            )

    # ------------------------------------------------------------------
    # Project attachment and state loading
    # ------------------------------------------------------------------

    def attach_project(self, store: ProjectStore) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("InventoryWorkspace requires a ProjectStore")
        self._store = store
        self._service = InventoryService(store)
        self._selected_asset_id = None
        self._conflict_source = None
        self._clear_messages()
        self.asset_editor.attach_project(store)
        self.raw_editor.attach_project(store)
        self.dependencies.attach_project(store)
        self.template_picker.attach_project(store)
        self._reload_from_disk(select_id=None, discard_pending=True)
        self._update_read_only_banner()
        self._update_action_state()

    set_project = attach_project

    def detach_project(self) -> None:
        self._store = None
        self._service = None
        self._assets = ()
        self._groups = ()
        self._diagnostics = ()
        self._revisions = ()
        self._inventory_hash = ""
        self._config_hash = ""
        self._selected_asset_id = None
        self._clear_conflict()
        self.asset_model.load(())
        self.history_model.load(())
        self.asset_editor.clear_state()
        self.dependencies.refresh()
        self._update_validation_summary()
        self._update_read_only_banner()
        self._update_action_state()

    def _read_store_state(
        self,
    ) -> tuple[
        tuple[AssetDefinition, ...],
        tuple[GroupDefinition, ...],
        tuple[Diagnostic, ...],
        str,
        str,
    ]:
        assert self._store is not None
        config = self._store.load_config()
        raw = self._store.paths.inventory.read_text(encoding="utf-8")
        result = parse_inventory(raw, groups=config.groups)
        return (
            result.assets,
            tuple(config.groups),
            result.diagnostics,
            self._store.inventory_hash(),
            self._store.config_hash(),
        )

    def _sync_table_selection(self, asset_id: str | None) -> None:
        self._syncing_selection = True
        try:
            if asset_id is None:
                self.asset_table.clearSelection()
                self.asset_table.setCurrentIndex(QModelIndex())
                return
            source_row = self.asset_model.row_for_id(asset_id)
            if source_row < 0:
                self.asset_table.clearSelection()
                return
            source_index = self.asset_model.index(source_row, 0)
            proxy_index = self.asset_proxy.mapFromSource(source_index)
            if proxy_index.isValid():
                self.asset_table.setCurrentIndex(proxy_index)
                self.asset_table.selectRow(proxy_index.row())
        finally:
            self._syncing_selection = False

    def _refresh_history(self) -> None:
        if self._service is None:
            self._revisions = ()
            self.history_model.load(())
            self._update_action_state()
            return
        try:
            revisions = self._service.history()
        except AssetGenError as exc:
            self._revisions = ()
            self.history_model.load(())
            self._set_error(str(exc))
            self._update_action_state()
            return
        self._revisions = revisions
        self.history_model.load(revisions)
        if revisions:
            self.history_table.selectRow(0)
            self.history_table.setCurrentIndex(self.history_model.index(0, 0))
        self._update_action_state()

    def _reload_from_disk(
        self,
        *,
        select_id: str | None = None,
        discard_pending: bool = True,
    ) -> bool:
        if self._store is None:
            return False
        try:
            assets, groups, diagnostics, inventory_hash, config_hash = (
                self._read_store_state()
            )
        except (AssetGenError, OSError, UnicodeError) as exc:
            self._set_error(str(exc))
            return False
        self._assets = assets
        self._groups = groups
        self._diagnostics = diagnostics
        self._inventory_hash = inventory_hash
        self._config_hash = config_hash
        self._update_validation_summary()
        self.asset_model.load(assets)
        ids = [asset.id for asset in assets]
        desired = select_id if select_id is not None else self._selected_asset_id
        if desired not in ids:
            desired = ids[0] if ids else None
        self._selected_asset_id = desired
        self.asset_editor.apply_committed(
            assets,
            groups,
            inventory_hash=inventory_hash,
            config_hash=config_hash,
            select_id=desired,
            preserve_pending=not discard_pending,
        )
        if discard_pending:
            self.raw_editor.attach_project(self._store)
        else:
            self.raw_editor.refresh(preserve_pending=True)
        self.dependencies.refresh()
        if desired is not None:
            self.dependencies.set_asset(desired)
        self._sync_table_selection(desired)
        self._refresh_history()
        self._update_action_state()
        return True

    def refresh(self) -> bool:
        """Reload committed views; surface conflicts without replacing pending text."""

        if self._store is None:
            return True
        try:
            disk_inventory_hash = self._store.inventory_hash()
            disk_config_hash = self._store.config_hash()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return False
        changed = (
            disk_inventory_hash != self._inventory_hash
            or disk_config_hash != self._config_hash
        )
        if changed:
            if self.asset_editor.has_pending_edits():
                self._show_conflict("editor")
                return False
            if self.raw_editor.has_pending_edits():
                self._show_conflict("raw")
                return False
            self._reload_from_disk(
                select_id=self._selected_asset_id, discard_pending=True
            )
            return True
        # Same committed hashes: reload committed models while preserving pending
        # prompt/form text in the editor and pending raw text.
        try:
            assets, groups, diagnostics, inventory_hash, config_hash = (
                self._read_store_state()
            )
        except (AssetGenError, OSError, UnicodeError) as exc:
            self._set_error(str(exc))
            return False
        self._assets = assets
        self._groups = groups
        self._diagnostics = diagnostics
        self._inventory_hash = inventory_hash
        self._config_hash = config_hash
        self._update_validation_summary()
        self.asset_model.load(assets)
        desired = self._selected_asset_id
        if desired not in {asset.id for asset in assets}:
            desired = assets[0].id if assets else None
            self._selected_asset_id = desired
        self.asset_editor.apply_committed(
            assets,
            groups,
            inventory_hash=inventory_hash,
            config_hash=config_hash,
            select_id=desired,
            preserve_pending=True,
        )
        self.raw_editor.refresh(preserve_pending=True)
        self.dependencies.refresh()
        if desired is not None:
            self.dependencies.set_asset(desired)
        self._sync_table_selection(desired)
        self._refresh_history()
        self._update_action_state()
        return True

    reload = refresh

    def check_for_external_changes(self) -> bool:
        """Return True when an external change conflicts with pending edits."""

        if self._store is None:
            return False
        try:
            disk_inventory_hash = self._store.inventory_hash()
            disk_config_hash = self._store.config_hash()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return False
        changed = (
            disk_inventory_hash != self._inventory_hash
            or disk_config_hash != self._config_hash
        )
        if not changed:
            return False
        if self.asset_editor.has_pending_edits():
            self._show_conflict("editor")
            return True
        if self.raw_editor.has_pending_edits():
            self._show_conflict("raw")
            return True
        self._reload_from_disk(
            select_id=self._selected_asset_id, discard_pending=True
        )
        return False

    def _on_conflict_detected(self, source: str) -> None:
        self._show_conflict(source if source in ("editor", "raw") else "editor")

    def _show_conflict(self, source: str) -> None:
        self._conflict_source = source
        pending = (
            self.asset_editor.pending_prompt_text()
            if source == "editor"
            else self.raw_editor.pending_version_text()
        )
        preview = ""
        if source == "editor" and pending:
            first_line = pending.splitlines()[0] if pending.splitlines() else pending
            preview = f" Pending prompt text is preserved: {first_line[:80]!r}."
        self.conflict_label.setText(
            "Inventory changed on disk while you have pending edits. "
            f"{preview} Choose Keep my edits, Use external version, or "
            "Export my pending version; neither version is overwritten until "
            "you choose."
        )
        self.conflict_banner.setVisible(True)
        self.error_label.clear()
        self.error_label.setVisible(False)
        self._update_action_state()

    def _clear_conflict(self) -> None:
        self._conflict_source = None
        self.conflict_banner.setVisible(False)
        self.conflict_label.clear()
        self._update_action_state()

    # ------------------------------------------------------------------
    # Selection, filtering, and child signal handlers
    # ------------------------------------------------------------------

    def _on_filter_changed(self, text: str) -> None:
        self.asset_proxy.setFilterFixedString(text)
        if self._selected_asset_id is not None:
            self._sync_table_selection(self._selected_asset_id)

    def set_filter_text(self, text: str) -> None:
        self.filter_input.setText(text or "")

    def _on_table_selection_changed(
        self, current: QModelIndex, _previous: QModelIndex = QModelIndex()
    ) -> None:
        if self._syncing_selection or not current.isValid():
            return
        source = self.asset_proxy.mapToSource(current)
        asset = self.asset_model.asset_at(source.row())
        if asset is None:
            return
        self._selected_asset_id = asset.id
        self.asset_editor.select_asset(asset.id)
        self.dependencies.set_asset(asset.id)
        self._update_action_state()

    def _on_editor_selection_changed(self, asset_id: str) -> None:
        if asset_id == "":
            self._selected_asset_id = None
            self.dependencies.set_asset(None)
            self._update_action_state()
            return
        self._selected_asset_id = asset_id
        if not self._syncing_selection:
            self._syncing_selection = True
            try:
                self._sync_table_selection(asset_id)
            finally:
                self._syncing_selection = False
        self.dependencies.set_asset(asset_id)
        self._update_action_state()

    def select_asset(self, asset_id: str) -> bool:
        if not any(asset.id == asset_id for asset in self._assets):
            return False
        self._selected_asset_id = asset_id
        self._sync_table_selection(asset_id)
        self.asset_editor.select_asset(asset_id)
        self.dependencies.set_asset(asset_id)
        self._update_action_state()
        return True

    # ------------------------------------------------------------------
    # Committed-result refresh handlers
    # ------------------------------------------------------------------

    def _on_inventory_committed(self, new_hash: str) -> None:
        if self._store is None:
            return
        self._conflict_source = None
        self.conflict_banner.setVisible(False)
        self.conflict_label.clear()
        desired = self._selected_asset_id
        loaded = self.asset_editor.loaded_asset
        if loaded is not None:
            desired = loaded.id
        self._selected_asset_id = desired
        self._reload_from_disk(select_id=desired, discard_pending=False)
        self.inventory_changed.emit(new_hash)
        self._update_action_state()

    def _on_config_committed(self, new_config_hash: str) -> None:
        if self._store is None:
            return
        try:
            assets, groups, diagnostics, inventory_hash, config_hash = (
                self._read_store_state()
            )
        except (AssetGenError, OSError, UnicodeError) as exc:
            self._set_error(str(exc))
            return
        self._assets = assets
        self._groups = groups
        self._diagnostics = diagnostics
        self._inventory_hash = inventory_hash
        self._config_hash = config_hash or new_config_hash
        self._update_validation_summary()
        self.asset_model.load(assets)
        desired = self._selected_asset_id
        self.asset_editor.apply_committed(
            assets,
            groups,
            inventory_hash=inventory_hash,
            config_hash=config_hash or new_config_hash,
            select_id=desired,
            preserve_pending=True,
        )
        self.raw_editor.refresh(preserve_pending=True)
        self.dependencies.refresh()
        if desired is not None:
            self.dependencies.set_asset(desired)
        self._sync_table_selection(desired)
        self._update_action_state()

    def _on_project_instantiated(self, path: str) -> None:
        self._set_status(f"Created project from template at {path}.")
        self.project_instantiated.emit(path)

    # ------------------------------------------------------------------
    # Reordering
    # ------------------------------------------------------------------

    def _reorder_block_reason(self) -> str | None:
        if self._store is None or self._service is None:
            return "No project is open."
        if not self._gate.can_mutate:
            reason = self._gate.reason.strip() if isinstance(self._gate.reason, str) else ""
            if reason:
                return f"Project is open read-only: {reason}"
            return "Project is open read-only."
        if not self._store.writable:
            return "Project is open read-only."
        return None

    def _handle_mutation_error(
        self, exc: AssetGenError, *, expected_hash: str
    ) -> bool:
        if isinstance(exc, ConflictError) and self._store is not None:
            try:
                observed = self._store.inventory_hash()
            except AssetGenError:
                observed = None
            if observed is not None and observed != expected_hash:
                self._show_conflict(
                    "editor"
                    if self.asset_editor.has_pending_edits()
                    else (
                        "raw"
                        if self.raw_editor.has_pending_edits()
                        else "editor"
                    )
                )
                return False
        self._set_error(str(exc))
        return False

    def reorder_assets(self, asset_ids: Sequence[str]) -> bool:
        reason = self._reorder_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        assert self._service is not None
        self._clear_messages()
        expected = self._inventory_hash
        try:
            new_hash = self._service.reorder(
                list(asset_ids), expected_hash=expected, actor=self.actor
            )
        except AssetGenError as exc:
            return self._handle_mutation_error(exc, expected_hash=expected)
        self._selected_asset_id = asset_ids[0] if asset_ids else None
        self._on_inventory_committed(new_hash)
        self._set_status("Reordered inventory assets.")
        return True

    def move_asset_up(self, asset_id: str | None = None) -> bool:
        return self._move_asset(asset_id, -1)

    def move_asset_down(self, asset_id: str | None = None) -> bool:
        return self._move_asset(asset_id, 1)

    def _move_asset(self, asset_id: str | None, delta: int) -> bool:
        reason = self._reorder_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        target = asset_id if asset_id is not None else self._selected_asset_id
        ids = [asset.id for asset in self._assets]
        if target is None or target not in ids:
            self._set_error("Select an asset to reorder.")
            return False
        index = ids.index(target)
        new_index = index + delta
        if new_index < 0 or new_index >= len(ids):
            self._set_status("Asset is already at the boundary of the order.")
            return True
        reordered = list(ids)
        reordered[index], reordered[new_index] = reordered[new_index], reordered[index]
        self._selected_asset_id = target
        return self.reorder_assets(reordered)

    # ------------------------------------------------------------------
    # Revision history restore
    # ------------------------------------------------------------------

    def _selected_revision_id(self) -> str | None:
        current = self.history_table.currentIndex()
        if current.isValid():
            revision = self.history_model.revision_at(current.row())
            if revision is not None:
                return revision.revision_id
        if self._revisions:
            return self._revisions[0].revision_id
        return None

    def _restore_selected_revision(self) -> None:
        revision_id = self._selected_revision_id()
        if revision_id is None:
            self._set_error("Select an inventory revision to restore.")
            return
        self.restore_revision(revision_id)

    def restore_revision(
        self, revision_id: str, *, confirmed: bool | None = None
    ) -> bool:
        reason = self._reorder_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        assert self._service is not None and self._store is not None
        self._clear_messages()
        revision = next(
            (item for item in self._revisions if item.revision_id == revision_id),
            None,
        )
        if revision is None:
            self._set_error(f"unknown inventory revision {revision_id!r}")
            return False
        message = (
            f"Restore inventory revision {revision_id}?\n\n"
            "This replaces the current canonical inventory with that revision "
            "after saving the current text to history. Assets with production "
            "history cannot be removed by a restore."
        )
        if confirmed is None:
            confirmed = bool(self._confirm_fn(message))
        if not confirmed:
            self._set_status("Restore cancelled.")
            return False
        expected = self._inventory_hash
        try:
            new_hash = self._service.restore(
                revision_id,
                expected_hash=expected,
                confirmed=True,
                actor=self.actor,
            )
        except AssetGenError as exc:
            return self._handle_mutation_error(exc, expected_hash=expected)
        self._conflict_source = None
        self.conflict_banner.setVisible(False)
        self._reload_from_disk(
            select_id=self._selected_asset_id, discard_pending=True
        )
        self._set_status(f"Restored inventory revision {revision_id}.")
        self.inventory_changed.emit(new_hash)
        return True

    # ------------------------------------------------------------------
    # Conflict resolution
    # ------------------------------------------------------------------

    def _current_disk_hash(self) -> str:
        if self._store is None:
            return ""
        try:
            return self._store.inventory_hash()
        except AssetGenError:
            return ""

    def keep_my_edits(self) -> bool:
        reason = self._reorder_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        if self._conflict_source is None:
            self._set_error("There is no conflict to resolve.")
            return False
        source = self._conflict_source
        expected = self._current_disk_hash()
        if source == "editor":
            if not self.asset_editor.has_pending_edits():
                self._clear_conflict()
                self._set_status("No pending edits to apply.")
                return True
            ok = self.asset_editor.apply_pending(expected_hash=expected)
        else:
            if not self.raw_editor.has_pending_edits():
                self._clear_conflict()
                self._set_status("No pending edits to apply.")
                return True
            ok = self.raw_editor.apply_pending(expected_hash=expected)
        if not ok:
            return False
        if self._conflict_source is not None:
            self._clear_conflict()
        if self._store is not None:
            self._reload_from_disk(
                select_id=self._selected_asset_id, discard_pending=True
            )
        self._clear_messages()
        self._set_status("Kept your edits over the external version.")
        return True

    def use_external_version(self) -> bool:
        if self._store is None:
            self._set_error("No project is open.")
            return False
        self._clear_messages()
        self._clear_conflict()
        self._reload_from_disk(
            select_id=self._selected_asset_id, discard_pending=True
        )
        self._set_status("Loaded the external version from disk.")
        return True

    def export_pending_version(self, path: Path | str | None = None) -> Path | None:
        if self._store is None:
            self._set_error("No project is open.")
            return None
        source = self._conflict_source
        if source is None:
            source = (
                "editor" if self.asset_editor.has_pending_edits() else "raw"
            )
        try:
            if source == "editor":
                text = self.asset_editor.pending_inventory_text()
            else:
                text = self.raw_editor.pending_version_text()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return None
        target: Path | None
        if path is not None:
            target = Path(path)
        elif self.export_path_provider is not None:
            chosen = self.export_path_provider()
            target = Path(chosen) if chosen is not None else None
        else:
            chosen, _filter = QFileDialog.getSaveFileName(
                self,
                "Export pending inventory version",
                "inventory-pending.txt",
                "Text files (*.txt);;All files (*)",
            )
            target = Path(chosen) if chosen else None
        if target is None:
            self._set_status("Pending inventory export cancelled.")
            return None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        except OSError as exc:
            self._set_error(f"cannot export pending inventory: {exc}")
            return None
        self._clear_messages()
        self._set_status(f"Exported pending inventory version to {target}.")
        return target

    # ------------------------------------------------------------------
    # Canonical export and format help (available while read-only)
    # ------------------------------------------------------------------

    def canonical_text(self) -> str:
        if self._store is None or self._service is None:
            raise ValidationFailed("No project is open.")
        return write_inventory(self._service.assets())

    def export_canonical_text(
        self, path: Path | str | None = None
    ) -> Path | None:
        try:
            text = self.canonical_text()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return None
        target: Path | None
        if path is not None:
            target = Path(path)
        elif self.canonical_export_path_provider is not None:
            chosen = self.canonical_export_path_provider()
            target = Path(chosen) if chosen is not None else None
        elif self.export_path_provider is not None:
            chosen = self.export_path_provider()
            target = Path(chosen) if chosen is not None else None
        else:
            chosen, _filter = QFileDialog.getSaveFileName(
                self,
                "Export canonical inventory",
                "inventory.txt",
                "Text files (*.txt);;All files (*)",
            )
            target = Path(chosen) if chosen else None
        if target is None:
            self._set_status("Canonical inventory export cancelled.")
            return None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        except OSError as exc:
            self._set_error(f"cannot export canonical inventory: {exc}")
            return None
        self._clear_messages()
        self._set_status(f"Exported canonical inventory to {target}.")
        return target

    def copy_canonical_text(self) -> bool:
        try:
            text = self.canonical_text()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return False
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)
        self._clear_messages()
        self._set_status("Copied canonical inventory to the clipboard.")
        return True

    def format_help_text(self) -> str:
        return self.raw_editor.format_help_text()

    def copy_format_help(self) -> bool:
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.format_help_text())
        self._set_status("Copied the format specification to the clipboard.")
        return True
