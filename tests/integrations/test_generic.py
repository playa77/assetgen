"""Generic folder export, preview/apply, conflict, rollback, and zip tests."""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import zipfile
from decimal import Decimal
from io import BytesIO
from pathlib import Path, PurePosixPath

import pytest
from PIL import Image

from assetgen.approval import ApprovalService
from assetgen.domain.errors import (
    ConflictError,
    IntegrityError,
    SyncConflict,
    ValidationFailed,
)
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from assetgen.formats.inventory import write_inventory
from assetgen.formats.jsonio import loads_json
from assetgen.generation import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.integrations import (
    GenericFolderExporter,
    SyncActionKind,
    SyncConfirmation,
    SyncPlan,
    SyncReport,
)
from assetgen.integrations import base as integration_base
from assetgen.integrations.targets import TargetService, target_fingerprint
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def png_bytes(color: tuple[int, ...] = (255, 0, 0, 255)) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", (8, 8), color).save(buffer, format="PNG")
    return buffer.getvalue()


def make_asset(
    asset_id: str,
    *,
    order: int = 10,
    destination: str | None = None,
) -> AssetDefinition:
    if destination is None:
        destination = f"assets/{asset_id}.png"
    return AssetDefinition(
        id=asset_id,
        title=f"{asset_id} title",
        kind="sprite",
        order=order,
        generate=True,
        output=OutputSpec(
            size=(8, 8),
            aspect=(1, 1),
            alpha=Alpha.OPAQUE,
            format=ImageFormat.PNG,
            destination=PurePosixPath(destination),
        ),
        prompt=f"Inventory prompt for {asset_id}",
    )


DEFAULT_ASSETS = (
    make_asset("BG01", order=10),
    make_asset("BG02", order=20),
    make_asset("CH-NI", order=30),
)


def record_attempt(
    store: ProjectStore,
    asset_id: str,
    *,
    number: int = 1,
    color: tuple[int, ...] = (255, 0, 0, 255),
) -> None:
    inventory = store.inventory_hash()
    recorder = AttemptRecorder(store)
    handle = recorder.begin(
        "original", asset_id, prompt=f"attempt {number}", attempt_number=number
    )
    recorder.complete(
        handle,
        provider="openrouter",
        model="test/model",
        elapsed_s=0.5,
        cost_usd=Decimal("0.0123"),
        images=(ProviderImage(png_bytes(color), "image/png"),),
        specification={"asset": {"id": asset_id}, "inventory_sha256": inventory},
        inventory_sha256=inventory,
    )


def approve_asset(
    store: ProjectStore,
    asset_id: str,
    *,
    number: int = 1,
    color: tuple[int, ...] = (255, 0, 0, 255),
):
    record_attempt(store, asset_id, number=number, color=color)
    return ApprovalService(store).approve(
        "original", asset_id, number, actor="operator"
    )


def tree_snapshot(root: Path) -> dict[str, bytes | None]:
    """Capture every entry including directories and symlinks."""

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


@pytest.fixture
def store(tmp_path):
    project = ProjectStore.create(tmp_path / "Demo.assetgen", "Demo")
    project.paths.inventory.write_text(
        write_inventory(DEFAULT_ASSETS), encoding="utf-8"
    )
    try:
        yield project
    finally:
        project.close()


@pytest.fixture
def exporter(store):
    return GenericFolderExporter(store)


@pytest.fixture
def target(tmp_path):
    folder = tmp_path / "target"
    folder.mkdir()
    return folder


@pytest.fixture
def target_with_symlink(tmp_path):
    folder = tmp_path / "target-with-symlink"
    folder.mkdir()
    outside = tmp_path / "outside"
    (outside / "assets").mkdir(parents=True)
    (outside / "assets" / "BG01.png").write_bytes(b"outside data")
    (folder / "assets").symlink_to(outside / "assets", target_is_directory=True)
    return folder


