"""Dependency and dependent inspection with cycle diagnostics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QAbstractItemModel, QModelIndex, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError
from assetgen.domain.models import AssetDefinition, Diagnostic
from assetgen.formats.inventory import parse_inventory
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import MutationGate
from assetgen.ui.theme import ThemeManager

__all__ = [
    "DEPENDENCY_COLUMNS",
    "DEPENDENCY_DIAGNOSTIC_COLUMNS",
    "DependencyNode",
    "DependencyTreeModel",
    "DependencyView",
    "cycle_asset_ids_from_diagnostics",
]

DEPENDENCY_COLUMNS: tuple[str, ...] = ("Asset", "Relationship")
DEPENDENCY_DIAGNOSTIC_COLUMNS: tuple[str, ...] = (
    "Line",
    "Code",
    "Message",
    "Field",
    "Asset",
)


@dataclass(slots=True)
class DependencyNode:
    """One row in the dependency tree model."""

    label: str
    relation: str
    asset_id: str | None = None
    cycle: bool = False
    children: list[DependencyNode] = field(default_factory=list)


def cycle_asset_ids_from_diagnostics(
    diagnostics: Sequence[Diagnostic],
) -> frozenset[str]:
    """Extract every asset ID named by Task 2 reference-cycle diagnostics."""

    ids: set[str] = set()
    for diagnostic in diagnostics:
        if diagnostic.code != "reference_cycle":
            continue
        if diagnostic.asset_id:
            ids.add(diagnostic.asset_id)
        message = diagnostic.message
        marker = "reference cycle:"
        if marker in message:
            body = message.split(marker, 1)[1].strip()
            if body.endswith("."):
                body = body[:-1]
            for part in body.split("->"):
                name = part.strip()
                if name:
                    ids.add(name)
    return frozenset(ids)


class DependencyTreeModel(QAbstractItemModel):
    """Hierarchical dependency/dependent model for one selected asset."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._root = DependencyNode(label="", relation="")
        self._parents: dict[int, DependencyNode] = {}
        self._rows: dict[int, int] = {}
        self._assets_by_id: dict[str, AssetDefinition] = {}
        self._assets: tuple[AssetDefinition, ...] = ()
        self._selected_id: str | None = None
        self._cycle_ids: frozenset[str] = frozenset()

    # QAbstractItemModel implementation ---------------------------------
    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(DEPENDENCY_COLUMNS)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.column() > 0:
            return 0
        node = self._node_for_index(parent) if parent.isValid() else self._root
        if node is None:
            return 0
        return len(node.children)

    def index(
        self, row: int, column: int, parent: QModelIndex = QModelIndex()
    ) -> QModelIndex:
        if row < 0 or column < 0 or column >= len(DEPENDENCY_COLUMNS):
            return QModelIndex()
        parent_node = self._node_for_index(parent) if parent.isValid() else self._root
        if parent_node is None or row >= len(parent_node.children):
            return QModelIndex()
        node = parent_node.children[row]
        return self.createIndex(row, column, node)

    def parent(self, index: QModelIndex) -> QModelIndex:
        if not index.isValid():
            return QModelIndex()
        node = index.internalPointer()
        if not isinstance(node, DependencyNode):
            return QModelIndex()
        parent_node = self._parents.get(id(node))
        if parent_node is None or parent_node is self._root:
            return QModelIndex()
        grandparent = self._parents.get(id(parent_node))
        row = self._rows.get(id(node), 0)
        return self.createIndex(row, 0, parent_node)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        node = index.internalPointer()
        if not isinstance(node, DependencyNode):
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            if index.column() == 0:
                return node.label
            if index.column() == 1:
                return node.relation
        if role == Qt.ItemDataRole.ForegroundRole and node.cycle:
            tokens = ThemeManager.current_tokens()
            return QColor(tokens["danger"])
        if role == Qt.ItemDataRole.UserRole:
            return node.asset_id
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
            and 0 <= section < len(DEPENDENCY_COLUMNS)
        ):
            return DEPENDENCY_COLUMNS[section]
        return None

    def _node_for_index(self, index: QModelIndex) -> DependencyNode | None:
        node = index.internalPointer()
        if isinstance(node, DependencyNode):
            return node
        return None

    # Data loading ------------------------------------------------------
    def _rebuild_maps(self) -> None:
        self._parents.clear()
        self._rows.clear()

        def visit(node: DependencyNode, parent: DependencyNode) -> None:
            for row, child in enumerate(node.children):
                self._parents[id(child)] = parent
                self._rows[id(child)] = row
                visit(child, child)

        visit(self._root, self._root)

    def load(
        self,
        assets: Sequence[AssetDefinition],
        selected_id: str | None,
        cycle_ids: frozenset[str] | set[str] = frozenset(),
        diagnostics: Sequence[Diagnostic] = (),
    ) -> None:
        self.beginResetModel()
        self._assets = tuple(assets)
        self._assets_by_id = {asset.id: asset for asset in self._assets}
        self._selected_id = selected_id
        self._cycle_ids = frozenset(cycle_ids) | cycle_asset_ids_from_diagnostics(
            diagnostics
        )
        self._root = DependencyNode(label="root", relation="")
        if selected_id is not None and selected_id in self._assets_by_id:
            references_map = {
                asset.id: tuple(asset.references) for asset in self._assets
            }
            dependents_map: dict[str, list[str]] = {
                asset.id: [] for asset in self._assets
            }
            for asset in self._assets:
                for reference in asset.references:
                    dependents_map.setdefault(reference, []).append(asset.id)
            dep_branch = DependencyNode(
                label="Depends on (references)",
                relation="selected asset",
                asset_id=selected_id,
            )
            dep_branch.children = self._build_children(
                references_map.get(selected_id, ()),
                references_map,
                "references",
                (selected_id,),
            )
            dependent_branch = DependencyNode(
                label="Depended on by (dependents)",
                relation="selected asset",
                asset_id=selected_id,
            )
            dependent_branch.children = self._build_children(
                tuple(dependents_map.get(selected_id, ())),
                dependents_map,
                "referenced by",
                (selected_id,),
            )
            self._root.children = [dep_branch, dependent_branch]
        else:
            dep_branch = DependencyNode(
                label="Depends on (references)", relation="no asset selected"
            )
            dependent_branch = DependencyNode(
                label="Depended on by (dependents)", relation="no asset selected"
            )
            self._root.children = [dep_branch, dependent_branch]
        self._rebuild_maps()
        self.endResetModel()

    def _build_children(
        self,
        ids: Sequence[str],
        graph: Mapping[str, Sequence[str]],
        relation: str,
        path: tuple[str, ...],
    ) -> list[DependencyNode]:
        nodes: list[DependencyNode] = []
        for target_id in ids:
            asset = self._assets_by_id.get(target_id)
            title = asset.title if asset is not None else "missing"
            is_cycle = target_id in self._cycle_ids or target_id in path
            label = f"{target_id} — {title}"
            if asset is None:
                label = f"{target_id} (missing)"
            if is_cycle:
                label = f"{label} [cycle]"
            node = DependencyNode(
                label=label,
                relation="cycle" if is_cycle else relation,
                asset_id=target_id,
                cycle=is_cycle,
            )
            if target_id in path:
                # Stop recursion at a repeated node; the cycle marker is enough.
                nodes.append(node)
                continue
            children = graph.get(target_id, ())
            if children:
                node.children = self._build_children(
                    tuple(children), graph, relation, path + (target_id,)
                )
            nodes.append(node)
        return nodes

    def selected_id(self) -> str | None:
        return self._selected_id

    def cycle_ids(self) -> frozenset[str]:
        return self._cycle_ids

    def root(self) -> DependencyNode:
        return self._root


