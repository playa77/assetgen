"""Validated, immutable domain primitives shared by all AssetGen services."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from types import MappingProxyType

from .errors import ValidationFailed

_ASSET_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SIZE_RE = re.compile(r"([0-9]+)x([0-9]+)")
_ASPECT_RE = re.compile(r"([0-9]+):([0-9]+)")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class Alpha(StrEnum):
    """Alpha requirement for an asset's output."""

    OPAQUE = "opaque"
    TRANSPARENT = "transparent"
    EITHER = "either"


class ImageFormat(StrEnum):
    """Version-one runtime export formats."""

    PNG = "png"
    WEBP = "webp"


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """A line-oriented validation finding.

    ``line``, ``asset_id``, and ``field`` are optional because some checks
    apply to the document or project as a whole.
    """

    code: str
    message: str
    line: int | None = None
    asset_id: str | None = None
    field: str | None = None


def validate_asset_id(value: str) -> str:
    """Return ``value`` unchanged when it is a valid asset ID.

    Asset IDs are case-sensitive and begin with an ASCII letter or digit,
    followed by only ASCII letters, digits, ``.``, ``_``, and ``-``.
    """

    if not isinstance(value, str) or _ASSET_ID_RE.fullmatch(value) is None:
        raise ValidationFailed(
            f"invalid asset ID {value!r}: must start with an ASCII letter or "
            "digit and contain only letters, digits, '.', '_', or '-'"
        )
    return value


