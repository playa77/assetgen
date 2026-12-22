"""Right-hand asset details pane for requirements, references, prompt, attempts."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap
from PySide6.QtWidgets import (
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.attempts import AttemptRecord
from assetgen.domain.models import AssetDefinition
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository
from assetgen.ui.controllers import MutationGate
from assetgen.ui.production.viewmodels import (
    AttemptDisplay,
    ReferenceEntry,
    attempt_display,
    build_reference_entries,
    requirement_rows,
)
from assetgen.ui.theme import ThemeManager

PROMPT_AUTOSAVE_DELAY_MS = 600

_REQUIREMENT_KEYS = (
    "Kind",
    "Generate",
    "Target size",
    "Preferred source size",
    "Aspect",
    "Alpha",
    "Export format",
    "Destination",
    "Mood",
    "Acceptance",
    "Groups",
)

_ATTEMPT_KEYS = (
    "Attempt",
    "Model",
    "Provider",
    "Started",
    "Completed",
    "Elapsed",
    "Cost",
    "Dimensions",
    "Images",
    "Primary image",
    "Attached references",
    "Missing references",
    "Warnings",
    "Notes",
    "Copied from",
    "Prompt",
)

__all__ = ["AssetDetailsPane", "PROMPT_AUTOSAVE_DELAY_MS"]


def _repolish(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)


class AssetDetailsPane(QWidget):
    """Details pane with prompt autosave, reference actions, and attempt history."""

    prompt_save_requested = Signal(str)
    prompt_reset_requested = Signal()
    generate_requested = Signal()
    approve_requested = Signal()
    compare_requested = Signal()
    reference_navigate_requested = Signal(str)
    group_copy_requested = Signal(str, str)
    revoke_requested = Signal()

    def __init__(
        self,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
        *,
        confirm_reset_prompt: Callable[[], bool] | None = None,
        autosave_delay_ms: int = PROMPT_AUTOSAVE_DELAY_MS,
    ) -> None:
        super().__init__(parent)
        self._owns_gate = mutation_gate is None
        self._gate = (
            mutation_gate if mutation_gate is not None else MutationGate(self)
        )
        self._read_only = False
        self._store: ProjectStore | None = None
        self._set_id: str | None = None
        self._asset: AssetDefinition | None = None
        self._loaded_prompt_text = ""
        self._has_override = False
        self._dirty = False
        self._loading_prompt = False
        self._generate_intended = False
        self._approve_intended = False
        self._revoke_intended = False
        self._compare_intended = False
        self._reference_entries: tuple[ReferenceEntry, ...] = ()
        self._reference_widgets: dict[str, dict[str, Any]] = {}
        self._group_copy_buttons: list[QPushButton] = []
        self._attempt_display: AttemptDisplay | None = None
        self._attempt_values: dict[str, str] = {}
        self._autosave_delay_ms = max(int(autosave_delay_ms), 1)
        self.confirm_reset_prompt: Callable[[], bool] = (
            confirm_reset_prompt
            if confirm_reset_prompt is not None
            else self._default_confirm_reset
        )

        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(self._autosave_delay_ms)

        self._build_ui()
        self._autosave_timer.timeout.connect(self._flush_prompt_from_timer)
        self._gate.changed.connect(self._on_gate_changed)
        self._on_gate_changed(bool(self._gate.read_only))

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.setObjectName("assetDetailsPane")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.scroll_area = QScrollArea(self)
        self.scroll_area.setObjectName("assetDetailsScrollArea")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.scroll_area.setFrameShape(QScrollArea.Shape.NoFrame)
        outer.addWidget(self.scroll_area, 1)

        content = QWidget()
        content.setObjectName("assetDetailsContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)
        self.scroll_area.setWidget(content)

        # Header ---------------------------------------------------------
        header = QVBoxLayout()
        header.setSpacing(2)
        self.asset_id_label = QLabel("No asset selected")
        self.asset_id_label.setObjectName("assetIdLabel")
        bold = QFont(self.asset_id_label.font())
        bold.setBold(True)
        bold.setPointSize(max(bold.pointSize() + 2, 12))
        self.asset_id_label.setFont(bold)
        self.asset_id_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.title_label = QLabel("")
        self.title_label.setObjectName("assetTitleLabel")
        self.title_label.setWordWrap(True)
        self.title_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.status_label = QLabel("Status: —")
        self.status_label.setObjectName("assetStatusLabel")
        self.status_label.setProperty("badge", "pending")
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed
        )
        header.addWidget(self.asset_id_label)
        header.addWidget(self.title_label)
        header.addWidget(self.status_label, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addLayout(header)

        # Selected attempt (read-only historical candidate view) ---------
        self.attempt_section = QGroupBox("Selected candidate")
        self.attempt_section.setObjectName("attemptSection")
        attempt_layout = QVBoxLayout(self.attempt_section)
        attempt_layout.setSpacing(4)
        self.attempt_summary_label = QLabel("No attempt selected")
        self.attempt_summary_label.setObjectName("attemptSummaryLabel")
        self.attempt_summary_label.setWordWrap(True)
        summary_font = QFont(self.attempt_summary_label.font())
        summary_font.setBold(True)
        self.attempt_summary_label.setFont(summary_font)
        attempt_layout.addWidget(self.attempt_summary_label)
        self.attempt_status_label = QLabel("")
        self.attempt_status_label.setObjectName("attemptStatusLabel")
        self.attempt_status_label.setProperty("badge", "pending")
        self.attempt_status_label.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed
        )
        self.attempt_status_label.setVisible(False)
        attempt_layout.addWidget(
            self.attempt_status_label, 0, Qt.AlignmentFlag.AlignLeft
        )
        attempt_grid = QGridLayout()
        attempt_grid.setContentsMargins(0, 0, 0, 0)
        attempt_grid.setHorizontalSpacing(10)
        attempt_grid.setVerticalSpacing(3)
        attempt_grid.setColumnStretch(0, 0)
        attempt_grid.setColumnStretch(1, 1)
        self.attempt_key_labels: dict[str, QLabel] = {}
        self.attempt_value_labels: dict[str, QLabel] = {}
        for row, key in enumerate(_ATTEMPT_KEYS):
            key_label = QLabel(key)
            key_label.setObjectName(f"attemptKey_{key.replace(' ', '_')}")
            key_label.setProperty("muted", True)
            key_label.setWordWrap(True)
            value_label = QLabel("—")
            value_label.setObjectName(f"attempt_{key.replace(' ', '_')}")
            value_label.setWordWrap(True)
            value_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            attempt_grid.addWidget(key_label, row, 0, Qt.AlignmentFlag.AlignTop)
            attempt_grid.addWidget(value_label, row, 1)
            self.attempt_key_labels[key] = key_label
            self.attempt_value_labels[key] = value_label
        attempt_layout.addLayout(attempt_grid)
        self.attempt_prompt_label = QLabel("Recorded prompt (read-only)")
        self.attempt_prompt_label.setObjectName("attemptPromptLabel")
        attempt_layout.addWidget(self.attempt_prompt_label)
        self.attempt_prompt_view = QPlainTextEdit()
        self.attempt_prompt_view.setObjectName("attemptPromptView")
        self.attempt_prompt_view.setAccessibleName("Historical attempt prompt")
        self.attempt_prompt_view.setReadOnly(True)
        self.attempt_prompt_view.setMinimumHeight(90)
        attempt_layout.addWidget(self.attempt_prompt_view)
        self.attempt_section.setVisible(False)
        layout.addWidget(self.attempt_section)

        # Prompt ---------------------------------------------------------
        self.prompt_group = QGroupBox("Prompt")
        self.prompt_group.setObjectName("promptGroup")
        prompt_layout = QVBoxLayout(self.prompt_group)
        prompt_layout.setSpacing(4)
        badge_row = QHBoxLayout()
        badge_row.setSpacing(6)
        self.prompt_badge_label = QLabel("Default")
        self.prompt_badge_label.setObjectName("promptBadgeLabel")
        badge_font = QFont(self.prompt_badge_label.font())
        badge_font.setBold(True)
        self.prompt_badge_label.setFont(badge_font)
        self.prompt_badge_label.setToolTip(
            "Default uses the inventory prompt; Edited uses this set's override"
        )
        self.prompt_status_label = QLabel("Saved")
        self.prompt_status_label.setObjectName("promptStatusLabel")
        self.prompt_save_button = QPushButton("Save prompt")
        self.prompt_save_button.setObjectName("promptSaveButton")
        self.prompt_save_button.setToolTip("Save the working prompt now")
        self.use_inventory_prompt_button = QPushButton("Use inventory prompt")
        self.use_inventory_prompt_button.setObjectName("useInventoryPromptButton")
        self.use_inventory_prompt_button.setToolTip(
            "Clear this set's prompt override and use the inventory prompt"
        )
        self.reset_prompt_button = self.use_inventory_prompt_button
        self.reset_button = self.use_inventory_prompt_button
        badge_row.addWidget(self.prompt_badge_label)
        badge_row.addWidget(self.prompt_status_label)
        badge_row.addStretch(1)
        prompt_layout.addLayout(badge_row)
        # Keep the prompt actions on their own row so the details pane can be
        # as narrow as its declared minimum width without horizontal clipping.
        prompt_actions_row = QHBoxLayout()
        prompt_actions_row.setSpacing(6)
        prompt_actions_row.addStretch(1)
        prompt_actions_row.addWidget(self.prompt_save_button)
        prompt_actions_row.addWidget(self.use_inventory_prompt_button)
        prompt_layout.addLayout(prompt_actions_row)

        self.prompt_editor = QPlainTextEdit()
        self.prompt_editor.setObjectName("promptEditor")
        self.prompt_editor.setAccessibleName("Working prompt")
        self.prompt_editor.setPlaceholderText("Working prompt")
        self.prompt_editor.setMinimumHeight(150)
        self.prompt_editor.setReadOnly(True)
        self.prompt_editor.installEventFilter(self)
        prompt_layout.addWidget(self.prompt_editor)

        self.prompt_error_label = QLabel("")
        self.prompt_error_label.setObjectName("promptErrorLabel")
        self.prompt_error_label.setWordWrap(True)
        self.prompt_error_label.setVisible(False)
        error_font = QFont(self.prompt_error_label.font())
        error_font.setBold(True)
        self.prompt_error_label.setFont(error_font)
        prompt_layout.addWidget(self.prompt_error_label)
        layout.addWidget(self.prompt_group)

        # Requirements ---------------------------------------------------
        self.requirements_group = QGroupBox("Requirements")
        self.requirements_group.setObjectName("requirementsGroup")
        requirements_layout = QGridLayout(self.requirements_group)
        requirements_layout.setHorizontalSpacing(10)
        requirements_layout.setVerticalSpacing(3)
        requirements_layout.setColumnStretch(0, 0)
        requirements_layout.setColumnStretch(1, 1)
        self.requirement_key_labels: dict[str, QLabel] = {}
        self.requirement_labels: dict[str, QLabel] = {}
        self._requirement_values: dict[str, str] = {}
        for row, key in enumerate(_REQUIREMENT_KEYS):
            key_label = QLabel(key)
            key_label.setObjectName(f"requirementKey_{key.replace(' ', '_')}")
            key_label.setProperty("muted", True)
            key_label.setWordWrap(True)
            value_label = QLabel("—")
            value_label.setObjectName(f"requirement_{key.replace(' ', '_')}")
            value_label.setWordWrap(True)
            value_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            requirements_layout.addWidget(
                key_label, row, 0, Qt.AlignmentFlag.AlignTop
            )
            requirements_layout.addWidget(value_label, row, 1)
            self.requirement_key_labels[key] = key_label
            self.requirement_labels[key] = value_label
            self._requirement_values[key] = "—"
        self.acceptance_label = self.requirement_labels["Acceptance"]
        layout.addWidget(self.requirements_group)

        # References -----------------------------------------------------
        self.references_group = QGroupBox("References")
        self.references_group.setObjectName("referencesGroup")
        self.references_layout = QVBoxLayout(self.references_group)
        self.references_layout.setSpacing(6)
        layout.addWidget(self.references_group)

        # Pinned action footer -------------------------------------------
        self.actions_bar = QWidget(self)
        self.actions_bar.setObjectName("detailsActionBar")
        actions_layout = QGridLayout(self.actions_bar)
        actions_layout.setContentsMargins(8, 8, 8, 8)
        actions_layout.setSpacing(6)
        actions_layout.setColumnStretch(0, 1)
        actions_layout.setColumnStretch(1, 1)
        self.generate_button = QPushButton("Generate")
        self.generate_button.setObjectName("generateButton")
        self.generate_button.setProperty("primary", True)
        self.generate_button.setToolTip("Prepare a generation for this asset")
        self.compare_button = QPushButton("Compare")
        self.compare_button.setObjectName("compareButton")
        self.compare_button.setToolTip("Compare attempts for this asset (C)")
        self.approve_button = QPushButton("Approve")
        self.approve_button.setObjectName("approveButton")
        self.approve_button.setToolTip("Approve the selected or latest attempt (A)")
        self.revoke_button = QPushButton("Revoke approval")
        self.revoke_button.setObjectName("revokeApprovalButton")
        self.revoke_button.setProperty("danger", True)
        self.revoke_button.setToolTip(
            "Revoke the active approval while retaining masters, exports, and external files"
        )
        for button in (
            self.generate_button,
            self.approve_button,
            self.compare_button,
            self.revoke_button,
        ):
            button.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            button.setMinimumHeight(30)
        actions_layout.addWidget(self.generate_button, 0, 0)
        actions_layout.addWidget(self.approve_button, 0, 1)
        actions_layout.addWidget(self.compare_button, 1, 0)
        actions_layout.addWidget(self.revoke_button, 1, 1)
        outer.addWidget(self.actions_bar, 0)

        # Register mutating buttons with the gate.
        for target in (
            self.prompt_save_button,
            self.use_inventory_prompt_button,
            self.generate_button,
            self.approve_button,
            self.revoke_button,
        ):
            self._gate.register(target)

        # Default intended states before any asset is loaded.
        self._set_mutating_enabled(self.prompt_save_button, False)
        self._set_mutating_enabled(self.use_inventory_prompt_button, False)
        self._set_mutating_enabled(self.generate_button, False)
        self._set_mutating_enabled(self.approve_button, False)
        self._set_mutating_enabled(self.revoke_button, False)
        self.generate_button.setEnabled(False)
        self.approve_button.setEnabled(False)
        self.revoke_button.setEnabled(False)
        self.compare_button.setEnabled(False)

        self.generate_button.clicked.connect(
            lambda checked=False: self.generate_requested.emit()
        )
        self.approve_button.clicked.connect(
            lambda checked=False: self.approve_requested.emit()
        )
        self.revoke_button.clicked.connect(
            lambda checked=False: self.revoke_requested.emit()
        )
        self.compare_button.clicked.connect(
            lambda checked=False: self.compare_requested.emit()
        )
        self.prompt_save_button.clicked.connect(
            lambda checked=False: self.flush_prompt()
        )
        self.use_inventory_prompt_button.clicked.connect(
            self._on_use_inventory_prompt_clicked
        )
        self.prompt_editor.textChanged.connect(self._on_prompt_text_changed)

    # ------------------------------------------------------------------
    # Read-only / gate helpers
    # ------------------------------------------------------------------

    @property
    def read_only(self) -> bool:
        return self._read_only or bool(self._gate.read_only)

    def _set_mutating_enabled(self, target: Any, intended: bool) -> None:
        allowed = bool(intended) and not self._read_only
        if self._gate is not None:
            self._gate.set_writable_enabled(target, allowed)
        else:
            target.setEnabled(allowed)

    def _register_reference_mutator(self, button: QPushButton) -> None:
        self._gate.register(button)
        self._set_mutating_enabled(button, True)

    def _on_gate_changed(self, read_only: bool) -> None:
        effective = bool(read_only) or (
            self._store is not None and not self._store.writable
        )
        self.set_read_only(effective)

    def set_read_only(self, read_only: bool) -> None:
        flag = bool(read_only)
        if self._owns_gate and bool(self._gate.read_only) != flag:
            self._gate.blockSignals(True)
            try:
                self._gate.set_read_only(flag, "Read-only")
            finally:
                self._gate.blockSignals(False)
        self._read_only = flag
        self.prompt_editor.setReadOnly(flag or self._asset is None)
        if flag:
            self._autosave_timer.stop()
            if self._asset is not None:
                self.prompt_status_label.setText("Read-only")
        else:
            if self._asset is not None:
                if self._dirty:
                    self.prompt_status_label.setText("Unsaved changes")
                elif not self.prompt_error_label.isVisible():
                    self.prompt_status_label.setText("Saved")
        self._refresh_prompt_controls()
        self._apply_action_states()
        for button in self._group_copy_buttons:
            self._set_mutating_enabled(button, True)

    def _apply_action_states(self) -> None:
        self._set_mutating_enabled(self.generate_button, self._generate_intended)
        self._set_mutating_enabled(self.approve_button, self._approve_intended)
        self._set_mutating_enabled(self.revoke_button, self._revoke_intended)
        self.compare_button.setEnabled(bool(self._compare_intended))
        for button in self._group_copy_buttons:
            self._set_mutating_enabled(button, True)

    # ------------------------------------------------------------------
    # Asset loading
    # ------------------------------------------------------------------

    def set_asset(
        self,
        store: ProjectStore,
        set_id: str,
        asset: AssetDefinition | str,
        *,
        prompt: str | None = None,
        edited: bool | None = None,
    ) -> None:
        if isinstance(asset, str):
            asset = InventoryService(store).asset(asset)
        if not isinstance(asset, AssetDefinition):
            raise TypeError("asset must be an AssetDefinition or asset ID")
        self._stop_pending_prompt()
        self._store = store
        self._set_id = set_id
        self._asset = asset
        self.prompt_error_label.clear()
        self.prompt_error_label.setVisible(False)

        self.asset_id_label.setText(asset.id)
        self.title_label.setText(asset.title)
        try:
            state = store.load_state(set_id)
            asset_state = state.asset_state(asset.id)
            status_text = "Approved" if asset_state.is_approved else "Pending"
            self._revoke_intended = bool(asset_state.is_approved)
            approval = asset_state.approval
            if approval is not None:
                self._gate.set_original_tooltip(
                    self.revoke_button,
                    f"Revoke approval of attempt {approval.attempt_number} for "
                    f"{asset.id} while retaining masters, exports, and external files",
                )
            else:
                self._gate.set_original_tooltip(
                    self.revoke_button,
                    "No active approval to revoke for this asset",
                )
        except Exception:
            status_text = "Pending"
            self._revoke_intended = False
        self.status_label.setText(f"Status: {status_text}")
        self.status_label.setProperty(
            "badge", "approved" if status_text == "Approved" else "pending"
        )
        _repolish(self.status_label)
        self._apply_action_states()

        self._update_requirements(asset)
        self._refresh_references(store, set_id, asset)

        repository = WorkingRepository(store)
        if prompt is None:
            prompt = repository.working_prompt(set_id, asset.id)
        if edited is None:
            edited = repository.has_prompt_override(set_id, asset.id)
        self.set_prompt(
            prompt,
            edited=bool(edited),
            status="Read-only" if self.read_only else "Saved",
        )
        self.set_attempt(None)

    def show_asset(
        self,
        store: ProjectStore,
        set_id: str,
        asset: AssetDefinition | str,
        **kwargs: Any,
    ) -> None:
        self.set_asset(store, set_id, asset, **kwargs)

    def clear_asset(self) -> None:
        self._stop_pending_prompt()
        self._store = None
        self._set_id = None
        self._asset = None
        self._has_override = False
        self._dirty = False
        self._revoke_intended = False
        self._loading_prompt = True
        try:
            self.prompt_editor.clear()
        finally:
            self._loading_prompt = False
        self._loaded_prompt_text = ""
        self.asset_id_label.setText("No asset selected")
        self.title_label.setText("")
        self.status_label.setText("Status: —")
        self.status_label.setProperty("badge", "pending")
        _repolish(self.status_label)
        self._requirement_values = {key: "—" for key in _REQUIREMENT_KEYS}
        for label in self.requirement_labels.values():
            label.setText("—")
        self._clear_references()
        self._reference_entries = ()
        empty = QLabel("No references.")
        self.references_layout.addWidget(empty)
        self.prompt_error_label.clear()
        self.prompt_error_label.setVisible(False)
        self.prompt_badge_label.setText("Default")
        self.prompt_status_label.setText("Saved")
        self.set_attempt(None)
        self._refresh_prompt_controls()

    def _update_requirements(self, asset: AssetDefinition) -> None:
        rows = requirement_rows(asset)
        self._requirement_values = dict(rows)
        for key, label in self.requirement_labels.items():
            label.setText(self._requirement_values.get(key, "—"))

    def requirement_rows(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._requirement_values.items())

    # ------------------------------------------------------------------
    # References
    # ------------------------------------------------------------------

    @staticmethod
    def _placeholder_thumbnail() -> QPixmap:
        tokens = ThemeManager.tokens()
        pixmap = QPixmap(56, 56)
        pixmap.fill(QColor(tokens["surface_alt"]))
        painter = QPainter(pixmap)
        try:
            painter.setPen(QColor(tokens["border"]))
            painter.drawRect(0, 0, 55, 55)
            painter.setPen(QColor(tokens["text_muted"]))
            painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "No image")
        finally:
            painter.end()
        return pixmap

    @classmethod
    def _thumbnail_for(cls, path: Path | None) -> QPixmap:
        if path is not None:
            pixmap = QPixmap(str(path))
            if not pixmap.isNull():
                return pixmap.scaled(
                    52,
                    52,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
        return cls._placeholder_thumbnail()

    def _clear_references(self) -> None:
        for button in self._group_copy_buttons:
            self._gate.unregister(button)
        self._group_copy_buttons = []
        self._reference_widgets = {}
        while self.references_layout.count():
            item = self.references_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _refresh_references(
        self, store: ProjectStore, set_id: str, asset: AssetDefinition
    ) -> None:
        self._clear_references()
        entries = build_reference_entries(store, set_id, asset)
        self._reference_entries = entries
        if not entries:
            empty = QLabel("No references.")
            empty.setObjectName("noReferencesLabel")
            self.references_layout.addWidget(empty)
            return

        for entry in entries:
            row_widget = QWidget()
            row_widget.setObjectName(f"referenceRow_{entry.asset_id}")
            row_layout = QVBoxLayout(row_widget)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(4)

            top_row = QHBoxLayout()
            top_row.setSpacing(6)
            thumbnail = QLabel()
            thumbnail.setFixedSize(56, 56)
            thumbnail.setAlignment(Qt.AlignmentFlag.AlignCenter)
            thumbnail.setPixmap(self._thumbnail_for(entry.thumbnail_path))
            thumbnail.setToolTip(f"{entry.asset_id} reference thumbnail")
            top_row.addWidget(thumbnail)

            info_layout = QVBoxLayout()
            info_layout.setSpacing(1)
            id_label = QLabel(entry.asset_id)
            id_label.setWordWrap(True)
            id_font = QFont(id_label.font())
            id_font.setBold(True)
            id_label.setFont(id_font)
            status_label = QLabel(entry.status_text)
            status_label.setObjectName(f"referenceStatus_{entry.asset_id}")
            info_layout.addWidget(id_label)
            info_layout.addWidget(status_label)
            if entry.issue_messages:
                issues = QLabel("; ".join(entry.issue_messages))
                issues.setWordWrap(True)
                issues.setObjectName(f"referenceIssue_{entry.asset_id}")
                info_layout.addWidget(issues)
            top_row.addLayout(info_layout, 1)
            row_layout.addLayout(top_row)

            actions_layout = QVBoxLayout()
            actions_layout.setSpacing(2)
            navigate_button: QPushButton | None = None
            if not entry.approved:
                navigate_button = QPushButton(f"Go to {entry.asset_id}")
                navigate_button.setObjectName(f"referenceNavigate_{entry.asset_id}")
                navigate_button.setToolTip(
                    f"Select {entry.asset_id} in the asset browser"
                )
                navigate_button.setSizePolicy(
                    QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
                )
                navigate_button.setMinimumWidth(0)
                navigate_button.clicked.connect(
                    lambda checked=False, ref_id=entry.asset_id: self.reference_navigate_requested.emit(
                        ref_id
                    )
                )
                actions_layout.addWidget(navigate_button)

            copy_buttons: list[QPushButton] = []
            for option in entry.group_copy_options:
                button = QPushButton(
                    f"Copy group {option.group_id} from set {option.source_set}"
                )
                button.setObjectName(
                    f"referenceGroupCopy_{entry.asset_id}_{option.source_set}"
                )
                button.setSizePolicy(
                    QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
                )
                button.setMinimumWidth(0)
                preview = option.preview
                if preview is not None:
                    count = len(getattr(preview, "approved_members", ()))
                    button.setToolTip(
                        f"Copy {count} approved asset(s) in group "
                        f"{option.group_id} from set {option.source_set} "
                        f"into set {set_id}"
                    )
                else:
                    button.setToolTip(
                        f"Copy group {option.group_id} from set {option.source_set}"
                    )
                button.clicked.connect(
                    lambda checked=False, group_id=option.group_id, source_set=option.source_set: self.group_copy_requested.emit(
                        group_id, source_set
                    )
                )
                self._register_reference_mutator(button)
                actions_layout.addWidget(button)
                copy_buttons.append(button)
                self._group_copy_buttons.append(button)
            if actions_layout.count():
                row_layout.addLayout(actions_layout)
            self.references_layout.addWidget(row_widget)
            self._reference_widgets[entry.asset_id] = {
                "container": row_widget,
                "thumbnail": thumbnail,
                "id_label": id_label,
                "status_label": status_label,
                "navigate_button": navigate_button,
                "group_copy_buttons": copy_buttons,
            }

    @property
    def reference_entries(self) -> tuple[ReferenceEntry, ...]:
        return self._reference_entries

    @property
    def reference_widgets(self) -> dict[str, dict[str, Any]]:
        return self._reference_widgets

    @property
    def group_copy_buttons(self) -> tuple[QPushButton, ...]:
        return tuple(self._group_copy_buttons)

    # ------------------------------------------------------------------
    # Prompt handling
    # ------------------------------------------------------------------

    def set_autosave_delay(self, milliseconds: int) -> None:
        self._autosave_delay_ms = max(int(milliseconds), 1)
        self._autosave_timer.setInterval(self._autosave_delay_ms)

    @property
    def prompt_edited(self) -> bool:
        return self._has_override

    @property
    def prompt_dirty(self) -> bool:
        return self._dirty

    def _set_editor_text(self, text: str) -> None:
        self._loading_prompt = True
        try:
            self.prompt_editor.setPlainText(text)
        finally:
            self._loading_prompt = False

    def set_prompt(
        self,
        text: str,
        *,
        edited: bool,
        status: str | None = None,
    ) -> None:
        self._autosave_timer.stop()
        self._set_editor_text(text)
        self._loaded_prompt_text = text
        self._has_override = bool(edited)
        self._dirty = False
        self.prompt_error_label.clear()
        self.prompt_error_label.setVisible(False)
        self._update_badge()
        if status is None:
            status = "Read-only" if self.read_only else "Saved"
        self.prompt_status_label.setText(status)
        self._refresh_prompt_controls()

    def _update_badge(self) -> None:
        self.prompt_badge_label.setText("Edited" if self._has_override else "Default")

    def _refresh_prompt_controls(self) -> None:
        has_asset = self._asset is not None
        self.prompt_editor.setReadOnly(self._read_only or not has_asset)
        self._set_mutating_enabled(self.prompt_save_button, has_asset)
        self._set_mutating_enabled(
            self.use_inventory_prompt_button, has_asset and self._has_override
        )

    def _on_prompt_text_changed(self) -> None:
        if self._loading_prompt:
            return
        if self._asset is None:
            return
        if self._read_only:
            # Programmatic edits through API still must not alter read-only text.
            if self.prompt_editor.toPlainText() != self._loaded_prompt_text:
                self._set_editor_text(self._loaded_prompt_text)
            return
        self._dirty = True
        self.prompt_error_label.clear()
        self.prompt_error_label.setVisible(False)
        self.prompt_status_label.setText("Unsaved changes")
        self._autosave_timer.start(self._autosave_delay_ms)

    def _flush_prompt_from_timer(self) -> None:
        self.flush_prompt()

    def _stop_pending_prompt(self) -> None:
        self._autosave_timer.stop()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.prompt_editor and event.type() == QEvent.Type.FocusOut:
            self.flush_prompt()
        return super().eventFilter(watched, event)

    def flush_prompt(self) -> bool:
        """Immediately request a save for pending prompt edits."""

        self._autosave_timer.stop()
        if self._read_only or self._asset is None or not self._dirty:
            return False
        text = self.prompt_editor.toPlainText()
        self.prompt_status_label.setText("Saving…")
        self.prompt_save_requested.emit(text)
        return True

    def notify_prompt_saved(
        self,
        *,
        edited: bool | None = None,
        saved_text: str | None = None,
        status: str = "Saved",
    ) -> None:
        if edited is not None:
            self._has_override = bool(edited)
        if saved_text is not None:
            self._loaded_prompt_text = saved_text
            current = self.prompt_editor.toPlainText()
            if current == saved_text:
                self._dirty = False
                self.prompt_status_label.setText(status)
            else:
                self._dirty = True
                self.prompt_status_label.setText("Unsaved changes")
        else:
            self._dirty = False
            self.prompt_status_label.setText(status)
        self.prompt_error_label.clear()
        self.prompt_error_label.setVisible(False)
        self._update_badge()
        self._refresh_prompt_controls()

    def notify_prompt_save_failed(
        self, message: str, *, status: str | None = None
    ) -> None:
        self._autosave_timer.stop()
        text = str(message) if message else "Working prompt could not be saved."
        self.prompt_error_label.setText(text)
        self.prompt_error_label.setVisible(True)
        if status is None:
            status = "Save conflict" if "conflict" in text.casefold() else "Save failed"
        self.prompt_status_label.setText(status)
        self._dirty = True
        # The editor's text is intentionally left untouched.
        self._refresh_prompt_controls()

    def _default_confirm_reset(self) -> bool:
        result = QMessageBox.question(
            self,
            "Use inventory prompt",
            "Clear this set's working prompt override and use the inventory prompt?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return result == QMessageBox.StandardButton.Yes

    def _on_use_inventory_prompt_clicked(self, checked: bool = False) -> None:
        if self._read_only or self._asset is None or not self._has_override:
            return
        if not bool(self.confirm_reset_prompt()):
            return
        self.prompt_reset_requested.emit()

    def current_prompt_text(self) -> str:
        return self.prompt_editor.toPlainText()

    # ------------------------------------------------------------------
    # Selected historical attempt
    # ------------------------------------------------------------------

    def set_attempt(
        self,
        display: AttemptDisplay | AttemptRecord | None,
        prompt_text: str | None = None,
        *,
        approved: bool | None = None,
    ) -> None:
        if display is None:
            self._attempt_display = None
            self._attempt_values = {}
            self.attempt_section.setVisible(False)
            self.attempt_status_label.setVisible(False)
            self.attempt_summary_label.setText("No attempt selected")
            self.attempt_prompt_view.clear()
            for label in self.attempt_value_labels.values():
                label.setText("—")
            return
        if isinstance(display, AttemptRecord):
            if self._store is None:
                raise ValueError("set_asset must be called before displaying an attempt")
            display = attempt_display(self._store, display)
        if not isinstance(display, AttemptDisplay):
            raise TypeError("attempt must be an AttemptDisplay, AttemptRecord, or None")
        self._attempt_display = display
        self._attempt_values = dict(display.rows)
        attempt = display.attempt
        self.attempt_summary_label.setText(
            f"Attempt {attempt.attempt_number} — {attempt.model}"
        )
        for key, label in self.attempt_value_labels.items():
            label.setText(self._attempt_values.get(key, "—"))
        self._update_attempt_status(approved)
        text = display.prompt_text if prompt_text is None else prompt_text
        self.attempt_prompt_view.setPlainText(text)
        self.attempt_prompt_view.setReadOnly(True)
        self.attempt_section.setVisible(True)

    def _update_attempt_status(self, approved: bool | None) -> None:
        if approved is None:
            self.attempt_status_label.setVisible(False)
            return
        if approved:
            text = "Approved candidate"
            badge = "approved"
        else:
            text = "Not approved"
            badge = "pending"
        self.attempt_status_label.setText(text)
        self.attempt_status_label.setProperty("badge", badge)
        _repolish(self.attempt_status_label)
        self.attempt_status_label.setVisible(True)

    @property
    def attempt_display(self) -> AttemptDisplay | None:
        return self._attempt_display

    def attempt_rows(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._attempt_values.items())

    # ------------------------------------------------------------------
    # Action availability
    # ------------------------------------------------------------------

    def set_generate_enabled(self, enabled: bool) -> None:
        self._generate_intended = bool(enabled)
        self._set_mutating_enabled(self.generate_button, self._generate_intended)

    def set_approve_enabled(self, enabled: bool) -> None:
        self._approve_intended = bool(enabled)
        self._set_mutating_enabled(self.approve_button, self._approve_intended)

    def set_revoke_enabled(self, enabled: bool) -> None:
        self._revoke_intended = bool(enabled)
        self._set_mutating_enabled(self.revoke_button, self._revoke_intended)

    def set_compare_enabled(self, enabled: bool) -> None:
        self._compare_intended = bool(enabled)
        self.compare_button.setEnabled(self._compare_intended)

    def has_override(self) -> bool:
        return self._has_override
