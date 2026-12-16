"""Review workspace: queue table, attempt inspection, approval, and history.

The review UI consumes :class:`ApprovalService` for every mutation and always
refreshes its models from the committed project store afterwards.  It reuses
the production :class:`AttemptViewer` for inspection only and exposes no
generation actions.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from assetgen.approval import ApprovalService
from assetgen.domain.approval import Approval, SecondReviewAssignment
from assetgen.domain.attempts import AttemptRecord
from assetgen.domain.errors import AssetGenError
from assetgen.domain.project import AssetState, AssetStatus, Event
from assetgen.generation.service import AttemptRecorder
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.ui.controllers import MutationGate
from assetgen.ui.production.viewer import AttemptViewer
from assetgen.ui.review.history import MISSING_VALUE, ReviewHistoryModel
from assetgen.ui.theme import ThemeManager

__all__ = [
    "FILTER_ALL",
    "FILTER_ASSIGNED_REVIEWER",
    "FILTER_AWAITING_REVIEW",
    "FILTER_COMPLETED_REVIEW",
    "FILTER_LABELS",
    "FILTER_SPECIFICATION_CHANGED",
    "QUEUE_COLUMNS",
    "QUEUE_COLUMN_APPROVAL_STATE",
    "QUEUE_COLUMN_ASSET_ID",
    "QUEUE_COLUMN_ASSIGNED_REVIEWER",
    "QUEUE_COLUMN_CURRENT_APPROVAL",
    "QUEUE_COLUMN_REVIEW_STATUS",
    "QUEUE_COLUMN_SPECIFICATION_CHANGED",
    "QUEUE_COLUMN_TITLE",
    "ReviewQueueModel",
    "ReviewQueueRow",
    "ReviewWorkspace",
    "build_queue_rows",
]

FILTER_ALL = "all"
FILTER_ASSIGNED_REVIEWER = "assigned_reviewer"
FILTER_AWAITING_REVIEW = "awaiting_review"
FILTER_SPECIFICATION_CHANGED = "specification_changed"
FILTER_COMPLETED_REVIEW = "completed_review"
VALID_FILTERS: frozenset[str] = frozenset(
    {
        FILTER_ALL,
        FILTER_ASSIGNED_REVIEWER,
        FILTER_AWAITING_REVIEW,
        FILTER_SPECIFICATION_CHANGED,
        FILTER_COMPLETED_REVIEW,
    }
)
FILTER_LABELS: tuple[tuple[str, str], ...] = (
    ("All", FILTER_ALL),
    ("Assigned reviewer", FILTER_ASSIGNED_REVIEWER),
    ("Awaiting review", FILTER_AWAITING_REVIEW),
    ("Specification changed", FILTER_SPECIFICATION_CHANGED),
    ("Completed review", FILTER_COMPLETED_REVIEW),
)

QUEUE_COLUMN_ASSET_ID = 0
QUEUE_COLUMN_TITLE = 1
QUEUE_COLUMN_APPROVAL_STATE = 2
QUEUE_COLUMN_ASSIGNED_REVIEWER = 3
QUEUE_COLUMN_SPECIFICATION_CHANGED = 4
QUEUE_COLUMN_CURRENT_APPROVAL = 5
QUEUE_COLUMN_REVIEW_STATUS = 6

QUEUE_COLUMNS: tuple[str, ...] = (
    "Asset ID",
    "Title",
    "Approval state",
    "Assigned reviewer",
    "Specification changed",
    "Current approval",
    "Review status",
)

SPECIFICATION_CHANGED_MARKER = "Specification changed"
REVIEWER_REQUIRED_MESSAGE = "Reviewer name is required."


def _asset_titles(store: ProjectStore) -> dict[str, str]:
    try:
        return {asset.id: asset.title for asset in InventoryService(store).assets()}
    except AssetGenError:
        return {}


def _completed_review_events(
    store: ProjectStore, set_id: str
) -> dict[str, Event]:
    completed: dict[str, Event] = {}
    for event in store.events.read():
        if event.type != "approval.granted":
            continue
        payload = event.payload
        if not isinstance(payload, Mapping):
            continue
        if payload.get("set_id") != set_id:
            continue
        asset_id = payload.get("asset_id")
        if not isinstance(asset_id, str) or asset_id == "":
            continue
        reviewer = event.reviewer
        if reviewer is None:
            reviewer = payload.get("reviewer")
        if not isinstance(reviewer, str) or reviewer.strip() == "":
            continue
        completed[asset_id] = event
    return completed


def _completed_details(event: Event) -> tuple[str | None, int | None, str | None]:
    payload = event.payload if isinstance(event.payload, Mapping) else {}
    reviewer = event.reviewer
    if reviewer is None:
        reviewer = payload.get("reviewer")
    if not isinstance(reviewer, str) or reviewer.strip() == "":
        reviewer = None
    attempt_raw = payload.get("attempt_number")
    attempt = (
        attempt_raw
        if isinstance(attempt_raw, int)
        and not isinstance(attempt_raw, bool)
        and attempt_raw > 0
        else None
    )
    return reviewer, attempt, event.timestamp


@dataclass(frozen=True, slots=True)
class ReviewQueueRow:
    """One asset's current review/approval status in the queue."""

    set_id: str
    asset_id: str
    title: str
    status: AssetStatus
    approval: Approval | None
    review_assignment: SecondReviewAssignment | None
    specification_changed: bool
    completed_review: bool = False
    completed_reviewer: str | None = None
    completed_attempt_number: int | None = None
    completed_timestamp: str | None = None

    @property
    def approval_state_text(self) -> str:
        return "Approved" if self.status is AssetStatus.APPROVED else "Pending"

    @property
    def assigned_reviewer(self) -> str | None:
        if self.review_assignment is None:
            return None
        return self.review_assignment.reviewer

    @property
    def is_awaiting_review(self) -> bool:
        return self.review_assignment is not None

    @property
    def approval_retained(self) -> bool:
        return self.approval is not None and self.review_assignment is not None

    @property
    def approval_attempt_number(self) -> int | None:
        if self.approval is not None:
            return self.approval.attempt_number
        if self.completed_review:
            return self.completed_attempt_number
        return None

    @property
    def approval_reviewer(self) -> str | None:
        if self.approval is not None:
            return self.approval.reviewer
        if self.completed_review:
            return self.completed_reviewer
        return None

    @property
    def specification_changed_marker(self) -> str:
        return SPECIFICATION_CHANGED_MARKER if self.specification_changed else MISSING_VALUE

    @property
    def current_approval_text(self) -> str:
        if self.approval is not None:
            prefix = "Retained current approval — " if self.approval_retained else ""
            reviewer = self.approval.reviewer or MISSING_VALUE
            return f"{prefix}Attempt {self.approval.attempt_number} · reviewer {reviewer}"
        if self.completed_review and self.completed_attempt_number is not None:
            reviewer = self.completed_reviewer or MISSING_VALUE
            return f"Attempt {self.completed_attempt_number} · reviewer {reviewer}"
        return MISSING_VALUE

    @property
    def review_status_text(self) -> str:
        terms: list[str] = []
        if self.completed_review:
            terms.append("Completed review")
        if self.review_assignment is not None:
            terms.append("Awaiting review")
        if self.specification_changed:
            terms.append(SPECIFICATION_CHANGED_MARKER)
        if terms:
            return " · ".join(terms)
        if self.approval is not None and self.approval.reviewer:
            return "Completed review"
        if self.approval is not None:
            return "Approved"
        return "No review requested"

    def cell_text(self, column: int) -> str:
        if column == QUEUE_COLUMN_ASSET_ID:
            return self.asset_id
        if column == QUEUE_COLUMN_TITLE:
            return self.title or MISSING_VALUE
        if column == QUEUE_COLUMN_APPROVAL_STATE:
            return self.approval_state_text
        if column == QUEUE_COLUMN_ASSIGNED_REVIEWER:
            return self.assigned_reviewer or MISSING_VALUE
        if column == QUEUE_COLUMN_SPECIFICATION_CHANGED:
            return self.specification_changed_marker
        if column == QUEUE_COLUMN_CURRENT_APPROVAL:
            return self.current_approval_text
        if column == QUEUE_COLUMN_REVIEW_STATUS:
            return self.review_status_text
        return MISSING_VALUE


