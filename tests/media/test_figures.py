"""Transparent sprite figure measurement tests."""

from __future__ import annotations

import binascii
import struct
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.media import FigureRows, figure_rows


def encode(image: Image.Image, fmt: str = "PNG", **options) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format=fmt, **options)
    return buffer.getvalue()


def fill_rows(image: Image.Image, start: int, end: int, *, alpha: int = 255) -> None:
    for row in range(start, end + 1):
        image.putpixel((10, row), (90, 80, 70, alpha))


def huge_png_header(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = binascii.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def staged_bottom(
    height_cm: float, image_height: int, rows: FigureRows
) -> float:
    """Approved sprite staging formula from the Exit Wound specification."""

    crown_y = 1080 - (height_cm - 94.0) * 9.85
    zoom = (9.85 * height_cm / 7.5) / (0.23 * image_height)
    return crown_y + (rows.base_row + 1 - rows.crown_row) * zoom


def test_figure_rows_measures_crown_and_base_from_transparent_pixels(tmp_path):
    image = Image.new("RGBA", (40, 100), (0, 0, 0, 0))
    image.putpixel((5, 3), (255, 255, 255, 255))  # stray speck
    fill_rows(image, 20, 95, alpha=200)
    image.putpixel((21, 97), (255, 255, 255, 100))  # below half opaque
    path = tmp_path / "sprite.png"
    path.write_bytes(encode(image))

    assert figure_rows(path) == FigureRows(crown_row=20, base_row=95)


def test_crown_requires_eight_consecutive_opaque_rows(tmp_path):
    image = Image.new("RGBA", (20, 120), (0, 0, 0, 0))
    fill_rows(image, 10, 16)  # only seven rows: a speck, not a crown
    fill_rows(image, 30, 90)
    path = tmp_path / "sprite.png"
    path.write_bytes(encode(image))

    rows = figure_rows(path)
    assert rows == FigureRows(crown_row=30, base_row=90)


def test_figure_rows_returns_none_without_alpha_or_without_a_figure(tmp_path):
    opaque = tmp_path / "opaque.png"
    opaque.write_bytes(encode(Image.new("RGB", (20, 40), (1, 2, 3))))
    assert figure_rows(opaque) is None

    empty = tmp_path / "empty.png"
    empty.write_bytes(encode(Image.new("RGBA", (20, 40), (0, 0, 0, 0))))
    assert figure_rows(empty) is None

    faint = tmp_path / "faint.png"
    image = Image.new("RGBA", (20, 40), (0, 0, 0, 0))
    fill_rows(image, 0, 39, alpha=127)
    faint.write_bytes(encode(image))
    assert figure_rows(faint) is None


def test_figure_rows_refuses_missing_or_unreadable_files(tmp_path):
    with pytest.raises(IntegrityError):
        figure_rows(tmp_path / "missing.png")

    junk = tmp_path / "junk.png"
    junk.write_bytes(b"not an image")
    with pytest.raises(IntegrityError):
        figure_rows(junk)


def test_figure_rows_blocks_decompression_bombs_without_mutating_global_limit(tmp_path):
    path = tmp_path / "bomb.png"
    path.write_bytes(huge_png_header(10_000, 10_000))
    limit_before = Image.MAX_IMAGE_PIXELS
    with pytest.raises(IntegrityError):
        figure_rows(path)
    assert Image.MAX_IMAGE_PIXELS == limit_before


def test_staged_figure_ending_at_row_1080_passes_and_one_below_it_ends_below(tmp_path):
    # CH-RH is 161 cm; a 280-row canvas with a 201-row figure stages exactly to
    # the screen bottom: crown_y = 1080 - (161 - 94) * 9.85 = 420.05,
    # zoom = (9.85 * 161 / 7.5) / (0.23 * 280), 420.05 + 201 * zoom = 1080.0.
    passing = Image.new("RGBA", (20, 280), (0, 0, 0, 0))
    fill_rows(passing, 20, 220)
    passing_path = tmp_path / "passing.png"
    passing_path.write_bytes(encode(passing))

    failing = Image.new("RGBA", (20, 280), (0, 0, 0, 0))
    fill_rows(failing, 20, 219)
    failing_path = tmp_path / "failing.png"
    failing_path.write_bytes(encode(failing))

    passing_rows = figure_rows(passing_path)
    failing_rows = figure_rows(failing_path)

    assert passing_rows == FigureRows(crown_row=20, base_row=220)
    assert failing_rows == FigureRows(crown_row=20, base_row=219)

    passing_bottom = staged_bottom(161.0, 280, passing_rows)
    failing_bottom = staged_bottom(161.0, 280, failing_rows)

    assert passing_bottom == 1080.0
    assert passing_bottom >= 1080.0
    assert failing_bottom < 1080.0


def test_figure_rows_works_for_transparent_webp(tmp_path):
    image = Image.new("RGBA", (24, 80), (0, 0, 0, 0))
    fill_rows(image, 12, 79)
    path = tmp_path / "sprite.webp"
    path.write_bytes(encode(image, "WEBP", lossless=True))

    assert figure_rows(path) == FigureRows(crown_row=12, base_row=79)


def test_figure_rows_value_object_validates_fields():
    rows = FigureRows(0, 0)
    assert (rows.crown_row, rows.base_row) == (0, 0)
    with pytest.raises(ValidationFailed):
        FigureRows(-1, 2)
    with pytest.raises(ValidationFailed):
        FigureRows(5, 4)
    with pytest.raises(ValidationFailed):
        FigureRows(True, 4)  # type: ignore[arg-type]
    with pytest.raises((AttributeError, TypeError)):
        rows.crown_row = 1  # type: ignore[misc]
