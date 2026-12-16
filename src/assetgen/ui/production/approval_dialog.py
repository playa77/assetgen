"""Approval summary dialog for one explicit saved attempt."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from assetgen.approval import ApprovalCheck
from assetgen.domain.attempts import AttemptRecord
from assetgen.ui.theme import ThemeManager

__all__ = ["ApprovalDecision", "ApprovalDialog"]


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    attempt_number: int
    primary_image_index: int
    acknowledged_warnings: tuple[str, ...]


def _cost_text(cost: Any) -> str:
    if cost is None:
        return "unknown"
    return f"known (${format(cost, 'f')})"


class ApprovalDialog(QDialog):
    """Summarize one specific attempt's primary image and explicit decision."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.check: ApprovalCheck | None = None
        self.attempt: AttemptRecord | None = None
        self.decision: ApprovalDecision | None = None
        self._warning_codes: tuple[str, ...] = ()
        self._blocking: tuple[Any, ...] = ()
        self.warning_checkboxes: dict[str, QCheckBox] = {}

        self.setObjectName("approvalDialog")
        self.setWindowTitle("Approve primary image")
        self.setModal(True)
        self.setMinimumWidth(520)
        self._build_ui()

    def _build_ui(self) -> None:
        tokens = ThemeManager.tokens()
        layout = QVBoxLayout(self)
        layout.setSpacing(6)

        heading = QLabel("Approval summary")
        heading_font = heading.font()
        heading_font.setBold(True)
        heading.setFont(heading_font)
        layout.addWidget(heading)

        self.attempt_label = QLabel("No attempt")
        self.attempt_label.setObjectName("approvalAttemptLabel")
        self.attempt_label.setWordWrap(True)
        layout.addWidget(self.attempt_label)

        self.model_label = QLabel("Model: —")
        self.model_label.setObjectName("approvalModelLabel")
        layout.addWidget(self.model_label)
        self.cost_label = QLabel("Cost: —")
        self.cost_label.setObjectName("approvalCostLabel")
        layout.addWidget(self.cost_label)
        self.dimensions_label = QLabel("Actual dimensions: —")
        self.dimensions_label.setObjectName("approvalDimensionsLabel")
        layout.addWidget(self.dimensions_label)
        self.media_type_label = QLabel("Media type: —")
        self.media_type_label.setObjectName("approvalMediaTypeLabel")
        layout.addWidget(self.media_type_label)
        self.export_label = QLabel("Export path: —")
        self.export_label.setObjectName("approvalExportLabel")
        self.export_label.setWordWrap(True)
        layout.addWidget(self.export_label)

        self.primary_image_label = QLabel("Primary image (index 0): —")
        self.primary_image_label.setObjectName("approvalPrimaryImageLabel")
        self.primary_image_label.setWordWrap(True)
        layout.addWidget(self.primary_image_label)

        self.primary_only_label = QLabel(
            "Only the primary image (index 0) is approved. Additional returned "
            "images remain inspectable and are never approved in their place."
        )
        self.primary_only_label.setObjectName("approvalPrimaryOnlyLabel")
        self.primary_only_label.setWordWrap(True)
        layout.addWidget(self.primary_only_label)

        self.blocking_label = QLabel("")
        self.blocking_label.setObjectName("approvalBlockingLabel")
        self.blocking_label.setWordWrap(True)
        self.blocking_label.setStyleSheet(f"color: {tokens['danger']};")
        self.blocking_label.setVisible(False)
        layout.addWidget(self.blocking_label)

        self.warnings_label = QLabel("No warnings.")
        self.warnings_label.setObjectName("approvalWarningsLabel")
        self.warnings_label.setWordWrap(True)
        self.warnings_label.setStyleSheet(f"color: {tokens['warning']};")
        layout.addWidget(self.warnings_label)

        self.warning_container = QWidget()
        self.warning_layout = QVBoxLayout(self.warning_container)
        self.warning_layout.setContentsMargins(0, 0, 0, 0)
        self.warning_layout.setSpacing(2)
        layout.addWidget(self.warning_container)

        self.error_label = QLabel("")
        self.error_label.setObjectName("approvalErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)
        layout.addStretch(1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("approvalCancelButton")
        self.cancel_button.setDefault(True)
        self.confirm_button = QPushButton("Approve primary image")
        self.confirm_button.setObjectName("approvalConfirmButton")
        self.confirm_button.setProperty("primary", True)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.confirm_button)
        layout.addLayout(buttons)

        self.cancel_button.clicked.connect(self.reject)
        self.confirm_button.clicked.connect(self._on_confirm)

    # ---- preparation ----------------------------------------------------

    @property
    def warning_codes(self) -> tuple[str, ...]:
        return self._warning_codes

    @property
    def warnings_acknowledged(self) -> bool:
        return all(
            self.warning_checkboxes[code].isChecked() for code in self._warning_codes
        )

    @property
    def acknowledged_warnings(self) -> tuple[str, ...]:
        return tuple(
            code
            for code in self._warning_codes
            if self.warning_checkboxes.get(code) is not None
            and self.warning_checkboxes[code].isChecked()
        )

    def _clear_warning_widgets(self) -> None:
        self.warning_checkboxes = {}
        while self.warning_layout.count():
            item = self.warning_layout.takeAt(0)
            if item is None:
                break
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def prepare(self, check: ApprovalCheck, attempt: AttemptRecord) -> None:
        if not isinstance(check, ApprovalCheck):
            raise TypeError("ApprovalDialog requires an ApprovalCheck")
        if not isinstance(attempt, AttemptRecord):
            raise TypeError("ApprovalDialog requires an AttemptRecord")
        if check.set_id != attempt.set_id:
            raise ValueError("approval check and attempt belong to different sets")
        if check.asset_id != attempt.asset_id:
            raise ValueError("approval check and attempt identify different assets")
        if check.attempt_number != attempt.attempt_number:
            raise ValueError(
                "approval check and attempt must identify the exact same attempt"
            )

        self.check = check
        self.attempt = attempt
        self.decision = None
        self.error_label.clear()
        self.error_label.setVisible(False)
        self._blocking = tuple(check.blocking_findings)
        warnings = tuple(check.warnings)
        self._warning_codes = tuple(dict.fromkeys(finding.code for finding in warnings))

        self.attempt_label.setText(
            f"Asset {check.asset_id} — attempt {check.attempt_number}"
        )
        self.model_label.setText(f"Model: {attempt.model}")
        self.cost_label.setText(f"Cost: {_cost_text(attempt.cost_usd)}")
        self.dimensions_label.setText(
            f"Actual dimensions: {check.width}x{check.height}"
        )
        self.media_type_label.setText(f"Media type: {check.media_type}")
        self.export_label.setText(f"Export path: {check.export_path}")
        self.primary_image_label.setText(
            f"Primary image only (index 0): {check.primary_image_filename} "
            f"(SHA-256 {check.master_sha256})"
        )

        if self._blocking:
            self.blocking_label.setText(
                "\n".join(
                    f"{finding.code}: {finding.message}"
                    for finding in self._blocking
                )
            )
            self.blocking_label.setVisible(True)
        else:
            self.blocking_label.clear()
            self.blocking_label.setVisible(False)

        self._clear_warning_widgets()
        if warnings:
            self.warnings_label.setText(
                "\n".join(f"{finding.code}: {finding.message}" for finding in warnings)
            )
            self.warnings_label.setVisible(True)
            messages_by_code: dict[str, list[str]] = {}
            for finding in warnings:
                messages_by_code.setdefault(finding.code, []).append(finding.message)
            for code in self._warning_codes:
                checkbox = QCheckBox(
                    f"I acknowledge {code}: " + "; ".join(messages_by_code[code])
                )
                checkbox.setObjectName(f"approvalWarningCheckbox_{code}")
                checkbox.setChecked(False)
                checkbox.toggled.connect(
                    lambda _checked=False: self._update_controls()
                )
                self.warning_layout.addWidget(checkbox)
                self.warning_checkboxes[code] = checkbox
        else:
            self.warnings_label.setText("No warnings.")
            self.warnings_label.setVisible(True)

        self._update_controls()

    def _update_controls(self) -> None:
        can_approve = (
            self.check is not None
            and not self._blocking
            and self.warnings_acknowledged
        )
        self.confirm_button.setEnabled(can_approve)

    def acknowledge_all_warnings(self) -> None:
        for checkbox in self.warning_checkboxes.values():
            checkbox.setChecked(True)
        self._update_controls()

    def show_error(self, message: str) -> None:
        self.error_label.setText(str(message))
        self.error_label.setVisible(True)

    def _on_confirm(self) -> None:
        if self.check is None:
            return
        if self._blocking or not self.warnings_acknowledged:
            return
        self.decision = ApprovalDecision(
            attempt_number=self.check.attempt_number,
            primary_image_index=0,
            acknowledged_warnings=tuple(self._warning_codes),
        )
        self.accept()

    def present(
        self, check: ApprovalCheck, attempt: AttemptRecord
    ) -> ApprovalDecision | None:
        self.prepare(check, attempt)
        self.exec()
        if self.result() == QDialog.DialogCode.Accepted and self.decision is not None:
            return self.decision
        return None
