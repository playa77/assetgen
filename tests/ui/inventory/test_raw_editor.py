"""Tests for the raw inventory text editor, diagnostics, conflict, and help."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import assetgen.ui.inventory.raw_editor as raw_editor_module
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.project.inventory import InventoryService
from assetgen.ui.inventory import InventoryWorkspace, RawInventoryEditor
from assetgen.ui.inventory.raw_editor import FORMAT_HELP_FALLBACK


def _canonical(store) -> str:
    return store.paths.inventory.read_text(encoding="utf-8")


def _history_names(store):
    directory = store.paths.inventory_history
    if not directory.is_dir():
        return []
    return sorted(entry.name for entry in directory.iterdir())


def test_raw_validation_line_diagnostics_highlights_and_refuses_save(
    qapp, make_store, asset_factory
):
    store = make_store(
        (
            asset_factory("A", order=10, prompt="Alpha prompt."),
            asset_factory("B", order=20, prompt="Beta prompt."),
        )
    )
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    raw = workspace.raw_editor
    # Load the canonical text; there are no diagnostics to begin with.
    assert raw.diagnostics() == ()
    assert raw.validation_summary_label.text().startswith("0")

    good_text = raw.text_edit.toPlainText()
    assert good_text == write_inventory(InventoryService(store).assets())
    before_disk = store.paths.inventory.read_bytes()

    # Introduce a known unknown field and invalid Generate value on source lines.
    lines = good_text.splitlines()
    # Locate the first asset's field lines precisely.
    title_index = lines.index("Title: A title")
    lines.insert(title_index + 1, "Bogus: not allowed")
    generate_index = lines.index("Generate: yes")
    lines[generate_index] = "Generate: maybe"
    bad_text = "\n".join(lines) + "\n"
    raw.text_edit.setPlainText(bad_text)
    result = raw.validate_text()
    codes = {diagnostic.code for diagnostic in result.diagnostics}
    assert "unknown_field" in codes
    assert "invalid_generate" in codes

    # Table rows show line, code, message, asset, and field.
    table = raw.diagnostics_table
    assert table.rowCount() == len(result.diagnostics) >= 2
    rows = []
    for row in range(table.rowCount()):
        rows.append(
            tuple(
                table.item(row, column).text() if table.item(row, column) else ""
                for column in range(table.columnCount())
            )
        )
    unknown_row = next(row for row in rows if row[1] == "unknown_field")
    assert unknown_row[0] == str(title_index + 2)  # inserted after Title line
    assert "Bogus" in unknown_row[2] or "unknown" in unknown_row[2].lower()
    assert unknown_row[3] in ("Bogus", "unknown_field", "")
    assert unknown_row[4] == "A"
    generate_row = next(row for row in rows if row[1] == "invalid_generate")
    assert generate_row[0] == str(generate_index + 1)
    assert generate_row[3] == "Generate"
    assert generate_row[4] == "A"

    # Affected source lines are highlighted using theme token colors.
    selections = raw.text_edit.extraSelections()
    assert selections
    highlighted_lines = sorted(
        selection.cursor.blockNumber() + 1 for selection in selections
    )
    assert title_index + 2 in highlighted_lines
    assert generate_index + 1 in highlighted_lines
    assert all(selection.format.background().color().isValid() for selection in selections)
    assert raw.validation_summary_label.text().startswith(str(len(result.diagnostics)))

    # Saving invalid raw text refuses, displays an error, and preserves the text.
    assert raw.save() is False
    assert raw.error_label.isVisible() or not raw.error_label.isHidden()
    assert "validation" in raw.error_label.text().lower()
    assert raw.text_edit.toPlainText() == bad_text
    assert store.paths.inventory.read_bytes() == before_disk
    assert _history_names(store) == []
    assert store.events.read() == ()

    # Valid raw edits save canonically through the expected-hash path.
    updated_assets = tuple(
        asset_factory(
            asset.id,
            order=asset.order,
            title=asset.title,
            prompt=f"Raw prompt for {asset.id}.\n``` fence",
        )
        for asset in InventoryService(store).assets()
    )
    edited_text = write_inventory(updated_assets).replace("\n", "\r\n")
    raw.text_edit.setPlainText(edited_text)
    assert raw.diagnostics() == ()
    assert raw.save() is True
    canonical = write_inventory(updated_assets)
    assert store.paths.inventory.read_text(encoding="utf-8") == canonical
    assert "\r" not in store.paths.inventory.read_text(encoding="utf-8")
    assert raw.text_edit.toPlainText() == canonical
    previous = _canonical(store) != good_text
    assert previous
    history = InventoryService(store).history()
    assert len(history) == 1
    assert history[0].text == good_text
    event = store.events.read()[-1]
    assert event.payload["action"] == "raw_save"
    assert InventoryService(store).asset("A").prompt == "Raw prompt for A.\n``` fence"
    # Structured views refresh from the committed result.
    assert workspace.asset_editor.title_input.text() == "A title"
    workspace.select_asset("A")
    assert workspace.asset_editor.prompt_input.toPlainText() == "Raw prompt for A.\n``` fence"
    assert workspace.dependencies.selected_asset_id == "A"


def test_raw_editor_repairs_externally_corrupt_inventory_and_saves_canonical(
    qapp, make_store, asset_factory
):
    store = make_store(
        (
            asset_factory("A", order=10, prompt="Alpha prompt."),
            asset_factory("B", order=20, prompt="Beta prompt."),
        )
    )
    canonical = _canonical(store)
    corrupt = canonical.replace("Generate: yes", "Generate: maybe", 1).replace(
        "Title: A title", "Bogus: unexpected\nTitle: A title", 1
    )
    assert corrupt != canonical
    store.paths.inventory.write_text(corrupt, encoding="utf-8")
    corrupt_hash = store.inventory_hash()

    raw = RawInventoryEditor(store)
    assert raw.text_edit.toPlainText() == corrupt
    initial_codes = {diagnostic.code for diagnostic in raw.diagnostics()}
    assert "invalid_generate" in initial_codes
    assert "unknown_field" in initial_codes
    assert raw.diagnostics_table.rowCount() == len(raw.diagnostics())
    # Saving the still-invalid damaged text is refused without writing.
    assert raw.save() is False
    assert store.inventory_hash() == corrupt_hash
    assert _history_names(store) == []
    assert store.events.read() == ()

    raw.text_edit.setPlainText(canonical)
    assert raw.validate_text().diagnostics == ()
    assert raw.save() is True
    assert _canonical(store) == canonical
    assert store.inventory_hash() != corrupt_hash
    assert _history_names(store)
    assert store.events.read()[-1].payload["action"] == "raw_save"
    raw.close()


def test_raw_canonical_export_and_copyable_format_help(
    qapp, make_store, asset_factory, tmp_path
):
    store = make_store(
        (
            asset_factory(
                "A",
                order=10,
                prompt="Prompt with ``` double fence.",
                extensions={"X-owner": "art"},
            ),
        )
    )
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    raw = workspace.raw_editor
    expected = write_inventory(InventoryService(store).assets())

    assert raw.canonical_text() == expected
    raw.copy_canonical_text()
    from PySide6.QtGui import QGuiApplication

    assert QGuiApplication.clipboard().text() == expected

    export_path = tmp_path / "canonical-export.txt"
    assert raw.export_canonical_text(export_path) == export_path
    assert export_path.read_text(encoding="utf-8") == expected

    # Workspace-level canonical export action works too.
    workspace_export = tmp_path / "workspace-export.txt"
    assert workspace.export_canonical_text(workspace_export) == workspace_export
    assert workspace_export.read_text(encoding="utf-8") == expected

    # Format help uses docs/project-format.md when available.
    help_text = raw.format_help_text()
    assert "# AssetGen Project Text Format" in help_text
    assert "# AssetGen Inventory 1" in help_text
    assert raw.format_help_view.toPlainText() == help_text
    assert raw.format_help_view.isReadOnly()
    raw.copy_format_help()
    assert QGuiApplication.clipboard().text() == help_text
    workspace.copy_format_help()
    assert QGuiApplication.clipboard().text() == workspace.format_help_text()

    # A missing docs path falls back to the bundled concise specification.
    fallback = raw._load_format_help(tmp_path / "missing-format.md")
    assert fallback == FORMAT_HELP_FALLBACK
    assert "# AssetGen Inventory 1" in fallback
    assert "X-" in fallback
    assert "Prompt" in fallback

    # Invalid raw text cannot be exported as canonical silently.
    raw.text_edit.setPlainText("not an inventory")
    with pytest.raises(Exception):
        raw.canonical_text()


def test_installed_shared_format_doc_is_used_when_repo_doc_is_unavailable(
    tmp_path, monkeypatch
):
    installed_doc = tmp_path / "share" / "doc" / "assetgen" / "project-format.md"
    installed_doc.parent.mkdir(parents=True)
    installed_doc.write_text("# Installed format specification\n", encoding="utf-8")
    monkeypatch.setattr(
        raw_editor_module,
        "_repo_docs_path",
        lambda: tmp_path / "missing-repository-doc.md",
    )
    monkeypatch.setattr(
        raw_editor_module,
        "sysconfig",
        SimpleNamespace(get_path=lambda name: str(tmp_path)),
        raising=False,
    )

    assert raw_editor_module.load_format_help_text() == (
        "# Installed format specification\n"
    )


def test_raw_conflict_preserves_pending_text_and_choices(
    qapp, make_store, asset_factory, tmp_path
):
    store = make_store(
        (
            asset_factory("A", order=10, prompt="Original prompt."),
            asset_factory("B", order=20, title="B old title"),
        )
    )
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    raw = workspace.raw_editor

    pending_assets = tuple(
        asset_factory(
            asset.id,
            order=asset.order,
            title=asset.title,
            prompt="My raw pending prompt." if asset.id == "A" else asset.prompt,
        )
        for asset in InventoryService(store).assets()
    )
    pending_text = write_inventory(pending_assets)
    raw.text_edit.setPlainText(pending_text)
    assert raw.has_pending_edits()

    external_assets = tuple(
        asset_factory(
            asset.id,
            order=asset.order,
            title=asset.title,
            prompt="External raw prompt." if asset.id == "A" else asset.prompt,
        )
        for asset in InventoryService(store).assets()
    )
    external_text = write_inventory(external_assets)
    store.paths.inventory.write_text(external_text, encoding="utf-8")

    assert workspace.check_for_external_changes() is True
    assert workspace.conflict_source == "raw"
    assert raw.text_edit.toPlainText() == pending_text
    assert store.paths.inventory.read_text(encoding="utf-8") == external_text
    assert _history_names(store) == []
    assert store.events.read() == ()

    # Refresh preserves the pending raw text while conflict is unresolved.
    workspace.refresh()
    assert raw.text_edit.toPlainText() == pending_text
    assert workspace.conflict_source == "raw"

    # Saving through the raw editor fails with conflict and writes nothing.
    assert raw.save() is False
    assert raw.text_edit.toPlainText() == pending_text
    assert store.paths.inventory.read_text(encoding="utf-8") == external_text
    assert _history_names(store) == []

    exported = tmp_path / "raw-pending.txt"
    workspace.export_path_provider = lambda: exported
    assert workspace.export_pending_version() == exported
    assert exported.read_text(encoding="utf-8") == pending_text
    assert store.paths.inventory.read_text(encoding="utf-8") == external_text

    # Use external version replaces the raw text only after explicit choice.
    workspace.use_external_version()
    assert workspace.conflict_source is None
    assert raw.text_edit.toPlainText() == external_text
    assert not raw.has_pending_edits()

    # Another conflict; keep my edits saves the pending raw inventory explicitly.
    raw.text_edit.setPlainText(pending_text)
    external_assets2 = tuple(
        asset_factory(
            asset.id,
            order=asset.order,
            title=asset.title,
            prompt="External raw prompt two." if asset.id == "A" else asset.prompt,
        )
        for asset in InventoryService(store).assets()
    )
    external_text2 = write_inventory(external_assets2)
    store.paths.inventory.write_text(external_text2, encoding="utf-8")
    assert workspace.check_for_external_changes() is True
    assert raw.text_edit.toPlainText() == pending_text
    assert workspace.keep_my_edits() is True
    assert workspace.conflict_source is None
    service = InventoryService(store)
    assert service.asset("A").prompt == "My raw pending prompt."
    assert len(service.history()) == 1
    assert store.paths.inventory.read_text(encoding="utf-8") == pending_text
