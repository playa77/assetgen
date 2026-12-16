"""Model/view asset browser for the production workspace."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QItemSelectionModel, QModelIndex, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from assetgen.project.store import ProjectStore
from assetgen.ui.production.viewmodels import (
    GENERATION_DESC_SORT,
    GENERATION_SORT,
    PRESENTATION_GRID,
    PRESENTATION_LIST,
    STATUS_ALL,
    AssetFilterModel,
    AssetItemData,
    AssetListModel,
    build_asset_items,
    next_suggested_asset_id,
)
from assetgen.ui.theme import ThemeManager

__all__ = [
    "AssetBrowser",
    "AssetBrowserDelegate",
    "AssetFilterModel",
    "AssetListModel",
]


class AssetBrowserDelegate(QStyledItemDelegate):
    """Paint asset rows/cards with thumbnails, status, review and warning text."""

    LIST_ROW_HEIGHT = 92
    GRID_CARD_WIDTH = 216
    GRID_CARD_HEIGHT = 238

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        view = option.widget
        if isinstance(view, QListView) and view.viewMode() == QListView.ViewMode.IconMode:
            return QSize(self.GRID_CARD_WIDTH, self.GRID_CARD_HEIGHT)
        return QSize(260, self.LIST_ROW_HEIGHT)

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: D401
        tokens = ThemeManager.tokens()
        view = option.widget
        grid_mode = (
            isinstance(view, QListView)
            and view.viewMode() == QListView.ViewMode.IconMode
        )
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        if selected:
            background = QColor(tokens["selection"])
            primary = QColor(tokens["on_selection"])
        else:
            background = QColor(tokens["surface_raised"])
            primary = QColor(tokens["text"])
        muted = QColor(primary) if selected else QColor(tokens["text_muted"])
        warning_color = QColor(primary) if selected else QColor(tokens["warning"])
        success_color = QColor(primary) if selected else QColor(tokens["success"])

        asset_id = index.data(AssetListModel.AssetIdRole) or ""
        title = index.data(AssetListModel.TitleRole) or ""
        status = index.data(AssetListModel.StatusRole) or "pending"
        attempts = index.data(AssetListModel.AttemptCountRole) or 0
        review_marker = index.data(AssetListModel.ReviewMarkerRole) or ""
        warning = index.data(AssetListModel.WarningRole) or ""
        status_text = "Approved" if status == "approved" else "Pending"
        attempt_text = f"{attempts} attempt" if attempts == 1 else f"{attempts} attempts"
        thumbnail = index.data(Qt.ItemDataRole.DecorationRole)
        if not isinstance(thumbnail, QPixmap):
            thumbnail = QPixmap()

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(option.rect, background)
        painter.setPen(QColor(tokens["border"]))
        painter.drawRect(option.rect.adjusted(0, 0, -1, -1))
        rect = option.rect.adjusted(8, 8, -8, -8)
        base_font = QFont(option.font)
        bold_font = QFont(base_font)
        bold_font.setBold(True)
        small_font = QFont(base_font)
        if small_font.pointSize() > 7:
            small_font.setPointSize(small_font.pointSize() - 1)
        metrics_bold = QFontMetrics(bold_font)
        metrics = QFontMetrics(base_font)
        metrics_small = QFontMetrics(small_font)

        def draw_thumb(target: QRect) -> None:
            painter.fillRect(target, QColor(tokens["surface_alt"]))
            if not thumbnail.isNull():
                scaled = thumbnail.scaled(
                    target.size(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                x = target.x() + (target.width() - scaled.width()) // 2
                y = target.y() + (target.height() - scaled.height()) // 2
                painter.drawPixmap(x, y, scaled)
            painter.setPen(QColor(tokens["border"]))
            painter.drawRect(target.adjusted(0, 0, -1, -1))

        if grid_mode:
            thumb_size = 120
            thumb_rect = QRect(
                rect.x() + (rect.width() - thumb_size) // 2,
                rect.y(),
                thumb_size,
                thumb_size,
            )
            draw_thumb(thumb_rect)
            y = thumb_rect.bottom() + 8
            line_height = metrics.height()
            small_height = metrics_small.height()

            painter.setFont(bold_font)
            painter.setPen(primary)
            painter.drawText(
                QRect(rect.x(), y, rect.width(), line_height),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                metrics_bold.elidedText(
                    str(asset_id), Qt.TextElideMode.ElideRight, rect.width()
                ),
            )
            y += line_height
            painter.setFont(base_font)
            painter.drawText(
                QRect(rect.x(), y, rect.width(), line_height),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                metrics.elidedText(
                    str(title), Qt.TextElideMode.ElideRight, rect.width()
                ),
            )
            y += line_height
            painter.setPen(success_color if status == "approved" else muted)
            painter.setFont(small_font)
            painter.drawText(
                QRect(rect.x(), y, rect.width(), small_height),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                f"{status_text} · {attempt_text}",
            )
            y += small_height
            if review_marker:
                painter.setPen(muted)
                painter.drawText(
                    QRect(rect.x(), y, rect.width(), small_height),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    metrics_small.elidedText(
                        str(review_marker),
                        Qt.TextElideMode.ElideRight,
                        rect.width(),
                    ),
                )
                y += small_height
            if warning:
                painter.setPen(warning_color)
                painter.drawText(
                    QRect(rect.x(), y, rect.width(), small_height),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    metrics_small.elidedText(
                        str(warning), Qt.TextElideMode.ElideRight, rect.width()
                    ),
                )
        else:
            thumb_rect = QRect(rect.x(), rect.y() + 4, 72, 72)
            draw_thumb(thumb_rect)
            text_left = thumb_rect.right() + 10
            text_width = max(rect.right() - text_left, 20)
            y = rect.y()
            line_height = metrics.height()
            small_height = metrics_small.height()

            painter.setFont(bold_font)
            painter.setPen(primary)
            painter.drawText(
                QRect(text_left, y, text_width, line_height),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                metrics_bold.elidedText(
                    str(asset_id), Qt.TextElideMode.ElideRight, text_width
                ),
            )
            y += line_height
            painter.setFont(base_font)
            painter.drawText(
                QRect(text_left, y, text_width, line_height),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                metrics.elidedText(
                    str(title), Qt.TextElideMode.ElideRight, text_width
                ),
            )
            y += line_height
            painter.setFont(small_font)
            painter.setPen(success_color if status == "approved" else muted)
            painter.drawText(
                QRect(text_left, y, text_width, small_height),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                f"{status_text} · {attempt_text}",
            )
            y += small_height
            if review_marker:
                painter.setPen(muted)
                painter.drawText(
                    QRect(text_left, y, text_width, small_height),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    metrics_small.elidedText(
                        str(review_marker),
                        Qt.TextElideMode.ElideRight,
                        text_width,
                    ),
                )
                y += small_height
            if warning:
                painter.setPen(warning_color)
                painter.drawText(
                    QRect(text_left, y, text_width, small_height),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    metrics_small.elidedText(
                        str(warning), Qt.TextElideMode.ElideRight, text_width
                    ),
                )
        painter.restore()


class AssetBrowser(QWidget):
    """Asset browser with search, filters, sorting, and list/grid views."""

    asset_selected = Signal(str)
    next_requested = Signal()
    previous_asset_requested = Signal()
    next_asset_requested = Signal()
    filters_changed = Signal()
    presentation_changed = Signal(str)

    def __init__(
        self,
        store: ProjectStore | None = None,
        set_id: str | None = None,
        parent: QWidget | None = None,
        *,
        mutation_gate: Any = None,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.set_id = set_id
        self.mutation_gate = mutation_gate
        self._syncing = False
        self._presentation = PRESENTATION_LIST
        self._last_emitted_asset_id: str | None = None

        self.source_model = AssetListModel()
        self.model = self.source_model
        self.proxy_model = AssetFilterModel(self.source_model)
        self.filter_model = self.proxy_model
        self.filter_proxy = self.proxy_model
        self.model.setParent(self)
        self.proxy_model.setParent(self)

        self._build_ui()
        self._connect_signals()
        if store is not None:
            active_set = set_id or store.load_config().active_set
            self.load(store, active_set)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.setObjectName("assetBrowser")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        heading = QLabel("Assets")
        heading_font = QFont(heading.font())
        heading_font.setBold(True)
        heading.setFont(heading_font)
        heading.setObjectName("assetBrowserTitle")
        layout.addWidget(heading)

        navigation_row = QHBoxLayout()
        self.next_suggested_button = QPushButton("Next suggested")
        self.next_suggested_button.setObjectName("nextSuggestedButton")
        self.next_suggested_button.setAccessibleName("Next suggested asset")
        self.next_suggested_button.setToolTip(
            "Select the first eligible pending asset in inventory order (N)"
        )
        self.previous_asset_button = QPushButton("Previous")
        self.previous_asset_button.setObjectName("previousAssetButton")
        self.previous_asset_button.setToolTip("Select the previous visible asset (Alt+Up)")
        self.next_asset_button = QPushButton("Next")
        self.next_asset_button.setObjectName("nextAssetButton")
        self.next_asset_button.setToolTip("Select the next visible asset (Alt+Down)")
        navigation_row.addWidget(self.previous_asset_button)
        navigation_row.addWidget(self.next_suggested_button)
        navigation_row.addWidget(self.next_asset_button)
        layout.addLayout(navigation_row)

        search_row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("assetSearchEdit")
        self.search_edit.setPlaceholderText(
            "Search assets by ID, title, kind, mood, or fields"
        )
        self.search_edit.setAccessibleName("Search assets")
        self.search_edit.setClearButtonEnabled(True)
        self.search_button = QPushButton("Search")
        self.search_button.setObjectName("searchButton")
        self.search_button.setToolTip("Focus asset search (Ctrl+F)")
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.search_button)
        layout.addLayout(search_row)

        filters_grid = QGridLayout()
        filters_grid.setHorizontalSpacing(6)
        filters_grid.setVerticalSpacing(4)

        self.status_combo = QComboBox()
        self.status_combo.setObjectName("statusFilterCombo")
        self.status_combo.setAccessibleName("Status filter")
        self.status_combo.addItem("All statuses", STATUS_ALL)
        self.status_combo.addItem("Pending", "pending")
        self.status_combo.addItem("Approved", "approved")
        self.status_combo.setToolTip("Filter assets by approval status")

        self.type_combo = QComboBox()
        self.type_combo.setObjectName("typeFilterCombo")
        self.type_combo.setAccessibleName("Type filter")
        self.type_combo.addItem("All types", STATUS_ALL)
        self.type_combo.setToolTip("Filter assets by kind")

        self.group_combo = QComboBox()
        self.group_combo.setObjectName("groupFilterCombo")
        self.group_combo.setAccessibleName("Group filter")
        self.group_combo.addItem("All groups", STATUS_ALL)
        self.group_combo.setToolTip("Filter assets by group")

        self.sort_combo = QComboBox()
        self.sort_combo.setObjectName("sortCombo")
        self.sort_combo.setAccessibleName("Sort order")
        self.sort_combo.setToolTip("Sort assets by generation order")

        for combo in (
            self.status_combo,
            self.type_combo,
            self.group_combo,
            self.sort_combo,
        ):
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            combo.setMinimumContentsLength(10)
        self.sort_combo.clear()
        self.sort_combo.addItem("Generation order", GENERATION_SORT)
        self.sort_combo.addItem("Reverse order", GENERATION_DESC_SORT)

        filters_grid.addWidget(self.status_combo, 0, 0)
        filters_grid.addWidget(self.type_combo, 0, 1)
        filters_grid.addWidget(self.group_combo, 1, 0)
        filters_grid.addWidget(self.sort_combo, 1, 1)
        filters_grid.setColumnStretch(0, 1)
        filters_grid.setColumnStretch(1, 1)
        layout.addLayout(filters_grid)

        presentation_row = QHBoxLayout()
        presentation_label = QLabel("View")
        self.list_button = QPushButton("List")
        self.list_button.setObjectName("listModeButton")
        self.list_button.setCheckable(True)
        self.list_button.setChecked(True)
        self.list_button.setToolTip("Show assets as a list")
        self.grid_button = QPushButton("Thumbnails")
        self.grid_button.setObjectName("gridModeButton")
        self.grid_button.setCheckable(True)
        self.grid_button.setToolTip("Show assets as a thumbnail grid")
        self._presentation_group = QButtonGroup(self)
        self._presentation_group.setExclusive(True)
        self._presentation_group.addButton(self.list_button)
        self._presentation_group.addButton(self.grid_button)
        presentation_row.addWidget(presentation_label)
        presentation_row.addWidget(self.list_button)
        presentation_row.addWidget(self.grid_button)
        presentation_row.addStretch(1)
        layout.addLayout(presentation_row)

        self.list_view = QListView()
        self.list_view.setObjectName("assetListView")
        self.view = self.list_view
        self.asset_view = self.list_view
        self.next_button = self.next_suggested_button
        self.list_view.setAccessibleName("Assets")
        self.list_view.setModel(self.proxy_model)
        self.list_view.setItemDelegate(AssetBrowserDelegate(self.list_view))
        self.list_view.setSelectionMode(
            QListView.SelectionMode.SingleSelection
        )
        self.list_view.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
        self.list_view.setViewMode(QListView.ViewMode.ListMode)
        self.list_view.setResizeMode(QListView.ResizeMode.Adjust)
        self.list_view.setMovement(QListView.Movement.Static)
        self.list_view.setSpacing(4)
        self.list_view.setWordWrap(True)
        layout.addWidget(self.list_view, 1)

        self.empty_label = QLabel("No assets match the current search and filters.")
        self.empty_label.setObjectName("assetBrowserEmptyLabel")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setVisible(False)
        layout.addWidget(self.empty_label)

    def _connect_signals(self) -> None:
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self.search_button.clicked.connect(self.focus_search)
        self.status_combo.currentIndexChanged.connect(self._on_filter_combo_changed)
        self.type_combo.currentIndexChanged.connect(self._on_filter_combo_changed)
        self.group_combo.currentIndexChanged.connect(self._on_filter_combo_changed)
        self.sort_combo.currentIndexChanged.connect(self._on_filter_combo_changed)
        self.list_button.clicked.connect(lambda checked=False: self.set_presentation(PRESENTATION_LIST))
        self.grid_button.clicked.connect(lambda checked=False: self.set_presentation(PRESENTATION_GRID))
        self.next_suggested_button.clicked.connect(self._on_next_button_clicked)
        self.previous_asset_button.clicked.connect(self.previous_asset_requested.emit)
        self.next_asset_button.clicked.connect(self.next_asset_requested.emit)
        selection_model = self.list_view.selectionModel()
        selection_model.currentChanged.connect(self._on_current_changed)
        self.proxy_model.modelReset.connect(self._update_empty_state)
        self.proxy_model.rowsInserted.connect(self._update_empty_state)
        self.proxy_model.rowsRemoved.connect(self._update_empty_state)
        self.proxy_model.layoutChanged.connect(self._update_empty_state)

    # ------------------------------------------------------------------
    # Loading and state
    # ------------------------------------------------------------------

    def load(self, store: ProjectStore, set_id: str) -> None:
        self.store = store
        self.set_id = set_id
        self._syncing = True
        try:
            self.list_view.clearSelection()
            self.list_view.setCurrentIndex(self.proxy_model.index(-1, -1))
        finally:
            self._syncing = False
        self.refresh()

    def set_project(
        self, store: ProjectStore, set_id: str | None = None
    ) -> None:
        if set_id is None:
            set_id = store.load_config().active_set
        self.load(store, set_id)

    set_store = set_project

    def clear(self) -> None:
        self.store = None
        self.set_id = None
        self._syncing = True
        try:
            self.source_model.set_items(())
            self.search_edit.setText("")
            self.status_combo.setCurrentIndex(self.status_combo.findData(STATUS_ALL))
            self.type_combo.clear()
            self.type_combo.addItem("All types", STATUS_ALL)
            self.group_combo.clear()
            self.group_combo.addItem("All groups", STATUS_ALL)
            self.sort_combo.setCurrentIndex(self.sort_combo.findData(GENERATION_SORT))
            self.proxy_model.reset_filters()
            self._apply_presentation(PRESENTATION_LIST)
            self.list_view.clearSelection()
            self.list_view.setCurrentIndex(self.proxy_model.index(-1, -1))
        finally:
            self._syncing = False
        self._update_empty_state()

    def refresh(self) -> None:
        if self.store is None or self.set_id is None:
            return
        selected_id = self.selected_asset_id()
        items = build_asset_items(self.store, self.set_id)
        self._syncing = True
        try:
            self.source_model.set_items(items)
            self._populate_type_combo(items)
            self._populate_group_combo(items)
            self._apply_widgets_to_proxy(emit=False)
        finally:
            self._syncing = False
        self._update_empty_state()
        if selected_id and self.source_model.row_for_id(selected_id) >= 0:
            self.select_asset(selected_id, emit=False)

    def _populate_type_combo(self, items: tuple[AssetItemData, ...]) -> None:
        current = self.type_combo.currentData() or STATUS_ALL
        kinds = sorted({item.kind for item in items})
        self.type_combo.blockSignals(True)
        try:
            self.type_combo.clear()
            self.type_combo.addItem("All types", STATUS_ALL)
            for kind in kinds:
                self.type_combo.addItem(kind, kind)
            index = self.type_combo.findData(current)
            self.type_combo.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.type_combo.blockSignals(False)

    def _populate_group_combo(self, items: tuple[AssetItemData, ...]) -> None:
        current = self.group_combo.currentData() or STATUS_ALL
        defined: list[tuple[str, str]] = []
        if self.store is not None:
            try:
                config = self.store.load_config()
            except Exception:
                config = None
            if config is not None:
                for group in config.groups:
                    label = (
                        group.display_name
                        if group.display_name == group.id
                        else f"{group.display_name} ({group.id})"
                    )
                    defined.append((group.id, label))
        seen = {group_id for group_id, _ in defined}
        for item in items:
            for group_id in item.groups:
                if group_id not in seen:
                    defined.append((group_id, group_id))
                    seen.add(group_id)
        self.group_combo.blockSignals(True)
        try:
            self.group_combo.clear()
            self.group_combo.addItem("All groups", STATUS_ALL)
            for group_id, label in defined:
                self.group_combo.addItem(label, group_id)
            index = self.group_combo.findData(current)
            self.group_combo.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.group_combo.blockSignals(False)

    def _apply_widgets_to_proxy(self, *, emit: bool) -> None:
        self.proxy_model.set_search_text(self.search_edit.text())
        self.proxy_model.set_status_filter(self.status_combo.currentData() or STATUS_ALL)
        self.proxy_model.set_type_filter(self.type_combo.currentData() or STATUS_ALL)
        self.proxy_model.set_group_filter(self.group_combo.currentData() or STATUS_ALL)
        self.proxy_model.set_sort_mode(self.sort_combo.currentData() or GENERATION_SORT)
        if emit:
            self.filters_changed.emit()

    def state(self) -> dict[str, Any]:
        return {
            "search": self.search_edit.text(),
            "status_filter": self.status_combo.currentData() or STATUS_ALL,
            "type_filter": self.type_combo.currentData() or STATUS_ALL,
            "group_filter": self.group_combo.currentData() or STATUS_ALL,
            "sort": self.sort_combo.currentData() or GENERATION_SORT,
            "presentation": self.presentation,
        }

    def apply_state(self, state: Any) -> None:
        if not isinstance(state, dict):
            return
        self._syncing = True
        try:
            search = state.get("search", "")
            self.search_edit.setText(search if isinstance(search, str) else "")
            self._set_combo_data(self.status_combo, state.get("status_filter"))
            self._set_combo_data(self.type_combo, state.get("type_filter"))
            self._set_combo_data(self.group_combo, state.get("group_filter"))
            self._set_combo_data(self.sort_combo, state.get("sort"))
            presentation = state.get("presentation", PRESENTATION_LIST)
            if presentation not in (PRESENTATION_LIST, PRESENTATION_GRID):
                presentation = PRESENTATION_LIST
            self._apply_presentation(presentation)
            self._apply_widgets_to_proxy(emit=False)
        finally:
            self._syncing = False
        self._update_empty_state()

    @staticmethod
    def _set_combo_data(combo: QComboBox, value: Any) -> None:
        if not isinstance(value, str):
            value = STATUS_ALL
        index = combo.findData(value)
        combo.setCurrentIndex(index if index >= 0 else 0)

    # ------------------------------------------------------------------
    # Selection and actions
    # ------------------------------------------------------------------

    @property
    def presentation(self) -> str:
        return self._presentation

    def set_presentation(self, mode: str) -> None:
        if mode not in (PRESENTATION_LIST, PRESENTATION_GRID):
            mode = PRESENTATION_LIST
        changed = mode != self._presentation
        self._apply_presentation(mode)
        if changed and not self._syncing:
            self.presentation_changed.emit(mode)

    def _apply_presentation(self, mode: str) -> None:
        self._presentation = mode
        self.list_button.blockSignals(True)
        self.grid_button.blockSignals(True)
        try:
            self.list_button.setChecked(mode == PRESENTATION_LIST)
            self.grid_button.setChecked(mode == PRESENTATION_GRID)
        finally:
            self.list_button.blockSignals(False)
            self.grid_button.blockSignals(False)
        if mode == PRESENTATION_GRID:
            self.list_view.setViewMode(QListView.ViewMode.IconMode)
            self.list_view.setGridSize(QSize(224, 246))
            self.list_view.setIconSize(QSize(120, 120))
            self.list_view.setSpacing(8)
        else:
            self.list_view.setViewMode(QListView.ViewMode.ListMode)
            self.list_view.setGridSize(QSize())
            self.list_view.setIconSize(QSize(72, 72))
            self.list_view.setSpacing(4)
        self.list_view.doItemsLayout()

    def selected_asset_id(self) -> str | None:
        index = self.list_view.currentIndex()
        if not index.isValid():
            return None
        value = index.data(AssetListModel.AssetIdRole)
        return str(value) if value else None

    def select_asset(self, asset_id: str, *, emit: bool = True) -> bool:
        row = self.source_model.row_for_id(asset_id)
        if row < 0:
            return False
        proxy_index = self.proxy_model.mapFromSource(
            self.source_model.index(row, 0)
        )
        if not proxy_index.isValid():
            return False
        self._syncing = True
        try:
            self.list_view.setCurrentIndex(proxy_index)
            selection_model = self.list_view.selectionModel()
            if selection_model is not None:
                selection_model.select(
                    proxy_index,
                    QItemSelectionModel.SelectionFlag.ClearAndSelect
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
            self.list_view.scrollTo(proxy_index)
        finally:
            self._syncing = False
        if emit:
            self._emit_asset_selected(asset_id)
        return True

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if self._syncing or not current.isValid():
            return
        asset_id = current.data(AssetListModel.AssetIdRole)
        if asset_id:
            self._emit_asset_selected(str(asset_id))

    def _emit_asset_selected(self, asset_id: str) -> None:
        self._last_emitted_asset_id = asset_id
        self.asset_selected.emit(asset_id)

    def next_suggested_asset_id(self) -> str | None:
        return next_suggested_asset_id(self.source_model.items())

    def request_next_suggested(self) -> str | None:
        target = self.next_suggested_asset_id()
        if target is None:
            return None
        if not self.select_asset(target, emit=True):
            self._clear_filters()
            if not self.select_asset(target, emit=True):
                return None
        self.next_requested.emit()
        return target

    select_next_suggested = request_next_suggested

    def _on_next_button_clicked(self, checked: bool = False) -> None:
        self.request_next_suggested()

    def reveal_asset(self, asset_id: str, *, emit: bool = False) -> bool:
        if self.select_asset(asset_id, emit=emit):
            return True
        if self.source_model.row_for_id(asset_id) < 0:
            return False
        self._clear_filters()
        return self.select_asset(asset_id, emit=emit)

    def focus_search(self) -> None:
        self.search_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search_edit.selectAll()

    # ------------------------------------------------------------------
    # Filter handlers
    # ------------------------------------------------------------------

    def _on_search_text_changed(self, text: str) -> None:
        if self._syncing:
            return
        self.proxy_model.set_search_text(text)
        self._update_empty_state()
        self.filters_changed.emit()

    def _on_filter_combo_changed(self, index: int) -> None:
        if self._syncing:
            return
        self._apply_widgets_to_proxy(emit=False)
        self._update_empty_state()
        self.filters_changed.emit()

    def _clear_filters(self) -> None:
        self._syncing = True
        try:
            self.search_edit.setText("")
            self.status_combo.setCurrentIndex(self.status_combo.findData(STATUS_ALL))
            self.type_combo.setCurrentIndex(self.type_combo.findData(STATUS_ALL))
            self.group_combo.setCurrentIndex(self.group_combo.findData(STATUS_ALL))
            self.proxy_model.reset_filters()
        finally:
            self._syncing = False
        self._update_empty_state()
        self.filters_changed.emit()

    def _update_empty_state(self, *args: Any) -> None:
        empty = self.proxy_model.rowCount() == 0
        self.empty_label.setVisible(empty)
        self.list_view.setVisible(not empty)
