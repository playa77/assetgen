"""Canonical image inspection, media-type sniffing, and safe Pillow decoding."""

from __future__ import annotations

import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Iterator

from PIL import Image

from assetgen.domain.errors import IntegrityError, ValidationFailed

MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}

PIL_MEDIA_TYPES: dict[str, str] = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
}

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _require_bytes(name: str, value: object) -> bytes:
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, bytes):
        return value
    raise ValidationFailed(f"{name} must be bytes")


def signature_media_type(data: bytes | bytearray | memoryview) -> str | None:
    """Media type from a PNG, JPEG, or WebP byte signature, else ``None``."""

    content = _require_bytes("image data", data)
    if content[:8] == _PNG_SIGNATURE:
        return "image/png"
    if content[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def sniff_media_type(
    data: bytes | bytearray | memoryview, suffix: str
) -> str | None:
    """Return the media type from image bytes, or ``None`` when unrecognized.

    The signature always decides, so PNG bytes named ``.webp`` are reported as
    ``image/png``. ``suffix`` is accepted and validated for interface parity
    with the source CLI, but never manufactures a media type: spec 10.2
    requires media types to come from bytes, so unlike the source CLI there is
    no suffix fallback or implicit ``image/png`` default.
    """

    content = _require_bytes("image data", data)
    if not isinstance(suffix, str):
        raise ValidationFailed("image suffix must be a string")
    return signature_media_type(content)


def png_bit_depth(data: bytes | bytearray | memoryview) -> int | None:
    """Return the PNG IHDR bit depth, or ``None`` for non-PNG/short data."""

    content = _require_bytes("image data", data)
    if content[:8] != _PNG_SIGNATURE or len(content) < 25:
        return None
    if content[12:16] != b"IHDR":
        return None
    return content[24]


def _image_stream(source: Path | bytes) -> Path | BytesIO:
    if isinstance(source, bytes):
        return BytesIO(source)
    return source


@contextmanager
def open_verified_image(
    source: Path | str | bytes | bytearray | memoryview,
    *,
    label: str = "image",
) -> Iterator[Image.Image]:
    """Verify and fully decode an image under a local decompression-bomb guard.

    Global Pillow safety settings (``Image.MAX_IMAGE_PIXELS``) are never
    modified; only a local warnings-as-errors filter is active while opening
    and loading the image.
    """

    if isinstance(source, (bytes, bytearray, memoryview)):
        stream_source: Path | bytes = _require_bytes("image data", source)
    else:
        try:
            stream_source = Path(source)
        except TypeError as exc:
            raise IntegrityError(f"{label} path is invalid: {exc}") from exc

    image: Image.Image | None = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(_image_stream(stream_source)) as probe:
                probe.verify()
            image = Image.open(_image_stream(stream_source))
            try:
                image.load()
            except BaseException:
                image.close()
                raise
    except IntegrityError:
        raise
    except Exception as exc:
        if image is not None:
            try:
                image.close()
            except Exception:
                pass
        raise IntegrityError(
            f"{label} is not a readable image ({exc})"
        ) from exc

    try:
        yield image
    finally:
        try:
            image.close()
        except Exception:
            pass


@dataclass(frozen=True, slots=True)
class ImageInfo:
    """Measured properties of one readable PNG, JPEG, or WebP image.

    ``has_alpha`` reports an alpha channel or palette-transparency entry;
    ``has_transparency`` reports that at least one decoded pixel is actually
    transparent (alpha below 255), so an opaque RGBA image distinguishes the
    two. Both come from the decoded image, never from its suffix.
    """

    path: Path
    media_type: str
    format: str
    width: int
    height: int
    mode: str
    has_alpha: bool
    has_transparency: bool
    icc_profile: bytes | None = None
    suffix_media_type: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path))
        for name, value in (
            ("media_type", self.media_type),
            ("format", self.format),
            ("mode", self.mode),
        ):
            if not isinstance(value, str) or value == "":
                raise ValidationFailed(f"image info {name} must be a non-empty string")
        for name, value in (("width", self.width), ("height", self.height)):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value <= 0
            ):
                raise ValidationFailed(f"image info {name} must be a positive integer")
        for name, value in (
            ("has_alpha", self.has_alpha),
            ("has_transparency", self.has_transparency),
        ):
            if not isinstance(value, bool):
                raise ValidationFailed(f"image info {name} must be a boolean")
        if self.icc_profile is not None and not isinstance(self.icc_profile, bytes):
            raise ValidationFailed("image info icc_profile must be bytes or None")
        if self.suffix_media_type is not None and (
            not isinstance(self.suffix_media_type, str)
            or self.suffix_media_type == ""
        ):
            raise ValidationFailed(
                "image info suffix_media_type must be a non-empty string or None"
            )

    @property
    def dimensions(self) -> tuple[int, int]:
        return (self.width, self.height)

    @property
    def has_icc_profile(self) -> bool:
        return bool(self.icc_profile)

    @property
    def media_type_mismatch(self) -> bool:
        return (
            self.suffix_media_type is not None
            and self.suffix_media_type != self.media_type
        )


def read_image_info(path: Path | str) -> ImageInfo:
    """Decode and report actual format, dimensions, alpha, and ICC profile."""

    path_obj = Path(path)
    try:
        with path_obj.open("rb") as handle:
            header = handle.read(12)
    except OSError as exc:
        raise IntegrityError(f"cannot read image {path_obj}: {exc}") from exc

    media_type = signature_media_type(header)
    if media_type is None:
        raise IntegrityError(
            f"image {path_obj} is not a recognized PNG, JPEG, or WebP file"
        )

    with open_verified_image(path_obj, label=f"image {path_obj}") as image:
        pil_format = image.format or ""
        detected = PIL_MEDIA_TYPES.get(pil_format)
        if detected is None:
            raise IntegrityError(
                f"image {path_obj} has an unsupported decoded format {pil_format!r}"
            )
        if detected != media_type:
            raise IntegrityError(
                f"image {path_obj} signature says {media_type} but decoded "
                f"format is {detected}"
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
            raise IntegrityError(f"image {path_obj} has invalid dimensions")

        bands = image.getbands()
        has_alpha = "A" in bands or "transparency" in image.info
        has_transparency = False
        if "A" in bands:
            try:
                alpha_min, _alpha_max = image.getchannel("A").getextrema()
            except (OSError, ValueError) as exc:
                raise IntegrityError(
                    f"cannot inspect alpha channel of {path_obj}: {exc}"
                ) from exc
            has_transparency = alpha_min < 255
        elif has_alpha:
            try:
                rgba = image.convert("RGBA")
                alpha_min, _alpha_max = rgba.getchannel("A").getextrema()
            except (OSError, ValueError) as exc:
                raise IntegrityError(
                    f"cannot inspect transparency of {path_obj}: {exc}"
                ) from exc
            has_transparency = alpha_min < 255

        raw_icc = image.info.get("icc_profile")
        if isinstance(raw_icc, (bytes, bytearray)) and raw_icc:
            icc_profile: bytes | None = bytes(raw_icc)
        else:
            icc_profile = None

        mode = image.mode

    suffix_media_type = MEDIA_TYPES.get(path_obj.suffix.lower())
    return ImageInfo(
        path=path_obj,
        media_type=media_type,
        format=pil_format,
        width=width,
        height=height,
        mode=mode,
        has_alpha=has_alpha,
        has_transparency=has_transparency,
        icc_profile=icc_profile,
        suffix_media_type=suffix_media_type,
    )
