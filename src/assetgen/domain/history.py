"""Inventory revision records and specification-drift classification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from assetgen.domain.errors import ValidationFailed
from assetgen.domain.models import AssetDefinition
from assetgen.domain.project import ProjectConfig

_SHA256_RE = re.compile(r"[0-9a-f]{64}")

# Fields whose change alters output, export, reference, or validator
# requirements. Prompt edits and descriptive metadata do not revoke or mark an
# existing approval as specification-changed.
APPROVAL_AFFECTING_FIELDS = frozenset(
    {
        "References",
        "Size",
        "Source size",
        "Aspect",
        "Alpha",
        "Format",
        "Destination",
    }
)

_CANONICAL_FIELD_ORDER = (
    "Title",
    "Kind",
    "Groups",
    "Order",
    "Generate",
    "References",
    "Size",
    "Source size",
    "Aspect",
    "Alpha",
    "Format",
    "Destination",
    "Mood",
    "Acceptance",
    "Prompt",
)


def _validate_timestamp(name: str, value: object) -> str:
    if not isinstance(value, str) or value == "":
        raise ValidationFailed(f"{name} must be a UTC ISO-8601 timestamp string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationFailed(f"{name} must be a UTC ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValidationFailed(f"{name} must include a UTC timezone: {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class SpecificationDrift:
    """The difference between two asset specifications.

    ``changed_fields`` uses canonical inventory field names. ``affects_approval``
    is true only when output, export, reference, or validator requirements
    changed; ``Prompt``-only edits leave it false.
    """

    changed_fields: tuple[str, ...]
    affects_approval: bool

    def __post_init__(self) -> None:
        fields = self.changed_fields
        if isinstance(fields, (str, bytes)):
            raise ValidationFailed(
                "changed_fields must be a sequence of field-name strings"
            )
        try:
            normalized = tuple(fields)
        except TypeError as exc:
            raise ValidationFailed(
                "changed_fields must be a sequence of field-name strings"
            ) from exc
        if any(not isinstance(field, str) or field == "" for field in normalized):
            raise ValidationFailed(
                "changed_fields must contain only non-empty strings"
            )
        if not isinstance(self.affects_approval, bool):
            raise ValidationFailed("affects_approval must be a boolean")
        object.__setattr__(self, "changed_fields", normalized)

    @property
    def is_changed(self) -> bool:
        return bool(self.changed_fields)


@dataclass(frozen=True, slots=True)
class InventoryRevision:
    """One prior canonical inventory revision stored under ``history/inventory``."""

    revision_id: str
    sha256: str
    created_at: str
    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.revision_id, str) or self.revision_id == "":
            raise ValidationFailed("revision_id must be a non-empty string")
        if "/" in self.revision_id or "\\" in self.revision_id:
            raise ValidationFailed("revision_id must be a file name without separators")
        if not isinstance(self.sha256, str) or _SHA256_RE.fullmatch(self.sha256) is None:
            raise ValidationFailed(
                "sha256 must be a lowercase 64-character SHA-256 hex digest"
            )
        object.__setattr__(
            self,
            "created_at",
            _validate_timestamp("created_at", self.created_at),
        )
        if not isinstance(self.text, str):
            raise ValidationFailed("text must be a string")


def _asset_fields(asset: AssetDefinition) -> dict[str, object]:
    return {
        "Title": asset.title,
        "Kind": asset.kind,
        "Groups": asset.groups,
        "Order": asset.order,
        "Generate": asset.generate,
        "References": asset.references,
        "Size": asset.output.size,
        "Source size": asset.output.source_size,
        "Aspect": asset.output.aspect,
        "Alpha": asset.output.alpha,
        "Format": asset.output.format,
        "Destination": asset.output.destination,
        "Mood": asset.mood,
        "Acceptance": asset.acceptance,
        "Prompt": asset.prompt,
    }


def specification_drift(
    before: AssetDefinition,
    after: AssetDefinition,
) -> SpecificationDrift:
    """Return the canonical field differences between two asset definitions."""

    if not isinstance(before, AssetDefinition) or not isinstance(after, AssetDefinition):
        raise ValidationFailed("specification_drift requires two AssetDefinition values")
    before_fields = _asset_fields(before)
    after_fields = _asset_fields(after)
    changed = [
        field_name
        for field_name in _CANONICAL_FIELD_ORDER
        if before_fields[field_name] != after_fields[field_name]
    ]
    extension_names = sorted(set(before.extensions) | set(after.extensions))
    for name in extension_names:
        if before.extensions.get(name) != after.extensions.get(name):
            changed.append(name)
    affects = any(field_name in APPROVAL_AFFECTING_FIELDS for field_name in changed)
    return SpecificationDrift(changed_fields=tuple(changed), affects_approval=affects)


_CONFIGURATION_APPROVAL_FIELDS = (
    "reference_count_policy",
    "validation_capabilities",
    "export_adapters",
)


def configuration_drift(
    before: ProjectConfig,
    after: ProjectConfig,
) -> SpecificationDrift:
    """Classify portable project-configuration changes that affect approvals.

    Adapter/export configuration, reference-count policy, and declarative
    validator capability changes are specification changes; group display
    metadata and aliases are not.
    """

    if not isinstance(before, ProjectConfig) or not isinstance(after, ProjectConfig):
        raise ValidationFailed("configuration_drift requires two ProjectConfig values")
    changed = [
        field_name
        for field_name in _CONFIGURATION_APPROVAL_FIELDS
        if getattr(before, field_name) != getattr(after, field_name)
    ]
    return SpecificationDrift(changed_fields=tuple(changed), affects_approval=bool(changed))
