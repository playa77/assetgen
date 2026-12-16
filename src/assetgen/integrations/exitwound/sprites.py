"""Exit Wound sprite staging formulas and approval-time validation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.domain.models import AssetDefinition
from assetgen.export import ValidationFinding
from assetgen.importers.exitwound.rules import ExitWoundRules
from assetgen.media.figures import FigureRows, figure_rows
from assetgen.media.images import read_image_info

_STAGE_FIELDS = (
    "stage_height",
    "stage_px_per_cm",
    "stage_cut_cm",
    "heads_per_height",
    "sprite_head_fraction",
)
_SPRITE_CHARACTER_RE = re.compile(r"^(CH-[A-Z]{2})(?:-|$)")
_ANY_CHARACTER_PREFIX_RE = re.compile(r"^(CH-[A-Z]{2})-")


class _MissingStageFields(Exception):
    def __init__(self, fields: tuple[str, ...]) -> None:
        super().__init__(", ".join(fields))
        self.fields = fields


def _character_and_height(
    rules: ExitWoundRules, character: Any
) -> tuple[str, float]:
    if not isinstance(character, str) or character == "":
        raise ValidationFailed("character must be a non-empty string")
    heights = rules.character_heights_cm
    key = character
    if key not in heights:
        match = _ANY_CHARACTER_PREFIX_RE.match(character)
        if match is not None and match.group(1) in heights:
            key = match.group(1)
    if key not in heights:
        raise ValidationFailed(
            f"unknown Exit Wound character {character!r} in captured character height register"
        )
    return key, float(heights[key])


def sprite_crown_y(rules: ExitWoundRules, character: str) -> float:
    """Return the screen row where ``character``'s crown is staged."""

    rules = load_captured_rules(rules)
    _key, height_cm = _character_and_height(rules, character)
    return rules.stage_height - (
        height_cm - rules.stage_cut_cm
    ) * rules.stage_px_per_cm


def sprite_zoom(
    rules: ExitWoundRules, character: str, image_height: int
) -> float:
    """Return the staging scale for one character's sprite image."""

    rules = load_captured_rules(rules)
    _key, height_cm = _character_and_height(rules, character)
    if (
        isinstance(image_height, bool)
        or not isinstance(image_height, int)
        or image_height <= 0
    ):
        raise ValidationFailed("image_height must be a positive integer")
    return (rules.stage_px_per_cm * height_cm / rules.heads_per_height) / (
        rules.sprite_head_fraction * image_height
    )


def sprite_reaches_floor(
    rules: ExitWoundRules,
    character: str,
    image_height: int,
    crown_row: int | FigureRows | None = None,
    base_row: int | None = None,
) -> bool:
    """Return whether the figure, staged at its height, reaches the screen bottom.

    ``crown_row`` and ``base_row`` are measured image rows; passing a
    :class:`FigureRows` as ``crown_row`` is also accepted.
    """

    rules = load_captured_rules(rules)
    if isinstance(crown_row, FigureRows):
        if base_row is not None:
            raise ValidationFailed(
                "pass either FigureRows or crown_row/base_row, not both"
            )
        base_row = crown_row.base_row
        crown_row = crown_row.crown_row
    if (
        isinstance(crown_row, bool)
        or not isinstance(crown_row, int)
        or crown_row < 0
        or isinstance(base_row, bool)
        or not isinstance(base_row, int)
        or base_row < 0
    ):
        raise ValidationFailed(
            "crown_row and base_row must be non-negative integers"
        )
    if base_row < crown_row:
        raise ValidationFailed("base_row must not precede crown_row")
    zoom = sprite_zoom(rules, character, image_height)
    crown_y = sprite_crown_y(rules, character)
    return (
        crown_y + (base_row + 1 - crown_row) * zoom >= rules.stage_height
    )


def _unwrap_rules_mapping(value: Any) -> Any:
    if (
        isinstance(value, Mapping)
        and "stage_height" not in value
        and isinstance(value.get("rules"), Mapping)
    ):
        return value["rules"]
    return value


def _stage_constants_from_mapping(value: Mapping[str, Any]) -> dict[str, Any]:
    missing = tuple(field for field in _STAGE_FIELDS if field not in value)
    if missing:
        raise _MissingStageFields(missing)
    return {field: value[field] for field in _STAGE_FIELDS}