def validate_destination(value: str) -> PurePosixPath:
    """Validate and return a strict relative POSIX destination path.

    The path is never normalized: absolute roots, drives, backslashes,
    control characters, empty components, and ``.`` or ``..`` components are
    rejected rather than repaired.
    """

    if not isinstance(value, str) or value == "":
        raise ValidationFailed("destination must be a non-empty relative POSIX path")
    if "\\" in value:
        raise ValidationFailed(
            f"invalid destination {value!r}: backslashes are not permitted"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValidationFailed(
            f"invalid destination {value!r}: control characters are not permitted"
        )
    if value.startswith("/"):
        raise ValidationFailed(
            f"invalid destination {value!r}: absolute paths are not permitted"
        )
    if _DRIVE_RE.match(value):
        raise ValidationFailed(
            f"invalid destination {value!r}: drive-qualified paths are not permitted"
        )
    for component in value.split("/"):
        if component == "":
            raise ValidationFailed(
                f"invalid destination {value!r}: empty path components are not permitted"
            )
        if component in (".", ".."):
            raise ValidationFailed(
                f"invalid destination {value!r}: '.' and '..' components are not permitted"
            )
    return PurePosixPath(value)


def parse_size(value: str) -> tuple[int, int]:
    """Parse ``<width>x<height>`` with positive decimal integers."""

    if not isinstance(value, str):
        raise ValidationFailed("size must be a string in <width>x<height> form")
    match = _SIZE_RE.fullmatch(value)
    if match is None:
        raise ValidationFailed(
            f"invalid size {value!r}: expected <width>x<height> with positive integers"
        )
    try:
        width = int(match.group(1))
        height = int(match.group(2))
    except ValueError as exc:
        raise ValidationFailed(
            f"invalid size {value!r}: dimensions are not representable integers"
        ) from exc
    if width <= 0 or height <= 0:
        raise ValidationFailed(
            f"invalid size {value!r}: width and height must be positive"
        )
    return (width, height)


def parse_aspect(value: str) -> tuple[int, int]:
    """Parse ``<width>:<height>`` aspect ratio with positive decimal integers.

    The parsed pair is returned as written (not reduced) so a nonstandard
    ratio is not hidden by rounding or silent normalization.
    """

    if not isinstance(value, str):
        raise ValidationFailed("aspect must be a string in <width>:<height> form")
    match = _ASPECT_RE.fullmatch(value)
    if match is None:
        raise ValidationFailed(
            f"invalid aspect {value!r}: expected <width>:<height> with positive integers"
        )
    try:
        width = int(match.group(1))
        height = int(match.group(2))
    except ValueError as exc:
        raise ValidationFailed(
            f"invalid aspect {value!r}: dimensions are not representable integers"
        ) from exc
    if width <= 0 or height <= 0:
        raise ValidationFailed(
            f"invalid aspect {value!r}: width and height must be positive"
        )
    return (width, height)


def _positive_dimensions(name: str, value: tuple[int, int]) -> tuple[int, int]:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValidationFailed(f"{name} must be a (width, height) pair")
    width, height = value
    if (
        isinstance(width, bool)
        or isinstance(height, bool)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or width <= 0
        or height <= 0
    ):
        raise ValidationFailed(f"{name} must contain positive integer dimensions")
    return (width, height)


def _string_tuple(name: str, value: Iterable[str]) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ValidationFailed(f"{name} must be a sequence of strings")
    items = tuple(value)
    if any(not isinstance(item, str) for item in items):
        raise ValidationFailed(f"{name} must contain only strings")
    return items


@dataclass(frozen=True, slots=True)
class OutputSpec:
    """Validated output requirements for one asset.

    ``size`` is the nominal/runtime target and ``source_size`` the optional
    preferred generation source size. The aspect ratio must agree exactly with
    ``size`` and the destination suffix must agree with ``format``.
    """

    size: tuple[int, int]
    aspect: tuple[int, int]
    alpha: Alpha
    format: ImageFormat
    destination: PurePosixPath
    source_size: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        size = _positive_dimensions("size", self.size)
        aspect = _positive_dimensions("aspect", self.aspect)
        source_size = (
            None
            if self.source_size is None
            else _positive_dimensions("source_size", self.source_size)
        )
        if size[0] * aspect[1] != size[1] * aspect[0]:
            raise ValidationFailed(
                f"aspect {aspect[0]}:{aspect[1]} does not agree with size "
                f"{size[0]}x{size[1]}"
            )
        if not isinstance(self.alpha, Alpha):
            raise ValidationFailed("alpha must be an Alpha value")
        if not isinstance(self.format, ImageFormat):
            raise ValidationFailed("format must be an ImageFormat value")

        destination = self.destination
        if isinstance(destination, str):
            destination = validate_destination(destination)
        elif isinstance(destination, PurePosixPath):
            destination = validate_destination(str(destination))
        else:
            raise ValidationFailed("destination must be a PurePosixPath")

        expected_suffix = f".{self.format.value}"
        if destination.suffix != expected_suffix:
            raise ValidationFailed(
                f"destination {str(destination)!r} must end with {expected_suffix!r} "
                f"to agree with format {self.format.value!r}"
            )

        object.__setattr__(self, "size", size)
        object.__setattr__(self, "aspect", aspect)
        object.__setattr__(self, "source_size", source_size)
        object.__setattr__(self, "destination", destination)


@dataclass(frozen=True, slots=True)
class AssetDefinition:
    """One validated inventory asset definition."""

    id: str
    title: str
    kind: str
    order: int
    generate: bool
    output: OutputSpec
    prompt: str
    references: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    mood: str | None = None
    acceptance: str | None = None
    extensions: Mapping[str, str] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", validate_asset_id(self.id))
        if not isinstance(self.title, str):
            raise ValidationFailed("title must be a string")
        if not isinstance(self.kind, str):
            raise ValidationFailed("kind must be a string")
        if (
            isinstance(self.order, bool)
            or not isinstance(self.order, int)
            or self.order <= 0
        ):
            raise ValidationFailed("order must be a positive integer")
        if not isinstance(self.generate, bool):
            raise ValidationFailed("generate must be a boolean")
        if not isinstance(self.output, OutputSpec):
            raise ValidationFailed("output must be an OutputSpec")
        if not isinstance(self.prompt, str):
            raise ValidationFailed("prompt must be a string")
        references = _string_tuple("references", self.references)
        for reference in references:
            validate_asset_id(reference)
        groups = _string_tuple("groups", self.groups)
        if any(group == "" for group in groups):
            raise ValidationFailed("group IDs must be non-empty strings")
        if self.mood is not None and not isinstance(self.mood, str):
            raise ValidationFailed("mood must be a string or None")
        if self.acceptance is not None and not isinstance(self.acceptance, str):
            raise ValidationFailed("acceptance must be a string or None")

        if not isinstance(self.extensions, Mapping):
            raise ValidationFailed("extensions must be a mapping")
        extensions: dict[str, str] = {}
        for key, value in self.extensions.items():
            if not isinstance(key, str) or not key.startswith("X-"):
                raise ValidationFailed(
                    f"extension field {key!r} must be a string beginning with 'X-'"
                )
            if not isinstance(value, str):
                raise ValidationFailed(
                    f"extension field {key!r} value must be a string"
                )
            if "\n" in value or "\r" in value:
                raise ValidationFailed(
                    f"extension field {key!r} value must be a single line"
                )
            extensions[key] = value

        object.__setattr__(self, "references", references)
        object.__setattr__(self, "groups", groups)
        object.__setattr__(self, "extensions", MappingProxyType(extensions))


@dataclass(frozen=True, slots=True)
class GroupDefinition:
    """A portable group definition stored in ``project.json``.

    Membership is derived from each asset's ``groups`` field rather than
    stored here.
    """

    id: str
    display_name: str
    aliases: tuple[str, ...] = ()
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or self.id == "":
            raise ValidationFailed("group ID must be a non-empty string")
        if not isinstance(self.display_name, str) or self.display_name == "":
            raise ValidationFailed("group display name must be a non-empty string")
        aliases = _string_tuple("aliases", self.aliases)
        if not isinstance(self.description, str):
            raise ValidationFailed("group description must be a string")
        object.__setattr__(self, "aliases", aliases)
