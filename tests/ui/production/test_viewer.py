"""Tests for image inspection, metadata display, and attempt comparison."""

from __future__ import annotations

import hashlib
import threading
import time
from decimal import Decimal
from io import BytesIO

from PIL import Image
from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from assetgen.domain.attempts import AttemptReference
from assetgen.generation import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.ui.production import viewer as viewer_module
from assetgen.ui.production.comparison import (
    MODE_DIVIDER,
    MODE_SIDE_BY_SIDE,
    AttemptComparison,
)
from assetgen.ui.production.viewer import (
    ALPHA_BACKGROUND_MODES,
    AttemptViewer,
    ImageCanvas,
    ImageLoader,
    attempt_metadata,
)
from assetgen.ui.theme import DARK_THEME, LIGHT_THEME, ThemeManager


def _png(size=(32, 24), color=(220, 40, 40, 255), mode="RGBA") -> bytes:
    buffer = BytesIO()
    Image.new(mode, size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _webp(size=(24, 16), color=(40, 220, 40, 255)) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="WEBP", lossless=True)
    return buffer.getvalue()


def _write(tmp_path, name: str, data: bytes):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_image_canvas_decodes_off_gui_thread_caches_and_does_not_block_close(
    qapp, tmp_path, wait_until, monkeypatch
):
    image_path = _write(tmp_path, "sample.png", _png((40, 24)))
    original_decode = viewer_module.decode_image_file
    decode_threads: list[int] = []
    decode_calls: list[tuple[str, object]] = []

    def recording_decode(path, max_size=None):
        decode_threads.append(threading.get_ident())
        decode_calls.append((str(path), max_size))
        return original_decode(path, max_size=max_size)

    monkeypatch.setattr(viewer_module, "decode_image_file", recording_decode)

    loader = ImageLoader(max_threads=1)
    canvas = ImageCanvas(loader=loader)
    canvas.resize(160, 120)
    canvas.show()
    loaded_threads: list[int] = []
    canvas.image_loaded.connect(
        lambda _path: loaded_threads.append(threading.get_ident())
    )

    started = time.monotonic()
    canvas.set_image(image_path)
    # Decoding must be asynchronous; set_image returns before the worker.
    assert time.monotonic() - started < 0.5
    assert canvas.image_path == str(image_path)

    wait_until(lambda: canvas.has_image)
    assert canvas.image_size == QSize(40, 24)
    assert canvas.pixmap is not None and not canvas.pixmap.isNull()
    assert decode_threads
    assert decode_threads[-1] != threading.get_ident()
    assert loaded_threads
    assert loaded_threads[-1] == threading.get_ident()
    assert len(decode_calls) == 1

    # A second canvas or request reuses the cached pixmap without re-decoding.
    second = ImageCanvas(loader=loader)
    second.set_image(image_path)
    assert second.has_image
    assert len(decode_calls) == 1
    second.close()
    canvas.close()

    # Close never waits for a blocked decode worker.
    slow_path = _write(tmp_path, "slow.png", _png((8, 8)))
    gate = threading.Event()
    entered = threading.Event()

    def blocked_decode(path, max_size=None):
        entered.set()
        gate.wait(5)
        return original_decode(path, max_size=max_size)

    monkeypatch.setattr(viewer_module, "decode_image_file", blocked_decode)
    slow_loader = ImageLoader(max_threads=1)
    slow_canvas = ImageCanvas(loader=slow_loader)
    slow_canvas.set_image(slow_path)
    wait_until(entered.is_set)
    close_started = time.monotonic()
    slow_canvas.close()
    assert time.monotonic() - close_started < 0.5
    gate.set()
    # Let the worker finish cleanly before the test tears down.
    wait_until(lambda: not slow_loader.has_pending_requests(), timeout=3)


