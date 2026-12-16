"""Tests for set administration, group operations, and ProjectWorkspace."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QTabWidget, QTableWidget

from assetgen.generation.service import AttemptRecorder
from assetgen.project.store import ProjectStore
from assetgen.sets import SetService
from assetgen.ui.controllers import MutationGate
from assetgen.ui.project import (
    ProjectWorkspace,
    SetManager,
    StatisticsView,
)
from assetgen.ui.theme import ThemeManager


def _row_for(manager: SetManager, set_id: str) -> list[str]:
    table = manager.sets_table
    for row in range(table.rowCount()):
        item = table.item(row, 0)
        if item is not None and item.data(Qt.ItemDataRole.UserRole) == set_id:
            return [
                table.item(row, column).text()
                if table.item(row, column) is not None
                else ""
                for column in range(table.columnCount())
            ]
    raise AssertionError(f"set row {set_id!r} not found")


def _row_text(manager: SetManager, set_id: str) -> str:
    return " | ".join(_row_for(manager, set_id))


def test_create_empty_set_lists_progress_and_isolated_files(
    qapp, make_store, add_attempt, approve_asset
):
    store = make_store()
    add_attempt(store, "BG01", number=1, cost="0.0125")
    approve_asset(store, "BG01", 1)

    manager = SetManager(store)
    assert isinstance(manager.sets_table, QTableWidget)
    row = _row_for(manager, "original")
    assert row[0].find("original") >= 0
    assert row[1] == "Yes"
    assert row[2] == "1/6"
    assert row[3] == "1"
    assert "$0.0125" in row[4]
    assert row[5].startswith("2026-")

    manager.new_set_name_edit.setText("Scratch")
    manager.create_set_button.click()
    qapp.processEvents()

    assert manager.error_label.text() == ""
    summaries = {summary.set_id: summary for summary in manager.summaries}
    assert set(summaries) == {"original", "scratch"}
    scratch = summaries["scratch"]
    assert scratch.name == "Scratch"
    assert scratch.active is False
    assert scratch.asset_count == 6
    assert scratch.approved_count == 0
    assert scratch.attempt_count == 0
    assert scratch.known_cost_usd == 0
    assert scratch.has_unknown_cost is False

    new_row = _row_for(manager, "scratch")
    assert new_row[1] == "No"
    assert new_row[2] == "0/6"
    assert new_row[3] == "0"
    assert new_row[4] == "$0.00"

    new_dir = store.paths.set_dir("scratch")
    assert list((new_dir / "attempts").iterdir()) == []
    assert list((new_dir / "exports").iterdir()) == []
    assert list((new_dir / "prompts").iterdir()) == []
    state = store.load_state("scratch")
    assert state.assets == {}
    assert store.load_state("original").asset_state("BG01").is_approved
    # The new set is empty and isolated; it was not silently made active.
    assert store.load_config().active_set == "original"


def test_switch_active_set_persists_across_reopen(qapp, make_store):
    store = make_store()
    manager = SetManager(store)
    created = manager.create_empty_set("Scratch")
    assert created is not None
    manager.select_set(created.set_id)
    qapp.processEvents()
    assert manager.switch_set_button.isEnabled()

    active_changed = QSignalSpy(manager.active_set_changed)
    manager.switch_set_button.click()
    qapp.processEvents()
    assert manager.active_set_id == "scratch"
    assert store.load_config().active_set == "scratch"
    assert manager.error_label.text() == ""
    assert active_changed.count() >= 1
    assert active_changed.at(active_changed.count() - 1)[0] == "scratch"
    assert _row_for(manager, "scratch")[1] == "Yes"
    assert _row_for(manager, "original")[1] == "No"

    root = store.root
    store.close()

    reopened = ProjectStore.open(root)
    try:
        summaries = {item.set_id: item for item in SetService(reopened).summaries()}
        assert summaries["scratch"].active is True
        assert summaries["original"].active is False
        reopened_manager = SetManager(reopened)
        assert reopened_manager.active_set_id == "scratch"
        assert _row_for(reopened_manager, "scratch")[1] == "Yes"
    finally:
        reopened.close()


def test_delete_requires_inactive_set_and_exact_typed_display_name(
    qapp, make_store
):
    store = make_store()
    manager = SetManager(store)
    created = manager.create_empty_set("Scratch")
    assert created is not None
    manager.switch_to_set(created.set_id)
    manager.switch_to_set("original")
    manager.refresh()

    # Active set deletion is refused in the UI and in the service-backed method.
    manager.select_set("original")
    qapp.processEvents()
    assert not manager.delete_set_button.isEnabled()
    events_before = store.paths.events.read_bytes()
    assert manager.delete_set("original", "Original") is None
    assert "cannot delete active set" in manager.error_label.text()
    assert store.paths.set_dir("original").is_dir()
    assert store.paths.events.read_bytes() == events_before

    # Wrong typed name does not write.
    manager.select_set("scratch")
    manager.delete_name_edit.setText("wrong name")
    qapp.processEvents()
    assert manager.delete_set_button.isEnabled()
    manager.delete_set_button.click()
    qapp.processEvents()
    assert "Scratch" in manager.error_label.text()
    assert store.paths.set_dir("scratch").is_dir()
    assert store.paths.events.read_bytes() == events_before

    # Exact display name deletes only the inactive set.
    manager.delete_name_edit.setText("Scratch")
    manager.delete_set_button.click()
    qapp.processEvents()
    assert not store.paths.set_dir("scratch").exists()
    assert manager.error_label.text() == ""
    assert "Deleted set" in manager.status_label.text()
    assert manager.delete_name_edit.text() == ""
    assert store.paths.set_dir("original").is_dir()
    assert store.load_config().active_set == "original"
    assert {item.set_id for item in manager.summaries} == {"original"}
    assert store.paths.events.read_bytes() != events_before


def test_redo_group_preview_scope_and_background_confirmation(
    qapp, make_store, add_attempt, approve_asset, manual_jobs, make_settings
):
    store = make_store()
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    add_attempt(store, "BG02", number=1)

    manager = SetManager(store, job_controller=manual_jobs)
    assert not manager.confirm_operation_button.isEnabled()

    index = manager.groups_combo.findData("props")
    assert index >= 0
    manager.groups_combo.setCurrentIndex(index)
    manager.preview_redo_button.click()
    qapp.processEvents()

    preview = manager.current_preview
    assert preview is not None
    assert preview.operation == "redo"
    assert preview.group_id == "props"
    assert preview.source_set == "original"
    assert preview.destination_set == "original"
    assert manual_jobs.submitted_count == 0
    assert store.load_state("original").asset_state("BG01").is_approved

    text = manager.preview_text.toPlainText()
    assert "Operation: redo" in text
    assert "Group: Props (props)" in text
    assert "Source set: original" in text
    assert "Destination set: original" in text
    assert "BG01" in text
    assert "BG02" in text
    assert f"Plan hash: {preview.plan_hash}" in text
    assert len(preview.plan_hash) == 64
    assert manager.confirm_operation_button.isEnabled()

    # Confirmation is only built and submitted on explicit accept, and the
    # mutating request runs through the background job controller.
    manager.confirm_operation_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1
    assert manager.busy
    assert not manager.create_set_button.isEnabled()
    assert not manager.switch_set_button.isEnabled()
    assert not manager.delete_set_button.isEnabled()
    assert not manager.confirm_operation_button.isEnabled()
    assert not manager.preview_redo_button.isEnabled()
    assert not manager.preview_copy_button.isEnabled()
    # Unrelated inspection and the workspace shell stay usable.
    assert manager.refresh_button.isEnabled()
    assert manager.sets_table.isEnabled()
    assert manager.preview_text.isEnabled()
    assert store.load_state("original").asset_state("BG01").is_approved

    # Reading state before the worker runs shows the old committed state.
    # Complete the background job.
    manual_jobs.run_next()
    qapp.processEvents()
    assert not manager.busy
    assert manager.error_label.text() == ""
    assert "Committed" in manager.status_label.text()
    assert "Props" in manager.status_label.text()
    assert "original" in manager.status_label.text()
    assert manager.last_operation_result is not None
    assert manager.last_operation_result.plan_hash == preview.plan_hash
    state = store.load_state("original")
    assert not state.asset_state("BG01").is_approved
    assert state.asset_state("BG01").approval is None
    # Attempts are retained by redo.
    attempts = AttemptRecorder(store).list("original", "BG01")
    assert [record.attempt_number for record in attempts] == [1]
    assert manager.sets_table.item(
        next(
            row
            for row in range(manager.sets_table.rowCount())
            if manager.sets_table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            == "original"
        ),
        2,
    ).text() == "0/6"
    assert manager.refresh_button.isEnabled()
    assert manager.create_set_button.isEnabled()
    assert not manager.confirm_operation_button.isEnabled()


def test_redo_stale_preview_surfaces_conflict_and_refreshes(
    qapp, make_store, add_attempt, approve_asset, manual_jobs
):
    store = make_store()
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    add_attempt(store, "BG02", number=1)

    manager = SetManager(store, job_controller=manual_jobs)
    manager.preview_redo("props")
    preview = manager.current_preview
    assert preview is not None
    # Change the active set behind the preview's back -> stale plan hash.
    add_attempt(store, "BG02", number=2)

    manager.confirm_operation_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1
    manual_jobs.run_next()
    qapp.processEvents()

    assert not manager.busy
    assert "confirmation does not match" in manager.error_label.text()
    assert store.load_state("original").asset_state("BG01").is_approved
    assert not manager.confirm_operation_button.isEnabled()
    assert manager.create_set_button.isEnabled()


def test_copy_group_preview_and_confirmed_copy_into_active_set(
    qapp, make_store, add_attempt, approve_asset, manual_jobs
):
    store = make_store()
    add_attempt(store, "CH-NI", number=1)
    approve_asset(store, "CH-NI", 1)
    add_attempt(store, "CH-NI-UN", number=1)

    manager = SetManager(store, job_controller=manual_jobs)
    alternate = manager.create_empty_set("Alternate")
    assert alternate is not None
    manager.switch_to_set(alternate.set_id)
    manager.refresh()

    group_index = manager.groups_combo.findData("character/nika")
    assert group_index >= 0
    manager.groups_combo.setCurrentIndex(group_index)
    source_index = manager.copy_source_combo.findData("original")
    assert source_index >= 0
    manager.copy_source_combo.setCurrentIndex(source_index)
    manager.preview_copy_button.click()
    qapp.processEvents()

    preview = manager.current_preview
    assert preview is not None
    assert preview.operation == "copy"
    assert preview.source_set == "original"
    assert preview.destination_set == "alternate"
    assert manual_jobs.submitted_count == 0
    text = manager.preview_text.toPlainText()
    assert "Operation: copy" in text
    assert "Group: Nika (character/nika)" in text
    assert "Source set: original" in text
    assert "Destination set: alternate" in text
    assert "Approved members (1): CH-NI" in text
    assert "Unapproved members (2): CH-NI-ALT, CH-NI-UN" in text
    assert "Skipped unapproved (2): CH-NI-ALT, CH-NI-UN" in text
    assert preview.plan_hash in text
    assert manager.confirm_operation_button.isEnabled()

    manager.confirm_operation_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1
    assert manager.busy
    manual_jobs.run_next()
    qapp.processEvents()

    assert not manager.busy
    assert manager.error_label.text() == ""
    assert "Committed" in manager.status_label.text()
    dest_state = store.load_state("alternate")
    assert dest_state.asset_state("CH-NI").is_approved
    copied = AttemptRecorder(store).list("alternate", "CH-NI")
    assert len(copied) == 1
    assert copied[0].copied_from is not None
    assert dict(copied[0].copied_from)["set_id"] == "original"
    assert store.load_state("original").asset_state("CH-NI").is_approved
    assert not dest_state.asset_state("CH-NI-UN").is_approved
    assert _row_for(manager, "alternate")[2] == "1/6"


def test_set_manager_read_only_gate_disables_only_mutators(
    qapp, make_store, add_attempt, approve_asset
):
    store = make_store()
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    gate = MutationGate()
    manager = SetManager(store, mutation_gate=gate)
    manager.preview_redo("props")
    assert manager.current_preview is not None

    gate.set_read_only(True, "Project is open read-only here")
    assert not manager.create_set_button.isEnabled()
    assert not manager.switch_set_button.isEnabled()
    assert not manager.delete_set_button.isEnabled()
    assert not manager.confirm_operation_button.isEnabled()
    assert manager.refresh_button.isEnabled()
    assert manager.preview_redo_button.isEnabled()
    assert manager.preview_copy_button.isEnabled()
    assert manager.groups_combo.isEnabled()
    assert manager.copy_source_combo.isEnabled()
    assert manager.sets_table.isEnabled()
    assert manager.preview_text.isEnabled()

    assert manager.create_empty_set("Blocked") is None
    assert "read-only" in manager.error_label.text().lower()
    assert {item.set_id for item in manager.summaries} == {"original"}
    assert manager.confirm_pending_preview() is False

    gate.set_read_only(False)
    assert manager.create_set_button.isEnabled()
    assert manager.preview_redo_button.isEnabled()


def test_project_workspace_embeds_views_context_and_shared_read_only_gate(
    qapp, make_store, add_attempt, approve_asset, manual_jobs, make_settings
):
    store = make_store()
    add_attempt(store, "BG01", number=1, cost="0.50")
    approve_asset(store, "BG01", 1)
    settings = make_settings()
    gate = MutationGate()
    workspace = ProjectWorkspace(
        store=store,
        settings=settings,
        mutation_gate=gate,
        job_controller=manual_jobs,
    )

    assert isinstance(workspace.tabs, QTabWidget)
    assert workspace.tabs.count() == 4
    assert [workspace.tabs.tabText(index) for index in range(4)] == [
        "Sets",
        "Progress and costs",
        "Activity",
        "Settings",
    ]
    assert isinstance(workspace.set_manager, SetManager)
    assert isinstance(workspace.statistics_view, StatisticsView)
    assert workspace.statistics is workspace.statistics_view
    assert workspace.set_manager_widget is workspace.set_manager
    assert workspace.store is store
    assert workspace.active_set == "original"
    assert "Demo" in workspace.project_label.text()
    assert "original" in workspace.active_set_label.text()
    assert workspace.tabs.isEnabled()
    assert workspace.open_import_button.isEnabled()
    assert workspace.open_sync_button.isEnabled()

    # Creating and switching sets keeps workspace context and costs in sync.
    created = workspace.set_manager.create_empty_set("Scratch")
    assert created is not None
    workspace.set_manager.switch_to_set(created.set_id)
    qapp.processEvents()
    assert workspace.active_set == "scratch"
    assert "scratch" in workspace.active_set_label.text()
    assert len(workspace.statistics_view.statistics.sets) == 2

    # Dialogs and wizard are created from the workspace and share the gate
    # and job controller.
    dialog = workspace.open_sync_dialog()
    assert dialog is not None
    assert dialog is workspace.sync_dialog
    assert dialog.mutation_gate is gate
    assert dialog.job_controller is manual_jobs
    dialog.close()
    wizard = workspace.open_import_wizard()
    assert wizard is not None
    assert wizard is workspace.import_wizard
    assert wizard.mutation_gate is gate
    assert wizard.job_controller is manual_jobs
    wizard.close()

    # Shared read-only state disables every mutating control while inspection
    # and navigation remain available.
    gate.set_read_only(True, "Project is read-only for this test")
    qapp.processEvents()
    assert workspace.read_only_banner.text() == "Project is read-only for this test"
    assert not workspace.read_only_banner.isHidden()
    assert ThemeManager.current_tokens()["warning"] in workspace.read_only_banner.styleSheet()
    assert not workspace.set_manager.create_set_button.isEnabled()
    assert not workspace.set_manager.switch_set_button.isEnabled()
    assert not workspace.set_manager.delete_set_button.isEnabled()
    assert not workspace.set_manager.confirm_operation_button.isEnabled()
    assert workspace.set_manager.preview_redo_button.isEnabled()
    assert workspace.set_manager.refresh_button.isEnabled()
    assert workspace.set_manager.sets_table.isEnabled()
    assert workspace.statistics_view.refresh_button.isEnabled()
    assert workspace.tabs.isEnabled()
    assert workspace.open_sync_button.isEnabled()
    assert workspace.open_import_button.isEnabled()
    assert workspace.set_manager.create_empty_set("Blocked") is None

    gate.set_read_only(False)
    qapp.processEvents()
    assert workspace.read_only_banner.isHidden()
    assert workspace.set_manager.create_set_button.isEnabled()


def test_project_workspace_handles_no_project_gracefully(qapp):
    workspace = ProjectWorkspace()
    assert workspace.store is None
    assert workspace.active_set is None
    assert workspace.sync_dialog is None
    assert workspace.import_wizard is None
    assert workspace.project_label.text() == "Project: none"
    assert workspace.active_set_label.text() == "Active set: none"
    assert workspace.open_sync_dialog() is None
    # Import creates a new project even when no project is currently open.
    wizard = workspace.open_import_wizard()
    assert wizard is not None
    assert wizard is workspace.import_wizard
    assert wizard.mutation_gate is workspace.mutation_gate
    wizard.close()


def test_project_workspace_activity_rename_viewer_and_export_folder(
    qapp, make_store, add_attempt, approve_asset, make_settings, tmp_path
):
    from dataclasses import replace

    store = make_store()
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    settings = make_settings()
    opened: list[object] = []
    workspace = ProjectWorkspace(
        store=store,
        settings=settings,
        folder_opener=lambda folder: opened.append(folder) or True,
    )
    workspace.show()
    qapp.processEvents()

    # Activity view is backed by the real event log and refreshes.
    assert workspace.activity_table.rowCount() >= 1
    before_rows = workspace.activity_table.rowCount()
    workspace.refresh_activity_button.click()
    qapp.processEvents()
    assert workspace.activity_table.rowCount() == before_rows
    events_before = len(store.events.read())

    renamed_signals = []
    workspace.sets_changed.connect(lambda: renamed_signals.append(True))
    workspace.project_name_edit.setText("Renamed Project")
    workspace.rename_project_button.click()
    qapp.processEvents()
    assert store.load_config().name == "Renamed Project"
    assert workspace.project_label.text() == "Project: Renamed Project"
    assert len(store.events.read()) == events_before + 1
    assert store.events.read()[-1].type == "project.renamed"
    assert renamed_signals
    assert workspace.activity_table.rowCount() >= before_rows + 1
    activity_events = [
        workspace.activity_table.item(row, 1).text()
        for row in range(workspace.activity_table.rowCount())
        if workspace.activity_table.item(row, 1) is not None
    ]
    assert "project.renamed" in activity_events

    # Viewer preference persists in app settings.
    workspace.viewer_edit.setText("/usr/bin/desktop-viewer")
    workspace.save_viewer_button.click()
    qapp.processEvents()
    assert settings.viewer == "/usr/bin/desktop-viewer"
    from assetgen.project.settings import AppSettings

    assert AppSettings.load(settings.path).viewer == "/usr/bin/desktop-viewer"

    # Opening the internal exports folder uses the injected opener.
    assert workspace.open_internal_exports_folder() is True
    assert opened == [store.paths.exports_dir("original")]

    # Adapter detection reads project export_adapters.
    config = store.load_config()
    store.save_config(
        replace(
            config,
            export_adapters={
                "exitwound": {
                    "type": "exitwound",
                    "adapter_id": "exitwound",
                }
            },
        )
    )
    assert workspace.detect_sync_adapter_id() == "exitwound"
    dialog = workspace.open_sync_dialog()
    assert dialog is not None
    assert dialog.adapter_id == "exitwound"
    assert dialog.exporter.__class__.__name__ == "ExitWoundSynchronizer"
    assert dialog.adapter_selector.currentData() == "exitwound"
    dialog.close()

    # Read-only gate disables rename/zip while inspection stays available.
    workspace.mutation_gate.set_read_only(True, "Read only")
    qapp.processEvents()
    assert not workspace.rename_project_button.isEnabled()
    assert not workspace.export_zip_button.isEnabled()
    assert workspace.refresh_activity_button.isEnabled()
    assert workspace.viewer_edit.isEnabled()
    assert workspace.rename_project() is False
    assert "read-only" in workspace.status_label.text().lower()
    workspace.mutation_gate.set_read_only(False)
    qapp.processEvents()
    assert workspace.rename_project_button.isEnabled()
    assert workspace.export_zip_button.isEnabled()
    workspace.close()


def test_project_workspace_zip_export_commits_manifest_and_verifies(
    qapp, make_store, add_attempt, approve_asset, make_settings, manual_jobs, tmp_path
):
    import zipfile

    store = make_store()
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    settings = make_settings()
    target = tmp_path / "approved.zip"
    workspace = ProjectWorkspace(
        store=store,
        settings=settings,
        job_controller=manual_jobs,
        zip_chooser=lambda: target,
    )
    assert workspace.export_zip_button.isEnabled()
    assert workspace.export_zip() is True
    assert manual_jobs.submitted_count == 1
    assert workspace._zip_pending == ("original", target)
    manual_jobs.run_next()
    qapp.processEvents()
    assert workspace.zip_export_ok is True
    assert workspace.zip_export_error is None
    assert workspace.last_zip_result is not None
    assert workspace.last_zip_result.set_id == "original"
    assert workspace.last_zip_result.zip_path == target.resolve(strict=False)
    assert target.is_file()
    with zipfile.ZipFile(target, "r") as archive:
        names = set(archive.namelist())
        assert workspace.last_zip_result.manifest_name in names
        assert "assets/BG01.png" in names
        manifest = archive.read(workspace.last_zip_result.manifest_name).decode("utf-8")
        assert "assets/BG01.png" in manifest
        assert workspace.last_zip_result.entries[0].sha256 in manifest
    assert "Exported" in workspace.status_label.text()

    # Read-only refuses zip export without invoking the chooser.
    workspace.mutation_gate.set_read_only(True, "Read only")
    qapp.processEvents()
    assert workspace.export_zip(tmp_path / "blocked.zip") is False
    assert "read-only" in workspace.status_label.text().lower()
    assert not (tmp_path / "blocked.zip").exists()
    workspace.mutation_gate.set_read_only(False)
    qapp.processEvents()

    # A corrupt committed archive is rejected by verification.
    workspace.zip_export_error = None
    target.write_bytes(b"not a zip")
    error = workspace._verify_zip_committed(
        workspace.last_zip_result, "original", target
    )
    assert error is not None
    assert "failed" in error.lower() or "verification" in error.lower()
    workspace.close()
