"""Immutable domain records for isolated sets and group operations."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import ValidationFailed
from .models import validate_asset_id
from .project import validate_set_id

_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _require_text(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationFailed(f"{name} must be a string")
    if value.strip() == "":
        raise ValidationFailed(f"{name} must not be empty")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValidationFailed(f"{name} must not contain control characters")
    return value


def _validate_timestamp(name: str, value: Any) -> str:
    if not isinstance(value, str) or value == "":
        raise ValidationFailed(f"{name} must be a UTC ISO-8601 timestamp string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationFailed(
            f"{name} must be a UTC ISO-8601 timestamp: {value!r}"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValidationFailed(f"{name} must include a UTC timezone: {value!r}")
    return value


def _require_sha256(name: str, value: Any) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValidationFailed(
            f"{name} must be a lowercase 64-character SHA-256 hex digest"
        )
    return value


def _freeze_json_value(name: str, value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationFailed(f"{name} must contain only finite JSON numbers")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValidationFailed(f"{name} keys must be strings")
            frozen[key] = _freeze_json_value(f"{name}.{key}", item)
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json_value(name, item) for item in value)
    raise ValidationFailed(f"{name} must contain only JSON-compatible values")


def _string_tuple(name: str, value: Any) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not hasattr(value, "__iter__"):
        raise ValidationFailed(f"{name} must be a sequence of strings")
    items = tuple(value)
    if any(not isinstance(item, str) for item in items):
        raise ValidationFailed(f"{name} must contain only strings")
    return items


def _validate_count(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValidationFailed(f"{name} must be a non-negative integer")
    return value


class GroupOperationKind(StrEnum):
    """The supported group production operations."""

    REDO = "redo"
    COPY = "copy"


@dataclass(frozen=True, slots=True)
class SetSummary:
    """Read-only progress and identity summary for one set."""

    set_id: str
    name: str
    created_at: str
    active: bool = False
    asset_count: int = 0
    approved_count: int = 0
    attempt_count: int = 0
    known_cost_usd: Decimal = field(default_factory=lambda: Decimal("0"))
    has_unknown_cost: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        object.__setattr__(self, "name", _require_text("set name", self.name))
        object.__setattr__(
            self, "created_at", _validate_timestamp("created_at", self.created_at)
        )
        if not isinstance(self.active, bool):
            raise ValidationFailed("active must be a boolean")
        _validate_count("asset_count", self.asset_count)
        _validate_count("approved_count", self.approved_count)
        _validate_count("attempt_count", self.attempt_count)
        if not isinstance(self.known_cost_usd, Decimal):
            raise ValidationFailed("known_cost_usd must be a Decimal")
        if not self.known_cost_usd.is_finite() or self.known_cost_usd < 0:
            raise ValidationFailed("known_cost_usd must be finite and non-negative")
        if not isinstance(self.has_unknown_cost, bool):
            raise ValidationFailed("has_unknown_cost must be a boolean")

    @property
    def display_name(self) -> str:
        return self.name

    @property
    def is_active(self) -> bool:
        return self.active

    @property
    def progress(self) -> float:
        if self.asset_count == 0:
            return 0.0
        return self.approved_count / self.asset_count


@dataclass(frozen=True, slots=True)
class GroupSummary:
    """One defined group with the current inventory-resolved membership."""

    group_id: str
    display_name: str
    aliases: tuple[str, ...] = ()
    description: str = ""
    members: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.group_id, str) or self.group_id.strip() == "":
            raise ValidationFailed("group ID must be a non-empty string")
        object.__setattr__(
            self, "display_name", _require_text("group display name", self.display_name)
        )
        object.__setattr__(
            self,
            "aliases",
            _string_tuple("group aliases", self.aliases),
        )
        if not isinstance(self.description, str):
            raise ValidationFailed("group description must be a string")
        members = _string_tuple("group members", self.members)
        validated = tuple(validate_asset_id(member) for member in members)
        if len(set(validated)) != len(validated):
            raise ValidationFailed("group members must have unique asset IDs")
        object.__setattr__(self, "members", validated)

    @property
    def id(self) -> str:
        return self.group_id

    @property
    def name(self) -> str:
        return self.display_name

    @property
    def member_count(self) -> int:
        return len(self.members)


@dataclass(frozen=True, slots=True)
class GroupOperationConfirmation:
    """An explicit confirmation bound to one exact group-operation preview."""

    plan_hash: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "plan_hash", _require_sha256("plan_hash", self.plan_hash)
        )


@dataclass(frozen=True, slots=True)
class GroupOperationPreview:
    """Exact source scope and immutable plan hash for a redo or copy."""

    operation: GroupOperationKind | str
    group_id: str
    display_name: str
    aliases: tuple[str, ...]
    members: tuple[str, ...]
    source_set: str
    destination_set: str
    plan_hash: str
    approved_members: tuple[str, ...] = ()
    unapproved_members: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        try:
            operation = GroupOperationKind(self.operation)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(
                f"invalid group operation {self.operation!r}: expected 'redo' or 'copy'"
            ) from exc
        object.__setattr__(self, "operation", operation)
        if not isinstance(self.group_id, str) or self.group_id.strip() == "":
            raise ValidationFailed("group ID must be a non-empty string")
        object.__setattr__(
            self, "display_name", _require_text("group display name", self.display_name)
        )
        object.__setattr__(
            self, "aliases", _string_tuple("group aliases", self.aliases)
        )
        members = _string_tuple("group members", self.members)
        validated_members = tuple(validate_asset_id(member) for member in members)
        if len(set(validated_members)) != len(validated_members):
            raise ValidationFailed("group members must have unique asset IDs")
        object.__setattr__(self, "members", validated_members)
        object.__setattr__(self, "source_set", validate_set_id(self.source_set))
        object.__setattr__(
            self, "destination_set", validate_set_id(self.destination_set)
        )
        object.__setattr__(
            self, "plan_hash", _require_sha256("plan_hash", self.plan_hash)
        )
        approved = _string_tuple("approved members", self.approved_members)
        validated_approved = tuple(validate_asset_id(member) for member in approved)
        unapproved = _string_tuple("unapproved members", self.unapproved_members)
        validated_unapproved = tuple(
            validate_asset_id(member) for member in unapproved
        )
        all_members = set(validated_members)
        if len(set(validated_approved)) != len(validated_approved):
            raise ValidationFailed("approved members must have unique asset IDs")
        if len(set(validated_unapproved)) != len(validated_unapproved):
            raise ValidationFailed("unapproved members must have unique asset IDs")
        if not set(validated_approved).issubset(all_members):
            raise ValidationFailed("approved members must belong to the group")
        if not set(validated_unapproved).issubset(all_members):
            raise ValidationFailed("unapproved members must belong to the group")
        if set(validated_approved) & set(validated_unapproved):
            raise ValidationFailed(
                "approved and unapproved members must be disjoint"
            )
        object.__setattr__(self, "approved_members", validated_approved)
        object.__setattr__(self, "unapproved_members", validated_unapproved)
        if not isinstance(self.details, Mapping):
            raise ValidationFailed("preview details must be a mapping")
        object.__setattr__(
            self,
            "details",
            _freeze_json_value("preview details", self.details),
        )

    @property
    def group_name(self) -> str:
        return self.display_name

    @property
    def target_set(self) -> str:
        return self.destination_set

    @property
    def copied_members(self) -> tuple[str, ...]:
        return self.approved_members

    @property
    def scope(self) -> Mapping[str, Any]:
        """Return the exact operation scope recorded by this preview."""

        return MappingProxyType(
            {
                "operation": GroupOperationKind(self.operation).value,
                "group_id": self.group_id,
                "display_name": self.display_name,
                "aliases": self.aliases,
                "members": self.members,
                "source_set": self.source_set,
                "destination_set": self.destination_set,
                "approved_members": self.approved_members,
                "unapproved_members": self.unapproved_members,
            }
        )

    def confirmation(self) -> GroupOperationConfirmation:
        """Return an explicit confirmation for this exact preview."""

        return GroupOperationConfirmation(plan_hash=self.plan_hash)
