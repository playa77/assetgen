"""Tests for the structured Inventory editor, groups, history, conflicts, gating."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QPushButton

from assetgen.domain.errors import ConflictError
from assetgen.domain.models import Alpha, GroupDefinition, ImageFormat
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import MutationGate
from assetgen.ui.inventory import InventoryWorkspace


def _history_snapshot(store: ProjectStore) -> list[str]:
    directory = store.paths.inventory_history
    if not directory.is_dir():
        return []
    return sorted(entry.name for entry in directory.iterdir())


def _events_snapshot(store: ProjectStore):
    return store.events.read()


def test_structured_create_edit_duplicate_and_preserve_properties(
    qapp, make_store, asset_factory
):
    store = make_store(
        (
            asset_factory(
                "HERO",
                title="Original title",
                kind="sprite",
                order=20,
                groups=("character/nika",),
                mood="Old mood.",
                acceptance="Old acceptance.",
                size=(12, 16),
                source_size=(24, 32),
                aspect=(3, 4),
                alpha=Alpha.TRANSPARENT,
                image_format=ImageFormat.WEBP,
                destination="out/HERO.webp",
                prompt="Original prompt.\nSecond line.",
                extensions={"X-owner": "art", "X-tag": "v1"},
            ),
            asset_factory("REF", order=10, title="Reference"),
        )
    )
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    editor = workspace.asset_editor
    editor.select_asset("HERO")

    # The structured form is populated from the AssetDefinition.
    assert editor.asset_id_input.text() == "HERO"
    assert editor.title_input.text() == "Original title"
    assert editor.kind_input.text() == "sprite"
    assert editor.order_input.value() == 20
    assert editor.groups_input.text() == "character/nika"
    assert editor.references_input.text() == ""
    assert editor.size_input.text() == "12x16"
    assert editor.source_size_input.text() == "24x32"
    assert editor.aspect_input.text() == "3:4"
    assert editor.alpha_combo.currentText() == "transparent"
    assert editor.format_combo.currentText() == "webp"
    assert editor.destination_input.text() == "out/HERO.webp"
    assert editor.mood_input.text() == "Old mood."
    assert editor.acceptance_input.toPlainText() == "Old acceptance."
    assert editor.prompt_input.toPlainText() == "Original prompt.\nSecond line."
    assert editor.extensions() == {"X-owner": "art", "X-tag": "v1"}

    # Edit every supported property through the structured fields.
    editor.title_input.setText("Updated title")
    editor.kind_input.setText("reference")
    editor.order_input.setValue(45)
    editor.groups_input.setText("character/nika, props")
    editor.references_input.setText("REF")
    editor.size_input.setText("20x10")
    editor.source_size_input.setText("40x20")
    editor.aspect_input.setText("2:1")
    editor.alpha_combo.setCurrentText("either")
    editor.format_combo.setCurrentText("png")
    editor.destination_input.setText("out/HERO.png")
    editor.mood_input.setText("New mood.")
    editor.acceptance_input.setPlainText("New acceptance.\nTwo lines.")
    editor.prompt_input.setPlainText("Updated prompt with ``` fence.\nUnicode: café")
    editor.set_extensions({"X-owner": "design", "X-new": "kept"})
    assert editor.save_asset() is True

    saved = InventoryService(store).asset("HERO")
    assert saved.title == "Updated title"
    assert saved.kind == "reference"
    assert saved.order == 45
    assert saved.groups == ("character/nika", "props")
    assert saved.references == ("REF",)
    assert saved.output.size == (20, 10)
    assert saved.output.source_size == (40, 20)
    assert saved.output.aspect == (2, 1)
    assert saved.output.alpha is Alpha.EITHER
    assert saved.output.format is ImageFormat.PNG
    assert str(saved.output.destination) == "out/HERO.png"
    assert saved.mood == "New mood."
    assert saved.acceptance == "New acceptance.\nTwo lines."
    assert saved.prompt == "Updated prompt with ``` fence.\nUnicode: café"
    assert dict(saved.extensions) == {"X-owner": "design", "X-new": "kept"}
    canonical = store.paths.inventory.read_text(encoding="utf-8")
    assert "X-new: kept" in canonical
    assert "X-owner: design" in canonical
    assert len(InventoryService(store).history()) == 1
    events = _events_snapshot(store)
    assert events[-1].type == "inventory.updated"
    assert events[-1].payload["action"] == "update_asset"

    # Duplicate copies every definition field under a fresh ID and destination.
    editor.select_asset("HERO")
    editor.duplicate_id_input.setText("HERO-copy")
    editor.duplicate_button.click()
    copied = InventoryService(store).asset("HERO-copy")
    assert copied.id == "HERO-copy"
    assert copied.title == saved.title
    assert copied.kind == saved.kind
    assert copied.groups == saved.groups
    assert copied.references == saved.references
    assert copied.mood == saved.mood
    assert copied.acceptance == saved.acceptance
    assert copied.prompt == saved.prompt
    assert dict(copied.extensions) == dict(saved.extensions)
    assert str(copied.output.destination) != str(saved.output.destination)
    assert str(copied.output.destination).endswith(".png")
    assert copied.order not in {saved.order, 10}
    assert InventoryService(store).asset("HERO") == saved

    # Create a brand new asset from the form.
    editor.start_new_asset()
    editor.asset_id_input.setText("NEW-1")
    editor.title_input.setText("New asset")
    editor.kind_input.setText("prop")
    editor.order_input.setValue(60)
    editor.groups_input.setText("props")
    editor.references_input.setText("HERO")
    editor.size_input.setText("8x8")
    editor.source_size_input.setText("")
    editor.aspect_input.setText("1:1")
    editor.alpha_combo.setCurrentText("opaque")
    editor.format_combo.setCurrentText("png")
    editor.destination_input.setText("assets/NEW-1.png")
    editor.mood_input.setText("")
    editor.acceptance_input.setPlainText("")
    editor.prompt_input.setPlainText("Brand new prompt.")
    editor.set_extensions({"X-source": "new"})
    assert editor.save_asset() is True
    created = InventoryService(store).asset("NEW-1")
    assert created.title == "New asset"
    assert created.kind == "prop"
    assert created.groups == ("props",)
    assert created.references == ("HERO",)
    assert created.output.source_size is None
    assert created.mood is None
    assert created.acceptance is None
    assert created.prompt == "Brand new prompt."
    assert dict(created.extensions) == {"X-source": "new"}


def test_reorder_spaces_orders_and_updates_canonical_text(
    qapp, make_store, asset_factory
):
    store = make_store(
        (
            asset_factory("A", order=10),
            asset_factory("B", order=20),
            asset_factory("C", order=30),
        )
    )
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    workspace.select_asset("B")
    assert workspace.move_asset_up("B") is True
    assets = InventoryService(store).assets()
    assert [asset.id for asset in assets] == ["B", "A", "C"]
    assert [asset.order for asset in assets] == [10, 20, 30]
    assert len(InventoryService(store).history()) == 1
    event = _events_snapshot(store)[-1]
    assert event.payload["action"] == "reorder"
    assert tuple(event.payload["asset_ids"]) == ("B", "A", "C")

    assert workspace.move_asset_down("B") is True
    assets = InventoryService(store).assets()
    assert [asset.id for asset in assets] == ["A", "B", "C"]
    assert [asset.order for asset in assets] == [10, 20, 30]


def test_id_restrictions_allowed_rename_and_delete_rules(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store(
        (
            asset_factory("REF", order=10),
            asset_factory("USES", order=20, references=("REF",)),
            asset_factory("HIST", order=30),
            asset_factory("FREE", order=40),
        )
    )
    add_attempt(store, "HIST", number=1)
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    editor = workspace.asset_editor

    before_inventory = store.paths.inventory.read_bytes()
    before_history = _history_snapshot(store)
    before_events = len(_events_snapshot(store))

    # Incoming reference blocks rename/delete with a clear inline error.
    editor.select_asset("REF")
    editor.asset_id_input.setText("REF2")
    assert editor.save_asset() is False
    assert "cannot rename" in editor.error_label.text()
    assert "incoming reference" in editor.error_label.text()
    editor.select_asset("REF")
    assert editor.delete_asset("REF") is False
    assert "cannot delete" in editor.error_label.text()
    assert store.paths.inventory.read_bytes() == before_inventory
    assert _history_snapshot(store) == before_history
    assert len(_events_snapshot(store)) == before_events

    # Attempts block rename/delete; retire remains available elsewhere.
    editor.select_asset("HIST")
    editor.asset_id_input.setText("HIST2")
    assert editor.save_asset() is False
    assert "cannot rename" in editor.error_label.text()
    editor.select_asset("HIST")
    assert editor.delete_asset() is False
    assert "cannot delete" in editor.error_label.text()
    assert store.paths.inventory.read_bytes() == before_inventory
    assert _history_snapshot(store) == before_history

    # Invalid ID syntax fails at the domain boundary without writing.
    editor.select_asset("FREE")
    editor.asset_id_input.setText("bad id")
    assert editor.save_asset() is False
    assert "invalid asset ID" in editor.error_label.text()
    assert store.paths.inventory.read_bytes() == before_inventory

    # Allowed rename of an asset with no production history (including prompt edit).
    editor.select_asset("FREE")
    old_text = store.paths.inventory.read_text(encoding="utf-8")
    editor.asset_id_input.setText("FREE2")
    editor.title_input.setText("Renamed free asset")
    assert editor.save_asset() is True
    service = InventoryService(store)
    with pytest.raises(Exception):
        service.asset("FREE")
    renamed = service.asset("FREE2")
    assert renamed.title == "Renamed free asset"
    assert "## Asset FREE2" in store.paths.inventory.read_text(encoding="utf-8")
    history = service.history()
    assert any(revision.text == old_text for revision in history)
    assert "## Asset FREE\n" in old_text


def test_delete_confirmation_cancel_and_confirm(
    qapp, make_store, asset_factory
):
    store = make_store(
        (
            asset_factory("A", order=10),
            asset_factory("B", order=20),
        )
    )
    decisions = [False, True]
    workspace = InventoryWorkspace(store, confirm=lambda _message: decisions.pop(0))
    editor = workspace.asset_editor
    editor.select_asset("A")
    before = store.paths.inventory.read_bytes()

    assert editor.delete_asset("A") is False
    assert "cancel" in editor.status_label.text().lower()
    assert store.paths.inventory.read_bytes() == before
    assert len(InventoryService(store).history()) == 0
    assert _events_snapshot(store) == ()

    assert editor.delete_asset("A") is True
    service = InventoryService(store)
    assert [asset.id for asset in service.assets()] == ["B"]
    assert len(service.history()) == 1
    event = _events_snapshot(store)[-1]
    assert event.payload["action"] == "delete_asset"


def test_generation_disablement_retire_label_and_preservation(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("HIST", order=10, prompt="Keep me."),))
    add_attempt(store, "HIST", number=1)
    approval = approve_asset(store, "HIST", 1)
    export_path = store.paths.export_file("original", "HIST", ".png")
    assert export_path.is_file()
    attempt_dir = store.paths.asset_attempts_dir("original", "HIST")
    attempt_files = sorted(
        str(path.relative_to(store.root)) for path in attempt_dir.rglob("*")
        if path.is_file()
    )
    export_bytes = export_path.read_bytes()
    state_before = store.load_state("original")

    decisions = [False, True]
    workspace = InventoryWorkspace(store, confirm=lambda _message: decisions.pop(0))
    editor = workspace.asset_editor
    editor.select_asset("HIST")
    assert editor.generate_checkbox.text() == "Retire from generation"
    assert editor.generate_checkbox.isChecked() is True

    # Cancelling the destructive confirmation changes nothing.
    editor.generate_checkbox.setChecked(False)
    before = store.paths.inventory.read_bytes()
    assert editor.save_asset() is False
    assert "cancel" in editor.status_label.text().lower()
    assert store.paths.inventory.read_bytes() == before
    assert editor.generate_checkbox.isChecked() is True
    assert InventoryService(store).asset("HIST").generate is True

    # Confirmed disablement preserves definition, prompt, history, approvals, exports.
    assert editor.retire_from_generation("HIST") is True
    retired = InventoryService(store).asset("HIST")
    assert retired.generate is False
    assert retired.prompt == "Keep me."
    assert "Generate: no" in store.paths.inventory.read_text(encoding="utf-8")
    assert store.paths.state_file("original").is_file()
    state_after = store.load_state("original")
    assert state_after.assets["HIST"].approval.attempt_number == 1
    assert state_after.assets["HIST"].is_approved
    assert state_after.assets["HIST"].specification_changed is False
    assert store.paths.export_file("original", "HIST", ".png").read_bytes() == export_bytes
    assert sorted(
        str(path.relative_to(store.root)) for path in attempt_dir.rglob("*")
        if path.is_file()
    ) == attempt_files
    assert approval.attempt_number == 1
    assert editor.generate_checkbox.text() == "Retire from generation"
    assert editor.generate_checkbox.isChecked() is False


def test_group_aliases_membership_descriptions_and_delete(
    qapp, make_store, asset_factory
):
    store = make_store((asset_factory("A", order=10, groups=("character/nika",)),))
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    editor = workspace.asset_editor
    group_editor = workspace.group_editor

    # Create a group with aliases and a description.
    group_editor.group_id_input.setText("props/hero")
    group_editor.group_display_name_input.setText("Hero Props")
    group_editor.group_aliases_input.setText("hero props, hero")
    group_editor.group_description_input.setText("Props used by the hero.")
    assert group_editor.save_group() is True
    config = store.load_config()
    created = next(group for group in config.groups if group.id == "props/hero")
    assert created.display_name == "Hero Props"
    assert created.aliases == ("hero props", "hero")
    assert created.description == "Props used by the hero."
    assert any(group.id == "props" for group in config.groups)

    # Membership is edited through the asset form.
    editor.select_asset("A")
    editor.groups_input.setText("character/nika, props/hero")
    assert editor.save_asset() is True
    assert InventoryService(store).asset("A").groups == ("character/nika", "props/hero")

    # Update aliases/description without touching membership.
    group_editor.select_group("props/hero")
    assert group_editor.group_aliases_input.text() == "hero props, hero"
    group_editor.group_aliases_input.setText("hero, hero prop")
    group_editor.group_description_input.setText("Updated description.")
    assert group_editor.save_group() is True
    updated = next(
        group for group in store.load_config().groups if group.id == "props/hero"
    )
    assert updated.aliases == ("hero", "hero prop")
    assert updated.description == "Updated description."
    assert InventoryService(store).asset("A").groups == ("character/nika", "props/hero")

    # Validation failures show inline and change nothing.
    group_editor.group_id_input.setText("")
    group_editor.group_display_name_input.setText("Broken")
    assert group_editor.save_group() is False
    assert group_editor.error_label.text()

    # Deleting a group needs confirmation and preserves member assets.
    decisions = [False, True]
    workspace.confirm = lambda _message: decisions.pop(0)
    before_config = store.paths.project.read_bytes()
    before_inventory = store.paths.inventory.read_bytes()
    assert group_editor.delete_group("props/hero") is False
    assert "cancel" in group_editor.status_label.text().lower()
    assert store.paths.project.read_bytes() == before_config
    assert store.paths.inventory.read_bytes() == before_inventory

    assert group_editor.delete_group("props/hero") is True
    config = store.load_config()
    assert all(group.id != "props/hero" for group in config.groups)
    assert any(group.id == "props" for group in config.groups)
    member = InventoryService(store).asset("A")
    assert member.groups == ("character/nika",)
    assert member.title
    assert len(InventoryService(store).assets()) == 1


def test_revision_history_restore_confirmed_and_cancelled(
    qapp, make_store, asset_factory
):
    store = make_store((asset_factory("A", order=10, title="Title one", prompt="Prompt one."),))
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    editor = workspace.asset_editor
    editor.select_asset("A")
    editor.title_input.setText("Title two")
    assert editor.save_asset() is True
    editor.prompt_input.setPlainText("Prompt three.")
    assert editor.save_asset() is True
    history = InventoryService(store).history()
    assert len(history) == 2
    # history() returns newest first; oldest revision holds the original text.
    oldest = history[-1]
    assert "Title one" in oldest.text
    assert "Prompt one." in oldest.text
    assert workspace.history_model.rowCount() == 2
    revision_ids = [
        workspace.history_model.data(
            workspace.history_model.index(row, 0), Qt.ItemDataRole.DisplayRole
        )
        for row in range(2)
    ]
    assert oldest.revision_id in revision_ids

    decisions = [False, True]
    workspace.confirm = lambda _message: decisions.pop(0)
    before_inventory = store.paths.inventory.read_bytes()
    before_history = _history_snapshot(store)
    before_events = len(_events_snapshot(store))
    assert workspace.restore_revision(oldest.revision_id) is False
    assert "cancel" in workspace.status_label.text().lower()
    assert store.paths.inventory.read_bytes() == before_inventory
    assert _history_snapshot(store) == before_history
    assert len(_events_snapshot(store)) == before_events

    assert workspace.restore_revision(oldest.revision_id) is True
    service = InventoryService(store)
    restored = service.asset("A")
    assert restored.title == "Title one"
    assert restored.prompt == "Prompt one."
    assert store.paths.inventory.read_text(encoding="utf-8") == oldest.text
    assert len(service.history()) == 3
    assert _events_snapshot(store)[-1].type == "inventory.restored"
    assert editor.prompt_input.toPlainText() == "Prompt one."
    assert workspace.history_model.rowCount() == 3


def test_inventory_conflict_does_not_replace_prompt(
    qapp, make_store, asset_factory, tmp_path
):
    store = make_store(
        (
            asset_factory("A", order=10, prompt="Original prompt."),
            asset_factory("B", order=20, title="B old title"),
        )
    )
    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    editor = workspace.asset_editor
    editor.select_asset("A")
    editor.prompt_input.setPlainText("My pending prompt.")

    # Simulate an external edit to A's prompt and B's title while the GUI has
    # unsaved prompt text.  This bypasses the service, like another editor.
    service = InventoryService(store)
    external_assets = tuple(
        asset_factory("A", order=10, prompt="External prompt.")
        if asset.id == "A"
        else asset_factory("B", order=20, title="B external title")
        for asset in service.assets()
    )
    external_text = write_inventory(external_assets)
    store.paths.inventory.write_text(external_text, encoding="utf-8")
    history_after_external = _history_snapshot(store)
    events_after_external = len(_events_snapshot(store))

    assert workspace.check_for_external_changes() is True
    assert workspace.conflict_banner.isVisible() or not workspace.conflict_banner.isHidden()
    assert workspace.conflict_source == "editor"
    assert workspace.keep_mine_button.isEnabled()
    assert workspace.use_external_button.isEnabled()
    assert workspace.export_pending_button.isEnabled()
    # The pending prompt and form are not replaced by disk contents.
    assert editor.prompt_input.toPlainText() == "My pending prompt."
    assert store.paths.inventory.read_text(encoding="utf-8") == external_text
    assert _history_snapshot(store) == history_after_external
    assert len(_events_snapshot(store)) == events_after_external

    # An unrelated refresh must not wipe pending prompt text or the conflict.
    workspace.refresh()
    assert editor.prompt_input.toPlainText() == "My pending prompt."
    assert workspace.conflict_source == "editor"
    assert store.paths.inventory.read_text(encoding="utf-8") == external_text

    # Saving with the stale base hash fails as a conflict and writes nothing.
    assert editor.save_asset() is False
    assert editor.prompt_input.toPlainText() == "My pending prompt."
    assert store.paths.inventory.read_text(encoding="utf-8") == external_text
    assert _history_snapshot(store) == history_after_external
    assert len(_events_snapshot(store)) == events_after_external

    # Exporting the pending version writes a separate file and never the project.
    exported_path = tmp_path / "pending-inventory.txt"
    workspace.export_path_provider = lambda: exported_path
    workspace.export_pending_button.click()
    assert exported_path.is_file()
    exported_text = exported_path.read_text(encoding="utf-8")
    assert "My pending prompt." in exported_text
    assert "External prompt." not in exported_text
    assert store.paths.inventory.read_text(encoding="utf-8") == external_text
    assert workspace.conflict_source == "editor"

    # "Keep my edits" explicitly resolves the conflict against the observed version.
    workspace.keep_mine_button.click()
    assert workspace.conflict_source is None
    service = InventoryService(store)
    kept_a = service.asset("A")
    assert kept_a.prompt == "My pending prompt."
    # The external edit to the unrelated asset is preserved.
    assert service.asset("B").title == "B external title"
    assert len(service.history()) == 1
    assert len(_events_snapshot(store)) == events_after_external + 1

    # "Use external version" discards pending edits only when chosen explicitly.
    editor.prompt_input.setPlainText("Another pending prompt.")
    external_assets2 = tuple(
        asset_factory(asset.id, order=asset.order, title=asset.title, prompt="External prompt two.")
        if asset.id == "A"
        else asset
        for asset in service.assets()
    )
    external_text2 = write_inventory(external_assets2)
    store.paths.inventory.write_text(external_text2, encoding="utf-8")
    assert workspace.check_for_external_changes() is True
    assert editor.prompt_input.toPlainText() == "Another pending prompt."
    workspace.use_external_button.click()
    assert workspace.conflict_source is None
    assert editor.prompt_input.toPlainText() == "External prompt two."
    assert store.paths.inventory.read_text(encoding="utf-8") == external_text2


def test_read_only_gating_disables_mutators_keeps_browsing(
    qapp, make_store, asset_factory, tmp_path, add_attempt
):
    store = make_store(
        (
            asset_factory("A", order=10),
            asset_factory("B", order=20),
        )
    )
    add_attempt(store, "A", number=1)
    # Create an inventory revision so restore is available.
    service = InventoryService(store)
    workspace = InventoryWorkspace(
        store,
        mutation_gate=MutationGate(),
        templates_dir=tmp_path / "templates",
        confirm=lambda _message: True,
    )
    workspace.select_asset("A")
    editor = workspace.asset_editor
    editor.select_asset("A")
    templates = workspace.template_picker
    templates.template_name_input.setText("Gate Template")
    assert templates.save_current_project_as_template() is not None
    workspace.refresh()
    raw = workspace.raw_editor

    # Also create a visible revision by saving an edit in a separate workspace.
    editor.title_input.setText("Changed title")
    assert editor.save_asset() is True
    assert workspace.history_model.rowCount() >= 1

    mutating_controls = [
        editor.new_button,
        editor.duplicate_button,
        editor.save_button,
        editor.delete_button,
        editor.retire_from_generation_button,
        editor.title_input,
        editor.prompt_input,
        editor.groups_input,
        editor.extensions_table,
        editor.group_editor.save_group_button,
        editor.group_editor.delete_group_button,
        editor.group_editor.group_id_input,
        workspace.move_up_button,
        workspace.move_down_button,
        raw.save_button,
        raw.text_edit,
        workspace.restore_button,
        workspace.template_picker.save_template_button,
        workspace.template_picker.instantiate_button,
        workspace.template_picker.project_name_input,
        workspace.template_picker.project_directory_input,
        workspace.template_picker.template_name_input,
    ]
    gate = workspace.mutation_gate
    assert gate.can_mutate
    assert all(control.isEnabled() for control in mutating_controls), [
        control.objectName() for control in mutating_controls if not control.isEnabled()
    ]
    browsing_controls = [
        workspace.filter_input,
        workspace.asset_table,
        raw.format_help_view,
        raw.copy_help_button,
        raw.export_canonical_button,
        raw.diagnostics_table,
        workspace.dependencies.tree_view,
        workspace.dependencies.diagnostics_table,
        workspace.history_table,
        workspace.templates_list_widget,
        workspace.copy_format_help_button,
        workspace.export_canonical_button,
    ]
    assert all(control.isEnabled() for control in browsing_controls)

    gate.set_read_only(True, "Open read-only in another window")
    assert gate.read_only
    assert all(not control.isEnabled() for control in mutating_controls)
    assert all(control.isEnabled() for control in browsing_controls)
    assert "read-only" in workspace.read_only_banner.text().lower()
    assert "Open read-only in another window" in workspace.read_only_banner.text()

    before_inventory = store.paths.inventory.read_bytes()
    before_history = _history_snapshot(store)
    assert editor.save_asset() is False
    assert raw.save() is False
    assert editor.delete_asset("B") is False
    assert workspace.restore_revision(
        InventoryService(store).history()[0].revision_id
    ) is False
    assert workspace.template_picker.save_current_project_as_template("Blocked") is None
    assert workspace.template_picker.instantiate_template(
        "Gate Template",
        tmp_path / "Blocked.assetgen",
        "Blocked",
    ) is None
    assert store.paths.inventory.read_bytes() == before_inventory
    assert _history_snapshot(store) == before_history
    assert not (tmp_path / "Blocked.assetgen").exists()

    gate.set_read_only(False)
    assert all(control.isEnabled() for control in mutating_controls)

    # A read-only store also disables mutators while browsing remains available.
    read_only_store = ProjectStore.open(store.root, writable=False)
    try:
        ws2 = InventoryWorkspace(
            read_only_store, templates_dir=tmp_path / "templates2", confirm=lambda _m: True
        )
        assert not ws2.asset_editor.save_button.isEnabled()
        assert ws2.filter_input.isEnabled()
        assert ws2.asset_table.isEnabled()
        assert "read-only" in ws2.read_only_banner.text().lower()
        assert ws2.asset_editor.save_asset() is False
    finally:
        read_only_store.close()


def test_ui_routes_create_raw_replace_and_blockers_through_public_api(
    qapp, make_store, asset_factory, add_attempt, monkeypatch
):
    from dataclasses import replace

    store = make_store(
        (
            asset_factory("A", order=10),
            asset_factory("B", order=20, references=("A",)),
        )
    )
    add_attempt(store, "A", number=1)
    calls: list[tuple] = []
    original_history = InventoryService.has_production_history
    original_blocker = InventoryService.production_blocker
    original_create = InventoryService.create_asset
    original_replace = InventoryService.replace_inventory

    def spy_history(self, asset_id):
        calls.append(("history", asset_id))
        return original_history(self, asset_id)

    def spy_blocker(self, asset_id):
        calls.append(("blocker", asset_id))
        return original_blocker(self, asset_id)

    def spy_create(self, asset, expected_hash, *, actor=None):
        calls.append(("create", asset.id))
        return original_create(self, asset, expected_hash, actor=actor)

    def spy_replace(self, text, expected_hash, *, actor=None):
        calls.append(("replace", len(text)))
        return original_replace(self, text, expected_hash, actor=actor)

    monkeypatch.setattr(InventoryService, "has_production_history", spy_history)
    monkeypatch.setattr(InventoryService, "production_blocker", spy_blocker)
    monkeypatch.setattr(InventoryService, "create_asset", spy_create)
    monkeypatch.setattr(InventoryService, "replace_inventory", spy_replace)

    workspace = InventoryWorkspace(store, confirm=lambda _message: True)
    editor = workspace.asset_editor
    editor.select_asset("A")
    assert any(call[:2] == ("history", "A") for call in calls)

    # Blocked deletion goes through the public production_blocker API.
    assert editor.delete_asset("A") is False
    assert any(call[:2] == ("blocker", "A") for call in calls)
    assert "cannot delete" in editor.error_label.text()

    # Structured creation uses the public create_asset API.
    editor.create_asset(asset_factory("NEW-1", order=30))
    assert any(call[:2] == ("create", "NEW-1") for call in calls)
    assert InventoryService(store).asset("NEW-1").order == 30

    # Raw save uses the public replace_inventory API.
    assets = list(InventoryService(store).assets())
    updated = tuple(
        replace(asset, prompt="Raw public API prompt.")
        if asset.id == "A"
        else asset
        for asset in assets
    )
    workspace.raw_editor.text_edit.setPlainText(write_inventory(updated))
    assert workspace.raw_editor.save() is True
    assert any(call[0] == "replace" for call in calls)
    assert InventoryService(store).asset("A").prompt == "Raw public API prompt."