def test_symlink_escape_is_refused(exporter, store, target_with_symlink):
    approve_asset(store, "BG01")
    outside_file = target_with_symlink.parent / "outside" / "assets" / "BG01.png"
    before = outside_file.read_bytes()

    with pytest.raises(SyncConflict):
        exporter.preview("original", target_with_symlink, mirror=False)

    assert outside_file.read_bytes() == before
    assert not (
        target_with_symlink.parent / "outside" / "assets" / "CH-NI.png"
    ).exists()


def test_symlink_final_destination_is_refused(exporter, store, tmp_path):
    approve_asset(store, "BG01")
    folder = tmp_path / "target-final-symlink"
    folder.mkdir()
    outside = tmp_path / "outside-final"
    outside.mkdir()
    outside_file = outside / "secret.png"
    outside_file.write_bytes(b"outside final data")
    (folder / "assets").mkdir()
    (folder / "assets" / "BG01.png").symlink_to(outside_file)

    with pytest.raises(SyncConflict):
        exporter.preview("original", folder, mirror=False)

    assert outside_file.read_bytes() == b"outside final data"


def test_preview_creates_updates_and_retains(exporter, store, target):
    approval = approve_asset(store, "BG01")
    export_bytes = (store.root / approval.export_path).read_bytes()

    plan = exporter.preview("original", target)
    assert isinstance(plan, SyncPlan)
    assert plan.set_id == "original"
    assert plan.mirror is False
    assert plan.target.fingerprint == target_fingerprint(target)
    assert plan.conflicts == ()
    assert plan.missing_approvals == ("BG02", "CH-NI")
    assert plan.target_validated is False
    assert [action.kind for action in plan.actions] == [SyncActionKind.CREATE]
    action = plan.actions[0]
    assert action.destination == "assets/BG01.png"
    assert action.asset_id == "BG01"
    assert action.expected_target_sha256 is None
    assert action.source_sha256 == action.target_sha256 == approval.export_sha256
    assert plan.preconditions == {"assets/BG01.png": None}

    confirmation = plan.confirm()
    assert isinstance(confirmation, SyncConfirmation)
    assert confirmation.plan_hash == plan.plan_hash
    assert confirmation.allow_deletions is False

    report = exporter.apply(plan, confirmation)
    assert isinstance(report, SyncReport)
    assert report.actions == plan.actions
    assert report.conflicts == ()
    assert report.missing_approvals == ("BG02", "CH-NI")
    assert report.deletions == ()
    assert (target / "assets" / "BG01.png").read_bytes() == export_bytes

    integration_text = store.paths.integration_file("original").read_text(
        encoding="utf-8"
    )
    integration = loads_json(integration_text)
    assert plan.target.fingerprint in integration["targets"]
    record = integration["targets"][plan.target.fingerprint]
    assert record["adapter_id"] == "folder-export"
    assert record["files"]["assets/BG01.png"]["sha256"] == approval.export_sha256
    assert str(target) not in integration_text

    second = exporter.preview("original", target)
    assert second.target_validated is True
    assert [action.kind for action in second.actions] == [SyncActionKind.RETAIN]
    assert second.actions[0].expected_target_sha256 == approval.export_sha256
    assert second.actions[0].target_sha256 == approval.export_sha256
    second_report = exporter.apply(second, second.confirm())
    assert second_report.retains == second.actions
    assert (target / "assets" / "BG01.png").read_bytes() == export_bytes

    updated_approval = approve_asset(
        store, "BG01", number=2, color=(0, 255, 0, 255)
    )
    updated_bytes = (store.root / updated_approval.export_path).read_bytes()
    assert updated_approval.export_sha256 != approval.export_sha256
    third = exporter.preview("original", target)
    assert [action.kind for action in third.actions] == [SyncActionKind.UPDATE]
    update_action = third.actions[0]
    assert update_action.expected_target_sha256 == approval.export_sha256
    assert update_action.target_sha256 == updated_approval.export_sha256
    exporter.apply(third, third.confirm())
    assert (target / "assets" / "BG01.png").read_bytes() == updated_bytes


