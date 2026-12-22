"""Candidate strip widget for the production workspace.

The strip exposes every recorded attempt for the selected asset as a
horizontal row of cards.  Thumbnails are decoded asynchronously through the
shared :class:`ImageLoader`; the model only hands out already loaded pixmaps
and the delegate only paints them, so neither ``data()`` nor ``paint()``
decodes image files on the GUI thread.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QListView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from assetgen.ui.production.viewer import ImageLoader, get_image_loader
from assetgen.ui.production.viewmodels import CandidateItemData
from assetgen.ui.theme import ThemeManager

__all__ = [
    "CandidateCardDelegate",
    "CandidateListModel",
    "CandidateStrip",
]

APPROVED_BADGE_TEXT = "✓ Approved"


class CandidateListModel(QAbstractListModel):
    """List model exposing candidate cards with named presentation roles."""

    AttemptNumberRole = int(Qt.ItemDataRole.UserRole) + 1
    ApprovedRole = int(Qt.ItemDataRole.UserRole) + 2
    LatestRole = int(Qt.ItemDataRole.UserRole) + 3
    ModelRole = int(Qt.ItemDataRole.UserRole) + 4
    DimensionsRole = int(Qt.ItemDataRole.UserRole) + 5
    CostRole = int(Qt.ItemDataRole.UserRole) + 6
    TimestampRole = int(Qt.ItemDataRole.UserRole) + 7
    ImagePathRole = int(Qt.ItemDataRole.UserRole) + 8
    WarningRole = int(Qt.ItemDataRole.UserRole) + 9

    def __init__(
        self,
        items: Sequence[CandidateItemData] = (),
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self._items: tuple[CandidateItemData, ...] = ()
        self._by_attempt: dict[int, int] = {}
        self._thumbnails: dict[int, QPixmap] = {}
        self.set_items(items)

    def set_items(self, items: Sequence[CandidateItemData]) -> None:
        normalized = tuple(items)
        self.beginResetModel()
        self._items = normalized
        self._by_attempt = {
            item.attempt_number: row for row, item in enumerate(normalized)
        }
        self._thumbnails = {}
        self.endResetModel()

    def set_thumbnail(self, attempt_number: int, pixmap: QPixmap) -> None:
        row = self.row_for_attempt(attempt_number)
        if row < 0:
            return
        self._thumbnails[attempt_number] = pixmap
        index = self.index(row, 0)
        self.dataChanged.emit(index, index, [Qt.ItemDataRole.DecorationRole])

    def items(self) -> tuple[CandidateItemData, ...]:
        return self._items

    def item_at(self, row: int) -> CandidateItemData:
        if row < 0 or row >= len(self._items):
            raise IndexError(row)
        return self._items[row]

    def item_for_attempt(self, attempt_number: int) -> CandidateItemData | None:
        row = self._by_attempt.get(attempt_number)
        return None if row is None else self._items[row]

    def row_for_attempt(self, attempt_number: int) -> int:
        return self._by_attempt.get(attempt_number, -1)

    def rowCount(self, parent: Any = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._items)

    def columnCount(self, parent: Any = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return 1

    def roleNames(self) -> dict[int, bytes]:  # noqa: N802
        return {
            self.AttemptNumberRole: b"attemptNumber",
            self.ApprovedRole: b"approved",
            self.LatestRole: b"latest",
            self.ModelRole: b"model",
            self.DimensionsRole: b"dimensions",
            self.CostRole: b"cost",
            self.TimestampRole: b"timestamp",
            self.ImagePathRole: b"imagePath",
            self.WarningRole: b"warning",
        }

    @staticmethod
    def _status_text(item: CandidateItemData) -> str:
        return "Approved" if item.is_approved else "Not approved"

    def _tooltip_text(self, item: CandidateItemData) -> str:
        lines = [
            item.label,
            f"Status: {self._status_text(item)}",
            f"Model: {item.model}",
            f"Dimensions: {item.dimensions}",
            f"Cost: {item.cost_text}",
            f"Completed: {item.timestamp}",
        ]
        if item.warnings:
            lines.append("Warnings: " + "; ".join(item.warnings))
        lines.append("Right-click to set as approved")
        return "\n".join(lines)

    def _accessible_text(self, item: CandidateItemData) -> str:
        parts = [
            item.label,
            self._status_text(item),
            f"Model {item.model}",
            f"Dimensions {item.dimensions}",
            f"Cost {item.cost_text}",
            f"Completed {item.timestamp}",
        ]
        parts.extend(item.warnings)
        parts.append("Right-click to set as approved")
        return ", ".join(parts)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        item = self._items[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return item.label
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tooltip_text(item)
        if role == Qt.ItemDataRole.AccessibleTextRole:
            return self._accessible_text(item)
        if role == Qt.ItemDataRole.DecorationRole:
            return self._thumbnails.get(item.attempt_number)
        if role == self.AttemptNumberRole:
            return item.attempt_number
        if role == self.ApprovedRole:
            return item.is_approved
        if role == self.LatestRole:
            return item.is_latest
        if role == self.ModelRole:
            return item.model
        if role == self.DimensionsRole:
            return item.dimensions
        if role == self.CostRole:
            return item.cost_text
        if role == self.TimestampRole:
            return item.timestamp
        if role == self.ImagePathRole:
            return str(item.image_path) if item.image_path is not None else None
        if role == self.WarningRole:
            return "; ".join(item.warnings)
        return None


class CandidateCardDelegate(QStyledItemDelegate):
    """Paint candidate cards with thumbnails, approval pill, and warnings."""

    CARD_SIZE = QSize(164, 118)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(self.CARD_SIZE)

    def paint(self, painter: QPainter, option, index) -> None:
        tokens = ThemeManager.tokens()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        label = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        approved = bool(index.data(CandidateListModel.ApprovedRole))
        latest = bool(index.data(CandidateListModel.LatestRole))
        model_text = str(index.data(CandidateListModel.ModelRole) or "")
        warning_text = str(index.data(CandidateListModel.WarningRole) or "")
        thumbnail = index.data(Qt.ItemDataRole.DecorationRole)
        if selected:
            fill = tokens["selection"]
            border = tokens["focus"]
            border_width = 2
            primary = QColor(tokens["on_selection"])
            muted = QColor(primary)
            warning = QColor(primary)
        elif hover:
            fill = tokens["surface_alt"]
            border = tokens["accent"]
            border_width = 1
            primary = QColor(tokens["text"])
            muted = QColor(tokens["text_muted"])
            warning = QColor(tokens["warning"])
        elif approved:
            fill = tokens["surface_raised"]
            border = tokens["accent"]
            border_width = 2
            primary = QColor(tokens["text"])
            muted = QColor(tokens["text_muted"])
            warning = QColor(tokens["warning"])
        else:
            fill = tokens["surface_raised"]
            border = tokens["border"]
            border_width = 1
            primary = QColor(tokens["text"])
            muted = QColor(tokens["text_muted"])
            warning = QColor(tokens["warning"])
        accent = QColor(tokens["accent"])
        on_accent = QColor(tokens["on_accent"])
        surface_alt = QColor(tokens["surface_alt"])
        border_color = QColor(tokens["border"])

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        card = QRectF(option.rect.adjusted(1, 1, -1, -1))
        painter.setPen(QPen(QColor(border), border_width))
        painter.setBrush(QColor(fill))
        painter.drawRoundedRect(card, 4, 4)

        base_font = QFont(option.font)
        bold_font = QFont(base_font)
        bold_font.setBold(True)
        small_font = QFont(base_font)
        if small_font.pointSize() > 7:
            small_font.setPointSize(small_font.pointSize() - 1)
        bold_metrics = QFontMetrics(bold_font)
        small_metrics = QFontMetrics(small_font)

        inner = card.adjusted(6, 6, -6, -6)
        thumb_rect = QRect(int(inner.x()), int(inner.y()), 56, 56)
        painter.fillRect(thumb_rect, surface_alt)
        if isinstance(thumbnail, QPixmap) and not thumbnail.isNull():
            scaled = thumbnail.scaled(
                thumb_rect.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = thumb_rect.x() + (thumb_rect.width() - scaled.width()) // 2
            y = thumb_rect.y() + (thumb_rect.height() - scaled.height()) // 2
            painter.drawPixmap(x, y, scaled)
        else:
            painter.setFont(small_font)
            painter.setPen(muted)
            painter.drawText(thumb_rect, Qt.AlignmentFlag.AlignCenter, "No image")
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(border_color, 1))
        painter.drawRect(thumb_rect.adjusted(0, 0, -1, -1))

        text_left = thumb_rect.right() + 7
        text_width = max(int(inner.right()) - text_left + 1, 20)
        title_rect = QRect(
            text_left, int(inner.y()), text_width, bold_metrics.height()
        )
        painter.setFont(bold_font)
        painter.setPen(primary)
        painter.drawText(
            title_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            bold_metrics.elidedText(label, Qt.TextElideMode.ElideRight, text_width),
        )

        badge_top = title_rect.bottom() + 3
        badge_height = small_metrics.height() + 2
        if approved:
            badge_text = APPROVED_BADGE_TEXT
            badge_width = min(
                small_metrics.horizontalAdvance(badge_text) + 12, text_width
            )
            badge_rect = QRect(text_left, badge_top, badge_width, badge_height)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawRoundedRect(QRectF(badge_rect), 4, 4)
            painter.setFont(small_font)
            painter.setPen(on_accent)
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)
        elif latest:
            latest_rect = QRect(text_left, badge_top, text_width, badge_height)
            painter.setFont(small_font)
            painter.setPen(muted)
            painter.drawText(
                latest_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                "Latest",
            )

        model_rect = QRect(
            text_left,
            badge_top + badge_height + 3,
            text_width,
            small_metrics.height(),
        )
        painter.setFont(small_font)
        painter.setPen(muted)
        painter.drawText(
            model_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            small_metrics.elidedText(
                model_text, Qt.TextElideMode.ElideRight, text_width
            ),
        )

        if warning_text:
            warning_rect = QRect(
                int(inner.x()),
                int(inner.bottom()) - small_metrics.height() + 1,
                int(inner.width()),
                small_metrics.height(),
            )
            painter.setPen(warning)
            painter.drawText(
                warning_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                small_metrics.elidedText(
                    warning_text,
                    Qt.TextElideMode.ElideRight,
                    int(inner.width()),
                ),
            )
        painter.restore()


class CandidateStrip(QWidget):
    """Horizontal candidate overview strip for the selected asset."""

    candidate_selected = Signal(int)
    approve_requested = Signal(int)
    compare_requested = Signal(int)

    THUMBNAIL_MAX_SIZE = (328, 236)
    _MOUSE_MENU_DEBOUNCE = 0.3

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        loader: ImageLoader | None = None,
    ) -> None:
        super().__init__(parent)
        self._loader = loader if loader is not None else get_image_loader()
        self._read_only = False
        self._syncing = False
        self._load_generation = 0
        self._last_mouse_menu_time = 0.0
        self._last_mouse_menu_pos = QPoint(-1, -1)

        self._build_ui()
        self.set_candidates(())

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.setObjectName("candidateStrip")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.setSpacing(8)
        self.heading_label = QLabel("Candidates")
        self.heading_label.setObjectName("candidateHeadingLabel")
        heading_font = QFont(self.heading_label.font())
        heading_font.setBold(True)
        self.heading_label.setFont(heading_font)
        self.count_label = QLabel("0 candidates")
        self.count_label.setObjectName("candidateCountLabel")
        self.hint_label = QLabel("Click to preview · Right-click to set as approved")
        self.hint_label.setObjectName("candidateHintLabel")
        hint_palette = self.hint_label.palette()
        hint_palette.setColor(
            QPalette.ColorRole.WindowText,
            QColor(ThemeManager.tokens()["text_muted"]),
        )
        self.hint_label.setPalette(hint_palette)
        header.addWidget(self.heading_label)
        header.addWidget(self.count_label)
        header.addWidget(self.hint_label)
        header.addStretch(1)
        layout.addLayout(header)

        self.model = CandidateListModel(parent=self)
        self.list_view = QListView()
        self.view = self.list_view
        self.list_view.setObjectName("candidateListView")
        self.list_view.setAccessibleName("Candidates for selected asset")
        self.list_view.setModel(self.model)
        self.list_view.setItemDelegate(CandidateCardDelegate(self.list_view))
        self.list_view.setViewMode(QListView.ViewMode.IconMode)
        self.list_view.setFlow(QListView.Flow.LeftToRight)
        self.list_view.setWrapping(False)
        self.list_view.setResizeMode(QListView.ResizeMode.Adjust)
        self.list_view.setMovement(QListView.Movement.Static)
        self.list_view.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.list_view.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.list_view.setUniformItemSizes(True)
        self.list_view.setSpacing(4)
        self.list_view.setMouseTracking(True)
        self.list_view.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.list_view.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.list_view.setFixedHeight(CandidateCardDelegate.CARD_SIZE.height() + 22)
        self.list_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_view.customContextMenuRequested.connect(
            self._open_mouse_context_menu
        )
        self.list_view.installEventFilter(self)
        viewport = self.list_view.viewport()
        if viewport is not None:
            viewport.installEventFilter(self)
        layout.addWidget(self.list_view)

        self.empty_label = QLabel(
            "No candidates yet. Generate an attempt to see its candidates here."
        )
        self.empty_label.setObjectName("candidateEmptyLabel")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty_label)

        selection_model = self.list_view.selectionModel()
        if selection_model is not None:
            selection_model.currentChanged.connect(self._on_current_changed)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_candidates(
        self,
        items: Sequence[CandidateItemData],
        *,
        selected_attempt: int | None = None,
    ) -> None:
        normalized = tuple(items)
        self._load_generation += 1
        generation = self._load_generation
        previous_syncing = self._syncing
        self._syncing = True
        try:
            self.model.set_items(normalized)
            self._clear_current_index()
            if selected_attempt is not None:
                row = self.model.row_for_attempt(selected_attempt)
                if row >= 0:
                    self._set_current_row(row)
        finally:
            self._syncing = previous_syncing

        for item in normalized:
            if item.image_path is None:
                continue
            path = item.image_path
            cached = self._loader.cached_pixmap(
                path, max_size=self.THUMBNAIL_MAX_SIZE
            )
            if cached is not None:
                self.model.set_thumbnail(item.attempt_number, cached)
                continue
            attempt_number = item.attempt_number

            def _on_loaded(
                pixmap: QPixmap,
                number: int = attempt_number,
                token: int = generation,
            ) -> None:
                if token != self._load_generation:
                    return
                try:
                    self.model.set_thumbnail(number, pixmap)
                except RuntimeError:
                    return

            try:
                self._loader.request(
                    path,
                    max_size=self.THUMBNAIL_MAX_SIZE,
                    on_loaded=_on_loaded,
                )
            except RuntimeError:
                continue

        count = len(normalized)
        self.count_label.setText(
            "1 candidate" if count == 1 else f"{count} candidates"
        )
        self._update_empty_state()

    def candidates(self) -> tuple[CandidateItemData, ...]:
        return self.model.items()

    def approved_attempt_number(self) -> int | None:
        for item in self.model.items():
            if item.is_approved:
                return item.attempt_number
        return None

    def selected_attempt_number(self) -> int | None:
        index = self.list_view.currentIndex()
        if not index.isValid():
            return None
        value = index.data(CandidateListModel.AttemptNumberRole)
        return int(value) if value is not None else None

    def select_attempt(
        self, attempt_number: int | None, *, emit: bool = True
    ) -> bool:
        if attempt_number is None:
            previous_syncing = self._syncing
            self._syncing = True
            try:
                self._clear_current_index()
            finally:
                self._syncing = previous_syncing
            return True
        row = self.model.row_for_attempt(attempt_number)
        if row < 0:
            return False
        index = self.model.index(row, 0)
        if self.list_view.currentIndex() == index:
            return True
        if emit and not self._syncing:
            self._set_current_row(row)
            return True
        previous_syncing = self._syncing
        self._syncing = True
        try:
            self._set_current_row(row)
        finally:
            self._syncing = previous_syncing
        return True

    def set_read_only(self, read_only: bool) -> None:
        self._read_only = bool(read_only)

    def context_menu_for(self, attempt_number: int) -> QMenu | None:
        item = self.model.item_for_attempt(attempt_number)
        if item is None:
            return None
        menu = QMenu(self)
        menu.setObjectName("candidateContextMenu")
        approved = self.approved_attempt_number()
        is_approved = item.is_approved or attempt_number == approved

        approve_action = menu.addAction("Set as approved")
        approve_action.setObjectName("candidateSetApprovedAction")
        if is_approved:
            approve_action.setEnabled(False)
            approve_action.setToolTip("Already approved")
        elif self._read_only:
            approve_action.setEnabled(False)
            approve_action.setToolTip("Project is read-only")
        else:
            approve_action.setEnabled(True)
            approve_action.setToolTip("Approve this candidate after review")

        def _emit_approve(
            checked: bool = False, number: int = int(attempt_number)
        ) -> None:
            if self._read_only or is_approved:
                return
            self.approve_requested.emit(number)

        approve_action.triggered.connect(_emit_approve)

        if approved is not None and approved != attempt_number:
            compare_action = menu.addAction("Compare with approved")
            compare_action.setObjectName("candidateCompareAction")
            compare_action.setToolTip("Compare this candidate with the approved one")

            def _emit_compare(
                checked: bool = False, number: int = int(attempt_number)
            ) -> None:
                self.compare_requested.emit(number)

            compare_action.triggered.connect(_emit_compare)
        return menu

    # ------------------------------------------------------------------
    # Selection helpers
    # ------------------------------------------------------------------

    def _clear_current_index(self) -> None:
        self.list_view.setCurrentIndex(QModelIndex())
        selection_model = self.list_view.selectionModel()
        if selection_model is not None:
            selection_model.clearSelection()

    def _set_current_row(self, row: int) -> None:
        index = self.model.index(row, 0)
        if not index.isValid():
            return
        self.list_view.setCurrentIndex(index)
        selection_model = self.list_view.selectionModel()
        if selection_model is not None and not selection_model.isSelected(index):
            selection_model.select(
                index,
                QItemSelectionModel.SelectionFlag.ClearAndSelect
                | QItemSelectionModel.SelectionFlag.Rows,
            )
        self.list_view.scrollTo(index)

    def _on_current_changed(
        self, current: QModelIndex, previous: QModelIndex
    ) -> None:
        if self._syncing or not current.isValid():
            return
        attempt = current.data(CandidateListModel.AttemptNumberRole)
        if attempt is not None:
            self.candidate_selected.emit(int(attempt))

    # ------------------------------------------------------------------
    # Context menu handling
    # ------------------------------------------------------------------

    def _exec_menu(self, menu: QMenu, global_pos: QPoint) -> None:
        menu.exec(global_pos)

    def _open_mouse_context_menu(self, pos: QPoint) -> None:
        now = time.monotonic()
        if (
            now - self._last_mouse_menu_time < self._MOUSE_MENU_DEBOUNCE
            and self._last_mouse_menu_pos == pos
        ):
            return
        self._last_mouse_menu_time = now
        self._last_mouse_menu_pos = QPoint(pos)
        self._on_context_menu_requested(pos)

    def _on_context_menu_requested(self, pos: QPoint) -> None:
        view = self.list_view
        index = view.indexAt(pos)
        if not index.isValid():
            return
        attempt = index.data(CandidateListModel.AttemptNumberRole)
        if attempt is None:
            return
        if index != view.currentIndex():
            self._set_current_row(index.row())
        menu = self.context_menu_for(int(attempt))
        if menu is None:
            return
        try:
            self._exec_menu(menu, view.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()

    def _open_menu_for_current_index(self) -> None:
        index = self.list_view.currentIndex()
        if not index.isValid():
            return
        rect = self.list_view.visualRect(index)
        self._on_context_menu_requested(rect.center())

    def _move_current(self, forward: bool) -> bool:
        row_count = self.model.rowCount()
        if row_count == 0:
            return True
        current = self.list_view.currentIndex()
        if not current.isValid():
            target = 0
        else:
            row = current.row()
            target = max(0, min(row_count - 1, row + (1 if forward else -1)))
            if target == row:
                return True
        self.select_attempt(self.model.item_at(target).attempt_number, emit=True)
        return True

    def eventFilter(self, watched: Any, event: QEvent) -> bool:  # noqa: N802
        if (
            watched is self.list_view
            and isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
        ):
            key = event.key()
            modifiers = event.modifiers()
            if key == Qt.Key.Key_Menu or (
                key == Qt.Key.Key_F10
                and modifiers & Qt.KeyboardModifier.ShiftModifier
            ):
                self._open_menu_for_current_index()
                return True
            if key in (Qt.Key.Key_Left, Qt.Key.Key_Right) and not (
                modifiers
                & (
                    Qt.KeyboardModifier.ControlModifier
                    | Qt.KeyboardModifier.AltModifier
                    | Qt.KeyboardModifier.MetaModifier
                )
            ):
                return self._move_current(key == Qt.Key.Key_Right)
        elif (
            watched is self.list_view.viewport()
            and isinstance(event, QMouseEvent)
            and event.type() == QEvent.Type.MouseButtonRelease
            and event.button() == Qt.MouseButton.RightButton
        ):
            self._open_mouse_context_menu(event.position().toPoint())
            return True
        return super().eventFilter(watched, event)

    def _update_empty_state(self) -> None:
        empty = self.model.rowCount() == 0
        self.empty_label.setVisible(empty)
        self.list_view.setVisible(not empty)
