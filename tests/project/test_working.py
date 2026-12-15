"""Tests for per-set working prompt overrides."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

import assetgen.project.atomic as atomic
from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from assetgen.domain.project import SetMetadata, SetState, utc_now
from assetgen.formats.inventory import write_inventory
from assetgen.project import ProjectStore
from assetgen.project.working import WorkingRepository


def make_asset(
    asset_id: str = "REF-PC",
    *,
    order: int = 10,
    prompt: str = "Inventory prompt.",
) -> AssetDefinition:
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


def add_set(store: ProjectStore, set_id: str) -> None:
    store.paths.set_dir(set_id).mkdir(parents=True, exist_ok=True)
    store.paths.prompts_dir(set_id).mkdir(parents=True, exist_ok=True)
    store.paths.attempts_dir(set_id).mkdir(parents=True, exist_ok=True)
    store.paths.exports_dir(set_id).mkdir(parents=True, exist_ok=True)
    store.save_set_metadata(
        SetMetadata(set_id=set_id, name=set_id, created_at=utc_now())
    )
    store.save_state(set_id, SetState(set_id=set_id))


@pytest.fixture
def store(tmp_path: Path):
    store = ProjectStore.create(tmp_path / "Demo.assetgen", "Demo")
    store.paths.inventory.write_text(
        write_inventory((make_asset("REF-PC", order=10), make_asset("CH-NI", order=20, prompt="Second prompt."))),
        encoding="utf-8",
    )
    add_set(store, "alt")
    try:
        yield store
    finally:
        store.close()


def test_working_prompt_falls_back_to_inventory_prompt(store):
    repo = WorkingRepository(store)
    assert repo.working_prompt("original", "REF-PC") == "Inventory prompt."
    assert not store.paths.prompt_file("original", "REF-PC").exists()


def test_save_prompt_override_is_exact_and_returned(store):
    repo = WorkingRepository(store)
    prompt = "Line one with ünicode.\n\nLine three.\n"
    inventory_before = store.paths.inventory.read_bytes()

    repo.save_prompt_override("original", "REF-PC", prompt)

    assert repo.working_prompt("original", "REF-PC") == prompt
    assert store.paths.prompt_file("original", "REF-PC").read_text(encoding="utf-8") == prompt
    assert store.paths.inventory.read_bytes() == inventory_before


def test_prompt_overrides_are_isolated_per_set_and_clear_resets(store):
    repo = WorkingRepository(store)
    repo.save_prompt_override("original", "REF-PC", "Original override.")
    repo.save_prompt_override("alt", "REF-PC", "Alt override.")

    assert repo.working_prompt("original", "REF-PC") == "Original override."
    assert repo.working_prompt("alt", "REF-PC") == "Alt override."
    assert repo.working_prompt("alt", "CH-NI") == "Second prompt."

    repo.clear_prompt_override("original", "REF-PC")
    assert repo.working_prompt("original", "REF-PC") == "Inventory prompt."
    assert repo.working_prompt("alt", "REF-PC") == "Alt override."
    assert not store.paths.prompt_file("original", "REF-PC").exists()

    # Clearing an absent override is a no-op.
    repo.clear_prompt_override("original", "REF-PC")
    assert repo.working_prompt("original", "REF-PC") == "Inventory prompt."


def test_prompt_override_never_rewrites_old_attempt_prompt(store):
    repo = WorkingRepository(store)
    attempt_dir = store.paths.attempt_dir("original", "REF-PC", 1)
    attempt_dir.mkdir(parents=True)
    attempt_prompt = attempt_dir / "prompt.txt"
    attempt_prompt.write_text("Exact submitted prompt.", encoding="utf-8")

    repo.save_prompt_override("original", "REF-PC", "New working prompt.")

    assert attempt_prompt.read_text(encoding="utf-8") == "Exact submitted prompt."
    assert repo.working_prompt("original", "REF-PC") == "New working prompt."


def test_prompt_save_rejects_unknown_set_asset_and_empty_text(store):
    repo = WorkingRepository(store)
    with pytest.raises(ValidationFailed):
        repo.save_prompt_override("missing", "REF-PC", "text")
    with pytest.raises(ValidationFailed):
        repo.save_prompt_override("original", "UNKNOWN", "text")
    with pytest.raises(ValidationFailed):
        repo.save_prompt_override("original", "REF-PC", "   \n")
    with pytest.raises(ValidationFailed):
        repo.working_prompt("original", "UNKNOWN")


def test_prompt_write_failure_preserves_previous_override(store, monkeypatch):
    repo = WorkingRepository(store)
    repo.save_prompt_override("original", "REF-PC", "First override.")
    prompt_path = store.paths.prompt_file("original", "REF-PC")
    before = prompt_path.read_bytes()

    def fail_replace(source, destination):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(atomic.os, "replace", fail_replace)
    with pytest.raises(IntegrityError):
        repo.save_prompt_override("original", "REF-PC", "Replacement.")
    monkeypatch.undo()

    assert prompt_path.read_bytes() == before
    assert repo.working_prompt("original", "REF-PC") == "First override."


def test_readonly_store_refuses_prompt_changes_but_reads_work(tmp_path: Path):
    root = tmp_path / "Readonly.assetgen"
    writer = ProjectStore.create(root, "Readonly")
    writer.paths.inventory.write_text(write_inventory((make_asset(),)), encoding="utf-8")
    writer.close()

    reader = ProjectStore.open(root, writable=False)
    try:
        repo = WorkingRepository(reader)
        assert repo.working_prompt("original", "REF-PC") == "Inventory prompt."
        with pytest.raises(ConflictError):
            repo.save_prompt_override("original", "REF-PC", "Nope.")
        with pytest.raises(ConflictError):
            repo.clear_prompt_override("original", "REF-PC")
    finally:
        reader.close()


def test_history_is_unchanged_by_prompt_overrides(store):
    repo = WorkingRepository(store)
    before = hashlib.sha256(store.paths.inventory.read_bytes()).hexdigest()
    repo.save_prompt_override("original", "REF-PC", "Override.")
    assert hashlib.sha256(store.paths.inventory.read_bytes()).hexdigest() == before
    assert list(store.paths.inventory_history.iterdir()) == []
