"""Two-attempt comparison with synchronized navigation and divider mode."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap, QRegion
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.attempts import AttemptRecord
from assetgen.domain.errors import IntegrityError
from assetgen.project.atomic import safe_join
from assetgen.project.store import ProjectStore
from assetgen.ui.production.viewer import (
    AttemptMetadata,
    ImageCanvas,
    ImageLoader,
    ViewState,
    attempt_metadata,
    get_image_loader,
)
from assetgen.ui.theme import ThemeManager

MODE_SIDE_BY_SIDE = "side_by_side"
MODE_DIVIDER = "divider"
VALID_MODES = (MODE_SIDE_BY_SIDE, MODE_DIVIDER)
FILMSTRIP_ATTEMPT_ROLE = int(Qt.ItemDataRole.UserRole) + 1
FILMSTRIP_IMAGE_ROLE = int(Qt.ItemDataRole.UserRole) + 2

__all__ = [
    "ApprovalCandidate",
    "AttemptComparison",
    "BeforeAfterView",
    "FILMSTRIP_ATTEMPT_ROLE",
    "FILMSTRIP_IMAGE_ROLE",
    "FilmstripItem",
    "MODE_DIVIDER",
    "MODE_SIDE_BY_SIDE",
    "VALID_MODES",
]


@dataclass(frozen=True, slots=True)
class FilmstripItem:
    attempt_number: int
    image_index: int
    filename: str
    media_type: str
    width: int
    height: int
    is_primary: bool
    path: Path

    @property
    def label(self) -> str:
        kind = "primary" if self.is_primary else "additional"
        return (
            f"Attempt {self.attempt_number} · {self.filename} · {kind} · "
            f"{self.width}x{self.height}"
        )


@dataclass(frozen=True, slots=True)
class ApprovalCandidate:
    """Attempt-scoped approval candidate; always the attempt's index 0."""

    attempt_number: int
    primary_image_index: int = 0
    primary_image_filename: str = ""


