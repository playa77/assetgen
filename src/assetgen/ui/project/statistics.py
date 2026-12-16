"""Per-set and project progress plus known/unknown USD cost reporting."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError, ValidationFailed
from assetgen.domain.models import validate_asset_id
from assetgen.generation.service import AttemptRecorder
from assetgen.project.store import ProjectStore
from assetgen.sets import SetService
from assetgen.ui.theme import ThemeManager

__all__ = [
    "ProjectStatistics",
    "SetStatistics",
    "StatisticsView",
    "collect_statistics",
    "format_usd",
]

SET_COLUMNS: tuple[str, ...] = (
    "Set",
    "Active",
    "Approved",
    "Attempts",
    "Cost",
    "Unknown attempts",
    "Created",
)
COST_COLUMN = 4
COST_COLUMN_WITH_UNKNOWN = "Known cost"


def format_usd(amount: Decimal) -> str:
    """Format an actual USD Decimal amount without opaque units."""

    value = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    if not value.is_finite() or value < 0:
        raise ValueError("USD amount must be finite and non-negative")
    cents = value.quantize(Decimal("0.01"))
    if value == cents:
        return f"${cents:.2f}"
    micros = value.quantize(Decimal("0.000001"))
    if value == micros:
        text = format(micros, "f").rstrip("0")
        integer, _, fraction = text.partition(".")
        if len(fraction) < 2:
            fraction = fraction.ljust(2, "0")
        return f"${integer}.{fraction}"
    text = format(value.normalize(), "f")
    integer, dot, fraction = text.partition(".")
    if not dot:
        fraction = "00"
    elif len(fraction) < 2:
        fraction = fraction.ljust(2, "0")
    return f"${integer}.{fraction}"


@dataclass(frozen=True, slots=True)
class SetStatistics:
    """Progress, attempts, and explicit known/unknown cost for one set."""

    set_id: str
    name: str
    created_at: str
    active: bool
    asset_count: int
    approved_count: int
    attempt_count: int
    known_cost_usd: Decimal
    unknown_cost_count: int

    @property
    def has_unknown_cost(self) -> bool:
        return self.unknown_cost_count > 0

    @property
    def progress_text(self) -> str:
        return f"{self.approved_count}/{self.asset_count}"

    @property
    def cost_text(self) -> str:
        if self.has_unknown_cost:
            noun = "attempt" if self.unknown_cost_count == 1 else "attempts"
            return (
                f"known cost {format_usd(self.known_cost_usd)} · "
                f"{self.unknown_cost_count} {noun} with unknown cost"
            )
        return f"cost {format_usd(self.known_cost_usd)}"

    @property
    def table_cost_text(self) -> str:
        if self.has_unknown_cost:
            return f"known cost {format_usd(self.known_cost_usd)}"
        return format_usd(self.known_cost_usd)

    @property
    def active_text(self) -> str:
        return "Yes" if self.active else "No"

    def unknown_for(self) -> int:
        return self.unknown_cost_count


@dataclass(frozen=True, slots=True)
class ProjectStatistics:
    """Aggregate progress and cumulative known cost across all sets."""

    sets: tuple[SetStatistics, ...]
    active_set_id: str | None
    known_cost_usd: Decimal
    unknown_cost_count: int

    @property
    def has_unknown_cost(self) -> bool:
        return self.unknown_cost_count > 0

    @property
    def active_set(self) -> SetStatistics | None:
        for item in self.sets:
            if item.active:
                return item
        return None

    @property
    def project_cost_text(self) -> str:
        if self.has_unknown_cost:
            noun = "attempt" if self.unknown_cost_count == 1 else "attempts"
            return (
                f"Project known cost: {format_usd(self.known_cost_usd)} · "
                f"{self.unknown_cost_count} {noun} with unknown cost"
            )
        return f"Project cost: {format_usd(self.known_cost_usd)}"

    @property
    def active_set_text(self) -> str:
        active = self.active_set
        if active is None:
            if self.active_set_id is None:
                return "Active set: none"
            return f"Active set: {self.active_set_id}"
        return (
            f"Active set: {active.name} ({active.set_id}) — "
            f"{active.progress_text} approved · {active.attempt_count} attempts · "
            f"{active.cost_text}"
        )

    def set_by_id(self, set_id: str) -> SetStatistics | None:
        for item in self.sets:
            if item.set_id == set_id:
                return item
        return None

    def unknown_count_for(self, set_id: str) -> int:
        item = self.set_by_id(set_id)
        return 0 if item is None else item.unknown_cost_count


def _unknown_cost_count_for_set(
    store: ProjectStore, set_id: str, recorder: AttemptRecorder
) -> tuple[int, int]:
    attempts_root = store.paths.attempts_dir(set_id)
    if not attempts_root.is_dir():
        return 0, 0
    unknown = 0
    total = 0
    try:
        asset_dirs = sorted(attempts_root.iterdir(), key=lambda entry: entry.name)
    except OSError as exc:
        raise AssetGenError(f"cannot inspect attempts directory {attempts_root}: {exc}") from exc
    for asset_dir in asset_dirs:
        if asset_dir.is_symlink() or not asset_dir.is_dir():
            continue
        try:
            asset_id = validate_asset_id(asset_dir.name)
        except ValidationFailed:
            continue
        for record in recorder.list(set_id, asset_id):
            total += 1
            if record.cost_usd is None:
                unknown += 1
    return total, unknown


def collect_statistics(
    store: ProjectStore, *, set_service: SetService | None = None
) -> ProjectStatistics:
    """Read committed set summaries and attempt records from the project."""

    service = set_service if set_service is not None else SetService(store)
    summaries = service.summaries()
    recorder = AttemptRecorder(store)
    per_set: list[SetStatistics] = []
    total_known = Decimal("0")
    total_unknown = 0
    active_set_id: str | None = None
    for summary in summaries:
        attempt_total, unknown = _unknown_cost_count_for_set(
            store, summary.set_id, recorder
        )
        if summary.active:
            active_set_id = summary.set_id
        per_set.append(
            SetStatistics(
                set_id=summary.set_id,
                name=summary.name,
                created_at=summary.created_at,
                active=summary.active,
                asset_count=summary.asset_count,
                approved_count=summary.approved_count,
                attempt_count=attempt_total,
                known_cost_usd=summary.known_cost_usd,
                unknown_cost_count=unknown,
            )
        )
        total_known += summary.known_cost_usd
        total_unknown += unknown
    if active_set_id is None and not any(item.active for item in per_set):
        try:
            active_set_id = store.load_config().active_set
        except AssetGenError:
            active_set_id = None
    return ProjectStatistics(
        sets=tuple(per_set),
        active_set_id=active_set_id,
        known_cost_usd=total_known,
        unknown_cost_count=total_unknown,
    )


class StatisticsView(QWidget):
    """Show per-set progress, attempts, and known-versus-unknown USD costs."""

    def __init__(
        self,
        store: ProjectStore | None = None,
        parent: QWidget | None = None,
        *,
        set_service: SetService | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("statisticsView")
        self._store: ProjectStore | None = None
        self._set_service: SetService | None = set_service
        self._statistics: ProjectStatistics | None = None
        self._build_ui()
        if store is not None:
            self.attach_project(store, set_service=set_service)

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        header = QHBoxLayout()
        self.heading_label = QLabel("Progress and costs")
        self.heading_label.setObjectName("statisticsHeadingLabel")
        font = self.heading_label.font()
        font.setBold(True)
        self.heading_label.setFont(font)
        header.addWidget(self.heading_label)
        header.addStretch(1)
        self.refresh_button = QPushButton("Refresh costs")
        self.refresh_button.setObjectName("statisticsRefreshButton")
        self.refresh_button.setToolTip("Reload progress and costs from committed attempts")
        header.addWidget(self.refresh_button)
        layout.addLayout(header)

        self.active_set_label = QLabel("Active set: none")
        self.active_set_label.setObjectName("statisticsActiveSetLabel")
        self.active_set_label.setWordWrap(True)
        layout.addWidget(self.active_set_label)

        self.project_label = QLabel("Project cost: $0.00")
        self.project_label.setObjectName("statisticsProjectCostLabel")
        self.project_label.setWordWrap(True)
        layout.addWidget(self.project_label)

        self.sets_table = QTableWidget(0, len(SET_COLUMNS), self)
        self.sets_table.setObjectName("statisticsSetsTable")
        self.sets_table.setAccessibleName("Per-set progress and costs")
        self.sets_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.sets_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.sets_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.sets_table.verticalHeader().setVisible(False)
        self.sets_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.sets_table.horizontalHeader().setStretchLastSection(True)
        self.sets_table.setStyleSheet(
            f"QTableWidget#statisticsSetsTable {{ background-color: "
            f"{tokens['surface_raised']}; border: 1px solid {tokens['border']}; }}"
        )
        layout.addWidget(self.sets_table, 1)

        self.refresh_button.clicked.connect(self.refresh)
        self._apply_headers(False)

    def _apply_headers(self, has_unknown: bool) -> None:
        headers = list(SET_COLUMNS)
        if has_unknown:
            headers[COST_COLUMN] = COST_COLUMN_WITH_UNKNOWN
        self.sets_table.setHorizontalHeaderLabels(headers)

    # ------------------------------------------------------------------
    # Context and rendering
    # ------------------------------------------------------------------

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    @property
    def statistics(self) -> ProjectStatistics | None:
        return self._statistics

    def attach_project(
        self,
        store: ProjectStore,
        *,
        set_service: SetService | None = None,
    ) -> None:
        self._store = store
        if set_service is not None:
            self._set_service = set_service
        elif self._set_service is not None and self._set_service.store is not store:
            self._set_service = None
        self.refresh()

    def refresh(self) -> None:
        if self._store is None:
            self._statistics = None
            self.sets_table.setRowCount(0)
            self._apply_headers(False)
            self.active_set_label.setText("Active set: none")
            self.project_label.setText("Project cost: $0.00")
            return
        try:
            stats = collect_statistics(
                self._store, set_service=self._set_service
            )
        except AssetGenError as exc:
            self._statistics = None
            self.sets_table.setRowCount(0)
            self.project_label.setText(f"Cost statistics unavailable: {exc}")
            self.active_set_label.setText("Active set: unavailable")
            return
        self._statistics = stats
        self._render(stats)

    def _render(self, stats: ProjectStatistics) -> None:
        tokens = ThemeManager.current_tokens()
        self._apply_headers(stats.has_unknown_cost)
        self.active_set_label.setText(stats.active_set_text)
        self.project_label.setText(stats.project_cost_text)
        self.project_label.setStyleSheet(
            f"color: {tokens['warning'] if stats.has_unknown_cost else tokens['text']};"
        )
        self.sets_table.setRowCount(len(stats.sets))
        for row, item in enumerate(stats.sets):
            values = (
                f"{item.set_id} — {item.name}",
                item.active_text,
                item.progress_text,
                str(item.attempt_count),
                item.table_cost_text,
                str(item.unknown_cost_count),
                item.created_at,
            )
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                if column == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, item.set_id)
                if column == 4 and item.has_unknown_cost:
                    cell.setToolTip(
                        f"Known cost only; {item.unknown_cost_count} attempt(s) "
                        "have unknown cost."
                    )
                self.sets_table.setItem(row, column, cell)
        self.sets_table.resizeColumnsToContents()
