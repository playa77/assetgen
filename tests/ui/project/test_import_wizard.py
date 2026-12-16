"""Tests for the Exit Wound import wizard plan, confirmation, and report UI."""

from __future__ import annotations

import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "exitwound"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))

from synthetic_common import tree_manifest  # noqa: E402
from synthetic_current import build_current_checkout  # noqa: E402
from synthetic_legacy import build_legacy_checkout  # noqa: E402

from assetgen.importers import ExitWoundImporter, ImportReport  # noqa: E402
from assetgen.project.store import ProjectStore  # noqa: E402
from assetgen.ui.controllers import MutationGate  # noqa: E402
from assetgen.ui.project import (  # noqa: E402
    ExitWoundImportWizard,
    ProjectWorkspace,
)
from assetgen.ui.workers import JobController  # noqa: E402

from .conftest import tree_snapshot  # noqa: E402


def _expected_plan_counts(plan):
    sets = list(plan.details.get("sets", []))
    attempts = sum(
        len(items)
        for set_plan in sets
        for items in (set_plan.get("attempts") or {}).values()
    )
    images = sum(
        len(attempt.get("images") or [])
        for set_plan in sets
        for items in (set_plan.get("attempts") or {}).values()
        for attempt in items
    )
    return {
        "assets": len(plan.document.assets),
        "sets": len(sets),
        "attempts": attempts,
        "images": images,
        "files": len(plan.files),
    }


def _configure_wizard(
    wizard: ExitWoundImportWizard,
    *,
    source: Path,
    document: Path | None,
    destination: Path,
):
    wizard.source_edit.setText(str(source))
    wizard.document_edit.setText("" if document is None else str(document))
    wizard.destination_edit.setText(str(destination))


class _DelegatingImporter:
    def __init__(self, delegate=None):
        self.delegate = delegate or ExitWoundImporter()

    def plan(self, source_root, document_path, destination):
        return self.delegate.plan(source_root, document_path, destination)

    def execute(self, plan, confirmation_hash):
        return self.delegate.execute(plan, confirmation_hash)


class _FailingImporter(_DelegatingImporter):
    def execute(self, plan, confirmation_hash):
        raise RuntimeError("injected import failure")


class _NoCommitSuccessImporter(_DelegatingImporter):
    def execute(self, plan, confirmation_hash):
        return ImportReport(
            destination=Path(plan.destination),
            plan_hash=plan.plan_hash,
            active_set="main",
            sets=(),
            asset_count=len(plan.document.assets),
            set_count=0,
            attempt_count=0,
            image_count=0,
            file_count=0,
            total_bytes=0,
        )


class _SourceMutatingImporter(_DelegatingImporter):
    def execute(self, plan, confirmation_hash):
        report = self.delegate.execute(plan, confirmation_hash)
        (Path(plan.source_root) / "unexpected-source-change.txt").write_text(
            "modified", encoding="utf-8"
        )
        return report