def _validated_rules(
    constants: Mapping[str, Any],
    heights: Mapping[str, Any],
    source_sha256: Any = None,
) -> ExitWoundRules:
    return ExitWoundRules(
        stage_height=constants["stage_height"],
        stage_px_per_cm=constants["stage_px_per_cm"],
        stage_cut_cm=constants["stage_cut_cm"],
        heads_per_height=constants["heads_per_height"],
        sprite_head_fraction=constants["sprite_head_fraction"],
        character_heights_cm=heights,
        source_sha256=source_sha256,
    )


def load_captured_rules(value: Any) -> ExitWoundRules:
    """Return captured rules from an :class:`ExitWoundRules` or portable mapping."""

    if isinstance(value, ExitWoundRules):
        return value
    unwrapped = _unwrap_rules_mapping(value)
    if not isinstance(unwrapped, Mapping):
        raise ValidationFailed(
            "captured Exit Wound rules must be an ExitWoundRules value or mapping"
        )
    try:
        constants = _stage_constants_from_mapping(unwrapped)
    except _MissingStageFields as exc:
        raise ValidationFailed(
            "captured Exit Wound rules are missing fields: "
            + ", ".join(exc.fields)
        ) from exc
    heights = unwrapped.get("character_heights_cm")
    if not isinstance(heights, Mapping) or not heights:
        raise ValidationFailed(
            "captured Exit Wound rules require a non-empty character_heights_cm register"
        )
    source_sha = unwrapped.get("source_sha256")
    return _validated_rules(constants, heights, source_sha)


def _character_for_asset_id(asset_id: Any) -> str | None:
    if not isinstance(asset_id, str):
        return None
    match = _SPRITE_CHARACTER_RE.match(asset_id)
    return match.group(1) if match is not None else None


def _character_register_finding(
    message: str, code: str
) -> ValidationFinding:
    return ValidationFinding(code, message, "error")