def test_missing_approvals_are_listed_and_blocked_from_export(
    exporter, store, target
):
    approve_asset(store, "BG01")

    plan = exporter.preview("original", target)
    assert plan.missing_approvals == ("BG02", "CH-NI")
    assert [action.asset_id for action in plan.actions] == ["BG01"]

    report = exporter.apply(plan, plan.confirm())
    assert report.missing_approvals == ("BG02", "CH-NI")
    assert sorted(
        path.relative_to(target).as_posix()
        for path in target.rglob("*")
        if path.is_file()
    ) == ["assets/BG01.png"]

    integration = loads_json(
        store.paths.integration_file("original").read_text(encoding="utf-8")
    )
    files = integration["targets"][plan.target.fingerprint]["files"]
    assert set(files) == {"assets/BG01.png"}


def test_external_hash_conflict_is_reported_and_never_overwritten(
    exporter, store, target
):
    approval = approve_asset(store, "BG01")
    first = exporter.preview("original", target)
    exporter.apply(first, first.confirm())

    target_file = target / "assets" / "BG01.png"
    external_bytes = b"external edit"
    target_file.write_bytes(external_bytes)

    plan = exporter.preview("original", target)
    assert plan.target_validated is True
    assert plan.actions == ()
    assert len(plan.conflicts) == 1
    conflict = plan.conflicts[0]
    assert conflict.destination == "assets/BG01.png"
    assert conflict.expected_sha256 == approval.export_sha256
    assert conflict.actual_sha256 == sha256(external_bytes)

    with pytest.raises(SyncConflict):
        plan.confirm()
    with pytest.raises(SyncConflict):
        exporter.apply(plan, SyncConfirmation(plan.plan_hash, False))
    assert target_file.read_bytes() == external_bytes


def test_target_change_after_preview_stops_apply(exporter, store, target):
    approve_asset(store, "BG01")
    first = exporter.preview("original", target)
    exporter.apply(first, first.confirm())

    approve_asset(store, "BG01", number=2, color=(0, 255, 0, 255))
    plan = exporter.preview("original", target)
    assert [action.kind for action in plan.actions] == [SyncActionKind.UPDATE]

    external_bytes = b"changed after preview"
    (target / "assets" / "BG01.png").write_bytes(external_bytes)
    confirmation = plan.confirm()
    with pytest.raises((SyncConflict, ConflictError)):
        exporter.apply(plan, confirmation)
    assert (target / "assets" / "BG01.png").read_bytes() == external_bytes


def test_default_export_is_additive_and_leaves_unrelated_files_untouched(
    exporter, store, target
):
    (target / "notes").mkdir()
    unrelated = target / "notes" / "readme.txt"
    unrelated.write_bytes(b"unrelated text")
    unrelated_image = target / "assets" / "custom.png"
    unrelated_image.parent.mkdir()
    unrelated_image.write_bytes(b"unrelated image")

    approve_asset(store, "BG01")
    approve_asset(store, "CH-NI")
    plan = exporter.preview("original", target)
    assert plan.deletions == ()
    exporter.apply(plan, plan.confirm())
    assert unrelated.read_bytes() == b"unrelated text"
    assert unrelated_image.read_bytes() == b"unrelated image"
    assert (target / "assets" / "BG01.png").is_file()
    assert (target / "assets" / "CH-NI.png").is_file()

    ApprovalService(store).revoke("original", "CH-NI", actor="operator")
    additive = exporter.preview("original", target, mirror=False)
    assert additive.deletions == ()
    assert additive.missing_approvals == ("BG02", "CH-NI")
    assert [action.kind for action in additive.actions] == [SyncActionKind.RETAIN]
    exporter.apply(additive, additive.confirm())
    assert (target / "assets" / "CH-NI.png").is_file()
    assert unrelated.read_bytes() == b"unrelated text"
    assert unrelated_image.read_bytes() == b"unrelated image"