def build_queue_rows(store: ProjectStore, set_id: str) -> tuple[ReviewQueueRow, ...]:
    """Build queue rows from the review service plus committed completion state."""

    titles = _asset_titles(store)
    service = ApprovalService(store)
    reports = service.review_queue(set_id)
    state = store.load_state(set_id)
    completed_events = _completed_review_events(store, set_id)
    completed_ids = set(completed_events)
    for asset_id, asset_state in state.assets.items():
        if asset_state.approval is not None and asset_state.approval.reviewer:
            completed_ids.add(asset_id)

    rows: dict[str, ReviewQueueRow] = {}
    for report in reports:
        approval = report.approval
        completed_reviewer: str | None = None
        completed_attempt: int | None = None
        completed_timestamp: str | None = None
        if approval is not None and approval.reviewer:
            completed_reviewer = approval.reviewer
            completed_attempt = approval.attempt_number
            completed_timestamp = approval.timestamp
        elif report.asset_id in completed_events:
            completed_reviewer, completed_attempt, completed_timestamp = (
                _completed_details(completed_events[report.asset_id])
            )
        elif report.asset_id in completed_ids:
            asset_state = state.asset_state(report.asset_id)
            if asset_state.approval is not None and asset_state.approval.reviewer:
                completed_reviewer = asset_state.approval.reviewer
                completed_attempt = asset_state.approval.attempt_number
                completed_timestamp = asset_state.approval.timestamp
        rows[report.asset_id] = ReviewQueueRow(
            set_id=set_id,
            asset_id=report.asset_id,
            title=titles.get(report.asset_id, report.asset_id),
            status=report.status,
            approval=approval,
            review_assignment=report.review_assignment,
            specification_changed=report.specification_changed,
            completed_review=report.asset_id in completed_ids,
            completed_reviewer=completed_reviewer,
            completed_attempt_number=completed_attempt,
            completed_timestamp=completed_timestamp,
        )

    for asset_id in sorted(completed_ids):
        if asset_id in rows:
            continue
        asset_state = state.asset_state(asset_id)
        approval = (
            Approval.from_asset_approval(set_id, asset_id, asset_state.approval)
            if asset_state.approval is not None
            else None
        )
        assignment = (
            SecondReviewAssignment.from_review_assignment(
                set_id, asset_id, asset_state.review_assignment
            )
            if asset_state.review_assignment is not None
            else None
        )
        completed_reviewer: str | None = None
        completed_attempt: int | None = None
        completed_timestamp: str | None = None
        if approval is not None and approval.reviewer:
            completed_reviewer = approval.reviewer
            completed_attempt = approval.attempt_number
            completed_timestamp = approval.timestamp
        elif asset_id in completed_events:
            completed_reviewer, completed_attempt, completed_timestamp = (
                _completed_details(completed_events[asset_id])
            )
        rows[asset_id] = ReviewQueueRow(
            set_id=set_id,
            asset_id=asset_id,
            title=titles.get(asset_id, asset_id),
            status=asset_state.status,
            approval=approval,
            review_assignment=assignment,
            specification_changed=asset_state.specification_changed,
            completed_review=True,
            completed_reviewer=completed_reviewer,
            completed_attempt_number=completed_attempt,
            completed_timestamp=completed_timestamp,
        )

    return tuple(rows[asset_id] for asset_id in sorted(rows))


