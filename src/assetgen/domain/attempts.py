"""Immutable attempt records, preparation records, and paid-call confirmations."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any

from .errors import ValidationFailed
from .models import AssetDefinition, validate_asset_id, validate_destination
from .project import FORMAT_VERSION, validate_set_id

COMPLETION_MARKER = "attempt-complete-v1"
PROMPT_NOT_RECORDED = "prompt not recorded"

IMAGE_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})

_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def sha256_text(text: str) -> str:
    """Return the SHA-256 digest of the UTF-8 encoding of ``text``."""

    if not isinstance(text, str):
        raise ValidationFailed("sha256_text requires a string")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_timestamp(name: str, value: Any) -> str:
    if not isinstance(value, str) or value == "":
        raise ValidationFailed(f"{name} must be a UTC ISO-8601 timestamp string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationFailed(f"{name} must be a UTC ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValidationFailed(f"{name} must include a UTC timezone: {value!r}")
    return value


def _require_text(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationFailed(f"{name} must be a string")
    if value.strip() == "":
        raise ValidationFailed(f"{name} must not be empty")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValidationFailed(f"{name} must not contain control characters")
    return value


def _require_sha256(name: str, value: Any) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ValidationFailed(
            f"{name} must be a lowercase 64-character SHA-256 hex digest"
        )
    return value


def _freeze_json_value(name: str, value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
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
    assert isinstance(frozen, Mapping)
    return frozen


def _thaw_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_json_value(item) for item in value]
    return value


def canonical_hash(value: Any) -> str:
    """Return a deterministic SHA-256 hash of JSON-compatible data."""

    plain = _thaw_json_value(value)
    try:
        encoded = json.dumps(
            plain,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValidationFailed(f"cannot hash non-JSON value: {exc}") from exc
    return hashlib.sha256(encoded).hexdigest()


def _string_tuple(name: str, value: Any, *, allow_empty: bool = True) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ValidationFailed(f"{name} must be a sequence of strings")
    items = tuple(value)
    for item in items:
        if not isinstance(item, str):
            raise ValidationFailed(f"{name} must contain only strings")
        if not allow_empty and item == "":
            raise ValidationFailed(f"{name} must contain only non-empty strings")
    return items


@dataclass(frozen=True, slots=True)
class AttemptReference:
    """One approved reference attached to a generation request."""

    asset_id: str
    sha256: str
    media_type: str | None = None
    export_path: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "asset_id", validate_asset_id(self.asset_id))
        object.__setattr__(self, "sha256", _require_sha256("reference sha256", self.sha256))
        if self.media_type is not None:
            object.__setattr__(
                self, "media_type", _require_text("reference media_type", self.media_type)
            )
        if self.export_path is not None:
            if not isinstance(self.export_path, str):
                raise ValidationFailed("reference export_path must be a string or None")
            object.__setattr__(
                self,
                "export_path",
                str(validate_destination(self.export_path)),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "sha256": self.sha256,
            "media_type": self.media_type,
            "export_path": self.export_path,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AttemptReference:
        if not isinstance(data, Mapping):
            raise ValidationFailed("attached reference must be a JSON object")
        allowed = {"asset_id", "sha256", "media_type", "export_path"}
        unknown = set(data) - allowed
        if unknown:
            raise ValidationFailed(
                "attached reference has unknown fields: "
                + ", ".join(sorted(unknown))
            )
        for required in ("asset_id", "sha256"):
            if required not in data:
                raise ValidationFailed(
                    f"attached reference is missing field {required!r}"
                )
        return cls(
            asset_id=data["asset_id"],
            sha256=data["sha256"],
            media_type=data.get("media_type"),
            export_path=data.get("export_path"),
        )


@dataclass(frozen=True, slots=True)
class AttemptImage:
    """One validated returned image stored in an attempt directory."""

    filename: str
    media_type: str
    width: int
    height: int
    sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.filename, str) or self.filename == "":
            raise ValidationFailed("attempt image filename must be a non-empty string")
        if (
            "/" in self.filename
            or "\\" in self.filename
            or self.filename in (".", "..")
            or any(
                ord(character) < 32 or ord(character) == 127
                for character in self.filename
            )
        ):
            raise ValidationFailed(
                f"attempt image filename {self.filename!r} must be a simple file name"
            )
        if "." not in self.filename or (
            "." + self.filename.rsplit(".", 1)[-1].lower()
        ) not in IMAGE_SUFFIXES:
            raise ValidationFailed(
                f"attempt image filename {self.filename!r} must have a PNG, JPEG, or WebP suffix"
            )
        if self.media_type not in IMAGE_MEDIA_TYPES:
            raise ValidationFailed(
                f"unsupported attempt image media type {self.media_type!r}"
            )
        if (
            isinstance(self.width, bool)
            or not isinstance(self.width, int)
            or self.width <= 0
            or isinstance(self.height, bool)
            or not isinstance(self.height, int)
            or self.height <= 0
        ):
            raise ValidationFailed("attempt image dimensions must be positive integers")
        object.__setattr__(
            self, "sha256", _require_sha256("image sha256", self.sha256)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "media_type": self.media_type,
            "width": self.width,
            "height": self.height,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AttemptImage:
        if not isinstance(data, Mapping):
            raise ValidationFailed("attempt image must be a JSON object")
        required = {"filename", "media_type", "width", "height", "sha256"}
        unknown = set(data) - required
        if unknown:
            raise ValidationFailed(
                "attempt image has unknown fields: " + ", ".join(sorted(unknown))
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                "attempt image is missing fields: " + ", ".join(sorted(missing))
            )
        return cls(
            filename=data["filename"],
            media_type=data["media_type"],
            width=data["width"],
            height=data["height"],
            sha256=data["sha256"],
        )


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    """Immutable metadata stored in a completed attempt's ``attempt.json``."""

    set_id: str
    asset_id: str
    attempt_number: int
    provider: str
    model: str
    started_at: str
    completed_at: str
    elapsed_s: float
    cost_usd: Decimal | None
    images: tuple[AttemptImage, ...]
    specification: Mapping[str, Any] = field(default_factory=dict)
    prompt_path: str | None = None
    prompt_sha256: str | None = None
    prompt_unavailable_marker: str | None = None
    attached_references: tuple[AttemptReference, ...] = ()
    missing_references: tuple[str, ...] = ()
    inventory_sha256: str = ""
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    copied_from: Mapping[str, Any] | None = None
    completion_marker: str = COMPLETION_MARKER
    format_version: int = FORMAT_VERSION

    def __post_init__(self) -> None:
        if (
            isinstance(self.format_version, bool)
            or not isinstance(self.format_version, int)
            or self.format_version != FORMAT_VERSION
        ):
            raise ValidationFailed(
                f"unsupported attempt format_version {self.format_version!r}"
            )
        if self.completion_marker != COMPLETION_MARKER:
            raise ValidationFailed("attempt completion marker is missing or invalid")
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        object.__setattr__(self, "asset_id", validate_asset_id(self.asset_id))
        if (
            isinstance(self.attempt_number, bool)
            or not isinstance(self.attempt_number, int)
            or self.attempt_number <= 0
        ):
            raise ValidationFailed("attempt_number must be a positive integer")
        object.__setattr__(self, "provider", _require_text("provider", self.provider))
        object.__setattr__(self, "model", _require_text("model", self.model))
        object.__setattr__(
            self, "started_at", _validate_timestamp("started_at", self.started_at)
        )
        object.__setattr__(
            self, "completed_at", _validate_timestamp("completed_at", self.completed_at)
        )
        if (
            isinstance(self.elapsed_s, bool)
            or not isinstance(self.elapsed_s, (int, float))
            or not math.isfinite(float(self.elapsed_s))
            or self.elapsed_s < 0
        ):
            raise ValidationFailed("elapsed_s must be a finite non-negative number")
        object.__setattr__(self, "elapsed_s", float(self.elapsed_s))
        if self.cost_usd is not None:
            if not isinstance(self.cost_usd, Decimal):
                raise ValidationFailed("cost_usd must be a Decimal or None")
            if not self.cost_usd.is_finite() or self.cost_usd < 0:
                raise ValidationFailed("cost_usd must be finite and non-negative")
        if isinstance(self.images, (str, bytes)) or not isinstance(
            self.images, Iterable
        ):
            raise ValidationFailed("images must be a sequence of AttemptImage values")
        images = tuple(self.images)
        if not images:
            raise ValidationFailed("a completed attempt requires at least one image")
        if any(not isinstance(image, AttemptImage) for image in images):
            raise ValidationFailed("images must contain only AttemptImage values")
        if len({image.filename for image in images}) != len(images):
            raise ValidationFailed("attempt images must have unique filenames")
        if len({image.sha256 for image in images}) != len(images):
            raise ValidationFailed("attempt images must have unique SHA-256 digests")
        object.__setattr__(self, "images", images)

        object.__setattr__(
            self, "specification", _freeze_json_mapping("specification", self.specification)
        )

        if self.prompt_path is not None:
            if not isinstance(self.prompt_path, str):
                raise ValidationFailed("prompt_path must be a string or None")
            normalized_path = str(validate_destination(self.prompt_path))
            if self.prompt_unavailable_marker is not None:
                raise ValidationFailed(
                    "prompt_path and prompt_unavailable_marker are mutually exclusive"
                )
            object.__setattr__(self, "prompt_path", normalized_path)
            if self.prompt_sha256 is not None:
                object.__setattr__(
                    self,
                    "prompt_sha256",
                    _require_sha256("prompt_sha256", self.prompt_sha256),
                )
        else:
            if self.prompt_unavailable_marker != PROMPT_NOT_RECORDED:
                raise ValidationFailed(
                    "attempt requires prompt_path or the prompt-not-recorded marker"
                )
            if self.prompt_sha256 is not None:
                raise ValidationFailed(
                    "an attempt without a recorded prompt cannot have prompt_sha256"
                )
            object.__setattr__(
                self, "prompt_unavailable_marker", PROMPT_NOT_RECORDED
            )

        if isinstance(self.attached_references, (str, bytes)) or not isinstance(
            self.attached_references, Iterable
        ):
            raise ValidationFailed(
                "attached_references must be a sequence of AttemptReference values"
            )
        attached = tuple(self.attached_references)
        if any(not isinstance(ref, AttemptReference) for ref in attached):
            raise ValidationFailed(
                "attached_references must contain only AttemptReference values"
            )
        if len({ref.asset_id for ref in attached}) != len(attached):
            raise ValidationFailed("attached reference asset IDs must be unique")
        object.__setattr__(self, "attached_references", attached)

        missing = _string_tuple("missing_references", self.missing_references)
        missing = tuple(validate_asset_id(asset_id) for asset_id in missing)
        if len(set(missing)) != len(missing):
            raise ValidationFailed("missing reference asset IDs must be unique")
        overlap = {ref.asset_id for ref in attached} & set(missing)
        if overlap:
            raise ValidationFailed(
                "a reference cannot be both attached and missing: "
                + ", ".join(sorted(overlap))
            )
        object.__setattr__(self, "missing_references", missing)

        if self.inventory_sha256 != "":
            object.__setattr__(
                self,
                "inventory_sha256",
                _require_sha256("inventory_sha256", self.inventory_sha256),
            )

        object.__setattr__(
            self, "warnings", _string_tuple("warnings", self.warnings)
        )
        object.__setattr__(self, "notes", _string_tuple("notes", self.notes))

        if self.copied_from is not None:
            object.__setattr__(
                self, "copied_from", _freeze_json_mapping("copied_from", self.copied_from)
            )

    @property
    def cost_status(self) -> str:
        return "known" if self.cost_usd is not None else "unknown"

    @property
    def cost_known(self) -> bool:
        return self.cost_usd is not None

    @property
    def prompt_available(self) -> bool:
        return self.prompt_path is not None

    @property
    def prompt_unavailable(self) -> bool:
        return self.prompt_path is None

    @property
    def prompt_marker(self) -> str | None:
        return self.prompt_unavailable_marker

    @property
    def primary_image(self) -> AttemptImage:
        return self.images[0]

    @property
    def primary_image_index(self) -> int:
        return 0

    @property
    def primary_image_filename(self) -> str:
        return self.images[0].filename

    @property
    def extra_images(self) -> tuple[AttemptImage, ...]:
        return self.images[1:]

    @property
    def attempt_dir_name(self) -> str:
        return f"{self.attempt_number:03d}"

    @property
    def inventory_revision_hash(self) -> str:
        return self.inventory_sha256

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "completion_marker": self.completion_marker,
            "set_id": self.set_id,
            "asset_id": self.asset_id,
            "attempt_number": self.attempt_number,
            "provider": self.provider,
            "model": self.model,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "elapsed_s": self.elapsed_s,
            "cost_status": self.cost_status,
            "cost_usd": (
                format(self.cost_usd, "f") if self.cost_usd is not None else None
            ),
            "images": [image.to_dict() for image in self.images],
            "prompt": {
                "path": self.prompt_path,
                "sha256": self.prompt_sha256,
                "marker": self.prompt_unavailable_marker,
            },
            "references": {
                "attached": [reference.to_dict() for reference in self.attached_references],
                "missing": list(self.missing_references),
            },
            "specification": _thaw_json_value(self.specification),
            "inventory_sha256": self.inventory_sha256,
            "warnings": list(self.warnings),
            "notes": list(self.notes),
            "copied_from": (
                _thaw_json_value(self.copied_from)
                if self.copied_from is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AttemptRecord:
        if not isinstance(data, Mapping):
            raise ValidationFailed("attempt.json must contain a JSON object")
        required = {
            "format_version",
            "completion_marker",
            "set_id",
            "asset_id",
            "attempt_number",
            "provider",
            "model",
            "started_at",
            "completed_at",
            "elapsed_s",
            "cost_status",
            "cost_usd",
            "images",
            "prompt",
            "references",
            "specification",
            "inventory_sha256",
            "warnings",
            "notes",
            "copied_from",
        }
        unknown = set(data) - required
        if unknown:
            raise ValidationFailed(
                "attempt.json has unknown fields: " + ", ".join(sorted(unknown))
            )
        missing = required - set(data)
        if missing:
            raise ValidationFailed(
                "attempt.json is missing fields: " + ", ".join(sorted(missing))
            )

        raw_images = data["images"]
        if not isinstance(raw_images, list):
            raise ValidationFailed("attempt.json images must be a list")
        images = tuple(AttemptImage.from_dict(item) for item in raw_images)

        cost_status = data["cost_status"]
        raw_cost = data["cost_usd"]
        if cost_status == "unknown":
            if raw_cost is not None:
                raise ValidationFailed(
                    "attempt.json cost_usd must be null when cost_status is unknown"
                )
            cost: Decimal | None = None
        elif cost_status == "known":
            if not isinstance(raw_cost, str) or raw_cost == "":
                raise ValidationFailed(
                    "attempt.json cost_usd must be a decimal string when known"
                )
            try:
                cost = Decimal(raw_cost)
            except InvalidOperation as exc:
                raise ValidationFailed(
                    f"attempt.json cost_usd is invalid: {raw_cost!r}"
                ) from exc
            if not cost.is_finite() or cost < 0:
                raise ValidationFailed("attempt.json cost_usd must be finite and non-negative")
        else:
            raise ValidationFailed("attempt.json cost_status must be 'known' or 'unknown'")

        raw_prompt = data["prompt"]
        if not isinstance(raw_prompt, Mapping):
            raise ValidationFailed("attempt.json prompt must be an object")
        prompt_allowed = {"path", "sha256", "marker"}
        if set(raw_prompt) - prompt_allowed:
            raise ValidationFailed(
                "attempt.json prompt has unknown fields: "
                + ", ".join(sorted(set(raw_prompt) - prompt_allowed))
            )
        if set(raw_prompt) != prompt_allowed:
            raise ValidationFailed(
                "attempt.json prompt is missing fields: "
                + ", ".join(sorted(prompt_allowed - set(raw_prompt)))
            )

        raw_references = data["references"]
        if not isinstance(raw_references, Mapping):
            raise ValidationFailed("attempt.json references must be an object")
        if set(raw_references) != {"attached", "missing"}:
            raise ValidationFailed(
                "attempt.json references must contain exactly attached and missing"
            )
        raw_attached = raw_references["attached"]
        raw_missing = raw_references["missing"]
        if not isinstance(raw_attached, list) or not isinstance(raw_missing, list):
            raise ValidationFailed(
                "attempt.json reference lists must be lists"
            )
        attached = tuple(AttemptReference.from_dict(item) for item in raw_attached)

        raw_warnings = data["warnings"]
        raw_notes = data["notes"]
        if not isinstance(raw_warnings, list) or not isinstance(raw_notes, list):
            raise ValidationFailed("attempt.json warnings and notes must be lists")

        raw_copied = data["copied_from"]
        if raw_copied is not None and not isinstance(raw_copied, Mapping):
            raise ValidationFailed("attempt.json copied_from must be an object or null")

        return cls(
            format_version=data["format_version"],
            completion_marker=data["completion_marker"],
            set_id=data["set_id"],
            asset_id=data["asset_id"],
            attempt_number=data["attempt_number"],
            provider=data["provider"],
            model=data["model"],
            started_at=data["started_at"],
            completed_at=data["completed_at"],
            elapsed_s=data["elapsed_s"],
            cost_usd=cost,
            images=images,
            specification=data["specification"],
            prompt_path=raw_prompt["path"],
            prompt_sha256=raw_prompt["sha256"],
            prompt_unavailable_marker=raw_prompt["marker"],
            attached_references=attached,
            missing_references=tuple(raw_missing),
            inventory_sha256=data["inventory_sha256"],
            warnings=tuple(raw_warnings),
            notes=tuple(raw_notes),
            copied_from=raw_copied,
        )


@dataclass(frozen=True, slots=True)
class PreparedGeneration:
    """Exact prepared request shown on the preflight and confirmation sheet.

    ``preflight`` is the immutable ``PreflightResult`` produced by Task 5's
    ``PreflightService``. It is kept as an object without a runtime domain
    import so this module remains a pure domain layer.
    """

    set_id: str
    asset_id: str
    model: str
    prompt: str
    asset: AssetDefinition
    preflight: Any
    specification: Mapping[str, Any]
    inventory_sha256: str
    prepared_at: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        object.__setattr__(self, "asset_id", validate_asset_id(self.asset_id))
        object.__setattr__(self, "model", _require_text("model", self.model))
        if not isinstance(self.prompt, str):
            raise ValidationFailed("prepared prompt must be a string")
        if not isinstance(self.asset, AssetDefinition):
            raise ValidationFailed("prepared asset must be an AssetDefinition")
        if self.asset.id != self.asset_id:
            raise ValidationFailed("prepared asset ID does not match asset_id")
        if self.preflight is None or not callable(
            getattr(self.preflight, "request_hash", None)
        ):
            raise ValidationFailed("prepared generation requires a PreflightResult")
        if getattr(self.preflight, "asset_id", None) != self.asset_id:
            raise ValidationFailed("prepared preflight asset_id does not match")
        if getattr(self.preflight, "model_id", None) != self.model:
            raise ValidationFailed("prepared preflight model_id does not match")
        if getattr(self.preflight, "prompt", None) != self.prompt:
            raise ValidationFailed("prepared preflight prompt does not match")
        object.__setattr__(
            self, "specification", _freeze_json_mapping("specification", self.specification)
        )
        object.__setattr__(
            self,
            "inventory_sha256",
            _require_sha256("inventory_sha256", self.inventory_sha256),
        )
        object.__setattr__(
            self, "prepared_at", _validate_timestamp("prepared_at", self.prepared_at)
        )

    @property
    def model_id(self) -> str:
        return self.model

    @property
    def request_hash(self) -> str:
        return self.preflight.request_hash()

    @property
    def prompt_sha256(self) -> str:
        return sha256_text(self.prompt)

    @property
    def references(self) -> tuple[AttemptReference, ...]:
        result: list[AttemptReference] = []
        for reference in getattr(self.preflight, "references", ()):
            result.append(
                AttemptReference(
                    asset_id=reference.asset_id,
                    sha256=reference.sha256,
                    media_type=getattr(reference, "media_type", None),
                    export_path=getattr(reference, "export_path", None),
                )
            )
        return tuple(result)

    @property
    def reference_images(self) -> Any:
        """Full reference images (including data URLs) from the preflight."""
        return tuple(getattr(self.preflight, "references", ()))

    @property
    def reference_hashes(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            (reference.asset_id, reference.sha256) for reference in self.references
        )

    @property
    def attached_references(self) -> tuple[AttemptReference, ...]:
        return self.references

    @property
    def missing_references(self) -> tuple[str, ...]:
        return tuple(getattr(self.preflight, "missing_references", ()))

    @property
    def warnings(self) -> tuple[Any, ...]:
        return tuple(getattr(self.preflight, "warnings", ()))

    @property
    def blocks(self) -> tuple[Any, ...]:
        return tuple(getattr(self.preflight, "blocks", ()))

    @property
    def payload(self) -> Any:
        return getattr(self.preflight, "payload", None)

    @property
    def specification_sha256(self) -> str:
        return canonical_hash(self.specification)

    @property
    def asset_specification_sha256(self) -> str:
        asset_snapshot = self.specification.get("asset", {})
        return canonical_hash(asset_snapshot)

    @property
    def fingerprint(self) -> str:
        return canonical_hash(
            {
                "set_id": self.set_id,
                "asset_id": self.asset_id,
                "model": self.model,
                "request_hash": self.request_hash,
                "prompt_sha256": self.prompt_sha256,
                "reference_hashes": [list(item) for item in self.reference_hashes],
                "missing_references": list(self.missing_references),
                "specification_sha256": self.specification_sha256,
            }
        )

    def to_provider_request(self) -> Any:
        return self.preflight.payload.to_provider_request()

    @property
    def request(self) -> Any:
        """Return the exact ``ProviderRequest`` that confirmation authorizes."""
        return self.to_provider_request()

    @property
    def provider_request(self) -> Any:
        return self.to_provider_request()


@dataclass(frozen=True, slots=True)
class GenerationConfirmation:
    """A single explicit paid-call authorization bound to one prepared request."""

    confirmation_id: str
    set_id: str
    asset_id: str
    model: str
    request_hash: str
    prompt_sha256: str
    reference_hashes: tuple[tuple[str, str], ...]
    missing_references: tuple[str, ...]
    specification_sha256: str
    prepared_fingerprint: str
    confirmed_at: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "confirmation_id", _require_text("confirmation_id", self.confirmation_id)
        )
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        object.__setattr__(self, "asset_id", validate_asset_id(self.asset_id))
        object.__setattr__(self, "model", _require_text("model", self.model))
        object.__setattr__(
            self,
            "request_hash",
            _require_sha256("request_hash", self.request_hash),
        )
        object.__setattr__(
            self,
            "prompt_sha256",
            _require_sha256("prompt_sha256", self.prompt_sha256),
        )
        if isinstance(self.reference_hashes, (str, bytes)) or not isinstance(
            self.reference_hashes, Iterable
        ):
            raise ValidationFailed(
                "reference_hashes must be a sequence of (asset_id, sha256) pairs"
            )
        normalized: list[tuple[str, str]] = []
        for pair in self.reference_hashes:
            if isinstance(pair, (str, bytes)) or not isinstance(pair, Iterable):
                raise ValidationFailed(
                    "reference_hashes must contain (asset_id, sha256) pairs"
                )
            items = tuple(pair)
            if len(items) != 2:
                raise ValidationFailed(
                    "reference_hashes must contain (asset_id, sha256) pairs"
                )
            asset_id = validate_asset_id(items[0])
            digest = _require_sha256("reference sha256", items[1])
            normalized.append((asset_id, digest))
        if len({asset_id for asset_id, _ in normalized}) != len(normalized):
            raise ValidationFailed("reference_hashes must have unique asset IDs")
        object.__setattr__(self, "reference_hashes", tuple(normalized))

        missing = _string_tuple("missing_references", self.missing_references)
        missing = tuple(validate_asset_id(asset_id) for asset_id in missing)
        if len(set(missing)) != len(missing):
            raise ValidationFailed("missing_references must have unique asset IDs")
        object.__setattr__(self, "missing_references", missing)
        object.__setattr__(
            self,
            "specification_sha256",
            _require_sha256("specification_sha256", self.specification_sha256),
        )
        object.__setattr__(
            self,
            "prepared_fingerprint",
            _require_sha256("prepared_fingerprint", self.prepared_fingerprint),
        )
        object.__setattr__(
            self, "confirmed_at", _validate_timestamp("confirmed_at", self.confirmed_at)
        )

    @property
    def reference_hash_map(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.reference_hashes))

    def matches(self, prepared: PreparedGeneration) -> bool:
        if not isinstance(prepared, PreparedGeneration):
            return False
        return (
            self.set_id == prepared.set_id
            and self.asset_id == prepared.asset_id
            and self.model == prepared.model
            and self.request_hash == prepared.request_hash
            and self.prompt_sha256 == prepared.prompt_sha256
            and self.reference_hashes == prepared.reference_hashes
            and self.missing_references == prepared.missing_references
            and self.specification_sha256 == prepared.specification_sha256
            and self.prepared_fingerprint == prepared.fingerprint
        )
