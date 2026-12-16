"""Model picker driven by the cached session model catalog."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import CapabilityError
from assetgen.domain.models import AssetDefinition
from assetgen.generation.models import ModelCatalog, ModelInfo
from assetgen.generation.preflight import PreflightResult, PreflightService
from assetgen.generation.references import ReferenceResolution
from assetgen.ui.theme import ThemeManager

__all__ = [
    "ModelPicker",
    "capability_summary",
    "format_modalities",
]


def capability_summary(model: ModelInfo) -> str:
    """Summarize only the capabilities declared in the catalog entry."""

    if not isinstance(model, ModelInfo):
        raise TypeError("model must be a ModelInfo")
    capabilities = model.capabilities
    if not capabilities.declared:
        return "No capability metadata declared"
    parts: list[str] = []
    for name, value in capabilities.supported_parameters.items():
        if isinstance(value, Mapping):
            if "values" in value and isinstance(value["values"], (list, tuple)):
                rendered = ", ".join(str(item) for item in value["values"])
                parts.append(f"{name}: {rendered}")
            elif "max" in value:
                parts.append(f"{name}: max {value['max']}")
            else:
                parts.append(f"{name}: declared")
        else:
            parts.append(f"{name}: declared")
    return "Declared capabilities — " + "; ".join(parts)


def format_modalities(modalities: tuple[str, ...], *, label: str) -> str:
    if modalities:
        return f"{label}: {', '.join(modalities)}"
    return f"{label}: not declared"


def _references_value(references: Any) -> Any:
    if references is None:
        return ()
    if isinstance(references, ReferenceResolution):
        return references
    return references


class ModelPicker(QDialog):
    """Searchable model list with visible declared capabilities.

    Hard-blocking choices explain incompatibility and leave the previous
    selection untouched.  Warning-only choices require explicit
    acknowledgement.  No default model is selected unless the caller passes
    an explicit previous selection.
    """

    model_chosen = Signal(str)
    selection_rejected = Signal(str, tuple)

    def __init__(
        self,
        catalog: ModelCatalog,
        *,
        asset: AssetDefinition | None = None,
        prompt: str = "",
        references: Any = None,
        initial_model_id: str | None = None,
        preflight_service: PreflightService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        if not isinstance(catalog, ModelCatalog):
            raise TypeError("ModelPicker requires a ModelCatalog")
        self.catalog = catalog
        # Read the session-scoped catalog exactly once for this picker.
        self._models: tuple[ModelInfo, ...] = tuple(catalog.models())
        self._by_id = {model.id: model for model in self._models}
        self.asset = asset
        self.prompt = prompt
        self.references = _references_value(references)
        self._preflight = (
            preflight_service if preflight_service is not None else PreflightService()
        )
        self._search_text = ""
        self._visible_models: tuple[ModelInfo, ...] = self._models
        self._selected_model_id: str | None = None
        self._selected_model: ModelInfo | None = None
        self._pending_model_id: str | None = None
        self._pending_model: ModelInfo | None = None
        self._pending_warnings: tuple[Any, ...] = ()
        self._pending_preflight: PreflightResult | None = None
        self._acknowledged_warning_codes: tuple[str, ...] = ()
        self._rejected_model_id: str | None = None
        self._last_block_messages: tuple[str, ...] = ()
        self._preview_model_id: str | None = None
        self._syncing_list = False

        self.setWindowTitle("Choose a model")
        self.setModal(True)
        self.setMinimumWidth(560)
        self._build_ui()
        self._refresh_list()
        if initial_model_id is not None and initial_model_id in self._by_id:
            model = self._by_id[initial_model_id]
            self._selected_model_id = model.id
            self._selected_model = model
            self._preview_model_id = model.id
            self._show_details(model)
            self._select_list_row_for(model.id)

    # ---- UI -------------------------------------------------------------

    def _build_ui(self) -> None:
        self.setObjectName("modelPicker")
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("modelSearchEdit")
        self.search_edit.setPlaceholderText("Search by model ID or name")
        self.search_edit.setClearButtonEnabled(True)
        layout.addWidget(self.search_edit)

        self.list_widget = QListWidget()
        self.list_widget.setObjectName("modelList")
        self.list_widget.setMinimumHeight(150)
        layout.addWidget(self.list_widget, 1)

        details = QVBoxLayout()
        details.setSpacing(2)
        self.name_label = QLabel("No model selected")
        self.name_label.setObjectName("modelNameLabel")
        self.id_label = QLabel("")
        self.id_label.setObjectName("modelIdLabel")
        self.input_modalities_label = QLabel("Input modalities: not declared")
        self.input_modalities_label.setObjectName("modelInputModalitiesLabel")
        self.output_modalities_label = QLabel("Output modalities: not declared")
        self.output_modalities_label.setObjectName("modelOutputModalitiesLabel")
        self.capability_label = QLabel("No capability metadata declared")
        self.capability_label.setObjectName("modelCapabilityLabel")
        self.capability_label.setWordWrap(True)
        for widget in (
            self.name_label,
            self.id_label,
            self.input_modalities_label,
            self.output_modalities_label,
            self.capability_label,
        ):
            details.addWidget(widget)
        layout.addLayout(details)

        self.incompatibility_label = QLabel("")
        self.incompatibility_label.setObjectName("modelIncompatibilityLabel")
        self.incompatibility_label.setWordWrap(True)
        self.incompatibility_label.setVisible(False)
        layout.addWidget(self.incompatibility_label)

        self.warnings_label = QLabel("")
        self.warnings_label.setObjectName("modelWarningsLabel")
        self.warnings_label.setWordWrap(True)
        self.warnings_label.setVisible(False)
        layout.addWidget(self.warnings_label)
        self.warning_checkbox = QCheckBox(
            "I acknowledge these capability warnings"
        )
        self.warning_checkbox.setObjectName("modelWarningCheckbox")
        self.warning_checkbox.setVisible(False)
        self.warning_checkbox.setChecked(False)
        layout.addWidget(self.warning_checkbox)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("modelCancelButton")
        self.choose_button = QPushButton("Choose model")
        self.choose_button.setObjectName("modelChooseButton")
        self.choose_button.setProperty("primary", True)
        self.choose_button.setEnabled(False)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.choose_button)
        layout.addLayout(buttons)

        self.search_edit.textChanged.connect(self._on_search_changed)
        self.list_widget.currentRowChanged.connect(self._on_current_row_changed)
        self.warning_checkbox.toggled.connect(self._on_warning_toggled)
        self.choose_button.clicked.connect(self._on_choose_clicked)
        self.cancel_button.clicked.connect(self.reject)

        self._apply_status_colors()

    def _apply_status_colors(self) -> None:
        tokens = ThemeManager.tokens()
        self.incompatibility_label.setStyleSheet(
            f"color: {tokens['danger']};"
        )
        self.warnings_label.setStyleSheet(f"color: {tokens['warning']};")

    # ---- properties -----------------------------------------------------

    @property
    def selected_model_id(self) -> str | None:
        return self._selected_model_id

    @property
    def selected_model(self) -> ModelInfo | None:
        return self._selected_model

    @property
    def pending_model_id(self) -> str | None:
        return self._pending_model_id

    @property
    def rejected_model_id(self) -> str | None:
        return self._rejected_model_id

    @property
    def last_block_messages(self) -> tuple[str, ...]:
        return self._last_block_messages

    @property
    def acknowledged_warning_codes(self) -> tuple[str, ...]:
        return self._acknowledged_warning_codes

    @property
    def filtered_models(self) -> tuple[ModelInfo, ...]:
        return self._visible_models

    @property
    def available_models(self) -> tuple[ModelInfo, ...]:
        return self._models

    def visible_model_ids(self) -> tuple[str, ...]:
        return tuple(model.id for model in self._visible_models)

    # ---- search and details --------------------------------------------

    def set_search(self, text: str) -> None:
        normalized = str(text)
        if self.search_edit.text() != normalized:
            self.search_edit.blockSignals(True)
            try:
                self.search_edit.setText(normalized)
            finally:
                self.search_edit.blockSignals(False)
        self._apply_search(normalized)

    def _on_search_changed(self, text: str) -> None:
        self._apply_search(text)

    def _apply_search(self, text: str) -> None:
        self._search_text = text
        needle = text.strip().casefold()
        if needle:
            self._visible_models = tuple(
                model
                for model in self._models
                if needle in model.id.casefold() or needle in model.name.casefold()
            )
        else:
            self._visible_models = self._models
        self._refresh_list()

    def _refresh_list(self) -> None:
        self._syncing_list = True
        try:
            self.list_widget.clear()
            for model in self._visible_models:
                title = model.name or model.id
                item = QListWidgetItem(f"{title} — {model.id}")
                item.setData(Qt.ItemDataRole.UserRole, model.id)
                item.setToolTip(
                    f"{model.id}\n{format_modalities(model.input_modalities, label='Input modalities')}\n"
                    f"{format_modalities(model.output_modalities, label='Output modalities')}\n"
                    f"{capability_summary(model)}"
                )
                self.list_widget.addItem(item)
            if (
                self._preview_model_id is not None
                and self._preview_model_id in self._visible_ids()
            ):
                self._select_row_no_signal(self._preview_model_id)
            else:
                self.list_widget.setCurrentRow(-1)
        finally:
            self._syncing_list = False
        self._update_choose_button()

    def _visible_ids(self) -> set[str]:
        return {model.id for model in self._visible_models}

    def _select_row_no_signal(self, model_id: str) -> bool:
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == model_id:
                self.list_widget.setCurrentRow(row)
                return True
        return False

    def _select_list_row_for(self, model_id: str | None) -> None:
        self._syncing_list = True
        try:
            if model_id is None or not self._select_row_no_signal(model_id):
                self.list_widget.setCurrentRow(-1)
        finally:
            self._syncing_list = False
        self._update_choose_button()

    def preview_model(self, model_id: str) -> ModelInfo | None:
        model = self._by_id.get(model_id)
        if model is None:
            self.incompatibility_label.setText(
                f"Model {model_id!r} is not in the live OpenRouter image catalog."
            )
            self.incompatibility_label.setVisible(True)
            return None
        self._preview_model_id = model.id
        self._select_list_row_for(model.id)
        self._show_details(model)
        if model.id != self._selected_model_id:
            self._clear_pending()
        self.incompatibility_label.setVisible(False)
        self._update_choose_button()
        return model

    def _show_details(self, model: ModelInfo) -> None:
        self.name_label.setText(model.name or model.id)
        self.id_label.setText(model.id)
        self.input_modalities_label.setText(
            format_modalities(model.input_modalities, label="Input modalities")
        )
        self.output_modalities_label.setText(
            format_modalities(model.output_modalities, label="Output modalities")
        )
        self.capability_label.setText(capability_summary(model))

    def _clear_pending(self) -> None:
        self._pending_model_id = None
        self._pending_model = None
        self._pending_warnings = ()
        self._pending_preflight = None
        self.warning_checkbox.setChecked(False)
        self.warning_checkbox.setVisible(False)
        self.warnings_label.setText("")
        self.warnings_label.setVisible(False)

    def _on_current_row_changed(self, row: int) -> None:
        if self._syncing_list:
            return
        item = self.list_widget.item(row) if row >= 0 else None
        if item is None:
            self._update_choose_button()
            return
        model_id = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(model_id, str):
            self._preview_model_id = model_id
            model = self._by_id.get(model_id)
            if model is not None:
                self._show_details(model)
                if model_id != self._selected_model_id:
                    self._clear_pending()
                self.incompatibility_label.setVisible(False)
        self._update_choose_button()

    def _on_warning_toggled(self, _checked: bool) -> None:
        self._update_choose_button()

    def _update_choose_button(self) -> None:
        if self._pending_model_id is not None:
            self.choose_button.setEnabled(bool(self.warning_checkbox.isChecked()))
            return
        current_item = self.list_widget.currentItem()
        current_id = (
            current_item.data(Qt.ItemDataRole.UserRole)
            if current_item is not None
            else None
        )
        self.choose_button.setEnabled(isinstance(current_id, str) and current_id != "")

    # ---- selection ------------------------------------------------------

    def _show_incompatibility(self, messages: tuple[str, ...]) -> None:
        self._last_block_messages = messages
        self.incompatibility_label.setText(
            "Incompatible model — " + "; ".join(messages)
        )
        self.incompatibility_label.setVisible(True)
        self._clear_pending()

    def choose_model(
        self, model_id: str, *, acknowledge_warnings: bool = False
    ) -> bool:
        model = self._by_id.get(model_id)
        if model is None:
            self._rejected_model_id = model_id
            self._last_block_messages = ()
            self.incompatibility_label.setText(
                f"Model {model_id!r} is not in the live OpenRouter image catalog."
            )
            self.incompatibility_label.setVisible(True)
            self._restore_previous_selection()
            return False

        self._preview_model_id = model.id
        self._show_details(model)

        warnings: tuple[Any, ...] = ()
        if self.asset is not None:
            try:
                preflight = self._preflight.build(
                    model, self.asset, self.prompt, self.references
                )
            except CapabilityError as exc:
                self._rejected_model_id = model_id
                self._show_incompatibility((str(exc),))
                self._restore_previous_selection()
                self.selection_rejected.emit(model_id, self._last_block_messages)
                return False
            if preflight.is_blocked:
                messages = tuple(
                    f"{block.code}: {block.message}" for block in preflight.blocks
                )
                self._rejected_model_id = model_id
                self._show_incompatibility(messages)
                self._restore_previous_selection()
                self.selection_rejected.emit(model_id, messages)
                return False
            warnings = tuple(preflight.warnings)

        if warnings:
            warning_codes = tuple(
                dict.fromkeys(str(warning.code) for warning in warnings)
            )
            if not acknowledge_warnings:
                self._pending_model_id = model.id
                self._pending_model = model
                self._pending_warnings = warnings
                self.warnings_label.setText(
                    "\n".join(
                        f"{warning.code}: {warning.message}"
                        for warning in warnings
                    )
                )
                self.warnings_label.setVisible(True)
                self.warning_checkbox.setChecked(False)
                self.warning_checkbox.setVisible(True)
                self.incompatibility_label.setVisible(False)
                self._update_choose_button()
                return False
            self._acknowledged_warning_codes = warning_codes
        else:
            self._acknowledged_warning_codes = ()

        self._clear_pending()
        self._acknowledged_warning_codes = (
            tuple(dict.fromkeys(str(warning.code) for warning in warnings))
            if warnings
            else ()
        )
        self._selected_model_id = model.id
        self._selected_model = model
        self._rejected_model_id = None
        self._last_block_messages = ()
        self.incompatibility_label.setVisible(False)
        self._select_list_row_for(model.id)
        self.model_chosen.emit(model.id)
        self.accept()
        return True

    def confirm_pending_choice(self) -> bool:
        model_id = self._pending_model_id
        if model_id is None:
            return False
        if self._pending_warnings and not self.warning_checkbox.isChecked():
            self._update_choose_button()
            return False
        pending = self._pending_model
        if pending is None:
            return False
        codes = tuple(
            dict.fromkeys(str(warning.code) for warning in self._pending_warnings)
        )
        self._selected_model_id = pending.id
        self._selected_model = pending
        self._acknowledged_warning_codes = codes
        self._rejected_model_id = None
        self._last_block_messages = ()
        self._clear_pending()
        self._select_list_row_for(pending.id)
        self.model_chosen.emit(pending.id)
        self.accept()
        return True

    def acknowledge_warnings(self, checked: bool = True) -> None:
        self.warning_checkbox.setChecked(bool(checked))

    def _restore_previous_selection(self) -> None:
        self._syncing_list = True
        try:
            if self._selected_model_id is not None:
                if self._selected_model_id in self._visible_ids():
                    self._select_row_no_signal(self._selected_model_id)
                else:
                    self.list_widget.setCurrentRow(-1)
            else:
                self.list_widget.setCurrentRow(-1)
        finally:
            self._syncing_list = False
        if self._selected_model is not None:
            self._show_details(self._selected_model)
        self._update_choose_button()

    def _on_choose_clicked(self) -> None:
        if self._pending_model_id is not None:
            self.confirm_pending_choice()
            return
        item = self.list_widget.currentItem()
        if item is None:
            return
        model_id = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(model_id, str):
            return
        self.choose_model(
            model_id,
            acknowledge_warnings=bool(self.warning_checkbox.isChecked()),
        )

    # ---- modal presentation --------------------------------------------

    def present(self) -> str | None:
        self.exec()
        if self.result() == QDialog.DialogCode.Accepted and self._selected_model_id:
            return self._selected_model_id
        return None

    def present_model(self) -> ModelInfo | None:
        selected = self.present()
        if selected is None:
            return None
        return self._selected_model
