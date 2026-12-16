"""Lossless export, pixel verification, and approval-validator contract tests."""

from __future__ import annotations

import binascii
import hashlib
import struct
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.export import (
    ApprovalValidator,
    ExportResult,
    LosslessExporter,
    ValidationFinding,
)
from assetgen.export import lossless as lossless_module


def encode(image: Image.Image, fmt: str, **options) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format=fmt, **options)
    return buffer.getvalue()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decode(data: bytes) -> tuple[str, tuple[int, int], Image.Image]:
    with Image.open(BytesIO(data)) as image:
        image.load()
        return image.format or "", image.size, image.copy()


def gradient(mode: str, width: int = 37, height: int = 23) -> Image.Image:
    image = Image.new(mode, (width, height))
    channels = len(mode)
    image.putdata(
        [
            (x * 7 % 256, y * 11 % 256, (x * y) % 256, 0 if x < 5 else 255)[:channels]
            for y in range(height)
            for x in range(width)
        ]
    )
    return image


def huge_png_header(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = binascii.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def temp_siblings(directory: Path, destination: Path) -> list[Path]:
    return sorted(directory.glob(f".{destination.name}.*.tmp"))


def test_same_format_png_webp_and_jpeg_are_copied_byte_for_byte(tmp_path):
    exporter = LosslessExporter()
    png = encode(Image.new("RGB", (5, 4), (10, 20, 30)), "PNG")
    webp = encode(Image.new("RGB", (6, 5), (40, 50, 60)), "WEBP", lossless=True)
    jpeg = encode(Image.new("RGB", (7, 6), (70, 80, 90)), "JPEG", quality=85)

    cases = [
        (png, ".png", "image/png", (5, 4), "RGB"),
        (webp, ".WEBP", "image/webp", (6, 5), "RGB"),
        (jpeg, ".jpg", "image/jpeg", (7, 6), "RGB"),
    ]
    for index, (master_bytes, suffix, media_type, size, mode) in enumerate(cases):
        master = tmp_path / f"master-{index}.bin"
        master.write_bytes(master_bytes)
        destination = tmp_path / "nested" / f"export-{index}{suffix}"

        result = exporter.export(master, destination)

        assert destination.read_bytes() == master_bytes
        assert master.read_bytes() == master_bytes
        assert result == ExportResult(
            master_sha256=sha256(master_bytes),
            export_sha256=sha256(master_bytes),
            master_media_type=media_type,
            width=size[0],
            height=size[1],
            mode=mode,
        )
        assert result.master_sha256 == result.export_sha256
        assert temp_siblings(destination.parent, destination) == []


def test_png_master_converts_to_lossless_webp_with_exact_pixels(tmp_path):
    exporter = LosslessExporter()
    for mode in ("RGB", "RGBA"):
        image = gradient(mode)
        master_bytes = encode(image, "PNG")
        master = tmp_path / f"master-{mode}.png"
        master.write_bytes(master_bytes)
        destination = tmp_path / f"export-{mode}.webp"

        result = exporter.export(master, destination)

        exported = destination.read_bytes()
        assert exported[12:16] == b"VP8L"
        format_name, size, decoded = decode(exported)
        assert format_name == "WEBP"
        assert size == image.size
        assert decoded.convert(mode).tobytes() == image.tobytes()
        assert result.master_media_type == "image/png"
        assert result.width == image.width
        assert result.height == image.height
        assert result.mode == mode
        assert result.master_sha256 == sha256(master_bytes)
        assert result.export_sha256 == sha256(exported)
        assert result.export_sha256 != result.master_sha256
        assert master.read_bytes() == master_bytes


def test_transparent_rgb_values_under_alpha_zero_are_preserved(tmp_path):
    image = Image.new("RGBA", (6, 2), (0, 0, 0, 0))
    hidden_colors = [
        (10, 20, 30, 0),
        (200, 100, 50, 0),
        (1, 254, 128, 0),
        (99, 88, 77, 255),
        (0, 0, 0, 0),
        (255, 255, 255, 0),
    ]
    for x, color in enumerate(hidden_colors):
        image.putpixel((x, 0), color)
        image.putpixel((x, 1), color)
    master = tmp_path / "master.png"
    master.write_bytes(encode(image, "PNG"))
    destination = tmp_path / "export.webp"

    result = LosslessExporter().export(master, destination)

    _, size, decoded = decode(destination.read_bytes())
    assert size == image.size
    assert result.mode == "RGBA"
    assert decoded.convert("RGBA").tobytes() == image.tobytes()
    rgba = decoded.convert("RGBA")
    for x, color in enumerate(hidden_colors):
        assert rgba.getpixel((x, 0)) == color


def test_jpeg_master_converts_losslessly_to_png_and_webp_decoded_pixels(tmp_path):
    image = gradient("RGB")
    master_bytes = encode(image, "JPEG", quality=80)
    _, size, decoded_master = decode(master_bytes)
    expected = decoded_master.convert("RGB").tobytes()
    master = tmp_path / "master.jpg"
    master.write_bytes(master_bytes)

    for suffix, format_name in ((".png", "PNG"), (".webp", "WEBP")):
        destination = tmp_path / f"export{suffix}"
        result = LosslessExporter().export(master, destination)

        format_actual, actual_size, decoded = decode(destination.read_bytes())
        assert format_actual == format_name
        assert actual_size == size
        assert decoded.convert("RGB").tobytes() == expected
        assert result.master_media_type == "image/jpeg"
        assert (result.width, result.height, result.mode) == (size[0], size[1], "RGB")
        assert master.read_bytes() == master_bytes


def test_icc_profile_is_carried_into_lossless_exports(tmp_path):
    profile = b"fake-icc-profile-bytes\x00\x01\x02\xff"
    exporter = LosslessExporter()

    png_master = tmp_path / "profiled.png"
    png_master.write_bytes(
        encode(
            Image.new("RGBA", (5, 5), (10, 20, 30, 200)),
            "PNG",
            icc_profile=profile,
        )
    )
    webp_destination = tmp_path / "profiled.webp"
    exporter.export(png_master, webp_destination)
    _, _, decoded_webp = decode(webp_destination.read_bytes())
    assert decoded_webp.info.get("icc_profile") == profile

    jpeg_master = tmp_path / "profiled.jpg"
    jpeg_master.write_bytes(
        encode(Image.new("RGB", (5, 5), (10, 20, 30)), "JPEG", icc_profile=profile)
    )
    png_destination = tmp_path / "profiled-from-jpeg.png"
    exporter.export(jpeg_master, png_destination)
    _, _, decoded_png = decode(png_destination.read_bytes())
    assert decoded_png.info.get("icc_profile") == profile


def test_lossless_webp_uses_exact_encoder_options_and_never_resizes(tmp_path, monkeypatch):
    image = gradient("RGBA", width=13, height=7)
    master = tmp_path / "master.png"
    master.write_bytes(encode(image, "PNG"))
    destination = tmp_path / "export.webp"
    calls: list[tuple[object, dict[str, object]]] = []
    original_save = Image.Image.save

    def spy_save(self, fp, format=None, **params):
        calls.append((format, dict(params)))
        return original_save(self, fp, format, **params)

    monkeypatch.setattr(Image.Image, "save", spy_save)

    result = LosslessExporter().export(master, destination)

    assert len(calls) == 1
    format_name, options = calls[0]
    assert format_name == "WEBP"
    assert options["lossless"] is True
    assert options["exact"] is True
    assert options["quality"] == 50
    assert options["method"] == 6
    assert "icc_profile" not in options
    assert "size" not in options
    assert (result.width, result.height) == (13, 7)


def test_png_16_bit_precision_and_cmyk_modes_are_refused(tmp_path):
    exporter = LosslessExporter()

    deep_image = Image.new("I;16", (2, 2))
    deep_image.putdata([1, 2, 3, 4])
    deep_bytes = encode(deep_image, "PNG")
    assert deep_bytes[24] == 16
    deep_master = tmp_path / "deep.png"
    deep_master.write_bytes(deep_bytes)
    for suffix in (".webp", ".png"):
        destination = tmp_path / f"deep-out{suffix}"
        with pytest.raises(IntegrityError):
            exporter.export(deep_master, destination)
        assert not destination.exists()

    cmyk_master = tmp_path / "cmyk.jpg"
    cmyk_master.write_bytes(encode(Image.new("CMYK", (2, 2), (0, 0, 0, 0)), "JPEG"))
    for suffix in (".webp", ".png", ".jpg"):
        destination = tmp_path / f"cmyk-out{suffix}"
        with pytest.raises(IntegrityError):
            exporter.export(cmyk_master, destination)
        assert not destination.exists()


def test_unsupported_destination_and_lossy_conversion_are_refused(tmp_path):
    master = tmp_path / "master.png"
    master.write_bytes(encode(Image.new("RGB", (2, 2), (1, 2, 3)), "PNG"))
    exporter = LosslessExporter()

    with pytest.raises(IntegrityError):
        exporter.export(master, tmp_path / "export.gif")
    with pytest.raises(IntegrityError):
        exporter.export(master, tmp_path / "export.jpg")
    with pytest.raises(IntegrityError):
        exporter.export(master, tmp_path / "no-suffix")


@pytest.mark.parametrize("existing", [False, True])
def test_injected_pixel_mismatch_blocks_and_leaves_destination_unchanged(
    tmp_path, monkeypatch, existing
):
    master = tmp_path / "master.png"
    master.write_bytes(encode(Image.new("RGB", (4, 4), (10, 20, 30)), "PNG"))
    destination = tmp_path / "export.webp"
    sentinel = b"previous export bytes"
    if existing:
        destination.write_bytes(sentinel)

    def corrupt_encode(image, target, options):
        changed = image.copy()
        changed.putpixel((0, 0), (200, 10, 10) if changed.mode == "RGB" else (200, 10, 10, 255))
        buffer = BytesIO()
        changed.save(buffer, format="WEBP", **options)
        return buffer.getvalue()

    monkeypatch.setattr(lossless_module, "_encode_export", corrupt_encode)

    with pytest.raises(IntegrityError):
        LosslessExporter().export(master, destination)

    if existing:
        assert destination.read_bytes() == sentinel
    else:
        assert not destination.exists()
    assert temp_siblings(tmp_path, destination) == []
    assert master.read_bytes() == encode(Image.new("RGB", (4, 4), (10, 20, 30)), "PNG")


@pytest.mark.parametrize("existing", [False, True])
def test_unreadable_master_blocks_and_leaves_destination_unchanged(
    tmp_path, existing
):
    master = tmp_path / "broken.png"
    master.write_bytes(b"not an image")
    destination = tmp_path / "export.webp"
    sentinel = b"previous export bytes"
    if existing:
        destination.write_bytes(sentinel)

    with pytest.raises(IntegrityError):
        LosslessExporter().export(master, destination)

    if existing:
        assert destination.read_bytes() == sentinel
    else:
        assert not destination.exists()
    assert temp_siblings(tmp_path, destination) == []

    with pytest.raises(IntegrityError):
        LosslessExporter().export(tmp_path / "missing.png", destination)


@pytest.mark.parametrize("dimensions", [(10_000, 10_000), (30_000, 30_000)])
def test_decompression_bomb_master_blocks_without_mutating_global_limit(
    tmp_path, dimensions
):
    master = tmp_path / "bomb.png"
    master.write_bytes(huge_png_header(*dimensions))
    destination = tmp_path / "export.webp"
    destination.write_bytes(b"previous")
    limit_before = Image.MAX_IMAGE_PIXELS

    with pytest.raises(IntegrityError):
        LosslessExporter().export(master, destination)

    assert Image.MAX_IMAGE_PIXELS == limit_before
    assert destination.read_bytes() == b"previous"
    assert temp_siblings(tmp_path, destination) == []


def test_missing_encoder_support_blocks_and_preserves_destination(tmp_path, monkeypatch):
    master = tmp_path / "master.png"
    master.write_bytes(encode(Image.new("RGB", (2, 2), (1, 2, 3)), "PNG"))
    destination = tmp_path / "export.webp"
    destination.write_bytes(b"previous")
    monkeypatch.setattr(lossless_module.features, "check", lambda name: False)

    with pytest.raises(IntegrityError):
        LosslessExporter().export(master, destination)

    assert destination.read_bytes() == b"previous"
    assert temp_siblings(tmp_path, destination) == []


def test_encoder_save_failure_blocks_and_preserves_destination(tmp_path, monkeypatch):
    master = tmp_path / "master.png"
    master.write_bytes(encode(Image.new("RGB", (2, 2), (1, 2, 3)), "PNG"))
    destination = tmp_path / "export.webp"
    destination.write_bytes(b"previous")

    def failing_save(self, fp, format=None, **params):
        raise OSError("WebP encoder is unavailable")

    monkeypatch.setattr(Image.Image, "save", failing_save)

    with pytest.raises(IntegrityError):
        LosslessExporter().export(master, destination)

    assert destination.read_bytes() == b"previous"
    assert temp_siblings(tmp_path, destination) == []


def test_replace_failure_cleans_temporary_file_and_preserves_destination(
    tmp_path, monkeypatch
):
    master = tmp_path / "master.png"
    master.write_bytes(encode(Image.new("RGB", (2, 2), (1, 2, 3)), "PNG"))
    destination = tmp_path / "export.webp"
    destination.write_bytes(b"previous")

    def failing_replace(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(lossless_module.os, "replace", failing_replace)

    with pytest.raises(IntegrityError):
        LosslessExporter().export(master, destination)

    assert destination.read_bytes() == b"previous"
    assert temp_siblings(tmp_path, destination) == []


def test_validation_finding_and_validator_protocol_contract():
    error = ValidationFinding(code="sprite_reach", message="figure floats", severity="error")
    warning = ValidationFinding(code="note", message="informational", severity="warning")
    assert error.code == "sprite_reach"
    assert error.message == "figure floats"
    assert error.severity == "error"
    assert error.is_blocking is True
    assert warning.is_blocking is False
    assert error == ValidationFinding("sprite_reach", "figure floats", "error")

    with pytest.raises(ValidationFailed):
        ValidationFinding("", "message", "error")
    with pytest.raises(ValidationFailed):
        ValidationFinding("code", "", "error")
    with pytest.raises(ValidationFailed):
        ValidationFinding("code", "message", "fatal")

    class DummyValidator:
        def validate(self, master: Path, asset: object) -> tuple[ValidationFinding, ...]:
            return (error,)

    validator = DummyValidator()
    assert isinstance(validator, ApprovalValidator)
    asset = object()
    findings = validator.validate(Path("master.png"), asset)
    assert findings == (error,)

    class NotAValidator:
        pass

    assert not isinstance(NotAValidator(), ApprovalValidator)
