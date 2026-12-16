"""Exit Wound one-time import wizard with explicit plan confirmation."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from assetgen.formats.jsonio import read_json
from assetgen.generation.service import AttemptRecorder
from assetgen.importers import ExitWoundImporter, ImportPlan, ImportReport
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import JobController, MutationGate
from assetgen.ui.theme import ThemeManager

__all__ = ["ExitWoundImportWizard", "tree_digest"]

PathChooserFn = Callable[[], Path | str | None]


@dataclass(frozen=True, slots=True)
class _ImportOutcome:
    report: Any
    source_before: str
    source_after: str


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def tree_digest(root: Path | str) -> str:
    """Return a stable SHA-256 digest of a tree's paths, types, and bytes."""

    path = Path(root)
    digest = hashlib.sha256()
    if not path.exists() and not path.is_symlink():
        digest.update(b"missing\0")
        return digest.hexdigest()
    if path.is_symlink():
        digest.update(b"symlink-root\0" + os.fsencode(os.readlink(path)))
        return digest.hexdigest()
    entries: list[tuple[str, str, bytes]] = []

    def walk(current: Path) -> None:
        try:
            children = sorted(current.iterdir(), key=lambda entry: entry.name)
        except OSError:
            entries.append(
                (
                    current.relative_to(path).as_posix() if current != path else ".",
                    "E",
                    b"unreadable",
                )
            )
            return
        for child in children:
            relative = child.relative_to(path).as_posix()
            if child.is_symlink():
                entries.append((relative, "L", os.fsencode(os.readlink(child))))
                continue
            if child.is_dir():
                entries.append((relative, "D", b""))
                walk(child)
                continue
            try:
                size = child.stat().st_size
                file_digest = _hash_file(child)
            except OSError:
                entries.append((relative, "E", b"unreadable"))
                continue
            entries.append(
                (
                    relative,
                    "F",
                    str(size).encode("ascii") + b"\0" + file_digest.encode("ascii"),
                )
            )

    if path.is_file():
        try:
            entries.append(
                (
                    ".",
                    "F",
                    str(path.stat().st_size).encode("ascii")
                    + b"\0"
                    + _hash_file(path).encode("ascii"),
                )
            )
        except OSError:
            entries.append((".", "E", b"unreadable"))
    else:
        walk(path)
    entries.sort(key=lambda item: item[0])
    for relative, kind, payload in entries:
        digest.update(kind.encode("ascii"))
        digest.update(b"\0")
        digest.update(os.fsencode(relative))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\0")
    return digest.hexdigest()


def _plan_counts(plan: ImportPlan) -> dict[str, int]:
    details = plan.details if isinstance(plan.details, Mapping) else {}
    raw_sets = details.get("sets", ()) or ()
    sets = list(raw_sets)
    attempt_count = 0
    image_count = 0
    for set_plan in sets:
        if not isinstance(set_plan, Mapping):
            continue
        attempts_by_asset = set_plan.get("attempts") or {}
        if not isinstance(attempts_by_asset, Mapping):
            continue
        for attempts in attempts_by_asset.values():
            if not isinstance(attempts, (list, tuple)):
                continue
            attempt_count += len(attempts)
            for attempt in attempts:
                if not isinstance(attempt, Mapping):
                    continue
                images = attempt.get("images") or ()
                if isinstance(images, (list, tuple)):
                    image_count += len(images)
    return {
        "assets": len(plan.document.assets),
        "sets": len(sets),
        "attempts": attempt_count,
        "images": image_count,
        "files": len(plan.files),
        "bytes": sum(item.size or 0 for item in plan.files),
    }


def _skipped_snapshots(plan: ImportPlan) -> list[Mapping[str, Any]]:
    details = plan.details if isinstance(plan.details, Mapping) else {}
    legacy = details.get("legacy", {})
    if not isinstance(legacy, Mapping):
        return []
    raw = legacy.get("skipped_snapshots", ()) or ()
    return [item for item in raw if isinstance(item, Mapping)]


def _issue_location(issue: Any) -> str:
    parts: list[str] = []
    for label, value in (
        ("asset", getattr(issue, "asset_id", None)),
        ("set", getattr(issue, "set_id", None)),
        ("line", getattr(issue, "line", None)),
        ("path", getattr(issue, "path", None)),
    ):
        if value is not None:
            parts.append(f"{label} {value}")
    return ", ".join(parts)


