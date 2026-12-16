"""Exit Wound repository preview, register order, conflicts, and deletion tests."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from assetgen.approval import ApprovalService
from assetgen.domain.errors import (
    ConflictError,
    IntegrityError,
    SyncConflict,
    ValidationFailed,
)
from assetgen.formats.jsonio import loads_json
from assetgen.generation import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.importers import ExitWoundImporter
from assetgen.integrations import (
    SyncActionKind,
    SyncConfirmation,
    SyncPlan,
    SyncReport,
    TargetLink,
)
from assetgen.integrations.exitwound import ExitWoundSynchronizer
from assetgen.integrations.targets import target_fingerprint
from assetgen.media.figures import figure_rows
from assetgen.project.store import ProjectStore

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "exitwound"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))

from synthetic_common import png_bytes  # noqa: E402
from synthetic_current import build_current_checkout  # noqa: E402

REGISTER_DESTS = (
    "game/content/assets.json",
    "assets/approvals.json",
    "assets/source/provenance.json",
    "licenses/assets.json",
)
EXPORT_DESTS = {
    "REF-PC": "assets/references/REF-PC.png",
    "REF-NI": "assets/references/REF-NI.png",
    "BG01": "game/images/backgrounds/BG01.webp",
    "CH-NI-neutral": "game/images/characters/CH-NI-neutral.png",
}
SOURCE_DESTS = {
    asset_id: f"assets/source/{asset_id}.png" for asset_id in EXPORT_DESTS
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256(Path(path).read_bytes())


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
    store = ProjectStore.open(destination, writable=True)
    try:
        yield store, ExitWoundSynchronizer(store), target, source, info
    finally:
        store.close()


def record_attempt(
    store: ProjectStore,
    set_id: str,
    asset_id: str,
    data: bytes,
    *,
    number: int,
) -> None:
    inventory = store.inventory_hash()
    recorder = AttemptRecorder(store)
    handle = recorder.begin(
        set_id,
        asset_id,
        prompt=f"attempt {number}",
        attempt_number=number,
    )
    recorder.complete(
        handle,
        provider="openrouter",
        model="test/model",
        elapsed_s=0.5,
        cost_usd=Decimal("0.01"),
        images=(ProviderImage(data, "image/png"),),
        specification={
            "asset": {"id": asset_id},
            "inventory_sha256": inventory,
        },
        inventory_sha256=inventory,
    )


def test_preview_and_apply_sync_files_registers_and_figures(project):
    store, sync, target, source, info = project
    integration_path = store.paths.integration_file("main")
    integration_before = loads_json(integration_path.read_text(encoding="utf-8"))
    # Force one target export to be recreated and keep the source masters in
    # place so the plan spans CREATE and RETAIN actions.
    (target / EXPORT_DESTS["BG01"]).unlink()

    plan = sync.preview("main", target)

    assert isinstance(plan, SyncPlan)
    assert plan.set_id == "main"
    assert plan.mirror is False
    assert plan.conflicts == ()
    assert plan.missing_approvals == ()
    assert plan.target_validated is False
    actions = {action.destination: action for action in plan.actions}
    expected = set(EXPORT_DESTS.values()) | set(SOURCE_DESTS.values()) | set(REGISTER_DESTS)
    assert set(actions) == expected
    assert actions[EXPORT_DESTS["BG01"]].kind is SyncActionKind.CREATE
    assert actions[EXPORT_DESTS["BG01"]].asset_id == "BG01"
    assert actions[EXPORT_DESTS["REF-PC"]].kind is SyncActionKind.RETAIN
    assert actions[SOURCE_DESTS["REF-PC"]].kind is SyncActionKind.RETAIN
    assert actions["game/content/assets.json"].kind is SyncActionKind.UPDATE
    assert actions["assets/approvals.json"].kind is SyncActionKind.UPDATE
    assert actions["licenses/assets.json"].kind is SyncActionKind.UPDATE
    assert actions["assets/source/provenance.json"].kind is SyncActionKind.RETAIN
    assert all(actions[rel].source_path is None for rel in REGISTER_DESTS)

    confirmation = plan.confirm()
    report = sync.apply(plan, confirmation)

    assert isinstance(report, SyncReport)
    assert report.set_id == "main"
    assert report.plan_hash == plan.plan_hash
    assert report.actions == plan.actions
    assert report.conflicts == ()
    assert report.mirror is False
    assert report.target_validated is True
    assert report.missing_approvals == ()

    state = store.load_state("main")
    for asset_id, destination in EXPORT_DESTS.items():
        approval = state.asset_state(asset_id).approval
        assert approval is not None
        export_bytes = (store.root / approval.export_path).read_bytes()
        assert (target / destination).read_bytes() == export_bytes
        assert sha256_file(target / destination) == approval.export_sha256
    for asset_id, destination in SOURCE_DESTS.items():
        meta = integration_before["assets"][asset_id]["source_master"]
        assert (target / destination).read_bytes() == (
            store.root / meta["path"]
        ).read_bytes()
        assert sha256_file(target / destination) == meta["sha256"]

    manifest = loads_json(
        (target / "game/content/assets.json").read_text(encoding="utf-8")
    )
    assert [entry["id"] for entry in manifest] == [
        entry["id"]
        for entry in integration_before["registers"]["game/content/assets.json"]["entries"]
    ]
    manifest_by_id = {entry["id"]: entry for entry in manifest}
    for asset_id, entry in manifest_by_id.items():
        approval = state.asset_state(asset_id).approval
        assert entry["approval"] == "APPROVED"
        assert entry["sha256"] == approval.export_sha256
        if asset_id == "CH-NI-neutral":
            rows = figure_rows(store.root / approval.export_path)
            assert (entry["crown_row"], entry["base_row"]) == (
                rows.crown_row,
                rows.base_row,
            )
            assert entry["crown_row"] < entry["base_row"] < entry["height"]
        else:
            assert "crown_row" not in entry
            assert "base_row" not in entry

    approvals = loads_json(
        (target / "assets/approvals.json").read_text(encoding="utf-8")
    )
    assert [entry["asset_id"] for entry in approvals] == [
        entry["asset_id"]
        for entry in integration_before["registers"]["assets/approvals.json"]["entries"]
    ]
    approvals_by_id = {entry["asset_id"]: entry for entry in approvals}
    licenses = loads_json(
        (target / "licenses/assets.json").read_text(encoding="utf-8")
    )
    assert [entry["asset_id"] for entry in licenses] == [
        entry["asset_id"]
        for entry in integration_before["registers"]["licenses/assets.json"]["entries"]
    ]
    licenses_by_id = {entry["asset_id"]: entry for entry in licenses}
    provenance = loads_json(
        (target / "assets/source/provenance.json").read_text(encoding="utf-8")
    )
    assert [entry["asset_id"] for entry in provenance] == [
        entry["asset_id"]
        for entry in integration_before["registers"]["assets/source/provenance.json"][
            "entries"
        ]
    ]
    for asset_id, entry in approvals_by_id.items():
        approval = state.asset_state(asset_id).approval
        assert entry["asset_id"] == asset_id
        assert entry["source_sha256"] == (
            sha256_file(store.root / integration_before["assets"][asset_id]["source_master"]["path"])
        )
        assert entry["export_sha256"] == approval.export_sha256
        assert entry["approved_by"] == approval.actor
        assert entry["source_version"] == approval.model
        assert entry["license_note"] == licenses_by_id[asset_id]["license_note"]
        assert entry["prompt_id"] == asset_id
        assert entry["approved_date"] == "2026-12-01"
        if asset_id == "BG01":
            assert entry["reference_hashes"] == {
                "REF-PC": approvals_by_id["REF-PC"]["source_sha256"]
            }
        elif asset_id == "CH-NI-neutral":
            assert entry["reference_hashes"] == {
                "REF-NI": approvals_by_id["REF-NI"]["source_sha256"]
            }
        else:
            assert entry["reference_hashes"] == {}
    for entry in provenance:
        assert entry["path"] == SOURCE_DESTS[entry["asset_id"]]

    integration_after = loads_json(integration_path.read_text(encoding="utf-8"))
    record = integration_after["targets"][plan.target.fingerprint]
    assert record["adapter_id"] == "exitwound"
    assert record["last_plan_hash"] == plan.plan_hash
    assert set(record["files"]) == expected
    for destination in expected:
        assert record["files"][destination]["sha256"] == sha256_file(
            target / destination
        )
    for rel in REGISTER_DESTS:
        snapshot = integration_after["registers"][rel]
        assert [entry.get("id") or entry.get("asset_id") for entry in snapshot["entries"]] == snapshot["order"]

    events = store.events.read()
    assert events[-1].type == "export.synced"
    payload = events[-1].payload
    assert payload["set_id"] == "main"
    assert payload["adapter_id"] == "exitwound"
    assert payload["target_fingerprint"] == plan.target.fingerprint
    assert payload["plan_hash"] == plan.plan_hash
    assert payload["mirror"] is False
    assert payload["before_hashes"][EXPORT_DESTS["BG01"]] is None
    assert payload["after_hashes"][EXPORT_DESTS["BG01"]] == state.asset_state(
        "BG01"
    ).approval.export_sha256

    metadata_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (
            integration_path,
            store.paths.events,
            store.paths.project,
        )
    )
    assert str(target) not in metadata_text
    assert str(target.resolve()) not in metadata_text
    assert str(source) not in metadata_text

    before_second = tree_snapshot(target)
    second = sync.preview("main", target)
    assert second.target_validated is True
    assert second.conflicts == ()
    assert all(
        action.kind is SyncActionKind.RETAIN for action in second.actions
    )
    second_report = sync.apply(second, second.confirm())
    assert second_report.retains == second.actions
    assert tree_snapshot(target) == before_second
    assert sibling_temps(target) == []


def test_copied_entry_is_appended_to_register_end(project):
    store, sync, target, _source, _info = project
    integration_path = store.paths.integration_file("main")

    # Revoking before the first sync removes the asset's entry from the
    # captured register snapshot; a later approval (like a group copy) must be
    # appended at the end instead of returning to its old position.
    ApprovalService(store).revoke("main", "REF-NI", actor="operator")
    first = sync.preview("main", target)
    assert "REF-NI" in first.missing_approvals
    sync.apply(first, first.confirm())

    first_integration = loads_json(integration_path.read_text(encoding="utf-8"))
    assert [
        entry["asset_id"]
        for entry in first_integration["registers"]["assets/approvals.json"]["entries"]
    ] == ["REF-PC", "BG01", "CH-NI-neutral"]
    first_manifest = loads_json(
        (target / "game/content/assets.json").read_text(encoding="utf-8")
    )
    assert [entry["id"] for entry in first_manifest] == [
        "BG01",
        "REF-PC",
        "REF-NI",
        "CH-NI-neutral",
    ]
    ni_entry = next(entry for entry in first_manifest if entry["id"] == "REF-NI")
    assert ni_entry["approval"] == "DEVELOPMENT"
    assert ni_entry["sha256"] is None

    record_attempt(
        store,
        "main",
        "REF-NI",
        png_bytes(color=(40, 200, 30, 255)),
        number=2,
    )
    ApprovalService(store).approve(
        "main",
        "REF-NI",
        2,
        actor="copy operator",
        acknowledged_warnings=("dimensions_mismatch",),
    )

    second = sync.preview("main", target)
    assert second.missing_approvals == ()
    report = sync.apply(second, second.confirm())
    assert report.updates

    approvals = loads_json(
        (target / "assets/approvals.json").read_text(encoding="utf-8")
    )
    assert [entry["asset_id"] for entry in approvals] == [
        "REF-PC",
        "BG01",
        "CH-NI-neutral",
        "REF-NI",
    ]
    assert approvals[-1]["approved_by"] == "copy operator"
    provenance = loads_json(
        (target / "assets/source/provenance.json").read_text(encoding="utf-8")
    )
    assert [entry["asset_id"] for entry in provenance] == [
        "REF-PC",
        "BG01",
        "CH-NI-neutral",
        "REF-NI",
    ]
    licenses = loads_json(
        (target / "licenses/assets.json").read_text(encoding="utf-8")
    )
    assert [entry["asset_id"] for entry in licenses] == [
        "BG01",
        "REF-PC",
        "CH-NI-neutral",
        "REF-NI",
    ]
    manifest = loads_json(
        (target / "game/content/assets.json").read_text(encoding="utf-8")
    )
    assert [entry["id"] for entry in manifest] == [
        "BG01",
        "REF-PC",
        "REF-NI",
        "CH-NI-neutral",
    ]
    ni_entry = next(entry for entry in manifest if entry["id"] == "REF-NI")
    assert ni_entry["approval"] == "APPROVED"
    approval = ApprovalService(store).current_approval("main", "REF-NI")
    assert ni_entry["sha256"] == approval.export_sha256
    assert (target / EXPORT_DESTS["REF-NI"]).read_bytes() == (
        store.root / approval.export_path
    ).read_bytes()


def test_figure_backfill_is_bound_to_export_hash(project):
    store, sync, target, _source, _info = project
    integration = loads_json(
        store.paths.integration_file("main").read_text(encoding="utf-8")
    )
    captured = next(
        entry
        for entry in integration["registers"]["game/content/assets.json"]["entries"]
        if entry["id"] == "CH-NI-neutral"
    )
    assert (captured["crown_row"], captured["base_row"]) == (1, 6)

    plan = sync.preview("main", target)
    sync.apply(plan, plan.confirm())

    approval = ApprovalService(store).current_approval("main", "CH-NI-neutral")
    export_path = store.root / approval.export_path
    export_sha = sha256_file(export_path)
    assert export_sha == approval.export_sha256
    rows = figure_rows(export_path)
    manifest = loads_json(
        (target / "game/content/assets.json").read_text(encoding="utf-8")
    )
    entry = next(item for item in manifest if item["id"] == "CH-NI-neutral")
    assert entry["sha256"] == export_sha
    assert (entry["crown_row"], entry["base_row"]) == (rows.crown_row, rows.base_row)
    assert (entry["crown_row"], entry["base_row"]) == (0, 7)

    # A changed export that no longer matches the recorded approval hash can
    # never be measured/backfilled, and nothing is written to the checkout.
    target_before = tree_snapshot(target)
    integration_before = store.paths.integration_file("main").read_bytes()
    events_before = store.paths.events.read_bytes()
    export_path.write_bytes(export_path.read_bytes() + b"tamper")
    with pytest.raises(IntegrityError):
        sync.preview("main", target)
    assert tree_snapshot(target) == target_before
    assert store.paths.integration_file("main").read_bytes() == integration_before
    assert store.paths.events.read_bytes() == events_before


def test_external_hash_conflicts_stop(project):
    store, sync, target, _source, _info = project
    first = sync.preview("main", target)
    sync.apply(first, first.confirm())

    export_path = target / EXPORT_DESTS["BG01"]
    external_export = b"external edit of BG01"
    export_path.write_bytes(external_export)
    register_path = target / "assets/approvals.json"
    register_data = loads_json(register_path.read_text(encoding="utf-8"))
    register_data[0]["license_note"] = "externally edited note"
    register_path.write_text(
        json.dumps(register_data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    external_register_sha = sha256_file(register_path)

    plan = sync.preview("main", target)

    assert plan.target_validated is True
    conflicts = {conflict.destination: conflict for conflict in plan.conflicts}
    assert set(conflicts) == {EXPORT_DESTS["BG01"], "assets/approvals.json"}
    assert conflicts[EXPORT_DESTS["BG01"]].actual_sha256 == sha256(external_export)
    assert conflicts[EXPORT_DESTS["BG01"]].asset_id == "BG01"
    assert conflicts["assets/approvals.json"].actual_sha256 == external_register_sha
    assert all(
        action.destination not in conflicts for action in plan.actions
    )
    with pytest.raises(SyncConflict):
        plan.confirm()
    before = tree_snapshot(target)
    with pytest.raises(SyncConflict):
        sync.apply(plan, SyncConfirmation(plan.plan_hash, False))
    assert tree_snapshot(target) == before
    assert export_path.read_bytes() == external_export
    assert register_path.read_bytes() == before["assets/approvals.json"]


def test_first_sync_external_changes_conflict(project):
    store, sync, target, _source, _info = project
    target_export = target / EXPORT_DESTS["REF-NI"]
    tampered = b"someone changed the checkout before first sync"
    target_export.write_bytes(tampered)
    register_path = target / "assets/approvals.json"
    register_data = loads_json(register_path.read_text(encoding="utf-8"))
    register_data[0]["approved_by"] = "External editor"
    register_path.write_text(
        json.dumps(register_data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    plan = sync.preview("main", target)

    assert plan.target_validated is False
    conflict_destinations = {conflict.destination for conflict in plan.conflicts}
    assert EXPORT_DESTS["REF-NI"] in conflict_destinations
    assert "assets/approvals.json" in conflict_destinations
    before = tree_snapshot(target)
    with pytest.raises(SyncConflict):
        sync.apply(plan, SyncConfirmation(plan.plan_hash, False))
    assert tree_snapshot(target) == before
    assert target_export.read_bytes() == tampered


def test_incomplete_set_deletion_preview_is_gated(project):
    store, sync, target, _source, _info = project
    first = sync.preview("main", target)
    sync.apply(first, first.confirm())
    unrelated = target / "notes.txt"
    unrelated.write_bytes(b"keep me")

    ApprovalService(store).revoke("main", "BG01", actor="operator")

    additive = sync.preview("main", target)
    assert additive.mirror is False
    assert additive.missing_approvals == ("BG01",)
    assert additive.deletions == ()
    assert additive.conflicts == ()
    sync.apply(additive, additive.confirm())
    assert (target / EXPORT_DESTS["BG01"]).is_file()
    assert (target / SOURCE_DESTS["BG01"]).is_file()
    assert unrelated.read_bytes() == b"keep me"

    mirror = sync.preview("main", target, mirror_incomplete=True)
    assert mirror.mirror is True
    assert mirror.missing_approvals == ("BG01",)
    deletions = {action.destination: action for action in mirror.deletions}
    assert set(deletions) == {EXPORT_DESTS["BG01"], SOURCE_DESTS["BG01"]}
    for action in deletions.values():
        assert action.kind is SyncActionKind.DELETE
        assert action.expected_target_sha256 == sha256_file(target / action.destination)
        assert action.target_sha256 is None
        assert action.asset_id == "BG01"
    with pytest.raises(ValidationFailed):
        mirror.confirm()
    with pytest.raises(ValidationFailed):
        sync.apply(mirror, SyncConfirmation(mirror.plan_hash, False))
    assert (target / EXPORT_DESTS["BG01"]).is_file()
    assert (target / SOURCE_DESTS["BG01"]).is_file()

    report = sync.apply(mirror, mirror.confirm(allow_deletions=True))
    assert report.deletions == mirror.deletions
    assert not (target / EXPORT_DESTS["BG01"]).exists()
    assert not (target / SOURCE_DESTS["BG01"]).exists()
    assert unrelated.read_bytes() == b"keep me"
    assert (target / EXPORT_DESTS["REF-PC"]).is_file()
    integration = loads_json(
        store.paths.integration_file("main").read_text(encoding="utf-8")
    )
    files = integration["targets"][mirror.target.fingerprint]["files"]
    assert EXPORT_DESTS["BG01"] not in files
    assert SOURCE_DESTS["BG01"] not in files


def test_mirror_incomplete_refused_on_unvalidated_target(project):
    store, sync, target, _source, _info = project
    before = tree_snapshot(target)
    integration_before = store.paths.integration_file("main").read_bytes()
    events_before = store.paths.events.read_bytes()

    with pytest.raises(SyncConflict):
        sync.preview("main", target, mirror_incomplete=True)

    assert tree_snapshot(target) == before
    assert store.paths.integration_file("main").read_bytes() == integration_before
    assert store.paths.events.read_bytes() == events_before
    assert sync.preview("main", target).mirror is False


def test_symlink_escape_is_refused(project):
    store, sync, target, _source, _info = project
    outside = target.parent / "outside"
    shutil.move(str(target / "assets"), str(outside))
    # Invalid JSON ensures a read through the symlink would fail with a
    # different error instead of the symlink refusal.
    (outside / "approvals.json").write_bytes(b"{not json")
    outside_before = tree_snapshot(outside)
    events_before = store.paths.events.read_bytes()
    (target / "assets").symlink_to(outside, target_is_directory=True)

    with pytest.raises(SyncConflict):
        sync.preview("main", target)

    assert tree_snapshot(outside) == outside_before
    assert store.paths.events.read_bytes() == events_before
    integration = loads_json(
        store.paths.integration_file("main").read_text(encoding="utf-8")
    )
    assert not integration.get("targets")
    assert sibling_temps(target) == []


def test_project_source_and_export_hashes_are_verified(project):
    store, sync, target, _source, _info = project
    integration = loads_json(
        store.paths.integration_file("main").read_text(encoding="utf-8")
    )
    target_before = tree_snapshot(target)
    events_before = store.paths.events.read_bytes()
    integration_before = store.paths.integration_file("main").read_bytes()

    source_file = store.root / integration["assets"]["REF-NI"]["source_master"]["path"]
    original_source = source_file.read_bytes()
    source_file.write_bytes(original_source + b"tamper")
    with pytest.raises(IntegrityError):
        sync.preview("main", target)
    assert tree_snapshot(target) == target_before
    assert store.paths.integration_file("main").read_bytes() == integration_before
    assert store.paths.events.read_bytes() == events_before
    source_file.write_bytes(original_source)

    approval = ApprovalService(store).current_approval("main", "BG01")
    export_file = store.root / approval.export_path
    export_file.write_bytes(export_file.read_bytes() + b"tamper")
    with pytest.raises(IntegrityError):
        sync.preview("main", target)
    assert tree_snapshot(target) == target_before
    assert store.paths.events.read_bytes() == events_before


def test_target_repository_structure_is_validated(project, tmp_path):
    store, sync, target, _source, _info = project
    empty = tmp_path / "empty-target"
    empty.mkdir()
    with pytest.raises(ValidationFailed):
        sync.preview("main", empty)

    broken = tmp_path / "broken-target"
    shutil.copytree(target, broken)
    (broken / "licenses/assets.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(IntegrityError):
        sync.preview("main", broken)
    assert tree_snapshot(empty) == {}


def test_stale_plan_and_mismatched_confirmation_are_refused(project):
    store, sync, target, _source, _info = project
    plan = sync.preview("main", target)
    before = tree_snapshot(target)
    integration_before = store.paths.integration_file("main").read_bytes()

    with pytest.raises(ConflictError):
        sync.apply(plan, SyncConfirmation("0" * 64, False))
    assert tree_snapshot(target) == before

    ApprovalService(store).revoke("main", "BG01", actor="operator")
    after_revoke_events = store.paths.events.read_bytes()
    with pytest.raises(ConflictError):
        sync.apply(plan, plan.confirm())
    assert tree_snapshot(target) == before
    assert store.paths.integration_file("main").read_bytes() == integration_before
    assert store.paths.events.read_bytes() == after_revoke_events


def test_first_preview_is_complete_for_a_newly_linked_checkout(
    project, tmp_path
):
    store, sync, _target, _source, _info = project
    fresh = tmp_path / "fresh-checkout"
    for rel in (
        "game/content",
        "assets/source",
        "licenses",
    ):
        (fresh / rel).mkdir(parents=True)
    for rel in (
        "game/content/assets.json",
        "assets/approvals.json",
        "assets/source/provenance.json",
        "licenses/assets.json",
    ):
        (fresh / rel).write_text("[]\n", encoding="utf-8")

    plan = sync.preview("main", fresh)
    assert plan.conflicts == ()
    assert plan.target_validated is False
    assert all(action.kind is not SyncActionKind.RETAIN for action in plan.actions)
    report = sync.apply(plan, plan.confirm())
    assert report.target_validated is True
    assert all((fresh / destination).is_file() for destination in EXPORT_DESTS.values())
    assert all((fresh / destination).is_file() for destination in SOURCE_DESTS.values())
    approvals = loads_json(
        (fresh / "assets/approvals.json").read_text(encoding="utf-8")
    )
    assert [entry["asset_id"] for entry in approvals] == [
        "REF-NI",
        "REF-PC",
        "BG01",
        "CH-NI-neutral",
    ]


def test_first_sync_all_four_registers_external_edits_conflict(project):
    store, sync, target, _source, _info = project
    for rel in REGISTER_DESTS:
        path = target / rel
        entries = loads_json(path.read_text(encoding="utf-8"))
        entries[0]["external_edit"] = f"edited-{rel}"
        path.write_text(
            json.dumps(entries, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    before_target = tree_snapshot(target)
    integration_path = store.paths.integration_file("main")
    before_integration = integration_path.read_bytes()
    before_events = store.paths.events.read_bytes()

    plan = sync.preview("main", target)

    assert plan.target_validated is False
    assert {conflict.destination for conflict in plan.conflicts} == set(
        REGISTER_DESTS
    )
    assert all(
        action.destination not in REGISTER_DESTS for action in plan.actions
    )
    with pytest.raises(SyncConflict):
        sync.apply(plan, SyncConfirmation(plan.plan_hash, False))
    assert tree_snapshot(target) == before_target
    assert integration_path.read_bytes() == before_integration
    assert store.paths.events.read_bytes() == before_events


def test_new_approval_with_incomplete_import_metadata_uses_attempt_master(
    project,
):
    store, sync, target, _source, _info = project
    integration_path = store.paths.integration_file("main")
    raw = loads_json(integration_path.read_text(encoding="utf-8"))
    meta = raw["assets"]["REF-NI"]
    previous_source = (
        store.root / meta["source_master"]["path"]
    ).read_bytes()
    meta.pop("approval_record", None)
    if isinstance(meta.get("export"), dict):
        for key in ("sha256", "recorded_sha256"):
            meta["export"].pop(key, None)
    integration_path.write_text(
        json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    new_master = png_bytes(color=(17, 203, 91, 255))
    assert new_master != previous_source
    record_attempt(store, "main", "REF-NI", new_master, number=2)
    ApprovalService(store).approve(
        "main",
        "REF-NI",
        2,
        actor="operator",
        acknowledged_warnings=("dimensions_mismatch",),
    )
    approval = ApprovalService(store).current_approval("main", "REF-NI")
    assert approval is not None
    assert approval.master_sha256 == sha256(new_master)
    assert approval.master_sha256 != sha256(previous_source)

    plan = sync.preview("main", target)
    assert plan.conflicts == ()
    sync.apply(plan, plan.confirm())

    assert (target / "assets/source/REF-NI.png").read_bytes() == new_master
    approvals = loads_json(
        (target / "assets/approvals.json").read_text(encoding="utf-8")
    )
    entry = next(
        item for item in approvals if item["asset_id"] == "REF-NI"
    )
    assert entry["source_sha256"] == approval.master_sha256
    assert entry["export_sha256"] == approval.export_sha256
    manifest = loads_json(
        (target / "game/content/assets.json").read_text(encoding="utf-8")
    )
    manifest_entry = next(
        item for item in manifest if item["id"] == "REF-NI"
    )
    assert manifest_entry["sha256"] == approval.export_sha256


def test_forged_target_link_fields_are_refused(project):
    store, sync, target, _source, _info = project
    config = store.load_config()
    fingerprint = target_fingerprint(target)
    valid = TargetLink(
        project_uuid=config.project_uuid,
        adapter_id="exitwound",
        root=target,
        fingerprint=fingerprint,
    )
    forged_links = (
        TargetLink(
            project_uuid="11111111-1111-1111-1111-111111111111",
            adapter_id="exitwound",
            root=target,
            fingerprint=fingerprint,
        ),
        TargetLink(
            project_uuid=config.project_uuid,
            adapter_id="folder-export",
            root=target,
            fingerprint=fingerprint,
        ),
        TargetLink(
            project_uuid=config.project_uuid,
            adapter_id="exitwound",
            root=target,
            fingerprint="0" * 64,
        ),
    )
    before_target = tree_snapshot(target)
    integration_path = store.paths.integration_file("main")
    before_integration = integration_path.read_bytes()
    before_events = store.paths.events.read_bytes()

    for forged in forged_links:
        with pytest.raises(ValidationFailed):
            sync.preview("main", forged)

    plan = sync.preview("main", valid)
    forged_plan = SyncPlan(
        set_id=plan.set_id,
        target=forged_links[-1],
        mirror=plan.mirror,
        actions=plan.actions,
        conflicts=plan.conflicts,
        missing_approvals=plan.missing_approvals,
        target_validated=plan.target_validated,
    )
    with pytest.raises(ValidationFailed):
        sync.apply(
            forged_plan,
            SyncConfirmation(forged_plan.plan_hash, False),
        )

    assert tree_snapshot(target) == before_target
    assert integration_path.read_bytes() == before_integration
    assert store.paths.events.read_bytes() == before_events
