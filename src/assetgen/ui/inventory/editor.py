"""Structured inventory editor bound to :class:`AssetDefinition` values.

The editor never parses or serializes the inventory text itself: form fields
are converted into domain primitives and every mutation goes through
:class:`InventoryService` with the expected inventory/config hashes captured
from the last committed load.  Unsaved prompt text and other form edits are
kept exactly where they are when a refresh or conflict occurs.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import PurePosixPath
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError, ConflictError, ValidationFailed
from assetgen.domain.models import (
    Alpha,
    AssetDefinition,
    Diagnostic,
    GroupDefinition,
    ImageFormat,
    OutputSpec,
    parse_aspect,
    parse_size,
    validate_asset_id,
    validate_destination,
)
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import MutationGate
from assetgen.ui.theme import ThemeManager

__all__ = [
    "ASSET_COLUMNS",
    "AssetEditor",
    "AssetFilterProxyModel",
    "AssetTableModel",
    "ConfirmFn",
    "GroupEditor",
    "RETIRE_LABEL",
    "asset_has_production_history",
    "split_csv",
]

ConfirmFn = Callable[[str], bool]
RETIRE_LABEL = "Retire from generation"
GENERATE_LABEL = "Generate"

ASSET_COLUMNS: tuple[str, ...] = (
    "Order",
    "Asset ID",
    "Title",
    "Kind",
    "Groups",
    "Generate",
)


def split_csv(text: str) -> tuple[str, ...]:
    """Split a comma-separated editor field into stripped non-empty items."""

    if not isinstance(text, str) or text.strip() == "":
        return ()
    return tuple(part.strip() for part in text.split(",") if part.strip())


def join_csv(values: Sequence[str]) -> str:
    return ", ".join(values)


def format_diagnostics(diagnostics: Sequence[Diagnostic]) -> str:
    rendered: list[str] = []
    for diagnostic in diagnostics:
        prefix_parts: list[str] = []
        if diagnostic.line is not None:
            prefix_parts.append(f"line {diagnostic.line}")
        if diagnostic.asset_id is not None:
            prefix_parts.append(f"asset {diagnostic.asset_id}")
        if diagnostic.field is not None:
            prefix_parts.append(f"field {diagnostic.field}")
        prefix = " ".join(prefix_parts)
        detail = f"[{diagnostic.code}] {diagnostic.message}"
        rendered.append(f"{prefix}: {detail}" if prefix else detail)
    return "; ".join(rendered)


def _sha256_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _default_question(parent: QWidget | None, message: str) -> bool:
    result = QMessageBox.question(
        parent,
        "AssetGen",
        message,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return result == QMessageBox.StandardButton.Yes


def _unique_destination(
    old_destination: PurePosixPath,
    old_id: str,
    new_id: str,
    existing: set[str],
) -> PurePosixPath:
    path = old_destination
    name = path.name
    if old_id and old_id in name:
        candidate_name = name.replace(old_id, new_id)
    else:
        candidate_name = f"{path.stem}-{new_id}{path.suffix}"
    candidate = PurePosixPath(path.parent, candidate_name)
    text = str(candidate)
    if text in existing:
        stem = candidate.stem
        counter = 2
        while True:
            text = str(PurePosixPath(candidate.parent, f"{stem}-{counter}{candidate.suffix}"))
            if text not in existing:
                break
            counter += 1
        candidate = PurePosixPath(text)
    return candidate


def asset_has_production_history(store: ProjectStore, asset_id: str) -> bool:
    """Return whether the asset has production history but no blocker reason.

    Uses the inventory service's production blocker rules so the UI label
    follows core semantics.  Incoming-only references are a deletion/rename
    restriction but not production history.
    """

    service = InventoryService(store)
    try:
        config = store.load_config()
        raw = store.paths.inventory.read_text(encoding="utf-8")
        result = parse_inventory(raw, groups=config.groups)
        assets = result.assets
        blocker = service._production_blocker(asset_id, config, assets)
    except Exception:
        return False
    if blocker is None:
        return False
    if blocker.startswith("incoming reference"):
        return False
    return True


class AssetTableModel(QAbstractTableModel):
    """Sortable model exposing each committed asset as one table row."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._assets: tuple[AssetDefinition, ...] = ()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._assets)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(ASSET_COLUMNS)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._assets)):
            return None
        asset = self._assets[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            column = index.column()
            if column == 0:
                return str(asset.order)
            if column == 1:
                return asset.id
            if column == 2:
                return asset.title
            if column == 3:
                return asset.kind
            if column == 4:
                return join_csv(asset.groups)
            if column == 5:
                return "yes" if asset.generate else "no"
        if role == Qt.ItemDataRole.TextAlignmentRole and index.column() == 0:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.UserRole:
            return asset.id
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
            and 0 <= section < len(ASSET_COLUMNS)
        ):
            return ASSET_COLUMNS[section]
        return None

    def load(self, assets: Sequence[AssetDefinition]) -> None:
        self.beginResetModel()
        self._assets = tuple(assets)
        self.endResetModel()

    set_assets = load

    def assets(self) -> tuple[AssetDefinition, ...]:
        return self._assets

    def asset_at(self, row: int) -> AssetDefinition | None:
        if 0 <= row < len(self._assets):
            return self._assets[row]
        return None

    def row_for_id(self, asset_id: str) -> int:
        for row, asset in enumerate(self._assets):
            if asset.id == asset_id:
                return row
        return -1

    def refresh_asset(self, asset: AssetDefinition) -> None:
        for row, existing in enumerate(self._assets):
            if existing.id == asset.id:
                self._assets = (
                    self._assets[:row] + (asset,) + self._assets[row + 1 :]
                )
                left = self.index(row, 0)
                right = self.index(row, self.columnCount() - 1)
                self.dataChanged.emit(
                    left, right, [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole]
                )
                return


