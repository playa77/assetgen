"""Tests for generic folder export synchronization dialog behavior."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

from assetgen.approval import ApprovalService
from assetgen.formats.inventory import write_inventory
from assetgen.generation import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.integrations import (
    GenericFolderExporter,
    SyncActionKind,
    SyncReport,
    TargetService,
    target_fingerprint,
)
from assetgen.integrations import base as integration_base
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import MutationGate
from assetgen.ui.project import ProjectWorkspace, SyncDialog
from assetgen.ui.theme import ThemeManager
from assetgen.ui.workers import JobController
from PySide6.QtTest import QSignalSpy

from .conftest import GROUPS, default_assets, png_bytes, tree_snapshot


def _approve(store, asset_id, number=1):
    ApprovalService(store).approve("original", asset_id, number, actor="Operator")


def _integration_root_text(store) -> str:
    files = [
        store.paths.project,
        store.paths.events,
        store.paths.integration_file("original"),
    ]
    return "\n".join(
        path.read_text(encoding="utf-8") for path in files if path.is_file()
    )


def test_connect_reconnect_disconnect_use_injectable_chooser_and_settings_only(
    qapp, make_store, make_target, make_settings
):
    store = make_store()
    target_a = make_target("target-a")
    target_b = make_target("target-b")
    (target_a / "keep.txt").write_bytes(b"external content a")
    (target_b / "keep.txt").write_bytes(b"external content b")
    before_a = tree_snapshot(target_a)
    before_b = tree_snapshot(target_b)
    settings = make_settings()
    choices = [target_a, target_b]
    calls: list[int] = []

    def chooser():
        calls.append(1)
        return choices.pop(0) if choices else None

    def fingerprint(root: Path) -> str:
        return f"lineage-{Path(root).name}"

    dialog = SyncDialog(
        store,
        settings,
        folder_chooser=chooser,
        fingerprint=fingerprint,
    )
    assert dialog.current_link is None
    assert "No target folder connected" in dialog.target_status_label.text()
    assert not dialog.preview_button.isEnabled()
    assert not dialog.disconnect_button.isEnabled()

    dialog.connect_button.click()
    qapp.processEvents()
    assert len(calls) == 1
    assert dialog.current_link is not None
    assert dialog.current_link.root == target_a
    assert dialog.current_link.fingerprint == "lineage-target-a"
    assert str(target_a) in dialog.target_status_label.text()
    assert "lineage-target-a" in dialog.target_status_label.text()
    assert (
        settings.get_external_root(
            store.load_config().project_uuid, "folder-export"
        )
        == str(target_a)
    )
    assert tree_snapshot(target_a) == before_a
    assert str(target_a) not in _integration_root_text(store)
    assert dialog.connect_button.text() == "Reconnect target folder"

    # Reconnecting a new target root replaces the stored link and lineage.
    dialog.connect_button.click()
    qapp.processEvents()
    assert len(calls) == 2
    assert dialog.current_link is not None
    assert dialog.current_link.root == target_b
    assert dialog.current_link.fingerprint == "lineage-target-b"
    assert (
        settings.get_external_root(
            store.load_config().project_uuid, "folder-export"
        )
        == str(target_b)
    )
    assert tree_snapshot(target_b) == before_b
    assert tree_snapshot(target_a) == before_a
    assert str(target_b) not in _integration_root_text(store)

    # Reloading a dialog on the same machine sees the same stored root and
    # deterministic injected fingerprint.
    reloaded = SyncDialog(store, settings, fingerprint=fingerprint)
    assert reloaded.current_link is not None
    assert reloaded.current_link.root == target_b
    assert reloaded.current_link.fingerprint == "lineage-target-b"

    # Disconnect removes the setting without touching external files.
    before_b = tree_snapshot(target_b)
    reloaded.disconnect_button.click()
    qapp.processEvents()
    assert reloaded.current_link is None
    assert "No target folder connected" in reloaded.target_status_label.text()
    assert settings.get_external_root(store.load_config().project_uuid, "folder-export") is None
    assert tree_snapshot(target_b) == before_b
    assert tree_snapshot(target_a) == before_a
    reloaded.close()


def test_additive_preview_confirm_background_verification_and_conflict_free_ui(
    qapp,
    make_store,
    add_attempt,
    approve_asset,
    manual_jobs,
    make_settings,
    make_target,
):
    store = make_store()
    add_attempt(store, "BG01", 1)
    add_attempt(store, "CH-NI", 1)
    approve_asset(store, "BG01", 1)
    approve_asset(store, "CH-NI", 1)
    target = make_target()
    settings = make_settings()

    workspace = ProjectWorkspace(
        store=store,
        settings=settings,
        job_controller=manual_jobs,
        folder_chooser=lambda: target,
    )
    dialog = workspace.open_sync_dialog()
    assert isinstance(dialog, SyncDialog)
    assert not dialog.preview_button.isEnabled()
    assert not dialog.confirm_button.isEnabled()
    assert dialog.mirror_checkbox.isChecked() is False

    dialog.connect_button.click()
    qapp.processEvents()
    assert dialog.current_link is not None
    assert dialog.current_link.root == target
    assert dialog.preview_button.isEnabled()
    assert list(target.iterdir()) == []

    dialog.preview_button.click()
    qapp.processEvents()
    plan = dialog.current_plan
    assert plan is not None
    assert plan.mirror is False
    assert plan.target_validated is False
    assert plan.conflicts == ()
    assert [action.kind for action in plan.actions] == [
        SyncActionKind.CREATE,
        SyncActionKind.CREATE,
    ]
    text = dialog.preview_text.toPlainText()
    assert "Mode: additive" in text
    assert "create 2" in text
    assert "update 0" in text
    assert "retain 0" in text
    assert "delete 0" in text
    assert "  create assets/BG01.png" in text
    assert "  create assets/CH-NI.png" in text
    assert "Missing approvals (4):" in text
    assert "BG02" in text
    assert f"Plan hash: {plan.plan_hash}" in text
    assert str(target) not in _integration_root_text(store)
    assert list(target.iterdir()) == []
    assert dialog.confirm_button.isEnabled()
    assert str(target) in dialog.target_status_label.text()

    # Confirm submits the apply operation as a background job and disables
    # only sync-conflicting controls.
    dialog.confirm_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1
    assert dialog.busy
    assert not dialog.confirm_button.isEnabled()
    assert not dialog.preview_button.isEnabled()
    assert not dialog.connect_button.isEnabled()
    assert not dialog.disconnect_button.isEnabled()
    assert not dialog.mirror_checkbox.isEnabled()
    assert not dialog.allow_deletions_checkbox.isEnabled()
    assert not dialog.cancel_button.isEnabled()
    assert dialog.preview_text.isEnabled()
    assert dialog.report_text.isEnabled()
    assert workspace.tabs.isEnabled()
    assert workspace.set_manager.create_set_button.isEnabled()
    assert workspace.statistics_view.refresh_button.isEnabled()
    assert list(target.iterdir()) == []

    manual_jobs.run_next()
    qapp.processEvents()
    assert not dialog.busy
    assert dialog.last_error is None
    report = dialog.last_report
    assert report is not None
    assert report.plan_hash == plan.plan_hash
    assert dialog.error_label.text() == ""
    assert dialog.rollback_label.text() == ""
    committed = dialog.report_text.toPlainText()
    assert "Committed sync report" in committed
    assert "create 2" in committed
    assert "  create assets/BG01.png" in committed
    assert "  create assets/CH-NI.png" in committed
    assert plan.plan_hash in committed
    assert "Verified committed target files and integration records." in committed
    assert "delete 0" in committed
    assert "Missing approvals (4):" in committed

    target_bg = target / "assets" / "BG01.png"
    target_ch = target / "assets" / "CH-NI.png"
    assert target_bg.is_file()
    assert target_ch.is_file()
    assert target_bg.read_bytes() == store.paths.export_file(
        "original", "BG01"
    ).read_bytes()
    assert target_ch.read_bytes() == store.paths.export_file(
        "original", "CH-NI"
    ).read_bytes()
    raw = json.loads(
        store.paths.integration_file("original").read_text(encoding="utf-8")
    )
    assert plan.target.fingerprint in raw["targets"]
    assert raw["targets"][plan.target.fingerprint]["last_plan_hash"] == plan.plan_hash
    assert set(raw["targets"][plan.target.fingerprint]["files"]) == {
        "assets/BG01.png",
        "assets/CH-NI.png",
    }
    assert str(target) not in _integration_root_text(store)
    assert dialog.preview_button.isEnabled()
    assert dialog.confirm_button.isEnabled() is False
    assert dialog.connect_button.isEnabled()
    assert dialog.disconnect_button.isEnabled()
    assert dialog.cancel_button.isEnabled()
    assert "validated" in dialog.target_status_label.text().lower()
    dialog.close()


def test_mirror_requires_explicit_preview_and_deletion_confirmation(
    qapp,
    make_store,
    add_attempt,
    approve_asset,
    manual_jobs,
    make_settings,
    make_target,
):
    store = make_store()
    add_attempt(store, "BG01", 1)
    add_attempt(store, "CH-NI", 1)
    approve_asset(store, "BG01", 1)
    approve_asset(store, "CH-NI", 1)
    target = make_target()
    settings = make_settings()
    dialog = SyncDialog(store, settings, job_controller=manual_jobs)
    assert dialog.connect_target(target) is not None
    dialog.preview_sync()
    dialog.confirm_button.click()
    manual_jobs.run_next()
    qapp.processEvents()
    assert dialog.last_report is not None
    assert (target / "assets" / "CH-NI.png").is_file()

    ApprovalService(store).revoke("original", "CH-NI", actor="Operator")
    dialog.mirror_checkbox.setChecked(True)
    qapp.processEvents()
    assert dialog.current_plan is None
    assert not dialog.confirm_button.isEnabled()
    dialog.preview_button.click()
    qapp.processEvents()
    plan = dialog.current_plan
    assert plan is not None
    assert plan.mirror is True
    assert [action.kind for action in plan.actions] == [
        SyncActionKind.RETAIN,
        SyncActionKind.DELETE,
    ]
    text = dialog.preview_text.toPlainText()
    assert "Mode: mirror" in text
    assert "retain 1" in text
    assert "delete 1" in text
    assert "  delete assets/CH-NI.png" in text
    assert "  retain assets/BG01.png" in text
    assert "Missing approvals (5):" in text
    assert not dialog.allow_deletions_checkbox.isHidden()
    assert dialog.allow_deletions_checkbox.isChecked() is False
    assert not dialog.confirm_button.isEnabled()
    assert (target / "assets" / "CH-NI.png").is_file()

    # Explicit confirm without deletion scope is refused with no job.
    assert dialog.confirm_sync() is False
    assert "deletion" in dialog.error_label.text().lower()
    assert manual_jobs.submitted_count == 1
    assert (target / "assets" / "CH-NI.png").is_file()

    dialog.allow_deletions_checkbox.setChecked(True)
    qapp.processEvents()
    assert dialog.confirm_button.isEnabled()
    dialog.confirm_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 2
    manual_jobs.run_next()
    qapp.processEvents()
    assert dialog.last_error is None
    report = dialog.last_report
    assert report is not None
    assert report.mirror is True
    assert [action.kind for action in report.actions] == [
        SyncActionKind.RETAIN,
        SyncActionKind.DELETE,
    ]
    committed = dialog.report_text.toPlainText()
    assert "delete 1" in committed
    assert "  delete assets/CH-NI.png" in committed
    assert not (target / "assets" / "CH-NI.png").exists()
    assert (target / "assets" / "BG01.png").is_file()

    # An unvalidated target cannot use mirror deletion, and nothing is touched.
    target2 = make_target("target2")
    dialog2 = SyncDialog(store, settings, job_controller=manual_jobs)
    assert dialog2.connect_target(target2) is not None
    dialog2.mirror_checkbox.setChecked(True)
    dialog2.preview_button.click()
    qapp.processEvents()
    assert dialog2.current_plan is None
    assert "mirror deletion is unavailable" in dialog2.error_label.text().lower()
    assert not dialog2.confirm_button.isEnabled()
    assert manual_jobs.submitted_count == 2
    assert list(target2.iterdir()) == []
    dialog.close()
    dialog2.close()


def test_conflicts_block_confirm_and_cancel_writes_nothing(
    qapp,
    make_store,
    add_attempt,
    approve_asset,
    manual_jobs,
    make_settings,
    make_target,
):
    store = make_store()
    add_attempt(store, "BG01", 1)
    add_attempt(store, "CH-NI", 1)
    approve_asset(store, "BG01", 1)
    approve_asset(store, "CH-NI", 1)
    target = make_target()
    settings = make_settings()
    dialog = SyncDialog(store, settings, job_controller=manual_jobs)
    dialog.connect_target(target)
    dialog.preview_sync()
    dialog.confirm_button.click()
    manual_jobs.run_next()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1

    # External tampering is a conflict and blocks confirmation.
    tampered = b"manually edited target output"
    (target / "assets" / "BG01.png").write_bytes(tampered)
    dialog.preview_button.click()
    qapp.processEvents()
    plan = dialog.current_plan
    assert plan is not None
    assert [conflict.destination for conflict in plan.conflicts] == [
        "assets/BG01.png"
    ]
    text = dialog.preview_text.toPlainText()
    assert "Conflicts (1):" in text
    assert "assets/BG01.png" in text
    assert "hash differs from the last synchronized hash" in text
    assert not dialog.confirm_button.isEnabled()
    assert dialog.confirm_sync() is False
    assert "conflict" in dialog.error_label.text().lower()
    assert manual_jobs.submitted_count == 1
    assert (target / "assets" / "BG01.png").read_bytes() == tampered

    # Cancel after a preview writes nothing and clears the pending plan.
    target2 = make_target("cancel-target")
    dialog2 = SyncDialog(store, settings, job_controller=manual_jobs)
    dialog2.connect_target(target2)
    dialog2.preview_button.click()
    qapp.processEvents()
    assert dialog2.current_plan is not None
    assert manual_jobs.submitted_count == 1
    dialog2.cancel_button.click()
    qapp.processEvents()
    assert dialog2.current_plan is None
    assert not dialog2.confirm_button.isEnabled()
    assert manual_jobs.submitted_count == 1
    assert list(target2.iterdir()) == []
    assert "cancel" in dialog2.status_label.text().lower()
    dialog.close()
    dialog2.close()


def test_moved_project_reconnect_starts_new_lineage_and_mirror_unavailable(
    qapp, tmp_path, manual_jobs, make_settings, make_target
):
    project_one = tmp_path / "ProjectOne.assetgen"
    store_one = ProjectStore.create(project_one, "Demo")
    try:
        store_one.save_config(
            replace(store_one.load_config(), groups=GROUPS)
        )
        store_one.paths.inventory.write_text(
            write_inventory(default_assets()), encoding="utf-8"
        )
        for asset_id in ("BG01", "CH-NI"):
            recorder = AttemptRecorder(store_one)
            handle = recorder.begin(
                "original", asset_id, prompt="p", attempt_number=1
            )
            recorder.complete(
                handle,
                provider="openrouter",
                model="test/model",
                elapsed_s=0.5,
                cost_usd=None,
                images=(ProviderImage(png_bytes(), "image/png"),),
            )
            ApprovalService(store_one).approve(
                "original", asset_id, 1, actor="Operator"
            )
        target_a = make_target("target-a")
        settings_a = make_settings("install-a")
        service_a = TargetService(settings_a)
        uuid = store_one.load_config().project_uuid
        old_link = service_a.connect(
            uuid, "folder-export", target_a, target_fingerprint(target_a)
        )
        exporter_one = GenericFolderExporter(store_one)
        plan_a = exporter_one.preview("original", old_link)
        exporter_one.apply(plan_a, plan_a.confirm())
        old_export = (target_a / "assets" / "BG01.png").read_bytes()
        old_fingerprint = old_link.fingerprint
    finally:
        store_one.close()

    moved_root = tmp_path / "Moved.assetgen"
    shutil.copytree(project_one, moved_root)
    moved_store = ProjectStore.open(moved_root)
    try:
        target_b = make_target("target-b")
        (target_b / "assets").mkdir(parents=True, exist_ok=True)
        stale_bytes = b"stale line from another target"
        (target_b / "assets" / "BG01.png").write_bytes(stale_bytes)
        settings_b = make_settings("install-b")
        dialog = SyncDialog(
            moved_store,
            settings_b,
            job_controller=manual_jobs,
            folder_chooser=lambda: target_b,
        )
        assert dialog.current_link is None
        dialog.connect_button.click()
        qapp.processEvents()
        link_b = dialog.current_link
        assert link_b is not None
        assert link_b.root == target_b
        assert link_b.fingerprint == target_fingerprint(target_b)
        assert link_b.fingerprint != old_fingerprint

        # Mirror is unavailable until the new target completes a validation sync.
        dialog.mirror_checkbox.setChecked(True)
        dialog.preview_button.click()
        qapp.processEvents()
        assert dialog.current_plan is None
        assert "mirror deletion is unavailable" in dialog.error_label.text().lower()
        assert not dialog.confirm_button.isEnabled()
        assert (target_b / "assets" / "BG01.png").read_bytes() == stale_bytes
        assert manual_jobs.submitted_count == 0

        # Additive preview is complete and old preconditions are not applied.
        dialog.mirror_checkbox.setChecked(False)
        dialog.preview_button.click()
        qapp.processEvents()
        plan_b = dialog.current_plan
        assert plan_b is not None
        assert plan_b.target_validated is False
        assert plan_b.conflicts == ()
        assert [(a.kind, a.destination) for a in plan_b.actions] == [
            (SyncActionKind.UPDATE, "assets/BG01.png"),
            (SyncActionKind.CREATE, "assets/CH-NI.png"),
        ]
        update = plan_b.actions[0]
        assert update.expected_target_sha256 == hashlib.sha256(stale_bytes).hexdigest()
        dialog.confirm_button.click()
        qapp.processEvents()
        manual_jobs.run_next()
        qapp.processEvents()
        assert dialog.last_error is None
        assert dialog.last_report is not None
        assert (target_b / "assets" / "BG01.png").read_bytes() == old_export
        assert (target_b / "assets" / "CH-NI.png").is_file()
        integration_text = moved_store.paths.integration_file("original").read_text(
            encoding="utf-8"
        )
        integration = json.loads(integration_text)
        assert old_fingerprint in integration["targets"]
        assert link_b.fingerprint in integration["targets"]
        assert str(target_a) not in integration_text
        assert str(target_b) not in integration_text
        project_text = (moved_store.root / "project.json").read_text(encoding="utf-8")
        assert str(target_b) not in project_text

        # Now that the new target is validated, mirror preview is available.
        dialog.mirror_checkbox.setChecked(True)
        dialog.preview_button.click()
        qapp.processEvents()
        mirror_plan = dialog.current_plan
        assert mirror_plan is not None
        assert mirror_plan.mirror is True
        assert mirror_plan.target_validated is True
        assert mirror_plan.deletions == ()
        assert [action.kind for action in mirror_plan.actions] == [
            SyncActionKind.RETAIN,
            SyncActionKind.RETAIN,
        ]
        assert dialog.error_label.text() == ""
        dialog.close()
    finally:
        moved_store.close()


def test_injected_failure_displays_error_preserved_rollback_and_reenables_controls(
    qapp,
    make_store,
    add_attempt,
    approve_asset,
    manual_jobs,
    make_settings,
    make_target,
    monkeypatch,
):
    store = make_store()
    add_attempt(store, "BG01", 1)
    add_attempt(store, "CH-NI", 1)
    approve_asset(store, "BG01", 1)
    approve_asset(store, "CH-NI", 1)
    target = make_target()
    (target / "assets").mkdir()
    original_bg = b"old BG01 bytes"
    (target / "assets" / "BG01.png").write_bytes(original_bg)
    before = tree_snapshot(target)
    events_before = store.paths.events.read_bytes()
    settings = make_settings()
    dialog = SyncDialog(store, settings, job_controller=manual_jobs)
    dialog.connect_target(target)
    dialog.preview_button.click()
    qapp.processEvents()
    plan = dialog.current_plan
    assert plan is not None
    assert [action.kind for action in plan.actions] == [
        SyncActionKind.UPDATE,
        SyncActionKind.CREATE,
    ]
    assert not store.paths.integration_file("original").exists()

    real_replace = os.replace
    target_replacements = []

    def failing_replace(source, destination, *args, **kwargs):
        destination_path = Path(destination)
        try:
            destination_path.relative_to(target)
        except ValueError:
            return real_replace(source, destination, *args, **kwargs)
        target_replacements.append(destination_path)
        if len(target_replacements) >= 2:
            raise OSError(errno.EIO, "injected target failure")
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(integration_base.os, "replace", failing_replace)
    dialog.confirm_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1
    manual_jobs.run_next()
    qapp.processEvents()
    monkeypatch.undo()

    assert not dialog.busy
    assert dialog.last_report is None
    assert dialog.last_error is not None
    assert "injected target failure" in dialog.last_error
    assert "Sync failed" in dialog.error_label.text()
    assert "injected target failure" in dialog.error_label.text()
    assert dialog.prior_state_preserved is True
    assert "preserved" in dialog.rollback_status.lower()
    assert "preserved" in dialog.rollback_label.text().lower()
    assert tree_snapshot(target) == before
    assert (target / "assets" / "BG01.png").read_bytes() == original_bg
    assert not (target / "assets" / "CH-NI.png").exists()
    assert store.paths.events.read_bytes() == events_before
    assert not store.paths.integration_file("original").exists()
    # Controls are re-enabled and the target link remains intact.
    assert dialog.current_link is not None
    assert dialog.current_link.root == target
    assert str(target) in dialog.target_status_label.text()
    assert dialog.preview_button.isEnabled()
    assert dialog.connect_button.isEnabled()
    assert dialog.disconnect_button.isEnabled()
    assert dialog.mirror_checkbox.isEnabled()
    assert dialog.cancel_button.isEnabled()
    assert dialog.confirm_button.isEnabled()
    dialog.close()


def test_worker_success_without_committed_state_is_displayed_as_failure(
    qapp,
    make_store,
    add_attempt,
    approve_asset,
    manual_jobs,
    make_settings,
    make_target,
    monkeypatch,
):
    store = make_store()
    add_attempt(store, "BG01", 1)
    approve_asset(store, "BG01", 1)
    target = make_target()
    settings = make_settings()
    dialog = SyncDialog(store, settings, job_controller=manual_jobs)
    dialog.connect_target(target)
    dialog.preview_sync()
    plan = dialog.current_plan
    assert plan is not None

    def fake_apply(planned, confirmation):
        return SyncReport(
            set_id=planned.set_id,
            adapter_id=planned.target.adapter_id,
            target_fingerprint=planned.target.fingerprint,
            plan_hash=planned.plan_hash,
            actions=planned.actions,
            mirror=planned.mirror,
            missing_approvals=planned.missing_approvals,
            conflicts=(),
            target_validated=True,
        )

    monkeypatch.setattr(dialog.exporter, "apply", fake_apply)
    failed = QSignalSpy(dialog.sync_failed)
    dialog.confirm_button.click()
    qapp.processEvents()
    manual_jobs.run_next()
    qapp.processEvents()

    assert not dialog.busy
    assert dialog.last_report is None
    assert dialog.last_error is not None
    assert "verification" in dialog.last_error.lower() or "committed" in dialog.last_error.lower()
    assert "Sync failed" in dialog.error_label.text()
    assert "Committed sync report" not in dialog.report_text.toPlainText()
    assert failed.count() == 1
    assert not (target / "assets" / "BG01.png").exists()
    assert dialog.preview_button.isEnabled()
    assert dialog.confirm_button.isEnabled()
    assert dialog.connect_button.isEnabled()
    dialog.close()


def test_read_only_gate_disables_mutating_sync_controls(
    qapp, make_store, make_settings, make_target, manual_jobs
):
    store = make_store()
    settings = make_settings()
    target = make_target()
    gate = MutationGate()
    dialog = SyncDialog(
        store, settings, job_controller=manual_jobs, mutation_gate=gate
    )
    assert dialog.connect_target(target) is not None
    dialog.preview_sync()
    assert dialog.current_plan is not None

    gate.set_read_only(True, "Project is read-only for this test")
    assert not dialog.connect_button.isEnabled()
    assert not dialog.disconnect_button.isEnabled()
    assert not dialog.confirm_button.isEnabled()
    assert dialog.preview_button.isEnabled()
    assert dialog.preview_text.isEnabled()
    assert dialog.report_text.isEnabled()
    assert dialog.disconnect_target() is False
    assert "read-only" in dialog.error_label.text().lower()
    assert dialog.current_link is not None
    assert dialog.confirm_sync() is False
    assert manual_jobs.submitted_count == 0

    gate.set_read_only(False)
    assert dialog.connect_button.isEnabled()
    assert dialog.disconnect_button.isEnabled()
    assert dialog.preview_button.isEnabled()
    assert dialog.confirm_button.isEnabled()
    dialog.close()


def test_workspace_sync_dialog_cancel_close_and_reopen_visible_and_usable(
    qapp, make_store, make_settings, make_target
):
    store = make_store()
    settings = make_settings()
    target = make_target()
    workspace = ProjectWorkspace(store=store, settings=settings)
    workspace.show()
    qapp.processEvents()
    try:
        first = workspace.open_sync_dialog()
        assert first is not None
        assert first is workspace.sync_dialog
        assert first.isVisible()

        # Cancel closes the dialog; the stale reference must not return a
        # hidden no-op on the next open.
        first.cancel_button.click()
        qapp.processEvents()
        assert not first.isVisible()
        assert workspace.sync_dialog is None

        second = workspace.open_sync_dialog()
        assert second is not None
        assert second is not first
        assert second is workspace.sync_dialog
        assert second.isVisible()
        assert second.connect_target(target) is not None
        assert second.preview_sync() is not None
        assert second.current_plan is not None

        # A hidden but un-finished dialog is shown/re-raised instead of
        # returning an invisible no-op.
        second.hide()
        qapp.processEvents()
        assert not second.isVisible()
        third = workspace.open_sync_dialog()
        assert third is second
        assert third.isVisible()

        third.close()
        qapp.processEvents()
        assert workspace.sync_dialog is None
    finally:
        workspace.close()


def test_real_job_controller_applies_and_verifies_in_background(
    qapp,
    make_store,
    add_attempt,
    approve_asset,
    make_settings,
    make_target,
    wait_until,
):
    store = make_store()
    add_attempt(store, "BG01", 1)
    approve_asset(store, "BG01", 1)
    target = make_target()
    settings = make_settings()
    jobs = JobController()
    dialog = SyncDialog(store, settings, job_controller=jobs)
    try:
        assert dialog.connect_target(target) is not None
        plan = dialog.preview_sync()
        assert plan is not None
        dialog.confirm_button.click()
        wait_until(
            lambda: dialog.last_report is not None or dialog.last_error is not None
        )
        assert dialog.last_error is None
        assert dialog.last_report is not None
        assert not dialog.busy
        assert (target / "assets" / "BG01.png").is_file()
        assert "Committed sync report" in dialog.report_text.toPlainText()
    finally:
        dialog.close()
