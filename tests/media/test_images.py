"""Image signature sniffing, inspection, and alpha detection tests."""

from __future__ import annotations

import binascii
import struct
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.media import ImageInfo, read_image_info, signature_media_type, sniff_media_type


def encode(image: Image.Image, fmt: str, **options) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format=fmt, **options)
    return buffer.getvalue()


PNG = encode(Image.new("RGB", (5, 4), (10, 20, 30)), "PNG")
JPEG = encode(Image.new("RGB", (6, 5), (40, 50, 60)), "JPEG", quality=85)
WEBP = encode(Image.new("RGB", (7, 6), (70, 80, 90)), "WEBP", lossless=True)


def huge_png_header(width: int, height: int) -> bytes:
    """A signature/IHDR/IEND-only PNG whose header is a decompression bomb."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = binascii.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def test_signature_sniffing_identifies_png_jpeg_and_webp_bytes():
    assert signature_media_type(PNG) == "image/png"
    assert signature_media_type(JPEG) == "image/jpeg"
    assert signature_media_type(WEBP) == "image/webp"
    assert signature_media_type(b"not an image") is None
    assert signature_media_type(b"") is None


def test_sniff_media_type_prefers_bytes_over_suffix_and_refuses_unknown_bytes():
    assert sniff_media_type(PNG, ".png") == "image/png"
    assert sniff_media_type(PNG, ".jpg") == "image/png"
    assert sniff_media_type(JPEG, ".webp") == "image/jpeg"
    assert sniff_media_type(WEBP, ".png") == "image/webp"
    # Unrecognized bytes are never turned into a media type by a suffix.
    assert sniff_media_type(b"not an image", ".png") is None
    assert sniff_media_type(b"not an image", ".webp") is None
    assert sniff_media_type(b"not an image", ".gif") is None


def test_sniff_media_type_validates_arguments():
    with pytest.raises(ValidationFailed):
        sniff_media_type("not bytes", ".png")  # type: ignore[arg-type]
    with pytest.raises(ValidationFailed):
        sniff_media_type(PNG, None)  # type: ignore[arg-type]


def test_read_image_info_reports_actual_format_dimensions_and_suffix_mismatch(tmp_path):
    path = tmp_path / "mislabelled.webp"
    path.write_bytes(PNG)

    info = read_image_info(path)

    assert isinstance(info, ImageInfo)
    assert info.width == 5
    assert info.height == 4
    assert info.dimensions == (5, 4)
    assert info.mode == "RGB"
    assert info.format == "PNG"
    assert info.media_type == "image/png"
    assert info.has_alpha is False
    assert info.has_transparency is False
    assert info.icc_profile is None
    assert info.has_icc_profile is False
    assert info.suffix_media_type == "image/webp"
    assert info.media_type_mismatch is True
    assert info.path == path


@pytest.mark.parametrize(
    ("data", "suffix", "media_type", "format_name", "size"),
    [
        (PNG, ".png", "image/png", "PNG", (5, 4)),
        (JPEG, ".jpg", "image/jpeg", "JPEG", (6, 5)),
        (WEBP, ".webp", "image/webp", "WEBP", (7, 6)),
    ],
)
def test_read_image_info_detects_each_supported_format(
    tmp_path, data, suffix, media_type, format_name, size
):
    path = tmp_path / f"image{suffix}"
    path.write_bytes(data)

    info = read_image_info(path)

    assert info.media_type == media_type
    assert info.format == format_name
    assert (info.width, info.height) == size
    assert info.suffix_media_type == media_type
    assert info.media_type_mismatch is False


def test_alpha_detection_uses_pixels_and_mode_not_the_png_suffix(tmp_path):
    opaque_rgb = tmp_path / "opaque.png"
    opaque_rgb.write_bytes(encode(Image.new("RGB", (3, 3), (1, 2, 3)), "PNG"))

    transparent_rgba = tmp_path / "transparent.png"
    image = Image.new("RGBA", (3, 3), (10, 20, 30, 255))
    image.putpixel((1, 1), (40, 50, 60, 0))
    transparent_rgba.write_bytes(encode(image, "PNG"))

    channel_only_rgba = tmp_path / "opaque-alpha.png"
    channel_only_rgba.write_bytes(
        encode(Image.new("RGBA", (3, 3), (10, 20, 30, 255)), "PNG")
    )

    palette = Image.new("P", (3, 3), 0)
    palette.putpalette([10, 20, 30, 200, 210, 220])
    palette_transparent = tmp_path / "palette.png"
    palette_transparent.write_bytes(encode(palette, "PNG", transparency=0))

    rgb_info = read_image_info(opaque_rgb)
    assert rgb_info.has_alpha is False
    assert rgb_info.has_transparency is False

    rgba_info = read_image_info(transparent_rgba)
    assert rgba_info.mode == "RGBA"
    assert rgba_info.has_alpha is True
    assert rgba_info.has_transparency is True

    channel_info = read_image_info(channel_only_rgba)
    assert channel_info.has_alpha is True
    assert channel_info.has_transparency is False

    palette_info = read_image_info(palette_transparent)
    assert palette_info.mode == "P"
    assert palette_info.has_alpha is True
    assert palette_info.has_transparency is True


def test_read_image_info_preserves_icc_profile_bytes(tmp_path):
    profile = b"fake-icc-profile-bytes\x00\x01\x02\xff"
    path = tmp_path / "profiled.png"
    path.write_bytes(
        encode(Image.new("RGBA", (4, 4), (1, 2, 3, 128)), "PNG", icc_profile=profile)
    )

    info = read_image_info(path)

    assert info.icc_profile == profile
    assert info.has_icc_profile is True


def test_read_image_info_refuses_unreadable_or_missing_images(tmp_path):
    missing = tmp_path / "missing.png"
    with pytest.raises(IntegrityError):
        read_image_info(missing)

    junk = tmp_path / "junk.png"
    junk.write_bytes(b"not an image")
    with pytest.raises(IntegrityError):
        read_image_info(junk)

    truncated = tmp_path / "truncated.png"
    truncated.write_bytes(PNG[:20])
    with pytest.raises(IntegrityError):
        read_image_info(truncated)

    # A Pillow-readable format outside PNG/JPEG/WebP is still not accepted.
    gif = tmp_path / "image.gif"
    gif.write_bytes(encode(Image.new("RGB", (2, 2), (1, 2, 3)), "GIF"))
    with pytest.raises(IntegrityError):
        read_image_info(gif)


@pytest.mark.parametrize("dimensions", [(10_000, 10_000), (30_000, 30_000)])
def test_read_image_info_blocks_decompression_bombs_without_mutating_global_limit(
    tmp_path, dimensions
):
    path = tmp_path / "bomb.png"
    path.write_bytes(huge_png_header(*dimensions))
    limit_before = Image.MAX_IMAGE_PIXELS
    with pytest.raises(IntegrityError):
        read_image_info(path)
    assert Image.MAX_IMAGE_PIXELS == limit_before


def test_image_info_is_frozen_and_has_alias_properties():
    info = ImageInfo(
        path=Path("image.png"),
        media_type="image/png",
        format="PNG",
        width=2,
        height=3,
        mode="RGBA",
        has_alpha=True,
        has_transparency=True,
        icc_profile=b"icc",
        suffix_media_type="image/png",
    )
    assert info.dimensions == (2, 3)
    assert info.has_icc_profile is True
    with pytest.raises((AttributeError, TypeError)):
        info.width = 4  # type: ignore[misc]