class DependencyView(QWidget):
    """Inspect dependencies, dependents, and cycle diagnostics for an asset."""

    def __init__(
        self,
        store: ProjectStore | None = None,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.mutation_gate = mutation_gate
        self._store: ProjectStore | None = None
        self._assets: tuple[AssetDefinition, ...] = ()
        self._diagnostics: tuple[Diagnostic, ...] = ()
        self._selected_asset_id: str | None = None
        self._loading_combo = False
        self._build_ui()
        if store is not None:
            self.attach_project(store)

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        self.setObjectName("dependencyView")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.asset_selector = QComboBox()
        self.asset_selector.setObjectName("dependencyAssetSelector")
        self.asset_selector.setAccessibleName("Dependency asset")
        top.addWidget(QLabel("Asset:"))
        top.addWidget(self.asset_selector, 1)
        self.refresh_button = QPushButton("Refresh dependencies")
        self.refresh_button.setObjectName("refreshDependenciesButton")
        top.addWidget(self.refresh_button)
        layout.addLayout(top)

        self.selected_label = QLabel("No asset selected.")
        self.selected_label.setObjectName("dependencySelectedLabel")
        self.selected_label.setWordWrap(True)
        layout.addWidget(self.selected_label)

        self.model = DependencyTreeModel(self)
        self.tree_view = QTreeView(self)
        self.tree_view.setObjectName("dependencyTreeView")
        self.tree_view.setModel(self.model)
        self.tree_view.setAlternatingRowColors(False)
        self.tree_view.setUniformRowHeights(True)
        self.tree_view.expandAll()
        layout.addWidget(self.tree_view, 1)

        self.cycle_summary_label = QLabel("No reference cycles.")
        self.cycle_summary_label.setObjectName("dependencyCycleSummaryLabel")
        self.cycle_summary_label.setWordWrap(True)
        layout.addWidget(self.cycle_summary_label)

        self.diagnostics_table = QTableWidget(0, len(DEPENDENCY_DIAGNOSTIC_COLUMNS), self)
        self.diagnostics_table.setObjectName("dependencyDiagnosticsTable")
        self.diagnostics_table.setHorizontalHeaderLabels(
            list(DEPENDENCY_DIAGNOSTIC_COLUMNS)
        )
        self.diagnostics_table.horizontalHeader().setStretchLastSection(True)
        self.diagnostics_table.verticalHeader().setVisible(False)
        self.diagnostics_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        layout.addWidget(self.diagnostics_table, 1)

        self.error_label = QLabel("")
        self.error_label.setObjectName("dependencyErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        self.refresh_button.clicked.connect(
            lambda _checked=False: self.refresh()
        )
        self.asset_selector.currentIndexChanged.connect(
            self._on_selector_changed
        )

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def selected_asset_id(self) -> str | None:
        return self._selected_asset_id

    def attach_project(self, store: ProjectStore) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("DependencyView requires a ProjectStore")
        self._store = store
        self._selected_asset_id = None
        self.refresh()
        if self._selected_asset_id is None and self._assets:
            self.set_asset(self._assets[0].id)

    set_project = attach_project

    def _read_state(self) -> tuple[tuple[AssetDefinition, ...], tuple[Diagnostic, ...]]:
        if self._store is None:
            return (), ()
        try:
            config = self._store.load_config()
            raw = self._store.paths.inventory.read_text(encoding="utf-8")
            result = parse_inventory(raw, groups=config.groups)
        except (AssetGenError, OSError, UnicodeError) as exc:
            self.error_label.setText(str(exc))
            self.error_label.setVisible(True)
            return (), ()
        self.error_label.clear()
        self.error_label.setVisible(False)
        return result.assets, result.diagnostics

    def refresh(self) -> None:
        if self._store is None:
            self._assets = ()
            self._diagnostics = ()
            self.model.load((), None, frozenset(), ())
            self._populate_selector(None)
            self._populate_diagnostics()
            self._update_summary()
            return
        assets, diagnostics = self._read_state()
        self._assets = assets
        self._diagnostics = diagnostics
        ids = [asset.id for asset in assets]
        if self._selected_asset_id not in ids:
            self._selected_asset_id = ids[0] if ids else None
        self._populate_selector(self._selected_asset_id)
        self._reload_model()
        self._populate_diagnostics()
        self._update_summary()

    def _populate_selector(self, selected: str | None) -> None:
        self._loading_combo = True
        try:
            self.asset_selector.clear()
            for asset in self._assets:
                self.asset_selector.addItem(f"{asset.id} — {asset.title}", asset.id)
            if selected is not None:
                index = self.asset_selector.findData(selected)
                if index >= 0:
                    self.asset_selector.setCurrentIndex(index)
        finally:
            self._loading_combo = False

    def _on_selector_changed(self, index: int) -> None:
        if self._loading_combo or index < 0:
            return
        asset_id = self.asset_selector.itemData(index)
        if isinstance(asset_id, str):
            self.set_asset(asset_id)

    def set_asset(self, asset_id: str | None) -> bool:
        if asset_id is None:
            self._selected_asset_id = None
            self._reload_model()
            self._update_summary()
            return True
        if not any(asset.id == asset_id for asset in self._assets):
            return False
        self._selected_asset_id = asset_id
        self._loading_combo = True
        try:
            index = self.asset_selector.findData(asset_id)
            if index >= 0:
                self.asset_selector.setCurrentIndex(index)
        finally:
            self._loading_combo = False
        self._reload_model()
        self._update_summary()
        return True

    def _reload_model(self) -> None:
        self.model.load(
            self._assets,
            self._selected_asset_id,
            self.cycle_asset_ids(),
            self._diagnostics,
        )
        self.tree_view.expandAll()
        if self._selected_asset_id is not None:
            asset = next(
                (a for a in self._assets if a.id == self._selected_asset_id), None
            )
            if asset is not None:
                self.selected_label.setText(
                    f"Selected asset: {asset.id} — {asset.title}"
                )
            else:
                self.selected_label.setText("No asset selected.")
        else:
            self.selected_label.setText("No asset selected.")

    def _populate_diagnostics(self) -> None:
        tokens = ThemeManager.current_tokens()
        table = self.diagnostics_table
        table.setRowCount(0)
        for diagnostic in self._diagnostics:
            row = table.rowCount()
            table.insertRow(row)
            values = (
                "" if diagnostic.line is None else str(diagnostic.line),
                diagnostic.code,
                diagnostic.message,
                diagnostic.field or "",
                diagnostic.asset_id or "",
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if diagnostic.code == "reference_cycle":
                    item.setForeground(QColor(tokens["danger"]))
                table.setItem(row, column, item)
        table.resizeColumnsToContents()

    def _update_summary(self) -> None:
        cycles = self.cycle_diagnostics()
        cycle_ids = self.cycle_asset_ids()
        if cycles:
            names = ", ".join(sorted(cycle_ids))
            self.cycle_summary_label.setText(
                f"Reference cycles: {len(cycles)} diagnostic(s) involving {names}."
            )
            self.cycle_summary_label.setStyleSheet(
                f"color: {ThemeManager.current_tokens()['danger']};"
            )
        else:
            self.cycle_summary_label.setText("No reference cycles.")
            self.cycle_summary_label.setStyleSheet("")

    # Public inspection helpers -----------------------------------------
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        return self._diagnostics

    def cycle_diagnostics(self) -> tuple[Diagnostic, ...]:
        return tuple(
            diagnostic
            for diagnostic in self._diagnostics
            if diagnostic.code == "reference_cycle"
        )

    def cycle_asset_ids(self) -> frozenset[str]:
        return cycle_asset_ids_from_diagnostics(self._diagnostics)

    def _asset_map(self) -> dict[str, AssetDefinition]:
        return {asset.id: asset for asset in self._assets}

    def dependencies_for(self, asset_id: str | None = None) -> tuple[str, ...]:
        target = asset_id if asset_id is not None else self._selected_asset_id
        if target is None:
            return ()
        asset = self._asset_map().get(target)
        if asset is None:
            return ()
        return tuple(asset.references)

    def dependents_for(self, asset_id: str | None = None) -> tuple[str, ...]:
        target = asset_id if asset_id is not None else self._selected_asset_id
        if target is None:
            return ()
        return tuple(
            asset.id for asset in self._assets if target in asset.references
        )