def test_image_canvas_fit_actual_size_zoom_pan_and_fullscreen_presentation(
    qapp, tmp_path
):
    image_path = _write(tmp_path, "large.png", _png((800, 400)))
    canvas = ImageCanvas(loader=ImageLoader(max_threads=1))
    canvas.resize(400, 300)
    canvas.show()
    qapp.processEvents()
    canvas.set_pixmap(QPixmap(str(image_path)))
    assert canvas.has_image
    assert canvas.image_size == QSize(800, 400)

    canvas.fit_to_window()
    qapp.processEvents()
    assert canvas.is_fit_mode
    fit_scale = canvas.zoom_factor
    assert 0.35 <= fit_scale <= 0.60
    assert abs(canvas.transform().m11() - fit_scale) < 1e-6

    canvas.actual_size()
    qapp.processEvents()
    assert not canvas.is_fit_mode
    assert abs(canvas.zoom_factor - 1.0) < 1e-6

    canvas.set_zoom(2.0)
    qapp.processEvents()
    assert abs(canvas.zoom_factor - 2.0) < 1e-6
    canvas.zoom_in()
    assert canvas.zoom_factor > 2.0
    zoomed = canvas.zoom_factor
    canvas.zoom_out()
    assert canvas.zoom_factor < zoomed
    canvas.set_zoom(2.0)
    qapp.processEvents()

    before = canvas.view_state().center
    canvas.pan_by(-40, -30)
    qapp.processEvents()
    after = canvas.view_state().center
    assert after != before
    center_x, center_y = after.x(), after.y()
    canvas.set_view_state(canvas.view_state().__class__(2.0, after))
    qapp.processEvents()
    assert abs(canvas.view_state().center.x() - center_x) < 1e-6
    assert abs(canvas.view_state().center.y() - center_y) < 1e-6

    presentation = canvas.enter_fullscreen_presentation()
    qapp.processEvents()
    assert isinstance(presentation, QWidget)
    assert canvas.is_fullscreen_presentation is True
    assert presentation.isVisible()
    assert presentation.canvas.image_path == canvas.image_path
    QTest.keyClick(presentation, Qt.Key.Key_Escape)
    qapp.processEvents()
    assert canvas.is_fullscreen_presentation is False
    assert not presentation.isVisible()

    canvas.close()


def test_image_canvas_alpha_background_modes_and_custom_solid(
    qapp, tmp_path, wait_until
):
    ThemeManager.apply("light")
    try:
        transparent = _write(tmp_path, "transparent.png", _png((16, 16), (0, 0, 0, 0)))
        canvas = ImageCanvas(loader=ImageLoader(max_threads=1))
        canvas.resize(96, 96)
        canvas.show()
        qapp.processEvents()
        canvas.set_image(transparent)
        wait_until(lambda: canvas.has_image)
        canvas.fit_to_window()
        qapp.processEvents()

        assert ALPHA_BACKGROUND_MODES == (
            "checkerboard",
            "light",
            "dark",
            "custom",
        )
        assert canvas.background_mode == "checkerboard"

        canvas.set_background_mode("checkerboard")
        canvas.repaint()
        qapp.processEvents()
        checker = canvas.grab().toImage()
        token_a = QColor(ThemeManager.tokens()["surface_alt"]).name()
        token_b = QColor(ThemeManager.tokens()["surface_raised"]).name()
        first = checker.pixelColor(2, 2).name()
        second = checker.pixelColor(14, 2).name()
        assert {first, second} == {token_a, token_b}
        assert first != second

        canvas.set_background_mode("light")
        canvas.repaint()
        qapp.processEvents()
        light_pixel = canvas.grab().toImage().pixelColor(50, 50).name()
        assert light_pixel == QColor(LIGHT_THEME["surface_raised"]).name()

        canvas.set_background_mode("dark")
        canvas.repaint()
        qapp.processEvents()
        dark_pixel = canvas.grab().toImage().pixelColor(50, 50).name()
        assert dark_pixel == QColor(DARK_THEME["surface_alt"]).name()
        assert light_pixel != dark_pixel

        canvas.set_background_mode("custom", color="#123456")
        canvas.repaint()
        qapp.processEvents()
        custom_pixel = canvas.grab().toImage().pixelColor(50, 50).name()
        assert custom_pixel == "#123456"
        assert canvas.custom_background_color.name() == "#123456"
        canvas.close()
    finally:
        ThemeManager.apply("system")


