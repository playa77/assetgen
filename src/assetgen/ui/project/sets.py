"""Set administration and explicit group redo/copy operations."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError
from assetgen.domain.sets import GroupOperationPreview, GroupSummary, SetSummary
from assetgen.project.store import ProjectStore
from assetgen.sets import SetService
from assetgen.ui.controllers import JobController, MutationGate
from assetgen.ui.project.statistics import format_usd
from assetgen.ui.theme import ThemeManager

__all__ = ["SET_COLUMNS", "SetManager"]

SET_COLUMNS: tuple[str, ...] = (
    "Set",
    "Active",
    "Approved",
    "Attempts",
    "Cost",
    "Created",
)


class SetManager(QWidget):
    """List sets, switch/create/delete them, and run explicit group ops."""

    active_set_changed = Signal(str)
    sets_changed = Signal()
    error_occurred = Signal(str)
    status_message = Signal(str)
    operation_completed = Signal(object)

    def __init__(
        self,
        store: ProjectStore | None = None,
        mutation_gate: MutationGate | None = None,
        job_controller: JobController | None = None,
        parent: QWidget | None = None,
        *,
        set_service: SetService | None = None,
        actor: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("setManager")
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self.mutation_gate = self._gate
        self._owns_jobs = job_controller is None
        self._jobs = (
            job_controller if job_controller is not None else JobController(self)
        )
        self._store: ProjectStore | None = None
        self._service: SetService | None = None
        self._actor = actor
        self._summaries: tuple[SetSummary, ...] = ()
        self._groups: tuple[GroupSummary, ...] = ()
        self._active_set_id: str | None = None
        self._selected_set_id: str | None = None
        self._current_preview: GroupOperationPreview | None = None
        self._current_preview_kind: str | None = None
        self._busy = False
        self._filling_table = False
        self.last_error: str | None = None
        self.last_operation_result: GroupOperationPreview | None = None
        self._mutating_buttons: list[QPushButton] = []

        self._build_ui()
        self._connect_signals()
        if store is not None:
            self.attach_project(store, set_service=set_service)
        else:
            self._update_controls()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        header = QHBoxLayout()
        self.heading_label = QLabel("Sets")
        self.heading_label.setObjectName("setsHeadingLabel")
        font = self.heading_label.font()
        font.setBold(True)
        self.heading_label.setFont(font)
        header.addWidget(self.heading_label)
        header.addStretch(1)
        self.refresh_button = QPushButton("Refresh sets")
        self.refresh_button.setObjectName("setsRefreshButton")
        self.refresh_button.setToolTip("Reload sets and groups from the project")
        header.addWidget(self.refresh_button)
        layout.addLayout(header)

        self.sets_table = QTableWidget(0, len(SET_COLUMNS), self)
        self.sets_table.setObjectName("setsTable")
        self.sets_table.setAccessibleName("Production sets")
        self.sets_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.sets_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.sets_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.sets_table.verticalHeader().setVisible(False)
        self.sets_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.sets_table.horizontalHeader().setStretchLastSection(True)
        self.sets_table.setHorizontalHeaderLabels(list(SET_COLUMNS))
        self.sets_table.setStyleSheet(
            f"QTableWidget#setsTable {{ background-color: {tokens['surface_raised']}; "
            f"border: 1px solid {tokens['border']}; }}"
        )
        layout.addWidget(self.sets_table, 1)

        create_row = QHBoxLayout()
        self.new_set_name_edit = QLineEdit()
        self.new_set_name_edit.setObjectName("newSetNameEdit")
        self.new_set_name_edit.setPlaceholderText("New set name")
        self.new_set_name_edit.setAccessibleName("New set name")
        create_row.addWidget(self.new_set_name_edit, 1)
        self.create_set_button = QPushButton("Create empty set")
        self.create_set_button.setObjectName("createSetButton")
        self.create_set_button.setProperty("primary", True)
        self.create_set_button.setToolTip(
            "Create an isolated empty set with no attempts, approvals, exports, "
            "prompt overrides, or cross-set references"
        )
        create_row.addWidget(self.create_set_button)
        layout.addLayout(create_row)

        actions_row = QHBoxLayout()
        self.switch_set_button = QPushButton("Switch set")
        self.switch_set_button.setObjectName("switchSetButton")
        self.switch_set_button.setToolTip(
            "Make the selected set active; the choice persists across restarts"
        )
        actions_row.addWidget(self.switch_set_button)
        actions_row.addSpacing(12)
        self.delete_name_edit = QLineEdit()
        self.delete_name_edit.setObjectName("deleteSetNameEdit")
        self.delete_name_edit.setPlaceholderText(
            "Type the selected set's display name to confirm deletion"
        )
        self.delete_name_edit.setAccessibleName("Set deletion confirmation name")
        actions_row.addWidget(self.delete_name_edit, 1)
        self.delete_set_button = QPushButton("Delete inactive set")
        self.delete_set_button.setObjectName("deleteSetButton")
        self.delete_set_button.setToolTip(
            "Delete the selected inactive set permanently after typing its exact "
            "display name"
        )
        actions_row.addWidget(self.delete_set_button)
        layout.addLayout(actions_row)

        group_box = QGroupBox("Group operations")
        group_box.setObjectName("groupOperationsGroup")
        group_layout = QVBoxLayout(group_box)
        group_layout.setSpacing(6)

        group_row = QHBoxLayout()
        group_row.addWidget(QLabel("Group:"))
        self.groups_combo = QComboBox()
        self.groups_combo.setObjectName("groupsCombo")
        self.groups_combo.setAccessibleName("Group")
        self.groups_combo.setMinimumWidth(180)
        group_row.addWidget(self.groups_combo)
        group_row.addStretch(1)
        self.preview_redo_button = QPushButton("Preview group redo")
        self.preview_redo_button.setObjectName("previewRedoButton")
        self.preview_redo_button.setToolTip(
            "Preview clearing group approvals in the active set; attempts are kept"
        )
        self.preview_copy_button = QPushButton("Preview group copy")
        self.preview_copy_button.setObjectName("previewCopyButton")
        self.preview_copy_button.setToolTip(
            "Preview copying approved group assets from another set into the "
            "active set"
        )
        group_row.addWidget(self.preview_redo_button)
        group_row.addWidget(self.preview_copy_button)
        group_layout.addLayout(group_row)

        source_row = QHBoxLayout()
        source_row.addWidget(QLabel("Copy source set:"))
        self.copy_source_combo = QComboBox()
        self.copy_source_combo.setObjectName("copySourceSetCombo")
        self.copy_source_combo.setAccessibleName("Copy source set")
        self.copy_source_combo.setMinimumWidth(180)
        source_row.addWidget(self.copy_source_combo)
        source_row.addStretch(1)
        group_layout.addLayout(source_row)

        self.preview_text = QPlainTextEdit()
        self.preview_text.setObjectName("setOperationPreviewText")
        self.preview_text.setReadOnly(True)
        self.preview_text.setPlaceholderText(
            "Select a group and preview redo or copy to see exact scope and plan hash."
        )
        self.preview_text.setMinimumHeight(130)
        group_layout.addWidget(self.preview_text)

        self.confirm_operation_button = QPushButton("Confirm operation")
        self.confirm_operation_button.setObjectName("confirmGroupOperationButton")
        self.confirm_operation_button.setToolTip(
            "Explicitly confirm the previewed group operation using its plan hash"
        )
        group_layout.addWidget(self.confirm_operation_button)
        layout.addWidget(group_box)

        self.last_result_label = QLabel("")
        self.last_result_label.setObjectName("setOperationResultLabel")
        self.last_result_label.setWordWrap(True)
        self.last_result_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.last_result_label)

        self.error_label = QLabel("")
        self.error_label.setObjectName("setsErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        self.status_label = QLabel("")
        self.status_label.setObjectName("setsStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {tokens['text_muted']};")
        layout.addWidget(self.status_label)

        for button in (
            self.create_set_button,
            self.switch_set_button,
            self.delete_set_button,
            self.confirm_operation_button,
        ):
            self._gate.register(button)
            self._mutating_buttons.append(button)

    def _connect_signals(self) -> None:
        self._gate.changed.connect(self._update_controls)
        self.refresh_button.clicked.connect(self.refresh)
        self.create_set_button.clicked.connect(
            lambda _checked=False: self.create_empty_set(
                self.new_set_name_edit.text()
            )
        )
        self.new_set_name_edit.returnPressed.connect(
            lambda: self.create_empty_set(self.new_set_name_edit.text())
        )
        self.switch_set_button.clicked.connect(
            lambda _checked=False: self.switch_selected()
        )
        self.delete_set_button.clicked.connect(
            lambda _checked=False: self.delete_selected()
        )
        self.preview_redo_button.clicked.connect(
            lambda _checked=False: self.preview_redo()
        )
        self.preview_copy_button.clicked.connect(
            lambda _checked=False: self.preview_copy()
        )
        self.confirm_operation_button.clicked.connect(
            lambda _checked=False: self.confirm_pending_preview()
        )
        self.sets_table.itemSelectionChanged.connect(self._on_selection_changed)

    # ------------------------------------------------------------------
    # Properties and helpers
    # ------------------------------------------------------------------

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def set_service(self) -> SetService | None:
        return self._service

    @property
    def job_controller(self) -> Any:
        return self._jobs

    @property
    def summaries(self) -> tuple[SetSummary, ...]:
        return self._summaries

    @property
    def groups(self) -> tuple[GroupSummary, ...]:
        return self._groups

    @property
    def active_set_id(self) -> str | None:
        return self._active_set_id

    @property
    def selected_set_id(self) -> str | None:
        return self._selected_set_id

    @property
    def current_preview(self) -> GroupOperationPreview | None:
        return self._current_preview

    @property
    def current_preview_kind(self) -> str | None:
        return self._current_preview_kind

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def is_running(self) -> bool:
        return self._busy

    def _show_error(self, message: str) -> None:
        self.last_error = message
        self.error_label.setText(message)
        self.error_label.setVisible(True)
        self.error_occurred.emit(message)

    def _clear_error(self) -> None:
        self.last_error = None
        self.error_label.clear()
        self.error_label.setVisible(False)

    def _show_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.status_message.emit(message)

    def _require_mutable(self) -> bool:
        if self._store is None or self._service is None:
            self._show_error("No project is open.")
            return False
        if self._gate.read_only:
            self._show_error(
                "Project is read-only; set changes are disabled in this window."
            )
            return False
        if self._busy:
            self._show_error(
                "A set operation is already running. Wait for it to finish."
            )
            return False
        return True

    # ------------------------------------------------------------------
    # Context and rendering
    # ------------------------------------------------------------------

    def attach_project(
        self,
        store: ProjectStore,
        *,
        set_service: SetService | None = None,
    ) -> None:
        self._store = store
        if set_service is not None:
            self._service = set_service
        else:
            self._service = SetService(store, actor=self._actor)
        self._active_set_id = None
        self._selected_set_id = None
        self._current_preview = None
        self._current_preview_kind = None
        self.last_operation_result = None
        self.last_error = None
        self._busy = False
        self.error_label.setVisible(False)
        self.last_result_label.clear()
        self.preview_text.clear()
        self.preview_text.setPlaceholderText(
            "Select a group and preview redo or copy to see exact scope and plan hash."
        )
        self.status_label.clear()
        self.refresh()

    def refresh(self) -> None:
        if self._store is None or self._service is None:
            self._summaries = ()
            self._groups = ()
            self._active_set_id = None
            self._selected_set_id = None
            self._render_table()
            self._populate_combos()
            self._update_controls()
            return
        old_active = self._active_set_id
        previous_selection = self._selected_set_id
        try:
            summaries = self._service.summaries()
            groups = self._service.groups()
        except AssetGenError as exc:
            self._summaries = ()
            self._groups = ()
            self._render_table()
            self._populate_combos()
            self._show_error(f"Cannot load sets: {exc}")
            self._update_controls()
            return
        self._summaries = summaries
        self._groups = groups
        active_id = next(
            (item.set_id for item in summaries if item.active),
            None,
        )
        if active_id is None:
            try:
                active_id = self._store.load_config().active_set
            except AssetGenError:
                active_id = None
        self._active_set_id = active_id
        if old_active is not None and old_active != active_id:
            self._invalidate_preview()
        self._render_table()
        self._populate_combos()
        available = {item.set_id for item in summaries}
        desired = previous_selection if previous_selection in available else active_id
        if desired is not None and not self._select_set_internal(desired):
            self._selected_set_id = None
        self._update_controls()

    def _render_table(self) -> None:
        self._filling_table = True
        self.sets_table.blockSignals(True)
        try:
            self.sets_table.setRowCount(len(self._summaries))
            for row, summary in enumerate(self._summaries):
                values = (
                    f"{summary.set_id} — {summary.name}",
                    "Yes" if summary.active else "No",
                    f"{summary.approved_count}/{summary.asset_count}",
                    str(summary.attempt_count),
                    (
                        f"known cost {format_usd(summary.known_cost_usd)} · unknown"
                        if summary.has_unknown_cost
                        else format_usd(summary.known_cost_usd)
                    ),
                    summary.created_at,
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, summary.set_id)
                    self.sets_table.setItem(row, column, item)
        finally:
            self.sets_table.blockSignals(False)
            self._filling_table = False

    def _populate_combos(self) -> None:
        group_value = self.groups_combo.currentData()
        self.groups_combo.blockSignals(True)
        self.groups_combo.clear()
        for group in self._groups:
            self.groups_combo.addItem(f"{group.display_name} ({group.group_id})", group.group_id)
        index = self.groups_combo.findData(group_value)
        if index >= 0:
            self.groups_combo.setCurrentIndex(index)
        elif self.groups_combo.count() > 0:
            self.groups_combo.setCurrentIndex(0)
        self.groups_combo.blockSignals(False)

        source_value = self.copy_source_combo.currentData()
        self.copy_source_combo.blockSignals(True)
        self.copy_source_combo.clear()
        for summary in self._summaries:
            self.copy_source_combo.addItem(
                f"{summary.name} ({summary.set_id})", summary.set_id
            )
        index = self.copy_source_combo.findData(source_value)
        if index >= 0:
            self.copy_source_combo.setCurrentIndex(index)
        else:
            fallback = next(
                (item.set_id for item in self._summaries if not item.active),
                self._summaries[0].set_id if self._summaries else None,
            )
            if fallback is not None:
                index = self.copy_source_combo.findData(fallback)
                if index >= 0:
                    self.copy_source_combo.setCurrentIndex(index)
        self.copy_source_combo.blockSignals(False)

    def _select_set_internal(self, set_id: str) -> bool:
        for row in range(self.sets_table.rowCount()):
            item = self.sets_table.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == set_id:
                self._filling_table = True
                try:
                    self.sets_table.setCurrentCell(row, 0)
                    self.sets_table.selectRow(row)
                finally:
                    self._filling_table = False
                self._selected_set_id = set_id
                return True
        return False

    def select_set(self, set_id: str) -> bool:
        found = self._select_set_internal(set_id)
        if not found and self._store is not None:
            self._show_error(f"Unknown set {set_id!r}.")
        self._update_controls()
        return found

    def _on_selection_changed(self) -> None:
        if self._filling_table:
            return
        row = self.sets_table.currentRow()
        item = self.sets_table.item(row, 0) if row >= 0 else None
        self._selected_set_id = (
            item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        )
        self._update_controls()

    # ------------------------------------------------------------------
    # Controls and read-only gating
    # ------------------------------------------------------------------

    def _update_controls(self) -> None:
        attached = self._store is not None and self._service is not None
        busy = self._busy
        selected = self._selected_set_id
        active = self._active_set_id
        selected_exists = selected is not None and any(
            summary.set_id == selected for summary in self._summaries
        )
        selected_inactive = (
            selected_exists and selected is not None and selected != active
        )
        create_enabled = attached and not busy
        switch_enabled = attached and not busy and selected_inactive
        delete_enabled = attached and not busy and selected_inactive
        confirm_enabled = (
            attached
            and not busy
            and self._current_preview is not None
            and self._current_preview_kind is not None
        )
        self._gate.set_writable_enabled(self.create_set_button, create_enabled)
        self._gate.set_writable_enabled(self.switch_set_button, switch_enabled)
        self._gate.set_writable_enabled(self.delete_set_button, delete_enabled)
        self._gate.set_writable_enabled(
            self.confirm_operation_button, confirm_enabled
        )

        self.refresh_button.setEnabled(attached)
        previews_enabled = attached and not busy and bool(self._groups)
        self.preview_redo_button.setEnabled(previews_enabled)
        self.preview_copy_button.setEnabled(previews_enabled)
        self.groups_combo.setEnabled(attached)
        self.copy_source_combo.setEnabled(attached)
        self.sets_table.setEnabled(attached)
        self.preview_text.setEnabled(True)
        if busy:
            self.confirm_operation_button.setText("Running group operation…")
        elif self._current_preview_kind == "redo":
            self.confirm_operation_button.setText("Confirm group redo")
        elif self._current_preview_kind == "copy":
            self.confirm_operation_button.setText("Confirm group copy")
        else:
            self.confirm_operation_button.setText("Confirm operation")

    # ------------------------------------------------------------------
    # Set lifecycle actions
    # ------------------------------------------------------------------

    def create_empty_set(self, name: str) -> SetSummary | None:
        if not self._require_mutable():
            return None
        assert self._service is not None
        try:
            summary = self._service.create_empty(name)
        except AssetGenError as exc:
            self._show_error(str(exc))
            return None
        self._clear_error()
        self.refresh()
        self.select_set(summary.set_id)
        self.new_set_name_edit.clear()
        self._show_status(
            f"Created empty set {summary.name!r} ({summary.set_id})."
        )
        self.sets_changed.emit()
        return summary

    def switch_to_set(self, set_id: str) -> SetSummary | None:
        if not self._require_mutable():
            return None
        assert self._service is not None
        try:
            summary = self._service.switch(set_id)
        except AssetGenError as exc:
            self._show_error(str(exc))
            return None
        self._clear_error()
        self.refresh()
        self.select_set(summary.set_id)
        self._show_status(
            f"Active set switched to {summary.name!r} ({summary.set_id})."
        )
        self.active_set_changed.emit(summary.set_id)
        self.sets_changed.emit()
        return summary

    def switch_selected(self) -> SetSummary | None:
        selected = self._selected_set_id
        if selected is None:
            self._show_error("Select a set to switch to.")
            return None
        return self.switch_to_set(selected)

    def delete_set(
        self, set_id: str, confirmation_name: str
    ) -> SetSummary | None:
        if not self._require_mutable():
            return None
        assert self._service is not None
        try:
            summary = self._service.delete(set_id, confirmation_name)
        except AssetGenError as exc:
            self._show_error(str(exc))
            return None
        self._clear_error()
        self.refresh()
        self.delete_name_edit.clear()
        self._show_status(
            f"Deleted set {summary.name!r} ({summary.set_id})."
        )
        self.sets_changed.emit()
        return summary

    def delete_selected(self) -> SetSummary | None:
        selected = self._selected_set_id
        if selected is None:
            self._show_error("Select an inactive set to delete.")
            return None
        return self.delete_set(selected, self.delete_name_edit.text())

    # ------------------------------------------------------------------
    # Group operations
    # ------------------------------------------------------------------

    def _invalidate_preview(self, message: str | None = None) -> None:
        self._current_preview = None
        self._current_preview_kind = None
        if message:
            self.preview_text.setPlainText(message)
        else:
            self.preview_text.clear()
        self.preview_text.setPlaceholderText(
            "Select a group and preview redo or copy to see exact scope and plan hash."
        )

    def _render_preview(
        self, preview: GroupOperationPreview, kind: str
    ) -> None:
        kind_value = getattr(preview.operation, "value", str(preview.operation))
        aliases = ", ".join(preview.aliases) if preview.aliases else "none"
        members = ", ".join(preview.members) if preview.members else "none"
        approved = (
            ", ".join(preview.approved_members)
            if preview.approved_members
            else "none"
        )
        unapproved = (
            ", ".join(preview.unapproved_members)
            if preview.unapproved_members
            else "none"
        )
        lines = [
            f"Operation: {kind_value}",
            f"Group: {preview.display_name} ({preview.group_id})",
            f"Aliases: {aliases}",
            f"Source set: {preview.source_set}",
            f"Destination set: {preview.destination_set}",
            f"Members ({len(preview.members)}): {members}",
            f"Approved members ({len(preview.approved_members)}): {approved}",
            f"Unapproved members ({len(preview.unapproved_members)}): {unapproved}",
        ]
        if kind == "redo":
            lines.append(
                "Effect: clears approvals and integration membership for group "
                "members in the active set; attempts are retained."
            )
            cleared = preview.details.get("cleared_approvals", ())
            lines.append(
                f"Cleared approvals ({len(cleared)}): "
                + (", ".join(cleared) if cleared else "none")
            )
            integration_members = preview.details.get("integration_members", ())
            lines.append(
                "Integration membership removed: "
                + (
                    ", ".join(integration_members)
                    if integration_members
                    else "none"
                )
            )
        else:
            lines.append(
                "Effect: copies approved group assets and exports into the active "
                "destination set with new attempts; unapproved members stay unchanged."
            )
            skipped = preview.details.get("skipped_unapproved", ())
            lines.append(
                f"Skipped unapproved ({len(skipped)}): "
                + (", ".join(skipped) if skipped else "none")
            )
            copied = preview.details.get("copied_assets", ())
            if copied:
                lines.append(f"Copied assets ({len(copied)}):")
                for entry in copied:
                    lines.append(
                        f"  {entry['asset_id']}: attempt "
                        f"{entry['source_attempt_number']} in {entry['source_set']} -> "
                        f"attempt {entry['destination_attempt_number']} in "
                        f"{entry['destination_set']}"
                    )
        lines.append(f"Plan hash: {preview.plan_hash}")
        self.preview_text.setPlainText("\n".join(lines))

    def _selected_group_id(self, group_id: str | None) -> str | None:
        if group_id is not None:
            return group_id
        data = self.groups_combo.currentData()
        if isinstance(data, str) and data:
            return data
        self._show_error("Select a group before previewing a group operation.")
        return None

    def preview_redo(self, group_id: str | None = None) -> GroupOperationPreview | None:
        if self._store is None or self._service is None:
            self._show_error("No project is open.")
            return None
        if self._busy:
            self._show_error(
                "A set operation is already running. Wait for it to finish."
            )
            return None
        resolved = self._selected_group_id(group_id)
        if resolved is None:
            return None
        try:
            preview = self._service.preview_redo(resolved)
        except AssetGenError as exc:
            self._invalidate_preview()
            self._show_error(str(exc))
            self._update_controls()
            return None
        self._current_preview = preview
        self._current_preview_kind = "redo"
        self._clear_error()
        self._render_preview(preview, "redo")
        self._update_controls()
        self._show_status(
            "Preview ready — review the text scope and confirm explicitly."
        )
        return preview

    def preview_copy(
        self,
        group_id: str | None = None,
        source_set: str | None = None,
    ) -> GroupOperationPreview | None:
        if self._store is None or self._service is None:
            self._show_error("No project is open.")
            return None
        if self._busy:
            self._show_error(
                "A set operation is already running. Wait for it to finish."
            )
            return None
        resolved_group = self._selected_group_id(group_id)
        if resolved_group is None:
            return None
        if source_set is None:
            data = self.copy_source_combo.currentData()
            source_set = data if isinstance(data, str) and data else None
        if source_set is None:
            self._show_error("Select a source set before previewing a copy.")
            return None
        try:
            preview = self._service.preview_copy(resolved_group, source_set)
        except AssetGenError as exc:
            self._invalidate_preview()
            self._show_error(str(exc))
            self._update_controls()
            return None
        self._current_preview = preview
        self._current_preview_kind = "copy"
        self._clear_error()
        self._render_preview(preview, "copy")
        self._update_controls()
        self._show_status(
            "Preview ready — review the text scope and confirm explicitly."
        )
        return preview

    def confirm_pending_preview(self) -> bool:
        if self._store is None or self._service is None:
            self._show_error("No project is open.")
            return False
        if self._gate.read_only:
            self._show_error(
                "Project is read-only; set changes are disabled in this window."
            )
            return False
        if self._busy:
            self._show_error(
                "A set operation is already running. Wait for it to finish."
            )
            return False
        preview = self._current_preview
        kind = self._current_preview_kind
        if preview is None or kind not in ("redo", "copy"):
            self._show_error("Preview a group operation before confirming.")
            return False
        # The explicit accept is the only place the preview's hash becomes a
        # Task 10 confirmation.
        confirmation = preview.confirmation()
        service = self._service
        self._clear_error()
        self._set_busy(True, f"Running group {kind}…")

        def work() -> Any:
            if kind == "redo":
                return service.redo_group(preview.group_id, confirmation)
            return service.copy_group(
                preview.group_id, preview.source_set, confirmation
            )

        def on_success(result: Any) -> None:
            self._on_operation_success(result, preview, kind)

        def on_failure(exc: BaseException) -> None:
            self._on_operation_failure(exc)

        try:
            self._jobs.submit(work, on_success, on_failure)
        except Exception as exc:  # noqa: BLE001 - terminal UI failure path
            self._on_operation_failure(exc)
            return False
        return True

    def _set_busy(self, busy: bool, message: str | None = None) -> None:
        self._busy = bool(busy)
        if message is not None:
            self._show_status(message)
        self._update_controls()

    def _on_operation_success(
        self,
        result: Any,
        preview: GroupOperationPreview,
        kind: str,
    ) -> None:
        self._busy = False
        self.last_operation_result = (
            result if isinstance(result, GroupOperationPreview) else preview
        )
        self._invalidate_preview()
        try:
            self.refresh()
        except Exception:
            pass
        if isinstance(result, GroupOperationPreview):
            op = getattr(result.operation, "value", str(result.operation))
            text = (
                f"Committed {op} for group {result.display_name} "
                f"({result.group_id}) from set {result.source_set} to set "
                f"{result.destination_set}; plan {result.plan_hash[:12]}."
            )
        else:
            text = f"Committed group {kind} for {preview.display_name}."
        self.last_result_label.setText(text)
        self._show_status(text)
        self._update_controls()
        self.sets_changed.emit()
        self.operation_completed.emit(result)

    def _on_operation_failure(self, exc: BaseException) -> None:
        self._busy = False
        self._invalidate_preview()
        try:
            self.refresh()
        except Exception:
            pass
        self._show_error(str(exc))
        self._update_controls()
