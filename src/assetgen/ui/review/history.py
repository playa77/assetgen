"""Committed-event review history table model.

The history view is a model/view table sourced exclusively from the
append-only event log.  Rows are derived from committed review and approval
events; no optimistic row is ever created from a pending UI action.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt

from assetgen.domain.project import Event
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore

__all__ = [
    "COLUMNS",
    "COLUMN_ACTOR",
    "COLUMN_ASSET",
    "COLUMN_ATTEMPT",
    "COLUMN_EVENT",
    "COLUMN_EXPORT_SHA256",
    "COLUMN_MASTER_SHA256",
    "COLUMN_NOTE",
    "COLUMN_PRIOR_APPROVAL",
    "COLUMN_REVIEWER",
    "COLUMN_TIMESTAMP",
    "MISSING_VALUE",
    "NO_PRIOR_APPROVAL",
    "REVIEW_EVENT_TYPES",
    "ReviewHistoryModel",
    "ReviewHistoryRow",
    "build_history_rows",
    "format_prior_approval",
]

COLUMN_TIMESTAMP = 0
COLUMN_EVENT = 1
COLUMN_ASSET = 2
COLUMN_ATTEMPT = 3
COLUMN_REVIEWER = 4
COLUMN_PRIOR_APPROVAL = 5
COLUMN_NOTE = 6
COLUMN_MASTER_SHA256 = 7
COLUMN_EXPORT_SHA256 = 8
COLUMN_ACTOR = 9

COLUMNS: tuple[str, ...] = (
    "Timestamp",
    "Event / review type",
    "Asset",
    "Selected attempt",
    "Reviewer",
    "Prior approval",
    "Review note",
    "Master SHA-256",
    "Export SHA-256",
    "Actor",
)

MISSING_VALUE = "—"
NO_PRIOR_APPROVAL = "None"

# Review history is the committed attributable subset of the event log.
REVIEW_EVENT_TYPES: frozenset[str] = frozenset(
    {"approval.granted", "review.requested", "approval.revoked"}
)


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str) and value != "":
        return value
    return None


def _optional_attempt(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def format_prior_approval(
    attempt_number: int | None,
    export_path: str | None,
    master_sha256: str | None,
    export_sha256: str | None,
    reviewer: str | None,
) -> str:
    """Return a readable prior-approval reference or ``None`` explicitly."""

    parts: list[str] = []
    if attempt_number is not None:
        parts.append(f"Attempt {attempt_number}")
    if export_path:
        parts.append(export_path)
    if master_sha256:
        parts.append(f"master {master_sha256}")
    if export_sha256:
        parts.append(f"export {export_sha256}")
    if reviewer:
        parts.append(f"reviewer {reviewer}")
    if not parts:
        return NO_PRIOR_APPROVAL
    return " · ".join(parts)


@dataclass(frozen=True, slots=True)
class ReviewHistoryRow:
    """One committed review/approval event presented as a history row."""

    event_id: str
    event_type: str
    timestamp: str
    asset_id: str | None
    asset_title: str | None
    selected_attempt: int | None
    reviewer: str | None
    prior_attempt_number: int | None
    prior_export_path: str | None
    prior_master_sha256: str | None
    prior_export_sha256: str | None
    prior_reviewer: str | None
    review_note: str | None
    master_sha256: str | None
    export_sha256: str | None
    export_path: str | None
    actor: str | None

    @property
    def prior_approval_text(self) -> str:
        return format_prior_approval(
            self.prior_attempt_number,
            self.prior_export_path,
            self.prior_master_sha256,
            self.prior_export_sha256,
            self.prior_reviewer,
        )

    @property
    def asset_text(self) -> str:
        if self.asset_id is None:
            return MISSING_VALUE
        if self.asset_title:
            return f"{self.asset_id} — {self.asset_title}"
        return self.asset_id

    def cell_text(self, column: int) -> str:
        if column == COLUMN_TIMESTAMP:
            return self.timestamp
        if column == COLUMN_EVENT:
            return self.event_type
        if column == COLUMN_ASSET:
            return self.asset_text
        if column == COLUMN_ATTEMPT:
            return str(self.selected_attempt) if self.selected_attempt is not None else MISSING_VALUE
        if column == COLUMN_REVIEWER:
            return self.reviewer if self.reviewer else MISSING_VALUE
        if column == COLUMN_PRIOR_APPROVAL:
            return self.prior_approval_text
        if column == COLUMN_NOTE:
            return self.review_note if self.review_note else MISSING_VALUE
        if column == COLUMN_MASTER_SHA256:
            return self.master_sha256 if self.master_sha256 else MISSING_VALUE
        if column == COLUMN_EXPORT_SHA256:
            return self.export_sha256 if self.export_sha256 else MISSING_VALUE
        if column == COLUMN_ACTOR:
            return self.actor if self.actor else MISSING_VALUE
        return MISSING_VALUE


def _row_from_event(
    event: Event,
    asset_titles: Mapping[str, str],
) -> ReviewHistoryRow | None:
    if event.type not in REVIEW_EVENT_TYPES:
        return None
    payload = event.payload
    if not isinstance(payload, Mapping):
        return None
    asset_id = _optional_text(payload.get("asset_id"))
    asset_title = asset_titles.get(asset_id) if asset_id is not None else None
    previous = payload.get("previous_approval")
    previous_map: Mapping[str, Any] = previous if isinstance(previous, Mapping) else {}
    reviewer_raw = event.reviewer
    if reviewer_raw is None:
        reviewer_raw = payload.get("reviewer")
    reviewer = _optional_text(reviewer_raw)
    note = _optional_text(payload.get("review_note"))
    actor = _optional_text(event.actor) or _optional_text(payload.get("actor"))
    if actor is None:
        actor = _optional_text(payload.get("assigned_by"))
    return ReviewHistoryRow(
        event_id=event.id,
        event_type=event.type,
        timestamp=event.timestamp,
        asset_id=asset_id,
        asset_title=asset_title,
        selected_attempt=_optional_attempt(payload.get("attempt_number")),
        reviewer=reviewer,
        prior_attempt_number=_optional_attempt(previous_map.get("attempt_number")),
        prior_export_path=_optional_text(previous_map.get("export_path")),
        prior_master_sha256=_optional_text(previous_map.get("master_sha256")),
        prior_export_sha256=_optional_text(previous_map.get("export_sha256")),
        prior_reviewer=_optional_text(previous_map.get("reviewer")),
        review_note=note,
        master_sha256=_optional_text(payload.get("master_sha256")),
        export_sha256=_optional_text(payload.get("export_sha256")),
        export_path=_optional_text(payload.get("export_path")),
        actor=actor,
    )


def build_history_rows(store: ProjectStore, set_id: str) -> tuple[ReviewHistoryRow, ...]:
    """Read committed event history and derive review rows for ``set_id``."""

    asset_titles: dict[str, str] = {}
    try:
        for asset in InventoryService(store).assets():
            asset_titles[asset.id] = asset.title
    except Exception:
        # The event history must remain inspectable even if inventory text is
        # currently invalid; asset IDs remain visible instead of titles.
        asset_titles = {}
    rows: list[ReviewHistoryRow] = []
    for event in store.events.read():
        payload = event.payload
        if not isinstance(payload, Mapping):
            continue
        if payload.get("set_id") != set_id:
            continue
        row = _row_from_event(event, asset_titles)
        if row is not None:
            rows.append(row)
    return tuple(rows)


class ReviewHistoryModel(QAbstractTableModel):
    """Table model over committed review/approval events for one set."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._store: ProjectStore | None = None
        self._set_id: str | None = None
        self._rows: tuple[ReviewHistoryRow, ...] = ()

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def set_id(self) -> str | None:
        return self._set_id

    def load(self, store: ProjectStore, set_id: str) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("ReviewHistoryModel requires a ProjectStore")
        self._store = store
        self._set_id = set_id
        self.refresh()

    load_history = load
    set_context = load

    def refresh(self) -> None:
        """Reload every row from the committed event log."""

        if self._store is None or self._set_id is None:
            return
        rows = build_history_rows(self._store, self._set_id)
        self.beginResetModel()
        self._rows = rows
        self.endResetModel()

    reload = refresh

    def rows(self) -> tuple[ReviewHistoryRow, ...]:
        return self._rows

    def row_at(self, row: int) -> ReviewHistoryRow:
        if row < 0 or row >= len(self._rows):
            raise IndexError(row)
        return self._rows[row]

    def rowCount(self, parent: Any = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._rows)

    def columnCount(self, parent: Any = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(COLUMNS)

    def data(self, index: Any, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row_index = index.row()
        column = index.column()
        if row_index < 0 or row_index >= len(self._rows):
            return None
        if column < 0 or column >= len(COLUMNS):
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
            if 0 <= section < len(COLUMNS):
                return COLUMNS[section]
            return None
        return str(section + 1)

    def sort(
        self,
        column: int,
        order: Qt.SortOrder = Qt.SortOrder.AscendingOrder,
    ) -> None:
        if column < 0 or column >= len(COLUMNS):
            return
        reverse = order == Qt.SortOrder.DescendingOrder
        self.beginResetModel()
        self._rows = tuple(
            sorted(
                self._rows,
                key=lambda row: row.cell_text(column).casefold(),
                reverse=reverse,
            )
        )
        self.endResetModel()
