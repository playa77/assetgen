"""Tests for portable template listing, saving, and instantiation UI."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from assetgen.domain.models import GroupDefinition
from assetgen.formats.inventory import parse_inventory
from assetgen.project.inventory import InventoryService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.project.templates import TemplateService
from assetgen.project.working import WorkingRepository
from assetgen.ui.controllers import MutationGate
from assetgen.ui.inventory import InventoryWorkspace, TemplatePicker


def _template_files(template_root: Path) -> list[str]:
    return sorted(
        path.relative_to(template_root).as_posix()
        for path in template_root.rglob("*")
        if path.is_file()
    )


def _prepare_template(store: ProjectStore, templates_dir: Path, name: str = "Portable"):
    picker = TemplatePicker(store, templates_dir=templates_dir, confirm=lambda _m: True)
    return picker, picker.save_current_project_as_template(name)


def test_template_picker_saves_portable_template_without_production_data(
    qapp, make_store, asset_factory, tmp_path, add_attempt, approve_asset
):
    store = make_store(
        (
            asset_factory(
                "A",
                order=10,
                groups=("character/nika",),
                prompt="Inventory prompt.",
                extensions={"X-owner": "art"},
            ),
            asset_factory("B", order=20),
        ),
        groups_=(
            GroupDefinition(
                id="character/nika",
                display_name="Nika",
                aliases=("Nika Voss", "NIKA"),
                description="Nika assets.",
            ),
        ),
    )
    # Add production data that must never leak into a template.
    add_attempt(store, "A", number=1)
    approve_asset(store, "A", 1)
    WorkingRepository(store).save_prompt_override("original", "A", "Working override secret.")
    service = InventoryService(store)
    service.update_asset(
        replace(service.asset("A"), title="Edited title"),
        expected_hash=store.inventory_hash(),
    )
    # Add an external root to app settings and a non-portable adapter snippet.
    settings = AppSettings.load(tmp_path / "config" / "settings.json")
    settings.set_external_root(store.load_config().project_uuid, "exitwound", str(tmp_path / "external"))
    settings.save()
    config = store.load_config()
    store.save_config(
        replace(
            config,
            export_adapters={
                "exitwound": {
                    "type": "exitwound",
                    "external_root": str(tmp_path / "external"),
                    "api_key": "sk-should-not-leak",
                    "repository_hint": "exitwound",
                }
            },
        )
    )

    workspace = InventoryWorkspace(
        store,
        settings=settings,
        templates_dir=tmp_path / "templates",
        confirm=lambda _message: True,
    )
    picker = workspace.template_picker
    assert picker.templates_dir == tmp_path / "templates"
    picker.template_name_input.setText("Portable")
    assert picker.save_template_button.isEnabled()
    picker.save_template_button.click()
    assert picker.error_label.isHidden() or picker.error_label.text() == ""
    entries = picker.templates()
    assert len(entries) == 1
    entry = entries[0]
    assert entry.valid is True
    assert entry.name == "Portable"
    template_root = entry.path
    assert template_root.parent == tmp_path / "templates"
    assert template_root.name.endswith(".assetgen-template")
    assert _template_files(template_root) == [
        "inventory.txt",
        "project.json",
        "template.json",
    ]
    manifest = json.loads((template_root / "template.json").read_text(encoding="utf-8"))
    assert manifest == {"format_version": 1, "name": "Portable"}
    project_data = json.loads((template_root / "project.json").read_text(encoding="utf-8"))
    assert project_data["project_uuid"] == "00000000-0000-0000-0000-000000000000"
    assert project_data["active_set"] == "original"
    assert project_data["name"] == "Portable"
    assert project_data["groups"] == [
        {
            "id": "character/nika",
            "display_name": "Nika",
            "aliases": ["Nika Voss", "NIKA"],
            "description": "Nika assets.",
        }
    ]
    template_inventory = (template_root / "inventory.txt").read_text(encoding="utf-8")
    assert "Edited title" in template_inventory
    assert "Working override secret." not in template_inventory
    every_file = "\n".join(
        path.read_text(encoding="utf-8")
        for path in template_root.rglob("*")
        if path.is_file()
    )
    source_uuid = store.load_config().project_uuid
    assert source_uuid not in every_file
    assert "sk-should-not-leak" not in every_file
    assert str(tmp_path) not in every_file
    assert "Working override secret." not in every_file
    assert not (template_root / "sets").exists()
    assert not (template_root / "history").exists()
    assert not (template_root / "events.jsonl").exists()

    # Saving over an existing template refuses and leaves it byte-for-byte intact.
    existing_bytes = {
        name: (template_root / name).read_bytes()
        for name in ("template.json", "project.json", "inventory.txt")
    }
    assert picker.save_current_project_as_template("Portable") is None
    assert picker.error_label.text()
    assert "exist" in picker.error_label.text().lower() or "non-empty" in picker.error_label.text().lower()
    for name, data in existing_bytes.items():
        assert (template_root / name).read_bytes() == data
    assert len(picker.templates()) == 1

    # A second distinct template saves separately.
    second = picker.save_current_project_as_template("Second Template")
    assert second is not None
    assert second != template_root
    assert len(picker.templates()) == 2
    assert {entry.name for entry in picker.templates()} == {"Portable", "Second Template"}

    # An invalid template directory is listed with a validation error but does
    # not crash the picker.
    bad = tmp_path / "templates" / "Broken.assetgen-template"
    bad.mkdir()
    (bad / "template.json").write_text('{"format_version": 99, "name": "Broken"}', encoding="utf-8")
    entries = picker.refresh()
    broken = next(entry for entry in entries if entry.path == bad)
    assert broken.valid is False
    assert broken.error
    assert picker.instantiate_template(bad, tmp_path / "BrokenProject.assetgen", "Broken") is None
    assert picker.error_label.text()
    assert not (tmp_path / "BrokenProject.assetgen").exists()


def test_template_instantiate_creates_new_uuid_and_empty_set_without_production_data(
    qapp, make_store, asset_factory, tmp_path, add_attempt, approve_asset
):
    store = make_store(
        (
            asset_factory("A", order=10, groups=("character/nika",), prompt="Prompt A."),
            asset_factory("B", order=20),
        ),
        groups_=(
            GroupDefinition(
                id="character/nika",
                display_name="Nika",
                aliases=("Nika Voss",),
                description="Nika assets.",
            ),
        ),
    )
    add_attempt(store, "A", number=1)
    approve_asset(store, "A", 1)
    WorkingRepository(store).save_prompt_override("original", "A", "Override.")
    service = InventoryService(store)
    service.update_asset(
        replace(service.asset("A"), title="Updated A"),
        expected_hash=store.inventory_hash(),
    )
    source_config = store.load_config()
    templates_dir = tmp_path / "templates"
    picker, template_root = _prepare_template(store, templates_dir, "Portable")
    assert template_root is not None
    entries = picker.templates()
    entry = entries[0]
    assert entry.valid is True

    # Listing/loading the template exposes its name and path.
    assert picker.select_template("Portable") is entry
    assert "Portable" in picker.template_details_label.text()

    destination = tmp_path / "NewProject.assetgen"
    new_store = picker.instantiate_template(template_root, destination, "New Project")
    assert new_store is not None
    try:
        new_config = new_store.load_config()
        assert new_config.project_uuid != source_config.project_uuid
        assert new_config.name == "New Project"
        assert new_config.active_set == "original"
        assert new_config.groups == source_config.groups
        original_set = new_store.paths.set_dir("original")
        assert original_set.is_dir()
        assert new_store.paths.set_metadata("original").is_file()
        assert new_store.paths.state_file("original").is_file()
        assert list(new_store.paths.prompts_dir("original").iterdir()) == []
        assert list(new_store.paths.attempts_dir("original").iterdir()) == []
        assert list(new_store.paths.exports_dir("original").iterdir()) == []
        history_dir = new_store.paths.inventory_history
        assert not history_dir.exists() or list(history_dir.iterdir()) == []
        assert new_store.events.read() == ()
        assert not (new_store.root / "integration.json").exists()
        source_inventory = (template_root / "inventory.txt").read_text(encoding="utf-8")
        assert new_store.paths.inventory.read_text(encoding="utf-8") == source_inventory
        result = parse_inventory(
            new_store.paths.inventory.read_text(encoding="utf-8"),
            groups=new_config.groups,
        )
        assert result.diagnostics == ()
        assert [asset.id for asset in result.assets] == ["A", "B"]
        assert result.assets[0].title == "Updated A"
        assert result.assets[0].prompt == "Prompt A."
        # No production data or secrets were carried over.
        every_file = "\n".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in new_store.root.rglob("*")
            if path.is_file() and path.name != ".lock"
        )
        assert "Override." not in every_file
        assert "Generation prompt" not in every_file
    finally:
        new_store.close()
        picker.last_instantiated_store = None

    # Existing non-empty project destination is never overwritten silently.
    occupied = tmp_path / "Occupied.assetgen"
    occupied.mkdir()
    marker = occupied / "keep.txt"
    marker.write_text("do not overwrite", encoding="utf-8")
    assert picker.instantiate_template(template_root, occupied, "Occupied") is None
    assert picker.error_label.text()
    assert marker.read_text(encoding="utf-8") == "do not overwrite"
    assert sorted(path.name for path in occupied.iterdir()) == ["keep.txt"]

    # UI field-driven instantiation creates a project too.
    picker.project_name_input.setText("From Fields")
    picker.project_directory_input.setText(str(tmp_path / "FromFields.assetgen"))
    picker.select_template("Portable")
    picker.instantiate_button.click()
    created = picker.last_instantiated_store
    assert created is not None
    try:
        assert created.load_config().name == "From Fields"
        assert created.load_config().project_uuid != source_config.project_uuid
    finally:
        created.close()
        picker.last_instantiated_store = None


def test_template_picker_marks_nonportable_policy_invalid(
    qapp, make_store, asset_factory, tmp_path
):
    store = make_store((asset_factory("A", order=10),))
    templates_dir = tmp_path / "templates"
    picker, template_root = _prepare_template(store, templates_dir, "Portable")
    assert template_root is not None
    project_path = template_root / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project["reference_count_policy"] = {"api_key": "must-not-travel"}
    project_path.write_text(json.dumps(project) + "\n", encoding="utf-8")

    entries = picker.refresh()
    entry = entries[0]

    assert entry.valid is False
    assert "portable" in (entry.error or "")
    destination = tmp_path / "Rejected.assetgen"
    assert picker.instantiate_template(template_root, destination, "Rejected") is None
    assert not destination.exists()


def test_template_defaults_settings_path_and_read_only_gating(
    qapp, make_store, asset_factory, tmp_path
):
    store = make_store((asset_factory("A", order=10),))
    settings = AppSettings.load(tmp_path / "config" / "settings.json")
    picker = TemplatePicker(store, settings=settings, confirm=lambda _m: True)
    assert picker.templates_dir == tmp_path / "config" / "templates"

    # Explicit templates directory overrides the settings default.
    explicit = TemplatePicker(
        store, templates_dir=tmp_path / "explicit", confirm=lambda _m: True
    )
    assert explicit.templates_dir == tmp_path / "explicit"

    template_root = explicit.save_current_project_as_template("Gate Template")
    assert template_root is not None
    assert explicit.templates()[0].name == "Gate Template"

    gate = MutationGate()
    picker2 = TemplatePicker(
        store,
        mutation_gate=gate,
        templates_dir=tmp_path / "gated",
        confirm=lambda _m: True,
    )
    # Save one template while writable so instantiate has an entry to inspect.
    saved = picker2.save_current_project_as_template("Gated Template")
    assert saved is not None
    picker2.refresh()
    assert picker2.save_template_button.isEnabled()
    assert picker2.instantiate_button.isEnabled()
    assert picker2.templates_list_widget.isEnabled()

    gate.set_read_only(True, "Second window owns the project")
    assert not picker2.save_template_button.isEnabled()
    assert not picker2.instantiate_button.isEnabled()
    assert picker2.templates_list_widget.isEnabled()
    assert picker2.refresh_templates_button.isEnabled()
    assert picker2.project_name_input.isEnabled() is False
    assert picker2.save_current_project_as_template("Blocked") is None
    assert picker2.error_label.text()
    assert picker2.instantiate_template(
        saved, tmp_path / "Blocked.assetgen", "Blocked"
    ) is None
    assert not (tmp_path / "Blocked.assetgen").exists()
    assert len(picker2.templates()) == 1

    gate.set_read_only(False)
    assert picker2.save_template_button.isEnabled()
    assert picker2.instantiate_button.isEnabled()

    # Workspace integration exposes the template picker and lists templates.
    workspace = InventoryWorkspace(
        store,
        settings=settings,
        templates_dir=tmp_path / "workspace-templates",
        confirm=lambda _m: True,
    )
    assert workspace.template_picker is not None
    assert workspace.templates_list_widget is workspace.template_picker.templates_list_widget
    assert workspace.template_picker.save_current_project_as_template("Workspace") is not None
    assert any(entry.name == "Workspace" for entry in workspace.template_picker.templates())


def test_template_rename_delete_and_invalid_inventory_listing(
    qapp, make_store, asset_factory, tmp_path
):
    store = make_store((asset_factory("A", order=10),))
    templates_dir = tmp_path / "templates"
    picker, template_root = _prepare_template(store, templates_dir, "Portable")
    assert template_root is not None
    assert picker.select_template("Portable") is not None

    # Rename updates the directory and manifest without touching the project.
    project_before = store.paths.project.read_bytes()
    inventory_before = store.paths.inventory.read_bytes()
    renamed_path = picker.rename_template("Portable", "Renamed Template")
    assert renamed_path is not None
    assert renamed_path != template_root
    assert renamed_path.is_dir()
    assert not template_root.exists()
    manifest = json.loads((renamed_path / "template.json").read_text(encoding="utf-8"))
    assert manifest == {"format_version": 1, "name": "Renamed Template"}
    assert [entry.name for entry in picker.templates()] == ["Renamed Template"]
    assert store.paths.project.read_bytes() == project_before
    assert store.paths.inventory.read_bytes() == inventory_before

    # Renaming onto an existing template refuses without overwriting.
    second = picker.save_current_project_as_template("Second")
    assert second is not None
    second_bytes = (second / "template.json").read_bytes()
    assert picker.rename_template("Renamed Template", "Second") is None
    assert picker.error_label.text()
    assert (second / "template.json").read_bytes() == second_bytes
    assert (renamed_path / "inventory.txt").is_file()

    # Delete requires explicit confirmation; cancellation keeps the template.
    assert picker.delete_template("Second", confirmed=False) is False
    assert second.is_dir()
    assert "cancel" in picker.status_label.text().lower()
    assert picker.delete_template("Second", confirmed=True) is True
    assert not second.exists()
    assert [entry.name for entry in picker.templates()] == ["Renamed Template"]

    # A template with a valid manifest but invalid inventory is listed invalid
    # and cannot be instantiated.
    bad_inventory = templates_dir / "bad-inventory.assetgen-template"
    bad_inventory.mkdir()
    for name in ("template.json", "project.json", "inventory.txt"):
        (bad_inventory / name).write_bytes((renamed_path / name).read_bytes())
    (bad_inventory / "template.json").write_text(
        '{"format_version": 1, "name": "Bad Inventory"}', encoding="utf-8"
    )
    (bad_inventory / "inventory.txt").write_text(
        "# AssetGen Inventory 1\n\n## Asset A\nTitle: Broken\n", encoding="utf-8"
    )
    entries = picker.refresh()
    broken = next(entry for entry in entries if entry.path == bad_inventory)
    assert broken.valid is False
    assert broken.error
    assert picker.instantiate_template(
        bad_inventory, tmp_path / "BrokenInventoryProject.assetgen", "Broken"
    ) is None
    assert picker.error_label.text()
    assert not (tmp_path / "BrokenInventoryProject.assetgen").exists()


def test_template_rename_rejects_outside_paths_and_invalid_directories(
    qapp, make_store, asset_factory, tmp_path
):
    from assetgen.ui.inventory import TemplateEntry

    store = make_store((asset_factory("A", order=10),))
    templates_dir = tmp_path / "templates"
    picker, template_root = _prepare_template(store, templates_dir, "Portable")
    assert template_root is not None

    # A valid rename still works.
    renamed = picker.rename_template("Portable", "Renamed")
    assert renamed is not None
    assert renamed.is_dir()
    assert not template_root.exists()
    assert [entry.name for entry in picker.templates()] == ["Renamed"]

    # A template-shaped directory outside the configured templates directory
    # must never be moved into it or have template.json written into it.
    outside = tmp_path / "outside.assetgen-template"
    outside.mkdir()
    for filename in ("template.json", "project.json", "inventory.txt"):
        (outside / filename).write_bytes((renamed / filename).read_bytes())
    (outside / "template.json").write_text(
        '{"format_version": 1, "name": "Outside"}', encoding="utf-8"
    )
    before = {path.name: path.read_bytes() for path in outside.iterdir()}
    assert picker.rename_template(outside, "Moved Outside") is None
    assert picker.error_label.text()
    assert outside.is_dir()
    assert {path.name: path.read_bytes() for path in outside.iterdir()} == before
    assert not (templates_dir / "moved-outside.assetgen-template").exists()

    assert picker.rename_template(str(outside), "Moved Outside") is None
    synthetic = TemplateEntry(
        path=outside,
        name="Outside",
        manifest=None,
        valid=True,
    )
    assert picker.rename_template(synthetic, "Moved Outside") is None
    assert outside.is_dir()
    assert not (templates_dir / "moved-outside.assetgen-template").exists()
    assert picker.delete_template(outside, confirmed=True) is False
    assert outside.is_dir()

    # An invalid template directory inside the templates directory is not
    # renamed or overwritten; it is listed invalid and left untouched.
    invalid = templates_dir / "broken-copy.assetgen-template"
    invalid.mkdir()
    (invalid / "template.json").write_text(
        '{"format_version": 1, "name": "Broken"}', encoding="utf-8"
    )
    invalid_before = (invalid / "template.json").read_bytes()
    assert picker.rename_template(invalid, "Fixed Broken") is None
    assert picker.error_label.text()
    assert invalid.is_dir()
    assert (invalid / "template.json").read_bytes() == invalid_before
    assert not (templates_dir / "fixed-broken.assetgen-template").exists()