class ReviewQueueModel(QAbstractTableModel):
    """Table model for the review queue with committed-state filters/sorting."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._store: ProjectStore | None = None
        self._set_id: str | None = None
        self._base_rows: tuple[ReviewQueueRow, ...] = ()
        self._rows: tuple[ReviewQueueRow, ...] = ()
        self._filter_mode = FILTER_ALL
        self._reviewer_filter = ""
        self._sort_column = -1
        self._sort_order = Qt.SortOrder.AscendingOrder

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def set_id(self) -> str | None:
        return self._set_id

    @property
    def filter_mode(self) -> str:
        return self._filter_mode

    @property
    def reviewer_filter(self) -> str:
        return self._reviewer_filter

    def load(self, store: ProjectStore, set_id: str) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("ReviewQueueModel requires a ProjectStore")
        self._store = store
        self._set_id = set_id
        self.refresh()

    def refresh(self) -> None:
        """Rebuild all rows from committed store state and events."""

        if self._store is None or self._set_id is None:
            return
        self._base_rows = build_queue_rows(self._store, self._set_id)
        self._apply_view()

    reload = refresh

    def set_filter_mode(self, mode: str) -> None:
        normalized = mode if isinstance(mode, str) and mode in VALID_FILTERS else FILTER_ALL
        if normalized == self._filter_mode:
            return
        self._filter_mode = normalized
        self._apply_view()

    def set_reviewer_filter(self, reviewer: str) -> None:
        normalized = reviewer if isinstance(reviewer, str) else ""
        if normalized == self._reviewer_filter:
            return
        self._reviewer_filter = normalized
        self._apply_view()

    def _reviewer_matches(self, value: str | None, wanted: str) -> bool:
        if not value:
            return False
        return value.strip().casefold() == wanted

    def _filtered_rows(self) -> tuple[ReviewQueueRow, ...]:
        mode = self._filter_mode
        rows = list(self._base_rows)
        if mode == FILTER_COMPLETED_REVIEW:
            rows = [row for row in rows if row.completed_review]
        elif mode == FILTER_ASSIGNED_REVIEWER:
            rows = [row for row in rows if row.is_awaiting_review]
        elif mode == FILTER_AWAITING_REVIEW:
            rows = [row for row in rows if row.is_awaiting_review]
        elif mode == FILTER_SPECIFICATION_CHANGED:
            rows = [row for row in rows if row.specification_changed]

        wanted = self._reviewer_filter.strip().casefold()
        if wanted:
            if mode in (FILTER_ASSIGNED_REVIEWER, FILTER_AWAITING_REVIEW):
                rows = [
                    row
                    for row in rows
                    if self._reviewer_matches(row.assigned_reviewer, wanted)
                ]
            elif mode == FILTER_COMPLETED_REVIEW:
                rows = [
                    row
                    for row in rows
                    if self._reviewer_matches(row.completed_reviewer, wanted)
                    or self._reviewer_matches(row.approval_reviewer, wanted)
                ]
            else:
                rows = [
                    row
                    for row in rows
                    if self._reviewer_matches(row.assigned_reviewer, wanted)
                    or self._reviewer_matches(row.approval_reviewer, wanted)
                    or self._reviewer_matches(row.completed_reviewer, wanted)
                ]
        return tuple(rows)

    def _apply_view(self) -> None:
        rows = self._filtered_rows()
        if 0 <= self._sort_column < len(QUEUE_COLUMNS):
            reverse = self._sort_order == Qt.SortOrder.DescendingOrder
            rows = tuple(
                sorted(
                    rows,
                    key=lambda row: row.cell_text(self._sort_column).casefold(),
                    reverse=reverse,
                )
            )
        self.beginResetModel()
        self._rows = rows
        self.endResetModel()

    def rows(self) -> tuple[ReviewQueueRow, ...]:
        return self._rows

    def base_rows(self) -> tuple[ReviewQueueRow, ...]:
        return self._base_rows

    def row_at(self, row: int) -> ReviewQueueRow:
        if row < 0 or row >= len(self._rows):
            raise IndexError(row)
        return self._rows[row]

    def row_for_asset(self, asset_id: str) -> ReviewQueueRow | None:
        for row in self._rows:
            if row.asset_id == asset_id:
                return row
        return None

    def row_index_for_asset(self, asset_id: str) -> int:
        for index, row in enumerate(self._rows):
            if row.asset_id == asset_id:
                return index
        return -1

    def index_for_asset(self, asset_id: str) -> QModelIndex:
        row = self.row_index_for_asset(asset_id)
        if row < 0:
            return QModelIndex()
        return self.index(row, 0)

    def rowCount(self, parent: Any = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._rows)

    def columnCount(self, parent: Any = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(QUEUE_COLUMNS)

    def data(self, index: Any, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row_index = index.row()
        column = index.column()
        if row_index < 0 or row_index >= len(self._rows):
            return None
        if column < 0 or column >= len(QUEUE_COLUMNS):
            return None
        row = self._rows[row_index]
        if role == Qt.ItemDataRole.DisplayRole:
            return row.cell_text(column)
        if role == Qt.ItemDataRole.ToolTipRole:
            return row.cell_text(column)
        if role == Qt.ItemDataRole.UserRole:
            return row
        return None

    def headerData(  # noqa: N802
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(QUEUE_COLUMNS):
                return QUEUE_COLUMNS[section]
            return None
        return str(section + 1)

    def sort(
        self,
        column: int,
        order: Qt.SortOrder = Qt.SortOrder.AscendingOrder,
    ) -> None:
        if column < 0 or column >= len(QUEUE_COLUMNS):
            return
        self._sort_column = column
        self._sort_order = order
        self._apply_view()


def _current_approval_label(asset_state: AssetState) -> str:
    approval = asset_state.approval
    if approval is None:
        return "Current approval: None"
    if asset_state.review_assignment is not None:
        prefix = "Retained current approval: "
    else:
        prefix = "Current approval: "
    reviewer = approval.reviewer or MISSING_VALUE
    return (
        f"{prefix}Attempt {approval.attempt_number} · reviewer {reviewer} · "
        f"actor {approval.actor} · master {approval.master_sha256} · "
        f"export {approval.export_sha256}"
    )


def _review_status_label(asset_state: AssetState) -> str:
    terms: list[str] = []
    if asset_state.review_assignment is not None:
        terms.append("Awaiting review")
    if asset_state.specification_changed:
        terms.append(SPECIFICATION_CHANGED_MARKER)
    if terms:
        return " · ".join(terms)
    approval = asset_state.approval
    if approval is not None and approval.reviewer:
        return "Completed review"
    if approval is not None:
        return "Approved"
    return "No review requested"


class ReviewWorkspace(QWidget):
    """Second-review destination with queue, viewer, approval, and history."""

    review_selected = Signal(str, int)
    review_completed = Signal(str, str, int, str)
    assignment_recorded = Signal(str, str, str)
    approval_revoked = Signal(str, str, object)
    error_occurred = Signal(str)

    def __init__(
        self,
        store: ProjectStore | None = None,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
        *,
        set_id: str | None = None,
        approval_service: ApprovalService | None = None,
        actor: str = "Operator",
        confirm: Any = None,
    ) -> None:
        super().__init__(parent)
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self.mutation_gate = self._gate
        self._store: ProjectStore | None = None
        self._set_id: str | None = None
        self._approval_service: ApprovalService | None = approval_service
        self._pending_set_id = set_id
        self.actor = actor if isinstance(actor, str) and actor.strip() else "Operator"
        self._selected_asset_id: str | None = None
        self._selected_asset: Any = None
        self._selected_title: str | None = None
        self._selected_attempts: tuple[AttemptRecord, ...] = ()
        self._selected_attempt_number: int | None = None
        self._syncing_selection = False
        self._loading_detail = False
        self.last_error: str | None = None
        self._has_active_approval = False
        self.confirm = confirm or self._default_confirm_revoke

        self._build_ui()
        self._connect_signals()
        self._reset_detail_panel()
        self._update_read_only_banner()
        self._sync_action_enabled()
        if store is not None:
            self.attach_project(store, set_id=set_id)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        tokens = ThemeManager.tokens()
        self.setObjectName("reviewWorkspace")
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(6)

        heading_row = QHBoxLayout()
        self.heading_label = QLabel("Review")
        heading_font = self.heading_label.font()
        heading_font.setBold(True)
        self.heading_label.setFont(heading_font)
        self.heading_label.setObjectName("reviewHeadingLabel")
        heading_row.addWidget(self.heading_label)
        heading_row.addStretch(1)
        root.addLayout(heading_row)

        self.read_only_banner = QLabel("")
        self.read_only_banner.setObjectName("reviewReadOnlyBanner")
        self.read_only_banner.setWordWrap(True)
        self.read_only_banner.setStyleSheet(
            f"background-color: {tokens['warning']}; "
            f"color: {tokens['on_warning']}; border-radius: 4px; padding: 6px;"
        )
        self.read_only_banner.setVisible(False)
        root.addWidget(self.read_only_banner)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        filter_label = QLabel("Filter:")
        self.filter_combo = QComboBox()
        self.filter_combo.setObjectName("reviewFilterCombo")
        self.filter_combo.setAccessibleName("Review filter")
        for label, mode in FILTER_LABELS:
            self.filter_combo.addItem(label, mode)
        self.reviewer_filter_label = QLabel("Reviewer:")
        self.reviewer_filter_input = QLineEdit()
        self.reviewer_filter_input.setObjectName("reviewReviewerFilterInput")
        self.reviewer_filter_input.setAccessibleName("Filter by reviewer")
        self.reviewer_filter_input.setPlaceholderText("Filter by reviewer")
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setObjectName("reviewRefreshButton")
        self.refresh_button.setToolTip("Reload the queue and history from the project store")
        filter_row.addWidget(filter_label)
        filter_row.addWidget(self.filter_combo)
        filter_row.addWidget(self.reviewer_filter_label)
        filter_row.addWidget(self.reviewer_filter_input, 1)
        filter_row.addWidget(self.refresh_button)
        root.addLayout(filter_row)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setObjectName("reviewSplitter")
        self.splitter.setChildrenCollapsible(False)

        queue_pane = QWidget(self)
        queue_pane.setObjectName("reviewQueuePane")
        queue_layout = QVBoxLayout(queue_pane)
        queue_layout.setContentsMargins(0, 0, 0, 0)
        queue_layout.setSpacing(4)
        queue_heading = QLabel("Review queue")
        queue_heading.setObjectName("reviewQueueHeadingLabel")
        queue_layout.addWidget(queue_heading)
        self.queue_model = ReviewQueueModel(self)
        self.queue_table = QTableView(queue_pane)
        self.queue_table.setObjectName("reviewQueueTable")
        self.queue_table.setModel(self.queue_model)
        self.queue_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.queue_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.queue_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.queue_table.verticalHeader().setVisible(False)
        self.queue_table.horizontalHeader().setStretchLastSection(True)
        self.queue_table.setSortingEnabled(True)
        self.queue_table.sortByColumn(
            QUEUE_COLUMN_ASSET_ID, Qt.SortOrder.AscendingOrder
        )
        queue_layout.addWidget(self.queue_table, 1)

        history_heading = QLabel("Review history")
        history_heading.setObjectName("reviewHistoryHeadingLabel")
        queue_layout.addWidget(history_heading)
        self.history_model = ReviewHistoryModel(self)
        self.history_table = QTableView(queue_pane)
        self.history_table.setObjectName("reviewHistoryTable")
        self.history_table.setModel(self.history_model)
        self.history_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.history_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.history_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.horizontalHeader().setStretchLastSection(True)
        queue_layout.addWidget(self.history_table, 1)

        detail_pane = QWidget(self)
        detail_pane.setObjectName("reviewDetailPane")
        detail_layout = QVBoxLayout(detail_pane)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(6)

        self.selected_asset_label = QLabel("No asset selected")
        self.selected_asset_label.setObjectName("reviewSelectedAssetLabel")
        selected_font = self.selected_asset_label.font()
        selected_font.setBold(True)
        self.selected_asset_label.setFont(selected_font)
        self.selected_asset_label.setWordWrap(True)
        detail_layout.addWidget(self.selected_asset_label)

        self.approval_state_label = QLabel(f"Approval state: {MISSING_VALUE}")
        self.approval_state_label.setObjectName("reviewApprovalStateLabel")
        self.assigned_reviewer_label = QLabel(
            f"Assigned reviewer: {MISSING_VALUE}"
        )
        self.assigned_reviewer_label.setObjectName("reviewAssignedReviewerLabel")
        self.specification_changed_label = QLabel(
            f"Specification changed: {MISSING_VALUE}"
        )
        self.specification_changed_label.setObjectName(
            "reviewSpecificationChangedLabel"
        )
        self.current_approval_label = QLabel(f"Current approval: {MISSING_VALUE}")
        self.current_approval_label.setObjectName("reviewCurrentApprovalLabel")
        self.current_approval_label.setWordWrap(True)
        self.current_approval_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.review_status_label = QLabel(f"Review status: {MISSING_VALUE}")
        self.review_status_label.setObjectName("reviewStatusLabel")
        detail_layout.addWidget(self.approval_state_label)
        detail_layout.addWidget(self.assigned_reviewer_label)
        detail_layout.addWidget(self.specification_changed_label)
        detail_layout.addWidget(self.current_approval_label)
        detail_layout.addWidget(self.review_status_label)

        attempt_row = QHBoxLayout()
        attempt_row.setSpacing(6)
        attempt_row.addWidget(QLabel("Saved attempt:"))
        self.attempt_selector = QComboBox()
        self.attempt_selector.setObjectName("reviewAttemptSelector")
        self.attempt_selector.setAccessibleName("Saved attempt")
        self.attempt_selector.setEnabled(False)
        self.attempt_combo = self.attempt_selector
        attempt_row.addWidget(self.attempt_selector, 1)
        detail_layout.addLayout(attempt_row)

        self.viewer = AttemptViewer(detail_pane)

        review_form = QGridLayout()
        review_form.setContentsMargins(0, 0, 0, 0)
        review_form.setHorizontalSpacing(6)
        review_form.setVerticalSpacing(4)
        self.reviewer_name_label = QLabel("Reviewer name:")
        self.reviewer_name_input = QLineEdit()
        self.reviewer_name_input.setObjectName("reviewReviewerNameInput")
        self.reviewer_name_input.setAccessibleName("Reviewer name")
        self.reviewer_name_input.setPlaceholderText("Assigned reviewer name")
        self.review_note_label = QLabel("Review note:")
        self.review_note_input = QPlainTextEdit()
        self.review_note_input.setObjectName("reviewNoteInput")
        self.review_note_input.setAccessibleName("Review note")
        self.review_note_input.setPlaceholderText("Optional review note")
        self.review_note_input.setMaximumHeight(64)
        review_form.addWidget(self.reviewer_name_label, 0, 0)
        review_form.addWidget(self.reviewer_name_input, 0, 1)
        review_form.addWidget(self.review_note_label, 1, 0)
        review_form.addWidget(self.review_note_input, 1, 1)
        review_form.setColumnStretch(1, 1)
        detail_layout.addLayout(review_form)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.request_review_button = QPushButton("Request review")
        self.request_review_button.setObjectName("requestReviewButton")
        self.request_review_button.setToolTip(
            "Assign the self-reported reviewer to the selected asset"
        )
        self.request_review_button.setProperty("mutating", True)
        self.assign_reviewer_button = self.request_review_button
        self.approve_button = QPushButton("Approve")
        self.approve_button.setObjectName("reviewApproveButton")
        self.approve_button.setToolTip(
            "Approve the selected attempt's primary image"
        )
        self.approve_button.setProperty("mutating", True)
        self.approve_button.setProperty("primary", True)
        self.revoke_button = QPushButton("Revoke approval")
        self.revoke_button.setObjectName("reviewRevokeButton")
        self.revoke_button.setToolTip(
            "Revoke the active approval while retaining masters, exports, and external files"
        )
        self.revoke_button.setProperty("mutating", True)
        button_row.addWidget(self.request_review_button)
        button_row.addWidget(self.approve_button)
        button_row.addWidget(self.revoke_button)
        detail_layout.addLayout(button_row)

        self.error_label = QLabel("")
        self.error_label.setObjectName("reviewErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        detail_layout.addWidget(self.error_label)
        self.status_label = QLabel("")
        self.status_label.setObjectName("reviewMessageLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {tokens['success']};")
        self.status_label.setVisible(False)
        detail_layout.addWidget(self.status_label)
        detail_layout.addWidget(self.viewer, 1)

        self.splitter.addWidget(queue_pane)
        self.splitter.addWidget(detail_pane)
        self.splitter.setStretchFactor(0, 2)
        self.splitter.setStretchFactor(1, 3)
        root.addWidget(self.splitter, 1)

        # Only mutation controls participate in the read-only gate. Filtering,
        # navigation, and inspection remain available in read-only mode.
        self._gate.register(self.request_review_button)
        self._gate.register(self.approve_button)
        self._gate.register(self.revoke_button)

    def _connect_signals(self) -> None:
        self.filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        self.reviewer_filter_input.textChanged.connect(
            self._on_reviewer_filter_changed
        )
        self.refresh_button.clicked.connect(lambda _checked=False: self.refresh())
        self.queue_table.selectionModel().currentRowChanged.connect(
            self._on_queue_current_row_changed
        )
        self.attempt_selector.currentIndexChanged.connect(
            self._on_attempt_selector_changed
        )
        self.request_review_button.clicked.connect(
            lambda _checked=False: self.request_review()
        )
        self.approve_button.clicked.connect(
            lambda _checked=False: self.approve_selected()
        )
        self.revoke_button.clicked.connect(
            lambda _checked=False: self.revoke_selected()
        )
        self._gate.changed.connect(self._on_gate_changed)

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def set_id(self) -> str | None:
        return self._set_id

    @property
    def active_set_id(self) -> str | None:
        return self._set_id

    @property
    def selected_asset_id(self) -> str | None:
        return self._selected_asset_id

    @property
    def selected_attempt_number(self) -> int | None:
        return self._selected_attempt_number

    def _ensure_service(self) -> ApprovalService:
        if self._store is None:
            raise RuntimeError("no project is attached")
        if (
            self._approval_service is None
            or getattr(self._approval_service, "store", None) is not self._store
        ):
            self._approval_service = ApprovalService(self._store)
        return self._approval_service

    @property
    def approval_service(self) -> ApprovalService:
        return self._ensure_service()

    # ------------------------------------------------------------------
    # Project attachment and refresh
    # ------------------------------------------------------------------

    def attach_project(
        self, store: ProjectStore, *, set_id: str | None = None
    ) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("ReviewWorkspace requires a ProjectStore")
        self._store = store
        if set_id is None:
            set_id = self._pending_set_id
        if set_id is None:
            set_id = store.load_config().active_set
        self._set_id = set_id
        if (
            self._approval_service is None
            or getattr(self._approval_service, "store", None) is not store
        ):
            self._approval_service = ApprovalService(store)
        self._selected_asset_id = None
        self._selected_asset = None
        self._selected_title = None
        self._selected_attempts = ()
        self._selected_attempt_number = None
        self._reset_detail_panel()
        self._clear_error()
        self.status_label.clear()
        self.status_label.setVisible(False)
        self.queue_model.load(store, set_id)
        self.history_model.load(store, set_id)
        self._sync_queue_selection(None)
        self._update_read_only_banner()
        self._sync_action_enabled()

    def refresh(self) -> None:
        """Refresh queue, history, and selected detail from committed state."""

        if self._store is None or self._set_id is None:
            return
        selected_id = self._selected_asset_id
        selected_attempt = self._selected_attempt_number
        try:
            self.queue_model.refresh()
            self.history_model.refresh()
        except AssetGenError as exc:
            self._fail(str(exc))
            return
        self._syncing_selection = True
        try:
            if selected_id is not None:
                loaded = self._load_asset_detail(
                    selected_id, attempt_number=selected_attempt
                )
                if not loaded:
                    self._selected_asset_id = None
                    self._selected_asset = None
                    self._selected_attempts = ()
                    self._selected_attempt_number = None
                    self._reset_detail_panel()
        finally:
            self._syncing_selection = False
        self._sync_queue_selection(self._selected_asset_id)
        self._update_read_only_banner()
        self._sync_action_enabled()

    reload = refresh

    def set_filter_mode(self, mode: str) -> None:
        index = self.filter_combo.findData(mode)
        if index >= 0:
            self.filter_combo.setCurrentIndex(index)
        else:
            self.queue_model.set_filter_mode(FILTER_ALL)
            self._sync_queue_selection(self._selected_asset_id)

    def set_reviewer_filter(self, text: str) -> None:
        self.reviewer_filter_input.setText(text or "")

    # ------------------------------------------------------------------
    # Gate and action state
    # ------------------------------------------------------------------

    def _update_read_only_banner(self) -> None:
        read_only = self._gate.read_only or (
            self._store is not None and not self._store.writable
        )
        if read_only:
            reason = self._gate.reason.strip() if isinstance(self._gate.reason, str) else ""
            text = (
                "Project is open read-only. Approval and review assignment "
                "actions are disabled."
            )
            if reason:
                text = f"{text} {reason}"
            self.read_only_banner.setText(text)
            self.read_only_banner.setVisible(True)
        else:
            self.read_only_banner.clear()
            self.read_only_banner.setVisible(False)

    def _on_gate_changed(self, _read_only: bool) -> None:
        self._update_read_only_banner()
        self._sync_action_enabled()

    def _sync_action_enabled(self) -> None:
        store_writable = self._store is not None and self._store.writable
        has_asset = self._selected_asset_id is not None
        has_attempt = has_asset and self._selected_attempt_number is not None
        self._gate.set_writable_enabled(
            self.request_review_button, bool(store_writable and has_asset)
        )
        self._gate.set_writable_enabled(
            self.approve_button, bool(store_writable and has_attempt)
        )
        self._gate.set_writable_enabled(
            self.revoke_button,
            bool(store_writable and has_asset and self._has_active_approval),
        )

    def _mutation_block_reason(self) -> str | None:
        if self._store is None or self._set_id is None:
            return "No project is open."
        if not self._gate.can_mutate:
            reason = self._gate.reason.strip() if isinstance(self._gate.reason, str) else ""
            if reason:
                return f"Project is open read-only: {reason}"
            return "Project is open read-only."
        if not self._store.writable:
            return "Project is open read-only."
        return None

    # ------------------------------------------------------------------
    # Queue selection and detail
    # ------------------------------------------------------------------

    def _reset_detail_panel(self) -> None:
        self._loading_detail = True
        self._has_active_approval = False
        try:
            self.attempt_selector.blockSignals(True)
            self.attempt_selector.clear()
            self.attempt_selector.setCurrentIndex(-1)
            self.attempt_selector.blockSignals(False)
            self.attempt_selector.setEnabled(False)
        finally:
            self._loading_detail = False
        self.viewer.clear()
        self.selected_asset_label.setText("No asset selected")
        self.approval_state_label.setText(
            f"Approval state: {MISSING_VALUE}"
        )
        self.assigned_reviewer_label.setText(
            f"Assigned reviewer: {MISSING_VALUE}"
        )
        self.specification_changed_label.setText(
            f"Specification changed: {MISSING_VALUE}"
        )
        self.current_approval_label.setText(
            f"Current approval: {MISSING_VALUE}"
        )
        self.review_status_label.setText(f"Review status: {MISSING_VALUE}")

    def _sync_queue_selection(self, asset_id: str | None) -> None:
        self._syncing_selection = True
        try:
            if asset_id is None:
                self.queue_table.clearSelection()
                self.queue_table.setCurrentIndex(QModelIndex())
                return
            row = self.queue_model.row_index_for_asset(asset_id)
            if row < 0:
                self.queue_table.clearSelection()
                self.queue_table.setCurrentIndex(QModelIndex())
                return
            index = self.queue_model.index(row, 0)
            self.queue_table.setCurrentIndex(index)
            self.queue_table.selectRow(row)
        finally:
            self._syncing_selection = False

    def _on_filter_changed(self, index: int) -> None:
        mode = self.filter_combo.itemData(index)
        if not isinstance(mode, str) or mode not in VALID_FILTERS:
            mode = FILTER_ALL
        self.queue_model.set_filter_mode(mode)
        self._sync_queue_selection(self._selected_asset_id)

    def _on_reviewer_filter_changed(self, text: str) -> None:
        self.queue_model.set_reviewer_filter(text)
        self._sync_queue_selection(self._selected_asset_id)

    def _on_queue_current_row_changed(self, current: Any, _previous: Any) -> None:
        if self._syncing_selection or self._loading_detail:
            return
        if not current.isValid():
            return
        row = self.queue_model.row_at(current.row())
        if row.asset_id == self._selected_asset_id:
            return
        self._load_asset_detail(row.asset_id)

    def select_asset(self, asset_id: str) -> bool:
        if self._store is None or self._set_id is None:
            return False
        row = self.queue_model.row_for_asset(asset_id)
        if row is None:
            try:
                InventoryService(self._store).asset(asset_id)
            except AssetGenError:
                return False
        if not self._load_asset_detail(asset_id):
            return False
        self._sync_queue_selection(asset_id)
        return True

    def _update_detail_labels(self, asset_state: AssetState) -> None:
        self.approval_state_label.setText(
            f"Approval state: {'Approved' if asset_state.status is AssetStatus.APPROVED else 'Pending'}"
        )
        assignment = asset_state.review_assignment
        assigned = assignment.reviewer if assignment is not None else None
        self.assigned_reviewer_label.setText(
            f"Assigned reviewer: {assigned or MISSING_VALUE}"
        )
        self.specification_changed_label.setText(
            "Specification changed: "
            + ("Yes" if asset_state.specification_changed else "No")
        )
        self.current_approval_label.setText(_current_approval_label(asset_state))
        self.review_status_label.setText(
            f"Review status: {_review_status_label(asset_state)}"
        )

    def _load_asset_detail(
        self, asset_id: str, *, attempt_number: int | None = None
    ) -> bool:
        if self._store is None or self._set_id is None:
            return False
        try:
            asset = InventoryService(self._store).asset(asset_id)
        except AssetGenError:
            return False
        try:
            asset_state = self._store.load_state(self._set_id).asset_state(asset_id)
        except AssetGenError:
            return False
        try:
            attempts = AttemptRecorder(self._store).list(self._set_id, asset_id)
        except AssetGenError:
            attempts = ()
        same_asset = asset_id == self._selected_asset_id
        previous_attempt = self._selected_attempt_number if same_asset else None
        self._selected_asset_id = asset_id
        self._selected_asset = asset
        self._selected_title = asset.title
        self._selected_attempts = attempts
        self._has_active_approval = bool(asset_state.is_approved)
        approval = asset_state.approval
        if asset_state.is_approved and approval is not None:
            self._gate.set_original_tooltip(
                self.revoke_button,
                f"Revoke approval of attempt {approval.attempt_number} for "
                f"{asset.id} while retaining masters, exports, and external files",
            )
        else:
            self._gate.set_original_tooltip(
                self.revoke_button,
                "Revoke the active approval while retaining masters, exports, and external files",
            )
        self.selected_asset_label.setText(
            f"{asset.id} — {asset.title}" if asset.title else asset.id
        )
        self._update_detail_labels(asset_state)

        self._loading_detail = True
        try:
            self.attempt_selector.blockSignals(True)
            self.attempt_selector.clear()
            for attempt in attempts:
                self.attempt_selector.addItem(
                    f"Attempt {attempt.attempt_number}", attempt.attempt_number
                )
                item_index = self.attempt_selector.count() - 1
                primary = attempt.primary_image
                self.attempt_selector.setItemData(
                    item_index,
                    f"{attempt.model} · {primary.width}x{primary.height}",
                    Qt.ItemDataRole.ToolTipRole,
                )
            target: int | None = None
            attempt_numbers = {attempt.attempt_number for attempt in attempts}
            if attempt_number is not None and attempt_number in attempt_numbers:
                target = attempt_number
            elif previous_attempt is not None and previous_attempt in attempt_numbers:
                target = previous_attempt
            elif attempts:
                target = attempts[-1].attempt_number
            if target is not None:
                combo_index = self.attempt_selector.findData(target)
                if combo_index >= 0:
                    self.attempt_selector.setCurrentIndex(combo_index)
            else:
                self.attempt_selector.setCurrentIndex(-1)
            self.attempt_selector.blockSignals(False)
            self.attempt_selector.setEnabled(bool(attempts))
        finally:
            self._loading_detail = False

        if target is not None:
            shown = self._display_attempt_number(target)
            if not shown:
                return False
        else:
            self._selected_attempt_number = None
            self.viewer.clear()
        self._sync_action_enabled()
        return True

    def _display_attempt_number(self, attempt_number: int) -> bool:
        record = next(
            (
                attempt
                for attempt in self._selected_attempts
                if attempt.attempt_number == attempt_number
            ),
            None,
        )
        if record is None:
            return False
        if self._store is None or self._set_id is None:
            return False
        try:
            self.viewer.show_attempt(self._store, self._set_id, record)
        except (AssetGenError, TypeError) as exc:
            self._fail(str(exc))
            return False
        self._selected_attempt_number = record.attempt_number
        self._sync_action_enabled()
        return True

    def _on_attempt_selector_changed(self, index: int) -> None:
        if self._loading_detail or index < 0:
            return
        attempt_number = self.attempt_selector.itemData(index)
        if not isinstance(attempt_number, int) or isinstance(attempt_number, bool):
            return
        if self._display_attempt_number(attempt_number):
            self.review_selected.emit(self._selected_asset_id or "", attempt_number)

    def select_attempt(self, attempt_number: int) -> bool:
        if self._selected_asset_id is None:
            return False
        if not any(
            attempt.attempt_number == attempt_number
            for attempt in self._selected_attempts
        ):
            return False
        index = self.attempt_selector.findData(attempt_number)
        if index < 0:
            return False
        if self.attempt_selector.currentIndex() == index:
            self._on_attempt_selector_changed(index)
        else:
            self.attempt_selector.setCurrentIndex(index)
        return self._selected_attempt_number == attempt_number

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _fail(self, message: str) -> None:
        text = str(message)
        self.last_error = text
        self.error_label.setText(text)
        self.error_label.setVisible(True)
        self.status_label.clear()
        self.status_label.setVisible(False)
        self.error_occurred.emit(text)

    def show_error(self, message: str) -> None:
        self._fail(message)

    def _clear_error(self) -> None:
        self.last_error = None
        self.error_label.clear()
        self.error_label.setVisible(False)

    def request_review(self) -> SecondReviewAssignment | None:
        """Assign the self-reported reviewer to the selected asset."""

        reason = self._mutation_block_reason()
        if reason is not None:
            self._fail(reason)
            return None
        if self._selected_asset_id is None or self._set_id is None:
            self._fail("Select an asset to request review.")
            return None
        reviewer_name = self.reviewer_name_input.text()
        try:
            assignment = self._ensure_service().request_review(
                self._set_id,
                self._selected_asset_id,
                reviewer_name,
                actor=self.actor,
            )
        except AssetGenError as exc:
            self._fail(str(exc))
            return None
        self._clear_error()
        self.reviewer_name_input.setText(assignment.reviewer)
        self.status_label.setText(
            f"Review requested for {assignment.asset_id}: assigned to "
            f"{assignment.reviewer}."
        )
        self.status_label.setVisible(True)
        self.refresh()
        self.assignment_recorded.emit(
            self._set_id, assignment.asset_id, assignment.reviewer
        )
        return assignment

    assign_reviewer = request_review

    def approve_selected(self):
        """Approve the selected attempt's primary image with review attribution."""

        reason = self._mutation_block_reason()
        if reason is not None:
            self._fail(reason)
            return None
        if (
            self._selected_asset_id is None
            or self._selected_attempt_number is None
            or self._set_id is None
        ):
            self._fail("Select an asset and a saved attempt to approve.")
            return None
        reviewer = self.reviewer_name_input.text().strip()
        if not reviewer:
            self._fail(REVIEWER_REQUIRED_MESSAGE)
            return None
        note_text = self.review_note_input.toPlainText()
        note = note_text if note_text.strip() else None
        try:
            approval = self._ensure_service().approve(
                self._set_id,
                self._selected_asset_id,
                self._selected_attempt_number,
                self.actor,
                reviewer=reviewer,
                review_note=note,
            )
        except AssetGenError as exc:
            self._fail(str(exc))
            return None
        self._clear_error()
        canonical = approval.reviewer or reviewer
        self.reviewer_name_input.setText(canonical)
        self.review_note_input.clear()
        self.status_label.setText(
            f"Approved attempt {approval.attempt_number} for "
            f"{approval.asset_id}; second reviewer {canonical}."
        )
        self.status_label.setVisible(True)
        self.refresh()
        self.review_completed.emit(
            approval.set_id,
            approval.asset_id,
            approval.attempt_number,
            canonical,
        )
        return approval

    approve = approve_selected

    def _default_confirm_revoke(self, message: str) -> bool:
        from PySide6.QtWidgets import QMessageBox

        result = QMessageBox.question(
            self,
            "Revoke approval",
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return result == QMessageBox.StandardButton.Yes

    def revoke_selected(self):
        """Revoke the selected asset's active approval after confirmation."""

        reason = self._mutation_block_reason()
        if reason is not None:
            self._fail(reason)
            return None
        if self._selected_asset_id is None or self._set_id is None:
            self._fail("Select an asset to revoke approval.")
            return None
        try:
            approval = self._ensure_service().current_approval(
                self._set_id, self._selected_asset_id
            )
        except AssetGenError as exc:
            self._fail(str(exc))
            return None
        if approval is None:
            self._fail("The selected asset has no active approval to revoke.")
            return None
        message = (
            f"Revoke the approval of attempt {approval.attempt_number} for "
            f"asset {approval.asset_id}?\n\n"
            "The master image, approved export, and any external files are "
            "retained; only the active approval is cleared."
        )
        try:
            confirmed = bool(self.confirm(message))
        except Exception as exc:  # noqa: BLE001 - terminal UI error path
            self._fail(str(exc) or type(exc).__name__)
            return None
        if not confirmed:
            self.status_label.setText("Approval revocation cancelled.")
            self.status_label.setVisible(True)
            return None
        try:
            revoked = self._ensure_service().revoke(
                self._set_id, self._selected_asset_id, self.actor
            )
        except (AssetGenError, OSError, Exception) as exc:
            self._fail(str(exc) or type(exc).__name__)
            return None
        self._clear_error()
        self.status_label.setText(
            f"Revoked approval of attempt {approval.attempt_number} for "
            f"{approval.asset_id}."
        )
        self.status_label.setVisible(True)
        self.refresh()
        self.approval_revoked.emit(
            self._set_id, approval.asset_id, revoked
        )
        return revoked

    revoke = revoke_selected