def test_attempt_viewer_shows_all_metadata_and_selects_additional_images(
    qapp, make_store, asset_factory, wait_until, tmp_path
):
    store = make_store(
        (
            asset_factory("A", references=("REF-1", "REF-2")),
            asset_factory("REF-1", order=20),
            asset_factory("REF-2", order=30),
        )
    )
    primary = _png((64, 48), (200, 10, 10, 255))
    additional = _webp((20, 16), (10, 200, 10, 255))
    recorder = AttemptRecorder(store)
    handle = recorder.begin("original", "A", prompt="Exact prompt", attempt_number=1)
    record = recorder.complete(
        handle,
        provider="openrouter",
        model="test/model",
        elapsed_s=2.5,
        cost_usd=Decimal("0.0125"),
        images=(
            ProviderImage(primary, "image/png"),
            ProviderImage(additional, "image/webp"),
        ),
        attached_references=(
            AttemptReference(
                asset_id="REF-1",
                sha256=hashlib.sha256(primary).hexdigest(),
                media_type="image/png",
                export_path="sets/original/exports/REF-1.png",
            ),
        ),
        missing_references=("REF-2",),
    )

    metadata = attempt_metadata(record)
    assert metadata.model == "test/model"
    assert metadata.attempt_number == 1
    assert metadata.timestamp == record.completed_at
    assert metadata.elapsed_s == 2.5
    assert (metadata.width, metadata.height) == (64, 48)
    assert metadata.cost_text == "known ($0.0125)"
    assert metadata.attached_references == ("REF-1",)
    assert metadata.missing_references == ("REF-2",)
    assert metadata.filename == "01.png"
    assert metadata.is_primary is True

    viewer = AttemptViewer(loader=ImageLoader(max_threads=1))
    viewer.resize(640, 520)
    viewer.show()
    viewer.show_attempt(store, "original", record)
    wait_until(lambda: viewer.canvas.has_image)
    qapp.processEvents()

    assert viewer.image_index == 0
    assert viewer.metadata().filename == "01.png"
    assert viewer.canvas.height() >= 360
    assert viewer.details_button.text() == "Details"
    assert viewer.details_button.isChecked() is False
    assert viewer.metadata_panel.isHidden()
    summary = viewer.summary_label.text()
    assert "Attempt 1" in summary
    assert "test/model" in summary
    assert "64x48" in summary
    labels = {key: label.text() for key, label in viewer.metadata_labels.items()}
    assert "test/model" in labels["Model"]
    assert "1" in labels["Attempt"]
    assert record.completed_at in labels["Timestamp"]
    assert "2.50" in labels["Elapsed"]
    assert "64x48" in labels["Actual dimensions"]
    assert labels["Cost"] == "known ($0.0125)"
    assert "REF-1" in labels["Attached references"]
    assert "REF-2" in labels["Missing references"]
    assert viewer.canvas.image_path.endswith("01.png")

    viewer.details_button.click()
    qapp.processEvents()
    assert not viewer.metadata_panel.isHidden()
    viewer.details_button.click()
    qapp.processEvents()
    assert viewer.metadata_panel.isHidden()

    viewer.show_attempt(store, "original", record, image_index=1)
    wait_until(lambda: viewer.canvas.image_path.endswith("02.webp"))
    wait_until(lambda: viewer.canvas.has_image)
    qapp.processEvents()
    assert viewer.image_index == 1
    meta_extra = viewer.metadata()
    assert meta_extra.filename == "02.webp"
    assert (meta_extra.width, meta_extra.height) == (20, 16)
    assert meta_extra.is_primary is False
    assert meta_extra.approval_primary_index == 0
    assert meta_extra.approval_primary_filename == "01.png"
    assert "02.webp" in viewer.metadata_labels["Image"].text()
    assert "01.png" in viewer.metadata_labels["Approval image"].text()
    assert "Additional" in viewer.metadata_labels["Image"].text()
    viewer.close()