def test_mirror_deletions_require_explicit_preview_and_confirmation(
    exporter, store, target
):
    unrelated = target / "keep.txt"
    unrelated.write_bytes(b"keep me")
    approve_asset(store, "BG01")
    approve_asset(store, "CH-NI")
    first = exporter.preview("original", target)
    exporter.apply(first, first.confirm())

    ApprovalService(store).revoke("original", "CH-NI", actor="operator")
    non_mirror = exporter.preview("original", target, mirror=False)
    assert non_mirror.deletions == ()
    with pytest.raises(ValidationFailed):
        non_mirror.confirm(allow_deletions=True)

    plan = exporter.preview("original", target, mirror=True)
    assert plan.mirror is True
    assert plan.deletions_enabled is True
    assert [action.kind for action in plan.actions] == [
        SyncActionKind.RETAIN,
        SyncActionKind.DELETE,
    ]
    deletion = plan.deletions[0]
    assert deletion.destination == "assets/CH-NI.png"
    assert deletion.expected_target_sha256 is not None
    assert deletion.target_sha256 is None
    assert plan.missing_approvals == ("BG02", "CH-NI")
    assert plan.mirror is True

    with pytest.raises(ValidationFailed):
        plan.confirm()
    with pytest.raises(ValidationFailed):
        plan.confirm(allow_deletions=False)
    with pytest.raises(ValidationFailed):
        exporter.apply(plan, SyncConfirmation(plan.plan_hash, False))
    assert (target / "assets" / "CH-NI.png").is_file()

    confirmation = plan.confirm(allow_deletions=True)
    assert confirmation.allow_deletions is True
    report = exporter.apply(plan, confirmation)
    assert report.deletions == plan.deletions
    assert not (target / "assets" / "CH-NI.png").exists()
    assert (target / "assets" / "BG01.png").is_file()
    assert unrelated.read_bytes() == b"keep me"
    assert not (target / "keep.txt").is_symlink()

    integration = loads_json(
        store.paths.integration_file("original").read_text(encoding="utf-8")
    )
    files = integration["targets"][plan.target.fingerprint]["files"]
    assert set(files) == {"assets/BG01.png"}


def test_mirror_conflict_does_not_delete_modified_tracked_output(
    exporter, store, target
):
    approve_asset(store, "BG01")
    approve_asset(store, "CH-NI")
    first = exporter.preview("original", target)
    exporter.apply(first, first.confirm())

    ApprovalService(store).revoke("original", "CH-NI", actor="operator")
    modified = b"manually edited output"
    (target / "assets" / "CH-NI.png").write_bytes(modified)

    plan = exporter.preview("original", target, mirror=True)
    assert plan.deletions == ()
    assert [conflict.destination for conflict in plan.conflicts] == [
        "assets/CH-NI.png"
    ]
    with pytest.raises(SyncConflict):
        exporter.apply(plan, SyncConfirmation(plan.plan_hash, True))
    assert (target / "assets" / "CH-NI.png").read_bytes() == modified


def test_mirror_deletion_refused_on_unvalidated_first_target(
    exporter, store, target
):
    approve_asset(store, "BG01")

    with pytest.raises(SyncConflict):
        exporter.preview("original", target, mirror=True)
    assert list(target.iterdir()) == []
    assert not store.paths.integration_file("original").exists()

    first = exporter.preview("original", target, mirror=False)
    exporter.apply(first, first.confirm())
    assert (target / "assets" / "BG01.png").is_file()

    ApprovalService(store).revoke("original", "BG01", actor="operator")
    plan = exporter.preview("original", target, mirror=True)
    assert [action.kind for action in plan.actions] == [SyncActionKind.DELETE]
    exporter.apply(plan, plan.confirm(allow_deletions=True))
    assert not (target / "assets" / "BG01.png").exists()


