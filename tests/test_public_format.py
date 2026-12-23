"""Executable checks for the public authoring example and its CLI workflow."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from assetgen.cli import main
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.project.templates import TemplateService

EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "minimal.assetgen-template"
)


def test_shipped_example_contains_exact_files_and_loads_canonically():
    entries = sorted(path.name for path in EXAMPLE.iterdir())
    assert entries == ["inventory.txt", "project.json", "template.json"]
    for name in entries:
        assert (EXAMPLE / name).is_file()
        assert not (EXAMPLE / name).is_symlink()

    definition = TemplateService.load(EXAMPLE)

    assert [asset.id for asset in definition.assets] == ["REF-CHAR", "CHAR-IDLE"]
    assert definition.inventory_text == (EXAMPLE / "inventory.txt").read_text(
        encoding="utf-8"
    )


def test_shipped_example_validates_and_creates_fresh_project(tmp_path, capsys):
    destination = tmp_path / "Example.assetgen"

    validate_code = main(["validate", str(EXAMPLE)])
    create_code = main(["create", str(EXAMPLE), str(destination)])

    captured = capsys.readouterr()
    assert validate_code == 0
    assert create_code == 0
    assert "Valid template 'Example Game Assets': 2 assets, 1 group" in captured.out
    assert "Created project 'Example Game Assets'" in captured.out
    assert captured.err == ""

    store = ProjectStore.open(destination, writable=True)
    try:
        config = store.load_config()
        assert config.name == "Example Game Assets"
        assert str(UUID(config.project_uuid)) == config.project_uuid
        assert config.project_uuid != "00000000-0000-0000-0000-000000000000"
        assert config.active_set == "original"
        assert [group.id for group in config.groups] == ["character"]
        assert store.load_state("original").assets == {}
        assert store.events.read() == ()
        assert [asset.id for asset in InventoryService(store).assets()] == [
            "REF-CHAR",
            "CHAR-IDLE",
        ]
    finally:
        store.close()
