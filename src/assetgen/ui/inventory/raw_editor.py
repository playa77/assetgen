"""Raw canonical inventory text editor with line-level diagnostics."""

from __future__ import annotations

import sysconfig
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QTextCursor, QTextFormat
from PySide6.QtWidgets import (
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError, ConflictError, ValidationFailed
from assetgen.domain.models import AssetDefinition, Diagnostic, GroupDefinition
from assetgen.formats.inventory import (
    InventoryParseResult,
    parse_inventory,
    write_inventory,
)
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import MutationGate
from assetgen.ui.theme import ThemeManager

__all__ = [
    "DIAGNOSTIC_COLUMNS",
    "FORMAT_HELP_FALLBACK",
    "RawInventoryEditor",
    "load_format_help_text",
]

DIAGNOSTIC_COLUMNS: tuple[str, ...] = (
    "Line",
    "Code",
    "Message",
    "Field",
    "Asset",
)

FORMAT_HELP_FALLBACK = """# AssetGen Project Text Format

AssetGen project metadata is UTF-8 plain text only: canonical `inventory.txt`,
JSON, JSON Lines, and prompt text.

## Canonical inventory document

The first line is exactly `# AssetGen Inventory 1`. Each asset begins with
`## Asset <ID>`. IDs begin with an ASCII letter or digit and contain only
letters, digits, `.`, `_`, and `-`.

Required fields: `Title`, `Kind`, `Order`, `Generate`, `Size`, `Aspect`,
`Alpha`, `Format`, `Destination`, and `Prompt`. Optional fields: `Groups`,
`References`, `Source size` (preferred generation source), `Mood`, and
`Acceptance`. Unknown fields are errors unless their names begin `X-` (single
line extension values preserved with the asset).

- `Groups` and `References` are comma-separated IDs. References must name
  existing assets and form an acyclic graph. Group definitions live in
  `project.json` with display names, aliases, and descriptions.
- `Order` is a unique positive integer. `Generate` is `yes` or `no`.
- `Size`/`Source size` use `<width>x<height>`; `Aspect` uses `<width>:<height>`
  and must agree with `Size`; `Alpha` is `opaque`, `transparent`, or `either`;
  `Format` is `png` or `webp`; `Destination` is a safe relative POSIX path
  whose suffix agrees with `Format` and is unique.
- `Prompt` is required and `Acceptance` is optional; both use labelled fenced
  text blocks such as:

Prompt:
```text
The complete prompt text preserved exactly.
```

The canonical writer emits UTF-8 with LF endings, stable field order, a fence
longer than any backtick run in the content, sorted `X-` fields, and a final
newline. Parsing accepts CRLF and normalizes it on the first canonical save.

## Portable handoff and headless creation

For a complete file handoff, use a `.assetgen-template` directory containing
exactly `template.json`, `project.json`, and `inventory.txt`. Do not synthesize
native sets, attempts, approvals, history, or credentials. Validate and create
without opening the desktop:

assetgen validate PATH
assetgen create SOURCE DESTINATION [--name NAME]

`SOURCE` is a template directory or inventory file. The destination must be new
or empty. Creation assigns a fresh UUID and an empty `original` set; standalone
inventory derives groups from asset membership in first-use order.

## Validation diagnostics

`parse_inventory(text, groups=...)` returns assets and line-level diagnostics
with code, line, message, asset ID, and field. Fix reported diagnostics before
saving; invalid raw text is never written to the project.
"""


def _repo_docs_path() -> Path:
    # .../src/assetgen/ui/inventory/raw_editor.py -> repository root is 4 up.
    return Path(__file__).resolve().parents[4] / "docs" / "project-format.md"


def _installed_docs_path() -> Path:
    return (
        Path(sysconfig.get_path("data"))
        / "share"
        / "doc"
        / "assetgen"
        / "project-format.md"
    )


def load_format_help_text(path: Path | str | None = None) -> str:
    """Load the format help from ``path`` or bundled docs, with a fallback."""

    candidates: list[Path] = []
    if path is not None:
        candidates.append(Path(path).expanduser())
    else:
        candidates.extend((_repo_docs_path(), _installed_docs_path()))
    for candidate in candidates:
        try:
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8")
                if text.strip():
                    return text
        except OSError:
            continue
    return FORMAT_HELP_FALLBACK


def _format_diagnostics(diagnostics: Sequence[Diagnostic]) -> str:
    rendered: list[str] = []
    for diagnostic in diagnostics:
        parts: list[str] = []
        if diagnostic.line is not None:
            parts.append(f"line {diagnostic.line}")
        if diagnostic.asset_id is not None:
            parts.append(f"asset {diagnostic.asset_id}")
        if diagnostic.field is not None:
            parts.append(f"field {diagnostic.field}")
        prefix = " ".join(parts)
        detail = f"[{diagnostic.code}] {diagnostic.message}"
        rendered.append(f"{prefix}: {detail}" if prefix else detail)
    return "; ".join(rendered)


class RawInventoryEditor(QWidget):
    """Edit canonical inventory text with validation and hash-safe saving."""

    inventory_committed = Signal(str)
    conflict_detected = Signal(str)
    validation_changed = Signal(int)
    error_occurred = Signal(str)
    status_message = Signal(str)

    def __init__(
        self,
        store: ProjectStore | None = None,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
        *,
        confirm: Callable[[str], bool] | None = None,
        actor: str = "Operator",
        service: InventoryService | None = None,
        format_help_path: Path | str | None = None,
        export_path_provider: Callable[[], Path | str | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self.mutation_gate = self._gate
        self.actor = actor if isinstance(actor, str) and actor.strip() else "Operator"
        self.confirm = confirm
        self._store: ProjectStore | None = None
        self._service: InventoryService | None = service
        self._groups: tuple[GroupDefinition, ...] = ()
        self._base_text = ""
        self._base_hash = ""
        self._last_result: InventoryParseResult | None = None
        self._loading = False
        self._format_help_path = format_help_path
        self._format_help_text = load_format_help_text(format_help_path)
        self.export_path_provider = export_path_provider
        self.conflict_expected_hash: str | None = None
        self.conflict_observed_hash: str | None = None
        self.last_conflict_message: str | None = None
        self.highlighted_lines: tuple[int, ...] = ()

        self._build_ui()
        self._connect_signals()
        self._update_action_enabled()
        if store is not None:
            self.attach_project(store)

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        self.setObjectName("rawInventoryEditor")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.text_edit = QPlainTextEdit()
        self.text_edit.setObjectName("rawInventoryTextEdit")
        self.text_edit.setAccessibleName("Raw inventory text")
        self.text_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        layout.addWidget(self.text_edit, 3)

        controls = QHBoxLayout()
        controls.setSpacing(6)
        self.save_button = QPushButton("Save inventory")
        self.save_button.setObjectName("rawSaveButton")
        self.save_button.setProperty("primary", True)
        self.export_canonical_button = QPushButton("Export canonical text")
        self.export_canonical_button.setObjectName("rawExportCanonicalButton")
        self.copy_canonical_button = QPushButton("Copy canonical text")
        self.copy_canonical_button.setObjectName("rawCopyCanonicalButton")
        self.copy_help_button = QPushButton("Copy format help")
        self.copy_help_button.setObjectName("rawCopyHelpButton")
        controls.addWidget(self.save_button)
        controls.addWidget(self.export_canonical_button)
        controls.addWidget(self.copy_canonical_button)
        controls.addWidget(self.copy_help_button)
        controls.addStretch(1)
        layout.addLayout(controls)

        self.validation_summary_label = QLabel("0 validation errors — valid")
        self.validation_summary_label.setObjectName("rawValidationSummaryLabel")
        self.validation_summary_label.setWordWrap(True)
        layout.addWidget(self.validation_summary_label)

        self.error_label = QLabel("")
        self.error_label.setObjectName("rawErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)
        self.status_label = QLabel("")
        self.status_label.setObjectName("rawStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {tokens['success']};")
        self.status_label.setVisible(False)
        layout.addWidget(self.status_label)

        self.diagnostics_table = QTableWidget(0, len(DIAGNOSTIC_COLUMNS), self)
        self.diagnostics_table.setObjectName("rawDiagnosticsTable")
        self.diagnostics_table.setHorizontalHeaderLabels(
            list(DIAGNOSTIC_COLUMNS)
        )
        self.diagnostics_table.horizontalHeader().setStretchLastSection(True)
        self.diagnostics_table.verticalHeader().setVisible(False)
        self.diagnostics_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        layout.addWidget(self.diagnostics_table, 2)

        help_group = QGroupBox("Format specification")
        help_group.setObjectName("rawFormatHelpGroup")
        help_layout = QVBoxLayout(help_group)
        self.format_help_view = QPlainTextEdit()
        self.format_help_view.setObjectName("rawFormatHelpView")
        self.format_help_view.setReadOnly(True)
        self.format_help_view.setPlainText(self._format_help_text)
        self.format_help_view.setMaximumHeight(150)
        help_layout.addWidget(self.format_help_view)
        layout.addWidget(help_group)

        self._gate.register(self.text_edit)
        self._gate.register(self.save_button)

    def _connect_signals(self) -> None:
        self.text_edit.textChanged.connect(self._on_text_changed)
        self.save_button.clicked.connect(lambda _checked=False: self.save())
        self.export_canonical_button.clicked.connect(
            lambda _checked=False: self._export_canonical_clicked()
        )
        self.copy_canonical_button.clicked.connect(
            lambda _checked=False: self.copy_canonical_text()
        )
        self.copy_help_button.clicked.connect(
            lambda _checked=False: self.copy_format_help()
        )

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def service(self) -> InventoryService | None:
        return self._service

    @property
    def base_hash(self) -> str:
        return self._base_hash

    @property
    def has_conflict(self) -> bool:
        return self.conflict_expected_hash is not None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _mutation_block_reason(self) -> str | None:
        if self._store is None or self._service is None:
            return "No project is open."
        if not self._gate.can_mutate:
            reason = self._gate.reason.strip() if isinstance(self._gate.reason, str) else ""
            if reason:
                return f"Project is open read-only: {reason}"
            return "Project is open read-only."
        if not self._store.writable:
            return "Project is open read-only."
        return None

    def _set_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))
        self.status_label.clear()
        self.status_label.setVisible(False)
        if message:
            self.error_occurred.emit(message)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.status_label.setVisible(bool(message))

    def _clear_messages(self) -> None:
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.status_label.clear()
        self.status_label.setVisible(False)

    def _update_action_enabled(self) -> None:
        mutable = (
            self._store is not None
            and self._store.writable
            and self._service is not None
        )
        self._gate.set_writable_enabled(self.text_edit, bool(mutable))
        self._gate.set_writable_enabled(self.save_button, bool(mutable))

    def _config_groups(self) -> tuple[GroupDefinition, ...]:
        if self._store is None:
            return self._groups
        try:
            return tuple(self._store.load_config().groups)
        except AssetGenError:
            return self._groups

    def _parse_text(self, text: str) -> InventoryParseResult:
        groups = self._config_groups()
        if self._store is not None:
            return parse_inventory(text, groups=groups)
        return parse_inventory(text, groups=groups)

    def _set_text_silently(self, text: str) -> None:
        self._loading = True
        try:
            self.text_edit.setPlainText(text)
        finally:
            self._loading = False

    # ------------------------------------------------------------------
    # Project attachment and refresh
    # ------------------------------------------------------------------

    def attach_project(self, store: ProjectStore) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("RawInventoryEditor requires a ProjectStore")
        self._store = store
        self._service = InventoryService(store)
        try:
            self._groups = tuple(store.load_config().groups)
            raw_inventory = store.paths.inventory.read_bytes()
            base_hash = store.inventory_hash()
        except (AssetGenError, OSError) as exc:
            self._set_error(str(exc))
            self._base_text = ""
            self._base_hash = ""
            self._set_text_silently("")
            self.validate_text()
            return
        try:
            text = raw_inventory.decode("utf-8")
        except UnicodeDecodeError:
            # Keep damaged bytes editable so the operator can repair them.
            text = raw_inventory.decode("utf-8", errors="replace")
        self._base_text = text
        self._base_hash = base_hash
        self.conflict_expected_hash = None
        self.conflict_observed_hash = None
        self.last_conflict_message = None
        self._set_text_silently(text)
        self._clear_messages()
        self.validate_text()
        self._update_action_enabled()

    set_project = attach_project

    def sync_base_hashes(
        self, *, inventory_hash: str | None = None, config_hash: str | None = None
    ) -> None:
        del config_hash
        if inventory_hash is not None and not self.has_pending_edits():
            self._base_hash = inventory_hash

    def refresh(self, *, preserve_pending: bool = True) -> bool:
        if self._store is None:
            return True
        try:
            disk_hash = self._store.inventory_hash()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return True
        if disk_hash != self._base_hash:
            if preserve_pending and self.has_pending_edits():
                self.conflict_expected_hash = self._base_hash
                self.conflict_observed_hash = disk_hash
                self.last_conflict_message = (
                    "Inventory changed on disk while you have pending edits."
                )
                self._set_error(self.last_conflict_message)
                self.conflict_detected.emit("raw")
                return False
            text = self._store.paths.inventory.read_text(encoding="utf-8")
            self._base_text = text
            self._base_hash = disk_hash
            self.conflict_expected_hash = None
            self.conflict_observed_hash = None
            self.last_conflict_message = None
            self._set_text_silently(text)
            self._clear_messages()
            self.validate_text()
            return True
        # Same committed hash: keep pending raw text, but revalidate against any
        # changed group definitions.
        self._groups = self._config_groups()
        if not self.has_pending_edits():
            text = self._store.paths.inventory.read_text(encoding="utf-8")
            if text != self.text_edit.toPlainText():
                self._base_text = text
                self._set_text_silently(text)
        self.validate_text()
        return True

    # ------------------------------------------------------------------
    # Validation and diagnostics UI
    # ------------------------------------------------------------------

    def has_pending_edits(self) -> bool:
        return self.text_edit.toPlainText() != self._base_text

    def pending_version_text(self) -> str:
        return self.text_edit.toPlainText()

    pending_text = pending_version_text

    def _on_text_changed(self) -> None:
        if self._loading:
            return
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.validate_text()

    def validate_text(self) -> InventoryParseResult:
        try:
            result = self._parse_text(self.text_edit.toPlainText())
        except AssetGenError as exc:
            diagnostic = Diagnostic(code="parse_error", message=str(exc))
            result = InventoryParseResult(assets=(), diagnostics=(diagnostic,))
        self._last_result = result
        self._update_diagnostics_ui(result)
        self.validation_changed.emit(len(result.diagnostics))
        return result

    def diagnostics(self) -> tuple[Diagnostic, ...]:
        if self._last_result is None:
            return ()
        return self._last_result.diagnostics

    def _update_diagnostics_ui(self, result: InventoryParseResult) -> None:
        tokens = ThemeManager.current_tokens()
        diagnostics = result.diagnostics
        table = self.diagnostics_table
        table.setRowCount(0)
        highlighted: set[int] = set()
        for diagnostic in diagnostics:
            row = table.rowCount()
            table.insertRow(row)
            values = (
                "" if diagnostic.line is None else str(diagnostic.line),
                diagnostic.code,
                diagnostic.message,
                diagnostic.field or "",
                diagnostic.asset_id or "",
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                table.setItem(row, column, item)
            if diagnostic.line is not None and diagnostic.line >= 1:
                highlighted.add(diagnostic.line)
        table.resizeColumnsToContents()
        self._apply_highlights(sorted(highlighted))
        count = len(diagnostics)
        if count == 0:
            self.validation_summary_label.setText("0 validation errors — valid")
            self.validation_summary_label.setStyleSheet(f"color: {tokens['success']};")
        else:
            self.validation_summary_label.setText(
                f"{count} validation error{'s' if count != 1 else ''} — fix before saving"
            )
            self.validation_summary_label.setStyleSheet(f"color: {tokens['danger']};")

    def _apply_highlights(self, lines: Sequence[int]) -> None:
        tokens = ThemeManager.current_tokens()
        color = QColor(tokens["danger"])
        color.setAlpha(70)
        selections: list[QTextEdit.ExtraSelection] = []
        doc = self.text_edit.document()
        for line in lines:
            block = doc.findBlockByLineNumber(line - 1)
            if not block.isValid():
                continue
            selection = QTextEdit.ExtraSelection()
            cursor = QTextCursor(block)
            cursor.movePosition(
                QTextCursor.MoveOperation.EndOfBlock,
                QTextCursor.MoveMode.KeepAnchor,
            )
            selection.cursor = cursor
            selection.format.setBackground(color)
            selection.format.setProperty(
                QTextFormat.Property.FullWidthSelection, True
            )
            selections.append(selection)
        self.text_edit.setExtraSelections(selections)
        self.highlighted_lines = tuple(lines)

    # ------------------------------------------------------------------
    # Canonical export and help
    # ------------------------------------------------------------------

    def canonical_text(self) -> str:
        result = self._parse_text(self.text_edit.toPlainText())
        if result.diagnostics:
            raise ValidationFailed(
                "inventory has validation errors: "
                + _format_diagnostics(result.diagnostics)
            )
        return write_inventory(result.assets)

    def format_help_text(self) -> str:
        return self._format_help_text

    def _load_format_help(self, path: Path | str | None = None) -> str:
        return load_format_help_text(path)

    def format_help_source_path(self) -> Path | None:
        if self._format_help_path is not None:
            candidate = Path(self._format_help_path).expanduser()
            if candidate.is_file():
                return candidate
            return None
        for candidate in (_repo_docs_path(), _installed_docs_path()):
            if candidate.is_file():
                return candidate
        return None

    def copy_format_help(self) -> bool:
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._format_help_text)
        self._set_status("Copied the format specification to the clipboard.")
        return True

    def copy_canonical_text(self) -> bool:
        try:
            text = self.canonical_text()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return False
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)
        self._clear_messages()
        self._set_status("Copied canonical inventory text to the clipboard.")
        return True

    def _choose_export_path(self) -> Path | None:
        if self.export_path_provider is not None:
            chosen = self.export_path_provider()
            return Path(chosen) if chosen is not None else None
        chosen, _filter = QFileDialog.getSaveFileName(
            self,
            "Export canonical inventory",
            "inventory.txt",
            "Text files (*.txt);;All files (*)",
        )
        return Path(chosen) if chosen else None

    def export_canonical_text(self, path: Path | str | None = None) -> Path | None:
        try:
            canonical = self.canonical_text()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return None
        target = Path(path) if path is not None else self._choose_export_path()
        if target is None:
            self._set_status("Canonical text export cancelled.")
            return None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(canonical, encoding="utf-8")
        except OSError as exc:
            self._set_error(f"cannot export canonical inventory: {exc}")
            return None
        self._clear_messages()
        self._set_status(f"Exported canonical inventory to {target}.")
        return target

    def _export_canonical_clicked(self) -> None:
        self.export_canonical_text()

    # ------------------------------------------------------------------
    # Saving and conflicts
    # ------------------------------------------------------------------

    def _mark_conflict(self, expected_hash: str) -> None:
        try:
            observed = (
                self._store.inventory_hash() if self._store is not None else None
            )
        except AssetGenError:
            observed = None
        self.conflict_expected_hash = expected_hash
        self.conflict_observed_hash = observed
        self.last_conflict_message = (
            "Inventory changed on disk while you have pending edits."
        )
        self._set_error(self.last_conflict_message)
        self.conflict_detected.emit("raw")

    def _commit_parsed(
        self,
        result: InventoryParseResult,
        *,
        expected_hash: str,
    ) -> bool:
        assert self._store is not None and self._service is not None
        canonical = write_inventory(result.assets)
        try:
            current_text = self._store.paths.inventory.read_text(encoding="utf-8")
        except OSError as exc:
            self._set_error(f"cannot read inventory {self._store.paths.inventory}: {exc}")
            return False
        if (
            canonical == current_text
            and expected_hash == self._store.inventory_hash()
        ):
            self._base_text = canonical
            self._base_hash = expected_hash
            self.conflict_expected_hash = None
            self.conflict_observed_hash = None
            self.last_conflict_message = None
            if self.text_edit.toPlainText() != canonical:
                self._set_text_silently(canonical)
                self.validate_text()
            self._set_status("No changes to save.")
            return True
        try:
            new_hash = self._service.replace_inventory(
                canonical,
                expected_hash=expected_hash,
                actor=self.actor,
            )
        except AssetGenError as exc:
            if (
                isinstance(exc, ConflictError)
                and self._store is not None
                and self._store.inventory_hash() != expected_hash
            ):
                self._mark_conflict(expected_hash)
                return False
            self._set_error(str(exc))
            return False
        self._base_text = canonical
        self._base_hash = new_hash
        self.conflict_expected_hash = None
        self.conflict_observed_hash = None
        self.last_conflict_message = None
        self._set_text_silently(canonical)
        self.validate_text()
        self._clear_messages()
        self._set_status("Saved canonical inventory.")
        self.inventory_committed.emit(new_hash)
        return True

    def save(self, *, expected_hash: str | None = None) -> bool:
        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.status_label.clear()
        self.status_label.setVisible(False)
        result = self.validate_text()
        if result.diagnostics:
            self._set_error(
                "Inventory has validation errors; fix them before saving: "
                + _format_diagnostics(result.diagnostics)
            )
            return False
        expected = expected_hash if expected_hash is not None else self._base_hash
        return self._commit_parsed(result, expected_hash=expected)

    save_inventory = save

    def apply_pending(self, *, expected_hash: str | None = None) -> bool:
        """Explicitly apply pending raw text on top of the current disk version."""

        reason = self._mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        result = self.validate_text()
        if result.diagnostics:
            self._set_error(
                "Inventory has validation errors; fix them before saving: "
                + _format_diagnostics(result.diagnostics)
            )
            return False
        expected = (
            expected_hash
            if expected_hash is not None
            else (self._store.inventory_hash() if self._store is not None else "")
        )
        return self._commit_parsed(result, expected_hash=expected)