def _issue_line(issue: Any) -> str:
    location = _issue_location(issue)
    suffix = f" ({location})" if location else ""
    return f"  [{issue.severity}] {issue.code}: {issue.message}{suffix}"


class ExitWoundImportWizard(QDialog):
    """Analyze an Exit Wound checkout, confirm the plan hash, and import."""

    busy_changed = Signal(bool)
    plan_ready = Signal(object)
    import_completed = Signal(object)
    import_failed = Signal(str)
    error_occurred = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        importer: ExitWoundImporter | None = None,
        job_controller: JobController | None = None,
        mutation_gate: MutationGate | None = None,
        source_chooser: PathChooserFn | None = None,
        document_chooser: PathChooserFn | None = None,
        destination_chooser: PathChooserFn | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("exitWoundImportWizard")
        self.setWindowTitle("Import Exit Wound checkout")
        self.setModal(False)
        self.setMinimumWidth(760)
        self._importer = importer if importer is not None else ExitWoundImporter()
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self.mutation_gate = self._gate
        self._owns_jobs = job_controller is None
        self._jobs = (
            job_controller if job_controller is not None else JobController(self)
        )
        self._source_chooser = (
            source_chooser if source_chooser is not None else self._default_source_chooser
        )
        self._document_chooser = (
            document_chooser
            if document_chooser is not None
            else self._default_document_chooser
        )
        self._destination_chooser = (
            destination_chooser
            if destination_chooser is not None
            else self._default_destination_chooser
        )
        self._plan: ImportPlan | None = None
        self._pending_plan: ImportPlan | None = None
        self._pending_destination_before: str | None = None
        self._busy = False
        self._setting_paths = False

        self.last_plan: ImportPlan | None = None
        self.last_report: ImportReport | None = None
        self.last_error: str | None = None
        self.rollback_status: str = ""
        self.prior_state_preserved: bool | None = None
        self.source_unchanged: bool | None = None
        self.source_manifest_before: str | None = None
        self.source_manifest_after: str | None = None

        self._build_ui()
        self._connect_signals()
        self._update_controls()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _default_source_chooser(self) -> Path | str | None:
        selected = QFileDialog.getExistingDirectory(
            self, "Choose Exit Wound checkout"
        )
        return selected if selected else None

    def _default_document_chooser(self) -> Path | str | None:
        selected, _filter = QFileDialog.getOpenFileName(
            self,
            "Choose Document 4",
            "",
            "Markdown document (*.md);;All files (*)",
        )
        return selected if selected else None

    def _default_destination_chooser(self) -> Path | str | None:
        selected, _filter = QFileDialog.getSaveFileName(
            self,
            "Choose new AssetGen project destination",
            "",
            "AssetGen project (*.assetgen)",
        )
        return selected if selected else None

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self.heading_label = QLabel("Import Exit Wound checkout")
        self.heading_label.setObjectName("importHeadingLabel")
        font = self.heading_label.font()
        font.setBold(True)
        self.heading_label.setFont(font)
        layout.addWidget(self.heading_label)

        note = QLabel(
            "The source checkout is read-only: it is never deleted or modified. "
            "The destination is created atomically after explicit confirmation "
            "of the exact plan hash."
        )
        note.setObjectName("importReadOnlyNoteLabel")
        note.setWordWrap(True)
        layout.addWidget(note)

        form = QGridLayout()
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(6)

        self.source_edit = QLineEdit()
        self.source_edit.setObjectName("importSourceEdit")
        self.source_edit.setPlaceholderText("Exit Wound checkout folder")
        self.source_edit.setAccessibleName("Source checkout folder")
        self.browse_source_button = QPushButton("Choose source folder…")
        self.browse_source_button.setObjectName("importBrowseSourceButton")
        self.browse_source_button.setAutoDefault(False)
        form.addWidget(QLabel("Source checkout:"), 0, 0)
        form.addWidget(self.source_edit, 0, 1)
        form.addWidget(self.browse_source_button, 0, 2)

        self.document_edit = QLineEdit()
        self.document_edit.setObjectName("importDocumentEdit")
        self.document_edit.setPlaceholderText(
            "Optional alternative Document 4 path (default: docs/…)"
        )
        self.document_edit.setAccessibleName("Document 4 path")
        self.browse_document_button = QPushButton("Choose Document 4…")
        self.browse_document_button.setObjectName("importBrowseDocumentButton")
        self.browse_document_button.setAutoDefault(False)
        form.addWidget(QLabel("Document 4:"), 1, 0)
        form.addWidget(self.document_edit, 1, 1)
        form.addWidget(self.browse_document_button, 1, 2)

        self.destination_edit = QLineEdit()
        self.destination_edit.setObjectName("importDestinationEdit")
        self.destination_edit.setPlaceholderText(
            "New project destination, e.g. Imported.assetgen"
        )
        self.destination_edit.setAccessibleName("Destination project")
        self.browse_destination_button = QPushButton("Choose destination…")
        self.browse_destination_button.setObjectName("importBrowseDestinationButton")
        self.browse_destination_button.setAutoDefault(False)
        form.addWidget(QLabel("Destination project:"), 2, 0)
        form.addWidget(self.destination_edit, 2, 1)
        form.addWidget(self.browse_destination_button, 2, 2)
        layout.addLayout(form)

        buttons = QHBoxLayout()
        self.analyze_button = QPushButton("Analyze import")
        self.analyze_button.setObjectName("importAnalyzeButton")
        self.analyze_button.setProperty("primary", True)
        self.analyze_button.setToolTip(
            "Run a read-only preflight and show every planned asset, file, and issue"
        )
        self.confirm_checkbox = QCheckBox(
            "I confirm this import plan and its destination"
        )
        self.confirm_checkbox.setObjectName("importConfirmCheckbox")
        self.execute_button = QPushButton("Import project")
        self.execute_button.setObjectName("importExecuteButton")
        self.execute_button.setToolTip(
            "Execute the confirmed plan in the background; the plan hash is verified"
        )
        self.cancel_button = QPushButton("Close")
        self.cancel_button.setObjectName("importCancelButton")
        for button in (
            self.analyze_button,
            self.confirm_checkbox,
            self.execute_button,
            self.cancel_button,
        ):
            if isinstance(button, QPushButton):
                button.setAutoDefault(False)
                button.setDefault(False)
        buttons.addWidget(self.analyze_button)
        buttons.addWidget(self.confirm_checkbox)
        buttons.addWidget(self.execute_button)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)

        plan_group = QGroupBox("Import plan preview")
        plan_group.setObjectName("importPlanGroup")
        plan_layout = QVBoxLayout(plan_group)
        self.plan_text = QPlainTextEdit()
        self.plan_text.setObjectName("importPlanText")
        self.plan_text.setReadOnly(True)
        self.plan_text.setPlaceholderText(
            "Analyze to review destination, counts, source paths, issues, "
            "integrity markers, skipped legacy backups, and the plan hash."
        )
        self.plan_text.setMinimumHeight(160)
        plan_layout.addWidget(self.plan_text)
        layout.addWidget(plan_group, 1)

        result_group = QGroupBox("Committed import report")
        result_group.setObjectName("importResultGroup")
        result_layout = QVBoxLayout(result_group)
        self.result_text = QPlainTextEdit()
        self.result_text.setObjectName("importResultText")
        self.result_text.setReadOnly(True)
        self.result_text.setPlaceholderText(
            "After verification, the committed report lists counts, issues, "
            "skipped duplicate legacy backups, location, and source evidence."
        )
        self.result_text.setMinimumHeight(140)
        result_layout.addWidget(self.result_text)
        layout.addWidget(result_group, 1)

        self.error_label = QLabel("")
        self.error_label.setObjectName("importErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        self.rollback_label = QLabel("")
        self.rollback_label.setObjectName("importRollbackLabel")
        self.rollback_label.setWordWrap(True)
        self.rollback_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.rollback_label.setStyleSheet(f"color: {tokens['warning']};")
        self.rollback_label.setVisible(False)
        layout.addWidget(self.rollback_label)

        self.status_label = QLabel("")
        self.status_label.setObjectName("importStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {tokens['text_muted']};")
        layout.addWidget(self.status_label)

        self._gate.register(self.execute_button)

    def _connect_signals(self) -> None:
        self._gate.changed.connect(self._update_controls)
        self.browse_source_button.clicked.connect(
            lambda _checked=False: self.choose_source()
        )
        self.browse_document_button.clicked.connect(
            lambda _checked=False: self.choose_document()
        )
        self.browse_destination_button.clicked.connect(
            lambda _checked=False: self.choose_destination()
        )
        self.source_edit.textChanged.connect(
            lambda _text: self._on_path_edited()
        )
        self.document_edit.textChanged.connect(
            lambda _text: self._on_path_edited()
        )
        self.destination_edit.textChanged.connect(
            lambda _text: self._on_path_edited()
        )
        self.analyze_button.clicked.connect(
            lambda _checked=False: self.analyze()
        )
        self.confirm_checkbox.toggled.connect(
            lambda _checked=False: self._update_controls()
        )
        self.execute_button.clicked.connect(
            lambda _checked=False: self.execute_import()
        )
        self.cancel_button.clicked.connect(lambda _checked=False: self.reject())

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def job_controller(self) -> Any:
        return self._jobs

    @property
    def importer(self) -> Any:
        return self._importer

    @property
    def current_plan(self) -> ImportPlan | None:
        return self._plan

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def is_running(self) -> bool:
        return self._busy

    # ------------------------------------------------------------------
    # Path selection
    # ------------------------------------------------------------------

    def choose_source(self) -> str | None:
        selected = self._source_chooser()
        if selected is None or str(selected) == "":
            return None
        text = str(selected)
        self.source_edit.setText(text)
        return text

    def choose_document(self) -> str | None:
        selected = self._document_chooser()
        if selected is None or str(selected) == "":
            return None
        text = str(selected)
        self.document_edit.setText(text)
        return text

    def choose_destination(self) -> str | None:
        selected = self._destination_chooser()
        if selected is None or str(selected) == "":
            return None
        text = str(selected)
        self.destination_edit.setText(text)
        return text

    def set_paths(
        self,
        *,
        source: Path | str | None = None,
        document: Path | str | None = None,
        destination: Path | str | None = None,
    ) -> None:
        self._setting_paths = True
        try:
            if source is not None:
                self.source_edit.setText(str(source))
            if document is not None:
                self.document_edit.setText(str(document))
            if destination is not None:
                self.destination_edit.setText(str(destination))
        finally:
            self._setting_paths = False
        self._invalidate_plan("Paths changed — analyze the import plan again.")

    def _on_path_edited(self) -> None:
        if self._setting_paths or self._busy:
            return
        self._invalidate_plan("Paths changed — analyze the import plan again.")

    # ------------------------------------------------------------------
    # Error / status / controls
    # ------------------------------------------------------------------

    def _show_error(self, message: str) -> None:
        self.last_error = message
        self.error_label.setText(message)
        self.error_label.setVisible(True)
        self.error_occurred.emit(message)

    def _clear_error(self) -> None:
        self.last_error = None
        self.error_label.clear()
        self.error_label.setVisible(False)

    def _show_status(self, message: str) -> None:
        self.status_label.setText(message)

    def _invalidate_plan(self, message: str | None = None) -> None:
        if self._busy:
            return
        self._plan = None
        self._pending_plan = None
        self._pending_destination_before = None
        self.last_report = None
        self.source_unchanged = None
        self.source_manifest_before = None
        self.source_manifest_after = None
        self.rollback_status = ""
        self.prior_state_preserved = None
        self.plan_text.clear()
        self.result_text.clear()
        self.confirm_checkbox.blockSignals(True)
        try:
            self.confirm_checkbox.setChecked(False)
        finally:
            self.confirm_checkbox.blockSignals(False)
        self._clear_error()
        self.rollback_label.clear()
        self.rollback_label.setVisible(False)
        if message is not None:
            self._show_status(message)
        self._update_controls()

    def _update_controls(self) -> None:
        busy = self._busy
        execute_enabled = (
            not busy
            and self._plan is not None
            and self.confirm_checkbox.isChecked()
        )
        self._gate.set_writable_enabled(self.execute_button, execute_enabled)
        self.source_edit.setEnabled(not busy)
        self.document_edit.setEnabled(not busy)
        self.destination_edit.setEnabled(not busy)
        self.browse_source_button.setEnabled(not busy)
        self.browse_document_button.setEnabled(not busy)
        self.browse_destination_button.setEnabled(not busy)
        self.analyze_button.setEnabled(not busy)
        self.confirm_checkbox.setEnabled(not busy)
        self.cancel_button.setEnabled(not busy)
        self.plan_text.setEnabled(True)
        self.result_text.setEnabled(True)

    def _set_busy(self, busy: bool) -> None:
        changed = busy != self._busy
        self._busy = bool(busy)
        self._update_controls()
        if changed:
            self.busy_changed.emit(self._busy)

    # ------------------------------------------------------------------
    # Plan preview
    # ------------------------------------------------------------------

    def _render_plan_text(self, plan: ImportPlan) -> None:
        counts = _plan_counts(plan)
        details = plan.details if isinstance(plan.details, Mapping) else {}
        skipped = _skipped_snapshots(plan)
        blocking = [issue for issue in plan.issues if issue.is_blocking]
        warnings = [issue for issue in plan.issues if not issue.is_blocking]
        lines = [
            "Import plan preview",
            f"Destination: {plan.destination}",
            f"Source root: {plan.source_root}",
            f"Document 4: {plan.document_path}",
            f"Active set: {details.get('active_set')}",
            f"Source mode: {details.get('source_mode')}",
            f"Plan hash: {plan.plan_hash}",
            "",
            f"Assets: {counts['assets']}",
            f"Sets: {counts['sets']}",
            f"Attempts: {counts['attempts']}",
            f"Images: {counts['images']}",
            f"Files: {counts['files']}",
            f"Bytes: {counts['bytes']}",
        ]
        raw_sets = details.get("sets", ()) or ()
        for set_plan in raw_sets:
            if not isinstance(set_plan, Mapping):
                continue
            set_id = set_plan.get("set_id")
            name = set_plan.get("name")
            active = "active" if set_plan.get("active") else "inactive"
            attempts_by_asset = set_plan.get("attempts") or {}
            attempt_count = (
                sum(len(items) for items in attempts_by_asset.values())
                if isinstance(attempts_by_asset, Mapping)
                else 0
            )
            approvals = set_plan.get("approvals") or {}
            lines.append(
                f"  Set {set_id} ({name}): {active}, "
                f"{len(approvals) if isinstance(approvals, Mapping) else 0} approved, "
                f"{attempt_count} attempts"
            )
        lines.append("")
        lines.append(f"Blocking integrity issues: {len(blocking)}")
        lines.append(f"Warnings: {len(warnings)}")
        if plan.issues:
            for issue in plan.issues:
                lines.append(_issue_line(issue))
        else:
            lines.append("Integrity issues: none")
        lines.append("")
        lines.append(
            f"Skipped legacy duplicate backups: {len(skipped)}"
        )
        if skipped:
            for item in skipped:
                lines.append(
                    f"  {item.get('name')}: {item.get('reason')} "
                    f"({item.get('code')})"
                )
        else:
            lines.append("  none")
        lines.append("")
        lines.append(f"Source paths: {len(plan.files)}")
        shown = 0
        for item in plan.files:
            if shown >= 200:
                break
            lines.append(
                f"  {item.role}: {item.source_path} -> "
                f"{item.destination_path}"
            )
            shown += 1
        if len(plan.files) > shown:
            lines.append(f"  … {len(plan.files) - shown} more source paths")
        self.plan_text.setPlainText("\n".join(lines))

    def analyze(self) -> ImportPlan | None:
        if self._busy:
            self._show_error("An import is already running.")
            return None
        source = self.source_edit.text().strip()
        document = self.document_edit.text().strip() or None
        destination = self.destination_edit.text().strip()
        if not source or not destination:
            self._show_error(
                "Choose a source checkout and destination project before analyzing."
            )
            return None
        try:
            plan = self._importer.plan(source, document, destination)
        except Exception as exc:  # noqa: BLE001 - readable planning failure
            self._invalidate_plan()
            self._show_error(f"Import analysis failed: {exc}")
            return None
        self._plan = plan
        self.last_plan = plan
        self._pending_plan = None
        self._pending_destination_before = None
        self.last_report = None
        self.last_error = None
        self.rollback_status = ""
        self.prior_state_preserved = None
        self.source_unchanged = None
        self.source_manifest_before = None
        self.source_manifest_after = None
        self._clear_error()
        self.rollback_label.clear()
        self.rollback_label.setVisible(False)
        self.result_text.clear()
        self.confirm_checkbox.blockSignals(True)
        try:
            self.confirm_checkbox.setChecked(False)
        finally:
            self.confirm_checkbox.blockSignals(False)
        self._render_plan_text(plan)
        self._show_status(
            "Import plan ready — review it and confirm explicitly before importing."
        )
        self._update_controls()
        self.plan_ready.emit(plan)
        return plan

    # ------------------------------------------------------------------
    # Execute
    # ------------------------------------------------------------------

    def execute_import(self, confirmation_hash: str | None = None) -> bool:
        if self._busy:
            self._show_error("An import is already running.")
            return False
        if self._gate.read_only:
            self._show_error(
                "Project is read-only; importing is disabled in this window."
            )
            return False
        plan = self._plan
        if plan is None:
            self._show_error("Analyze an import plan before importing.")
            return False
        if confirmation_hash is None:
            if not self.confirm_checkbox.isChecked():
                self._show_error(
                    "Explicit confirmation matching the import plan hash is "
                    "required before importing."
                )
                return False
            confirmation_hash = plan.plan_hash
        elif confirmation_hash != plan.plan_hash:
            self._show_error(
                "Confirmation hash does not match the current import plan."
            )
            return False

        destination_before = tree_digest(plan.destination)
        self._pending_plan = plan
        self._pending_destination_before = destination_before
        self.last_report = None
        self.last_error = None
        self.rollback_status = ""
        self.prior_state_preserved = None
        self.source_unchanged = None
        self.source_manifest_before = None
        self.source_manifest_after = None
        self._clear_error()
        self.rollback_label.clear()
        self.rollback_label.setVisible(False)
        self.result_text.clear()
        self._show_status("Import running…")
        self._set_busy(True)

        importer = self._importer
        plan_hash = confirmation_hash
        source_root = plan.source_root

        def work() -> _ImportOutcome:
            before = tree_digest(source_root)
            report = importer.execute(plan, plan_hash)
            after = tree_digest(source_root)
            return _ImportOutcome(
                report=report, source_before=before, source_after=after
            )

        def on_success(outcome: Any) -> None:
            self._on_job_success(outcome)

        def on_failure(exc: BaseException) -> None:
            self._on_job_failure(exc)

        try:
            self._jobs.submit(work, on_success, on_failure)
        except Exception as exc:  # noqa: BLE001 - terminal UI failure path
            self._on_job_failure(exc)
            return False
        return True

    # ------------------------------------------------------------------
    # Completion verification and committed report
    # ------------------------------------------------------------------

    def _on_job_success(self, outcome: Any) -> None:
        plan = self._pending_plan
        destination_before = self._pending_destination_before
        self._pending_plan = None
        self._pending_destination_before = None
        if plan is None:
            self._fail_import(
                "Import worker returned a result without a pending plan.",
                None,
                None,
            )
            return
        if not isinstance(outcome, _ImportOutcome):
            self._fail_import(
                "Committed import verification failed: worker returned no "
                "valid import result.",
                plan,
                destination_before,
            )
            return
        self.source_manifest_before = outcome.source_before
        self.source_manifest_after = outcome.source_after
        if outcome.source_before != outcome.source_after:
            self.source_unchanged = False
            self._fail_import(
                "Source checkout changed during import: before manifest "
                f"{outcome.source_before}, after manifest {outcome.source_after}.",
                plan,
                destination_before,
                source_unchanged=False,
                source_before=outcome.source_before,
                source_after=outcome.source_after,
            )
            return
        report = outcome.report
        detail = self._verify_report_and_destination(report, plan)
        if detail is not None:
            self.source_unchanged = True
            self._fail_import(
                f"Committed import verification failed: {detail}",
                plan,
                destination_before,
                source_unchanged=True,
                source_before=outcome.source_before,
                source_after=outcome.source_after,
            )
            return
        assert isinstance(report, ImportReport)
        self.source_unchanged = True
        self.last_report = report
        self.last_error = None
        self.rollback_status = ""
        self.prior_state_preserved = None
        self._clear_error()
        self.rollback_label.clear()
        self.rollback_label.setVisible(False)
        self._render_committed_report(report, plan)
        self._plan = None
        self.confirm_checkbox.blockSignals(True)
        try:
            self.confirm_checkbox.setChecked(False)
        finally:
            self.confirm_checkbox.blockSignals(False)
        self._show_status(
            f"Import complete: committed project at {report.destination}"
        )
        self._set_busy(False)
        self.import_completed.emit(report)

    def _on_job_failure(self, exc: BaseException) -> None:
        plan = self._pending_plan or self._plan
        destination_before = self._pending_destination_before
        self._pending_plan = None
        self._pending_destination_before = None
        message = str(exc) or exc.__class__.__name__
        self._fail_import(message, plan, destination_before)

    def _verify_report_and_destination(
        self, report: Any, plan: ImportPlan
    ) -> str | None:
        """Return a readable verification failure, or None when committed."""

        if not isinstance(report, ImportReport):
            return "worker returned no valid ImportReport."
        if report.plan_hash != plan.plan_hash:
            return "report plan hash does not match the confirmed plan."
        try:
            report_destination = Path(report.destination).expanduser().resolve(
                strict=False
            )
        except (TypeError, OSError):
            return "report destination is not a readable path."
        if report_destination != Path(plan.destination).resolve(strict=False):
            return "report destination does not match the planned destination."
        expected = _plan_counts(plan)
        actual_counts = (
            report.asset_count,
            report.set_count,
            report.attempt_count,
            report.image_count,
            report.file_count,
        )
        expected_counts = (
            expected["assets"],
            expected["sets"],
            expected["attempts"],
            expected["images"],
            expected["files"],
        )
        if actual_counts != expected_counts:
            return (
                "report counts do not match the confirmed plan: "
                f"report {actual_counts}, plan {expected_counts}."
            )
        if tuple(report.issues) != tuple(plan.issues):
            return "report issues do not match the confirmed plan issues."
        if report.total_bytes != expected["bytes"]:
            return "report byte total does not match the confirmed plan."
        expected_skipped = [
            (
                item.get("name"),
                item.get("reason"),
                item.get("code", "skipped"),
            )
            for item in _skipped_snapshots(plan)
        ]
        actual_skipped = [
            (item.name, item.reason, item.code)
            for item in report.skipped_legacy_snapshots
        ]
        if actual_skipped != expected_skipped:
            return (
                "report skipped legacy snapshots do not match the confirmed "
                "plan."
            )
        details = plan.details if isinstance(plan.details, Mapping) else {}
        if report.legacy_converted != (details.get("source_mode") == "legacy"):
            return "report legacy conversion flag does not match the plan."
        destination = Path(plan.destination)
        if not destination.is_dir():
            return f"no committed project directory exists at {destination}."
        try:
            reopened = ProjectStore.open(destination, writable=False)
        except Exception as exc:  # noqa: BLE001 - verification failure path
            return f"cannot reopen committed destination project: {exc}"
        try:
            self._verify_reopened_project(reopened, report, plan)
        except Exception as exc:  # noqa: BLE001 - verification failure path
            return str(exc)
        finally:
            reopened.close()
        return None

    def _verify_reopened_project(
        self, store: ProjectStore, report: ImportReport, plan: ImportPlan
    ) -> None:
        config = store.load_config()
        if config.active_set != report.active_set:
            raise RuntimeError(
                f"committed active set {config.active_set!r} does not match "
                f"report {report.active_set!r}."
            )
        details = plan.details if isinstance(plan.details, Mapping) else {}
        expected_active = details.get("active_set")
        if expected_active is not None and config.active_set != expected_active:
            raise RuntimeError(
                f"committed active set {config.active_set!r} does not match "
                f"the plan active set {expected_active!r}."
            )
        assets = InventoryService(store).assets()
        plan_ids = {asset.id for asset in plan.document.assets}
        store_ids = {asset.id for asset in assets}
        if len(assets) != report.asset_count or store_ids != plan_ids:
            raise RuntimeError(
                "committed inventory assets do not match the import report."
            )
        if len(report.sets) != report.set_count:
            raise RuntimeError(
                "report set list length does not match its set count."
            )
        try:
            set_dirs = sorted(
                child.name
                for child in store.paths.sets.iterdir()
                if child.is_dir()
                and not child.name.startswith(".")
                and (child / "set.json").is_file()
            )
        except OSError as exc:
            raise RuntimeError(f"cannot inspect committed sets: {exc}") from exc
        report_set_ids = sorted(item.set_id for item in report.sets)
        if set_dirs != report_set_ids:
            raise RuntimeError(
                "committed set directories do not match the import report."
            )
        recorder = AttemptRecorder(store)
        total_attempts = 0
        total_images = 0
        for item in report.sets:
            metadata = store.load_set_metadata(item.set_id)
            if metadata.name != item.name:
                raise RuntimeError(
                    f"committed set {item.set_id!r} metadata name does not "
                    "match the report."
                )
            state = store.load_state(item.set_id)
            approved = sum(
                1 for asset_state in state.assets.values() if asset_state.is_approved
            )
            if approved != item.approved_count:
                raise RuntimeError(
                    f"committed set {item.set_id!r} approved count does not "
                    "match the report."
                )
            set_attempts = 0
            set_images = 0
            for asset in assets:
                for record in recorder.list(item.set_id, asset.id):
                    set_attempts += 1
                    set_images += len(record.images)
            if set_attempts != item.attempt_count:
                raise RuntimeError(
                    f"committed set {item.set_id!r} attempt count does not "
                    "match the report."
                )
            if set_images != item.image_count:
                raise RuntimeError(
                    f"committed set {item.set_id!r} image count does not "
                    "match the report."
                )
            total_attempts += set_attempts
            total_images += set_images
            integration_path = store.paths.integration_file(item.set_id)
            if not integration_path.is_file() or integration_path.is_symlink():
                raise RuntimeError(
                    f"committed integration record for set {item.set_id!r} is "
                    "missing."
                )
            integration = read_json(integration_path)
            if (
                not isinstance(integration, Mapping)
                or integration.get("import_plan_hash") != report.plan_hash
            ):
                raise RuntimeError(
                    f"committed integration record for set {item.set_id!r} "
                    "does not match the import plan hash."
                )
        if total_attempts != report.attempt_count:
            raise RuntimeError(
                "committed attempt total does not match the import report."
            )
        if total_images != report.image_count:
            raise RuntimeError(
                "committed image total does not match the import report."
            )
        events = store.events.read()
        import_event_found = False
        for event in events:
            if event.type != "import.completed":
                continue
            payload = event.payload if isinstance(event.payload, Mapping) else {}
            if payload.get("plan_hash") == report.plan_hash:
                import_event_found = True
                break
        if not import_event_found:
            raise RuntimeError(
                "committed import.completed event matching the plan hash is "
                "missing."
            )

    def _render_committed_report(
        self, report: ImportReport, plan: ImportPlan
    ) -> None:
        lines = [
            "Import committed",
            f"New project location: {report.destination}",
            f"Plan hash: {report.plan_hash}",
            f"Active set: {report.active_set}",
            f"Assets: {report.asset_count}",
            f"Sets: {report.set_count}",
            f"Attempts: {report.attempt_count}",
            f"Images: {report.image_count}",
            f"Files: {report.file_count}",
            f"Bytes: {report.total_bytes}",
            f"Source root: {plan.source_root}",
        ]
        if report.issues:
            lines.append(f"Issues ({len(report.issues)}):")
            for issue in report.issues:
                lines.append(_issue_line(issue))
        else:
            lines.append("Issues: none")
        skipped = report.skipped_legacy_snapshots
        if skipped:
            lines.append(
                f"Skipped legacy duplicate backups ({len(skipped)}):"
            )
            for item in skipped:
                lines.append(f"  {item.name}: {item.reason} ({item.code})")
        else:
            lines.append("Skipped legacy duplicate backups (0): none")
        lines.append(
            "Source checkout unchanged: yes"
            if self.source_unchanged
            else "Source checkout unchanged: no"
        )
        lines.append(
            f"Source manifest SHA-256 before: {self.source_manifest_before}"
        )
        lines.append(
            f"Source manifest SHA-256 after: {self.source_manifest_after}"
        )
        self.result_text.setPlainText("\n".join(lines))

    def _fail_import(
        self,
        message: str,
        plan: ImportPlan | None,
        destination_before: str | None,
        *,
        source_unchanged: bool | None = None,
        source_before: str | None = None,
        source_after: str | None = None,
    ) -> None:
        self._busy = False
        self.last_report = None
        self.last_error = message
        self.error_label.setText(f"Import failed: {message}")
        self.error_label.setVisible(True)
        self.error_occurred.emit(message)
        if source_unchanged is not None:
            self.source_unchanged = source_unchanged
        if source_before is not None:
            self.source_manifest_before = source_before
        if source_after is not None:
            self.source_manifest_after = source_after
        if plan is None:
            preserved = False
            self.rollback_status = (
                "Rollback status unavailable: no pending import plan was found."
            )
        else:
            after = tree_digest(plan.destination)
            preserved = (
                destination_before is not None and after == destination_before
            )
            if preserved:
                self.rollback_status = (
                    "Destination unchanged; no partial project was written."
                )
            else:
                self.rollback_status = (
                    "Destination differs from its prior state; inspect the "
                    "destination folder."
                )
        self.prior_state_preserved = preserved
        self.rollback_label.setText(self.rollback_status)
        self.rollback_label.setVisible(True)
        result_lines = [
            f"Import failed: {message}",
            f"Rollback: {self.rollback_status}",
        ]
        if source_unchanged is not None:
            result_lines.append(
                "Source checkout unchanged: "
                + ("yes" if source_unchanged else "no")
            )
            result_lines.append(
                f"Source manifest SHA-256 before: {self.source_manifest_before}"
            )
            result_lines.append(
                f"Source manifest SHA-256 after: {self.source_manifest_after}"
            )
        self.result_text.setPlainText("\n".join(result_lines))
        self._show_status(f"Import failed: {message}")
        self._update_controls()
        self.busy_changed.emit(False)
        self.import_failed.emit(message)