class ExitWoundSpriteValidator:
    """Approval validator checking that an Exit Wound sprite reaches the floor.

    Rules are consumed from captured staging constants (Task 13's
    ``integration.json``/``ExitWoundRules``), never by executing project
    Python. Missing rules, missing character-height register or character
    entries, unreadable/unsupported masters, missing figures, and floating
    figures all produce blocking ``ValidationFinding`` errors.
    """

    def __init__(
        self,
        rules: ExitWoundRules | Mapping[str, Any] | None = None,
        register: Mapping[str, Any] | ExitWoundRules | None = None,
    ) -> None:
        self._rules = rules
        self._register = register

    @property
    def rules(self) -> Any:
        return self._rules

    def _resolve_heights(
        self,
        rules_value: Any,
        mapping_heights: Any,
    ) -> tuple[dict[str, float] | None, ValidationFinding | None]:
        source = self._register
        if source is None:
            heights = mapping_heights
        elif isinstance(source, ExitWoundRules):
            heights = source.character_heights_cm
        elif isinstance(source, Mapping):
            if "character_heights_cm" in source:
                heights = source["character_heights_cm"]
            elif isinstance(source.get("rules"), Mapping) and (
                "character_heights_cm" in source["rules"]
            ):
                heights = source["rules"]["character_heights_cm"]
            elif "adapter" in source or "registers" in source:
                heights = None
            else:
                heights = source
        else:
            return None, _character_register_finding(
                "character height register must be a mapping or captured rules",
                "sprite_register_invalid",
            )
        if not isinstance(heights, Mapping) or not heights:
            return None, _character_register_finding(
                "captured character height register is missing or empty",
                "sprite_register_missing",
            )
        normalized: dict[str, float] = {}
        for key, height in heights.items():
            if not isinstance(key, str) or key == "":
                return None, _character_register_finding(
                    "character height register keys must be non-empty strings",
                    "sprite_register_invalid",
                )
            if (
                isinstance(height, bool)
                or not isinstance(height, (int, float))
                or not (float(height) > 0)
            ):
                return None, _character_register_finding(
                    f"character height for {key!r} must be a positive number",
                    "sprite_register_invalid",
                )
            normalized[key] = float(height)
        return normalized, None

    def validate(
        self, master: Path, asset: AssetDefinition
    ) -> tuple[ValidationFinding, ...]:
        if asset.kind != "sprite":
            return ()

        raw_rules = self._rules
        if (
            raw_rules is None
            and isinstance(self._register, Mapping)
            and isinstance(self._register.get("rules"), Mapping)
        ):
            raw_rules = self._register
        rules_source = _unwrap_rules_mapping(raw_rules)
        findings: list[ValidationFinding] = []
        if rules_source is None:
            return (
                _character_register_finding(
                    "captured Exit Wound rules are unavailable; cannot validate sprite height",
                    "sprite_rules_missing",
                ),
            )
        if isinstance(rules_source, ExitWoundRules):
            constants = {
                field: getattr(rules_source, field) for field in _STAGE_FIELDS
            }
            mapping_heights = rules_source.character_heights_cm
            source_sha = rules_source.source_sha256
        elif isinstance(rules_source, Mapping):
            try:
                constants = _stage_constants_from_mapping(rules_source)
            except _MissingStageFields as exc:
                return (
                    _character_register_finding(
                        "captured Exit Wound rules are missing fields: "
                        + ", ".join(exc.fields),
                        "sprite_rules_missing",
                    ),
                )
            mapping_heights = rules_source.get("character_heights_cm")
            source_sha = rules_source.get("source_sha256")
        else:
            return (
                _character_register_finding(
                    "captured Exit Wound rules are malformed",
                    "sprite_rules_invalid",
                ),
            )

        # Validate staging constants independently of the height register.
        try:
            _validated_rules(constants, {"__stage_check__": 1}, source_sha)
        except ValidationFailed as exc:
            return (
                _character_register_finding(
                    f"captured Exit Wound rules are invalid: {exc}",
                    "sprite_rules_invalid",
                ),
            )

        heights, register_finding = self._resolve_heights(
            rules_source, mapping_heights
        )
        if register_finding is not None:
            return (register_finding,)
        assert heights is not None
        try:
            rules = _validated_rules(constants, heights, source_sha)
        except ValidationFailed as exc:
            return (
                _character_register_finding(
                    f"captured Exit Wound rules are invalid: {exc}",
                    "sprite_rules_invalid",
                ),
            )

        character = _character_for_asset_id(asset.id)
        if character is None or character not in heights:
            return (
                _character_register_finding(
                    f"asset {asset.id!r} has no character height in the captured register",
                    "sprite_character_missing",
                ),
            )

        try:
            rows = figure_rows(master)
        except IntegrityError as exc:
            return (
                _character_register_finding(
                    f"sprite master {master} cannot be measured: {exc}",
                    "sprite_image_invalid",
                ),
            )
        if rows is None:
            return (
                _character_register_finding(
                    f"sprite master {master} has no measurable transparent figure "
                    "(it needs an alpha channel and an opaque crown row run of at "
                    "least 8 rows)",
                    "sprite_figure_missing",
                ),
            )
        try:
            info = read_image_info(master)
        except IntegrityError as exc:
            return (
                _character_register_finding(
                    f"sprite master {master} is not a supported readable image: {exc}",
                    "sprite_image_invalid",
                ),
            )

        if not sprite_reaches_floor(
            rules, character, info.height, rows.crown_row, rows.base_row
        ):
            zoom = sprite_zoom(rules, character, info.height)
            crown_y = sprite_crown_y(rules, character)
            bottom = crown_y + (rows.base_row + 1 - rows.crown_row) * zoom
            height_cm = heights[character]
            findings.append(
                _character_register_finding(
                    f"{asset.id!r} ({character}, {height_cm:g} cm) floats: crown row "
                    f"{rows.crown_row}, base row {rows.base_row} of {info.height}; "
                    f"staged, the figure ends at y={bottom:.1f}, above the bottom of "
                    f"the screen (y={rules.stage_height}). Regenerate it with the "
                    "Document 4 sprite layout.",
                    "sprite_floats",
                )
            )
        return tuple(findings)


__all__ = [
    "ExitWoundSpriteValidator",
    "load_captured_rules",
    "sprite_crown_y",
    "sprite_reaches_floor",
    "sprite_zoom",
]
