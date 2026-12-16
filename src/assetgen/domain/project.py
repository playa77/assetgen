"""Immutable domain records for project configuration, sets, assets, and events."""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import ValidationFailed
from .models import GroupDefinition, validate_asset_id, validate_destination

FORMAT_VERSION = 1

_SET_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_EVENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_EVENT_TYPE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]*")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def utc_now() -> str:
    """Return the current UTC time as an ISO-8601 timestamp ending in ``Z``."""

    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def validate_set_id(value: str) -> str:
    """Validate a portable set ID that can also be used as a directory name."""

    if not isinstance(value, str) or _SET_ID_RE.fullmatch(value) is None:
        raise ValidationFailed(
            f"invalid set ID {value!r}: must start with an ASCII letter or digit "
            "and contain only letters, digits, '.', '_', or '-'"
        )
    return value


def _validate_format_version(value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value != FORMAT_VERSION:
        raise ValidationFailed(
            f"unsupported format_version {value!r}: expected {FORMAT_VERSION}"
        )


def _require_text(
    name: str,
    value: Any,
    *,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ValidationFailed(f"{name} must be a string")
    if not allow_empty and value.strip() == "":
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
        raise ValidationFailed(
            f"{name} must include a UTC timezone: {value!r}"
        )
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


def _freeze_json_mapping(name: str, value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationFailed(f"{name} must be a mapping")
    frozen = _freeze_json_value(name, value)
    assert isinstance(frozen, MappingProxyType)
    return frozen


def _thaw_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_json_value(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class SetMetadata:
    """Identity and creation metadata stored in a set's ``set.json``."""

    set_id: str
    name: str
    created_at: str
    format_version: int = FORMAT_VERSION

    def __post_init__(self) -> None:
        _validate_format_version(self.format_version)
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        object.__setattr__(self, "name", _require_text("set name", self.name))
        object.__setattr__(
            self,
            "created_at",
            _validate_timestamp("created_at", self.created_at),
        )

    @property
    def display_name(self) -> str:
        """Alias matching the UI's set display-name terminology."""

        return self.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "set_id": self.set_id,
            "name": self.name,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SetMetadata:
        if not isinstance(data, Mapping):
            raise ValidationFailed("set.json must contain a JSON object")
        required = {"format_version", "set_id", "name", "created_at"}
        unknown = set(data) - required
        if unknown:
            raise ValidationFailed(
                f"set.json has unknown fields: {', '.join(sorted(unknown))}"
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                f"set.json is missing fields: {', '.join(sorted(missing))}"
            )
        return cls(
            format_version=data["format_version"],
            set_id=data["set_id"],
            name=data["name"],
            created_at=data["created_at"],
        )


@dataclass(frozen=True, slots=True)
class ReviewAssignment:
    """A pending second-review assignment for an asset."""

    reviewer: str
    assigned_by: str
    assigned_at: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "reviewer", _require_text("reviewer", self.reviewer)
        )
        object.__setattr__(
            self, "assigned_by", _require_text("assigned_by", self.assigned_by)
        )
        object.__setattr__(
            self,
            "assigned_at",
            _validate_timestamp("assigned_at", self.assigned_at),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reviewer": self.reviewer,
            "assigned_by": self.assigned_by,
            "assigned_at": self.assigned_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReviewAssignment:
        if not isinstance(data, Mapping):
            raise ValidationFailed("review_assignment must be a JSON object or null")
        required = {"reviewer", "assigned_by", "assigned_at"}
        unknown = set(data) - required
        if unknown:
            raise ValidationFailed(
                "review_assignment has unknown fields: "
                + ", ".join(sorted(unknown))
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                "review_assignment is missing fields: "
                + ", ".join(sorted(missing))
            )
        return cls(
            reviewer=data["reviewer"],
            assigned_by=data["assigned_by"],
            assigned_at=data["assigned_at"],
        )


@dataclass(frozen=True, slots=True)
class AssetApproval:
    """The active approval reference stored for an approved asset."""

    attempt_number: int
    master_sha256: str
    export_path: str
    export_sha256: str
    model: str
    specification_revision: str
    actor: str
    timestamp: str
    reviewer: str | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.attempt_number, bool)
            or not isinstance(self.attempt_number, int)
            or self.attempt_number <= 0
        ):
            raise ValidationFailed("attempt_number must be a positive integer")
        object.__setattr__(
            self,
            "master_sha256",
            _require_sha256("master_sha256", self.master_sha256),
        )
        if not isinstance(self.export_path, str):
            raise ValidationFailed("export_path must be a relative POSIX path string")
        validated_path = validate_destination(self.export_path)
        object.__setattr__(self, "export_path", str(validated_path))
        object.__setattr__(
            self,
            "export_sha256",
            _require_sha256("export_sha256", self.export_sha256),
        )
        object.__setattr__(self, "model", _require_text("model", self.model))
        object.__setattr__(
            self,
            "specification_revision",
            _require_text("specification_revision", self.specification_revision),
        )
        object.__setattr__(self, "actor", _require_text("actor", self.actor))
        object.__setattr__(
            self, "timestamp", _validate_timestamp("timestamp", self.timestamp)
        )
        if self.reviewer is not None:
            object.__setattr__(
                self, "reviewer", _require_text("reviewer", self.reviewer)
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_number": self.attempt_number,
            "master_sha256": self.master_sha256,
            "export_path": self.export_path,
            "export_sha256": self.export_sha256,
            "model": self.model,
            "specification_revision": self.specification_revision,
            "actor": self.actor,
            "reviewer": self.reviewer,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AssetApproval:
        if not isinstance(data, Mapping):
            raise ValidationFailed("approval must be a JSON object or null")
        required = {
            "attempt_number",
            "master_sha256",
            "export_path",
            "export_sha256",
            "model",
            "specification_revision",
            "actor",
            "reviewer",
            "timestamp",
        }
        unknown = set(data) - required
        if unknown:
            raise ValidationFailed(
                f"approval has unknown fields: {', '.join(sorted(unknown))}"
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                f"approval is missing fields: {', '.join(sorted(missing))}"
            )
        return cls(
            attempt_number=data["attempt_number"],
            master_sha256=data["master_sha256"],
            export_path=data["export_path"],
            export_sha256=data["export_sha256"],
            model=data["model"],
            specification_revision=data["specification_revision"],
            actor=data["actor"],
            reviewer=data["reviewer"],
            timestamp=data["timestamp"],
        )


class AssetStatus(StrEnum):
    """Current approval status of an asset in one set."""

    PENDING = "pending"
    APPROVED = "approved"


@dataclass(frozen=True, slots=True)
class AssetState:
    """Current per-asset state in a set's ``state.json``."""

    status: AssetStatus = AssetStatus.PENDING
    approval: AssetApproval | None = None
    review_assignment: ReviewAssignment | None = None
    specification_changed: bool = False

    def __post_init__(self) -> None:
        try:
            status = AssetStatus(self.status)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(
                f"invalid asset status {self.status!r}: expected 'pending' or 'approved'"
            ) from exc
        if self.approval is not None and not isinstance(self.approval, AssetApproval):
            raise ValidationFailed("approval must be an AssetApproval or null")
        if self.review_assignment is not None and not isinstance(
            self.review_assignment, ReviewAssignment
        ):
            raise ValidationFailed(
                "review_assignment must be a ReviewAssignment or null"
            )
        if not isinstance(self.specification_changed, bool):
            raise ValidationFailed("specification_changed must be a boolean")
        if (status is AssetStatus.APPROVED) != (self.approval is not None):
            raise ValidationFailed(
                "asset status must be 'approved' exactly when an approval is recorded"
            )
        object.__setattr__(self, "status", status)

    @property
    def is_approved(self) -> bool:
        return self.status is AssetStatus.APPROVED

    @property
    def approved_attempt_number(self) -> int | None:
        return self.approval.attempt_number if self.approval is not None else None

    @property
    def approved_export_path(self) -> str | None:
        return self.approval.export_path if self.approval is not None else None

    @property
    def approved_export_sha256(self) -> str | None:
        return self.approval.export_sha256 if self.approval is not None else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "approval": self.approval.to_dict() if self.approval is not None else None,
            "review_assignment": (
                self.review_assignment.to_dict()
                if self.review_assignment is not None
                else None
            ),
            "specification_changed": self.specification_changed,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AssetState:
        if not isinstance(data, Mapping):
            raise ValidationFailed("asset state must be a JSON object")
        required = {
            "status",
            "approval",
            "review_assignment",
            "specification_changed",
        }
        unknown = set(data) - required
        if unknown:
            raise ValidationFailed(
                f"asset state has unknown fields: {', '.join(sorted(unknown))}"
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                f"asset state is missing fields: {', '.join(sorted(missing))}"
            )
        raw_approval = data["approval"]
        raw_review = data["review_assignment"]
        return cls(
            status=data["status"],
            approval=(
                None
                if raw_approval is None
                else AssetApproval.from_dict(raw_approval)
            ),
            review_assignment=(
                None if raw_review is None else ReviewAssignment.from_dict(raw_review)
            ),
            specification_changed=data["specification_changed"],
        )


@dataclass(frozen=True, slots=True)
class SetState:
    """Current per-asset state for one set in ``state.json``."""

    set_id: str
    assets: Mapping[str, AssetState] = field(default_factory=dict)
    format_version: int = FORMAT_VERSION

    def __post_init__(self) -> None:
        _validate_format_version(self.format_version)
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        if not isinstance(self.assets, Mapping):
            raise ValidationFailed("assets must be a mapping of asset ID to state")
        normalized: dict[str, AssetState] = {}
        for asset_id, asset_state in self.assets.items():
            validated_id = validate_asset_id(asset_id)
            if not isinstance(asset_state, AssetState):
                raise ValidationFailed(
                    f"state for asset {validated_id!r} must be an AssetState"
                )
            normalized[validated_id] = asset_state
        object.__setattr__(
            self,
            "assets",
            MappingProxyType(dict(sorted(normalized.items()))),
        )

    def asset_state(self, asset_id: str) -> AssetState:
        """Return stored state for ``asset_id`` or a pending default."""

        validated_id = validate_asset_id(asset_id)
        return self.assets.get(validated_id, AssetState())

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "set_id": self.set_id,
            "assets": {
                asset_id: self.assets[asset_id].to_dict()
                for asset_id in sorted(self.assets)
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SetState:
        if not isinstance(data, Mapping):
            raise ValidationFailed("state.json must contain a JSON object")
        required = {"format_version", "set_id", "assets"}
        unknown = set(data) - required
        if unknown:
            raise ValidationFailed(
                f"state.json has unknown fields: {', '.join(sorted(unknown))}"
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                f"state.json is missing fields: {', '.join(sorted(missing))}"
            )
        raw_assets = data["assets"]
        if not isinstance(raw_assets, Mapping):
            raise ValidationFailed("state.json 'assets' must be a JSON object")
        assets: dict[str, AssetState] = {}
        for asset_id, raw_state in raw_assets.items():
            assets[asset_id] = AssetState.from_dict(raw_state)
        return cls(
            format_version=data["format_version"],
            set_id=data["set_id"],
            assets=assets,
        )


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    """Portable project identity and configuration stored in ``project.json``."""

    project_uuid: str
    name: str
    active_set: str = "original"
    format_version: int = FORMAT_VERSION
    groups: tuple[GroupDefinition, ...] = ()
    reference_count_policy: Mapping[str, Any] = field(default_factory=dict)
    validation_capabilities: Mapping[str, Any] = field(default_factory=dict)
    export_adapters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_format_version(self.format_version)
        _require_text("project name", self.name)
        if not isinstance(self.project_uuid, str):
            raise ValidationFailed("project_uuid must be a UUID string")
        try:
            parsed_uuid = uuid.UUID(self.project_uuid)
        except ValueError as exc:
            raise ValidationFailed(
                f"invalid project UUID {self.project_uuid!r}"
            ) from exc
        if str(parsed_uuid) != self.project_uuid:
            raise ValidationFailed(
                f"project UUID {self.project_uuid!r} must be canonical lowercase"
            )
        object.__setattr__(self, "active_set", validate_set_id(self.active_set))

        if isinstance(self.groups, (str, bytes)) or not hasattr(self.groups, "__iter__"):
            raise ValidationFailed("groups must be a sequence of GroupDefinition values")
        groups = tuple(self.groups)
        seen_groups: set[str] = set()
        for group in groups:
            if not isinstance(group, GroupDefinition):
                raise ValidationFailed("groups must contain GroupDefinition values")
            if group.id in seen_groups:
                raise ValidationFailed(f"duplicate group ID {group.id!r}")
            seen_groups.add(group.id)
        object.__setattr__(self, "groups", groups)

        object.__setattr__(
            self,
            "reference_count_policy",
            _freeze_json_mapping(
                "reference_count_policy", self.reference_count_policy
            ),
        )
        object.__setattr__(
            self,
            "validation_capabilities",
            _freeze_json_mapping(
                "validation_capabilities", self.validation_capabilities
            ),
        )
        object.__setattr__(
            self,
            "export_adapters",
            _freeze_json_mapping("export_adapters", self.export_adapters),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "project_uuid": self.project_uuid,
            "name": self.name,
            "active_set": self.active_set,
            "groups": [
                {
                    "id": group.id,
                    "display_name": group.display_name,
                    "aliases": list(group.aliases),
                    "description": group.description,
                }
                for group in self.groups
            ],
            "reference_count_policy": _thaw_json_value(self.reference_count_policy),
            "validation_capabilities": _thaw_json_value(
                self.validation_capabilities
            ),
            "export_adapters": _thaw_json_value(self.export_adapters),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProjectConfig:
        if not isinstance(data, Mapping):
            raise ValidationFailed("project.json must contain a JSON object")
        required = {
            "format_version",
            "project_uuid",
            "name",
            "active_set",
            "groups",
        }
        optional = {
            "reference_count_policy",
            "validation_capabilities",
            "export_adapters",
        }
        unknown = set(data) - required - optional
        if unknown:
            raise ValidationFailed(
                f"project.json has unknown fields: {', '.join(sorted(unknown))}"
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                f"project.json is missing fields: {', '.join(sorted(missing))}"
            )

        raw_groups = data["groups"]
        if not isinstance(raw_groups, list):
            raise ValidationFailed("project.json 'groups' must be a list")
        groups: list[GroupDefinition] = []
        for item in raw_groups:
            if not isinstance(item, Mapping):
                raise ValidationFailed("group definition must be a JSON object")
            allowed = {"id", "display_name", "aliases", "description"}
            unknown_group_fields = set(item) - allowed
            if unknown_group_fields:
                raise ValidationFailed(
                    "group definition has unknown fields: "
                    + ", ".join(sorted(unknown_group_fields))
                )
            if "id" not in item or "display_name" not in item:
                raise ValidationFailed(
                    "group definition requires 'id' and 'display_name'"
                )
            aliases = item.get("aliases", [])
            if not isinstance(aliases, list) or any(
                not isinstance(alias, str) for alias in aliases
            ):
                raise ValidationFailed("group aliases must be a list of strings")
            description = item.get("description", "")
            if not isinstance(description, str):
                raise ValidationFailed("group description must be a string")
            groups.append(
                GroupDefinition(
                    id=item["id"],
                    display_name=item["display_name"],
                    aliases=tuple(aliases),
                    description=description,
                )
            )

        return cls(
            format_version=data["format_version"],
            project_uuid=data["project_uuid"],
            name=data["name"],
            active_set=data["active_set"],
            groups=tuple(groups),
            reference_count_policy=data.get("reference_count_policy", {}),
            validation_capabilities=data.get("validation_capabilities", {}),
            export_adapters=data.get("export_adapters", {}),
        )


@dataclass(frozen=True, slots=True)
class Event:
    """One append-only project history event stored in ``events.jsonl``."""

    id: str
    type: str
    timestamp: str = field(default_factory=utc_now)
    actor: str | None = None
    reviewer: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    format_version: int = FORMAT_VERSION

    def __post_init__(self) -> None:
        _validate_format_version(self.format_version)
        if not isinstance(self.id, str) or _EVENT_ID_RE.fullmatch(self.id) is None:
            raise ValidationFailed(
                f"invalid event ID {self.id!r}: must start with an ASCII letter "
                "or digit and contain only letters, digits, '.', '_', ':', or '-'"
            )
        if (
            not isinstance(self.type, str)
            or _EVENT_TYPE_RE.fullmatch(self.type) is None
        ):
            raise ValidationFailed(
                f"invalid event type {self.type!r}: must start with an ASCII "
                "letter and contain only letters, digits, '.', '_', ':', or '-'"
            )
        object.__setattr__(
            self, "timestamp", _validate_timestamp("timestamp", self.timestamp)
        )
        if self.actor is not None:
            object.__setattr__(self, "actor", _require_text("actor", self.actor))
        if self.reviewer is not None:
            object.__setattr__(
                self, "reviewer", _require_text("reviewer", self.reviewer)
            )
        object.__setattr__(
            self, "payload", _freeze_json_mapping("event payload", self.payload)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "id": self.id,
            "type": self.type,
            "timestamp": self.timestamp,
            "actor": self.actor,
            "reviewer": self.reviewer,
            "payload": _thaw_json_value(self.payload),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Event:
        if not isinstance(data, Mapping):
            raise ValidationFailed("event must be a JSON object")
        required = {
            "format_version",
            "id",
            "type",
            "timestamp",
            "actor",
            "reviewer",
            "payload",
        }
        unknown = set(data) - required
        if unknown:
            raise ValidationFailed(
                f"event has unknown fields: {', '.join(sorted(unknown))}"
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                f"event is missing fields: {', '.join(sorted(missing))}"
            )
        return cls(
            format_version=data["format_version"],
            id=data["id"],
            type=data["type"],
            timestamp=data["timestamp"],
            actor=data["actor"],
            reviewer=data["reviewer"],
            payload=data["payload"],
        )