def test_attempt_viewer_single_attempt_filmstrip_navigates_all_images(
    qapp, make_store, asset_factory, add_attempt, wait_until
):
    store = make_store((asset_factory("A"),))
    primary = _png((32, 24), (210, 40, 40, 255))
    extra = _webp((20, 16), (40, 210, 40, 255))
    record = add_attempt(
        store,
        "A",
        number=1,
        images=(
            ProviderImage(primary, "image/png"),
            ProviderImage(extra, "image/webp"),
        ),
    )

    viewer = AttemptViewer(loader=ImageLoader(max_threads=1))
    viewer.resize(640, 520)
    viewer.show()
    viewer.show_attempt(store, "original", record)
    wait_until(lambda: viewer.canvas.has_image)
    qapp.processEvents()

    assert viewer.filmstrip_container.isVisible()
    assert viewer.canvas.height() >= 220
    assert viewer.filmstrip.count() == 2
    assert [item.filename for item in viewer.filmstrip_items] == [
        "01.png",
        "02.webp",
    ]
    assert viewer.filmstrip_items[0].is_primary is True
    assert viewer.filmstrip_items[1].is_primary is False
    assert viewer.filmstrip_container.isVisible()
    assert viewer.previous_image_button.isEnabled()
    assert viewer.next_image_button.isEnabled()
    assert viewer.image_position_label.text() == "1 / 2"

    viewer.filmstrip.setCurrentRow(1)
    qapp.processEvents()
    wait_until(lambda: viewer.canvas.image_path.endswith("02.webp"))
    wait_until(lambda: viewer.canvas.has_image)
    assert viewer.image_index == 1
    assert viewer.metadata().filename == "02.webp"
    assert viewer.metadata().is_primary is False
    assert viewer.metadata().approval_primary_filename == "01.png"
    assert viewer.image_position_label.text() == "2 / 2"

    viewer.next_image()
    qapp.processEvents()
    assert viewer.image_index == 0
    wait_until(lambda: viewer.canvas.image_path.endswith("01.png"))
    viewer.previous_image()
    qapp.processEvents()
    assert viewer.image_index == 1
    wait_until(lambda: viewer.canvas.image_path.endswith("02.webp"))
    viewer.close()


def test_attempt_viewer_summary_and_collapsed_metadata_keep_canvas_large(
    qapp, make_store, asset_factory, add_attempt, wait_until
):
    store = make_store((asset_factory("A"),))
    record = add_attempt(store, "A", number=1, cost=Decimal("0.0125"))

    viewer = AttemptViewer(loader=ImageLoader(max_threads=1))
    viewer.resize(700, 560)
    viewer.show()
    viewer.show_attempt(store, "original", record)
    wait_until(lambda: viewer.canvas.has_image)
    qapp.processEvents()

    assert viewer.metadata_panel.isHidden()
    assert viewer.canvas.height() >= 400
    summary = viewer.summary_label.text()
    assert "Attempt 1" in summary
    assert "test/model" in summary
    if record.cost_usd is not None:
        assert "known ($0.0125)" in summary
    else:
        assert "unknown" in summary
    viewer.close()


