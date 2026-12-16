"""Tests for dependency/dependent inspection and cycle highlighting."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QTreeView

from assetgen.formats.inventory import write_inventory
from assetgen.project.inventory import InventoryService
from assetgen.ui.inventory import DependencyView, InventoryWorkspace
from assetgen.ui.theme import ThemeManager


def _model_labels(model, index=None, depth=0):
    labels = []
    if index is None:
        rows = model.rowCount()
        for row in range(rows):
            child = model.index(row, 0)
            labels.append(model.data(child, Qt.ItemDataRole.DisplayRole))
            labels.extend(_model_labels(model, child, depth + 1))
    else:
        for row in range(model.rowCount(index)):
            child = model.index(row, 0, index)
            labels.append(model.data(child, Qt.ItemDataRole.DisplayRole))
            labels.extend(_model_labels(model, child, depth + 1))
    return labels


def test_dependency_view_inspects_dependencies_and_dependents(
    qapp, make_store, asset_factory
):
    store = make_store(
        (
            asset_factory("A", order=10, references=("B", "C")),
            asset_factory("B", order=20, references=("D",)),
            asset_factory("C", order=30),
            asset_factory("D", order=40),
            asset_factory("E", order=50, references=("A",)),
        )
    )
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    workspace.select_asset("A")
    view = workspace.dependencies
    assert isinstance(view.tree_view, QTreeView)
    assert view.tree_view.model() is view.model
    assert view.selected_asset_id == "A"

    assert view.dependencies_for("A") == ("B", "C")
    assert view.dependents_for("A") == ("E",)
    assert view.dependencies_for("B") == ("D",)
    assert view.dependents_for("B") == ("A",)
    labels = _model_labels(view.model)
    assert any("B" in label for label in labels)
    assert any("C" in label for label in labels)
    assert any("D" in label for label in labels)
    assert any("E" in label for label in labels)

    # Selecting another asset through the workspace updates the dependency view.
    workspace.select_asset("B")
    assert view.selected_asset_id == "B"
    labels_b = _model_labels(view.model)
    assert any("D" in label for label in labels_b)
    assert any("A" in label for label in labels_b)

    # External inventory changes are picked up on refresh.
    assets = list(InventoryService(store).assets())
    assets.append(asset_factory("F", order=60, references=("B",)))
    store.paths.inventory.write_text(write_inventory(tuple(assets)), encoding="utf-8")
    view.refresh()
    assert "F" in view.dependents_for("B")
    workspace.refresh()
    assert "F" in workspace.dependencies.dependents_for("B")


def test_cycle_diagnostics_and_highlighting(qapp, make_store, asset_factory):
    store = make_store((asset_factory("A", order=10, references=("B",)),))
    # Write a cyclic inventory directly; validation still parses the assets.
    cyclic = write_inventory(
        (
            asset_factory("A", order=10, references=("B",)),
            asset_factory("B", order=20, references=("A",)),
            asset_factory("C", order=30, references=("A",)),
        )
    )
    store.paths.inventory.write_text(cyclic, encoding="utf-8")

    view = DependencyView(store)
    view.refresh()
    diagnostics = view.diagnostics()
    cycles = [d for d in diagnostics if d.code == "reference_cycle"]
    assert cycles
    assert view.cycle_diagnostics() == tuple(cycles)
    assert view.cycle_asset_ids() == frozenset({"A", "B"})
    table = view.diagnostics_table
    assert table.rowCount() == len(diagnostics)
    cycle_row = next(
        row
        for row in range(table.rowCount())
        if table.item(row, 1).text() == "reference_cycle"
    )
    assert table.item(cycle_row, 2).text()
    assert table.item(cycle_row, 0).text().isdigit()

    view.set_asset("A")
    labels = _model_labels(view.model)
    assert any("cycle" in label.lower() and "A" in label for label in labels)
    cycle_indices = []
    for row in range(view.model.rowCount()):
        parent = view.model.index(row, 0)
        for child_row in range(view.model.rowCount(parent)):
            child = view.model.index(child_row, 0, parent)
            label = view.model.data(child, Qt.ItemDataRole.DisplayRole)
            if "cycle" in label.lower():
                cycle_indices.append(child)
    assert cycle_indices
    tokens = ThemeManager.current_tokens()
    for index in cycle_indices:
        color = view.model.data(index, Qt.ItemDataRole.ForegroundRole)
        assert isinstance(color, QColor)
        assert color.name().lower() == QColor(tokens["danger"]).name().lower()

    # The workspace can open a cyclic inventory for inspection and diagnostics.
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    assert "reference_cycle" in {
        diagnostic.code for diagnostic in workspace.dependencies.diagnostics()
    }
    assert workspace.dependencies.cycle_asset_ids() == frozenset({"A", "B"})
    assert workspace.validation_diagnostics()
    assert workspace.validation_summary_label.text()
    # Mutators cannot write a cyclic inventory through the structured editor.
    assert workspace.asset_editor.save_asset() is False
    assert store.paths.inventory.read_text(encoding="utf-8") == cyclic


def test_workspace_canonical_text_export_and_format_help(
    qapp, make_store, asset_factory, tmp_path
):
    store = make_store((asset_factory("A", order=10, prompt="Prompt."),))
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    expected = write_inventory(InventoryService(store).assets())
    assert workspace.canonical_text() == expected
    out = tmp_path / "export.txt"
    assert workspace.export_canonical_text(out) == out
    assert out.read_text(encoding="utf-8") == expected
    assert "# AssetGen Inventory 1" in workspace.format_help_text()
    workspace.copy_canonical_text()
    from PySide6.QtGui import QGuiApplication

    assert QGuiApplication.clipboard().text() == expected
    workspace.copy_format_help()
    assert QGuiApplication.clipboard().text() == workspace.format_help_text()
