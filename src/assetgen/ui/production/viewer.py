"""Image viewer canvas, asynchronous decoding, metadata, and external launch.

The canvas decodes image files into ``QImage`` values on a worker thread and
only creates ``QPixmap`` objects on the GUI thread.  Loaded pixmaps are cached
per session, and closing a canvas never waits for an in-flight decode.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QObject,
    QPointF,
    QProcess,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDesktopServices,
    QIcon,
    QImage,
    QImageReader,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import (
    QComboBox,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.attempts import AttemptRecord
from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.project.atomic import safe_join
from assetgen.project.store import ProjectStore
from assetgen.ui.theme import DARK_THEME, LIGHT_THEME, ThemeManager

ALPHA_BACKGROUND_MODES: tuple[str, ...] = (
    "checkerboard",
    "light",
    "dark",
    "custom",
)
DEFAULT_BACKGROUND_MODE = "checkerboard"
CHECKER_SQUARE = 12
MIN_ZOOM = 0.02
MAX_ZOOM = 32.0
ZOOM_STEP = 1.25

LIGHT_BACKGROUND_COLOR = LIGHT_THEME["surface_raised"]
DARK_BACKGROUND_COLOR = DARK_THEME["surface_alt"]

__all__ = [
    "ALPHA_BACKGROUND_MODES",
    "AttemptMetadata",
    "AttemptViewer",
    "CHECKER_SQUARE",
    "DARK_BACKGROUND_COLOR",
    "DEFAULT_BACKGROUND_MODE",
    "ImageCanvas",
    "ImageLoader",
    "LIGHT_BACKGROUND_COLOR",
    "ViewState",
    "ViewerFilmstripItem",
    "attempt_metadata",
    "decode_image_file",
    "get_image_loader",
    "launch_external_viewer",
]


# ---------------------------------------------------------------------------
# Asynchronous decoding and pixmap cache (QImage worker, QPixmap GUI thread)
# ---------------------------------------------------------------------------


def decode_image_file(path: Path | str, max_size: tuple[int, int] | None = None) -> QImage:
    """Decode an image file to a ``QImage``; safe to call off the GUI thread."""

    source = Path(path)
    reader = QImageReader(str(source))
    reader.setAutoTransform(False)
    image = reader.read()
    if image.isNull():
        error = reader.errorString() or "unreadable image data"
        raise IntegrityError(f"cannot decode image {source}: {error}")
    if max_size is not None:
        limit_width = max(int(max_size[0]), 1)
        limit_height = max(int(max_size[1]), 1)
        if image.width() > limit_width or image.height() > limit_height:
            image = image.scaled(
                limit_width,
                limit_height,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
    return image


class _DecodeSignals(QObject):
    finished = Signal(int, QImage)
    failed = Signal(int, str)


class _DecodeRunnable(QRunnable):
    def __init__(
        self,
        request_id: int,
        path: Path,
        max_size: tuple[int, int] | None,
        signals: _DecodeSignals,
        cancelled: threading.Event,
    ) -> None:
        super().__init__()
        self._request_id = request_id
        self._path = path
        self._max_size = max_size
        self._signals = signals
        self._cancelled = cancelled
        self.setAutoDelete(True)

    def run(self) -> None:  # pragma: no cover - exercised through ImageCanvas/ImageLoader
        if self._cancelled.is_set():
            return
        try:
            image = decode_image_file(self._path, max_size=self._max_size)
        except BaseException as exc:
            if not self._cancelled.is_set():
                self._signals.failed.emit(
                    self._request_id, str(exc) or type(exc).__name__
                )
            return
        if self._cancelled.is_set():
            return
        self._signals.finished.emit(self._request_id, image)


class ImageLoader(QObject):
    """Decode image files off the GUI thread and cache GUI-thread pixmaps."""

    pixmap_ready = Signal(int, QPixmap)
    load_failed = Signal(int, str)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        max_threads: int = 2,
        max_cache: int = 64,
    ) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(1, int(max_threads)))
        self._max_cache = max(1, int(max_cache))
        self._cache: OrderedDict[tuple[Any, ...], QPixmap] = OrderedDict()
        self._callbacks: dict[
            int,
            tuple[
                Callable[[QPixmap], None] | None,
                Callable[[str], None] | None,
                tuple[Any, ...],
            ],
        ] = {}
        self._pending_ids: set[int] = set()
        self._next_id = 1
        self._lock = threading.RLock()
        self._signals = _DecodeSignals(self)
        self._signals.finished.connect(
            self._on_decoded, Qt.ConnectionType.QueuedConnection
        )
        self._signals.failed.connect(
            self._on_failed, Qt.ConnectionType.QueuedConnection
        )

    def _cache_key(self, path: Path, max_size: tuple[int, int] | None) -> tuple[Any, ...]:
        try:
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = (0, 0)
        if max_size is not None:
            limit = (max(int(max_size[0]), 1), max(int(max_size[1]), 1))
        else:
            limit = None
        return (str(path.resolve(strict=False)), stamp, limit)

    def _normalize_size(self, max_size: tuple[int, int] | None) -> tuple[int, int] | None:
        if max_size is None:
            return None
        return (max(int(max_size[0]), 1), max(int(max_size[1]), 1))

    def cached_pixmap(
        self, path: Path | str, max_size: tuple[int, int] | None = None
    ) -> QPixmap | None:
        source = Path(path)
        limit = self._normalize_size(max_size)
        key = self._cache_key(source, limit)
        with self._lock:
            pixmap = self._cache.get(key)
            if pixmap is not None:
                self._cache.move_to_end(key)
            return pixmap

    def request(
        self,
        path: Path | str,
        *,
        max_size: tuple[int, int] | None = None,
        on_loaded: Callable[[QPixmap], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> int:
        source = Path(path)
        limit = self._normalize_size(max_size)
        key = self._cache_key(source, limit)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                request_id = 0
            else:
                request_id = self._next_id
                self._next_id += 1
                self._callbacks[request_id] = (on_loaded, on_error, key)
                self._pending_ids.add(request_id)
        if cached is not None:
            if on_loaded is not None:
                on_loaded(cached)
            return 0
        runnable = _DecodeRunnable(
            request_id, source, limit, self._signals, threading.Event()
        )
        try:
            self._pool.start(runnable)
        except BaseException as exc:  # pragma: no cover - defensive
            self._on_failed(request_id, str(exc) or type(exc).__name__)
        return request_id

    def request_pixmap(
        self,
        path: Path | str,
        *,
        max_size: tuple[int, int] | None = None,
    ) -> tuple[QPixmap | None, int]:
        """Return a cached pixmap immediately or submit a decode request."""

        cached = self.cached_pixmap(path, max_size=max_size)
        if cached is not None:
            return cached, 0
        request_id = self.request(path, max_size=max_size)
        return None, request_id

    def has_pending_requests(self) -> bool:
        with self._lock:
            return bool(self._pending_ids)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending_ids)

    @Slot(int, QImage)
    def _on_decoded(self, request_id: int, image: QImage) -> None:
        with self._lock:
            entry = self._callbacks.pop(request_id, None)
            self._pending_ids.discard(request_id)
        if entry is None:
            return
        on_loaded, _on_error, key = entry
        # QPixmap creation happens here, on the GUI thread.
        pixmap = QPixmap.fromImage(image)
        if pixmap.isNull():
            if _on_error is not None:
                _on_error("decoded image could not be converted to a pixmap")
            self.load_failed.emit(request_id, "pixmap conversion failed")
            return
        with self._lock:
            self._cache[key] = pixmap
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_cache:
                self._cache.popitem(last=False)
        if on_loaded is not None:
            on_loaded(pixmap)
        self.pixmap_ready.emit(request_id, pixmap)

    @Slot(int, str)
    def _on_failed(self, request_id: int, message: str) -> None:
        with self._lock:
            entry = self._callbacks.pop(request_id, None)
            self._pending_ids.discard(request_id)
        if entry is None:
            return
        _on_loaded, on_error, _key = entry
        if on_error is not None:
            on_error(message)
        self.load_failed.emit(request_id, message)


_SESSION_LOADER: ImageLoader | None = None


def get_image_loader() -> ImageLoader:
    global _SESSION_LOADER
    if _SESSION_LOADER is None:
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        _SESSION_LOADER = ImageLoader(app, max_threads=2)
    return _SESSION_LOADER


# ---------------------------------------------------------------------------
# View state and fullscreen presentation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ViewState:
    scale: float
    center: QPointF


class FullscreenPresentation(QWidget):
    """Frameless full-screen presentation window for one image."""

    closed = Signal()

    def __init__(self, owner: "ImageCanvas") -> None:
        super().__init__(
            None,
            Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint,
        )
        self.setObjectName("fullscreenPresentation")
        self.setWindowTitle("AssetGen presentation")
        self._owner = owner
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.canvas = ImageCanvas(loader=owner.loader, parent=self)
        self.canvas.setObjectName("fullscreenCanvas")
        layout.addWidget(self.canvas)
        if owner.has_image and owner.pixmap is not None:
            self.canvas.set_pixmap(owner.pixmap, image_path=owner.image_path)
        self.canvas.set_background_mode(owner.background_mode)
        self.canvas.set_custom_background(owner.custom_background_color)
        if owner.background_mode != "custom":
            self.canvas.set_background_mode(owner.background_mode)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        self.canvas.clear_image()
        self.closed.emit()
        super().closeEvent(event)


# ---------------------------------------------------------------------------
# Image canvas
# ---------------------------------------------------------------------------


class ImageCanvas(QGraphicsView):
    """Zoomable/pannable image canvas with alpha backgrounds and fullscreen."""

    view_changed = Signal()
    zoom_changed = Signal(float)
    image_loaded = Signal(str)
    image_failed = Signal(str)
    background_changed = Signal(str)
    fullscreen_changed = Signal(bool)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        loader: ImageLoader | None = None,
    ) -> None:
        super().__init__(parent)
        self._loader = loader if loader is not None else get_image_loader()
        self._scene = QGraphicsScene(self)
        self._pixmap_item = QGraphicsPixmapItem()
        self._pixmap_item.setTransformationMode(
            Qt.TransformationMode.SmoothTransformation
        )
        self._scene.addItem(self._pixmap_item)
        self.setScene(self._scene)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
        )
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setFrameShape(QGraphicsView.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setObjectName("imageCanvas")

        self._image_path: Path | None = None
        self._pixmap: QPixmap | None = None
        self._request_token = 0
        self._loading = False
        self._fit_mode = True
        self._background_mode = DEFAULT_BACKGROUND_MODE
        self._custom_color = QColor("#808080")
        self._updating_transform = False
        self._fullscreen: FullscreenPresentation | None = None

        self._update_background_brush()
        self.horizontalScrollBar().valueChanged.connect(self._on_scroll_changed)
        self.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)

    # ---- properties ------------------------------------------------------

    @property
    def loader(self) -> ImageLoader:
        return self._loader

    @property
    def image_path(self) -> str | None:
        return str(self._image_path) if self._image_path is not None else None

    @property
    def pixmap(self) -> QPixmap | None:
        return self._pixmap

    @property
    def has_image(self) -> bool:
        return self._pixmap is not None and not self._pixmap.isNull()

    @property
    def image_size(self) -> QSize:
        if self._pixmap is None or self._pixmap.isNull():
            return QSize()
        return QSize(self._pixmap.size())

    @property
    def is_loading(self) -> bool:
        return self._loading

    @property
    def fit_mode(self) -> bool:
        return self._fit_mode

    @property
    def is_fit_mode(self) -> bool:
        return self._fit_mode

    @property
    def zoom_factor(self) -> float:
        return float(self.transform().m11())

    @property
    def background_mode(self) -> str:
        return self._background_mode

    @property
    def custom_background_color(self) -> QColor:
        return QColor(self._custom_color)

    @property
    def is_fullscreen_presentation(self) -> bool:
        return self._fullscreen is not None and self._fullscreen.isVisible()

    @property
    def fullscreen_window(self) -> FullscreenPresentation | None:
        return self._fullscreen

    # ---- image loading ---------------------------------------------------

    def set_image(self, path: Path | str | None) -> None:
        if path is None:
            self.clear_image()
            return
        source = Path(path)
        self._image_path = source
        self._request_token += 1
        token = self._request_token
        cached = self._loader.cached_pixmap(source)
        if cached is not None:
            self._loading = False
            self._apply_pixmap(cached)
            self.image_loaded.emit(str(source))
            return
        self._loading = True

        def on_loaded(pixmap: QPixmap) -> None:
            if token != self._request_token:
                return
            try:
                self._loading = False
                self._apply_pixmap(pixmap)
                self.image_loaded.emit(str(source))
            except RuntimeError:
                # The viewer was destroyed while the background decode finished.
                return

        def on_error(message: str) -> None:
            if token != self._request_token:
                return
            try:
                self._loading = False
                self.image_failed.emit(message)
            except RuntimeError:
                return

        self._loader.request(
            source, on_loaded=on_loaded, on_error=on_error
        )

    set_image_path = set_image

    def set_pixmap(
        self, pixmap: QPixmap | None, *, image_path: str | Path | None = None
    ) -> None:
        self._request_token += 1
        self._loading = False
        if image_path is not None:
            self._image_path = Path(image_path)
        else:
            self._image_path = None
        if pixmap is None or pixmap.isNull():
            self.clear_image()
            return
        self._apply_pixmap(pixmap)

    def clear_image(self) -> None:
        self._request_token += 1
        self._loading = False
        self._image_path = None
        self._pixmap = None
        self._pixmap_item.setPixmap(QPixmap())
        self._scene.setSceneRect(self._scene.itemsBoundingRect())
        self.viewport().update()
        self._emit_view_changed()

    def _apply_pixmap(self, pixmap: QPixmap) -> None:
        self._pixmap = pixmap
        self._pixmap_item.setPixmap(pixmap)
        self._scene.setSceneRect(pixmap.rect())
        if self._fit_mode:
            self._fit_image()
        else:
            self._apply_scale(self.zoom_factor)
        self.viewport().update()

    def image_path_for_index(self, path: Path) -> None:  # convenience alias
        self.set_image(path)

    # ---- zoom / fit / pan ------------------------------------------------

    def _fit_image(self) -> None:
        if not self.has_image:
            return
        self._updating_transform = True
        try:
            self.resetTransform()
            self.fitInView(self._pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)
        finally:
            self._updating_transform = False
        self._fit_mode = True

    def _apply_scale(self, factor: float) -> None:
        self._updating_transform = True
        try:
            self.resetTransform()
            self.scale(factor, factor)
        finally:
            self._updating_transform = False

    def _center_scene_point(self, point: QPointF) -> None:
        """Center the viewport on an exact scene point.

        ``QGraphicsView.centerOn`` rounds through integer view coordinates,
        which can lose half a scene unit at non-unit zoom levels. Scrollbar
        values map linearly to scene coordinates (``center = (value +
        viewport_center) / scale``), so set them directly to keep rounded
        view state exact and synchronization deterministic.
        """

        scale = self.zoom_factor
        if scale <= 0:
            return
        viewport_center = self.viewport().rect().center()
        hbar = self.horizontalScrollBar()
        vbar = self.verticalScrollBar()
        if hbar.maximum() > hbar.minimum():
            hbar.setValue(int(round(point.x() * scale - viewport_center.x())))
        if vbar.maximum() > vbar.minimum():
            vbar.setValue(int(round(point.y() * scale - viewport_center.y())))

    def fit_to_window(self) -> None:
        self._fit_mode = True
        self._fit_image()
        self._emit_view_changed()

    fit_to_window_action = fit_to_window

    def actual_size(self) -> None:
        self._fit_mode = False
        self._apply_scale(1.0)
        if self.has_image:
            self._center_scene_point(
                self._pixmap_item.sceneBoundingRect().center()
            )
        self._emit_view_changed()

    def set_zoom(self, factor: float, *, emit: bool = True) -> None:
        if not isinstance(factor, (int, float)) or not float(factor) > 0:
            raise ValueError("zoom factor must be a positive number")
        clamped = max(MIN_ZOOM, min(MAX_ZOOM, float(factor)))
        center = self.view_state().center if self.has_image else None
        self._fit_mode = False
        self._apply_scale(clamped)
        if center is not None:
            self._center_scene_point(center)
        if emit:
            self._emit_view_changed()

    def zoom_in(self) -> None:
        self.set_zoom(self.zoom_factor * ZOOM_STEP)

    def zoom_out(self) -> None:
        self.set_zoom(self.zoom_factor / ZOOM_STEP)

    def pan_by(self, dx: float, dy: float) -> None:
        self._updating_transform = True
        try:
            hbar = self.horizontalScrollBar()
            vbar = self.verticalScrollBar()
            hbar.setValue(int(hbar.value() - dx))
            vbar.setValue(int(vbar.value() - dy))
        finally:
            self._updating_transform = False
        self._emit_view_changed()

    def view_state(self) -> ViewState:
        viewport_center = self.viewport().rect().center()
        scene_center = self.mapToScene(viewport_center)
        return ViewState(scale=self.zoom_factor, center=QPointF(scene_center))

    def set_view_state(self, state: ViewState) -> None:
        if not isinstance(state, ViewState):
            raise TypeError("state must be a ViewState")
        if not state.scale or state.scale <= 0:
            return
        self._updating_transform = True
        try:
            self._fit_mode = False
            clamped = max(MIN_ZOOM, min(MAX_ZOOM, float(state.scale)))
            self.resetTransform()
            self.scale(clamped, clamped)
            self._center_scene_point(state.center)
        finally:
            self._updating_transform = False

    apply_view_state = set_view_state

    def _emit_view_changed(self) -> None:
        if self._updating_transform:
            return
        self.view_changed.emit()
        self.zoom_changed.emit(self.zoom_factor)

    def _on_scroll_changed(self, _value: int) -> None:
        if self._updating_transform:
            return
        self.view_changed.emit()
        self.zoom_changed.emit(self.zoom_factor)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if self._fit_mode and self.has_image:
            self._fit_image()
            self.view_changed.emit()

    # ---- alpha backgrounds ----------------------------------------------

    def _checkerboard_pixmap(self) -> QPixmap:
        tokens = ThemeManager.tokens()
        color_a = QColor(tokens["surface_alt"])
        color_b = QColor(tokens["surface_raised"])
        size = CHECKER_SQUARE * 2
        tile = QPixmap(size, size)
        tile.fill(color_a)
        painter = QPainter(tile)
        try:
            painter.fillRect(CHECKER_SQUARE, 0, CHECKER_SQUARE, CHECKER_SQUARE, color_b)
            painter.fillRect(0, CHECKER_SQUARE, CHECKER_SQUARE, CHECKER_SQUARE, color_b)
            painter.fillRect(
                CHECKER_SQUARE,
                CHECKER_SQUARE,
                CHECKER_SQUARE,
                CHECKER_SQUARE,
                color_a,
            )
            painter.fillRect(0, 0, CHECKER_SQUARE, CHECKER_SQUARE, color_a)
        finally:
            painter.end()
        return tile

    def _update_background_brush(self) -> None:
        mode = self._background_mode
        if mode == "checkerboard":
            self.setBackgroundBrush(QBrush(self._checkerboard_pixmap()))
        elif mode == "light":
            self.setBackgroundBrush(QColor(LIGHT_BACKGROUND_COLOR))
        elif mode == "dark":
            self.setBackgroundBrush(QColor(DARK_BACKGROUND_COLOR))
        else:
            self.setBackgroundBrush(QColor(self._custom_color))
        self.viewport().update()

    def set_background_mode(self, mode: str, color: str | QColor | None = None) -> None:
        if mode not in ALPHA_BACKGROUND_MODES:
            raise ValueError(
                f"background mode must be one of {ALPHA_BACKGROUND_MODES}; got {mode!r}"
            )
        if color is not None:
            chosen = QColor(color)
            if not chosen.isValid():
                raise ValueError(f"invalid background color: {color!r}")
            self._custom_color = chosen
        self._background_mode = mode
        self._update_background_brush()
        self.background_changed.emit(mode)

    def set_custom_background(self, color: str | QColor) -> None:
        chosen = QColor(color)
        if not chosen.isValid():
            raise ValueError(f"invalid background color: {color!r}")
        self._custom_color = chosen
        if self._background_mode == "custom":
            self._update_background_brush()
            self.background_changed.emit("custom")

    # ---- fullscreen presentation ----------------------------------------

    def enter_fullscreen_presentation(self) -> FullscreenPresentation:
        if self._fullscreen is not None:
            self._fullscreen.canvas.set_pixmap(
                self._pixmap, image_path=self.image_path
            )
            self._fullscreen.canvas.set_background_mode(self._background_mode)
            self._fullscreen.showFullScreen()
            self._fullscreen.raise_()
            return self._fullscreen
        window = FullscreenPresentation(self)
        window.closed.connect(lambda source=window: self._on_fullscreen_closed(source))
        self._fullscreen = window
        window.showFullScreen()
        window.raise_()
        self.fullscreen_changed.emit(True)
        return window

    def exit_fullscreen_presentation(self) -> None:
        window = self._fullscreen
        if window is not None:
            window.close()
            self._on_fullscreen_closed(window)

    def toggle_fullscreen_presentation(self) -> None:
        if self._fullscreen is not None:
            self.exit_fullscreen_presentation()
        else:
            self.enter_fullscreen_presentation()

    def _on_fullscreen_closed(self, window: FullscreenPresentation) -> None:
        if self._fullscreen is window:
            self._fullscreen = None
            self.fullscreen_changed.emit(False)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        window = self._fullscreen
        self._fullscreen = None
        if window is not None:
            try:
                window.close()
            except Exception:
                pass
        super().closeEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.key() == Qt.Key.Key_Escape and self._fullscreen is not None:
            self.exit_fullscreen_presentation()
            return
        super().keyPressEvent(event)


# ---------------------------------------------------------------------------
# Metadata and viewer widget
# ---------------------------------------------------------------------------


def _cost_text(cost: Any) -> str:
    if cost is None:
        return "unknown"
    return f"known (${format(cost, 'f')})"


@dataclass(frozen=True, slots=True)
class AttemptMetadata:
    """Visible metadata for one image of a saved immutable attempt."""

    asset_id: str
    attempt_number: int
    model: str
    provider: str
    timestamp: str
    elapsed_s: float
    cost_text: str
    width: int
    height: int
    filename: str
    media_type: str
    image_index: int
    image_count: int
    is_primary: bool
    attached_references: tuple[str, ...] = ()
    missing_references: tuple[str, ...] = ()
    approval_primary_index: int = 0
    approval_primary_filename: str = ""

    def rows(self) -> tuple[tuple[str, str], ...]:
        attached = ", ".join(self.attached_references) or "None"
        missing = ", ".join(self.missing_references) or "None"
        image_kind = "Primary" if self.is_primary else "Additional"
        return (
            ("Model", self.model),
            ("Attempt", str(self.attempt_number)),
            ("Timestamp", self.timestamp),
            ("Elapsed", f"{self.elapsed_s:.2f} s"),
            ("Actual dimensions", f"{self.width}x{self.height}"),
            ("Cost", self.cost_text),
            ("Attached references", attached),
            ("Missing references", missing),
            ("Image", f"{self.filename} ({image_kind})"),
            ("Media type", self.media_type),
            (
                "Approval image",
                f"{self.approval_primary_filename} (index 0, primary only)",
            ),
        )

    def to_text(self) -> str:
        return "\n".join(f"{key}: {value}" for key, value in self.rows())


def attempt_metadata(attempt: AttemptRecord, image_index: int = 0) -> AttemptMetadata:
    if not isinstance(attempt, AttemptRecord):
        raise ValidationFailed("attempt_metadata requires an AttemptRecord")
    if (
        isinstance(image_index, bool)
        or not isinstance(image_index, int)
        or image_index < 0
        or image_index >= len(attempt.images)
    ):
        raise ValidationFailed("image_index is out of range for this attempt")
    image = attempt.images[image_index]
    primary = attempt.primary_image
    return AttemptMetadata(
        asset_id=attempt.asset_id,
        attempt_number=attempt.attempt_number,
        model=attempt.model,
        provider=attempt.provider,
        timestamp=attempt.completed_at,
        elapsed_s=attempt.elapsed_s,
        cost_text=_cost_text(attempt.cost_usd),
        width=image.width,
        height=image.height,
        filename=image.filename,
        media_type=image.media_type,
        image_index=image_index,
        image_count=len(attempt.images),
        is_primary=image_index == 0,
        attached_references=tuple(
            reference.asset_id for reference in attempt.attached_references
        ),
        missing_references=tuple(attempt.missing_references),
        approval_primary_index=0,
        approval_primary_filename=primary.filename,
    )


@dataclass(frozen=True, slots=True)
class ViewerFilmstripItem:
    """One returned image of the attempt currently shown in ``AttemptViewer``."""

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
            f"{self.filename} · {kind} · {self.width}x{self.height}"
        )


class AttemptViewer(QWidget):
    """Image canvas with navigation, alpha background and metadata controls."""

    open_external_requested = Signal(str)
    background_changed = Signal(str)
    image_changed = Signal(int)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        loader: ImageLoader | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("attemptViewer")
        self._store: ProjectStore | None = None
        self._set_id: str | None = None
        self._attempt: AttemptRecord | None = None
        self._image_index = 0
        self._metadata: AttemptMetadata | None = None
        self._filmstrip_items: tuple[ViewerFilmstripItem, ...] = ()
        self._syncing_filmstrip = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(4)
        self.fit_button = QPushButton("Fit")
        self.fit_button.setObjectName("viewerFitButton")
        self.fit_button.setToolTip("Fit the image to the canvas")
        self.fit_button.setAccessibleName("Fit image to window")
        self.fit_button.setMinimumHeight(28)
        self.actual_size_button = QPushButton("1:1")
        self.actual_size_button.setObjectName("viewerActualSizeButton")
        self.actual_size_button.setToolTip("Show the image at actual size")
        self.actual_size_button.setAccessibleName("Actual size")
        self.actual_size_button.setMinimumHeight(28)
        self.zoom_out_button = QPushButton("Zoom out")
        self.zoom_out_button.setObjectName("viewerZoomOutButton")
        self.zoom_out_button.setToolTip("Zoom out")
        self.zoom_out_button.setAccessibleName("Zoom out")
        self.zoom_out_button.setMinimumHeight(28)
        self.zoom_in_button = QPushButton("Zoom in")
        self.zoom_in_button.setObjectName("viewerZoomInButton")
        self.zoom_in_button.setToolTip("Zoom in")
        self.zoom_in_button.setAccessibleName("Zoom in")
        self.zoom_in_button.setMinimumHeight(28)
        self.fullscreen_button = QPushButton("Fullscreen")
        self.fullscreen_button.setObjectName("viewerFullscreenButton")
        self.fullscreen_button.setToolTip("Toggle fullscreen presentation")
        self.fullscreen_button.setAccessibleName("Fullscreen presentation")
        self.fullscreen_button.setMinimumHeight(28)
        self.background_selector = QComboBox()
        self.background_selector.setObjectName("viewerBackgroundSelector")
        self.background_selector.setAccessibleName("Alpha background")
        self.background_selector.setToolTip("Choose the alpha background")
        self.background_selector.setMinimumHeight(28)
        for label, mode in (
            ("Checkerboard", "checkerboard"),
            ("Light", "light"),
            ("Dark", "dark"),
            ("Custom solid", "custom"),
        ):
            self.background_selector.addItem(label, mode)
        self.open_externally_button = QPushButton("Open externally")
        self.open_externally_button.setObjectName("viewerOpenExternallyButton")
        self.open_externally_button.setToolTip(
            "Open the selected image in the configured external viewer"
        )
        self.open_externally_button.setAccessibleName("Open image externally")
        self.open_externally_button.setMinimumHeight(28)
        self.open_externally_button.setEnabled(False)
        self.details_button = QPushButton("Details")
        self.details_button.setObjectName("viewerDetailsButton")
        self.details_button.setCheckable(True)
        self.details_button.setToolTip("Show or hide image metadata")
        self.details_button.setAccessibleName("Toggle image details")
        self.details_button.setMinimumHeight(28)
        for widget in (
            self.fit_button,
            self.actual_size_button,
            self.zoom_out_button,
            self.zoom_in_button,
            self.fullscreen_button,
            self.background_selector,
            self.open_externally_button,
        ):
            toolbar.addWidget(widget)
        toolbar.addStretch(1)
        toolbar.addWidget(self.details_button)
        layout.addLayout(toolbar)

        self.summary_label = QLabel("No image")
        self.summary_label.setObjectName("viewerSummaryLabel")
        self.summary_label.setWordWrap(False)
        layout.addWidget(self.summary_label)

        self.canvas = ImageCanvas(self, loader=loader)
        self.canvas.setObjectName("viewerCanvas")
        self.canvas.setMinimumHeight(200)
        layout.addWidget(self.canvas, 1)

        self.filmstrip_container = QWidget(self)
        self.filmstrip_container.setObjectName("viewerFilmstripContainer")
        filmstrip_layout = QVBoxLayout(self.filmstrip_container)
        filmstrip_layout.setContentsMargins(0, 0, 0, 0)
        filmstrip_layout.setSpacing(2)
        navigation_row = QHBoxLayout()
        navigation_row.setSpacing(4)
        self.previous_image_button = QPushButton("Previous image")
        self.previous_image_button.setObjectName("viewerPreviousImageButton")
        self.previous_image_button.setToolTip("Show the previous image")
        self.previous_image_button.setAccessibleName("Previous image")
        self.previous_image_button.setMinimumHeight(28)
        self.next_image_button = QPushButton("Next image")
        self.next_image_button.setObjectName("viewerNextImageButton")
        self.next_image_button.setToolTip("Show the next image")
        self.next_image_button.setAccessibleName("Next image")
        self.next_image_button.setMinimumHeight(28)
        self.image_position_label = QLabel("0 / 0")
        self.image_position_label.setObjectName("viewerImagePositionLabel")
        navigation_row.addWidget(self.previous_image_button)
        navigation_row.addWidget(self.next_image_button)
        navigation_row.addWidget(self.image_position_label)
        navigation_row.addStretch(1)
        filmstrip_layout.addLayout(navigation_row)
        self.filmstrip = QListWidget()
        self.filmstrip.setObjectName("viewerFilmstrip")
        self.filmstrip.setMaximumHeight(84)
        self.filmstrip.setIconSize(QSize(56, 56))
        self.filmstrip.setUniformItemSizes(True)
        filmstrip_layout.addWidget(self.filmstrip)
        self.filmstrip_container.setVisible(False)
        layout.addWidget(self.filmstrip_container)

        self.metadata_panel = QWidget(self)
        self.metadata_panel.setObjectName("viewerMetadataPanel")
        metadata_grid = QGridLayout(self.metadata_panel)
        metadata_grid.setContentsMargins(4, 4, 4, 4)
        metadata_grid.setHorizontalSpacing(8)
        metadata_grid.setVerticalSpacing(2)
        keys = (
            "Model",
            "Attempt",
            "Timestamp",
            "Elapsed",
            "Actual dimensions",
            "Cost",
            "Attached references",
            "Missing references",
            "Image",
            "Media type",
            "Approval image",
        )
        self.metadata_labels: dict[str, QLabel] = {}
        for row, key in enumerate(keys):
            key_label = QLabel(f"{key}:")
            key_label.setObjectName(f"viewerMetadataKey_{key.replace(' ', '_')}")
            value_label = QLabel("—")
            value_label.setObjectName(f"viewerMetadata_{key.replace(' ', '_')}")
            value_label.setWordWrap(True)
            value_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            metadata_grid.addWidget(key_label, row, 0, Qt.AlignmentFlag.AlignTop)
            metadata_grid.addWidget(value_label, row, 1)
            self.metadata_labels[key] = value_label
        metadata_grid.setColumnStretch(1, 1)
        self.metadata_panel.setVisible(False)
        layout.addWidget(self.metadata_panel, 0)

        self.details_button.toggled.connect(self.metadata_panel.setVisible)

        self.fit_button.clicked.connect(lambda _=False: self.canvas.fit_to_window())
        self.actual_size_button.clicked.connect(
            lambda _=False: self.canvas.actual_size()
        )
        self.zoom_in_button.clicked.connect(lambda _=False: self.canvas.zoom_in())
        self.zoom_out_button.clicked.connect(lambda _=False: self.canvas.zoom_out())
        self.fullscreen_button.clicked.connect(
            lambda _=False: self.canvas.toggle_fullscreen_presentation()
        )
        self.background_selector.currentIndexChanged.connect(
            self._on_background_selector_changed
        )
        self.open_externally_button.clicked.connect(self._request_open_external)
        self.filmstrip.currentRowChanged.connect(self._on_filmstrip_row_changed)
        self.previous_image_button.clicked.connect(
            lambda _=False: self.previous_image()
        )
        self.next_image_button.clicked.connect(lambda _=False: self.next_image())

    # ---- properties ------------------------------------------------------

    @property
    def image_index(self) -> int:
        return self._image_index

    @property
    def filmstrip_items(self) -> tuple[ViewerFilmstripItem, ...]:
        return self._filmstrip_items

    @property
    def attempt(self) -> AttemptRecord | None:
        return self._attempt

    @property
    def selected_image_path(self) -> Path | None:
        if self._image_path is not None:
            return self._image_path
        path = self.canvas.image_path
        return Path(path) if path else None

    @property
    def _image_path(self) -> Path | None:
        if self.canvas.image_path is None:
            return None
        return Path(self.canvas.image_path)

    def metadata(self) -> AttemptMetadata | None:
        return self._metadata

    # ---- loading ---------------------------------------------------------

    def show_attempt(
        self,
        store: ProjectStore,
        set_id: str,
        attempt: AttemptRecord,
        *,
        image_index: int = 0,
    ) -> AttemptMetadata:
        if not isinstance(store, ProjectStore):
            raise TypeError("store must be a ProjectStore")
        if not isinstance(attempt, AttemptRecord):
            raise TypeError("attempt must be an AttemptRecord")
        metadata = attempt_metadata(attempt, image_index=image_index)
        changed_attempt = (
            self._attempt is not attempt
            or self._store is not store
            or self._set_id != set_id
        )
        self._store = store
        self._set_id = set_id
        self._attempt = attempt
        if changed_attempt or not self._filmstrip_items:
            self._rebuild_filmstrip()
        self._display_image(metadata)
        self._sync_filmstrip_row(image_index)
        return metadata

    set_attempt = show_attempt

    def _rebuild_filmstrip(self) -> None:
        if self._store is None or self._set_id is None or self._attempt is None:
            return
        attempt = self._attempt
        attempt_dir = self._store.paths.attempt_dir(
            self._set_id, attempt.asset_id, attempt.attempt_number
        )
        items: list[ViewerFilmstripItem] = []
        self._syncing_filmstrip = True
        try:
            self.filmstrip.blockSignals(True)
            self.filmstrip.clear()
            for index, image in enumerate(attempt.images):
                try:
                    path = safe_join(attempt_dir, image.filename)
                except IntegrityError:
                    path = attempt_dir / image.filename
                item = ViewerFilmstripItem(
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
                list_item.setData(Qt.ItemDataRole.UserRole, index)
                list_item.setToolTip(
                    f"Attempt {attempt.attempt_number} image {index + 1}: "
                    f"{item.filename} ({item.width}x{item.height}, {item.media_type})"
                )
                self.filmstrip.addItem(list_item)

                def on_loaded(pixmap: QPixmap, target=list_item) -> None:
                    try:
                        target.setIcon(QIcon(pixmap))
                    except RuntimeError:
                        pass

                self.canvas.loader.request(
                    path, max_size=(64, 64), on_loaded=on_loaded
                )
            self._filmstrip_items = tuple(items)
            if items:
                self.filmstrip.setCurrentRow(0)
            self.filmstrip_container.setVisible(len(items) > 1)
        finally:
            self.filmstrip.blockSignals(False)
            self._syncing_filmstrip = False

    def _display_image(self, metadata: AttemptMetadata) -> None:
        self._image_index = metadata.image_index
        self._metadata = metadata
        self._update_metadata_labels(metadata)
        if self._store is None or self._set_id is None or self._attempt is None:
            return
        attempt_dir = self._store.paths.attempt_dir(
            self._set_id, self._attempt.asset_id, self._attempt.attempt_number
        )
        try:
            image_path = safe_join(attempt_dir, metadata.filename)
        except IntegrityError:
            image_path = attempt_dir / metadata.filename
        self.canvas.set_image(image_path)
        self.open_externally_button.setEnabled(image_path.is_file())
        self._update_image_navigation()
        self.image_changed.emit(metadata.image_index)

    def _update_image_navigation(self) -> None:
        count = len(self._filmstrip_items)
        if count:
            self.image_position_label.setText(
                f"{self._image_index + 1} / {count}"
            )
        else:
            self.image_position_label.setText("0 / 0")
        multiple = count > 1
        self.previous_image_button.setEnabled(multiple)
        self.next_image_button.setEnabled(multiple)

    def _sync_filmstrip_row(self, row: int) -> None:
        self._syncing_filmstrip = True
        try:
            self.filmstrip.blockSignals(True)
            if 0 <= row < self.filmstrip.count():
                self.filmstrip.setCurrentRow(row)
            else:
                self.filmstrip.setCurrentRow(-1)
        finally:
            self.filmstrip.blockSignals(False)
            self._syncing_filmstrip = False
        self._update_image_navigation()

    def _on_filmstrip_row_changed(self, row: int) -> None:
        if self._syncing_filmstrip:
            return
        if (
            self._attempt is None
            or self._store is None
            or self._set_id is None
        ):
            return
        if row < 0 or row >= len(self._attempt.images):
            return
        if row == self._image_index and self._metadata is not None:
            self._update_image_navigation()
            return
        metadata = attempt_metadata(self._attempt, image_index=row)
        self._display_image(metadata)

    def current_filmstrip_row(self) -> int:
        return self.filmstrip.currentRow()

    def select_image(self, index: int) -> bool:
        if self._attempt is None or index < 0 or index >= len(self._attempt.images):
            return False
        if self.filmstrip.currentRow() == index:
            self._on_filmstrip_row_changed(index)
        else:
            self.filmstrip.setCurrentRow(index)
        return True

    def select_filmstrip_index(self, row: int) -> bool:
        return self.select_image(row)

    def next_image(self) -> None:
        count = len(self._filmstrip_items)
        if count <= 0:
            return
        current = self.filmstrip.currentRow()
        target = 0 if current < 0 else (current + 1) % count
        self.select_image(target)

    def previous_image(self) -> None:
        count = len(self._filmstrip_items)
        if count <= 0:
            return
        current = self.filmstrip.currentRow()
        target = count - 1 if current < 0 else (current - 1) % count
        self.select_image(target)

    def clear(self) -> None:
        self._store = None
        self._set_id = None
        self._attempt = None
        self._image_index = 0
        self._metadata = None
        self._filmstrip_items = ()
        self._syncing_filmstrip = True
        try:
            self.filmstrip.blockSignals(True)
            self.filmstrip.clear()
            self.filmstrip_container.setVisible(False)
        finally:
            self.filmstrip.blockSignals(False)
            self._syncing_filmstrip = False
        self.image_position_label.setText("0 / 0")
        self.previous_image_button.setEnabled(False)
        self.next_image_button.setEnabled(False)
        self.canvas.clear_image()
        self.summary_label.setText("No image")
        for label in self.metadata_labels.values():
            label.setText("—")
        self.open_externally_button.setEnabled(False)

    def _update_metadata_labels(self, metadata: AttemptMetadata) -> None:
        for key, value in metadata.rows():
            label = self.metadata_labels.get(key)
            if label is not None:
                label.setText(value)
        self.summary_label.setText(
            f"Attempt {metadata.attempt_number} · {metadata.model} · "
            f"{metadata.width}x{metadata.height} · {metadata.cost_text}"
        )

    # ---- controls --------------------------------------------------------

    def set_background(self, mode: str, color: str | None = None) -> None:
        previous = self.canvas.background_mode
        self.canvas.set_background_mode(mode, color=color)
        index = self.background_selector.findData(mode)
        if index >= 0 and self.background_selector.currentIndex() != index:
            self.background_selector.blockSignals(True)
            try:
                self.background_selector.setCurrentIndex(index)
            finally:
                self.background_selector.blockSignals(False)
        if self.canvas.background_mode != previous:
            self.background_changed.emit(self.canvas.background_mode)

    def _on_background_selector_changed(self, index: int) -> None:
        mode = self.background_selector.itemData(index)
        if isinstance(mode, str):
            self.canvas.set_background_mode(mode)
            self.background_changed.emit(mode)

    def _request_open_external(self) -> None:
        path = self.selected_image_path
        if path is not None:
            self.open_external_requested.emit(str(path))


# ---------------------------------------------------------------------------
# Safe external launch
# ---------------------------------------------------------------------------


def launch_external_viewer(path: Path | str, viewer: str | None) -> bool:
    """Open ``path`` in a configured viewer or the desktop default.

    ``viewer`` is treated as the exact executable path (never split or passed
    to a shell); the image path is always a separate argument.
    """

    source = Path(path)
    try:
        if not source.is_file():
            return False
    except OSError:
        return False
    if viewer is not None and str(viewer).strip() != "":
        program = str(viewer)
        try:
            result = QProcess.startDetached(program, [str(source)])
        except Exception:
            return False
        if isinstance(result, tuple):
            result = result[0] if result else False
        return bool(result)
    try:
        result = QDesktopServices.openUrl(QUrl.fromLocalFile(str(source)))
    except Exception:
        return False
    return bool(result)