def test_attempt_comparison_synchronized_zoom_pan_modes_drag_and_filmstrip(
    qapp, make_store, asset_factory, add_attempt, wait_until
):
    store = make_store((asset_factory("A"),))
    first_image = _png((800, 600), (200, 20, 20, 255))
    second_image = _png((800, 600), (20, 200, 20, 255))
    third_image = _webp((640, 480), (20, 20, 200, 255))
    attempt1 = add_attempt(
        store,
        "A",
        number=1,
        images=(ProviderImage(first_image, "image/png"),),
    )
    attempt2 = add_attempt(
        store,
        "A",
        number=2,
        images=(
            ProviderImage(second_image, "image/png"),
            ProviderImage(third_image, "image/webp"),
        ),
    )

    comparison = AttemptComparison(loader=ImageLoader(max_threads=2))
    comparison.resize(900, 700)
    comparison.show()
    qapp.processEvents()
    comparison.set_attempts(store, attempt1, attempt2)
    wait_until(
        lambda: comparison.left_canvas.has_image and comparison.right_canvas.has_image
    )
    qapp.processEvents()

    assert comparison.mode == MODE_SIDE_BY_SIDE
    left = comparison.left_canvas
    right = comparison.right_canvas
    assert left is comparison.side_left_canvas
    assert right is comparison.side_right_canvas

    left.zoom_in()
    qapp.processEvents()
    assert left.zoom_factor > 1.0 or left.zoom_factor != 1.0
    assert abs(left.zoom_factor - right.zoom_factor) < 1e-6
    left.set_zoom(2.0)
    qapp.processEvents()
    assert abs(left.zoom_factor - 2.0) < 1e-6
    assert abs(right.zoom_factor - 2.0) < 1e-6

    before = left.view_state()
    left.pan_by(-60, -40)
    qapp.processEvents()
    after = left.view_state()
    assert after.center != before.center
    assert abs(after.center.x() - right.view_state().center.x()) < 1e-3
    assert abs(after.center.y() - right.view_state().center.y()) < 1e-3

    # Filmstrip includes every returned image of both attempts.
    assert comparison.filmstrip.count() == 3
    texts = [
        comparison.filmstrip.item(row).text()
        for row in range(comparison.filmstrip.count())
    ]
    assert any("Attempt 1" in text and "01.png" in text for text in texts)
    assert any("Attempt 2" in text and "01.png" in text for text in texts)
    assert any("Attempt 2" in text and "02.webp" in text for text in texts)
    assert comparison.filmstrip_items[0].attempt_number == 1
    assert comparison.filmstrip_items[0].is_primary is True
    assert [
        (item.attempt_number, item.image_index, item.filename)
        for item in comparison.filmstrip_items
    ] == [(1, 0, "01.png"), (2, 0, "01.png"), (2, 1, "02.webp")]

    comparison.select_filmstrip_index(2)
    qapp.processEvents()
    assert comparison.selected_image_index(2) == 1
    candidate = comparison.approval_candidate()
    assert candidate.attempt_number == 2
    assert candidate.primary_image_index == 0
    assert candidate.primary_image_filename == "01.png"

    comparison.next_image()
    assert comparison.current_filmstrip_row() == 0
    comparison.previous_image()
    assert comparison.current_filmstrip_row() == 2

    # Divider mode: before/after canvases and draggable divider handle.
    comparison.set_mode(MODE_DIVIDER)
    qapp.processEvents()
    assert comparison.mode == MODE_DIVIDER
    view = comparison.divider_view
    assert view.isVisible()
    assert not comparison.side_by_side_page.isVisible()
    assert comparison.left_canvas is comparison.divider_before_canvas
    assert comparison.right_canvas is comparison.divider_after_canvas
    assert comparison.divider_before_canvas.image_path.endswith("01.png")
    assert comparison.divider_after_canvas.image_path.endswith("01.png")

    width = max(view.width(), 100)
    view.set_divider_position(width // 2)
    qapp.processEvents()
    assert view.divider_position == width // 2
    assert view.handle.isVisible()
    assert not view.after_canvas.mask().isEmpty()

    handle = view.handle
    start = QPoint(handle.width() // 2, handle.height() // 2)
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    QTest.mouseMove(handle, QPoint(start.x() + 45, start.y()), 10)
    QTest.mouseRelease(
        handle,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        QPoint(start.x() + 45, start.y()),
    )
    qapp.processEvents()
    assert view.divider_position > width // 2

    comparison.divider_before_canvas.set_zoom(2.0)
    qapp.processEvents()
    assert abs(
        comparison.divider_before_canvas.zoom_factor
        - comparison.divider_after_canvas.zoom_factor
    ) < 1e-6
    comparison.close()
