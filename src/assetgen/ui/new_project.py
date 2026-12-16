"""New-project chooser dialog: blank, template, or LLM-authored inventory."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from assetgen.formats.inventory import parse_inventory
from assetgen.project.settings import AppSettings
from assetgen.ui.inventory.templates import TemplatePicker

PathChooser = Callable[[], Path | str | None]


class NewProjectDialog(QDialog):
    """Choose a blank project, a template, or validated LLM inventory text."""

    project_created = Signal(object)

    def __init__(
        self,
        settings: AppSettings,
        *,
        submit_callback: Callable[[str, str, Path, str], str | None] | None = None,
        path_chooser: PathChooser | None = None,
        inventory_file_chooser: PathChooser | None = None,
        templates_dir: Path | str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("newProjectDialog")
        self.setWindowTitle("New AssetGen project")
        self.setModal(True)
        self.setMinimumWidth(720)
        self.settings = settings
        self.submit_callback = submit_callback
        self._path_chooser = path_chooser
        self._inventory_file_chooser = inventory_file_chooser
        self._last_result: Any = None
        self._validated_text: str | None = None
        self._preview_valid = False
        self.last_error: str | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        heading = QLabel("Create a new project")
        heading_font = heading.font()
        heading_font.setBold(True)
        heading.setFont(heading_font)
        layout.addWidget(heading)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Create from:"))
        self.mode_combo = QComboBox()
        self.mode_combo.setObjectName("newProjectModeCombo")
        self.mode_combo.addItem("Blank project", "blank")
        self.mode_combo.addItem("Template", "template")
        self.mode_combo.addItem("LLM-authored inventory text", "llm")
        mode_row.addWidget(self.mode_combo, 1)
        layout.addLayout(mode_row)

        self.mode_stack = QStackedWidget()
        self.mode_stack.setObjectName("newProjectModeStack")
        self.mode_stack.addWidget(self._build_blank_page())
        self.mode_stack.addWidget(self._build_template_page(settings, templates_dir))
        self.mode_stack.addWidget(self._build_llm_page())
        layout.addWidget(self.mode_stack, 1)

        self.error_label = QLabel("")
        self.error_label.setObjectName("newProjectErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("newProjectCancelButton")
        self.cancel_button.clicked.connect(self.reject)
        self.create_button = QPushButton("Create project")
        self.create_button.setObjectName("newProjectCreateButton")
        self.create_button.setProperty("primary", True)
        self.create_button.clicked.connect(self.submit)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.create_button)
        layout.addLayout(buttons)

        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        self.blank_name_edit.textChanged.connect(self._update_controls)
        self.blank_path_edit.textChanged.connect(self._update_controls)
        self.llm_name_edit.textChanged.connect(self._update_controls)
        self.llm_path_edit.textChanged.connect(self._update_controls)
        self.inventory_text_edit.textChanged.connect(self._on_text_changed)
        self._on_mode_changed(0)
        self._update_controls()

    # ---- pages ---------------------------------------------------------

    def _build_path_row(
        self,
        label: str,
        *,
        name_edit: QLineEdit,
        path_edit: QLineEdit,
        browse_button: QPushButton,
    ) -> QGridLayout:
        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.addWidget(QLabel("Project name:"), 0, 0)
        grid.addWidget(name_edit, 0, 1, 1, 2)
        grid.addWidget(QLabel("Project folder:"), 1, 0)
        grid.addWidget(path_edit, 1, 1)
        grid.addWidget(browse_button, 1, 2)
        return grid

    def _build_blank_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("newProjectBlankPage")
        layout = QVBoxLayout(page)
        self.blank_name_edit = QLineEdit()
        self.blank_name_edit.setObjectName("newProjectBlankNameEdit")
        self.blank_name_edit.setPlaceholderText("Project name")
        self.blank_path_edit = QLineEdit()
        self.blank_path_edit.setObjectName("newProjectBlankPathEdit")
        self.blank_path_edit.setPlaceholderText("/path/Project.assetgen")
        self.blank_browse_button = QPushButton("Choose folder…")
        self.blank_browse_button.setObjectName("newProjectBlankBrowseButton")
        self.blank_browse_button.clicked.connect(
            lambda _checked=False: self.choose_blank_path()
        )
        layout.addLayout(
            self._build_path_row(
                "Blank project",
                name_edit=self.blank_name_edit,
                path_edit=self.blank_path_edit,
                browse_button=self.blank_browse_button,
            )
        )
        note = QLabel(
            "Creates an empty project with the original set and no inventory "
            "assets yet. Add assets later in the Inventory workspace."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch(1)
        return page

    def _build_template_page(
        self, settings: AppSettings, templates_dir: Path | str | None
    ) -> QWidget:
        page = QWidget()
        page.setObjectName("newProjectTemplatePage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.template_picker = TemplatePicker(
            store=None,
            settings=settings,
            templates_dir=templates_dir,
        )
        self.template_picker.project_instantiated.connect(
            self._on_template_instantiated
        )
        layout.addWidget(self.template_picker, 1)
        return page

    def _build_llm_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("newProjectLlmPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.llm_name_edit = QLineEdit()
        self.llm_name_edit.setObjectName("newProjectLlmNameEdit")
        self.llm_name_edit.setPlaceholderText("Project name")
        self.llm_path_edit = QLineEdit()
        self.llm_path_edit.setObjectName("newProjectLlmPathEdit")
        self.llm_path_edit.setPlaceholderText("/path/Project.assetgen")
        self.llm_browse_button = QPushButton("Choose folder…")
        self.llm_browse_button.setObjectName("newProjectLlmBrowseButton")
        self.llm_browse_button.clicked.connect(
            lambda _checked=False: self.choose_llm_path()
        )
        layout.addLayout(
            self._build_path_row(
                "LLM-text project",
                name_edit=self.llm_name_edit,
                path_edit=self.llm_path_edit,
                browse_button=self.llm_browse_button,
            )
        )
        text_label = QLabel("Inventory text (canonical AssetGen inventory format):")
        layout.addWidget(text_label)
        self.inventory_text_edit = QPlainTextEdit()
        self.inventory_text_edit.setObjectName("newProjectInventoryTextEdit")
        self.inventory_text_edit.setAccessibleName("LLM inventory text")
        self.inventory_text_edit.setPlaceholderText(
            "Paste or load a complete `# AssetGen Inventory 1` document. "
            "Validate and preview it before creating the project."
        )
        self.inventory_text_edit.setMinimumHeight(140)
        layout.addWidget(self.inventory_text_edit, 1)

        file_row = QHBoxLayout()
        self.load_inventory_file_button = QPushButton("Load from file…")
        self.load_inventory_file_button.setObjectName("newProjectLoadFileButton")
        self.load_inventory_file_button.clicked.connect(
            lambda _checked=False: self.load_inventory_file()
        )
        self.validate_inventory_button = QPushButton("Validate and preview")
        self.validate_inventory_button.setObjectName("newProjectValidateButton")
        self.validate_inventory_button.clicked.connect(
            lambda _checked=False: self.validate_llm_text()
        )
        file_row.addWidget(self.load_inventory_file_button)
        file_row.addWidget(self.validate_inventory_button)
        file_row.addStretch(1)
        layout.addLayout(file_row)
        self.validation_summary_label = QLabel("No preview yet.")
        self.validation_summary_label.setObjectName("newProjectValidationSummaryLabel")
        self.validation_summary_label.setWordWrap(True)
        layout.addWidget(self.validation_summary_label)
        self.preview_text = QPlainTextEdit()
        self.preview_text.setObjectName("newProjectPreviewText")
        self.preview_text.setReadOnly(True)
        self.preview_text.setMinimumHeight(100)
        layout.addWidget(self.preview_text, 1)
        return page

    # ---- chooser helpers ----------------------------------------------

    def _choose_path(self) -> Path | None:
        if self._path_chooser is not None:
            selected = self._path_chooser()
        else:
            selected, _filter = QFileDialog.getSaveFileName(
                self,
                "New AssetGen project",
                "",
                "AssetGen project (*.assetgen)",
            )
        if selected is None or str(selected) == "":
            return None
        path = Path(selected)
        if path.suffix != ".assetgen":
            path = path.with_name(path.name + ".assetgen")
        return path

    def choose_blank_path(self) -> Path | None:
        path = self._choose_path()
        if path is not None:
            self.blank_path_edit.setText(str(path))
            if not self.blank_name_edit.text().strip():
                self.blank_name_edit.setText(path.stem or "Untitled")
        return path

    def choose_llm_path(self) -> Path | None:
        path = self._choose_path()
        if path is not None:
            self.llm_path_edit.setText(str(path))
            if not self.llm_name_edit.text().strip():
                self.llm_name_edit.setText(path.stem or "Untitled")
        return path

    def load_inventory_file(self, path: Path | str | None = None) -> Path | None:
        if path is None:
            if self._inventory_file_chooser is not None:
                selected = self._inventory_file_chooser()
            else:
                chosen, _filter = QFileDialog.getOpenFileName(
                    self,
                    "Load inventory text",
                    "",
                    "Text files (*.txt);;Markdown files (*.md);;All files (*)",
                )
                selected = chosen
        else:
            selected = path
        if selected is None or str(selected) == "":
            return None
        source = Path(selected)
        try:
            text = source.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            self._show_error(f"cannot load inventory text {source}: {exc}")
            return None
        self.inventory_text_edit.setPlainText(text)
        self.validate_llm_text()
        return source

    # ---- LLM validation ----------------------------------------------

    def _show_error(self, message: str) -> None:
        self.last_error = message
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))

    def _clear_error(self) -> None:
        self.last_error = None
        self.error_label.clear()
        self.error_label.setVisible(False)

    def _on_text_changed(self) -> None:
        self._preview_valid = False
        self._validated_text = None
        self.validation_summary_label.setText("Preview is stale; validate again.")
        self._update_controls()

    def validate_llm_text(self):
        """Parse and preview the pasted/loaded inventory text."""

        self._clear_error()
        text = self.inventory_text_edit.toPlainText()
        result = parse_inventory(text)
        self._last_result = result
        diagnostics = result.diagnostics
        lines: list[str] = []
        if diagnostics:
            self._preview_valid = False
            self._validated_text = None
            lines.append(f"Validation errors ({len(diagnostics)}):")
            for diagnostic in diagnostics:
                location = (
                    f"line {diagnostic.line}"
                    if diagnostic.line is not None
                    else "document"
                )
                detail = [location]
                if diagnostic.asset_id:
                    detail.append(f"asset {diagnostic.asset_id}")
                if diagnostic.field:
                    detail.append(f"field {diagnostic.field}")
                lines.append(
                    f"  {' '.join(detail)}: [{diagnostic.code}] {diagnostic.message}"
                )
            self.validation_summary_label.setText(
                f"{len(diagnostics)} validation error"
                f"{'s' if len(diagnostics) != 1 else ''} — fix before creating"
            )
        else:
            self._preview_valid = True
            self._validated_text = text
            lines.append("Valid inventory preview")
            lines.append(f"Assets: {len(result.assets)}")
            for asset in result.assets:
                lines.append(
                    f"  {asset.id} — {asset.title} "
                    f"({asset.kind}, {asset.output.destination})"
                )
            self.validation_summary_label.setText(
                f"Valid — {len(result.assets)} asset"
                f"{'s' if len(result.assets) != 1 else ''} ready to create"
            )
        self.preview_text.setPlainText("\n".join(lines))
        self._update_controls()
        return result

    # ---- submission ---------------------------------------------------

    def _current_mode(self) -> str:
        data = self.mode_combo.currentData()
        return data if isinstance(data, str) else "blank"

    def _on_mode_changed(self, index: int) -> None:
        if index < 0:
            return
        self.mode_stack.setCurrentIndex(index)
        self.create_button.setVisible(self._current_mode() != "template")
        self._update_controls()

    def _update_controls(self) -> None:
        mode = self._current_mode()
        if mode == "blank":
            valid = bool(
                self.blank_name_edit.text().strip()
                and self.blank_path_edit.text().strip()
            )
        elif mode == "llm":
            valid = bool(
                self._preview_valid
                and self._validated_text == self.inventory_text_edit.toPlainText()
                and self.llm_name_edit.text().strip()
                and self.llm_path_edit.text().strip()
            )
        else:
            valid = False
        self.create_button.setEnabled(valid)

    def submit(self) -> bool:
        mode = self._current_mode()
        if mode == "blank":
            name = self.blank_name_edit.text().strip()
            raw_path = self.blank_path_edit.text().strip()
            text = ""
        elif mode == "llm":
            name = self.llm_name_edit.text().strip()
            raw_path = self.llm_path_edit.text().strip()
            result = self.validate_llm_text()
            if result.diagnostics:
                self._show_error(
                    "Inventory text has validation errors; fix them before creating the project."
                )
                return False
            text = self.inventory_text_edit.toPlainText()
        else:
            return False
        if not name or not raw_path:
            self._show_error("Choose a project name and folder.")
            return False
        path = Path(raw_path).expanduser()
        if path.suffix != ".assetgen":
            path = path.with_name(path.name + ".assetgen")
        if self.submit_callback is None:
            self._show_error("No project creation handler is connected.")
            return False
        try:
            error = self.submit_callback(mode, name, path, text)
        except Exception as exc:  # noqa: BLE001 - readable UI error
            error = str(exc) or type(exc).__name__
        if error:
            self._show_error(error)
            return False
        self.accept()
        return True

    def _on_template_instantiated(self, _path: str) -> None:
        self._clear_error()
        self.accept()
