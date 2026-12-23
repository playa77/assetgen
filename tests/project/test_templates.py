"""Tests for portable project template saving and instantiation."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.models import Alpha, AssetDefinition, GroupDefinition, ImageFormat, OutputSpec
from assetgen.domain.project import AssetApproval, AssetState, AssetStatus, Event, SetState
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.project import ProjectStore, TemplateDefinition
from assetgen.project.templates import TemplateService


TIMESTAMP = "2026-12-15T12:00:00.000000Z"
_SECRET_SAMPLE = "provider-credential-sample-42"


def make_asset(asset_id: str, order: int, *, prompt: str = "Prompt.") -> AssetDefinition:
    return AssetDefinition(
        id=asset_id,
        title=f"{asset_id} title",
        kind="sprite",
        order=order,
        generate=True,
        output=OutputSpec(
            size=(100, 100),
            aspect=(1, 1),
            alpha=Alpha.OPAQUE,
            format=ImageFormat.PNG,
            destination=f"a/{asset_id}.png",
        ),
        prompt=prompt,
    )


def build_source(root: Path) -> ProjectStore:
    store = ProjectStore.create(root, "Source Project")
    groups = (
        GroupDefinition(
            id="character/nika",
            display_name="Nika",
            aliases=("Nika Voss", "NIKA"),
            description="Protagonist.",
        ),
    )
    config = replace(
        store.load_config(),
        groups=groups,
        reference_count_policy={"max_references": 3},
        validation_capabilities={"exit_wound_sprite": {"enabled": True, "checks": ["reach"]}},
        export_adapters={
            "exitwound": {
                "type": "exitwound",
                "target": "exitwound",
                "options": {
                    "dry_run": True,
                    "repository_root": "/home/daniel/private/exitwound",
                    "api_key": _SECRET_SAMPLE,
                    "relative_hint": "game/assets",
                },
            }
        },
        active_set="alternate",
    )
    store.save_config(config)
    assets = (
        make_asset("REF-PC", 10, prompt="Reference prompt."),
        make_asset("CH-NI", 20, prompt="Sprite prompt."),
    )
    store.paths.inventory.write_text(write_inventory(assets), encoding="utf-8")

    # Production data that must never be copied into a template.
    store.save_state(
        "original",
        SetState(
            set_id="original",
            assets={
                "REF-PC": AssetState(
                    status=AssetStatus.APPROVED,
                    approval=AssetApproval(
                        attempt_number=1,
                        master_sha256="a" * 64,
                        export_path="sets/original/exports/REF-PC.png",
                        export_sha256="b" * 64,
                        model="test/model",
                        specification_revision="c" * 64,
                        actor="operator",
                        timestamp=TIMESTAMP,
                    ),
                )
            },
        ),
    )
    attempt = store.paths.attempt_dir("original", "REF-PC", 1)
    attempt.mkdir(parents=True)
    (attempt / "attempt.json").write_text('{"attempt": 1, "marker": "attempt-secret"}', encoding="utf-8")
    (attempt / "prompt.txt").write_text("Attempt prompt marker.", encoding="utf-8")
    store.paths.export_file("original", "REF-PC").write_bytes(b"production-export-bytes")
    store.paths.prompt_file("original", "REF-PC").write_text("Working override marker.", encoding="utf-8")
    store.events.append(
        Event(
            id="evt-production",
            type="approval.granted",
            timestamp=TIMESTAMP,
            payload={"marker": "event-production-marker"},
        )
    )
    store.paths.inventory_history.joinpath("000001-20261215T120000000000Z-aaaaaaaaaaaa.txt").write_text(
        "# AssetGen Inventory 1\n", encoding="utf-8"
    )
    return store


def test_save_template_strips_production_data_and_machine_specific_values(tmp_path: Path):
    source_root = tmp_path / "Source.assetgen"
    source = build_source(source_root)
    source_uuid = source.load_config().project_uuid
    source_inventory = source.paths.inventory.read_text(encoding="utf-8")
    template_root = tmp_path / "Portable.assetgen-template"
    try:
        result = TemplateService().save_template(source_root, template_root)
    finally:
        source.close()

    assert result == template_root.resolve()
    entries = sorted(path.relative_to(template_root).as_posix() for path in template_root.rglob("*"))
    assert entries == ["inventory.txt", "project.json", "template.json"]
    for relative in entries:
        assert (template_root / relative).is_file()

    manifest = parse_json((template_root / "template.json").read_text(encoding="utf-8"))
    assert manifest["format_version"] == 1
    assert manifest["name"] == "Source Project"

    project = parse_json((template_root / "project.json").read_text(encoding="utf-8"))
    assert project["format_version"] == 1
    assert project["active_set"] == "original"
    assert project["project_uuid"] != source_uuid
    assert project["name"] == "Source Project"
    assert project["groups"] == [
        {
            "id": "character/nika",
            "display_name": "Nika",
            "aliases": ["Nika Voss", "NIKA"],
            "description": "Protagonist.",
        }
    ]
    assert project["reference_count_policy"] == {"max_references": 3}
    assert project["validation_capabilities"] == {
        "exit_wound_sprite": {"enabled": True, "checks": ["reach"]}
    }
    adapter = project["export_adapters"]["exitwound"]
    assert adapter["type"] == "exitwound"
    assert adapter["target"] == "exitwound"
    assert adapter["options"]["dry_run"] is True
    assert adapter["options"]["relative_hint"] == "game/assets"
    assert "repository_root" not in adapter["options"]
    assert "api_key" not in adapter["options"]

    everything = "\n".join(path.read_text(encoding="utf-8") for path in template_root.rglob("*") if path.is_file())
    assert source_uuid not in everything
    assert "/home/daniel/private/exitwound" not in everything
    assert _SECRET_SAMPLE not in everything
    assert "attempt-secret" not in everything
    assert "attempt-production-marker" not in everything
    assert "approval.granted" not in everything
    assert "working override marker" not in everything.lower()
    assert "alternate" not in everything
    assert (template_root / "inventory.txt").read_text(encoding="utf-8") == source_inventory
    assert "Production" not in "".join(entries)


def parse_json(text: str):
    import json

    return json.loads(text)


def test_load_returns_validated_template_definition_without_creating_a_project(tmp_path: Path):
    source = build_source(tmp_path / "Source.assetgen")
    source_inventory = source.paths.inventory.read_text(encoding="utf-8")
    template_root = tmp_path / "Portable.assetgen-template"
    TemplateService.save_template(source.root, template_root)
    source.close()

    loaded = TemplateService.load(template_root)

    assert isinstance(loaded, TemplateDefinition)
    assert loaded.manifest.name == "Source Project"
    assert loaded.config.name == "Source Project"
    assert loaded.config.project_uuid == "00000000-0000-0000-0000-000000000000"
    assert [asset.id for asset in loaded.assets] == ["REF-PC", "CH-NI"]
    assert loaded.inventory_text == source_inventory
    assert not (tmp_path / "Created.assetgen").exists()


def test_load_rejects_unknown_project_config_fields(tmp_path: Path):
    source = build_source(tmp_path / "Source.assetgen")
    template_root = tmp_path / "Portable.assetgen-template"
    TemplateService.save_template(source.root, template_root)
    source.close()
    project_path = template_root / "project.json"
    project = parse_json(project_path.read_text(encoding="utf-8"))
    project["unexpected"] = True
    project_path.write_text(json.dumps(project) + "\n", encoding="utf-8")

    with pytest.raises((IntegrityError, ValidationFailed), match="unknown fields"):
        TemplateService.load(template_root)


def test_load_rejects_duplicate_group_ids(tmp_path: Path):
    source = build_source(tmp_path / "Source.assetgen")
    template_root = tmp_path / "Portable.assetgen-template"
    TemplateService.save_template(source.root, template_root)
    source.close()
    project_path = template_root / "project.json"
    project = parse_json(project_path.read_text(encoding="utf-8"))
    project["groups"].append(dict(project["groups"][0]))
    project_path.write_text(json.dumps(project) + "\n", encoding="utf-8")

    with pytest.raises((IntegrityError, ValidationFailed), match="duplicate group ID"):
        TemplateService.load(template_root)


@pytest.mark.parametrize(
    "policy",
    [
        {"api_key": "provider-credential-sample-42"},
        {"repository_root": "/home/daniel/private/exitwound"},
    ],
)
def test_load_rejects_non_portable_policy_values_before_instantiation(
    tmp_path: Path, policy: dict[str, str]
):
    source = build_source(tmp_path / "Source.assetgen")
    template_root = tmp_path / "Portable.assetgen-template"
    TemplateService.save_template(source.root, template_root)
    source.close()
    project_path = template_root / "project.json"
    project = parse_json(project_path.read_text(encoding="utf-8"))
    project["reference_count_policy"] = policy
    project_path.write_text(json.dumps(project) + "\n", encoding="utf-8")
    destination = tmp_path / "Created.assetgen"

    with pytest.raises(ValidationFailed, match="portable"):
        TemplateService.load(template_root)
    with pytest.raises(ValidationFailed, match="portable"):
        TemplateService.instantiate(template_root, destination, "Created")
    assert not destination.exists()


def test_load_rejects_unexpected_template_files(tmp_path: Path):
    source = build_source(tmp_path / "Source.assetgen")
    template_root = tmp_path / "Portable.assetgen-template"
    TemplateService.save_template(source.root, template_root)
    source.close()
    (template_root / "attempt.json").write_text("{}\n", encoding="utf-8")

    with pytest.raises(IntegrityError, match="unexpected attempt.json"):
        TemplateService.load(template_root)


def test_save_template_refuses_nonempty_target_without_touching_it(tmp_path: Path):
    source = build_source(tmp_path / "Source.assetgen")
    template_root = tmp_path / "Existing.assetgen-template"
    template_root.mkdir()
    keep = template_root / "keep.txt"
    keep.write_text("keep", encoding="utf-8")
    try:
        with pytest.raises(ConflictError):
            TemplateService.save_template(source.root, template_root)
        assert keep.read_text(encoding="utf-8") == "keep"
        assert sorted(path.name for path in template_root.iterdir()) == ["keep.txt"]
    finally:
        source.close()


def test_instantiate_assigns_new_uuid_empty_original_set_and_keeps_definitions(tmp_path: Path):
    source = build_source(tmp_path / "Source.assetgen")
    source_uuid = source.load_config().project_uuid
    template_root = tmp_path / "Portable.assetgen-template"
    TemplateService.save_template(source.root, template_root)
    source.close()

    dest = tmp_path / "New.assetgen"
    store = TemplateService.instantiate(template_root, dest, "New Project")
    try:
        config = store.load_config()
        assert config.name == "New Project"
        assert config.project_uuid != source_uuid
        assert str(UUID(config.project_uuid)) == config.project_uuid
        assert config.active_set == "original"
        assert config.groups[0].aliases == ("Nika Voss", "NIKA")
        assert config.reference_count_policy["max_references"] == 3
        assert config.validation_capabilities["exit_wound_sprite"]["enabled"] is True
        assert config.export_adapters["exitwound"]["type"] == "exitwound"

        assert sorted(path.name for path in store.paths.set_dir("original").iterdir()) == [
            "attempts",
            "exports",
            "prompts",
            "set.json",
            "state.json",
        ]
        assert store.load_set_metadata("original").name == "original"
        assert store.load_state("original").assets == {}
        assert list(store.paths.attempts_dir("original").iterdir()) == []
        assert list(store.paths.exports_dir("original").iterdir()) == []
        assert list(store.paths.prompts_dir("original").iterdir()) == []
        assert store.events.read() == ()
        assert list(store.paths.inventory_history.iterdir()) == []
        parsed = parse_inventory(
            store.paths.inventory.read_text(encoding="utf-8"), groups=config.groups
        )
        assert parsed.diagnostics == ()
        assert [asset.id for asset in parsed.assets] == ["REF-PC", "CH-NI"]
        assert parsed.assets[0].title == "REF-PC title"
        assert parsed.assets[0].prompt == "Reference prompt."
        for forbidden in ("attempts/REF-PC", "exports/REF-PC.png", "prompts/REF-PC.txt"):
            assert not (store.paths.set_dir("original") / forbidden).exists()
    finally:
        store.close()

    reopened = ProjectStore.open(dest, writable=True)
    try:
        assert reopened.load_config().name == "New Project"
    finally:
        reopened.close()

    second = TemplateService.instantiate(template_root, tmp_path / "Second.assetgen", "Second")
    try:
        assert second.load_config().project_uuid != config.project_uuid
        assert second.load_config().project_uuid != source_uuid
    finally:
        second.close()


def test_instantiate_rejects_extra_files_and_bad_manifests(tmp_path: Path):
    source = build_source(tmp_path / "Source.assetgen")
    template_root = tmp_path / "Portable.assetgen-template"
    TemplateService.save_template(source.root, template_root)
    source.close()

    extra_template = tmp_path / "Extra.assetgen-template"
    extra_template.mkdir()
    for name in ("template.json", "project.json", "inventory.txt"):
        (extra_template / name).write_bytes((template_root / name).read_bytes())
    (extra_template / "sets").mkdir()
    with pytest.raises(IntegrityError):
        TemplateService.instantiate(extra_template, tmp_path / "ExtraProject.assetgen", "Extra")
    assert not (tmp_path / "ExtraProject.assetgen").exists()

    missing_template = tmp_path / "Missing.assetgen-template"
    missing_template.mkdir()
    (missing_template / "template.json").write_bytes((template_root / "template.json").read_bytes())
    with pytest.raises((IntegrityError, ValidationFailed)):
        TemplateService.instantiate(missing_template, tmp_path / "MissingProject.assetgen", "Missing")
    assert not (tmp_path / "MissingProject.assetgen").exists()

    bad_version = tmp_path / "BadVersion.assetgen-template"
    bad_version.mkdir()
    for name in ("template.json", "project.json", "inventory.txt"):
        (bad_version / name).write_bytes((template_root / name).read_bytes())
    (bad_version / "template.json").write_text(
        '{"format_version": 2, "name": "Bad"}\n', encoding="utf-8"
    )
    with pytest.raises((IntegrityError, ValidationFailed)):
        TemplateService.instantiate(bad_version, tmp_path / "BadProject.assetgen", "Bad")
    assert not (tmp_path / "BadProject.assetgen").exists()


def test_instantiate_refuses_nonempty_destination(tmp_path: Path):
    source = build_source(tmp_path / "Source.assetgen")
    template_root = tmp_path / "Portable.assetgen-template"
    TemplateService.save_template(source.root, template_root)
    source.close()

    dest = tmp_path / "Occupied.assetgen"
    dest.mkdir()
    keep = dest / "keep.txt"
    keep.write_text("keep", encoding="utf-8")
    with pytest.raises(ConflictError):
        TemplateService.instantiate(template_root, dest, "Occupied")
    assert keep.read_text(encoding="utf-8") == "keep"
    assert [path.name for path in dest.iterdir()] == ["keep.txt"]
