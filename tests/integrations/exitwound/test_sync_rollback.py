"""Exit Wound multi-file synchronization rollback tests."""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from assetgen.approval import ApprovalService
from assetgen.domain.errors import IntegrityError
from assetgen.importers import ExitWoundImporter
from assetgen.integrations import SyncActionKind
from assetgen.integrations.exitwound import ExitWoundSynchronizer
from assetgen.project.store import ProjectStore

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "exitwound"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))

from synthetic_current import build_current_checkout  # noqa: E402

EXPORT_DESTS = {
    "REF-PC": "assets/references/REF-PC.png",
    "REF-NI": "assets/references/REF-NI.png",
    "BG01": "game/images/backgrounds/BG01.webp",
    "CH-NI-neutral": "game/images/characters/CH-NI-neutral.png",
}
SOURCE_DESTS = {asset_id: f"assets/source/{asset_id}.png" for asset_id in EXPORT_DESTS}


def tree_snapshot(root: Path) -> dict[str, bytes | None]:
    snapshot: dict[str, bytes | None] = {}
    for path in sorted(Path(root).rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            snapshot[relative] = ("symlink:" + path.readlink().as_posix()).encode()
        elif path.is_dir():
            snapshot[relative] = None
        else:
            snapshot[relative] = path.read_bytes()
    return snapshot


def sibling_temps(target: Path) -> list[Path]:
    return [
        path
        for path in target.parent.iterdir()
        if path.name.startswith(f".{target.name}.")
    ]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture
def project(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    target = tmp_path / "target"
    shutil.copytree(source, target)
    destination = tmp_path / "Imported.assetgen"
    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)
    importer.execute(plan, plan.plan_hash)
    # Force several creates plus register updates so every commit boundary is
    # exercised across the multi-file transaction.
    (target / EXPORT_DESTS["REF-PC"]).unlink()
    (target / EXPORT_DESTS["REF-NI"]).unlink()
    (target / SOURCE_DESTS["BG01"]).unlink()
    store = ProjectStore.open(destination, writable=True)
    try:
        yield store, ExitWoundSynchronizer(store), target
    finally:
        store.close()


def test_write_failure_rolls_back(project):
    store, sync, target = project
    plan = sync.preview("main", target)
    write_count = sum(
        1
        for action in plan.actions
        if action.kind in (SyncActionKind.CREATE, SyncActionKind.UPDATE)
    )
    assert write_count >= 4
    integration_path = store.paths.integration_file("main")
    before_target = tree_snapshot(target)
    before_integration = integration_path.read_bytes()
    before_events = store.paths.events.read_bytes()

    real_replace = os.replace
    for boundary in range(1, write_count + 1):
        calls = {"count": 0}

        def failing_replace(source, destination, *args, **kwargs):
            destination_path = Path(destination)
            try:
                destination_path.relative_to(target.resolve())
            except ValueError:
                return real_replace(source, destination, *args, **kwargs)
            calls["count"] += 1
            if calls["count"] >= boundary:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_replace(source, destination, *args, **kwargs)

        with patch("assetgen.integrations.base.os.replace", failing_replace):
            with pytest.raises(IntegrityError):
                sync.apply(plan, plan.confirm())

        assert tree_snapshot(target) == before_target, f"boundary {boundary}"
        assert integration_path.read_bytes() == before_integration
        assert store.paths.events.read_bytes() == before_events
        assert sibling_temps(target) == []


def test_metadata_write_failure_rolls_back_external_writes(project, monkeypatch):
    store, sync, target = project
    plan = sync.preview("main", target)
    integration_path = store.paths.integration_file("main")
    before_target = tree_snapshot(target)
    before_integration = integration_path.read_bytes()
    before_events = store.paths.events.read_bytes()
    assert any(
        action.kind in (SyncActionKind.CREATE, SyncActionKind.UPDATE)
        for action in plan.actions
    )

    def failing_write(path, text):
        raise IntegrityError("simulated metadata write failure")

    monkeypatch.setattr(
        "assetgen.integrations.exitwound.sync.atomic_write_text", failing_write
    )
    with pytest.raises(IntegrityError):
        sync.apply(plan, plan.confirm())
    monkeypatch.undo()

    assert tree_snapshot(target) == before_target
    assert integration_path.read_bytes() == before_integration
    assert store.paths.events.read_bytes() == before_events
    assert sibling_temps(target) == []


def test_event_append_failure_rolls_back_external_and_integration_writes(
    project, monkeypatch
):
    store, sync, target = project
    plan = sync.preview("main", target)
    integration_path = store.paths.integration_file("main")
    before_target = tree_snapshot(target)
    before_integration = integration_path.read_bytes()
    before_events = store.paths.events.read_bytes()

    def failing_append(event):
        raise IntegrityError("simulated event append failure")

    monkeypatch.setattr(store, "append_event", failing_append)
    with pytest.raises(IntegrityError):
        sync.apply(plan, plan.confirm())
    monkeypatch.undo()

    assert tree_snapshot(target) == before_target
    assert integration_path.read_bytes() == before_integration
    assert store.paths.events.read_bytes() == before_events
    assert sibling_temps(target) == []
    # The rolled-back plan is still usable once writes succeed.
    report = sync.apply(plan, plan.confirm())
    assert report.target_validated is True
    for destination in list(EXPORT_DESTS.values()) + list(SOURCE_DESTS.values()):
        assert (target / destination).is_file()
        assert sha256_file(target / destination) != ""


@pytest.fixture
def synced_project(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    target = tmp_path / "target"
    shutil.copytree(source, target)
    destination = tmp_path / "Imported.assetgen"
    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)
    importer.execute(plan, plan.plan_hash)
    store = ProjectStore.open(destination, writable=True)
    try:
        sync = ExitWoundSynchronizer(store)
        first = sync.preview("main", target)
        sync.apply(first, first.confirm())
        ApprovalService(store).revoke("main", "BG01", actor="operator")
        yield store, sync, target
    finally:
        store.close()


def test_mirror_delete_unlink_failure_rolls_back_at_every_boundary(
    synced_project,
):
    store, sync, target = synced_project
    plan = sync.preview("main", target, mirror_incomplete=True)
    assert plan.mirror is True
    assert len(plan.deletions) >= 2
    deletion_paths = {
        target.resolve() / action.destination
        for action in plan.deletions
    }
    before_target = tree_snapshot(target)
    integration_path = store.paths.integration_file("main")
    before_integration = integration_path.read_bytes()
    before_events = store.paths.events.read_bytes()

    real_unlink = Path.unlink
    for boundary in range(1, len(plan.deletions) + 1):
        calls = {"count": 0}

        def failing_unlink(path, *args, **kwargs):
            if path in deletion_paths:
                calls["count"] += 1
                if calls["count"] >= boundary:
                    raise OSError(errno.EIO, "simulated unlink failure")
            return real_unlink(path, *args, **kwargs)

        with patch("pathlib.Path.unlink", failing_unlink):
            with pytest.raises(IntegrityError):
                sync.apply(plan, plan.confirm(allow_deletions=True))

        assert tree_snapshot(target) == before_target, f"boundary {boundary}"
        assert integration_path.read_bytes() == before_integration
        assert store.paths.events.read_bytes() == before_events
        assert sibling_temps(target) == []

    report = sync.apply(plan, plan.confirm(allow_deletions=True))
    assert report.deletions == plan.deletions
    for action in plan.deletions:
        assert not (target / action.destination).exists()
