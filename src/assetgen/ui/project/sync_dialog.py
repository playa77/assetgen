"""External folder target connection and explicit previewed synchronization."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError, IntegrityError, SyncConflict
from assetgen.formats.jsonio import read_json
from assetgen.integrations import (
    GENERIC_FOLDER_ADAPTER_ID,
    GenericFolderExporter,
    SyncActionKind,
    SyncPlan,
    SyncReport,
    TargetLink,
    TargetService,
    resolve_target_path,
    target_fingerprint,
)
from assetgen.integrations.exitwound.sync import ExitWoundSynchronizer
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import JobController, MutationGate
from assetgen.ui.theme import ThemeManager

__all__ = ["SyncDialog"]

FingerprintFn = Callable[[Path], str]
FolderChooserFn = Callable[[], Path | str | None]


@dataclass(frozen=True, slots=True)
class _SyncSnapshot:
    integration_bytes: bytes | None
    target_files: Mapping[str, bytes | None]


class SyncDialog(QDialog):
    """Connect a target, preview additive/mirror export, and confirm a sync."""

    busy_changed = Signal(bool)
    sync_completed = Signal(object)
    sync_failed = Signal(str)
    error_occurred = Signal(str)

    def __init__(
        self,
        store: ProjectStore,
        settings: AppSettings,
        job_controller: JobController | None = None,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
        *,
        adapter_id: str | None = None,
        set_id: str | None = None,
        exporter: Any = None,
        target_service: TargetService | None = None,
        folder_chooser: FolderChooserFn | None = None,
        fingerprint: FingerprintFn | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("syncDialog")
        self.setWindowTitle("Export and sync active set")
        self.setModal(False)
        self.setMinimumWidth(680)
        self.store = store
        self.settings = settings
        config = store.load_config()
        self._set_id = set_id if set_id is not None else config.active_set
        self.adapter_options = self._detect_adapter_options(config)
        if adapter_id is None:
            adapter_id = self._default_adapter_id(config)
        elif adapter_id not in self.adapter_options:
            self.adapter_options.append(adapter_id)
        self.adapter_id = adapter_id
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self.mutation_gate = self._gate
        self._owns_jobs = job_controller is None
        self._jobs = (
            job_controller if job_controller is not None else JobController(self)
        )
        self._exporter = (
            exporter if exporter is not None else self._make_exporter(adapter_id)
        )
        self._exitwound_details: dict[str, Any] | None = None
        self._target_service = (
            target_service if target_service is not None else TargetService(settings)
        )
        self._folder_chooser: FolderChooserFn = (
            folder_chooser if folder_chooser is not None else self._default_chooser
        )
        self._fingerprint: FingerprintFn = (
            fingerprint if fingerprint is not None else target_fingerprint
        )

        self._current_link: TargetLink | None = None
        self._plan: SyncPlan | None = None
        self._busy = False
        self._pending_plan: SyncPlan | None = None
        self._pending_snapshot: _SyncSnapshot | None = None
        self._pending_confirmation: Any = None

        self.last_report: SyncReport | None = None
        self.last_error: str | None = None
        self.rollback_status: str = ""
        self.prior_state_preserved: bool | None = None

        self._build_ui()
        self._connect_signals()
        self._refresh_target_from_service(initial=True)
        self._update_controls()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self.heading_label = QLabel("Export / sync active set")
        self.heading_label.setObjectName("syncHeadingLabel")
        font = self.heading_label.font()
        font.setBold(True)
        self.heading_label.setFont(font)
        layout.addWidget(self.heading_label)

        self.set_label = QLabel(f"Set: {self._set_id}")
        self.set_label.setObjectName("syncSetLabel")
        layout.addWidget(self.set_label)

        adapter_row = QHBoxLayout()
        adapter_row.addWidget(QLabel("Export adapter:"))
        self.adapter_selector = QComboBox()
        self.adapter_selector.setObjectName("syncAdapterSelector")
        self.adapter_selector.setAccessibleName("Export adapter")
        labels = {
            GENERIC_FOLDER_ADAPTER_ID: "Generic folder export",
            "exitwound": "Exit Wound repository",
        }
        for option in self.adapter_options:
            self.adapter_selector.addItem(
                labels.get(option, option), option
            )
        index = self.adapter_selector.findData(self.adapter_id)
        if index >= 0:
            self.adapter_selector.setCurrentIndex(index)
        adapter_row.addWidget(self.adapter_selector)
        adapter_row.addStretch(1)
        layout.addLayout(adapter_row)

        target_group = QGroupBox("External target folder")
        target_group.setObjectName("syncTargetGroup")
        target_layout = QVBoxLayout(target_group)
        target_layout.setSpacing(6)
        self.target_status_label = QLabel("No target folder connected.")
        self.target_status_label.setObjectName("syncTargetStatusLabel")
        self.target_status_label.setWordWrap(True)
        self.target_status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        target_layout.addWidget(self.target_status_label)
        target_buttons = QHBoxLayout()
        self.connect_button = QPushButton("Connect target folder")
        self.connect_button.setObjectName("connectTargetButton")
        self.connect_button.setToolTip(
            "Choose an absolute external folder; only application settings store "
            "its path"
        )
        self.disconnect_button = QPushButton("Disconnect target")
        self.disconnect_button.setObjectName("disconnectTargetButton")
        self.disconnect_button.setToolTip(
            "Remove the machine-local target link without touching external files"
        )
        target_buttons.addWidget(self.connect_button)
        target_buttons.addWidget(self.disconnect_button)
        target_buttons.addStretch(1)
        target_layout.addLayout(target_buttons)
        layout.addWidget(target_group)

        mode_row = QHBoxLayout()
        self.mirror_checkbox = QCheckBox(
            "Mirror mode: delete tracked target files missing from the approved set"
        )
        self.mirror_checkbox.setObjectName("syncMirrorCheckbox")
        self.mirror_checkbox.setToolTip(
            "Off by default. Requires an explicit mirror preview and deletion "
            "scope confirmation."
        )
        mode_row.addWidget(self.mirror_checkbox)
        mode_row.addStretch(1)
        layout.addLayout(mode_row)

        self.allow_deletions_checkbox = QCheckBox(
            "Confirm deletion scope for mirror sync"
        )
        self.allow_deletions_checkbox.setObjectName("syncAllowDeletionsCheckbox")
        self.allow_deletions_checkbox.setChecked(False)
        self.allow_deletions_checkbox.setVisible(False)
        layout.addWidget(self.allow_deletions_checkbox)

        preview_buttons = QHBoxLayout()
        self.preview_button = QPushButton("Preview sync")
        self.preview_button.setObjectName("previewSyncButton")
        self.preview_button.setProperty("primary", True)
        self.preview_button.setToolTip(
            "Compute a read-only plan listing every external file action"
        )
        self.confirm_button = QPushButton("Sync active set")
        self.confirm_button.setObjectName("confirmSyncButton")
        self.confirm_button.setToolTip(
            "Apply the previewed plan using its exact plan hash"
        )
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("cancelSyncButton")
        self.cancel_button.setToolTip("Close without writing any files")
        for button in (
            self.connect_button,
            self.disconnect_button,
            self.preview_button,
            self.confirm_button,
            self.cancel_button,
        ):
            button.setAutoDefault(False)
            button.setDefault(False)
        preview_buttons.addWidget(self.preview_button)
        preview_buttons.addWidget(self.confirm_button)
        preview_buttons.addStretch(1)
        preview_buttons.addWidget(self.cancel_button)
        layout.addLayout(preview_buttons)

        preview_heading = QLabel("Sync preview")
        preview_heading.setObjectName("syncPreviewHeadingLabel")
        layout.addWidget(preview_heading)
        self.preview_text = QPlainTextEdit()
        self.preview_text.setObjectName("syncPreviewText")
        self.preview_text.setReadOnly(True)
        self.preview_text.setPlaceholderText(
            "Connect a target folder and preview to review exact actions, "
            "conflicts, missing approvals, and the plan hash."
        )
        self.preview_text.setMinimumHeight(150)
        layout.addWidget(self.preview_text)

        report_heading = QLabel("Committed sync report")
        report_heading.setObjectName("syncReportHeadingLabel")
        layout.addWidget(report_heading)
        self.report_text = QPlainTextEdit()
        self.report_text.setObjectName("syncReportText")
        self.report_text.setReadOnly(True)
        self.report_text.setPlaceholderText(
            "A verified report appears after the background sync commits and "
            "the target and integration records are re-read."
        )
        self.report_text.setMinimumHeight(130)
        layout.addWidget(self.report_text)

        self.error_label = QLabel("")
        self.error_label.setObjectName("syncErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        self.rollback_label = QLabel("")
        self.rollback_label.setObjectName("syncRollbackLabel")
        self.rollback_label.setWordWrap(True)
        self.rollback_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.rollback_label.setStyleSheet(f"color: {tokens['warning']};")
        self.rollback_label.setVisible(False)
        layout.addWidget(self.rollback_label)

        self.status_label = QLabel("")
        self.status_label.setObjectName("syncStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {tokens['text_muted']};")
        layout.addWidget(self.status_label)

        for button in (
            self.connect_button,
            self.disconnect_button,
            self.confirm_button,
        ):
            self._gate.register(button)

    def _connect_signals(self) -> None:
        self._gate.changed.connect(self._update_controls)
        self.connect_button.clicked.connect(
            lambda _checked=False: self.choose_target_folder()
        )
        self.disconnect_button.clicked.connect(
            lambda _checked=False: self.disconnect_target()
        )
        self.mirror_checkbox.toggled.connect(self._on_mirror_toggled)
        self.adapter_selector.currentIndexChanged.connect(
            self._on_adapter_changed
        )
        self.allow_deletions_checkbox.toggled.connect(
            lambda _checked=False: self._update_controls()
        )
        self.preview_button.clicked.connect(
            lambda _checked=False: self.preview_sync()
        )
        self.confirm_button.clicked.connect(
            lambda _checked=False: self.confirm_sync()
        )
        self.cancel_button.clicked.connect(lambda _checked=False: self.cancel())

    def _default_chooser(self) -> Path | str | None:
        selected = QFileDialog.getExistingDirectory(
            self, "Connect target folder"
        )
        return selected if selected else None

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @staticmethod
    def _detect_adapter_options(config: Any) -> list[str]:
        options = [GENERIC_FOLDER_ADAPTER_ID]
        export_adapters = getattr(config, "export_adapters", None)
        if isinstance(export_adapters, Mapping):
            for key, value in export_adapters.items():
                identifiers = []
                if isinstance(key, str):
                    identifiers.append(key)
                if isinstance(value, Mapping):
                    adapter_name = value.get("adapter_id")
                    if isinstance(adapter_name, str):
                        identifiers.append(adapter_name)
                    if value.get("type") == "exitwound":
                        identifiers.append("exitwound")
                if "exitwound" in identifiers and "exitwound" not in options:
                    options.append("exitwound")
        return options

    def _default_adapter_id(self, config: Any) -> str:
        export_adapters = getattr(config, "export_adapters", None)
        if isinstance(export_adapters, Mapping):
            for key, value in export_adapters.items():
                if isinstance(key, str) and key == "exitwound":
                    return "exitwound"
                if isinstance(value, Mapping) and (
                    value.get("adapter_id") == "exitwound"
                    or value.get("type") == "exitwound"
                ):
                    return "exitwound"
        try:
            path = self.store.paths.integration_file(self._set_id)
            if path.is_file() and not path.is_symlink():
                raw = read_json(path)
                if isinstance(raw, Mapping):
                    adapter = raw.get("adapter")
                    if isinstance(adapter, Mapping) and adapter.get("id") == "exitwound":
                        if "exitwound" not in self.adapter_options:
                            self.adapter_options.append("exitwound")
                        return "exitwound"
        except Exception:
            pass
        return GENERIC_FOLDER_ADAPTER_ID

    def _make_exporter(self, adapter_id: str) -> Any:
        if adapter_id == "exitwound":
            return ExitWoundSynchronizer(self.store)
        return GenericFolderExporter(self.store, adapter_id=adapter_id)

    def _on_adapter_changed(self, index: int) -> None:
        if index < 0 or self._busy:
            return
        adapter_id = self.adapter_selector.itemData(index)
        if not isinstance(adapter_id, str) or adapter_id == self.adapter_id:
            return
        self.adapter_id = adapter_id
        self._exporter = self._make_exporter(adapter_id)
        self._current_link = None
        self._invalidate_preview(
            f"Adapter changed to {adapter_id} — connect a target and preview."
        )
        self._refresh_target_from_service(initial=True)
        self._update_controls()

    @property
    def job_controller(self) -> Any:
        return self._jobs

    @property
    def exporter(self) -> Any:
        return self._exporter

    @property
    def target_service(self) -> TargetService:
        return self._target_service

    @property
    def current_link(self) -> TargetLink | None:
        return self._current_link

    @property
    def current_plan(self) -> SyncPlan | None:
        return self._plan

    @property
    def set_id(self) -> str:
        return self._set_id

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def is_running(self) -> bool:
        return self._busy

    def set_active_set(self, set_id: str) -> None:
        if not isinstance(set_id, str) or not set_id.strip():
            raise ValueError("set_id must be a non-empty string")
        if set_id == self._set_id:
            return
        self._set_id = set_id
        self.set_label.setText(f"Set: {self._set_id}")
        self._invalidate_preview(
            "Active set changed — preview again before syncing."
        )

    # ------------------------------------------------------------------
    # Target connection
    # ------------------------------------------------------------------

    def _refresh_target_from_service(self, *, initial: bool = False) -> None:
        try:
            uuid = self.store.load_config().project_uuid
            stored = self._target_service.current(uuid, self.adapter_id)
        except AssetGenError:
            stored = None
        if stored is not None:
            try:
                fp = self._fingerprint(stored.root)
            except (AssetGenError, OSError, ValueError):
                fp = stored.fingerprint
            if fp != stored.fingerprint:
                stored = TargetLink(
                    stored.project_uuid, stored.adapter_id, stored.root, fp
                )
        previous = self._current_link
        self._current_link = stored
        if not initial and previous != stored:
            self._invalidate_preview(
                "Target changed — preview again before syncing."
            )
        self._update_target_label()

    def refresh_target(self) -> None:
        self._refresh_target_from_service(initial=False)
        self._update_controls()

    def _target_is_validated(self, link: TargetLink | None) -> bool:
        if link is None:
            return False
        path = self.store.paths.integration_file(self._set_id)
        if not path.is_file() or path.is_symlink():
            return False
        try:
            raw = read_json(path)
        except AssetGenError:
            return False
        if not isinstance(raw, Mapping):
            return False
        targets = raw.get("targets")
        if not isinstance(targets, Mapping):
            return False
        record = targets.get(link.fingerprint)
        if not isinstance(record, Mapping):
            return False
        return isinstance(record.get("files"), Mapping)

    def _update_target_label(self) -> None:
        link = self._current_link
        if link is None:
            self.target_status_label.setText("No target folder connected.")
            return
        status = (
            "linked and validated"
            if self._target_is_validated(link)
            else "linked — not yet validated by a completed export"
        )
        self.target_status_label.setText(
            f"Target folder: {link.root}\n"
            f"Target fingerprint: {link.fingerprint}\n"
            f"Target status: {status}"
        )

    def choose_target_folder(self) -> TargetLink | None:
        if self._busy:
            self._show_error("A sync is already running.")
            return None
        if self._gate.read_only:
            self._show_error(
                "Project is read-only; target connection changes are disabled."
            )
            return None
        selected = self._folder_chooser()
        if selected is None or str(selected) == "":
            return None
        return self.connect_target(selected)

    def connect_target(self, root: Path | str | None = None) -> TargetLink | None:
        if self._busy:
            self._show_error("A sync is already running.")
            return None
        if self._gate.read_only:
            self._show_error(
                "Project is read-only; target connection changes are disabled."
            )
            return None
        if root is None:
            return self.choose_target_folder()
        try:
            root_path = Path(root).expanduser()
            fp = self._fingerprint(root_path)
            uuid = self.store.load_config().project_uuid
            link = self._target_service.connect(
                uuid, self.adapter_id, root_path, fp
            )
        except (AssetGenError, OSError, ValueError) as exc:
            self._show_error(str(exc))
            return None
        self._current_link = link
        self._invalidate_preview()
        self._clear_error()
        self._update_target_label()
        self._show_status(f"Connected target folder: {link.root}")
        self._update_controls()
        return link

    def disconnect_target(self) -> bool:
        if self._busy:
            self._show_error("A sync is already running.")
            return False
        if self._gate.read_only:
            self._show_error(
                "Project is read-only; target connection changes are disabled."
            )
            return False
        link = self._current_link
        if link is None:
            self._show_status("No target folder connected.")
            return False
        try:
            uuid = self.store.load_config().project_uuid
            disconnected = self._target_service.disconnect(uuid, self.adapter_id)
        except AssetGenError as exc:
            self._show_error(str(exc))
            return False
        self._current_link = None
        self._invalidate_preview()
        self._clear_error()
        self._update_target_label()
        self._show_status(
            "Target disconnected. External files were not changed."
        )
        self._update_controls()
        return bool(disconnected)

    # ------------------------------------------------------------------
    # Preview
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

    def _clear_allow_deletions(self) -> None:
        self.allow_deletions_checkbox.blockSignals(True)
        try:
            self.allow_deletions_checkbox.setChecked(False)
            self.allow_deletions_checkbox.setVisible(False)
            self.allow_deletions_checkbox.setText(
                "Confirm deletion scope for mirror sync"
            )
        finally:
            self.allow_deletions_checkbox.blockSignals(False)

    def _invalidate_preview(self, message: str | None = None) -> None:
        self._plan = None
        self._pending_plan = None
        self._pending_snapshot = None
        self._pending_confirmation = None
        self._exitwound_details = None
        self._clear_allow_deletions()
        self._clear_error()
        if message:
            self.preview_text.setPlainText(message)
            self.status_label.setText(message)
        else:
            self.preview_text.clear()
        self._update_controls()

    def _on_mirror_toggled(self, checked: bool) -> None:
        if self._plan is not None and bool(self._plan.mirror) != bool(checked):
            self._invalidate_preview(
                "Mirror mode changed — preview again before syncing."
            )
            return
        self._update_controls()

    @staticmethod
    def _counts_text(actions: tuple[Any, ...]) -> str:
        counts = {"create": 0, "update": 0, "retain": 0, "delete": 0}
        for action in actions:
            counts[action.kind.value] = counts.get(action.kind.value, 0) + 1
        return (
            f"create {counts['create']} · update {counts['update']} · "
            f"retain {counts['retain']} · delete {counts['delete']}"
        )

    def _render_preview(self, plan: SyncPlan) -> None:
        lines = [
            "Sync plan preview",
            f"Set: {plan.set_id}",
            f"Adapter: {plan.target.adapter_id}",
            f"Target: {plan.target.root}",
            f"Target fingerprint: {plan.target.fingerprint}",
            (
                "Target status: linked and validated"
                if plan.target_validated
                else "Target status: linked — not yet validated"
            ),
            (
                "Mode: mirror (tracked target files missing from approved set "
                "are deleted)"
                if plan.mirror
                else "Mode: additive (create/update/retain only)"
            ),
            f"Plan hash: {plan.plan_hash}",
            "",
            f"Actions: {self._counts_text(plan.actions)}",
        ]
        for action in plan.actions:
            lines.append(f"  {action.kind.value} {action.destination}")
        if not plan.actions:
            lines.append("  (no file actions)")
        missing = (
            ", ".join(plan.missing_approvals)
            if plan.missing_approvals
            else "none"
        )
        lines.append(
            f"Missing approvals ({len(plan.missing_approvals)}): {missing}"
        )
        if plan.conflicts:
            lines.append(f"Conflicts ({len(plan.conflicts)}):")
            for conflict in plan.conflicts:
                lines.append(
                    f"  {conflict.destination}: {conflict.reason}"
                )
        else:
            lines.append("Conflicts (0): none")
        if isinstance(self._exporter, ExitWoundSynchronizer):
            self._append_exitwound_preview(lines)
        self.preview_text.setPlainText("\n".join(lines))

    def _append_exitwound_preview(self, lines: list[str]) -> None:
        lines.append("Exit Wound synchronization plan details:")
        details = self._exitwound_details
        if not isinstance(details, dict):
            lines.append("  Exit Wound register/figure details unavailable.")
            return
        registers = details.get("registers")
        if isinstance(registers, dict):
            lines.append("  Registers:")
            for rel, info in sorted(registers.items()):
                if isinstance(info, dict):
                    lines.append(
                        f"    {rel}: {info.get('action', 'absent')} "
                        f"({info.get('entry_count', 0)} entries)"
                    )
        figures = details.get("figures")
        if isinstance(figures, dict):
            if figures:
                lines.append("  Figure measurements:")
                for asset_id, figure in sorted(figures.items()):
                    if isinstance(figure, dict):
                        rendered = ", ".join(
                            f"{key}={value}"
                            for key, value in sorted(figure.items())
                        )
                        lines.append(f"    {asset_id}: {rendered}")
            else:
                lines.append("  Figure measurements: none")
        sources = details.get("source_destinations")
        if isinstance(sources, dict) and sources:
            lines.append("  Source provenance targets:")
            for destination, source_path in sorted(sources.items()):
                lines.append(f"    {destination} <- {source_path}")

    def preview_sync(self) -> SyncPlan | None:
        if self._busy:
            self._show_error("A sync is already running.")
            return None
        link = self._current_link
        if link is None:
            self._show_error(
                "Connect a target folder before previewing a sync."
            )
            return None
        mirror = bool(self.mirror_checkbox.isChecked())
        try:
            if isinstance(self._exporter, ExitWoundSynchronizer):
                plan = self._exporter.preview(
                    self._set_id, link, mirror_incomplete=mirror
                )
            else:
                plan = self._exporter.preview(self._set_id, link, mirror=mirror)
        except AssetGenError as exc:
            self._plan = None
            self._pending_plan = None
            self._clear_allow_deletions()
            self.preview_text.clear()
            self._show_error(str(exc))
            self._update_controls()
            return None
        self._exitwound_details = None
        if isinstance(self._exporter, ExitWoundSynchronizer):
            try:
                self._exitwound_details = self._exporter.plan_details(plan)
            except AssetGenError as exc:
                self._exitwound_details = {
                    "registers": {},
                    "figures": {},
                    "details_error": str(exc),
                }
        self._plan = plan
        self.last_error = None
        self.rollback_status = ""
        self.prior_state_preserved = None
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.rollback_label.clear()
        self.rollback_label.setVisible(False)
        self._render_preview(plan)
        if plan.mirror:
            deletion_count = len(plan.deletions)
            self.allow_deletions_checkbox.blockSignals(True)
            try:
                self.allow_deletions_checkbox.setChecked(False)
                self.allow_deletions_checkbox.setVisible(True)
                self.allow_deletions_checkbox.setText(
                    "Confirm deletion scope: delete "
                    f"{deletion_count} tracked target file(s) absent from the "
                    "approved set"
                )
            finally:
                self.allow_deletions_checkbox.blockSignals(False)
        else:
            self._clear_allow_deletions()
        self._show_status(
            "Preview ready — review the exact actions and confirm explicitly."
        )
        self._update_controls()
        return plan

    # ------------------------------------------------------------------
    # Confirmation / background apply
    # ------------------------------------------------------------------

    def _capture_snapshot(self, plan: SyncPlan) -> _SyncSnapshot:
        integration_path = self.store.paths.integration_file(plan.set_id)
        integration_bytes: bytes | None = None
        if integration_path.is_symlink():
            raise IntegrityError(
                f"integration records {integration_path} must not be a symlink"
            )
        if integration_path.is_file():
            try:
                integration_bytes = integration_path.read_bytes()
            except OSError as exc:
                raise IntegrityError(
                    f"cannot read integration records {integration_path}: {exc}"
                ) from exc
        elif integration_path.exists():
            raise IntegrityError(
                f"integration records {integration_path} is not a file"
            )
        files: dict[str, bytes | None] = {}
        for action in plan.actions:
            path = resolve_target_path(plan.target.root, action.destination)
            if path.is_symlink():
                raise SyncConflict(
                    f"target path {action.destination!r} is a symlink"
                )
            if path.exists():
                if not path.is_file():
                    raise SyncConflict(
                        f"target path {action.destination!r} is not a regular file"
                    )
                try:
                    files[action.destination] = path.read_bytes()
                except OSError as exc:
                    raise SyncConflict(
                        f"cannot read target file {action.destination!r}: {exc}"
                    ) from exc
            else:
                files[action.destination] = None
        return _SyncSnapshot(
            integration_bytes=integration_bytes, target_files=files
        )

    def _state_matches_snapshot(
        self, snapshot: _SyncSnapshot, plan: SyncPlan
    ) -> bool:
        try:
            integration_path = self.store.paths.integration_file(plan.set_id)
            if snapshot.integration_bytes is None:
                if integration_path.exists() or integration_path.is_symlink():
                    return False
            else:
                if (
                    integration_path.is_symlink()
                    or not integration_path.is_file()
                    or integration_path.read_bytes() != snapshot.integration_bytes
                ):
                    return False
            for destination, prior in snapshot.target_files.items():
                path = resolve_target_path(plan.target.root, destination)
                if prior is None:
                    if path.exists() or path.is_symlink():
                        return False
                else:
                    if (
                        path.is_symlink()
                        or not path.is_file()
                        or path.read_bytes() != prior
                    ):
                        return False
            return True
        except Exception:
            return False

    def confirm_sync(self) -> bool:
        if self._busy:
            self._show_error("A sync is already running.")
            return False
        if self._gate.read_only:
            self._show_error(
                "Project is read-only; sync confirmation is disabled."
            )
            return False
        plan = self._plan
        if plan is None:
            self._show_error("Preview a sync plan before confirming.")
            return False
        if plan.conflicts:
            self._show_error(
                "Cannot sync with external conflicts: "
                + "; ".join(str(conflict) for conflict in plan.conflicts)
            )
            return False
        if plan.mirror and not self.allow_deletions_checkbox.isChecked():
            self._show_error(
                "Mirror sync requires explicit deletion scope confirmation."
            )
            return False
        allow_deletions = (
            bool(self.allow_deletions_checkbox.isChecked())
            if plan.mirror
            else False
        )
        try:
            confirmation = plan.confirm(allow_deletions=allow_deletions)
        except AssetGenError as exc:
            self._show_error(str(exc))
            return False
        try:
            snapshot = self._capture_snapshot(plan)
        except (AssetGenError, OSError) as exc:
            self._show_error(str(exc))
            return False

        self._pending_plan = plan
        self._pending_snapshot = snapshot
        self._pending_confirmation = confirmation
        self.last_report = None
        self.last_error = None
        self.rollback_status = ""
        self.prior_state_preserved = None
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.rollback_label.clear()
        self.rollback_label.setVisible(False)
        self.report_text.clear()
        self._show_status("Sync running…")
        self._set_busy(True)

        exporter = self._exporter

        def work() -> Any:
            return exporter.apply(plan, confirmation)

        def on_success(result: Any) -> None:
            self._on_sync_success(result)

        def on_failure(exc: BaseException) -> None:
            self._on_sync_failure(exc)

        try:
            self._jobs.submit(work, on_success, on_failure)
        except Exception as exc:  # noqa: BLE001 - terminal UI failure path
            self._on_sync_failure(exc)
            return False
        return True

    def _verify_committed(
        self, result: Any, plan: SyncPlan, confirmation: Any
    ) -> SyncReport:
        if not isinstance(result, SyncReport):
            raise RuntimeError("Sync worker returned no valid SyncReport.")
        if result.plan_hash != plan.plan_hash:
            raise RuntimeError(
                "Committed sync report plan hash does not match the confirmed plan."
            )
        if (
            result.set_id != plan.set_id
            or result.adapter_id != plan.target.adapter_id
            or result.target_fingerprint != plan.target.fingerprint
        ):
            raise RuntimeError(
                "Committed sync report target identity does not match the target."
            )
        if result.mirror != plan.mirror:
            raise RuntimeError(
                "Committed sync report mirror mode does not match the plan."
            )
        if result.actions != plan.actions:
            raise RuntimeError(
                "Committed sync report actions do not match the confirmed plan."
            )
        if result.conflicts:
            raise RuntimeError("Committed sync report lists unresolved conflicts.")
        if not result.target_validated:
            raise RuntimeError("Committed sync report is not marked validated.")
        integration_path = self.store.paths.integration_file(plan.set_id)
        if integration_path.is_symlink() or not integration_path.is_file():
            raise RuntimeError(
                "Committed integration records are missing from the project."
            )
        raw = read_json(integration_path)
        if not isinstance(raw, Mapping):
            raise RuntimeError(
                "Committed integration records are not a JSON object."
            )
        targets = raw.get("targets")
        if not isinstance(targets, Mapping):
            raise RuntimeError(
                "Committed integration records have no targets mapping."
            )
        record = targets.get(plan.target.fingerprint)
        if not isinstance(record, Mapping):
            raise RuntimeError(
                "Committed integration records are missing the confirmed target "
                "fingerprint."
            )
        if record.get("last_plan_hash") != plan.plan_hash:
            raise RuntimeError(
                "Committed integration records do not match the sync plan hash."
            )
        files = record.get("files")
        if not isinstance(files, Mapping):
            raise RuntimeError(
                "Committed integration records have no files mapping."
            )
        for action in plan.actions:
            if action.kind is SyncActionKind.DELETE:
                if action.destination in files:
                    raise RuntimeError(
                        f"Deleted target file {action.destination!r} remains "
                        "tracked in integration records."
                    )
                target_path = resolve_target_path(
                    plan.target.root, action.destination
                )
                if target_path.exists() or target_path.is_symlink():
                    raise RuntimeError(
                        f"Deleted target file {action.destination!r} still exists."
                    )
                continue
            entry = files.get(action.destination)
            if not isinstance(entry, Mapping):
                raise RuntimeError(
                    f"Committed integration records are missing "
                    f"{action.destination!r}."
                )
            if entry.get("sha256") != action.target_sha256:
                raise RuntimeError(
                    f"Committed integration hash for {action.destination!r} "
                    "does not match the plan."
                )
            target_path = resolve_target_path(
                plan.target.root, action.destination
            )
            if target_path.is_symlink() or not target_path.is_file():
                raise RuntimeError(
                    f"Committed target file {action.destination!r} is missing."
                )
            try:
                digest = hashlib.sha256(target_path.read_bytes()).hexdigest()
            except OSError as exc:
                raise RuntimeError(
                    f"Cannot verify committed target file "
                    f"{action.destination!r}: {exc}"
                ) from exc
            if digest != action.target_sha256:
                raise RuntimeError(
                    f"Committed target file {action.destination!r} does not "
                    "match the planned hash."
                )
        return result

    def _render_report(self, report: SyncReport, plan: SyncPlan) -> None:
        lines = [
            "Committed sync report",
            f"Set: {report.set_id}",
            f"Target: {plan.target.root}",
            f"Target fingerprint: {report.target_fingerprint}",
            f"Plan hash: {report.plan_hash}",
            f"Mirror: {'yes' if report.mirror else 'no'}",
            f"Timestamp: {report.timestamp}",
            f"Counts: {self._counts_text(report.actions)}",
        ]
        for action in report.actions:
            lines.append(f"  {action.kind.value} {action.destination}")
        missing = (
            ", ".join(report.missing_approvals)
            if report.missing_approvals
            else "none"
        )
        lines.append(
            f"Missing approvals ({len(report.missing_approvals)}): {missing}"
        )
        lines.append(
            "Verified committed target files and integration records."
        )
        self.report_text.setPlainText("\n".join(lines))

    def _on_sync_success(self, result: Any) -> None:
        plan = self._pending_plan
        snapshot = self._pending_snapshot
        confirmation = self._pending_confirmation
        self._pending_plan = None
        self._pending_snapshot = None
        self._pending_confirmation = None
        if plan is None or snapshot is None:
            self._fail_sync(
                RuntimeError("Sync completed without a pending plan."),
                plan=plan,
                snapshot=None,
            )
            return
        try:
            report = self._verify_committed(result, plan, confirmation)
        except Exception as exc:  # noqa: BLE001 - verification failure path
            self._fail_sync(exc, plan=plan, snapshot=snapshot)
            return
        self._busy = False
        self._plan = None
        self._clear_allow_deletions()
        self.rollback_status = ""
        self.prior_state_preserved = None
        self.last_error = None
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.rollback_label.clear()
        self.rollback_label.setVisible(False)
        self.last_report = report
        self._render_report(report, plan)
        self._update_target_label()
        self._show_status(
            f"Sync committed: {self._counts_text(report.actions)}"
        )
        self._update_controls()
        self.busy_changed.emit(False)
        self.sync_completed.emit(report)

    def _on_sync_failure(self, exc: BaseException) -> None:
        plan = self._pending_plan or self._plan
        snapshot = self._pending_snapshot
        self._pending_plan = None
        self._pending_snapshot = None
        self._pending_confirmation = None
        self._fail_sync(exc, plan=plan, snapshot=snapshot)

    def _fail_sync(
        self,
        exc: BaseException,
        *,
        plan: SyncPlan | None,
        snapshot: _SyncSnapshot | None,
    ) -> None:
        message = str(exc) or exc.__class__.__name__
        self._busy = False
        self.last_report = None
        self.last_error = message
        self.error_label.setText(f"Sync failed: {message}")
        self.error_label.setVisible(True)
        self.error_occurred.emit(message)
        if plan is not None and snapshot is not None:
            preserved = self._state_matches_snapshot(snapshot, plan)
        else:
            preserved = False
        self.prior_state_preserved = preserved
        if plan is None:
            self.rollback_status = (
                "Rollback status unavailable: no pending sync plan was found."
            )
        elif preserved:
            self.rollback_status = (
                "Rollback verified: previous target files and integration "
                "records are preserved; no partial writes remain."
            )
        else:
            self.rollback_status = (
                "Rollback warning: target or integration state differs from "
                "the previous state; inspect the target folder."
            )
        self.rollback_label.setText(self.rollback_status)
        self.rollback_label.setVisible(True)
        self.report_text.clear()
        self._show_status(f"Sync failed: {message}")
        self._update_target_label()
        self._update_controls()
        self.busy_changed.emit(False)
        self.sync_failed.emit(message)

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self._update_controls()
        self.busy_changed.emit(self._busy)

    def _update_controls(self) -> None:
        busy = self._busy
        link = self._current_link
        plan = self._plan
        allow_checked = self.allow_deletions_checkbox.isChecked()
        confirm_enabled = (
            not busy
            and plan is not None
            and not plan.conflicts
            and (not plan.mirror or allow_checked)
        )
        self._gate.set_writable_enabled(self.connect_button, not busy)
        self._gate.set_writable_enabled(
            self.disconnect_button, link is not None and not busy
        )
        self._gate.set_writable_enabled(
            self.confirm_button, confirm_enabled
        )
        self.connect_button.setText(
            "Reconnect target folder"
            if link is not None
            else "Connect target folder"
        )
        self.preview_button.setEnabled(link is not None and not busy)
        self.adapter_selector.setEnabled(not busy)
        self.mirror_checkbox.setEnabled(not busy)
        self.allow_deletions_checkbox.setEnabled(not busy)
        self.cancel_button.setEnabled(not busy)

    # ------------------------------------------------------------------
    # Cancel
    # ------------------------------------------------------------------

    def cancel(self) -> None:
        if self._busy:
            return
        self._invalidate_preview("Cancelled — no files were written.")
        self.reject()
