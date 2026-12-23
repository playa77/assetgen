"""Tests for the AssetGen command-line interface."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from assetgen.cli import main
from assetgen.project.store import ProjectStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "inventory"
BASIC = FIXTURES / "basic.txt"
INVALID = FIXTURES / "invalid"

VALID_ASSET = """# AssetGen Inventory 1

## Asset A-1
Title: Test asset
Kind: sprite
Groups: character/nika
Order: 10
Generate: yes
References:
Size: 100x100
Aspect: 1:1
Alpha: opaque
Format: png
Destination: a/test.png
Prompt:
```text
Draw it.
```
"""


def write_project(
    directory: Path,
    *,
    groups: list[dict] | None = None,
    inventory: str = VALID_ASSET,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "inventory.txt").write_text(inventory, encoding="utf-8")
    data = {
        "format_version": 1,
        "project_id": "00000000-0000-4000-8000-000000000000",
        "display_name": "Demo",
        "active_set": "original",
        "groups": (
            [{"id": "character/nika", "display_name": "Nika", "aliases": [], "description": ""}]
            if groups is None
            else groups
        ),
    }
    (directory / "project.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return directory


def write_template(directory: Path) -> Path:
    directory.mkdir(parents=True)
    manifest = {"format_version": 1, "name": "Portable Demo"}
    project = {
        "format_version": 1,
        "project_uuid": "00000000-0000-0000-0000-000000000000",
        "name": "Portable Demo",
        "active_set": "original",
        "groups": [
            {
                "id": "character/nika",
                "display_name": "Nika",
                "aliases": [],
                "description": "Protagonist assets.",
            }
        ],
        "reference_count_policy": {},
        "validation_capabilities": {},
        "export_adapters": {},
    }
    (directory / "template.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    (directory / "project.json").write_text(
        json.dumps(project, indent=2) + "\n", encoding="utf-8"
    )
    (directory / "inventory.txt").write_text(VALID_ASSET, encoding="utf-8")
    return directory


def assert_created_project_name(root: Path, expected_name: str) -> None:
    # Opening for writing proves the CLI released the new project's writer lock.
    store = ProjectStore.open(root, writable=True)
    try:
        assert store.load_config().name == expected_name
    finally:
        store.close()


def test_cli_validates_standalone_fixture_with_deferred_groups(capsys):
    exit_code = main(["validate", str(BASIC)])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "2 assets" in captured.out
    assert "group-existence validation deferred" in captured.out.lower()


def test_cli_standalone_uses_sibling_project_json_when_present(tmp_path, capsys):
    (tmp_path / "project.json").write_text(
        json.dumps({"groups": [{"id": "character/nika", "display_name": "Nika"}]}),
        encoding="utf-8",
    )
    inventory = tmp_path / "inventory.txt"
    inventory.write_text(VALID_ASSET, encoding="utf-8")
    exit_code = main(["validate", str(inventory)])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "1 asset" in captured.out
    assert "deferred" not in captured.out.lower()


def test_cli_sibling_project_json_enforces_group_definitions(tmp_path, capsys):
    (tmp_path / "project.json").write_text(
        json.dumps({"groups": [{"id": "character/other", "display_name": "Other"}]}),
        encoding="utf-8",
    )
    inventory = tmp_path / "inventory.txt"
    inventory.write_text(VALID_ASSET, encoding="utf-8")
    exit_code = main(["validate", str(inventory)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "unknown_group" in captured.out


def test_cli_validates_project_directory_and_supplies_group_definitions(tmp_path, capsys):
    project = write_project(tmp_path / "Demo.assetgen")
    exit_code = main(["validate", str(project)])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "1 asset" in captured.out
    assert "deferred" not in captured.out.lower()


def test_cli_project_directory_reports_unknown_group(tmp_path, capsys):
    project = write_project(tmp_path / "Demo.assetgen", groups=[])
    exit_code = main(["validate", str(project)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "unknown_group" in captured.out
    assert "character/nika" in captured.out


def test_cli_returns_one_and_prints_located_diagnostic_details(capsys):
    exit_code = main(["validate", str(INVALID / "duplicate_id.txt")])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "duplicate_asset_id" in captured.out
    assert "line " in captured.out
    assert "asset A-1" in captured.out
    assert "field ID" in captured.out
    assert "diagnostic" in captured.out.lower()


def test_cli_returns_two_for_missing_path(tmp_path, capsys):
    exit_code = main(["validate", str(tmp_path / "missing.txt")])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    assert captured.err


def test_cli_returns_two_for_directory_without_inventory(tmp_path, capsys):
    exit_code = main(["validate", str(tmp_path)])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    assert captured.err


def test_cli_returns_two_for_malformed_project_json(tmp_path, capsys):
    inventory = tmp_path / "inventory.txt"
    inventory.write_text(VALID_ASSET, encoding="utf-8")
    (tmp_path / "project.json").write_text("{not json", encoding="utf-8")
    exit_code = main(["validate", str(inventory)])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    assert "project.json" in captured.err


def test_cli_returns_two_for_undecodable_inventory(tmp_path, capsys):
    inventory = tmp_path / "inventory.txt"
    inventory.write_bytes(b"\xff\xfe\x00bad")
    exit_code = main(["validate", str(inventory)])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    assert captured.err


def test_cli_validates_complete_template_directory(tmp_path, capsys):
    template = write_template(tmp_path / "Demo.assetgen-template")

    exit_code = main(["validate", str(template)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Valid template 'Portable Demo': 1 asset, 1 group" in captured.out
    assert captured.err == ""


def test_cli_rejects_malformed_template_project_config(tmp_path, capsys):
    template = write_template(tmp_path / "Demo.assetgen-template")
    project_path = template / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project["unexpected"] = True
    project_path.write_text(json.dumps(project) + "\n", encoding="utf-8")

    exit_code = main(["validate", str(template)])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert captured.out == ""
    assert "cannot validate template" in captured.err
    assert "unknown fields" in captured.err


def test_cli_creates_from_inventory_with_default_name_and_releases_lock(tmp_path, capsys):
    source = tmp_path / "authored.txt"
    source.write_text(VALID_ASSET, encoding="utf-8")
    destination = tmp_path / "Created.assetgen"

    exit_code = main(["create", str(source), str(destination)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Created project 'Created'" in captured.out
    assert "1 asset" in captured.out
    assert_created_project_name(destination, "Created")
    store = ProjectStore.open(destination, writable=False)
    try:
        assert [group.id for group in store.load_config().groups] == ["character/nika"]
        assert store.load_state("original").assets == {}
    finally:
        store.close()


def test_cli_creates_from_template_with_default_and_explicit_names(tmp_path, capsys):
    template = write_template(tmp_path / "Demo.assetgen-template")
    default_destination = tmp_path / "Default.assetgen"
    renamed_destination = tmp_path / "Renamed.assetgen"

    default_code = main(["create", str(template), str(default_destination)])
    renamed_code = main(
        [
            "create",
            str(template),
            str(renamed_destination),
            "--name",
            "Explicit Name",
        ]
    )

    captured = capsys.readouterr()
    assert default_code == 0
    assert renamed_code == 0
    assert "Created project 'Portable Demo'" in captured.out
    assert "Created project 'Explicit Name'" in captured.out
    assert_created_project_name(default_destination, "Portable Demo")
    assert_created_project_name(renamed_destination, "Explicit Name")


def test_cli_create_prints_inventory_diagnostics_and_creates_nothing(tmp_path, capsys):
    source = tmp_path / "invalid.txt"
    source.write_text(VALID_ASSET.replace("Order: 10", "Order: nope"), encoding="utf-8")
    destination = tmp_path / "Invalid.assetgen"

    exit_code = main(["create", str(source), str(destination)])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "line 7" in captured.out
    assert "asset A-1" in captured.out
    assert "field Order" in captured.out
    assert "invalid_order" in captured.out
    assert not destination.exists()


def test_cli_create_refuses_to_modify_occupied_destination(tmp_path, capsys):
    source = tmp_path / "authored.txt"
    source.write_text(VALID_ASSET, encoding="utf-8")
    destination = tmp_path / "Occupied.assetgen"
    destination.mkdir()
    keep = destination / "keep.txt"
    keep.write_bytes(b"unchanged")

    exit_code = main(["create", str(source), str(destination)])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "cannot create project" in captured.err
    assert keep.read_bytes() == b"unchanged"
    assert sorted(path.name for path in destination.iterdir()) == ["keep.txt"]


def test_python_module_entrypoint_validates_inventory():
    result = subprocess.run(
        [sys.executable, "-m", "assetgen", "validate", str(BASIC)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "2 assets" in result.stdout


def test_console_script_is_installed_and_validates_inventory():
    script = Path(sys.executable).parent / "assetgen"
    assert script.exists()
    result = subprocess.run(
        [str(script), "validate", str(BASIC)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "2 assets" in result.stdout
