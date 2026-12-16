"""External target link persistence tests using application settings only."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from assetgen.domain.errors import (
    IntegrityError,
    SyncConflict as DomainSyncConflict,
    ValidationFailed,
)
from assetgen.formats.jsonio import loads_json
from assetgen.integrations import (
    SyncConflict as ExportedSyncConflict,
    TargetLink,
)
from assetgen.integrations.targets import TargetService, target_fingerprint
from assetgen.project.settings import AppSettings

PROJECT_UUID = "00000000-0000-4000-8000-000000000001"
PROJECT_UUID_2 = "00000000-0000-4000-8000-000000000002"


def test_sync_conflict_is_the_domain_error():
    assert ExportedSyncConflict is DomainSyncConflict
    assert issubclass(ExportedSyncConflict, Exception)
    link = TargetLink(PROJECT_UUID, "folder-export", Path("/tmp/target"), "fp")
    assert "root" not in link.to_dict()
    assert "/tmp/target" not in str(link.to_dict())
    with pytest.raises(ValidationFailed):
        TargetLink(PROJECT_UUID, "folder-export", Path("relative"), "fp")


def tree_snapshot(root: Path) -> dict[str, bytes | None]:
    snapshot: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            snapshot[relative] = ("symlink:" + os.readlink(path)).encode("utf-8")
        elif path.is_dir():
            snapshot[relative] = None
        else:
            snapshot[relative] = path.read_bytes()
    return snapshot


def test_connect_current_disconnect_round_trip(tmp_path):
    settings_path = tmp_path / "config" / "settings.json"
    settings = AppSettings.load(settings_path)
    service = TargetService(settings)
    target_root = tmp_path / "game-target"
    target_root.mkdir()
    (target_root / "keep.txt").write_bytes(b"external content")
    before = tree_snapshot(target_root)
    fingerprint = target_fingerprint(target_root)

    link = service.connect(PROJECT_UUID, "folder-export", target_root, fingerprint)
    assert isinstance(link, TargetLink)
    assert link.project_uuid == PROJECT_UUID
    assert link.adapter_id == "folder-export"
    assert link.root == target_root
    assert link.fingerprint == fingerprint
    assert tree_snapshot(target_root) == before
    assert settings.get_external_root(PROJECT_UUID, "folder-export") == str(target_root)
    assert settings_path.is_file()
    raw = loads_json(settings_path.read_text(encoding="utf-8"))
    assert raw["external_roots"][PROJECT_UUID]["folder-export"] == str(target_root)

    reloaded = TargetService(AppSettings.load(settings_path))
    current = reloaded.current(PROJECT_UUID, "folder-export")
    assert current == link
    assert reloaded.current(PROJECT_UUID, "missing") is None
    assert tree_snapshot(target_root) == before

    assert reloaded.disconnect(PROJECT_UUID, "folder-export") is True
    assert tree_snapshot(target_root) == before
    assert reloaded.current(PROJECT_UUID, "folder-export") is None
    assert (
        AppSettings.load(settings_path).get_external_root(
            PROJECT_UUID, "folder-export"
        )
        is None
    )
    assert reloaded.disconnect(PROJECT_UUID, "folder-export") is False


def test_connect_supports_explicit_fingerprint_and_multiple_targets(tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    service = TargetService(settings)
    root_one = tmp_path / "repo-one"
    root_two = tmp_path / "repo-two"
    root_one.mkdir()
    root_two.mkdir()

    link_one = service.connect(PROJECT_UUID, "exitwound", root_one, "repo-fingerprint-1")
    link_two = service.connect(PROJECT_UUID_2, "folder-export", root_two, "folder-2")
    assert link_one.fingerprint == "repo-fingerprint-1"
    assert link_two.fingerprint == "folder-2"
    assert service.current(PROJECT_UUID, "exitwound", "repo-fingerprint-1") == link_one
    assert service.current(PROJECT_UUID_2, "folder-export", "folder-2") == link_two

    reloaded = TargetService(AppSettings.load(tmp_path / "settings.json"))
    assert reloaded.current(PROJECT_UUID, "exitwound", "repo-fingerprint-1") == link_one
    assert reloaded.current(PROJECT_UUID_2, "folder-export", "folder-2") == link_two


def test_connect_rejects_invalid_inputs(tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    service = TargetService(settings)
    root = tmp_path / "target"
    root.mkdir()
    file_root = tmp_path / "file.txt"
    file_root.write_bytes(b"not a directory")

    with pytest.raises(ValidationFailed):
        service.connect(PROJECT_UUID, "folder-export", "relative/path", "fp")
    with pytest.raises(ValidationFailed):
        service.connect("", "folder-export", root, "fp")
    with pytest.raises(ValidationFailed):
        service.connect(PROJECT_UUID, "bad\nadapter", root, "fp")
    with pytest.raises(ValidationFailed):
        service.connect(PROJECT_UUID, "folder-export", root, "")
    with pytest.raises(ValidationFailed):
        service.connect(PROJECT_UUID, "folder-export", tmp_path / "missing", "fp")
    with pytest.raises(ValidationFailed):
        service.connect(PROJECT_UUID, "folder-export", file_root, "fp")
    assert service.current(PROJECT_UUID, "folder-export") is None


def test_connect_save_failure_preserves_previous_link(tmp_path, monkeypatch):
    settings = AppSettings.load(tmp_path / "settings.json")
    service = TargetService(settings)
    root_one = tmp_path / "one"
    root_two = tmp_path / "two"
    root_one.mkdir()
    root_two.mkdir()
    service.connect(PROJECT_UUID, "folder-export", root_one, "fp-one")

    def failing_save():
        raise IntegrityError("simulated settings write failure")

    monkeypatch.setattr(settings, "save", failing_save)
    with pytest.raises(IntegrityError):
        service.connect(PROJECT_UUID, "folder-export", root_two, "fp-two")
    monkeypatch.undo()

    assert service.current(PROJECT_UUID, "folder-export", "fp-one").root == root_one
    reloaded = TargetService(AppSettings.load(tmp_path / "settings.json"))
    assert reloaded.current(PROJECT_UUID, "folder-export", "fp-one").root == root_one


def test_retargeting_replaces_root_without_touching_old_target(tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    service = TargetService(settings)
    root_one = tmp_path / "one"
    root_two = tmp_path / "two"
    root_one.mkdir()
    root_two.mkdir()
    (root_one / "file.txt").write_bytes(b"old target")
    old_before = tree_snapshot(root_one)

    first = service.connect(PROJECT_UUID, "folder-export", root_one, "fp-old")
    second = service.connect(PROJECT_UUID, "folder-export", root_two, "fp-new")
    assert first.fingerprint == "fp-old"
    assert second.fingerprint == "fp-new"
    assert settings.get_external_root(PROJECT_UUID, "folder-export") == str(root_two)
    assert service.current(PROJECT_UUID, "folder-export", "fp-new") == second
    assert tree_snapshot(root_one) == old_before
    assert tree_snapshot(root_two) == {}
