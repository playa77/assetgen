"""Immutable domain records for approvals, second review, and review queues."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .errors import ValidationFailed
from .models import validate_asset_id, validate_destination
from .project import (
    AssetApproval,
    AssetStatus,
    ReviewAssignment,
    validate_set_id,
)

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


def normalize_reviewer_name(value: Any, *, name: str = "reviewer") -> str:
    """Return a trimmed, validated self-reported reviewer name."""

    if not isinstance(value, str):
        raise ValidationFailed(f"{name} must be a string")
    candidate = value.strip()
    if candidate == "":
        raise ValidationFailed(f"{name} must not be empty")
    if any(ord(character) < 32 or ord(character) == 127 for character in candidate):
        raise ValidationFailed(f"{name} must not contain control characters")
    return candidate


@dataclass(frozen=True, slots=True)
class Approval:
    """One completed, attributable approval of a specific saved attempt.

    The approval is always tied to the attempt's primary image (index 0).
    ``specification_revision`` is the canonical inventory hash the approval was
    evaluated against.
    """

    set_id: str
    asset_id: str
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
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        object.__setattr__(self, "asset_id", validate_asset_id(self.asset_id))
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
        object.__setattr__(
            self, "export_path", str(validate_destination(self.export_path))
        )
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
                self,
                "reviewer",
                normalize_reviewer_name(self.reviewer),
            )

    @property
    def primary_image_index(self) -> int:
        return 0

    @property
    def selected_attempt_number(self) -> int:
        return self.attempt_number

    @property
    def is_second_review(self) -> bool:
        return self.reviewer is not None

    def to_asset_approval(self) -> AssetApproval:
        return AssetApproval(
            attempt_number=self.attempt_number,
            master_sha256=self.master_sha256,
            export_path=self.export_path,
            export_sha256=self.export_sha256,
            model=self.model,
            specification_revision=self.specification_revision,
            actor=self.actor,
            timestamp=self.timestamp,
            reviewer=self.reviewer,
        )

    @classmethod
    def from_asset_approval(
        cls, set_id: str, asset_id: str, approval: AssetApproval
    ) -> Approval:
        if not isinstance(approval, AssetApproval):
            raise ValidationFailed("approval must be an AssetApproval")
        return cls(
            set_id=set_id,
            asset_id=asset_id,
            attempt_number=approval.attempt_number,
            master_sha256=approval.master_sha256,
            export_path=approval.export_path,
            export_sha256=approval.export_sha256,
            model=approval.model,
            specification_revision=approval.specification_revision,
            actor=approval.actor,
            timestamp=approval.timestamp,
            reviewer=approval.reviewer,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "set_id": self.set_id,
            "asset_id": self.asset_id,
            "attempt_number": self.attempt_number,
            "master_sha256": self.master_sha256,
            "export_path": self.export_path,
            "export_sha256": self.export_sha256,
            "model": self.model,
            "specification_revision": self.specification_revision,
            "actor": self.actor,
            "timestamp": self.timestamp,
            "reviewer": self.reviewer,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Approval:
        if not isinstance(data, Mapping):
            raise ValidationFailed("approval must be a JSON object")
        required = {
            "set_id",
            "asset_id",
            "attempt_number",
            "master_sha256",
            "export_path",
            "export_sha256",
            "model",
            "specification_revision",
            "actor",
            "timestamp",
        }
        optional = {"reviewer"}
        unknown = set(data) - required - optional
        if unknown:
            raise ValidationFailed(
                "approval has unknown fields: " + ", ".join(sorted(unknown))
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                "approval is missing fields: " + ", ".join(sorted(missing))
            )
        return cls(
            set_id=data["set_id"],
            asset_id=data["asset_id"],
            attempt_number=data["attempt_number"],
            master_sha256=data["master_sha256"],
            export_path=data["export_path"],
            export_sha256=data["export_sha256"],
            model=data["model"],
            specification_revision=data["specification_revision"],
            actor=data["actor"],
            timestamp=data["timestamp"],
            reviewer=data.get("reviewer"),
        )


@dataclass(frozen=True, slots=True)
class SecondReviewAssignment:
    """A self-reported reviewer assignment for an asset's second review."""

    set_id: str
    asset_id: str
    reviewer: str
    assigned_by: str
    assigned_at: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        object.__setattr__(self, "asset_id", validate_asset_id(self.asset_id))
        object.__setattr__(
            self, "reviewer", normalize_reviewer_name(self.reviewer)
        )
        object.__setattr__(
            self, "assigned_by", _require_text("assigned_by", self.assigned_by)
        )
        object.__setattr__(
            self,
            "assigned_at",
            _validate_timestamp("assigned_at", self.assigned_at),
        )

    def matches(self, reviewer_name: Any) -> bool:
        """Return whether ``reviewer_name`` matches case-insensitively."""

        if not isinstance(reviewer_name, str):
            return False
        candidate = reviewer_name.strip()
        if candidate == "":
            return False
        return candidate.casefold() == self.reviewer.casefold()

    @property
    def canonical_reviewer(self) -> str:
        return self.reviewer

    def to_review_assignment(self) -> ReviewAssignment:
        return ReviewAssignment(
            reviewer=self.reviewer,
            assigned_by=self.assigned_by,
            assigned_at=self.assigned_at,
        )

    @classmethod
    def from_review_assignment(
        cls, set_id: str, asset_id: str, assignment: ReviewAssignment
    ) -> SecondReviewAssignment:
        if not isinstance(assignment, ReviewAssignment):
            raise ValidationFailed("assignment must be a ReviewAssignment")
        return cls(
            set_id=set_id,
            asset_id=asset_id,
            reviewer=assignment.reviewer,
            assigned_by=assignment.assigned_by,
            assigned_at=assignment.assigned_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "set_id": self.set_id,
            "asset_id": self.asset_id,
            "reviewer": self.reviewer,
            "assigned_by": self.assigned_by,
            "assigned_at": self.assigned_at,
        }