def test_moved_project_reconnection_starts_new_sync_lineage(tmp_path):
    project_one = tmp_path / "ProjectOne.assetgen"
    store_one = ProjectStore.create(project_one, "Demo")
    try:
        store_one.paths.inventory.write_text(
            write_inventory(DEFAULT_ASSETS), encoding="utf-8"
        )
        approve_asset(store_one, "BG01")
        approve_asset(store_one, "CH-NI")
        target_a = tmp_path / "target-a"
        target_a.mkdir()
        settings_a = AppSettings.load(tmp_path / "install-a" / "settings.json")
        service_a = TargetService(settings_a)
        project_uuid = store_one.load_config().project_uuid
        link_a = service_a.connect(
            project_uuid,
            "folder-export",
            target_a,
            target_fingerprint(target_a),
        )
        exporter_one = GenericFolderExporter(store_one)
        plan_a = exporter_one.preview("original", link_a)
        exporter_one.apply(plan_a, plan_a.confirm())
        old_export = (target_a / "assets" / "BG01.png").read_bytes()
        old_sha = sha256(old_export)
    finally:
        store_one.close()

    moved_project = tmp_path / "Moved.assetgen"
    shutil.copytree(project_one, moved_project)
    store_two = ProjectStore.open(moved_project)
    try:
        settings_b = AppSettings.load(tmp_path / "install-b" / "settings.json")
        service_b = TargetService(settings_b)
        target_b = tmp_path / "target-b"
        (target_b / "assets").mkdir(parents=True)
        stale_bytes = b"stale line from another target"
        (target_b / "assets" / "BG01.png").write_bytes(stale_bytes)
        new_fingerprint = "target-b-lineage"
        moved_uuid = store_two.load_config().project_uuid
        link_b = service_b.connect(
            moved_uuid, "folder-export", target_b, new_fingerprint
        )
        assert service_b.current(
            moved_uuid, "folder-export", new_fingerprint
        ) == link_b
        assert settings_b.get_external_root(
            moved_uuid, "folder-export"
        ) == str(target_b)

        exporter_two = GenericFolderExporter(store_two)
        with pytest.raises(SyncConflict):
            exporter_two.preview("original", link_b, mirror=True)

        plan_b = exporter_two.preview("original", link_b)
        assert plan_b.conflicts == ()
        assert [(a.kind, a.destination) for a in plan_b.actions] == [
            (SyncActionKind.UPDATE, "assets/BG01.png"),
            (SyncActionKind.CREATE, "assets/CH-NI.png"),
        ]
        update_action = plan_b.actions[0]
        assert update_action.expected_target_sha256 == sha256(stale_bytes)
        assert update_action.expected_target_sha256 != old_sha
        assert plan_b.target_validated is False

        exporter_two.apply(plan_b, plan_b.confirm())
        assert (target_b / "assets" / "BG01.png").read_bytes() == old_export
        assert (target_b / "assets" / "CH-NI.png").is_file()

        integration_text = store_two.paths.integration_file("original").read_text(
            encoding="utf-8"
        )
        integration = loads_json(integration_text)
        assert plan_a.target.fingerprint in integration["targets"]
        assert new_fingerprint in integration["targets"]
        assert str(target_b) not in integration_text
        assert str(target_a) not in integration_text
        project_text = (store_two.root / "project.json").read_text(encoding="utf-8")
        assert str(target_b) not in project_text
    finally:
        store_two.close()