class _DividerHandle(QWidget):
    def __init__(self, owner: "BeforeAfterView") -> None:
        super().__init__(owner)
        self._owner = owner
        self._dragging = False
        self._offset = 0
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self.setMouseTracking(True)
        self.setObjectName("comparisonDividerHandle")
        self.setToolTip("Drag to compare before and after")

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        tokens = ThemeManager.tokens()
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(tokens["surface_alt"]))
            painter.fillRect(
                self.width() // 2 - 1,
                0,
                2,
                self.height(),
                QColor(tokens["accent"]),
            )
            painter.setPen(QColor(tokens["text"]))
            center_x = self.width() // 2
            for offset in (-12, 0, 12):
                y = max(6, self.height() // 2 + offset)
                if y < self.height():
                    painter.drawEllipse(center_x - 1, y - 1, 3, 3)
        finally:
            painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._offset = int(event.position().x())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self._dragging:
            parent_x = self.mapToParent(event.position().toPoint()).x()
            self._owner.set_divider_position(parent_x - self._offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)


class BeforeAfterView(QWidget):
    """Draggable before/after divider using two synchronized image canvases."""

    divider_moved = Signal(int)

    def __init__(
        self, parent: QWidget | None = None, *, loader: ImageLoader | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("beforeAfterView")
        self.before_canvas = ImageCanvas(self, loader=loader)
        self.before_canvas.setObjectName("beforeCanvas")
        self.after_canvas = ImageCanvas(self, loader=loader)
        self.after_canvas.setObjectName("afterCanvas")
        self.handle = _DividerHandle(self)
        self._divider_position = 0
        self._initialized_division = False
        self.before_canvas.lower()
        self.after_canvas.raise_()
        self.handle.raise_()

    @property
    def divider_position(self) -> int:
        return self._divider_position

    def canvases(self) -> tuple[ImageCanvas, ImageCanvas]:
        return (self.before_canvas, self.after_canvas)

    def set_divider_position(self, position: int) -> None:
        width = max(self.width(), 1)
        clamped = max(0, min(width, int(position)))
        self._divider_position = clamped
        height = max(self.height(), 1)
        self.after_canvas.setMask(
            QRegion(clamped, 0, max(width - clamped, 0), height)
        )
        self.handle.setGeometry(clamped - 5, 0, 10, height)
        self.handle.raise_()
        self.divider_moved.emit(clamped)

    def _layout_children(self) -> None:
        rect = QRect(0, 0, max(self.width(), 1), max(self.height(), 1))
        self.before_canvas.setGeometry(rect)
        self.after_canvas.setGeometry(rect)
        if not self._initialized_division and self.width() > 0:
            self._initialized_division = True
            self._divider_position = self.width() // 2
        self.set_divider_position(self._divider_position)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._layout_children()


class AttemptComparison(QWidget):
    """Compare two immutable attempts with synchronized views and filmstrip."""

    mode_changed = Signal(str)
    image_selected = Signal(int, int)
    attempts_changed = Signal(int, int)

    def __init__(
        self, parent: QWidget | None = None, *, loader: ImageLoader | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("attemptComparison")
        self._loader = loader if loader is not None else get_image_loader()
        self._store: ProjectStore | None = None
        self._left_attempt: AttemptRecord | None = None
        self._right_attempt: AttemptRecord | None = None
        self._history: tuple[AttemptRecord, ...] = ()
        self._filmstrip_items: tuple[FilmstripItem, ...] = ()
        self._left_image_index = 0
        self._right_image_index = 0
        self._mode = MODE_SIDE_BY_SIDE
        self._syncing = False
        self._loading_side = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.setSpacing(4)
        self.mode_selector = QComboBox()
        self.mode_selector.setObjectName("comparisonModeSelector")
        self.mode_selector.addItem("Side by side", MODE_SIDE_BY_SIDE)
        self.mode_selector.addItem("Before / after divider", MODE_DIVIDER)
        self.previous_button = QPushButton("Previous")
        self.previous_button.setObjectName("comparisonPreviousButton")
        self.next_button = QPushButton("Next")
        self.next_button.setObjectName("comparisonNextButton")
        header.addWidget(QLabel("Compare:"))
        header.addWidget(self.mode_selector)
        header.addWidget(self.previous_button)
        header.addWidget(self.next_button)
        header.addStretch(1)
        layout.addLayout(header)

        self.stack = QStackedWidget()
        self.side_by_side_page = QWidget()
        self.side_by_side_page.setObjectName("sideBySidePage")
        side_layout = QHBoxLayout(self.side_by_side_page)
        side_layout.setContentsMargins(0, 0, 0, 0)
        self.splitter = QSplitter(Qt.Orientation.Horizontal, self.side_by_side_page)
        self.splitter.setChildrenCollapsible(False)
        self.side_left_canvas = ImageCanvas(self.splitter, loader=self._loader)
        self.side_left_canvas.setObjectName("comparisonLeftCanvas")
        self.side_right_canvas = ImageCanvas(self.splitter, loader=self._loader)
        self.side_right_canvas.setObjectName("comparisonRightCanvas")
        self.splitter.addWidget(self.side_left_canvas)
        self.splitter.addWidget(self.side_right_canvas)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([400, 400])
        side_layout.addWidget(self.splitter)
        self.stack.addWidget(self.side_by_side_page)

        self.divider_view = BeforeAfterView(loader=self._loader)
        self.divider_view.handle = self.divider_view.handle
        self.divider_before_canvas = self.divider_view.before_canvas
        self.divider_after_canvas = self.divider_view.after_canvas
        self.stack.addWidget(self.divider_view)
        layout.addWidget(self.stack, 1)

        metadata_row = QHBoxLayout()
        metadata_row.setSpacing(6)
        self.left_metadata_label = QLabel("")
        self.left_metadata_label.setObjectName("comparisonLeftMetadata")
        self.left_metadata_label.setWordWrap(True)
        self.right_metadata_label = QLabel("")
        self.right_metadata_label.setObjectName("comparisonRightMetadata")
        self.right_metadata_label.setWordWrap(True)
        metadata_row.addWidget(self.left_metadata_label, 1)
        metadata_row.addWidget(self.right_metadata_label, 1)
        layout.addLayout(metadata_row)

        self.filmstrip = QListWidget()
        self.filmstrip.setObjectName("attemptFilmstrip")
        self.filmstrip.setMaximumHeight(104)
        self.filmstrip.setIconSize(QSize(64, 64))
        self.filmstrip.setUniformItemSizes(True)
        layout.addWidget(self.filmstrip)

        for canvas in self.canvases():
            canvas.view_changed.connect(
                lambda source=canvas: self._on_canvas_view_changed(source)
            )
        self.mode_selector.currentIndexChanged.connect(self._on_mode_changed)
        self.filmstrip.currentRowChanged.connect(self._on_filmstrip_row_changed)
        self.previous_button.clicked.connect(lambda _=False: self.previous_image())
        self.next_button.clicked.connect(lambda _=False: self.next_image())
        self.set_mode(MODE_SIDE_BY_SIDE)

    # ---- properties ------------------------------------------------------

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def left_attempt(self) -> AttemptRecord | None:
        return self._left_attempt

    @property
    def right_attempt(self) -> AttemptRecord | None:
        return self._right_attempt

    @property
    def filmstrip_items(self) -> tuple[FilmstripItem, ...]:
        return self._filmstrip_items

    @property
    def left_canvas(self) -> ImageCanvas:
        if self._mode == MODE_DIVIDER:
            return self.divider_before_canvas
        return self.side_left_canvas

    @property
    def right_canvas(self) -> ImageCanvas:
        if self._mode == MODE_DIVIDER:
            return self.divider_after_canvas
        return self.side_right_canvas

    @property
    def left_image_index(self) -> int:
        return self._left_image_index

    @property
    def right_image_index(self) -> int:
        return self._right_image_index

    @property
    def approval_attempt_number(self) -> int | None:
        candidate = self.approval_candidate()
        return candidate.attempt_number if candidate is not None else None

    @property
    def approval_primary_image_filename(self) -> str:
        candidate = self.approval_candidate()
        return candidate.primary_image_filename if candidate is not None else ""

    def canvases(self) -> tuple[ImageCanvas, ...]:
        return (
            self.side_left_canvas,
            self.side_right_canvas,
            self.divider_before_canvas,
            self.divider_after_canvas,
        )

    def selected_image_index(self, attempt_number: int) -> int:
        if self._right_attempt is not None and attempt_number == self._right_attempt.attempt_number:
            return self._right_image_index
        if self._left_attempt is not None and attempt_number == self._left_attempt.attempt_number:
            return self._left_image_index
        return 0

    def current_filmstrip_row(self) -> int:
        return self.filmstrip.currentRow()

    def approval_candidate(self) -> ApprovalCandidate | None:
        attempt = self._right_attempt or self._left_attempt
        if attempt is None:
            return None
        return ApprovalCandidate(
            attempt_number=attempt.attempt_number,
            primary_image_index=0,
            primary_image_filename=attempt.primary_image_filename,
        )

    def clear(self) -> None:
        """Remove both attempts, all filmstrip rows, and stale viewer images."""

        self._store = None
        self._left_attempt = None
        self._right_attempt = None
        self._history = ()
        self._filmstrip_items = ()
        self._left_image_index = 0
        self._right_image_index = 0
        self._loading_side = False
        self._syncing = True
        try:
            self.filmstrip.blockSignals(True)
            try:
                self.filmstrip.clear()
                self.filmstrip.setCurrentRow(-1)
            finally:
                self.filmstrip.blockSignals(False)
            self.left_metadata_label.clear()
            self.right_metadata_label.clear()
            for canvas in self.canvases():
                canvas.clear_image()
        finally:
            self._syncing = False

    # ---- attempts and images --------------------------------------------

    def set_attempts(
        self,
        store: ProjectStore,
        left_attempt: AttemptRecord,
        right_attempt: AttemptRecord,
        *,
        history: tuple[AttemptRecord, ...] | list[AttemptRecord] | None = None,
    ) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("store must be a ProjectStore")
        if not isinstance(left_attempt, AttemptRecord):
            raise TypeError("left_attempt must be an AttemptRecord")
        if not isinstance(right_attempt, AttemptRecord):
            raise TypeError("right_attempt must be an AttemptRecord")
        self._store = store
        self._left_attempt = left_attempt
        self._right_attempt = right_attempt
        if history is not None:
            unique = {attempt.attempt_number: attempt for attempt in history}
            self._history = tuple(
                sorted(unique.values(), key=lambda attempt: attempt.attempt_number)
            )
        else:
            self._history = (left_attempt, right_attempt)
        self._left_image_index = 0
        self._right_image_index = 0
        self._rebuild_filmstrip()
        self._load_side_image("left", left_attempt, 0)
        self._load_side_image("right", right_attempt, 0)
        self.attempts_changed.emit(
            left_attempt.attempt_number, right_attempt.attempt_number
        )

    compare_attempts = set_attempts

    def _resolve_image_path(self, attempt: AttemptRecord, filename: str) -> Path:
        assert self._store is not None
        attempt_dir = self._store.paths.attempt_dir(
            attempt.set_id, attempt.asset_id, attempt.attempt_number
        )
        try:
            return safe_join(attempt_dir, filename)
        except IntegrityError:
            return attempt_dir / filename

    def _rebuild_filmstrip(self) -> None:
        self.filmstrip.blockSignals(True)
        try:
            self.filmstrip.clear()
            items: list[FilmstripItem] = []
            seen_attempts: set[int] = set()
            attempts: list[AttemptRecord] = []
            for attempt in (self._left_attempt, self._right_attempt):
                if attempt is not None and attempt.attempt_number not in seen_attempts:
                    seen_attempts.add(attempt.attempt_number)
                    attempts.append(attempt)
            for attempt in attempts:
                for index, image in enumerate(attempt.images):
                    path = self._resolve_image_path(attempt, image.filename)
                    item = FilmstripItem(
                        attempt_number=attempt.attempt_number,
                        image_index=index,
                        filename=image.filename,
                        media_type=image.media_type,
                        width=image.width,
                        height=image.height,
                        is_primary=index == 0,
                        path=path,
                    )
                    items.append(item)
                    list_item = QListWidgetItem(item.label)
                    list_item.setData(FILMSTRIP_ATTEMPT_ROLE, item.attempt_number)
                    list_item.setData(FILMSTRIP_IMAGE_ROLE, item.image_index)
                    list_item.setToolTip(
                        f"Attempt {item.attempt_number} image {item.image_index + 1}: "
                        f"{item.filename} ({item.width}x{item.height}, {item.media_type})"
                    )
                    self.filmstrip.addItem(list_item)
                    self._request_thumbnail(path, list_item)
            self._filmstrip_items = tuple(items)
            if items:
                self.filmstrip.setCurrentRow(0)
        finally:
            self.filmstrip.blockSignals(False)

    def _request_thumbnail(self, path: Path, item: QListWidgetItem) -> None:
        def on_loaded(pixmap: QPixmap) -> None:
            try:
                item.setIcon(QIcon(pixmap))
            except RuntimeError:
                pass

        self._loader.request(path, max_size=(64, 64), on_loaded=on_loaded)

    def _load_side_image(self, side: str, attempt: AttemptRecord, index: int) -> None:
        if index < 0 or index >= len(attempt.images):
            return
        image = attempt.images[index]
        path = self._resolve_image_path(attempt, image.filename)
        primary_image = attempt.images[0]
        primary_path = self._resolve_image_path(attempt, primary_image.filename)
        if side == "left":
            self._left_image_index = index
            side_canvas = self.side_left_canvas
            divider_canvas = self.divider_before_canvas
            label = self.left_metadata_label
        else:
            self._right_image_index = index
            side_canvas = self.side_right_canvas
            divider_canvas = self.divider_after_canvas
            label = self.right_metadata_label
        self._loading_side = True
        try:
            # Side-by-side can inspect any returned image; the before/after
            # divider always compares the attempts' primary images so an
            # additional image can never become the approval target.
            side_canvas.set_image(path)
            divider_canvas.set_image(primary_path)
        finally:
            self._loading_side = False
        metadata = attempt_metadata(attempt, image_index=index)
        label.setText(
            f"Attempt {attempt.attempt_number} · {metadata.model}\n"
            f"{metadata.timestamp}\n"
            f"{metadata.filename} · {metadata.width}x{metadata.height} · "
            f"{metadata.cost_text}\n"
            f"Elapsed {metadata.elapsed_s:.2f} s · "
            f"Attached: {', '.join(metadata.attached_references) or 'None'} · "
            f"Missing: {', '.join(metadata.missing_references) or 'None'}"
        )

    def select_filmstrip_index(self, row: int) -> bool:
        if row < 0 or row >= len(self._filmstrip_items):
            return False
        if self.filmstrip.currentRow() == row:
            self._on_filmstrip_row_changed(row)
        else:
            self.filmstrip.setCurrentRow(row)
        return True

    def _on_filmstrip_row_changed(self, row: int) -> None:
        if row < 0 or row >= len(self._filmstrip_items):
            return
        item = self._filmstrip_items[row]
        side = "right"
        if (
            self._left_attempt is not None
            and item.attempt_number == self._left_attempt.attempt_number
            and not (
                self._right_attempt is not None
                and item.attempt_number == self._right_attempt.attempt_number
            )
        ):
            side = "left"
        elif (
            self._left_attempt is not None
            and self._right_attempt is not None
            and item.attempt_number == self._left_attempt.attempt_number
            and item.attempt_number != self._right_attempt.attempt_number
        ):
            side = "left"
        target = self._left_attempt if side == "left" else self._right_attempt
        if target is not None:
            self._load_side_image(side, target, item.image_index)
        self.image_selected.emit(item.attempt_number, item.image_index)

    def _next_row(self, delta: int) -> None:
        count = len(self._filmstrip_items)
        if count == 0:
            return
        current = self.filmstrip.currentRow()
        if current < 0:
            target = 0 if delta > 0 else count - 1
        else:
            target = (current + delta) % count
        self.select_filmstrip_index(target)

    def next_image(self) -> None:
        self._next_row(1)

    def previous_image(self) -> None:
        self._next_row(-1)

    def next_attempt(self) -> bool:
        if self._right_attempt is None or len(self._history) < 2:
            return False
        numbers = [attempt.attempt_number for attempt in self._history]
        try:
            index = numbers.index(self._right_attempt.attempt_number)
        except ValueError:
            return False
        if index + 1 >= len(self._history):
            return False
        new_left = self._right_attempt
        new_right = self._history[index + 1]
        assert self._store is not None
        self.set_attempts(
            self._store, new_left, new_right, history=self._history
        )
        return True

    def previous_attempt(self) -> bool:
        if self._left_attempt is None or len(self._history) < 2:
            return False
        numbers = [attempt.attempt_number for attempt in self._history]
        try:
            index = numbers.index(self._left_attempt.attempt_number)
        except ValueError:
            return False
        if index <= 0:
            return False
        new_left = self._history[index - 1]
        new_right = self._left_attempt
        assert self._store is not None
        self.set_attempts(
            self._store, new_left, new_right, history=self._history
        )
        return True

    # ---- modes and synchronized view state ------------------------------

    def set_mode(self, mode: str) -> None:
        aliases = {
            "side-by-side": MODE_SIDE_BY_SIDE,
            "side_by_side": MODE_SIDE_BY_SIDE,
            "side": MODE_SIDE_BY_SIDE,
            "divider": MODE_DIVIDER,
            "before_after": MODE_DIVIDER,
            "before-after": MODE_DIVIDER,
            "before/after": MODE_DIVIDER,
        }
        normalized = aliases.get(str(mode).lower())
        if normalized is None:
            raise ValueError(f"unknown comparison mode: {mode!r}")
        if normalized == self._mode and self.stack.currentIndex() == (
            0 if normalized == MODE_SIDE_BY_SIDE else 1
        ):
            return
        previous_state = None
        if self._left_attempt is not None and self.left_canvas.has_image:
            previous_state = self.left_canvas.view_state()
        self._mode = normalized
        self.stack.setCurrentWidget(
            self.side_by_side_page
            if normalized == MODE_SIDE_BY_SIDE
            else self.divider_view
        )
        self.mode_selector.blockSignals(True)
        try:
            index = self.mode_selector.findData(normalized)
            if index >= 0:
                self.mode_selector.setCurrentIndex(index)
        finally:
            self.mode_selector.blockSignals(False)
        if previous_state is not None:
            self._apply_view_state_to_all(previous_state)
        self.mode_changed.emit(normalized)

    set_comparison_mode = set_mode

    def _on_mode_changed(self, index: int) -> None:
        mode = self.mode_selector.itemData(index)
        if isinstance(mode, str):
            self.set_mode(mode)

    def _on_canvas_view_changed(self, source: ImageCanvas) -> None:
        if self._syncing:
            return
        if source not in self.canvases():
            return
        state = source.view_state()
        self._apply_view_state_to_all(state, skip=source)

    def _apply_view_state_to_all(
        self, state: ViewState, *, skip: ImageCanvas | None = None
    ) -> None:
        self._syncing = True
        try:
            for canvas in self.canvases():
                if canvas is skip:
                    continue
                canvas.set_view_state(state)
        finally:
            self._syncing = False