def test_analyze_damaged_checkout_shows_plan_issues_counts_paths_and_hash(
    qapp, tmp_path, manual_jobs, monkeypatch
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    # Itemized integrity damage: missing export and missing source master.
    (source / "assets/references/REF-PC.png").unlink()
    (source / "assets/source/BG01.png").unlink()
    before = tree_manifest(source)
    destination = tmp_path / "Damaged.assetgen"

    chooser_calls: list[str] = []

    def make_chooser(kind, value):
        def _choose(*args, **kwargs):
            chooser_calls.append(kind)
            return value

        return _choose

    wizard = ExitWoundImportWizard(
        job_controller=manual_jobs,
        source_chooser=make_chooser("source", source),
        document_chooser=make_chooser("document", info["document_path"]),
        destination_chooser=make_chooser("destination", destination),
    )
    wizard.browse_source_button.click()
    wizard.browse_document_button.click()
    wizard.browse_destination_button.click()
    qapp.processEvents()
    assert chooser_calls == ["source", "document", "destination"]
    assert wizard.source_edit.text() == str(source)
    assert wizard.document_edit.text() == str(info["document_path"])
    assert wizard.destination_edit.text() == str(destination)
    assert not wizard.execute_button.isEnabled()

    wizard.analyze_button.click()
    qapp.processEvents()
    plan = wizard.current_plan
    assert plan is not None
    assert wizard.error_label.text() == ""
    assert tree_manifest(source) == before
    assert not destination.exists()

    counts = _expected_plan_counts(plan)
    assert counts["assets"] == 4
    assert counts["sets"] == 3
    assert counts["attempts"] == 6
    text = wizard.plan_text.toPlainText()
    assert f"Destination: {destination.resolve()}" in text
    assert f"Source root: {source.resolve()}" in text
    assert f"Document 4: {info['document_path'].resolve()}" in text
    assert f"Assets: {counts['assets']}" in text
    assert f"Sets: {counts['sets']}" in text
    assert f"Attempts: {counts['attempts']}" in text
    assert f"Images: {counts['images']}" in text
    assert f"Files: {counts['files']}" in text
    assert f"Plan hash: {plan.plan_hash}" in text
    assert "Blocking integrity issues:" in text
    assert "missing_export_file" in text
    assert "missing_source_file" in text
    assert "assets/references/REF-PC.png" in text
    assert "Source paths:" in text
    assert plan.files[0].source_path in text
    assert "Warnings:" in text or "warning" in text.lower()
    assert "Skipped legacy duplicate backups: 0" in text
    assert manual_jobs.submitted_count == 0

    # Explicit confirmation toggles execution availability; path edits stale it.
    wizard.confirm_checkbox.setChecked(True)
    qapp.processEvents()
    assert wizard.execute_button.isEnabled()
    wizard.destination_edit.setText(str(tmp_path / "Other.assetgen"))
    qapp.processEvents()
    assert wizard.current_plan is None
    assert not wizard.execute_button.isEnabled()
    assert "analyze" in wizard.status_label.text().lower()
    wizard.close()


def test_execute_requires_explicit_confirmation_matching_plan_hash(
    qapp, tmp_path, manual_jobs
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "Confirm.assetgen"
    wizard = ExitWoundImportWizard(job_controller=manual_jobs)
    _configure_wizard(
        wizard,
        source=source,
        document=info["document_path"],
        destination=destination,
    )
    wizard.analyze_button.click()
    qapp.processEvents()
    plan = wizard.current_plan
    assert plan is not None
    assert not wizard.execute_button.isEnabled()

    assert wizard.execute_import() is False
    assert "confirmation" in wizard.error_label.text().lower()
    assert manual_jobs.submitted_count == 0

    wizard.confirm_checkbox.setChecked(True)
    assert wizard.execute_button.isEnabled()
    assert wizard.execute_import(confirmation_hash="0" * 64) is False
    assert "hash" in wizard.error_label.text().lower()
    assert manual_jobs.submitted_count == 0
    assert not destination.exists()

    # Matching hash is accepted as explicit confirmation even without the box.
    wizard.confirm_checkbox.setChecked(False)
    assert wizard.execute_import(confirmation_hash=plan.plan_hash) is True
    assert manual_jobs.submitted_count == 1
    assert wizard.busy
    manual_jobs.run_next()
    qapp.processEvents()
    assert wizard.last_report is not None
    assert destination.is_dir()
    wizard.close()


def test_successful_legacy_import_renders_committed_report_and_source_evidence(
    qapp, tmp_path, manual_jobs
):
    source = tmp_path / "source"
    info = build_legacy_checkout(source)
    before = tree_snapshot(source)
    destination = tmp_path / "Legacy.assetgen"
    wizard = ExitWoundImportWizard(job_controller=manual_jobs)
    completed: list[object] = []
    wizard.import_completed.connect(lambda report: completed.append(report))
    _configure_wizard(
        wizard,
        source=source,
        document=info["document_path"],
        destination=destination,
    )
    wizard.analyze_button.click()
    qapp.processEvents()
    plan = wizard.current_plan
    assert plan is not None
    plan_text = wizard.plan_text.toPlainText()
    assert "Skipped legacy duplicate backups: 3" in plan_text
    assert "set-001" in plan_text
    assert "set-002" in plan_text
    assert "secondset" in plan_text
    assert plan.plan_hash in plan_text

    wizard.confirm_checkbox.setChecked(True)
    qapp.processEvents()
    wizard.execute_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1
    assert wizard.busy
    assert not wizard.execute_button.isEnabled()
    assert not wizard.analyze_button.isEnabled()
    assert not wizard.source_edit.isEnabled()
    assert not wizard.document_edit.isEnabled()
    assert not wizard.destination_edit.isEnabled()
    assert not wizard.browse_source_button.isEnabled()
    assert not wizard.browse_document_button.isEnabled()
    assert not wizard.browse_destination_button.isEnabled()
    assert not wizard.confirm_checkbox.isEnabled()
    assert wizard.plan_text.isEnabled()
    assert wizard.result_text.isEnabled()
    assert not destination.exists()

    manual_jobs.run_next()
    qapp.processEvents()
    assert not wizard.busy
    assert wizard.last_error is None
    report = wizard.last_report
    assert report is not None
    assert isinstance(report, ImportReport)
    assert len(completed) == 1
    assert completed[0] is report
    assert wizard.source_unchanged is True
    assert wizard.source_manifest_before == wizard.source_manifest_after
    assert len(wizard.source_manifest_before) == 64
    assert wizard.error_label.text() == ""
    assert wizard.rollback_label.text() == ""
    assert tree_snapshot(source) == before
    assert destination.is_dir()
    reopened = ProjectStore.open(destination, writable=False)
    try:
        config = reopened.load_config()
        assert config.active_set == "firstset"
        assert config.active_set == report.active_set
        assert {item.set_id for item in report.sets} == {
            "firstset",
            "secondset",
            "older",
        }
    finally:
        reopened.close()

    text = wizard.result_text.toPlainText()
    assert f"New project location: {report.destination}" in text
    assert f"Plan hash: {report.plan_hash}" in text
    assert f"Active set: {report.active_set}" in text
    assert f"Assets: {report.asset_count}" in text and report.asset_count == 4
    assert f"Sets: {report.set_count}" in text and report.set_count == 3
    assert f"Attempts: {report.attempt_count}" in text
    assert f"Images: {report.image_count}" in text
    assert f"Files: {report.file_count}" in text
    assert f"Bytes: {report.total_bytes}" in text
    assert "Issues: none" in text
    assert "Skipped legacy duplicate backups (3):" in text
    assert "set-001" in text
    assert "set-002" in text
    assert "secondset" in text
    assert "Source checkout unchanged: yes" in text
    assert f"Source manifest SHA-256 before: {wizard.source_manifest_before}" in text
    assert f"Source manifest SHA-256 after: {wizard.source_manifest_before}" in text
    assert "Import complete" in wizard.status_label.text()
    assert wizard.analyze_button.isEnabled()
    assert wizard.source_edit.isEnabled()
    assert wizard.browse_source_button.isEnabled()
    assert wizard.plan_text.isEnabled()
    assert not wizard.execute_button.isEnabled()
    wizard.close()


def test_damaged_import_renders_issues_in_committed_report(
    qapp, tmp_path, manual_jobs
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    (source / "assets/references/REF-PC.png").unlink()
    (source / "assets/source/BG01.png").unlink()
    before = tree_manifest(source)
    destination = tmp_path / "Damaged.assetgen"
    wizard = ExitWoundImportWizard(job_controller=manual_jobs)
    _configure_wizard(
        wizard,
        source=source,
        document=info["document_path"],
        destination=destination,
    )
    wizard.analyze_button.click()
    wizard.confirm_checkbox.setChecked(True)
    wizard.execute_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1
    manual_jobs.run_next()
    qapp.processEvents()

    report = wizard.last_report
    assert report is not None
    assert report.issues
    assert wizard.source_unchanged is True
    assert tree_manifest(source) == before
    text = wizard.result_text.toPlainText()
    assert f"Issues ({len(report.issues)}):" in text
    assert "missing_export_file" in text
    assert "missing_source_file" in text
    assert "assets/references/REF-PC.png" in text
    assert "Source checkout unchanged: yes" in text
    assert destination.is_dir()
    wizard.close()


def test_failure_shows_terminal_error_preserved_destination_and_controls(
    qapp, tmp_path, manual_jobs
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "Failure.assetgen"
    wizard = ExitWoundImportWizard(
        importer=_FailingImporter(),
        job_controller=manual_jobs,
    )
    failed: list[str] = []
    wizard.import_failed.connect(failed.append)
    _configure_wizard(
        wizard,
        source=source,
        document=info["document_path"],
        destination=destination,
    )
    wizard.analyze_button.click()
    wizard.confirm_checkbox.setChecked(True)
    wizard.execute_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1
    manual_jobs.run_next()
    qapp.processEvents()

    assert not wizard.busy
    assert wizard.last_report is None
    assert wizard.last_error is not None
    assert "injected import failure" in wizard.last_error
    assert "Import failed" in wizard.error_label.text()
    assert "injected import failure" in wizard.error_label.text()
    assert wizard.prior_state_preserved is True
    assert "Destination unchanged" in wizard.rollback_label.text()
    assert "Import committed" not in wizard.result_text.toPlainText()
    assert not destination.exists()
    assert list(tmp_path.glob(f".{destination.name}.import-*")) == []
    assert len(failed) == 1
    assert "injected import failure" in failed[0]
    assert wizard.analyze_button.isEnabled()
    assert wizard.source_edit.isEnabled()
    assert wizard.execute_button.isEnabled()
    assert wizard.confirm_checkbox.isEnabled()
    wizard.close()


def test_worker_success_without_committed_destination_is_not_success(
    qapp, tmp_path, manual_jobs
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "NoCommit.assetgen"
    wizard = ExitWoundImportWizard(
        importer=_NoCommitSuccessImporter(),
        job_controller=manual_jobs,
    )
    completed: list[object] = []
    failed: list[str] = []
    wizard.import_completed.connect(completed.append)
    wizard.import_failed.connect(failed.append)
    _configure_wizard(
        wizard,
        source=source,
        document=info["document_path"],
        destination=destination,
    )
    wizard.analyze_button.click()
    wizard.confirm_checkbox.setChecked(True)
    wizard.execute_button.click()
    qapp.processEvents()
    manual_jobs.run_next()
    qapp.processEvents()

    assert not wizard.busy
    assert wizard.last_report is None
    assert wizard.last_error is not None
    assert (
        "verification" in wizard.last_error.lower()
        or "committed" in wizard.last_error.lower()
    )
    assert "Import failed" in wizard.error_label.text()
    assert "Import committed" not in wizard.result_text.toPlainText()
    assert not destination.exists()
    assert completed == []
    assert len(failed) == 1
    assert wizard.prior_state_preserved is True
    assert "Destination unchanged" in wizard.rollback_label.text()
    assert wizard.analyze_button.isEnabled()
    assert wizard.execute_button.isEnabled()
    wizard.close()


def test_source_modified_during_import_is_reported_truthfully(
    qapp, tmp_path, manual_jobs
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "SourceChanged.assetgen"
    wizard = ExitWoundImportWizard(
        importer=_SourceMutatingImporter(),
        job_controller=manual_jobs,
    )
    completed: list[object] = []
    wizard.import_completed.connect(completed.append)
    _configure_wizard(
        wizard,
        source=source,
        document=info["document_path"],
        destination=destination,
    )
    wizard.analyze_button.click()
    wizard.confirm_checkbox.setChecked(True)
    wizard.execute_button.click()
    qapp.processEvents()
    manual_jobs.run_next()
    qapp.processEvents()

    assert not wizard.busy
    assert wizard.last_report is None
    assert wizard.source_unchanged is False
    assert wizard.source_manifest_before != wizard.source_manifest_after
    assert wizard.last_error is not None
    assert "Source checkout changed" in wizard.last_error
    assert "Source checkout changed" in wizard.error_label.text()
    assert completed == []
    assert (source / "unexpected-source-change.txt").is_file()
    assert destination.is_dir()
    assert wizard.analyze_button.isEnabled()
    assert wizard.execute_button.isEnabled()
    wizard.close()


def test_import_wizard_read_only_gate_disables_execution_only(
    qapp, tmp_path, manual_jobs
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "ReadOnly.assetgen"
    gate = MutationGate()
    wizard = ExitWoundImportWizard(
        job_controller=manual_jobs,
        mutation_gate=gate,
    )
    _configure_wizard(
        wizard,
        source=source,
        document=info["document_path"],
        destination=destination,
    )
    gate.set_read_only(True, "Project is read-only for this test")
    assert wizard.analyze_button.isEnabled()
    assert wizard.plan_text.isEnabled()
    wizard.analyze_button.click()
    qapp.processEvents()
    plan = wizard.current_plan
    assert plan is not None
    wizard.confirm_checkbox.setChecked(True)
    qapp.processEvents()
    assert not wizard.execute_button.isEnabled()
    assert wizard.execute_import(confirmation_hash=plan.plan_hash) is False
    assert "read-only" in wizard.error_label.text().lower()
    assert manual_jobs.submitted_count == 0

    gate.set_read_only(False)
    qapp.processEvents()
    assert wizard.execute_button.isEnabled()
    wizard.close()


def test_real_job_controller_executes_and_verifies_import_in_background(
    qapp,
    tmp_path,
    wait_until,
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    before = tree_manifest(source)
    destination = tmp_path / "BackgroundImport.assetgen"
    jobs = JobController()
    wizard = ExitWoundImportWizard(job_controller=jobs)
    try:
        _configure_wizard(
            wizard,
            source=source,
            document=info["document_path"],
            destination=destination,
        )
        wizard.analyze_button.click()
        assert wizard.current_plan is not None
        wizard.confirm_checkbox.setChecked(True)
        wizard.execute_button.click()
        wait_until(
            lambda: wizard.last_report is not None or wizard.last_error is not None
        )
        assert wizard.last_error is None
        assert wizard.last_report is not None
        assert not wizard.busy
        assert destination.is_dir()
        assert tree_manifest(source) == before
        assert "Source checkout unchanged: yes" in wizard.result_text.toPlainText()
    finally:
        wizard.close()


def test_workspace_import_wizard_cancel_close_and_reopen_visible_and_usable(
    qapp,
    tmp_path,
    make_store,
    make_settings,
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "ReopenImport.assetgen"
    workspace = ProjectWorkspace(
        store=make_store(),
        settings=make_settings(),
        source_chooser=lambda: source,
        document_chooser=lambda: info["document_path"],
        destination_chooser=lambda: destination,
    )
    workspace.show()
    qapp.processEvents()
    try:
        first = workspace.open_import_wizard()
        assert first is not None
        assert first is workspace.import_wizard
        assert first.isVisible()

        first.cancel_button.click()
        qapp.processEvents()
        assert not first.isVisible()
        assert workspace.import_wizard is None

        second = workspace.open_import_wizard()
        assert second is not None
        assert second is not first
        assert second is workspace.import_wizard
        assert second.isVisible()
        second.browse_source_button.click()
        second.browse_document_button.click()
        second.browse_destination_button.click()
        second.analyze_button.click()
        qapp.processEvents()
        assert second.current_plan is not None

        second.hide()
        qapp.processEvents()
        assert not second.isVisible()
        third = workspace.open_import_wizard()
        assert third is second
        assert third.isVisible()

        third.close()
        qapp.processEvents()
        assert workspace.import_wizard is None
    finally:
        workspace.close()


def test_project_workspace_orchestrates_import_wizard(
    qapp,
    tmp_path,
    make_store,
    manual_jobs,
    make_settings,
):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    before = tree_manifest(source)
    destination = tmp_path / "WorkspaceImport.assetgen"
    store = make_store()
    gate = MutationGate()
    workspace = ProjectWorkspace(
        store=store,
        settings=make_settings(),
        mutation_gate=gate,
        job_controller=manual_jobs,
        source_chooser=lambda: source,
        document_chooser=lambda: info["document_path"],
        destination_chooser=lambda: destination,
    )
    imported: list[object] = []
    workspace.import_completed.connect(imported.append)
    wizard = workspace.open_import_wizard()
    assert isinstance(wizard, ExitWoundImportWizard)
    assert wizard.mutation_gate is gate
    assert wizard.job_controller is manual_jobs
    wizard.browse_source_button.click()
    wizard.browse_document_button.click()
    wizard.browse_destination_button.click()
    wizard.analyze_button.click()
    qapp.processEvents()
    assert wizard.current_plan is not None
    wizard.confirm_checkbox.setChecked(True)
    wizard.execute_button.click()
    qapp.processEvents()
    assert manual_jobs.submitted_count == 1
    assert wizard.busy
    assert workspace.tabs.isEnabled()
    assert workspace.set_manager.create_set_button.isEnabled()
    assert workspace.statistics_view.refresh_button.isEnabled()
    manual_jobs.run_next()
    qapp.processEvents()
    assert wizard.last_report is not None
    assert len(imported) == 1
    assert imported[0] is wizard.last_report
    assert "Import complete" in workspace.status_label.text()
    assert str(destination) in workspace.status_label.text()
    assert tree_manifest(source) == before
    assert destination.is_dir()
    wizard.close()
