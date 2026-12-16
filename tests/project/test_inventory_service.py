"""Tests for InventoryService editing, drift, history, conflict, and groups."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.history import (
    InventoryRevision,
    SpecificationDrift,
    configuration_drift,
    specification_drift,
)
from assetgen.domain.models import Alpha, AssetDefinition, GroupDefinition, ImageFormat, OutputSpec
from assetgen.domain.project import (
    AssetApproval,
    AssetState,
    AssetStatus,
    SetMetadata,
    SetState,
    utc_now,
)
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.project import ProjectStore
from assetgen.project.inventory import InventoryService

TIMESTAMP = "2026-12-15T12:00:00.000000Z"


def make_output(
    destination: str = "a/REF-PC.png",
    *,
    size: tuple[int, int] = (100, 100),
    aspect: tuple[int, int] = (1, 1),
    format: ImageFormat = ImageFormat.PNG,
) -> OutputSpec:
    return OutputSpec(
        size=size,
        aspect=aspect,
        alpha=Alpha.OPAQUE,
        format=format,
        destination=destination,
    )


def make_asset(
    asset_id: str = "REF-PC",
    *,
    order: int = 10,
    prompt: str = "Prompt.",
    references: tuple[str, ...] = (),
    groups: tuple[str, ...] = (),
    generate: bool = True,
    output: OutputSpec | None = None,
) -> AssetDefinition:
    return AssetDefinition(
        id=asset_id,
        title=f"{asset_id} title",
        kind="sprite",
        order=order,
        generate=generate,
        output=output or make_output(f"a/{asset_id}.png"),
        prompt=prompt,
        references=references,
        groups=groups,
    )


def add_set(store: ProjectStore, set_id: str) -> None:
    store.paths.set_dir(set_id).mkdir(parents=True, exist_ok=True)
    store.paths.prompts_dir(set_id).mkdir(parents=True, exist_ok=True)
    store.paths.attempts_dir(set_id).mkdir(parents=True, exist_ok=True)
    store.paths.exports_dir(set_id).mkdir(parents=True, exist_ok=True)
    store.save_set_metadata(
        SetMetadata(set_id=set_id, name=set_id, created_at=utc_now())
    )
    store.save_state(set_id, SetState(set_id=set_id))


def approval_state(set_id: str = "original") -> SetState:
    approval = AssetApproval(
        attempt_number=1,
        master_sha256="a" * 64,
        export_path=f"sets/{set_id}/exports/REF-PC.png",
        export_sha256="b" * 64,
        model="test/model",
        specification_revision="c" * 64,
        actor="operator",
        timestamp=TIMESTAMP,
    )
    return SetState(
        set_id=set_id,
        assets={
            "REF-PC": AssetState(
                status=AssetStatus.APPROVED,
                approval=approval,
            )
        },
    )


@pytest.fixture
def store(tmp_path: Path):
    store = ProjectStore.create(tmp_path / "Demo.assetgen", "Demo")
    groups = (
        GroupDefinition(
            id="character/nika",
            display_name="Nika",
            aliases=("Nika Voss", "NIKA"),
            description="Protagonist",
        ),
        GroupDefinition(id="characters", display_name="Characters", aliases=("cast",)),
    )
    store.save_config(replace(store.load_config(), groups=groups))
    assets = (
        make_asset("REF-PC", order=10, groups=("character/nika", "characters")),
        make_asset(
            "CH-NI",
            order=20,
            prompt="Child prompt.",
            references=("REF-PC",),
            groups=("character/nika",),
        ),
        make_asset("BG-1", order=30, prompt="Background."),
    )
    store.paths.inventory.write_text(write_inventory(assets), encoding="utf-8")
    try:
        yield store
    finally:
        store.close()


def test_external_edit_conflict_preserves_both_versions(store):
    service = InventoryService(store)
    original_hash = store.inventory_hash()
    replacement = "# AssetGen Inventory 1\n"
    store.paths.inventory.write_text(replacement, encoding="utf-8")
    with pytest.raises(ConflictError):
        service.set_generate("REF-PC", False, expected_hash=original_hash)
    assert store.paths.inventory.read_text(encoding="utf-8") == replacement
    assert list(store.paths.inventory_history.iterdir()) == []
    assert store.events.read() == ()


def test_all_inventory_mutators_detect_hash_conflict(store):
    service = InventoryService(store)
    stale = store.inventory_hash()
    replacement = write_inventory((make_asset("REF-PC"),))
    store.paths.inventory.write_text(replacement, encoding="utf-8")

    asset = make_asset("BG-1", order=30, prompt="Changed")
    operations = [
        lambda: service.update_asset(asset, expected_hash=stale),
        lambda: service.rename_asset("BG-1", "BG-2", expected_hash=stale),
        lambda: service.delete_asset("BG-1", expected_hash=stale),
        lambda: service.reorder(["BG-1", "CH-NI", "REF-PC"], expected_hash=stale),
        lambda: service.set_generate("REF-PC", False, expected_hash=stale),
    ]
    for operation in operations:
        with pytest.raises(ConflictError):
            operation()
        assert store.paths.inventory.read_text(encoding="utf-8") == replacement


def test_prompt_only_update_does_not_mark_approval_drift_and_records_history(store):
    service = InventoryService(store)
    store.save_state("original", approval_state())
    before_hash = store.inventory_hash()
    before_text = store.paths.inventory.read_text(encoding="utf-8")
    changed = replace(make_asset("REF-PC", order=10, groups=("character/nika", "characters")), prompt="Fresh prompt.")

    new_hash = service.update_asset(changed, expected_hash=before_hash)

    assert new_hash == store.inventory_hash() != before_hash
    state = store.load_state("original")
    assert state.assets["REF-PC"].status is AssetStatus.APPROVED
    assert state.assets["REF-PC"].specification_changed is False
    assert state.assets["REF-PC"].approval.attempt_number == 1
    revisions = service.history()
    assert len(revisions) == 1
    assert revisions[0].text == before_text
    assert revisions[0].sha256 == hashlib.sha256(before_text.encode("utf-8")).hexdigest()
    events = store.events.read()
    assert len(events) == 1
    assert events[0].payload["new_hash"] == new_hash


def test_output_or_reference_change_marks_approval_drift_without_revoking(store):
    service = InventoryService(store)
    store.save_state("original", approval_state())
    before_hash = store.inventory_hash()
    original = next(asset for asset in service.assets() if asset.id == "REF-PC")
    resized = replace(original, output=make_output("a/REF-PC.png", size=(200, 200)))

    new_hash = service.update_asset(resized, expected_hash=before_hash)

    state = store.load_state("original")
    assert new_hash == store.inventory_hash()
    assert state.assets["REF-PC"].status is AssetStatus.APPROVED
    assert state.assets["REF-PC"].approval == approval_state().assets["REF-PC"].approval
    assert state.assets["REF-PC"].specification_changed is True

    # Reference requirement changes also mark drift on the referencing approval.
    store.save_state("original", SetState(set_id="original", assets={
        "CH-NI": AssetState(
            status=AssetStatus.APPROVED,
            approval=replace(
                approval_state().assets["REF-PC"].approval,
                export_path="sets/original/exports/CH-NI.png",
            ),
        )
    }))
    current = next(asset for asset in service.assets() if asset.id == "CH-NI")
    hash_before_ref = store.inventory_hash()
    service.update_asset(replace(current, references=()), expected_hash=hash_before_ref)
    assert store.load_state("original").assets["CH-NI"].specification_changed is True


def test_specification_drift_classifies_prompt_and_output_changes():
    before = make_asset("REF-PC")
    prompt_only = specification_drift(before, replace(before, prompt="Changed."))
    assert prompt_only == SpecificationDrift(changed_fields=("Prompt",), affects_approval=False)
    assert prompt_only.affects_approval is False

    output_changed = specification_drift(
        before,
        replace(before, output=make_output("a/REF-PC.png", size=(200, 200))),
    )
    assert "Size" in output_changed.changed_fields
    assert output_changed.affects_approval is True

    ref_changed = specification_drift(before, replace(before, references=("BG-1",)))
    assert ref_changed.changed_fields == ("References",)
    assert ref_changed.affects_approval is True

    from assetgen.domain.project import ProjectConfig

    base_config = ProjectConfig(
        project_uuid="00000000-0000-4000-8000-000000000001",
        name="Demo",
    )
    validator_changed = configuration_drift(
        base_config,
        replace(
            base_config,
            validation_capabilities={"exit_wound_sprite": {"enabled": True}},
        ),
    )
    assert validator_changed.changed_fields == ("validation_capabilities",)
    assert validator_changed.affects_approval is True
    group_changed = replace(
        base_config,
        groups=(GroupDefinition(id="props", display_name="Props"),),
    )
    assert configuration_drift(base_config, group_changed).affects_approval is False

    with pytest.raises(ValidationFailed):
        SpecificationDrift(changed_fields="Prompt", affects_approval=False)  # type: ignore[arg-type]
    with pytest.raises(ValidationFailed):
        SpecificationDrift(changed_fields=("Prompt",), affects_approval=1)  # type: ignore[arg-type]


def test_update_asset_validates_and_preserves_on_invalid_result(store):
    service = InventoryService(store)
    before_hash = store.inventory_hash()
    before_text = store.paths.inventory.read_text(encoding="utf-8")
    asset = next(a for a in service.assets() if a.id == "BG-1")

    duplicate_destination = make_output("a/REF-PC.png")
    with pytest.raises(ValidationFailed):
        service.update_asset(
            replace(asset, output=duplicate_destination),
            expected_hash=before_hash,
        )
    assert store.inventory_hash() == before_hash
    assert store.paths.inventory.read_text(encoding="utf-8") == before_text
    assert service.history() == ()
    assert store.events.read() == ()

    with pytest.raises(ValidationFailed):
        service.update_asset(make_asset("MISSING"), expected_hash=before_hash)


def test_rename_allowed_without_production_history_and_keeps_old_revision(store):
    service = InventoryService(store)
    before_hash = store.inventory_hash()
    before_text = store.paths.inventory.read_text(encoding="utf-8")

    new_hash = service.rename_asset("BG-1", "BG-2", expected_hash=before_hash)

    assert new_hash == store.inventory_hash() != before_hash
    assets = {asset.id: asset for asset in service.assets()}
    assert "BG-1" not in assets
    assert assets["BG-2"].order == 30
    assert assets["BG-2"].prompt == "Background."
    assert service.history()[0].text == before_text
    assert "## Asset BG-1" in service.history()[0].text
    assert store.events.read()[-1].payload["old_id"] == "BG-1"
    assert store.events.read()[-1].payload["new_id"] == "BG-2"
    with pytest.raises(ConflictError):
        service.rename_asset("BG-2", "REF-PC", expected_hash=new_hash)


def test_delete_allowed_without_production_history_and_removes_definition(store):
    service = InventoryService(store)
    before_hash = store.inventory_hash()
    before_text = store.paths.inventory.read_text(encoding="utf-8")

    new_hash = service.delete_asset("BG-1", expected_hash=before_hash)

    assert new_hash == store.inventory_hash()
    assert {asset.id for asset in service.assets()} == {"REF-PC", "CH-NI"}
    parsed = parse_inventory(store.paths.inventory.read_text(encoding="utf-8"), groups=service.config().groups)
    assert parsed.diagnostics == ()
    assert service.history()[0].text == before_text


def make_blocker(store: ProjectStore, kind: str, asset_id: str = "BG-1") -> None:
    if kind == "attempt":
        attempt_dir = store.paths.attempt_dir("original", asset_id, 1)
        attempt_dir.mkdir(parents=True)
        (attempt_dir / "attempt.json").write_text("{}", encoding="utf-8")
    elif kind == "approval":
        approval = replace(
            approval_state().assets["REF-PC"].approval,
            export_path=f"sets/original/exports/{asset_id}.png",
        )
        store.save_state(
            "original",
            SetState(
                set_id="original",
                assets={
                    asset_id: AssetState(
                        status=AssetStatus.APPROVED,
                        approval=approval,
                    )
                },
            ),
        )
    elif kind == "export":
        export = store.paths.export_file("original", asset_id)
        export.write_bytes(b"png")
    elif kind == "prompt_override":
        store.paths.prompt_file("original", asset_id).write_text("override", encoding="utf-8")
    elif kind == "set_state":
        store.save_state(
            "original",
            SetState(
                set_id="original",
                assets={asset_id: AssetState()},
            ),
        )
    else:  # pragma: no cover - defensive
        raise AssertionError(kind)


@pytest.mark.parametrize(
    "blocker",
    ["attempt", "approval", "export", "prompt_override", "set_state"],
)
def test_rename_and_delete_refused_with_production_history(store, blocker):
    add_set(store, "alt")
    target_id = "BG-1"
    make_blocker(store, blocker, target_id)

    service = InventoryService(store)
    before_hash = store.inventory_hash()
    before_text = store.paths.inventory.read_text(encoding="utf-8")

    with pytest.raises(ConflictError):
        service.rename_asset(target_id, "RENAMED", expected_hash=before_hash)
    with pytest.raises(ConflictError):
        service.delete_asset(target_id, expected_hash=before_hash)
    assert store.inventory_hash() == before_hash
    assert store.paths.inventory.read_text(encoding="utf-8") == before_text
    assert service.history() == ()


def test_incoming_reference_alone_blocks_rename_and_delete(store):
    service = InventoryService(store)
    before_hash = store.inventory_hash()
    # CH-NI is referenced by nothing, REF-PC is referenced by CH-NI.
    with pytest.raises(ConflictError):
        service.rename_asset("REF-PC", "REF-PC-2", expected_hash=before_hash)
    with pytest.raises(ConflictError):
        service.delete_asset("REF-PC", expected_hash=before_hash)
    assert store.inventory_hash() == before_hash


def test_inactive_set_production_data_also_blocks_rename_and_delete(store):
    add_set(store, "alt")
    attempt_dir = store.paths.attempt_dir("alt", "BG-1", 1)
    attempt_dir.mkdir(parents=True)
    (attempt_dir / "attempt.json").write_text("{}", encoding="utf-8")
    service = InventoryService(store)
    before_hash = store.inventory_hash()
    with pytest.raises(ConflictError):
        service.rename_asset("BG-1", "BG-2", expected_hash=before_hash)
    with pytest.raises(ConflictError):
        service.delete_asset("BG-1", expected_hash=before_hash)
    assert store.inventory_hash() == before_hash


def test_generation_disablement_preserves_everything(store):
    add_set(store, "alt")
    service = InventoryService(store)
    store.save_state("original", approval_state())
    store.save_state(
        "alt",
        SetState(
            set_id="alt",
            assets={
                "REF-PC": AssetState(
                    status=AssetStatus.APPROVED,
                    approval=replace(
                        approval_state("alt").assets["REF-PC"].approval,
                        export_path="sets/alt/exports/REF-PC.png",
                    ),
                )
            },
        ),
    )
    attempt = store.paths.attempt_dir("original", "REF-PC", 1)
    attempt.mkdir(parents=True)
    (attempt / "attempt.json").write_text("{}", encoding="utf-8")
    export = store.paths.export_file("original", "REF-PC")
    export.write_bytes(b"export")
    store.paths.prompt_file("original", "REF-PC").write_text("Working override.", encoding="utf-8")
    before_hash = store.inventory_hash()

    new_hash = service.set_generate("REF-PC", False, expected_hash=before_hash)

    assert new_hash == store.inventory_hash() != before_hash
    asset = next(a for a in service.assets() if a.id == "REF-PC")
    assert asset.generate is False
    state = store.load_state("original")
    assert state.assets["REF-PC"].status is AssetStatus.APPROVED
    assert state.assets["REF-PC"].specification_changed is False
    assert store.load_state("alt").assets["REF-PC"].status is AssetStatus.APPROVED
    assert attempt.is_dir() and (attempt / "attempt.json").is_file()
    assert export.read_bytes() == b"export"
    assert store.paths.prompt_file("original", "REF-PC").read_text(encoding="utf-8") == "Working override."
    assert (store.paths.exports_dir("alt")).is_dir()

    # Re-enabling generation is also allowed and keeps the definition intact.
    service.set_generate("REF-PC", True, expected_hash=new_hash)
    assert next(a for a in service.assets() if a.id == "REF-PC").generate is True


def test_reorder_spaces_order_values_and_validates_full_set(store):
    service = InventoryService(store)
    before_hash = store.inventory_hash()
    before_text = store.paths.inventory.read_text(encoding="utf-8")

    new_hash = service.reorder(["BG-1", "REF-PC", "CH-NI"], expected_hash=before_hash)

    assets = service.assets()
    assert [asset.id for asset in assets] == ["BG-1", "REF-PC", "CH-NI"]
    assert [asset.order for asset in assets] == [10, 20, 30]
    assert new_hash == store.inventory_hash()
    assert service.history()[0].text == before_text

    current_hash = store.inventory_hash()
    for bad_order in (["BG-1", "REF-PC"], ["BG-1", "REF-PC", "REF-PC"], ["BG-1", "REF-PC", "MISSING"]):
        with pytest.raises(ValidationFailed):
            service.reorder(bad_order, expected_hash=current_hash)
        assert store.inventory_hash() == current_hash


def test_inventory_history_restore_requires_confirmation_and_restores(store):
    service = InventoryService(store)
    initial_hash = store.inventory_hash()
    initial_text = store.paths.inventory.read_text(encoding="utf-8")
    replacement = replace(
        next(asset for asset in service.assets() if asset.id == "BG-1"),
        prompt="Changed background.",
    )
    service.update_asset(replacement, expected_hash=initial_hash)
    changed_hash = store.inventory_hash()
    changed_text = store.paths.inventory.read_text(encoding="utf-8")
    revisions = service.history()
    assert len(revisions) == 1
    revision = revisions[0]
    assert isinstance(revision, InventoryRevision)
    assert revision.text == initial_text

    with pytest.raises(ConflictError):
        service.restore(revision.revision_id, expected_hash=changed_hash, confirmed=False)
    assert store.paths.inventory.read_text(encoding="utf-8") == changed_text
    assert len(service.history()) == 1

    with pytest.raises(ConflictError):
        service.restore(revision.revision_id, expected_hash=initial_hash, confirmed=True)
    assert store.paths.inventory.read_text(encoding="utf-8") == changed_text

    restored_hash = service.restore(
        revision.revision_id,
        expected_hash=changed_hash,
        confirmed=True,
    )
    assert restored_hash == store.inventory_hash()
    assert store.paths.inventory.read_text(encoding="utf-8") == initial_text
    assert len(service.history()) == 2
    assert service.history()[0].text == changed_text
    assert store.events.read()[-1].type == "inventory.restored"

    with pytest.raises(ValidationFailed):
        service.restore("missing-revision.txt", expected_hash=restored_hash, confirmed=True)


def test_history_is_newest_first_and_sha_matches_text(store):
    service = InventoryService(store)
    first = replace(next(a for a in service.assets() if a.id == "BG-1"), prompt="One")
    service.update_asset(first, expected_hash=store.inventory_hash())
    second = replace(first, prompt="Two")
    service.update_asset(second, expected_hash=store.inventory_hash())
    revisions = service.history()
    assert len(revisions) == 2
    assert revisions[0].revision_id > revisions[1].revision_id
    for revision in revisions:
        assert revision.sha256 == hashlib.sha256(revision.text.encode("utf-8")).hexdigest()
    assert "Two" not in revisions[0].text
    assert "One" not in revisions[1].text


def test_upsert_group_preserves_aliases_and_detects_config_conflict(store):
    service = InventoryService(store)
    config_before = store.paths.project.read_bytes()
    stale = store.config_hash()
    created = GroupDefinition(
        id="props",
        display_name="Props",
        aliases=("objects", "set-dressing"),
        description="Set dressing.",
    )

    new_config_hash = service.upsert_group(created, expected_config_hash=stale)

    assert new_config_hash == store.config_hash() != stale
    groups = {group.id: group for group in store.load_config().groups}
    assert groups["props"] == created
    assert groups["character/nika"].aliases == ("Nika Voss", "NIKA")
    assert store.events.read()[-1].payload["group_id"] == "props"

    updated = replace(created, display_name="Props and decor")
    second_hash = service.upsert_group(updated, expected_config_hash=new_config_hash)
    assert store.config_hash() == second_hash
    assert {g.id: g for g in store.load_config().groups}["props"].display_name == "Props and decor"
    assert {g.id: g for g in store.load_config().groups}["props"].aliases == ("objects", "set-dressing")

    with pytest.raises(ConflictError):
        service.upsert_group(created, expected_config_hash=stale)
    # The conflicting edit did not overwrite the stored config.
    assert store.load_config().groups != ()
    with pytest.raises(ValidationFailed):
        service.upsert_group("not-a-group", expected_config_hash=store.config_hash())  # type: ignore[arg-type]
    assert store.config_hash() != stale or config_before != store.paths.project.read_bytes()


def test_delete_group_removes_definition_and_memberships_without_deleting_assets(store):
    service = InventoryService(store)
    config_hash = store.config_hash()
    inventory_hash = store.inventory_hash()
    before_text = store.paths.inventory.read_text(encoding="utf-8")

    new_inventory_hash = service.delete_group(
        "character/nika",
        expected_config_hash=config_hash,
        expected_inventory_hash=inventory_hash,
    )

    assert new_inventory_hash == store.inventory_hash() != inventory_hash
    config = store.load_config()
    assert [group.id for group in config.groups] == ["characters"]
    assert config.groups[0].aliases == ("cast",)
    parsed = parse_inventory(store.paths.inventory.read_text(encoding="utf-8"), groups=config.groups)
    assert parsed.diagnostics == ()
    assets = {asset.id: asset for asset in parsed.assets}
    assert set(assets) == {"REF-PC", "CH-NI", "BG-1"}
    assert assets["REF-PC"].groups == ("characters",)
    assert assets["CH-NI"].groups == ()
    assert assets["REF-PC"].title == "REF-PC title"
    assert assets["CH-NI"].prompt == "Child prompt."
    assert service.history()[0].text == before_text
    assert store.events.read()[-1].payload["group_id"] == "character/nika"


def test_delete_group_requires_both_expected_hashes(store):
    service = InventoryService(store)
    config_hash = store.config_hash()
    inventory_hash = store.inventory_hash()
    config_before = store.paths.project.read_bytes()
    inventory_before = store.paths.inventory.read_bytes()

    with pytest.raises(ConflictError):
        service.delete_group(
            "character/nika",
            expected_config_hash="0" * 64,
            expected_inventory_hash=inventory_hash,
        )
    with pytest.raises(ConflictError):
        service.delete_group(
            "character/nika",
            expected_config_hash=config_hash,
            expected_inventory_hash="0" * 64,
        )
    assert store.paths.project.read_bytes() == config_before
    assert store.paths.inventory.read_bytes() == inventory_before
    with pytest.raises(ValidationFailed):
        service.delete_group(
            "missing-group",
            expected_config_hash=config_hash,
            expected_inventory_hash=inventory_hash,
        )


def test_delete_group_rolls_back_both_files_when_event_append_fails(store, monkeypatch):
    service = InventoryService(store)
    config_hash = store.config_hash()
    inventory_hash = store.inventory_hash()
    config_before = store.paths.project.read_bytes()
    inventory_before = store.paths.inventory.read_bytes()
    history_before = sorted(path.name for path in store.paths.inventory_history.iterdir())
    events_before = store.paths.events.read_bytes()

    def fail_append(event):
        raise IntegrityError("cannot append event")

    monkeypatch.setattr(store, "append_event", fail_append)
    with pytest.raises(IntegrityError):
        service.delete_group(
            "character/nika",
            expected_config_hash=config_hash,
            expected_inventory_hash=inventory_hash,
        )

    assert store.paths.project.read_bytes() == config_before
    assert store.paths.inventory.read_bytes() == inventory_before
    assert sorted(path.name for path in store.paths.inventory_history.iterdir()) == history_before
    assert store.paths.events.read_bytes() == events_before
    assert store.load_config().groups[0].id == "character/nika"


def test_delete_group_rolls_back_config_when_inventory_write_fails(store, monkeypatch):
    import assetgen.project.inventory as inventory_module

    service = InventoryService(store)
    config_hash = store.config_hash()
    inventory_hash = store.inventory_hash()
    config_before = store.paths.project.read_bytes()
    inventory_before = store.paths.inventory.read_bytes()
    history_before = sorted(path.name for path in store.paths.inventory_history.iterdir())
    events_before = store.paths.events.read_bytes()
    original_write = inventory_module.atomic_write_text

    def fail_inventory(path, text):
        if Path(path).name == "inventory.txt":
            raise IntegrityError("cannot write inventory")
        original_write(path, text)

    monkeypatch.setattr(inventory_module, "atomic_write_text", fail_inventory)
    with pytest.raises(IntegrityError):
        service.delete_group(
            "character/nika",
            expected_config_hash=config_hash,
            expected_inventory_hash=inventory_hash,
        )

    assert store.paths.project.read_bytes() == config_before
    assert store.paths.inventory.read_bytes() == inventory_before
    assert sorted(path.name for path in store.paths.inventory_history.iterdir()) == history_before
    assert store.paths.events.read_bytes() == events_before


def test_public_create_asset_and_replace_inventory_commit_semantics(store):
    service = InventoryService(store)
    original_hash = store.inventory_hash()
    original_text = store.paths.inventory.read_text(encoding="utf-8")
    new_asset = make_asset("NEW-1", order=40, prompt="Created prompt.")

    created_hash = service.create_asset(new_asset, expected_hash=original_hash)
    assert created_hash == store.inventory_hash() != original_hash
    assert service.asset("NEW-1") == new_asset
    revisions = service.history()
    assert len(revisions) == 1
    assert revisions[0].text == original_text
    events = store.events.read()
    assert events[-1].type == "inventory.updated"
    assert events[-1].payload["action"] == "create_asset"
    assert events[-1].payload["asset_id"] == "NEW-1"
    assert events[-1].payload["new_hash"] == created_hash

    # Duplicate IDs and stale hashes conflict without writing.
    before_inventory = store.paths.inventory.read_bytes()
    before_history = [revision.revision_id for revision in service.history()]
    before_events = len(store.events.read())
    with pytest.raises(ConflictError):
        service.create_asset(
            make_asset("NEW-1", order=50), expected_hash=store.inventory_hash()
        )
    assert store.paths.inventory.read_bytes() == before_inventory
    assert [revision.revision_id for revision in service.history()] == before_history
    assert len(store.events.read()) == before_events

    stale = store.inventory_hash()
    service.create_asset(make_asset("NEW-2", order=50), expected_hash=stale)
    before_inventory = store.paths.inventory.read_bytes()
    before_history = [revision.revision_id for revision in service.history()]
    before_events = len(store.events.read())
    with pytest.raises(ConflictError):
        service.create_asset(
            make_asset("NEW-3", order=60), expected_hash=stale
        )
    assert store.paths.inventory.read_bytes() == before_inventory
    assert [revision.revision_id for revision in service.history()] == before_history
    assert len(store.events.read()) == before_events

    # replace_inventory canonicalizes, records history/event, and preserves
    # atomic rollback/validation/conflict/deletion-restriction semantics.
    assets = list(service.assets())
    updated = tuple(
        replace(asset, prompt="Replaced prompt.") if asset.id == "NEW-1" else asset
        for asset in assets
    )
    replacement_text = write_inventory(updated)
    before_replace_text = store.paths.inventory.read_text(encoding="utf-8")
    replaced_hash = service.replace_inventory(
        replacement_text,
        expected_hash=store.inventory_hash(),
        actor="Tester",
    )
    assert replaced_hash == store.inventory_hash()
    assert service.asset("NEW-1").prompt == "Replaced prompt."
    assert store.paths.inventory.read_text(encoding="utf-8") == replacement_text
    revisions = service.history()
    assert revisions[0].text == before_replace_text
    event = store.events.read()[-1]
    assert event.payload["action"] == "raw_save"
    assert event.actor == "Tester"
    assert event.payload["new_hash"] == replaced_hash

    before_inventory = store.paths.inventory.read_bytes()
    before_history = [revision.revision_id for revision in service.history()]
    before_events = len(store.events.read())
    with pytest.raises(ValidationFailed):
        service.replace_inventory(
            "# AssetGen Inventory 1\n\n## Asset BAD\nTitle: x\n",
            expected_hash=store.inventory_hash(),
        )
    assert store.paths.inventory.read_bytes() == before_inventory
    assert [revision.revision_id for revision in service.history()] == before_history
    assert len(store.events.read()) == before_events

    # Removing an asset with production history (attempts) is refused.
    store.paths.asset_attempts_dir("original", "BG-1").mkdir(
        parents=True, exist_ok=True
    )
    without_blocked = write_inventory(
        tuple(asset for asset in service.assets() if asset.id != "BG-1")
    )
    with pytest.raises(ConflictError) as excinfo:
        service.replace_inventory(
            without_blocked, expected_hash=store.inventory_hash()
        )
    assert "cannot remove asset 'BG-1'" in str(excinfo.value)
    assert store.paths.inventory.read_bytes() == before_inventory
    assert [revision.revision_id for revision in service.history()] == before_history
    assert len(store.events.read()) == before_events

    stale = store.inventory_hash()
    service.create_asset(make_asset("NEW-4", order=70), expected_hash=stale)
    before_inventory = store.paths.inventory.read_bytes()
    before_history = [revision.revision_id for revision in service.history()]
    before_events = len(store.events.read())
    with pytest.raises(ConflictError):
        service.replace_inventory(
            replacement_text, expected_hash=stale
        )
    assert store.paths.inventory.read_bytes() == before_inventory
    assert [revision.revision_id for revision in service.history()] == before_history
    assert len(store.events.read()) == before_events


def test_replace_inventory_repairs_externally_corrupt_stored_text(store):
    service = InventoryService(store)
    canonical = store.paths.inventory.read_text(encoding="utf-8")
    corrupt = canonical.replace("Generate: yes", "Generate: maybe", 1)
    assert corrupt != canonical
    store.paths.inventory.write_text(corrupt, encoding="utf-8")

    # Ordinary mutators refuse the damaged stored inventory.
    with pytest.raises(IntegrityError):
        service.update_asset(
            replace(service.assets()[0], title="Blocked"), expected_hash=store.inventory_hash()
        )

    repaired_hash = service.replace_inventory(
        canonical,
        expected_hash=store.inventory_hash(),
        actor="Repair",
    )
    assert repaired_hash == store.inventory_hash()
    assert store.paths.inventory.read_text(encoding="utf-8") == canonical
    assert [asset.id for asset in service.assets()] == ["REF-PC", "CH-NI", "BG-1"]
    revisions = service.history()
    assert revisions and revisions[0].text == corrupt
    event = store.events.read()[-1]
    assert event.type == "inventory.updated"
    assert event.payload["action"] == "raw_save"
    assert event.actor == "Repair"


def test_public_production_blocker_and_has_production_history(store):
    service = InventoryService(store)
    assert service.production_blocker("BG-1") is None
    assert service.has_production_history("BG-1") is False

    blocker = service.production_blocker("REF-PC")
    assert blocker is not None
    assert "incoming reference" in blocker
    # An incoming reference blocks rename/delete but is not production history.
    assert service.has_production_history("REF-PC") is False

    store.save_state("original", approval_state())
    assert service.has_production_history("REF-PC") is True

    attempts_dir = store.paths.asset_attempts_dir("original", "BG-1")
    attempts_dir.mkdir(parents=True, exist_ok=True)
    blocker = service.production_blocker("BG-1")
    assert blocker is not None
    assert "attempts in set 'original'" in blocker
    assert service.has_production_history("BG-1") is True

    with pytest.raises(ValidationFailed):
        service.production_blocker("UNKNOWN")
    with pytest.raises(ValidationFailed):
        service.has_production_history("UNKNOWN")