@dataclass(frozen=True, slots=True)
class ApprovalReport:
    """Review-queue report of one asset's current approval and review state."""

    set_id: str
    asset_id: str
    status: AssetStatus = AssetStatus.PENDING
    approval: Approval | None = None
    review_assignment: SecondReviewAssignment | None = None
    specification_changed: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        object.__setattr__(self, "asset_id", validate_asset_id(self.asset_id))
        try:
            status = AssetStatus(self.status)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(
                f"invalid approval report status {self.status!r}"
            ) from exc
        if self.approval is not None:
            if not isinstance(self.approval, Approval):
                raise ValidationFailed("approval must be an Approval or None")
            if (
                self.approval.set_id != self.set_id
                or self.approval.asset_id != self.asset_id
            ):
                raise ValidationFailed(
                    "approval report identity does not match its approval"
                )
        if self.review_assignment is not None:
            if not isinstance(self.review_assignment, SecondReviewAssignment):
                raise ValidationFailed(
                    "review_assignment must be a SecondReviewAssignment or None"
                )
            if (
                self.review_assignment.set_id != self.set_id
                or self.review_assignment.asset_id != self.asset_id
            ):
                raise ValidationFailed(
                    "approval report identity does not match its review assignment"
                )
        if not isinstance(self.specification_changed, bool):
            raise ValidationFailed("specification_changed must be a boolean")
        if (status is AssetStatus.APPROVED) != (self.approval is not None):
            raise ValidationFailed(
                "approval report status must be 'approved' exactly when an approval "
                "is recorded"
            )
        object.__setattr__(self, "status", status)

    @property
    def is_approved(self) -> bool:
        return self.status is AssetStatus.APPROVED

    @property
    def awaiting_review(self) -> bool:
        return self.review_assignment is not None

    @property
    def has_pending_assignment(self) -> bool:
        return self.awaiting_review

    @property
    def needs_review(self) -> bool:
        return self.awaiting_review or self.specification_changed

    @property
    def requires_specification_review(self) -> bool:
        return self.specification_changed
