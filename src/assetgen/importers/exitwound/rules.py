"""Read-only capture of approved Exit Wound staging constants.

The source checkout is never imported or executed. Constants are extracted from
the AST of ``game/python-packages/ew/model.py`` using literal evaluation only,
so a malicious or broken checkout cannot run code during import planning.
"""

from __future__ import annotations

import ast
import hashlib
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from assetgen.domain.errors import IntegrityError, ValidationFailed

MODEL_RELATIVE_PATH = Path("game") / "python-packages" / "ew" / "model.py"

_CHARACTER_HEIGHTS = "CHARACTER_HEIGHT_CM"
_CONSTANTS = (
    "STAGE_HEIGHT",
    "STAGE_PX_PER_CM",
    "STAGE_CUT_CM",
    "HEADS_PER_HEIGHT",
    "SPRITE_HEAD_FRACTION",
)
_REQUIRED_NAMES = (_CHARACTER_HEIGHTS, *_CONSTANTS)
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationFailed(f"{name} must be a positive integer")
    return value


def _require_positive_number(name: str, value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or value <= 0
    ):
        raise ValidationFailed(f"{name} must be a positive finite number")
    return float(value)


def _require_sha256(value: Any) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValidationFailed(
            "source_sha256 must be a lowercase 64-character SHA-256 hex digest"
        )
    return value


@dataclass(frozen=True, slots=True)
class ExitWoundRules:
    """Approved staging geometry captured from an Exit Wound checkout."""

    stage_height: int
    stage_px_per_cm: float
    stage_cut_cm: float
    heads_per_height: float
    sprite_head_fraction: float
    character_heights_cm: Mapping[str, int | float] = field(hash=False)
    source_path: str | None = None
    source_sha256: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "stage_height", _require_positive_int("stage_height", self.stage_height)
        )
        object.__setattr__(
            self,
            "stage_px_per_cm",
            _require_positive_number("stage_px_per_cm", self.stage_px_per_cm),
        )
        object.__setattr__(
            self,
            "stage_cut_cm",
            _require_positive_number("stage_cut_cm", self.stage_cut_cm),
        )
        object.__setattr__(
            self,
            "heads_per_height",
            _require_positive_number("heads_per_height", self.heads_per_height),
        )
        sprite_head_fraction = _require_positive_number(
            "sprite_head_fraction", self.sprite_head_fraction
        )
        if sprite_head_fraction > 1:
            raise ValidationFailed("sprite_head_fraction must not exceed 1")
        object.__setattr__(self, "sprite_head_fraction", sprite_head_fraction)

        if not isinstance(self.character_heights_cm, Mapping):
            raise ValidationFailed("character_heights_cm must be a mapping")
        heights: dict[str, int | float] = {}
        for character, height in self.character_heights_cm.items():
            if not isinstance(character, str) or character == "":
                raise ValidationFailed(
                    "character_heights_cm keys must be non-empty strings"
                )
            if isinstance(height, bool) or not isinstance(height, (int, float)):
                raise ValidationFailed(
                    f"character height for {character!r} must be a positive number"
                )
            if not math.isfinite(float(height)) or height <= 0:
                raise ValidationFailed(
                    f"character height for {character!r} must be a positive finite number"
                )
            heights[character] = height
        if not heights:
            raise ValidationFailed("character_heights_cm must not be empty")
        object.__setattr__(
            self,
            "character_heights_cm",
            MappingProxyType({key: heights[key] for key in sorted(heights)}),
        )

        if self.source_path is not None:
            if not isinstance(self.source_path, str) or self.source_path == "":
                raise ValidationFailed("source_path must be a non-empty string or None")
        if self.source_sha256 is not None:
            object.__setattr__(
                self, "source_sha256", _require_sha256(self.source_sha256)
            )

    @property
    def STAGE_HEIGHT(self) -> int:
        return self.stage_height

    @property
    def STAGE_PX_PER_CM(self) -> float:
        return self.stage_px_per_cm

    @property
    def STAGE_CUT_CM(self) -> float:
        return self.stage_cut_cm

    @property
    def HEADS_PER_HEIGHT(self) -> float:
        return self.heads_per_height

    @property
    def SPRITE_HEAD_FRACTION(self) -> float:
        return self.sprite_head_fraction

    @property
    def CHARACTER_HEIGHT_CM(self) -> Mapping[str, int | float]:
        return self.character_heights_cm

    @property
    def character_heights(self) -> Mapping[str, int | float]:
        return self.character_heights_cm

    @property
    def character_height_cm(self) -> Mapping[str, int | float]:
        return self.character_heights_cm

    @classmethod
    def capture(cls, source_root: Path | str) -> ExitWoundRules:
        """Capture constants from ``source_root`` without executing its Python."""

        root = Path(source_root).expanduser()
        model_path = root / MODEL_RELATIVE_PATH
        try:
            raw = model_path.read_bytes()
        except OSError as exc:
            raise IntegrityError(
                f"cannot read Exit Wound rule source {model_path}: {exc}"
            ) from exc
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IntegrityError(
                f"Exit Wound rule source {model_path} is not valid UTF-8: {exc}"
            ) from exc
        try:
            tree = ast.parse(text, filename=str(model_path))
        except SyntaxError as exc:
            raise IntegrityError(
                f"cannot parse Exit Wound rule source {model_path}: {exc}"
            ) from exc

        values: dict[str, Any] = {}
        wanted = set(_REQUIRED_NAMES)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
                    continue
                name = node.targets[0].id
                if name not in wanted:
                    continue
                value_node = node.value
            elif isinstance(node, ast.AnnAssign):
                if not isinstance(node.target, ast.Name) or node.value is None:
                    continue
                name = node.target.id
                if name not in wanted:
                    continue
                value_node = node.value
            else:
                continue
            try:
                values[name] = ast.literal_eval(value_node)
            except (ValueError, TypeError, SyntaxError, RecursionError) as exc:
                raise IntegrityError(
                    f"Exit Wound constant {name} in {model_path} is not a literal: {exc}"
                ) from exc

        missing = [name for name in _REQUIRED_NAMES if name not in values]
        if missing:
            raise IntegrityError(
                f"Exit Wound rule source {model_path} is missing constants: "
                + ", ".join(sorted(missing))
            )

        resolved = model_path.resolve()
        try:
            return cls(
                stage_height=values["STAGE_HEIGHT"],
                stage_px_per_cm=values["STAGE_PX_PER_CM"],
                stage_cut_cm=values["STAGE_CUT_CM"],
                heads_per_height=values["HEADS_PER_HEIGHT"],
                sprite_head_fraction=values["SPRITE_HEAD_FRACTION"],
                character_heights_cm=values[_CHARACTER_HEIGHTS],
                source_path=str(resolved),
                source_sha256=hashlib.sha256(raw).hexdigest(),
            )
        except ValidationFailed as exc:
            raise IntegrityError(
                f"Exit Wound rule source {model_path} has invalid constants: {exc}"
            ) from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_height": self.stage_height,
            "stage_px_per_cm": self.stage_px_per_cm,
            "stage_cut_cm": self.stage_cut_cm,
            "heads_per_height": self.heads_per_height,
            "sprite_head_fraction": self.sprite_head_fraction,
            "character_heights_cm": {
                key: self.character_heights_cm[key]
                for key in sorted(self.character_heights_cm)
            },
            "source_path": self.source_path,
            "source_sha256": self.source_sha256,
        }