class AssetFilterProxyModel(QSortFilterProxyModel):
    """Case-insensitive text filter and natural sort over the asset table."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.setFilterKeyColumn(-1)
        self.setDynamicSortFilter(True)
        self.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        column = left.column()
        if column == 0:
            try:
                return int(left.data() or 0) < int(right.data() or 0)
            except (TypeError, ValueError):
                pass
        left_text = str(left.data() or "")
        right_text = str(right.data() or "")
        return left_text.lower() < right_text.lower()


class GroupEditor(QWidget):
    """Create, edit, and delete project group definitions and aliases."""

    group_saved = Signal(str, str)
    group_deleted = Signal(str, str)
    error_occurred = Signal(str)
    status_message = Signal(str)

    def __init__(
        self,
        store: ProjectStore | None = None,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
        *,
        confirm: ConfirmFn | None = None,
        actor: str = "Operator",
        service: InventoryService | None = None,
    ) -> None:
        super().__init__(parent)
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self.mutation_gate = self._gate
        self._confirm_fn: ConfirmFn = confirm if confirm is not None else self._default_confirm
        self.actor = actor if isinstance(actor, str) and actor.strip() else "Operator"
        self._store: ProjectStore | None = None
        self._service: InventoryService | None = service
        self._groups: tuple[GroupDefinition, ...] = ()
        self._assets: tuple[AssetDefinition, ...] = ()
        self._inventory_hash = ""
        self._config_hash = ""
        self._selected_group_id: str | None = None
        self._loading = False
        self._dirty = False

        self._build_ui()
        self._connect_signals()
        self._update_action_enabled()
        if store is not None:
            self.attach_project(store)

    @property
    def confirm(self) -> ConfirmFn:
        return self._confirm_fn

    @confirm.setter
    def confirm(self, value: ConfirmFn | None) -> None:
        self._confirm_fn = value if value is not None else self._default_confirm

    def _default_confirm(self, message: str) -> bool:
        return _default_question(self, message)

    @property
    def groups(self) -> tuple[GroupDefinition, ...]:
        return self._groups

    @property
    def selected_group_id(self) -> str | None:
        return self._selected_group_id

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        self.setObjectName("groupEditor")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.group_list = QListWidget(self)
        self.group_list.setObjectName("groupListWidget")
        self.group_list.setAccessibleName("Project groups")
        self.group_list.setMaximumHeight(110)
        layout.addWidget(self.group_list)

        form = QGridLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(6)
        form.setVerticalSpacing(4)
        self.group_id_input = QLineEdit()
        self.group_id_input.setObjectName("groupIdInput")
        self.group_id_input.setAccessibleName("Group ID")
        self.group_display_name_input = QLineEdit()
        self.group_display_name_input.setObjectName("groupDisplayNameInput")
        self.group_display_name_input.setAccessibleName("Group display name")
        self.group_aliases_input = QLineEdit()
        self.group_aliases_input.setObjectName("groupAliasesInput")
        self.group_aliases_input.setAccessibleName("Group aliases")
        self.group_aliases_input.setPlaceholderText("Comma-separated aliases")
        self.group_description_input = QLineEdit()
        self.group_description_input.setObjectName("groupDescriptionInput")
        self.group_description_input.setAccessibleName("Group description")
        form.addWidget(QLabel("Group ID:"), 0, 0)
        form.addWidget(self.group_id_input, 0, 1)
        form.addWidget(QLabel("Display name:"), 0, 2)
        form.addWidget(self.group_display_name_input, 0, 3)
        form.addWidget(QLabel("Aliases:"), 1, 0)
        form.addWidget(self.group_aliases_input, 1, 1)
        form.addWidget(QLabel("Description:"), 1, 2)
        form.addWidget(self.group_description_input, 1, 3)
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        layout.addLayout(form)

        self.group_members_label = QLabel("Members: —")
        self.group_members_label.setObjectName("groupMembersLabel")
        self.group_members_label.setWordWrap(True)
        self.group_members_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.group_members_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.new_group_button = QPushButton("New group")
        self.new_group_button.setObjectName("newGroupButton")
        self.save_group_button = QPushButton("Save group")
        self.save_group_button.setObjectName("saveGroupButton")
        self.delete_group_button = QPushButton("Delete group")
        self.delete_group_button.setObjectName("deleteGroupButton")
        buttons.addWidget(self.new_group_button)
        buttons.addWidget(self.save_group_button)
        buttons.addWidget(self.delete_group_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.error_label = QLabel("")
        self.error_label.setObjectName("groupErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)
        self.status_label = QLabel("")
        self.status_label.setObjectName("groupStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {tokens['success']};")
        self.status_label.setVisible(False)
        layout.addWidget(self.status_label)

        for target in (
            self.group_id_input,
            self.group_display_name_input,
            self.group_aliases_input,
            self.group_description_input,
            self.new_group_button,
            self.save_group_button,
            self.delete_group_button,
        ):
            self._gate.register(target)

    def _connect_signals(self) -> None:
        self.group_list.currentRowChanged.connect(self._on_group_row_changed)
        self.new_group_button.clicked.connect(lambda _checked=False: self.new_group())
        self.save_group_button.clicked.connect(lambda _checked=False: self.save_group())
        self.delete_group_button.clicked.connect(
            lambda _checked=False: self.delete_group()
        )
        for widget in (
            self.group_id_input,
            self.group_display_name_input,
            self.group_aliases_input,
            self.group_description_input,
        ):
            widget.textChanged.connect(lambda _text: self._mark_dirty())

    def _mark_dirty(self) -> None:
        if not self._loading:
            self._dirty = True

    def _mutation_block_reason(self) -> str | None:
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

    def _groups_from_store(self) -> tuple[GroupDefinition, ...]:
        if self._store is None:
            return ()
        return tuple(self._store.load_config().groups)

    def attach_project(self, store: ProjectStore) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("GroupEditor requires a ProjectStore")
        self._store = store
        self._service = InventoryService(store)
        self.sync(
            groups=self._groups_from_store(),
            assets=self._read_assets(),
            inventory_hash=store.inventory_hash(),
            config_hash=store.config_hash(),
        )

    def _read_assets(self) -> tuple[AssetDefinition, ...]:
        if self._store is None:
            return ()
        try:
            config = self._store.load_config()
            raw = self._store.paths.inventory.read_text(encoding="utf-8")
            result = parse_inventory(raw, groups=config.groups)
            return result.assets
        except Exception:
            return ()

    def sync(
        self,
        *,
        groups: Sequence[GroupDefinition] | None = None,
        assets: Sequence[AssetDefinition] | None = None,
        inventory_hash: str | None = None,
        config_hash: str | None = None,
        preserve_selection: bool = True,
    ) -> None:
        if self._store is None:
            return
        if groups is None:
            groups = self._groups_from_store()
        if assets is None:
            assets = self._read_assets()
        self._groups = tuple(groups)
        self._assets = tuple(assets)
        if inventory_hash is not None:
            self._inventory_hash = inventory_hash
        if config_hash is not None:
            self._config_hash = config_hash
        if not self._inventory_hash:
            self._inventory_hash = self._store.inventory_hash()
        if not self._config_hash:
            self._config_hash = self._store.config_hash()

        selected = self._selected_group_id if preserve_selection else None
        self._loading = True
        try:
            self.group_list.clear()
            for group in self._groups:
                self.group_list.addItem(f"{group.display_name} ({group.id})")
                item = self.group_list.item(self.group_list.count() - 1)
                if item is not None:
                    item.setData(Qt.ItemDataRole.UserRole, group.id)
        finally:
            self._loading = False
        ids = [group.id for group in self._groups]
        if selected not in ids:
            selected = ids[0] if ids else None
        if selected is not None:
            self.select_group(selected)
        else:
            self._selected_group_id = None
            self._loading = True
            for widget in (
                self.group_id_input,
                self.group_display_name_input,
                self.group_aliases_input,
                self.group_description_input,
            ):
                widget.clear()
            self._loading = False
            self._dirty = False
            self.group_members_label.setText("Members: —")
        self._update_action_enabled()

    def _update_action_enabled(self) -> None:
        mutable = (
            self._store is not None
            and self._store.writable
            and self._service is not None
        )
        for target in (
            self.group_id_input,
            self.group_display_name_input,
            self.group_aliases_input,
            self.group_description_input,
            self.new_group_button,
            self.save_group_button,
        ):
            self._gate.set_writable_enabled(target, bool(mutable))
        has_group = self._selected_group_id is not None or bool(
            self.group_id_input.text().strip()
        )
        self._gate.set_writable_enabled(
            self.delete_group_button, bool(mutable and has_group)
        )

    def _group_by_id(self, group_id: str | None) -> GroupDefinition | None:
        if group_id is None:
            return None
        for group in self._groups:
            if group.id == group_id:
                return group
        return None

    def select_group(self, group_id: str) -> bool:
        group = self._group_by_id(group_id)
        if group is None:
            return False
        self._selected_group_id = group.id
        self._loading = True
        try:
            for row in range(self.group_list.count()):
                item = self.group_list.item(row)
                if item is not None and item.data(Qt.ItemDataRole.UserRole) == group.id:
                    self.group_list.setCurrentRow(row)
                    break
            self.group_id_input.setText(group.id)
            self.group_display_name_input.setText(group.display_name)
            self.group_aliases_input.setText(", ".join(group.aliases))
            self.group_description_input.setText(group.description)
        finally:
            self._loading = False
        self._dirty = False
        self._update_members()
        self._update_action_enabled()
        return True

    def _update_members(self) -> None:
        group_id = self._selected_group_id
        if group_id is None:
            self.group_members_label.setText("Members: —")
            return
        members = [asset.id for asset in self._assets if group_id in asset.groups]
        self.group_members_label.setText(
            "Members: " + (", ".join(members) if members else "—")
        )

    def new_group(self) -> None:
        self._selected_group_id = None
        self._loading = True
        try:
            self.group_list.clearSelection()
            self.group_list.setCurrentRow(-1)
            self.group_id_input.clear()
            self.group_display_name_input.clear()
            self.group_aliases_input.clear()
            self.group_description_input.clear()
        finally:
            self._loading = False
        self._dirty = True
        self.group_members_label.setText("Members: —")
        self.error_label.clear()
        self.error_label.setVisible(False)
        self._update_action_enabled()

    def _on_group_row_changed(self, row: int) -> None:
        if self._loading:
            return
        item = self.group_list.item(row)
        if item is None:
            return
        group_id = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(group_id, str):
            self.select_group(group_id)

    def _build_group(self) -> GroupDefinition:
        return GroupDefinition(
            id=self.group_id_input.text().strip(),
            display_name=self.group_display_name_input.text(),
            aliases=split_csv(self.group_aliases_input.text()),
            description=self.group_description_input.text(),
        )

    def save_group(self, group: GroupDefinition | None = None) -> bool:
        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        assert self._store is not None and self._service is not None
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.status_label.clear()
        self.status_label.setVisible(False)
        if group is None:
            try:
                group = self._build_group()
            except AssetGenError as exc:
                self._set_error(str(exc))
                return False
        if not isinstance(group, GroupDefinition):
            self._set_error("group must be a GroupDefinition")
            return False
        try:
            new_config_hash = self._service.upsert_group(
                group,
                expected_config_hash=self._config_hash,
                actor=self.actor,
            )
        except AssetGenError as exc:
            self._set_error(str(exc))
            self._update_action_enabled()
            return False
        self._config_hash = new_config_hash
        self._groups = self._groups_from_store()
        self._assets = self._read_assets()
        self._selected_group_id = group.id
        self.sync(groups=self._groups, assets=self._assets)
        self._dirty = False
        self._set_status(f"Saved group {group.id!r}.")
        self.group_saved.emit(group.id, new_config_hash)
        return True

    def delete_group(
        self,
        group_id: str | None = None,
        *,
        confirmed: bool | None = None,
    ) -> bool:
        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        assert self._store is not None and self._service is not None
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.status_label.clear()
        self.status_label.setVisible(False)
        target = group_id if group_id is not None else self._selected_group_id
        if target is None:
            typed = self.group_id_input.text().strip()
            target = typed if typed else None
        if target is None:
            self._set_error("Select a group to delete.")
            return False
        group = self._group_by_id(target)
        if group is None:
            self._set_error(f"unknown group {target!r}")
            return False
        members = [asset.id for asset in self._assets if target in asset.groups]
        message = (
            f"Delete group {target!r}?\n\n"
            "This removes the group definition and removes its membership from "
            f"{len(members)} asset(s) ({', '.join(members) if members else 'none'}). "
            "Member assets are not deleted."
        )
        if confirmed is None:
            confirmed = bool(self._confirm_fn(message))
        if not confirmed:
            self._set_status("Deletion cancelled.")
            return False
        try:
            new_inventory_hash = self._service.delete_group(
                target,
                expected_config_hash=self._config_hash,
                expected_inventory_hash=self._inventory_hash,
                actor=self.actor,
            )
        except AssetGenError as exc:
            self._set_error(str(exc))
            self._update_action_enabled()
            return False
        self._inventory_hash = new_inventory_hash
        self._config_hash = self._store.config_hash()
        self._groups = self._groups_from_store()
        self._assets = self._read_assets()
        self.sync(groups=self._groups, assets=self._assets)
        self._set_status(f"Deleted group {target!r}.")
        self.group_deleted.emit(target, new_inventory_hash)
        return True


class AssetEditor(QWidget):
    """Structured form for creating, editing, duplicating, and retiring assets."""

    inventory_committed = Signal(str)
    config_committed = Signal(str)
    conflict_detected = Signal(str)
    selection_changed = Signal(str)
    error_occurred = Signal(str)
    status_message = Signal(str)

    def __init__(
        self,
        store: ProjectStore | None = None,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
        *,
        confirm: ConfirmFn | None = None,
        actor: str = "Operator",
        service: InventoryService | None = None,
    ) -> None:
        super().__init__(parent)
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self.mutation_gate = self._gate
        self._confirm_fn: ConfirmFn = confirm if confirm is not None else self._default_confirm
        self.actor = actor if isinstance(actor, str) and actor.strip() else "Operator"
        self._store: ProjectStore | None = None
        self._service: InventoryService | None = service
        self._assets: tuple[AssetDefinition, ...] = ()
        self._groups: tuple[GroupDefinition, ...] = ()
        self._inventory_hash = ""
        self._config_hash = ""
        self._loaded_asset: AssetDefinition | None = None
        self._mode = "idle"
        self._dirty = False
        self._loading = False
        self._has_production_history = False
        self.conflict_expected_hash: str | None = None
        self.conflict_observed_hash: str | None = None
        self.last_conflict_message: str | None = None

        self._build_ui()
        self._connect_signals()
        self._update_action_enabled()
        if store is not None:
            self.attach_project(store)

    # ------------------------------------------------------------------
    # Confirm and UI construction
    # ------------------------------------------------------------------

    @property
    def confirm(self) -> ConfirmFn:
        return self._confirm_fn

    @confirm.setter
    def confirm(self, value: ConfirmFn | None) -> None:
        self._confirm_fn = value if value is not None else self._default_confirm
        if hasattr(self, "group_editor"):
            self.group_editor.confirm = self._confirm_fn

    def _default_confirm(self, message: str) -> bool:
        return _default_question(self, message)

    def _group_confirm(self, message: str) -> bool:
        return bool(self._confirm_fn(message))

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        self.setObjectName("assetEditor")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setObjectName("assetEditorScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        outer.addWidget(scroll)
        content = QWidget()
        content.setObjectName("assetEditorContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(8)
        scroll.setWidget(content)
        self._content = content

        definition = QGroupBox("Asset definition")
        definition.setObjectName("assetDefinitionGroup")
        form = QGridLayout(definition)
        form.setHorizontalSpacing(6)
        form.setVerticalSpacing(4)

        def field_input(object_name: str) -> QLineEdit:
            widget = QLineEdit()
            widget.setObjectName(object_name)
            return widget

        self.asset_id_input = field_input("assetIdInput")
        self.asset_id_input.setAccessibleName("Asset ID")
        self.title_input = field_input("assetTitleInput")
        self.title_input.setAccessibleName("Title")
        self.kind_input = field_input("assetKindInput")
        self.kind_input.setAccessibleName("Kind")
        self.order_input = QSpinBox()
        self.order_input.setObjectName("assetOrderInput")
        self.order_input.setRange(1, 2_147_483_647)
        self.order_input.setAccessibleName("Order")
        self.generate_checkbox = QCheckBox(GENERATE_LABEL)
        self.generate_checkbox.setObjectName("assetGenerateCheckbox")
        self.generate_checkbox.setAccessibleName("Generate")
        self.groups_input = field_input("assetGroupsInput")
        self.groups_input.setAccessibleName("Groups")
        self.groups_input.setPlaceholderText("Comma-separated group IDs")
        self.references_input = field_input("assetReferencesInput")
        self.references_input.setAccessibleName("References")
        self.references_input.setPlaceholderText("Comma-separated asset IDs")
        self.size_input = field_input("assetSizeInput")
        self.size_input.setAccessibleName("Size")
        self.size_input.setPlaceholderText("widthxheight")
        self.source_size_input = field_input("assetSourceSizeInput")
        self.source_size_input.setAccessibleName("Source size")
        self.source_size_input.setPlaceholderText("widthxheight (optional)")
        self.aspect_input = field_input("assetAspectInput")
        self.aspect_input.setAccessibleName("Aspect")
        self.aspect_input.setPlaceholderText("width:height")
        self.alpha_combo = QComboBox()
        self.alpha_combo.setObjectName("assetAlphaCombo")
        self.alpha_combo.setAccessibleName("Alpha")
        for alpha in Alpha:
            self.alpha_combo.addItem(alpha.value, alpha.value)
        self.format_combo = QComboBox()
        self.format_combo.setObjectName("assetFormatCombo")
        self.format_combo.setAccessibleName("Format")
        for image_format in ImageFormat:
            self.format_combo.addItem(image_format.value, image_format.value)
        self.destination_input = field_input("assetDestinationInput")
        self.destination_input.setAccessibleName("Destination")
        self.mood_input = field_input("assetMoodInput")
        self.mood_input.setAccessibleName("Mood")
        self.acceptance_input = QPlainTextEdit()
        self.acceptance_input.setObjectName("assetAcceptanceInput")
        self.acceptance_input.setAccessibleName("Acceptance")
        self.acceptance_input.setMaximumHeight(84)
        self.prompt_input = QPlainTextEdit()
        self.prompt_input.setObjectName("assetPromptInput")
        self.prompt_input.setAccessibleName("Prompt")
        self.prompt_input.setMinimumHeight(120)
        self.prompt_editor = self.prompt_input

        rows = [
            (QLabel("Asset ID:"), self.asset_id_input, QLabel("Title:"), self.title_input),
            (QLabel("Kind:"), self.kind_input, QLabel("Order:"), self.order_input),
            (QLabel("Groups:"), self.groups_input, QLabel("References:"), self.references_input),
            (QLabel("Size:"), self.size_input, QLabel("Source size:"), self.source_size_input),
            (QLabel("Aspect:"), self.aspect_input, QLabel("Alpha:"), self.alpha_combo),
            (QLabel("Format:"), self.format_combo, QLabel("Destination:"), self.destination_input),
            (QLabel("Mood:"), self.mood_input, QLabel("Generate:"), self.generate_checkbox),
        ]
        for row_index, (label_a, widget_a, label_b, widget_b) in enumerate(rows):
            form.addWidget(label_a, row_index, 0)
            form.addWidget(widget_a, row_index, 1)
            form.addWidget(label_b, row_index, 2)
            form.addWidget(widget_b, row_index, 3)
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        prompt_row = len(rows)
        form.addWidget(QLabel("Acceptance:"), prompt_row, 0, 1, 1, Qt.AlignmentFlag.AlignTop)
        form.addWidget(self.acceptance_input, prompt_row, 1, 1, 3)
        form.addWidget(QLabel("Prompt:"), prompt_row + 1, 0, 1, 1, Qt.AlignmentFlag.AlignTop)
        form.addWidget(self.prompt_input, prompt_row + 1, 1, 1, 3)
        layout.addWidget(definition)

        extensions_group = QGroupBox("Extension fields (X-)")
        extensions_group.setObjectName("assetExtensionsGroup")
        extensions_layout = QVBoxLayout(extensions_group)
        self.extensions_table = QTableWidget(0, 2, extensions_group)
        self.extensions_table.setObjectName("assetExtensionsTable")
        self.extensions_table.setHorizontalHeaderLabels(["Field", "Value"])
        self.extensions_table.horizontalHeader().setStretchLastSection(True)
        self.extensions_table.setMaximumHeight(100)
        extensions_layout.addWidget(self.extensions_table)
        extension_buttons = QHBoxLayout()
        self.add_extension_button = QPushButton("Add extension")
        self.add_extension_button.setObjectName("addExtensionButton")
        self.remove_extension_button = QPushButton("Remove extension row")
        self.remove_extension_button.setObjectName("removeExtensionButton")
        extension_buttons.addWidget(self.add_extension_button)
        extension_buttons.addWidget(self.remove_extension_button)
        extension_buttons.addStretch(1)
        extensions_layout.addLayout(extension_buttons)
        layout.addWidget(extensions_group)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.new_button = QPushButton("New asset")
        self.new_button.setObjectName("newAssetButton")
        self.duplicate_id_input = QLineEdit()
        self.duplicate_id_input.setObjectName("duplicateAssetIdInput")
        self.duplicate_id_input.setPlaceholderText("New ID for duplicate")
        self.duplicate_button = QPushButton("Duplicate asset")
        self.duplicate_button.setObjectName("duplicateAssetButton")
        self.save_button = QPushButton("Save asset")
        self.save_button.setObjectName("saveAssetButton")
        self.save_button.setProperty("primary", True)
        self.delete_button = QPushButton("Delete asset")
        self.delete_button.setObjectName("deleteAssetButton")
        self.retire_from_generation_button = QPushButton(RETIRE_LABEL)
        self.retire_from_generation_button.setObjectName("retireFromGenerationButton")
        actions.addWidget(self.new_button)
        actions.addWidget(self.duplicate_id_input)
        actions.addWidget(self.duplicate_button)
        actions.addWidget(self.save_button)
        actions.addWidget(self.retire_from_generation_button)
        actions.addWidget(self.delete_button)
        actions.addStretch(1)
        layout.addLayout(actions)

        self.error_label = QLabel("")
        self.error_label.setObjectName("assetEditorErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)
        self.status_label = QLabel("")
        self.status_label.setObjectName("assetEditorStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {tokens['success']};")
        self.status_label.setVisible(False)
        layout.addWidget(self.status_label)

        groups_group = QGroupBox("Group definitions")
        groups_group.setObjectName("assetGroupsGroup")
        groups_layout = QVBoxLayout(groups_group)
        self.group_editor = GroupEditor(
            store=None,
            mutation_gate=self._gate,
            parent=groups_group,
            confirm=self._group_confirm,
            actor=self.actor,
        )
        groups_layout.addWidget(self.group_editor)
        layout.addWidget(groups_group)
        layout.addStretch(1)

        self._form_widgets: tuple[QWidget, ...] = (
            self.asset_id_input,
            self.title_input,
            self.kind_input,
            self.order_input,
            self.generate_checkbox,
            self.groups_input,
            self.references_input,
            self.size_input,
            self.source_size_input,
            self.aspect_input,
            self.alpha_combo,
            self.format_combo,
            self.destination_input,
            self.mood_input,
            self.acceptance_input,
            self.prompt_input,
            self.extensions_table,
            self.add_extension_button,
            self.remove_extension_button,
        )
        for target in (
            *self._form_widgets,
            self.new_button,
            self.duplicate_id_input,
            self.duplicate_button,
            self.save_button,
            self.delete_button,
            self.retire_from_generation_button,
        ):
            self._gate.register(target)

    def _connect_signals(self) -> None:
        for widget in (
            self.asset_id_input,
            self.title_input,
            self.kind_input,
            self.groups_input,
            self.references_input,
            self.size_input,
            self.source_size_input,
            self.aspect_input,
            self.destination_input,
            self.mood_input,
        ):
            widget.textChanged.connect(lambda _text: self._mark_dirty())
        self.acceptance_input.textChanged.connect(self._mark_dirty)
        self.prompt_input.textChanged.connect(self._mark_dirty)
        self.order_input.valueChanged.connect(lambda _value: self._mark_dirty())
        self.alpha_combo.currentIndexChanged.connect(lambda _index: self._mark_dirty())
        self.format_combo.currentIndexChanged.connect(lambda _index: self._mark_dirty())
        self.generate_checkbox.stateChanged.connect(
            lambda _state: self._mark_dirty()
        )
        self.extensions_table.itemChanged.connect(lambda _item: self._mark_dirty())
        self.new_button.clicked.connect(lambda _checked=False: self.start_new_asset())
        self.duplicate_button.clicked.connect(
            lambda _checked=False: self.duplicate_asset()
        )
        self.save_button.clicked.connect(lambda _checked=False: self.save_asset())
        self.delete_button.clicked.connect(
            lambda _checked=False: self.delete_asset()
        )
        self.retire_from_generation_button.clicked.connect(
            lambda _checked=False: self.retire_from_generation()
        )
        self.add_extension_button.clicked.connect(
            lambda _checked=False: self.add_extension_row()
        )
        self.remove_extension_button.clicked.connect(
            lambda _checked=False: self._remove_extension_row()
        )
        self.group_editor.group_saved.connect(self._on_group_saved)
        self.group_editor.group_deleted.connect(self._on_group_deleted)

    # ------------------------------------------------------------------
    # State helpers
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
    def loaded_asset(self) -> AssetDefinition | None:
        return self._loaded_asset

    @property
    def mode(self) -> str:
        return self._mode

    def _mark_dirty(self, *_args: Any) -> None:
        if not self._loading:
            self._dirty = True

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

    def has_pending_edits(self) -> bool:
        return bool(self._dirty or self._mode == "create")

    @property
    def has_conflict(self) -> bool:
        return self.conflict_expected_hash is not None

    def pending_prompt_text(self) -> str | None:
        if not self.has_pending_edits():
            return None
        return self.prompt_input.toPlainText()

    def _read_committed_state(self) -> tuple[tuple[AssetDefinition, ...], tuple[GroupDefinition, ...], str, str]:
        assert self._store is not None
        config = self._store.load_config()
        raw = self._store.paths.inventory.read_text(encoding="utf-8")
        result = parse_inventory(raw, groups=config.groups)
        return (
            result.assets,
            tuple(config.groups),
            self._store.inventory_hash(),
            self._store.config_hash(),
        )

    def _read_committed_assets(self) -> tuple[AssetDefinition, ...]:
        return self._read_committed_state()[0]

    def _find_asset(self, asset_id: str | None) -> AssetDefinition | None:
        if asset_id is None:
            return None
        for asset in self._assets:
            if asset.id == asset_id:
                return asset
        return None

    def _mutation_block_reason(self) -> str | None:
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

    def _update_action_enabled(self) -> None:
        mutable = (
            self._store is not None
            and self._store.writable
            and self._service is not None
        )
        has_selection = self._loaded_asset is not None or self._mode == "create"
        for target in self._form_widgets:
            self._gate.set_writable_enabled(target, bool(mutable and has_selection))
        self._gate.set_writable_enabled(
            self.new_button, bool(mutable)
        )
        self._gate.set_writable_enabled(
            self.duplicate_id_input, bool(mutable and self._loaded_asset is not None)
        )
        self._gate.set_writable_enabled(
            self.duplicate_button, bool(mutable and self._loaded_asset is not None)
        )
        self._gate.set_writable_enabled(
            self.save_button, bool(mutable and has_selection)
        )
        self._gate.set_writable_enabled(
            self.delete_button,
            bool(mutable and self._loaded_asset is not None and self._mode != "create"),
        )
        retire_available = bool(
            mutable
            and self._loaded_asset is not None
            and self._has_production_history
            and self._loaded_asset.generate
        )
        self._gate.set_writable_enabled(
            self.retire_from_generation_button, retire_available
        )

    def _update_generate_controls(self, asset: AssetDefinition | None) -> None:
        if asset is None:
            self._has_production_history = False
            self.generate_checkbox.setText(GENERATE_LABEL)
            self._update_action_enabled()
            return
        history = (
            asset_has_production_history(self._store, asset.id)
            if self._store is not None
            else False
        )
        self._has_production_history = history
        self.generate_checkbox.setText(RETIRE_LABEL if history else GENERATE_LABEL)
        self._update_action_enabled()

    # ------------------------------------------------------------------
    # Form population and binding
    # ------------------------------------------------------------------

    def set_extensions(self, mapping: Mapping[str, str]) -> None:
        self._loading = True
        try:
            self.extensions_table.blockSignals(True)
            self.extensions_table.setRowCount(0)
            for key in sorted(mapping):
                row = self.extensions_table.rowCount()
                self.extensions_table.insertRow(row)
                self.extensions_table.setItem(row, 0, QTableWidgetItem(key))
                self.extensions_table.setItem(row, 1, QTableWidgetItem(mapping[key]))
            self.extensions_table.blockSignals(False)
        finally:
            self._loading = False

    def extensions(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for row in range(self.extensions_table.rowCount()):
            key_item = self.extensions_table.item(row, 0)
            value_item = self.extensions_table.item(row, 1)
            key = key_item.text().strip() if key_item is not None else ""
            value = value_item.text() if value_item is not None else ""
            if key == "" and value == "":
                continue
            result[key] = value
        return result

    def add_extension_row(self, key: str = "", value: str = "") -> int:
        row = self.extensions_table.rowCount()
        self.extensions_table.insertRow(row)
        self.extensions_table.setItem(row, 0, QTableWidgetItem(key))
        self.extensions_table.setItem(row, 1, QTableWidgetItem(value))
        self._mark_dirty()
        return row

    def _remove_extension_row(self) -> None:
        row = self.extensions_table.currentRow()
        if row < 0 and self.extensions_table.rowCount() > 0:
            row = self.extensions_table.rowCount() - 1
        if row >= 0:
            self.extensions_table.removeRow(row)
            self._mark_dirty()

    def _set_form_asset(self, asset: AssetDefinition) -> None:
        self._loading = True
        try:
            self.asset_id_input.setText(asset.id)
            self.title_input.setText(asset.title)
            self.kind_input.setText(asset.kind)
            self.order_input.setValue(asset.order)
            self.generate_checkbox.setChecked(asset.generate)
            self.groups_input.setText(join_csv(asset.groups))
            self.references_input.setText(join_csv(asset.references))
            self.size_input.setText(f"{asset.output.size[0]}x{asset.output.size[1]}")
            if asset.output.source_size is not None:
                self.source_size_input.setText(
                    f"{asset.output.source_size[0]}x{asset.output.source_size[1]}"
                )
            else:
                self.source_size_input.setText("")
            self.aspect_input.setText(
                f"{asset.output.aspect[0]}:{asset.output.aspect[1]}"
            )
            self.alpha_combo.setCurrentText(asset.output.alpha.value)
            self.format_combo.setCurrentText(asset.output.format.value)
            self.destination_input.setText(str(asset.output.destination))
            self.mood_input.setText(asset.mood if asset.mood is not None else "")
            self.acceptance_input.setPlainText(
                asset.acceptance if asset.acceptance is not None else ""
            )
            self.prompt_input.setPlainText(asset.prompt)
        finally:
            self._loading = False
        self.set_extensions(dict(asset.extensions))
        self._dirty = False

    def _clear_form(self) -> None:
        self._loading = True
        try:
            self.asset_id_input.clear()
            self.title_input.clear()
            self.kind_input.clear()
            self.order_input.setValue(1)
            self.generate_checkbox.setChecked(True)
            self.groups_input.clear()
            self.references_input.clear()
            self.size_input.clear()
            self.source_size_input.clear()
            self.aspect_input.clear()
            self.alpha_combo.setCurrentText(Alpha.OPAQUE.value)
            self.format_combo.setCurrentText(ImageFormat.PNG.value)
            self.destination_input.clear()
            self.mood_input.clear()
            self.acceptance_input.clear()
            self.prompt_input.clear()
        finally:
            self._loading = False
        self.set_extensions({})
        self._dirty = False

    def _load_asset(self, asset: AssetDefinition, *, keep_pending: bool = False) -> None:
        if keep_pending and self._dirty and self._loaded_asset is not None:
            self._loaded_asset = asset
            self._update_generate_controls(asset)
            return
        self._loaded_asset = asset
        self._mode = "edit"
        self._set_form_asset(asset)
        self.duplicate_id_input.setText(f"{asset.id}-copy")
        self.save_button.setText("Save asset")
        self._update_generate_controls(asset)
        self._clear_messages()

    def _build_asset_from_fields(self) -> AssetDefinition:
        asset_id = validate_asset_id(self.asset_id_input.text().strip())
        size = parse_size(self.size_input.text().strip())
        source_text = self.source_size_input.text().strip()
        source_size = parse_size(source_text) if source_text else None
        aspect = parse_aspect(self.aspect_input.text().strip())
        alpha = Alpha(self.alpha_combo.currentText())
        image_format = ImageFormat(self.format_combo.currentText())
        destination = validate_destination(self.destination_input.text().strip())
        output = OutputSpec(
            size=size,
            aspect=aspect,
            alpha=alpha,
            format=image_format,
            destination=destination,
            source_size=source_size,
        )
        prompt = self.prompt_input.toPlainText()
        if prompt.strip() == "":
            raise ValidationFailed("Prompt must not be empty.")
        acceptance_text = self.acceptance_input.toPlainText()
        mood_text = self.mood_input.text()
        return AssetDefinition(
            id=asset_id,
            title=self.title_input.text(),
            kind=self.kind_input.text(),
            order=int(self.order_input.value()),
            generate=bool(self.generate_checkbox.isChecked()),
            output=output,
            prompt=prompt,
            references=split_csv(self.references_input.text()),
            groups=split_csv(self.groups_input.text()),
            mood=mood_text if mood_text != "" else None,
            acceptance=acceptance_text if acceptance_text != "" else None,
            extensions=self.extensions(),
        )

    # ------------------------------------------------------------------
    # Project loading and refresh
    # ------------------------------------------------------------------

    def attach_project(self, store: ProjectStore) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("AssetEditor requires a ProjectStore")
        self._store = store
        self._service = InventoryService(store)
        self.group_editor.attach_project(store)
        assets, groups, inventory_hash, config_hash = self._read_committed_state()
        self._assets = assets
        self._groups = groups
        self._inventory_hash = inventory_hash
        self._config_hash = config_hash
        self._loaded_asset = None
        self._mode = "idle"
        self._dirty = False
        self.conflict_expected_hash = None
        self.conflict_observed_hash = None
        self.last_conflict_message = None
        self.group_editor.sync(
            groups=groups,
            assets=assets,
            inventory_hash=inventory_hash,
            config_hash=config_hash,
        )
        if assets:
            self._load_asset(assets[0])
            self.selection_changed.emit(assets[0].id)
        else:
            self._clear_form()
            self._loaded_asset = None
            self._mode = "idle"
            self._update_generate_controls(None)
            self.selection_changed.emit("")
        self._clear_messages()

    set_project = attach_project

    def clear_state(self) -> None:
        self._store = None
        self._service = None
        self._assets = ()
        self._groups = ()
        self._inventory_hash = ""
        self._config_hash = ""
        self._loaded_asset = None
        self._mode = "idle"
        self._clear_form()
        self._update_generate_controls(None)
        self._clear_messages()
        self.conflict_expected_hash = None
        self.conflict_observed_hash = None
        self.last_conflict_message = None
        self._update_action_enabled()

    def sync_base_hashes(
        self, *, inventory_hash: str | None = None, config_hash: str | None = None
    ) -> None:
        if inventory_hash is not None:
            self._inventory_hash = inventory_hash
        if config_hash is not None:
            self._config_hash = config_hash
        self.group_editor.sync(
            groups=self._groups,
            assets=self._assets,
            inventory_hash=self._inventory_hash,
            config_hash=self._config_hash,
        )

    def apply_committed(
        self,
        assets: Sequence[AssetDefinition],
        groups: Sequence[GroupDefinition],
        *,
        inventory_hash: str,
        config_hash: str,
        select_id: str | None = None,
        preserve_pending: bool = False,
    ) -> None:
        self._assets = tuple(assets)
        self._groups = tuple(groups)
        self._inventory_hash = inventory_hash
        self._config_hash = config_hash
        self.group_editor.sync(
            groups=self._groups,
            assets=self._assets,
            inventory_hash=inventory_hash,
            config_hash=config_hash,
        )
        if preserve_pending and self.has_pending_edits():
            if self._mode == "edit":
                current = self._find_asset(
                    self._loaded_asset.id if self._loaded_asset is not None else None
                )
                if current is not None:
                    self._loaded_asset = current
                    self._update_generate_controls(current)
            return
        target_id = select_id
        if target_id is None and self._loaded_asset is not None:
            target_id = self._loaded_asset.id
        asset = self._find_asset(target_id)
        if asset is None and self._assets:
            asset = self._assets[0]
        if asset is not None:
            self._load_asset(asset)
        else:
            self._clear_form()
            self._loaded_asset = None
            self._mode = "idle"
            self._update_generate_controls(None)
        self.conflict_expected_hash = None
        self.conflict_observed_hash = None
        self.last_conflict_message = None

    def refresh(self, *, preserve_pending: bool = True) -> bool:
        """Refresh from committed state without wiping pending prompt edits.

        Returns ``False`` when an external change is waiting on a conflict
        choice, otherwise ``True``.
        """

        if self._store is None:
            return True
        try:
            disk_inventory_hash = self._store.inventory_hash()
            disk_config_hash = self._store.config_hash()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return True
        changed = (
            disk_inventory_hash != self._inventory_hash
            or disk_config_hash != self._config_hash
        )
        if changed and preserve_pending and self.has_pending_edits():
            self.conflict_expected_hash = self._inventory_hash
            self.conflict_observed_hash = disk_inventory_hash
            self.last_conflict_message = (
                "Inventory changed on disk while you have pending edits."
            )
            self._set_error(self.last_conflict_message)
            self.conflict_detected.emit("editor")
            return False
        assets, groups, inventory_hash, config_hash = self._read_committed_state()
        selected_id = (
            self._loaded_asset.id if self._loaded_asset is not None else None
        )
        self.apply_committed(
            assets,
            groups,
            inventory_hash=inventory_hash,
            config_hash=config_hash,
            select_id=selected_id if not changed else selected_id,
            preserve_pending=bool(preserve_pending and not changed),
        )
        return True

    def select_asset(self, asset_id: str) -> bool:
        asset = self._find_asset(asset_id)
        if asset is None:
            return False
        if (
            self._loaded_asset is not None
            and self._loaded_asset.id == asset_id
            and self.has_pending_edits()
        ):
            # Re-selecting the same asset keeps pending prompt text intact.
            return True
        self._load_asset(asset)
        self.selection_changed.emit(asset.id)
        return True

    def select_first_asset(self) -> None:
        if self._assets:
            self.select_asset(self._assets[0].id)
        else:
            self._clear_form()
            self._loaded_asset = None
            self._mode = "idle"
            self._update_generate_controls(None)

    # ------------------------------------------------------------------
    # Mutations
    # ------------------------------------------------------------------

    def _handle_exception(
        self, exc: AssetGenError, *, expected_hash: str
    ) -> bool:
        if isinstance(exc, ConflictError) and self._store is not None:
            try:
                observed = self._store.inventory_hash()
            except AssetGenError:
                observed = None
            if observed is not None and observed != expected_hash:
                self.conflict_expected_hash = expected_hash
                self.conflict_observed_hash = observed
                self.last_conflict_message = (
                    "Inventory changed on disk while you have pending edits."
                )
                self._set_error(self.last_conflict_message)
                self.conflict_detected.emit("editor")
                return False
        self._set_error(str(exc))
        return False

    def _after_inventory_commit(
        self,
        new_hash: str,
        *,
        select_id: str | None,
        status: str,
        emit_config: bool = False,
    ) -> bool:
        assert self._store is not None
        assets, groups, _, config_hash = self._read_committed_state()
        self.apply_committed(
            assets,
            groups,
            inventory_hash=new_hash,
            config_hash=config_hash,
            select_id=select_id,
            preserve_pending=False,
        )
        self._set_status(status)
        self.inventory_committed.emit(new_hash)
        if emit_config:
            self.config_committed.emit(config_hash)
        return True

    def start_new_asset(self) -> None:
        if self._store is None:
            self._set_error("No project is open.")
            return
        self._mode = "create"
        self._loaded_asset = None
        self._clear_form()
        self._loading = True
        try:
            max_order = max((asset.order for asset in self._assets), default=0)
            self.order_input.setValue(max_order + 10)
            self.generate_checkbox.setChecked(True)
            self.alpha_combo.setCurrentText(Alpha.OPAQUE.value)
            self.format_combo.setCurrentText(ImageFormat.PNG.value)
            self.kind_input.setText("sprite")
        finally:
            self._loading = False
        self._dirty = True
        self.save_button.setText("Create asset")
        self.generate_checkbox.setText(GENERATE_LABEL)
        self._has_production_history = False
        self._clear_messages()
        self._update_action_enabled()
        self.selection_changed.emit("")

    def _commit_new_asset(
        self,
        asset: AssetDefinition,
        *,
        expected_hash: str,
        action: str,
    ) -> str:
        assert self._store is not None and self._service is not None
        before_assets = self._read_committed_assets()
        if any(existing.id == asset.id for existing in before_assets):
            raise ConflictError(f"asset ID {asset.id!r} already exists")
        # Task 4 exposes per-asset mutations; creation reuses its transactional
        # commit primitive so validation, history, events, and atomic writes are
        # identical to every other inventory save.
        return self._service._commit_inventory(
            before_assets,
            before_assets + (asset,),
            expected_hash,
            action=action,
            payload={"asset_id": asset.id},
            actor=self.actor,
        )

    def create_asset(self, asset: AssetDefinition | None = None) -> bool:
        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        self._clear_messages()
        expected = self._inventory_hash
        try:
            if asset is None:
                asset = self._build_asset_from_fields()
            if not isinstance(asset, AssetDefinition):
                raise ValidationFailed("asset must be an AssetDefinition")
            new_hash = self._commit_new_asset(
                asset, expected_hash=expected, action="create_asset"
            )
        except AssetGenError as exc:
            return self._handle_exception(exc, expected_hash=expected)
        return self._after_inventory_commit(
            new_hash,
            select_id=asset.id,
            status=f"Created asset {asset.id!r}.",
        )

    def duplicate_asset(
        self,
        new_id: str | None = None,
        *,
        source_id: str | None = None,
    ) -> bool:
        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        self._clear_messages()
        source = self._find_asset(source_id or (
            self._loaded_asset.id if self._loaded_asset is not None else None
        ))
        if source is None:
            self._set_error("Select an asset to duplicate.")
            return False
        tentative = new_id
        if tentative is None:
            tentative = self.duplicate_id_input.text().strip()
        if tentative is None or tentative == "":
            tentative = f"{source.id}-copy"
        expected = self._inventory_hash
        try:
            validated_id = validate_asset_id(tentative)
            existing_destinations = {str(asset.output.destination) for asset in self._assets}
            destination = _unique_destination(
                source.output.destination,
                source.id,
                validated_id,
                existing_destinations,
            )
            output = replace(source.output, destination=destination)
            next_order = max((asset.order for asset in self._assets), default=0) + 10
            copy = replace(
                source,
                id=validated_id,
                order=next_order,
                output=output,
            )
            new_hash = self._commit_new_asset(
                copy, expected_hash=expected, action="duplicate_asset"
            )
        except AssetGenError as exc:
            return self._handle_exception(exc, expected_hash=expected)
        return self._after_inventory_commit(
            new_hash,
            select_id=copy.id,
            status=f"Duplicated asset as {copy.id!r}.",
        )

    def save_asset(self) -> bool:
        if self._mode == "create":
            return self.create_asset()
        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        if self._loaded_asset is None:
            self._set_error("Select an asset to edit.")
            return False
        self._clear_messages()
        old = self._loaded_asset
        expected = self._inventory_hash
        try:
            new = self._build_asset_from_fields()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return False
        if new == old:
            self._set_status("No changes to save.")
            return False

        retiring = old.generate and not new.generate
        if retiring:
            message = (
                f"Retire asset {old.id!r} from generation?\n\n"
                "This sets Generate: no and disables new generation and "
                "next-asset suggestion while preserving the definition, working "
                "prompts, history, approvals, references, exports, and sync "
                "membership."
            )
            if not bool(self._confirm_fn(message)):
                self._loading = True
                try:
                    self.generate_checkbox.setChecked(old.generate)
                finally:
                    self._loading = False
                self._set_status("Retirement cancelled.")
                return False

        try:
            if new.id != old.id:
                before_assets = self._read_committed_assets()
                config = self._store.load_config()
                assert self._service is not None
                blocker = self._service._production_blocker(
                    old.id, config, before_assets
                )
                if blocker is not None:
                    raise ConflictError(
                        f"cannot rename asset {old.id!r}: it has {blocker}"
                    )
                if any(asset.id == new.id for asset in before_assets):
                    raise ConflictError(f"asset ID {new.id!r} already exists")
                candidate = tuple(
                    new if asset.id == old.id else asset for asset in before_assets
                )
                validation = parse_inventory(
                    write_inventory(candidate),
                    groups=config.groups,
                )
                if validation.diagnostics:
                    raise ValidationFailed(
                        format_diagnostics(validation.diagnostics)
                    )
                renamed_hash: str | None = None
                try:
                    renamed_hash = self._service.rename_asset(  # type: ignore[union-attr]
                        old.id, new.id, expected_hash=expected, actor=self.actor
                    )
                    if new != replace(old, id=new.id):
                        new_hash = self._service.update_asset(  # type: ignore[union-attr]
                            new, expected_hash=renamed_hash, actor=self.actor
                        )
                    else:
                        new_hash = renamed_hash
                except AssetGenError:
                    if renamed_hash is not None and self._store is not None:
                        try:
                            self._service.rename_asset(  # type: ignore[union-attr]
                                new.id,
                                old.id,
                                expected_hash=self._store.inventory_hash(),
                                actor=self.actor,
                            )
                        except Exception:
                            pass
                    raise
            elif replace(old, generate=new.generate) == new:
                new_hash = self._service.set_generate(  # type: ignore[union-attr]
                    old.id, new.generate, expected_hash=expected, actor=self.actor
                )
            else:
                new_hash = self._service.update_asset(  # type: ignore[union-attr]
                    new, expected_hash=expected, actor=self.actor
                )
        except AssetGenError as exc:
            return self._handle_exception(exc, expected_hash=expected)

        return self._after_inventory_commit(
            new_hash,
            select_id=new.id,
            status=f"Saved asset {new.id!r}.",
        )

    save = save_asset

    def rename_asset(self, new_id: str, asset_id: str | None = None) -> bool:
        if asset_id is not None and not self.select_asset(asset_id):
            self._set_error(f"unknown asset {asset_id!r}")
            return False
        self.asset_id_input.setText(new_id)
        self._dirty = True
        return self.save_asset()

    def delete_asset(
        self, asset_id: str | None = None, *, confirmed: bool | None = None
    ) -> bool:
        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        self._clear_messages()
        target = asset_id
        if target is None and self._loaded_asset is not None:
            target = self._loaded_asset.id
        asset = self._find_asset(target)
        if asset is None or target is None:
            self._set_error("Select an asset to delete.")
            return False
        if self._store is not None and self._service is not None:
            try:
                config = self._store.load_config()
                before_assets = self._read_committed_assets()
                blocker = self._service._production_blocker(
                    target, config, before_assets
                )
            except AssetGenError:
                blocker = None
            if blocker is not None:
                self._set_error(
                    f"cannot delete asset {target!r}: it has {blocker}"
                )
                return False
        message = (
            f"Delete asset {target!r}?\n\n"
            "This removes its definition from inventory.txt. Assets with "
            "production history or incoming references cannot be deleted; "
            "retire them from generation instead."
        )
        if confirmed is None:
            confirmed = bool(self._confirm_fn(message))
        if not confirmed:
            self._set_status("Deletion cancelled.")
            return False
        before_ids = [item.id for item in self._assets]
        expected = self._inventory_hash
        try:
            new_hash = self._service.delete_asset(  # type: ignore[union-attr]
                target, expected_hash=expected, actor=self.actor
            )
        except AssetGenError as exc:
            return self._handle_exception(exc, expected_hash=expected)
        next_id: str | None = None
        if len(before_ids) > 1:
            index = before_ids.index(target)
            remaining = [asset_id for asset_id in before_ids if asset_id != target]
            next_id = remaining[min(index, len(remaining) - 1)]
        return self._after_inventory_commit(
            new_hash,
            select_id=next_id,
            status=f"Deleted asset {target!r}.",
        )

    def set_generate(
        self,
        generate: bool,
        asset_id: str | None = None,
        *,
        confirmed: bool | None = None,
    ) -> bool:
        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        self._clear_messages()
        if not isinstance(generate, bool):
            self._set_error("generate must be a boolean")
            return False
        target = asset_id
        if target is None and self._loaded_asset is not None:
            target = self._loaded_asset.id
        asset = self._find_asset(target)
        if asset is None or target is None:
            self._set_error("Select an asset to update generation.")
            return False
        if asset.generate == generate:
            self._set_status("Generation setting unchanged.")
            return True
        if asset.generate and not generate:
            message = (
                f"Retire asset {target!r} from generation?\n\n"
                "This sets Generate: no and disables new generation and "
                "next-asset suggestion while preserving the definition, working "
                "prompts, history, approvals, references, exports, and sync "
                "membership."
            )
            if confirmed is None:
                confirmed = bool(self._confirm_fn(message))
            if not confirmed:
                self._set_status("Retirement cancelled.")
                return False
        expected = self._inventory_hash
        try:
            new_hash = self._service.set_generate(  # type: ignore[union-attr]
                target, generate, expected_hash=expected, actor=self.actor
            )
        except AssetGenError as exc:
            return self._handle_exception(exc, expected_hash=expected)
        return self._after_inventory_commit(
            new_hash,
            select_id=target,
            status=(
                f"Retired asset {target!r} from generation."
                if not generate
                else f"Enabled generation for {target!r}."
            ),
        )

    def retire_from_generation(
        self, asset_id: str | None = None, *, confirmed: bool | None = None
    ) -> bool:
        return self.set_generate(
            False, asset_id, confirmed=confirmed
        )

    # ------------------------------------------------------------------
    # Pending edits, export, and conflict resolution
    # ------------------------------------------------------------------

    def pending_inventory_text(self) -> str:
        if self._store is None:
            return ""
        assets = list(self._assets)
        if self._mode == "create":
            pending = self._build_asset_from_fields()
            if any(asset.id == pending.id for asset in assets):
                raise ConflictError(f"asset ID {pending.id!r} already exists")
            assets.append(pending)
            return write_inventory(tuple(assets))
        if self._loaded_asset is None:
            raise ValidationFailed("No asset is selected.")
        pending = self._build_asset_from_fields()
        old_id = self._loaded_asset.id
        replaced = False
        updated: list[AssetDefinition] = []
        for asset in assets:
            if asset.id == old_id:
                updated.append(pending)
                replaced = True
            else:
                updated.append(asset)
        if not replaced:
            updated.append(pending)
        return write_inventory(tuple(updated))

    def apply_pending(self, *, expected_hash: str | None = None) -> bool:
        """Apply pending form edits on top of the current committed inventory."""

        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        if not self.has_pending_edits():
            self._set_status("No pending edits to apply.")
            return True
        if self._store is None:
            return False
        self._clear_messages()
        current_hash = expected_hash or self._store.inventory_hash()
        try:
            if self._mode == "create":
                pending = self._build_asset_from_fields()
                new_hash = self._commit_new_asset(
                    pending,
                    expected_hash=current_hash,
                    action="resolve_conflict_create",
                )
                return self._after_inventory_commit(
                    new_hash,
                    select_id=pending.id,
                    status="Applied your pending edits.",
                )
            if self._loaded_asset is None:
                raise ValidationFailed("No asset is selected.")
            old_id = self._loaded_asset.id
            pending_asset = self._build_asset_from_fields()
            current_assets = self._read_committed_assets()
            current = next((a for a in current_assets if a.id == old_id), None)
            if current is None and pending_asset.id not in {a.id for a in current_assets}:
                raise ConflictError(
                    f"asset {old_id!r} no longer exists in the external version"
                )
            if pending_asset.id != old_id:
                if any(
                    asset.id == pending_asset.id for asset in current_assets
                ):
                    raise ConflictError(
                        f"asset ID {pending_asset.id!r} already exists in the external version"
                    )
                candidate = tuple(
                    pending_asset if asset.id == old_id else asset
                    for asset in current_assets
                )
                config = self._store.load_config()
                validation = parse_inventory(
                    write_inventory(candidate), groups=config.groups
                )
                if validation.diagnostics:
                    raise ValidationFailed(
                        format_diagnostics(validation.diagnostics)
                    )
                renamed_hash = self._service.rename_asset(  # type: ignore[union-attr]
                    old_id,
                    pending_asset.id,
                    expected_hash=current_hash,
                    actor=self.actor,
                )
                new_hash = self._service.update_asset(  # type: ignore[union-attr]
                    pending_asset,
                    expected_hash=renamed_hash,
                    actor=self.actor,
                )
            else:
                if current is not None and current == pending_asset:
                    # The external version already matches the pending edit.
                    self.apply_committed(
                        current_assets,
                        self._store.load_config().groups,
                        inventory_hash=current_hash,
                        config_hash=self._store.config_hash(),
                        select_id=old_id,
                        preserve_pending=False,
                    )
                    self._set_status("No pending changes were needed.")
                    return True
                if current is None:
                    new_hash = self._commit_new_asset(
                        pending_asset,
                        expected_hash=current_hash,
                        action="resolve_conflict_create",
                    )
                else:
                    new_hash = self._service.update_asset(  # type: ignore[union-attr]
                        pending_asset,
                        expected_hash=current_hash,
                        actor=self.actor,
                    )
        except AssetGenError as exc:
            return self._handle_exception(exc, expected_hash=current_hash)
        return self._after_inventory_commit(
            new_hash,
            select_id=pending_asset.id,
            status="Applied your pending edits.",
        )

    def _on_group_saved(self, group_id: str, new_config_hash: str) -> None:
        self._config_hash = new_config_hash
        if self._store is None:
            return
        assets, groups, inventory_hash, config_hash = self._read_committed_state()
        self._assets = assets
        self._groups = groups
        self.group_editor.sync(
            groups=groups,
            assets=assets,
            inventory_hash=inventory_hash,
            config_hash=config_hash,
            preserve_selection=True,
        )
        self.group_editor.select_group(group_id)
        if self._loaded_asset is not None:
            current = self._find_asset(self._loaded_asset.id)
            if current is not None:
                self._loaded_asset = current
            self._update_generate_controls(self._loaded_asset)
        self.config_committed.emit(config_hash)

    def _on_group_deleted(self, _group_id: str, new_inventory_hash: str) -> None:
        if self._store is None:
            return
        assets, groups, _, config_hash = self._read_committed_state()
        self._groups = groups
        self.group_editor.sync(
            groups=groups,
            assets=assets,
            inventory_hash=new_inventory_hash,
            config_hash=config_hash,
            preserve_selection=True,
        )
        selected_id = self._loaded_asset.id if self._loaded_asset is not None else None
        self.apply_committed(
            assets,
            groups,
            inventory_hash=new_inventory_hash,
            config_hash=config_hash,
            select_id=selected_id,
            preserve_pending=True,
        )
        self.inventory_committed.emit(new_inventory_hash)
        self.config_committed.emit(config_hash)
