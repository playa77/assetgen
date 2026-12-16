"""Preflight sheet and explicit paid-call confirmation dialog."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.attempts import (
    GenerationConfirmation,
    PreparedGeneration,
)
from assetgen.ui.theme import ThemeManager

__all__ = ["GenerationDialog"]

PAID_NOTICE = "The call may cost money."


def _request_text(prepared: PreparedGeneration) -> str:
    output = prepared.asset.output
    source_size = (
        f"{output.source_size[0]}x{output.source_size[1]}"
        if output.source_size is not None
        else "Not set"
    )
    payload = prepared.payload
    image_config = getattr(payload, "image_config", {})
    config_items: list[str] = []
    if image_config:
        for key in sorted(image_config):
            config_items.append(f"{key}={image_config[key]}")
    config_text = ", ".join(config_items) if config_items else "None"
    return "\n".join(
        (
            f"Target size: {output.size[0]}x{output.size[1]}",
            f"Preferred source size: {source_size}",
            f"Aspect: {output.aspect[0]}:{output.aspect[1]}",
            f"Alpha: {output.alpha.value}",
            f"Export format: {output.format.value}",
            f"Destination: {output.destination}",
            "Request: n = 1",
            f"Image config: {config_text}",
        )
    )


class GenerationDialog(QDialog):
    """Show the exact prepared request and return a confirmation when allowed.

    The dialog never calls ``GenerationService.confirm`` itself.  An injected
    confirmation callback (normally provided by ProductionController) is the
    only path that produces a ``GenerationConfirmation``.
    """

    def __init__(
        self,
        confirm_callback: Callable[[PreparedGeneration], GenerationConfirmation]
        | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._confirm_callback = confirm_callback
        self.prepared: PreparedGeneration | None = None
        self.confirmation: GenerationConfirmation | None = None
        self.error_text: str | None = None
        self._warnings: tuple[Any, ...] = ()
        self._blocks: tuple[Any, ...] = ()
        self.missing_references: tuple[str, ...] = ()
        self.warning_checkboxes: list[QCheckBox] = []

        self.setObjectName("generationDialog")
        self.setWindowTitle("Generation preflight and paid-call confirmation")
        self.setModal(True)
        self.setMinimumWidth(620)
        self._build_ui()

    # ---- UI construction -----------------------------------------------

    def _build_ui(self) -> None:
        tokens = ThemeManager.tokens()
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)

        # Page 0: preflight sheet ---------------------------------------
        self.preflight_page = QWidget()
        self.preflight_page.setObjectName("generationPreflightPage")
        page_layout = QVBoxLayout(self.preflight_page)
        page_layout.setSpacing(6)

        heading = QLabel("Preflight")
        heading_font = heading.font()
        heading_font.setBold(True)
        heading.setFont(heading_font)
        page_layout.addWidget(heading)

        self.model_label = QLabel("Model: —")
        self.model_label.setObjectName("generationModelLabel")
        page_layout.addWidget(self.model_label)

        page_layout.addWidget(QLabel("Exact working prompt:"))
        self.prompt_view = QPlainTextEdit()
        self.prompt_view.setObjectName("generationPromptView")
        self.prompt_view.setReadOnly(True)
        self.prompt_view.setMinimumHeight(96)
        page_layout.addWidget(self.prompt_view)

        page_layout.addWidget(QLabel("Output request:"))
        self.output_request_label = QLabel("")
        self.output_request_label.setObjectName("generationOutputRequestLabel")
        self.output_request_label.setWordWrap(True)
        self.output_request_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        page_layout.addWidget(self.output_request_label)

        self.attached_references_label = QLabel("Attached approved references: None")
        self.attached_references_label.setObjectName(
            "generationAttachedReferencesLabel"
        )
        self.attached_references_label.setWordWrap(True)
        page_layout.addWidget(self.attached_references_label)
        self.missing_references_label = QLabel("Missing approved references: None")
        self.missing_references_label.setObjectName(
            "generationMissingReferencesLabel"
        )
        self.missing_references_label.setWordWrap(True)
        page_layout.addWidget(self.missing_references_label)

        self.blocks_label = QLabel("")
        self.blocks_label.setObjectName("generationBlocksLabel")
        self.blocks_label.setWordWrap(True)
        self.blocks_label.setStyleSheet(f"color: {tokens['danger']};")
        self.blocks_label.setVisible(False)
        page_layout.addWidget(self.blocks_label)

        self.warnings_label = QLabel("")
        self.warnings_label.setObjectName("generationWarningsLabel")
        self.warnings_label.setWordWrap(True)
        self.warnings_label.setStyleSheet(f"color: {tokens['warning']};")
        self.warnings_label.setVisible(False)
        page_layout.addWidget(self.warnings_label)

        self.warning_container = QWidget()
        self.warning_layout = QVBoxLayout(self.warning_container)
        self.warning_layout.setContentsMargins(0, 0, 0, 0)
        self.warning_layout.setSpacing(2)
        page_layout.addWidget(self.warning_container)

        self.missing_reference_checkbox = QCheckBox(
            "Continue without the missing approved references"
        )
        self.missing_reference_checkbox.setObjectName(
            "generationMissingReferenceCheckbox"
        )
        self.missing_reference_checkbox.setVisible(False)
        page_layout.addWidget(self.missing_reference_checkbox)

        self.paid_notice_label = QLabel(PAID_NOTICE)
        self.paid_notice_label.setObjectName("generationPaidNoticeLabel")
        self.paid_notice_label.setWordWrap(True)
        self.paid_notice_label.setStyleSheet(
            f"color: {tokens['warning']}; font-weight: 600;"
        )
        page_layout.addWidget(self.paid_notice_label)

        self.error_label = QLabel("")
        self.error_label.setObjectName("generationErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        page_layout.addWidget(self.error_label)

        preflight_buttons = QHBoxLayout()
        preflight_buttons.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("generationCancelButton")
        self.continue_button = QPushButton("Continue to paid-call confirmation")
        self.continue_button.setObjectName("generationContinueButton")
        self.continue_button.setProperty("primary", True)
        preflight_buttons.addWidget(self.cancel_button)
        preflight_buttons.addWidget(self.continue_button)
        page_layout.addLayout(preflight_buttons)
        self.stack.addWidget(self.preflight_page)

        # Page 1: paid-call confirmation --------------------------------
        self.confirm_page = QWidget()
        self.confirm_page.setObjectName("generationConfirmPage")
        confirm_layout = QVBoxLayout(self.confirm_page)
        confirm_layout.setSpacing(6)

        confirm_heading = QLabel("Confirm paid call")
        confirm_heading.setFont(heading_font)
        confirm_layout.addWidget(confirm_heading)
        self.confirm_model_label = QLabel("Model: —")
        self.confirm_model_label.setObjectName("generationConfirmModelLabel")
        confirm_layout.addWidget(self.confirm_model_label)
        confirm_layout.addWidget(QLabel("Exact working prompt:"))
        self.confirm_prompt_view = QPlainTextEdit()
        self.confirm_prompt_view.setObjectName("generationConfirmPromptView")
        self.confirm_prompt_view.setReadOnly(True)
        self.confirm_prompt_view.setMinimumHeight(80)
        confirm_layout.addWidget(self.confirm_prompt_view)
        self.confirm_warnings_label = QLabel("")
        self.confirm_warnings_label.setObjectName("generationConfirmWarningsLabel")
        self.confirm_warnings_label.setWordWrap(True)
        self.confirm_warnings_label.setStyleSheet(f"color: {tokens['warning']};")
        confirm_layout.addWidget(self.confirm_warnings_label)
        self.confirm_missing_label = QLabel("")
        self.confirm_missing_label.setObjectName("generationConfirmMissingLabel")
        self.confirm_missing_label.setWordWrap(True)
        confirm_layout.addWidget(self.confirm_missing_label)
        self.confirm_paid_notice_label = QLabel(PAID_NOTICE)
        self.confirm_paid_notice_label.setObjectName(
            "generationConfirmPaidNoticeLabel"
        )
        self.confirm_paid_notice_label.setWordWrap(True)
        self.confirm_paid_notice_label.setStyleSheet(
            f"color: {tokens['warning']}; font-weight: 600;"
        )
        confirm_layout.addWidget(self.confirm_paid_notice_label)
        confirm_layout.addStretch(1)

        confirm_buttons = QHBoxLayout()
        confirm_buttons.addStretch(1)
        self.back_button = QPushButton("Back")
        self.back_button.setObjectName("generationBackButton")
        self.final_cancel_button = QPushButton("Cancel")
        self.final_cancel_button.setObjectName("generationFinalCancelButton")
        self.confirm_button = QPushButton("Confirm paid call")
        self.confirm_button.setObjectName("generationConfirmButton")
        self.confirm_button.setProperty("primary", True)
        confirm_buttons.addWidget(self.back_button)
        confirm_buttons.addWidget(self.final_cancel_button)
        confirm_buttons.addWidget(self.confirm_button)
        confirm_layout.addLayout(confirm_buttons)
        self.stack.addWidget(self.confirm_page)

        self.cancel_button.clicked.connect(self.reject)
        self.final_cancel_button.clicked.connect(self.reject)
        self.continue_button.clicked.connect(self._continue_to_confirmation)
        self.back_button.clicked.connect(self._back_to_preflight)
        self.confirm_button.clicked.connect(self._confirm_paid_call)
        self.missing_reference_checkbox.toggled.connect(
            lambda _checked=False: self._update_controls()
        )

    # ---- state and preparation ----------------------------------------

    @property
    def warnings(self) -> tuple[Any, ...]:
        return self._warnings

    @property
    def blocks(self) -> tuple[Any, ...]:
        return self._blocks

    @property
    def warnings_acknowledged(self) -> bool:
        return all(checkbox.isChecked() for checkbox in self.warning_checkboxes)

    @property
    def can_confirm(self) -> bool:
        if self.prepared is None:
            return False
        if self._blocks:
            return False
        if not self.warnings_acknowledged:
            return False
        if self.missing_references and not self.missing_reference_checkbox.isChecked():
            return False
        return True

    def _clear_warning_widgets(self) -> None:
        self.warning_checkboxes = []
        while self.warning_layout.count():
            item = self.warning_layout.takeAt(0)
            if item is None:
                break
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def prepare(self, prepared: PreparedGeneration) -> None:
        if not isinstance(prepared, PreparedGeneration):
            raise TypeError("GenerationDialog requires a PreparedGeneration")
        self.prepared = prepared
        self.confirmation = None
        self.error_text = None
        self.error_label.clear()
        self.error_label.setVisible(False)
        self._warnings = tuple(prepared.warnings)
        self._blocks = tuple(prepared.blocks)
        self.missing_references = tuple(prepared.missing_references)

        self.model_label.setText(f"Model: {prepared.model}")
        self.prompt_view.setPlainText(prepared.prompt)
        self.confirm_prompt_view.setPlainText(prepared.prompt)
        self.confirm_model_label.setText(f"Model: {prepared.model}")
        self.output_request_label.setText(_request_text(prepared))

        attached = tuple(
            reference.asset_id
            for reference in getattr(prepared.preflight, "references", ())
        )
        self.attached_references_label.setText(
            "Attached approved references: "
            + (", ".join(attached) if attached else "None")
        )
        self.missing_references_label.setText(
            "Missing approved references: "
            + (", ".join(self.missing_references) if self.missing_references else "None")
        )

        if self._blocks:
            self.blocks_label.setText(
                "\n".join(
                    f"{block.code}: {block.message}" for block in self._blocks
                )
            )
            self.blocks_label.setVisible(True)
        else:
            self.blocks_label.clear()
            self.blocks_label.setVisible(False)

        self._clear_warning_widgets()
        if self._warnings:
            self.warnings_label.setText(
                "\n".join(
                    f"{warning.code}: {warning.message}"
                    for warning in self._warnings
                )
            )
            self.warnings_label.setVisible(True)
            for warning in self._warnings:
                checkbox = QCheckBox(
                    f"I acknowledge {warning.code}: {warning.message}"
                )
                checkbox.setObjectName(f"generationWarningCheckbox_{warning.code}")
                checkbox.setChecked(False)
                checkbox.toggled.connect(
                    lambda _checked=False: self._update_controls()
                )
                self.warning_layout.addWidget(checkbox)
                self.warning_checkboxes.append(checkbox)
        else:
            self.warnings_label.clear()
            self.warnings_label.setVisible(False)

        self.missing_reference_checkbox.setChecked(False)
        self.missing_reference_checkbox.setVisible(bool(self.missing_references))

        if self._warnings:
            self.confirm_warnings_label.setText(
                "Capability warnings acknowledged:\n"
                + "\n".join(
                    f"{warning.code}: {warning.message}"
                    for warning in self._warnings
                )
            )
        else:
            self.confirm_warnings_label.setText("No capability warnings.")
        if self.missing_references:
            self.confirm_missing_label.setText(
                "Continuing without missing approved references: "
                + ", ".join(self.missing_references)
            )
        else:
            self.confirm_missing_label.setText("No missing approved references.")

        self.stack.setCurrentIndex(0)
        # Missing references default to cancelling the preflight explicitly.
        if self.missing_references:
            self.cancel_button.setDefault(True)
            self.continue_button.setDefault(False)
        else:
            self.cancel_button.setDefault(False)
            self.continue_button.setDefault(True)
        self._update_controls()

    def _update_controls(self) -> None:
        allowed = self.can_confirm
        self.continue_button.setEnabled(allowed)
        # Confirmation is only reachable on the final paid-call page.
        self.confirm_button.setEnabled(
            allowed and self.stack.currentIndex() == 1
        )

    def acknowledge_all_warnings(self) -> None:
        for checkbox in self.warning_checkboxes:
            checkbox.setChecked(True)
        self._update_controls()

    def _continue_to_confirmation(self) -> None:
        if not self.can_confirm:
            return
        self.stack.setCurrentIndex(1)
        self._update_controls()

    def _back_to_preflight(self) -> None:
        self.stack.setCurrentIndex(0)
        self._update_controls()

    def _confirm_paid_call(self) -> None:
        if self.prepared is None or self._blocks or not self.can_confirm:
            return
        if self._confirm_callback is None:
            self.error_text = "Confirmation unavailable: no confirmation handler configured."
            self.error_label.setText(self.error_text)
            self.error_label.setVisible(True)
            self.confirmation = None
            return
        try:
            confirmation = self._confirm_callback(self.prepared)
        except Exception as exc:
            self.error_text = str(exc) or type(exc).__name__
            self.error_label.setText(self.error_text)
            self.error_label.setVisible(True)
            self.confirmation = None
            self.reject()
            return
        if confirmation is None:
            self.error_text = "Confirmation was not issued."
            self.error_label.setText(self.error_text)
            self.error_label.setVisible(True)
            self.confirmation = None
            self.reject()
            return
        self.confirmation = confirmation
        self.error_text = None
        self.accept()

    # ---- modal entry points -------------------------------------------

    def present(self, prepared: PreparedGeneration) -> GenerationConfirmation | None:
        self.prepare(prepared)
        self.exec()
        if self.result() == QDialog.DialogCode.Accepted and self.confirmation is not None:
            return self.confirmation
        return None