def test_write_failure_rolls_back(exporter, store, target, monkeypatch):
    approve_asset(store, "BG01")
    approve_asset(store, "CH-NI")
    (target / "assets").mkdir()
    original_bg = b"old BG01 bytes"
    original_ch = b"old CH-NI bytes"
    (target / "assets" / "BG01.png").write_bytes(original_bg)
    (target / "assets" / "CH-NI.png").write_bytes(original_ch)
    unrelated = target / "notes.txt"
    unrelated.write_bytes(b"unrelated")
    before = tree_snapshot(target)
    events_path = store.paths.events
    events_before = events_path.read_bytes()
    integration_path = store.paths.integration_file("original")
    assert not integration_path.exists()

    plan = exporter.preview("original", target)
    assert [action.kind for action in plan.actions] == [
        SyncActionKind.UPDATE,
        SyncActionKind.UPDATE,
    ]
    assert plan.confirm().allow_deletions is False

    real_replace = os.replace
    target_replacements: list[Path] = []

    def failing_replace(source, destination, *args, **kwargs):
        destination_path = Path(destination)
        try:
            destination_path.relative_to(target)
        except ValueError:
            return real_replace(source, destination, *args, **kwargs)
        target_replacements.append(destination_path)
        if len(target_replacements) >= 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(integration_base.os, "replace", failing_replace)
    with pytest.raises(IntegrityError):
        exporter.apply(plan, plan.confirm())
    monkeypatch.undo()

    assert tree_snapshot(target) == before
    assert events_path.read_bytes() == events_before
    assert not integration_path.exists()
    leftover = [
        path
        for path in target.parent.iterdir()
        if path.name.startswith(f".{target.name}.")
    ]
    assert leftover == []


def test_write_failure_removes_created_files(exporter, store, target, monkeypatch):
    approve_asset(store, "BG01")
    approve_asset(store, "CH-NI")
    before = tree_snapshot(target)
    events_before = store.paths.events.read_bytes()
    plan = exporter.preview("original", target)

    real_replace = os.replace
    target_replacements: list[Path] = []

    def failing_replace(source, destination, *args, **kwargs):
        destination_path = Path(destination)
        try:
            destination_path.relative_to(target)
        except ValueError:
            return real_replace(source, destination, *args, **kwargs)
        target_replacements.append(destination_path)
        if len(target_replacements) >= 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(integration_base.os, "replace", failing_replace)
    with pytest.raises(IntegrityError):
        exporter.apply(plan, plan.confirm())
    monkeypatch.undo()

    assert tree_snapshot(target) == before
    assert store.paths.events.read_bytes() == events_before
    assert not store.paths.integration_file("original").exists()
    assert [
        path
        for path in target.parent.iterdir()
        if path.name.startswith(f".{target.name}.")
    ] == []


def test_metadata_write_failure_rolls_back_external_writes(
    exporter, store, target, monkeypatch
):
    approve_asset(store, "BG01")
    (target / "assets").mkdir()
    original = b"original external bytes"
    destination = target / "assets" / "BG01.png"
    destination.write_bytes(original)
    before = tree_snapshot(target)
    events_before = store.paths.events.read_bytes()
    integration_path = store.paths.integration_file("original")
    plan = exporter.preview("original", target)
    assert [action.kind for action in plan.actions] == [SyncActionKind.UPDATE]

    def failing_write(path, text):
        raise IntegrityError("simulated metadata write failure")

    monkeypatch.setattr(
        "assetgen.integrations.generic.atomic_write_text", failing_write
    )
    with pytest.raises(IntegrityError):
        exporter.apply(plan, plan.confirm())
    monkeypatch.undo()

    assert tree_snapshot(target) == before
    assert destination.read_bytes() == original
    assert events_path_bytes(store) == events_before
    assert not integration_path.exists()
    assert [
        path
        for path in target.parent.iterdir()
        if path.name.startswith(f".{target.name}.")
    ] == []


def events_path_bytes(store: ProjectStore) -> bytes:
    return store.paths.events.read_bytes()


def parse_manifest(text: str) -> list[dict[str, str]]:
    lines = text.splitlines()
    assert lines[0].startswith("#")
    data_start = next(
        index for index, line in enumerate(lines) if line.startswith("sha256\t")
    )
    columns = lines[data_start].split("\t")
    rows = []
    for line in lines[data_start + 1 :]:
        if line == "" or line.startswith("#"):
            continue
        values = line.split("\t")
        assert len(values) == len(columns)
        rows.append(dict(zip(columns, values)))
    return rows


