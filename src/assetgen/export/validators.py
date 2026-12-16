"""Approval validator protocol and validation finding contract."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from assetgen.domain.errors import ValidationFailed
from assetgen.domain.models import AssetDefinition

VALIDATION_SEVERITIES = frozenset({"error", "warning"})


@dataclass(frozen=True, slots=True)
class ValidationFinding:
    """One hard failure or advisory finding produced by an approval validator."""

    code: str
    message: str
    severity: str

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or self.code == "":
            raise ValidationFailed("validation finding code must be a non-empty string")
        if not isinstance(self.message, str) or self.message == "":
            raise ValidationFailed(
                "validation finding message must be a non-empty string"
            )
        if self.severity not in VALIDATION_SEVERITIES:
            raise ValidationFailed(
                "validation finding severity must be 'error' or 'warning'"
            )

    @property
    def is_blocking(self) -> bool:
        return self.severity == "error"


@runtime_checkable
class ApprovalValidator(Protocol):
    """A trusted built-in validator invoked before an approval export.

    ``master`` is the selected attempt's untouched master image path and
    ``asset`` is its validated inventory definition. Returned error findings
    block approval; warnings are acknowledgements only.
    """

    def validate(
        self, master: Path, asset: AssetDefinition
    ) -> Iterable[ValidationFinding]:
        ...
