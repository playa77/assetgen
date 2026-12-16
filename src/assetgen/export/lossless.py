"""Lossless runtime export with byte-copy and post-decode pixel verification."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, features

from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.media.images import (
    MEDIA_TYPES,
    PIL_MEDIA_TYPES,
    open_verified_image,
    png_bit_depth,
    signature_media_type,
)

PIL_FORMATS: dict[str, str] = {
    "image/png": "PNG",
    "image/webp": "WEBP",
}

ALLOWED_SOURCE_MODES = frozenset({"RGB", "RGBA", "L", "LA", "P", "PA"})
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class ExportResult:
    """Hashes and measured shape of one verified lossless export."""

    master_sha256: str
    export_sha256: str
    master_media_type: str
    width: int
    height: int
    mode: str

    def __post_init__(self) -> None:
        for name, value in (
            ("master_sha256", self.master_sha256),
            ("export_sha256", self.export_sha256),
        ):
            if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
                raise ValidationFailed(
                    f"export {name} must be a lowercase 64-character SHA-256 digest"
                )
        if not isinstance(self.master_media_type, str) or self.master_media_type == "":
            raise ValidationFailed("master_media_type must be a non-empty string")
        for name, value in (("width", self.width), ("height", self.height)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValidationFailed(f"export {name} must be a positive integer")
        if not isinstance(self.mode, str) or self.mode == "":
            raise ValidationFailed("export mode must be a non-empty string")


def _encode_export(
    image: Image.Image, target: str, options: dict[str, Any]
) -> bytes:
    """Encode one normalized image to the target lossless format."""

    format_name = PIL_FORMATS.get(target)
    if format_name is None:
        raise IntegrityError(f"converting to {target} is not supported")
    buffer = BytesIO()
    try:
        image.save(buffer, format_name, **options)
    except IntegrityError:
        raise
    except Exception as exc:
        raise IntegrityError(
            f"cannot encode the {target} export: {exc}"
        ) from exc
    return buffer.getvalue()


def _fsync_directory(directory: Path) -> None:
    fd = -1
    try:
        fd = os.open(directory, os.O_RDONLY)
        os.fsync(fd)
    except OSError:
        pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class LosslessExporter:
    """Write a runtime export without ever changing the master image."""

    def _stage_bytes(self, destination: Path, data: bytes) -> Path:
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise IntegrityError(
                f"cannot create export directory {destination.parent}: {exc}"
            ) from exc
        try:
            fd, temporary_name = tempfile.mkstemp(
                prefix=f".{destination.name}.",
                suffix=".tmp",
                dir=str(destination.parent),
            )
        except OSError as exc:
            raise IntegrityError(
                f"cannot create temporary export next to {destination}: {exc}"
            ) from exc

        temporary = Path(temporary_name)
        closed = False
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "short write to temporary export")
                view = view[written:]
            os.fsync(fd)
            os.close(fd)
            closed = True
            return temporary
        except BaseException as exc:
            if not closed:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                temporary.unlink()
            except OSError:
                pass
            if isinstance(exc, OSError):
                raise IntegrityError(
                    f"cannot write temporary export for {destination}: {exc}"
                ) from exc
            raise

    def export(self, master: Path, destination: Path) -> ExportResult:
        """Export ``master`` to ``destination`` losslessly and atomically."""

        master_path = Path(master)
        destination_path = Path(destination)
        target = MEDIA_TYPES.get(destination_path.suffix.lower())
        if target is None:
            raise IntegrityError(
                f"no export format is defined for "
                f"{destination_path.suffix!r} destinations"
            )

        try:
            master_bytes = master_path.read_bytes()
        except OSError as exc:
            raise IntegrityError(
                f"cannot read master image {master_path}: {exc}"
            ) from exc
        if master_bytes == b"":
            raise IntegrityError(f"the master image {master_path} is empty")

        source = signature_media_type(master_bytes)
        if source is None:
            raise IntegrityError(
                f"the master {master_path} is not a readable PNG, JPEG, or WebP image"
            )
        master_sha256 = hashlib.sha256(master_bytes).hexdigest()

        if source == "image/png":
            depth = png_bit_depth(master_bytes)
            if depth is not None and depth > 8:
                raise IntegrityError(
                    f"the master is a {depth}-bit PNG; an 8-bit export would "
                    "lose precision"
                )

        with open_verified_image(
            master_bytes, label=f"the master image {master_path}"
        ) as image:
            if image.mode not in ALLOWED_SOURCE_MODES:
                raise IntegrityError(
                    f"the master's {image.mode} pixels cannot be exported "
                    "without conversion loss"
                )
            width, height = image.size
            if (
                isinstance(width, bool)
                or isinstance(height, bool)
                or not isinstance(width, int)
                or not isinstance(height, int)
                or width <= 0
                or height <= 0
            ):
                raise IntegrityError(f"the master {master_path} has invalid dimensions")

            raw_icc = image.info.get("icc_profile")
            icc_profile = (
                bytes(raw_icc)
                if isinstance(raw_icc, (bytes, bytearray)) and raw_icc
                else None
            )
            has_alpha = "A" in image.getbands() or "transparency" in image.info
            mode = "RGBA" if has_alpha else "RGB"
            try:
                normalized = image.convert(mode)
                expected_pixels = normalized.tobytes()
            except (OSError, ValueError) as exc:
                raise IntegrityError(
                    f"cannot read the master's pixels: {exc}"
                ) from exc

            if source == target:
                # Same format: unchanged bytes, but still decoded and validated.
                output_bytes = master_bytes
            else:
                if target not in PIL_FORMATS:
                    raise IntegrityError(
                        f"converting to {target} is not supported"
                    )
                if target == "image/webp" and not features.check("webp"):
                    raise IntegrityError(
                        "this Pillow was built without WebP support; install one with it"
                    )
                options: dict[str, Any] = {}
                if icc_profile is not None:
                    options["icc_profile"] = icc_profile
                if target == "image/webp":
                    # In lossless mode quality and method tune compression effort
                    # only; exact=True preserves colour under fully transparent pixels.
                    options.update(
                        lossless=True,
                        exact=True,
                        quality=50,
                        method=6,
                    )
                output_bytes = _encode_export(normalized, target, options)

        temporary: Path | None = None
        try:
            temporary = self._stage_bytes(destination_path, output_bytes)
            try:
                export_bytes = temporary.read_bytes()
            except OSError as exc:
                raise IntegrityError(
                    f"cannot read back temporary export {temporary}: {exc}"
                ) from exc
            if signature_media_type(export_bytes) != target:
                raise IntegrityError(
                    f"the {target} export has an unexpected file signature"
                )
            try:
                with open_verified_image(
                    temporary, label=f"the {target} export"
                ) as check:
                    detected_format = PIL_MEDIA_TYPES.get(check.format or "")
                    if detected_format != target:
                        raise IntegrityError(
                            f"the {target} export decodes as "
                            f"{detected_format or check.format!r}"
                        )
                    if check.size != (width, height):
                        raise IntegrityError(
                            f"the {target} export changed dimensions "
                            f"({check.size[0]}x{check.size[1]} instead of "
                            f"{width}x{height})"
                        )
                    if check.convert(mode).tobytes() != expected_pixels:
                        raise IntegrityError(
                            f"the {target} export does not decode to the "
                            "master's pixels"
                        )
            except IntegrityError:
                raise
            except Exception as exc:
                raise IntegrityError(
                    f"cannot verify the {target} export: {exc}"
                ) from exc

            export_sha256 = hashlib.sha256(export_bytes).hexdigest()
            try:
                os.replace(temporary, destination_path)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot atomically replace export {destination_path}: {exc}"
                ) from exc
            temporary = None
            _fsync_directory(destination_path.parent)
            return ExportResult(
                master_sha256=master_sha256,
                export_sha256=export_sha256,
                master_media_type=source,
                width=width,
                height=height,
                mode=mode,
            )
        except BaseException:
            if temporary is not None:
                try:
                    temporary.unlink()
                except OSError:
                    pass
            raise