def test_export_zip_produces_manifest_with_hashes(exporter, store, tmp_path):
    bg_approval = approve_asset(store, "BG01")
    ch_approval = approve_asset(store, "CH-NI")
    zip_path = tmp_path / "bundle.zip"

    result = exporter.export_zip("original", zip_path)
    assert zip_path.is_file()
    assert result.set_id == "original"
    assert result.zip_path == zip_path
    assert result.missing_approvals == ("BG02",)

    with zipfile.ZipFile(zip_path, "r") as archive:
        assert sorted(archive.namelist()) == [
            "assets/BG01.png",
            "assets/CH-NI.png",
            "manifest.txt",
        ]
        bg_export = (store.root / bg_approval.export_path).read_bytes()
        ch_export = (store.root / ch_approval.export_path).read_bytes()
        assert archive.read("assets/BG01.png") == bg_export
        assert archive.read("assets/CH-NI.png") == ch_export
        manifest_bytes = archive.read("manifest.txt")
        manifest = manifest_bytes.decode("utf-8")
        assert "\r" not in manifest
        assert manifest.endswith("\n")
        rows = parse_manifest(manifest)
        by_destination = {row["destination"]: row for row in rows}
        assert set(by_destination) == {"assets/BG01.png", "assets/CH-NI.png"}
        for destination, row in by_destination.items():
            data = archive.read(destination)
            assert row["sha256"] == sha256(data)
            assert int(row["bytes"]) == len(data)
            assert row["sha256"] in (
                bg_approval.export_sha256,
                ch_approval.export_sha256,
            )
        assert str(store.root) not in manifest
        assert str(tmp_path) not in manifest
        assert "BG02" not in manifest


def test_export_zip_refuses_symlink_output_and_preserves_existing_archive(
    exporter, store, tmp_path, monkeypatch
):
    approve_asset(store, "BG01")
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"untouched")
    link = tmp_path / "link.zip"
    link.symlink_to(outside)
    with pytest.raises((IntegrityError, ValidationFailed)):
        exporter.export_zip("original", link)
    assert outside.read_bytes() == b"untouched"

    zip_path = tmp_path / "bundle.zip"
    first = exporter.export_zip("original", zip_path)
    first_bytes = zip_path.read_bytes()
    assert first.entries

    real_replace = os.replace

    def failing_replace(source, destination, *args, **kwargs):
        if Path(destination) == zip_path:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr("assetgen.integrations.generic.os.replace", failing_replace)
    with pytest.raises(IntegrityError):
        exporter.export_zip("original", zip_path)
    monkeypatch.undo()
    assert zip_path.read_bytes() == first_bytes
    leftovers = [
        path
        for path in tmp_path.iterdir()
        if path.name.startswith(f".{zip_path.name}.")
    ]
    assert leftovers == []


def test_export_does_not_leak_credentials_or_absolute_paths(
    exporter, store, target, tmp_path, monkeypatch
):
    secret = "sk-export-secret-12345"
    monkeypatch.setenv("OPENROUTER_API_KEY", secret)
    approve_asset(store, "BG01")
    plan = exporter.preview("original", target)
    exporter.apply(plan, plan.confirm())
    zip_path = tmp_path / "bundle.zip"
    exporter.export_zip("original", zip_path)

    integration_text = store.paths.integration_file("original").read_text(
        encoding="utf-8"
    )
    events_text = store.paths.events.read_text(encoding="utf-8")
    with zipfile.ZipFile(zip_path, "r") as archive:
        manifest = archive.read("manifest.txt").decode("utf-8")
    for text in (integration_text, events_text, manifest):
        assert secret not in text
        assert str(store.root) not in text
        assert str(target) not in text
    assert secret not in (store.root / "project.json").read_text(encoding="utf-8")
