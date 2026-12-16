"""Transparent sprite figure measurement (crown row and base row)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from assetgen.domain.errors import ValidationFailed
from assetgen.media.images import open_verified_image

ALPHA_THRESHOLD = 128  # a pixel at least half opaque belongs to the figure
CROWN_RUN = 8  # rows; a shorter opaque run above the head is a stray speck


@dataclass(frozen=True, slots=True)
class FigureRows:
    """First and last painted rows of a transparent sprite figure."""

    crown_row: int
    base_row: int

    def __post_init__(self) -> None:
        for name, value in (
            ("crown_row", self.crown_row),
            ("base_row", self.base_row),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < 0
            ):
                raise ValidationFailed(
                    f"figure {name} must be a non-negative integer"
                )
        if self.base_row < self.crown_row:
            raise ValidationFailed(
                "figure base_row must not precede crown_row"
            )

    @property
    def span(self) -> int:
        return self.base_row - self.crown_row + 1


def figure_rows(path: Path | str) -> FigureRows | None:
    """Measure the painted figure of a transparent-canvas sprite.

    Returns ``None`` when the image has no alpha channel, no pixels at or above
    the half-opaque threshold, or no opaque run of at least ``CROWN_RUN`` rows.
    Unreadable images raise ``IntegrityError``.
    """

    path_obj = Path(path)
    with open_verified_image(path_obj, label=f"image {path_obj}") as image:
        if "A" not in image.getbands():
            return None
        alpha = image.getchannel("A").point(
            lambda value: 255 if value >= ALPHA_THRESHOLD else 0
        )
        width, height = alpha.size
        data = alpha.tobytes()
        filled = [
            b"\xff" in data[row * width : (row + 1) * width]
            for row in range(height)
        ]
        crown = next(
            (
                row
                for row in range(height - CROWN_RUN + 1)
                if all(filled[row : row + CROWN_RUN])
            ),
            None,
        )
        if crown is None:
            return None
        base = max(row for row in range(height) if filled[row])
        return FigureRows(crown_row=crown, base_row=base)
