"""Confirmed paid generation and immutable attempt recording."""

from __future__ import annotations

import hashlib
import math
import os
import re
import threading
import warnings as warnings_module
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

from PIL import Image

from assetgen.domain.attempts import (
    COMPLETION_MARKER,
    PROMPT_NOT_RECORDED,
    AttemptImage,
    AttemptRecord,
    AttemptReference,
    GenerationConfirmation,
    PreparedGeneration,
    canonical_hash,
    sha256_text,
)
from assetgen.domain.errors import (
    CapabilityError,
    ConflictError,
    IntegrityError,
    ValidationFailed,
)
from assetgen.domain.models import AssetDefinition, validate_asset_id
from assetgen.domain.project import Event, validate_set_id
from assetgen.formats.jsonio import dumps_json
from assetgen.generation.errors import ProviderError, ProviderResponseError
from assetgen.generation.models import (
    ImageProvider,
    ModelCatalog,
    ModelInfo,
    ProviderImage,
    ProviderRequest,
    ProviderResult,
)
from assetgen.generation.preflight import PreflightService
from assetgen.generation.references import ReferenceLoader
from assetgen.project import atomic
from assetgen.project.inventory import InventoryService
from assetgen.project.recovery import validate_completed_attempt_directory
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository

_NUMERIC_DIR_RE = re.compile(r"[0-9]+")
_INCOMPLETE_NUMBER_RE = re.compile(r"^\.incomplete-([0-9]+)-")
_QUARANTINE_NUMBER_RE = re.compile(r"^([0-9]+)(?:-[0-9]+)?$")

_PIL_MEDIA_TYPES = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
}
_MEDIA_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


def _sniff_media_type(data: bytes) -> str | None:
    """Minimal private PNG/JPEG/WebP signature check for returned images.

    Preflight ruling: Task 8 owns the canonical public
    ``assetgen.media.images.sniff_media_type``. Keep this private and small so
    it can be replaced when the media module lands.
    """

    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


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


def _resolve_clock(clock: object | None) -> Callable[[], object]:
    if clock is None:
        return lambda: datetime.now(timezone.utc)
    if callable(clock):
        return clock  # type: ignore[return-value]
    now = getattr(clock, "now", None)
    if callable(now):
        return now
    raise ValidationFailed(
        "clock must be callable or provide a callable now() method"
    )


def _format_clock_value(clock: Callable[[], object]) -> str:
    value = clock()
    if isinstance(value, str):
        return _validate_timestamp("clock timestamp", value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValidationFailed("clock datetime must be timezone-aware UTC")
        utc = value.astimezone(timezone.utc)
        return utc.isoformat(timespec="microseconds").replace("+00:00", "Z")
    raise ValidationFailed("clock must return a datetime or UTC ISO-8601 string")


def _plain_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_json_value(item) for item in value]
    return value


def _asset_snapshot(asset: AssetDefinition) -> dict[str, Any]:
    output = asset.output

    def dimensions(pair: tuple[int, int]) -> list[int]:
        return [pair[0], pair[1]]

    source_size = output.source_size
    return {
        "id": asset.id,
        "title": asset.title,
        "kind": asset.kind,
        "groups": list(asset.groups),
        "order": asset.order,
        "generate": asset.generate,
        "references": list(asset.references),
        "prompt": asset.prompt,
        "mood": asset.mood,
        "acceptance": asset.acceptance,
        "extensions": dict(asset.extensions),
        "output": {
            "size": f"{output.size[0]}x{output.size[1]}",
            "size_dimensions": dimensions(output.size),
            "source_size": (
                f"{source_size[0]}x{source_size[1]}"
                if source_size is not None
                else None
            ),
            "source_size_dimensions": (
                dimensions(source_size) if source_size is not None else None
            ),
            "aspect": f"{output.aspect[0]}:{output.aspect[1]}",
            "aspect_ratio": dimensions(output.aspect),
            "alpha": output.alpha.value,
            "format": output.format.value,
            "destination": str(output.destination),
        },
    }


def _preflight_warnings(preflight: Any) -> list[dict[str, Any]]:
    return [
        {
            "code": warning.code,
            "message": warning.message,
            "requires_acknowledgement": warning.requires_acknowledgement,
        }
        for warning in getattr(preflight, "warnings", ())
    ]


def _preflight_blocks(preflight: Any) -> list[dict[str, Any]]:
    return [
        {
            "code": block.code,
            "message": block.message,
            "requires_acknowledgement": block.requires_acknowledgement,
        }
        for block in getattr(preflight, "blocks", ())
    ]


def _attempt_references(references: Iterable[Any]) -> tuple[AttemptReference, ...]:
    result: list[AttemptReference] = []
    for reference in references:
        if isinstance(reference, AttemptReference):
            result.append(reference)
            continue
        asset_id = getattr(reference, "asset_id", None)
        digest = getattr(reference, "sha256", None)
        if not isinstance(asset_id, str) or not isinstance(digest, str):
            raise ValidationFailed("reference must carry asset_id and sha256")
        result.append(
            AttemptReference(
                asset_id=asset_id,
                sha256=digest,
                media_type=getattr(reference, "media_type", None),
                export_path=getattr(reference, "export_path", None),
            )
        )
    return tuple(result)


def _build_specification(
    asset: AssetDefinition,
    model_info: ModelInfo,
    prompt: str,
    preflight: Any,
    inventory_sha256: str,
    references: Sequence[AttemptReference],
    missing_references: Sequence[str],
) -> dict[str, Any]:
    asset_snapshot = _asset_snapshot(asset)
    warnings = _preflight_warnings(preflight)
    blocks = _preflight_blocks(preflight)
    image_config = _plain_json_value(getattr(preflight.payload, "image_config", {}))
    reference_items = [reference.to_dict() for reference in references]
    request_snapshot = {
        "model": model_info.id,
        "provider": "openrouter",
        "prompt": prompt,
        "prompt_sha256": sha256_text(prompt),
        "n": 1,
        "image_config": image_config,
        "references": reference_items,
        "missing_references": list(missing_references),
        "warnings": warnings,
        "blocks": blocks,
    }
    return {
        "inventory_sha256": inventory_sha256,
        "asset": asset_snapshot,
        "output": asset_snapshot["output"],
        "request": request_snapshot,
        "warnings": warnings,
        "blocks": blocks,
    }


def _fsync_directory(directory: Path) -> None:
    fd = -1
    try:
        fd = os.open(directory, os.O_RDONLY)
        os.fsync(fd)
    except OSError:
        pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _decode_image_bytes(data: bytes, index: int) -> tuple[str, int, int]:
    try:
        with warnings_module.catch_warnings():
            warnings_module.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as candidate:
                candidate.verify()
            with Image.open(BytesIO(data)) as candidate:
                candidate.load()
                width, height = candidate.size
                pil_format = candidate.format
    except Exception as exc:
        raise ProviderResponseError(
            f"provider image {index} is malformed or oversized: {exc}"
        ) from exc
    media_type = _PIL_MEDIA_TYPES.get(pil_format or "")
    if media_type is None:
        raise ProviderResponseError(
            f"provider image {index} is not a recognized PNG, JPEG, or WebP image"
        )
    if (
        isinstance(width, bool)
        or isinstance(height, bool)
        or not isinstance(width, int)
        or not isinstance(height, int)
        or width <= 0
        or height <= 0
    ):
        raise ProviderResponseError(
            f"provider image {index} has invalid dimensions"
        )
    return media_type, width, height


def _validate_provider_images(
    images: Any,
) -> tuple[tuple[bytes, str, str, int, int, str], ...]:
    if isinstance(images, (str, bytes)) or not isinstance(images, Iterable):
        raise ProviderResponseError("provider returned a malformed image sequence")
    items = tuple(images)
    if not items:
        raise ProviderResponseError("provider returned no images")
    validated: list[tuple[bytes, str, str, int, int, str]] = []
    seen_digests: set[str] = set()
    for index, image in enumerate(items, 1):
        if not isinstance(image, ProviderImage):
            raise ProviderResponseError(f"provider image {index} is malformed")
        data = image.data
        if not isinstance(data, bytes) or data == b"":
            raise ProviderResponseError(f"provider image {index} is empty")
        sniffed = _sniff_media_type(data)
        if sniffed is None:
            raise ProviderResponseError(
                f"provider image {index} has an unrecognized signature"
            )
        if image.media_type != sniffed:
            raise ProviderResponseError(
                f"provider image {index} media type {image.media_type!r} does not "
                f"match its bytes ({sniffed!r})"
            )
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen_digests:
            raise ProviderResponseError(
                f"provider image {index} duplicates an earlier image entry"
            )
        seen_digests.add(digest)
        detected, width, height = _decode_image_bytes(data, index)
        if detected != sniffed:
            raise ProviderResponseError(
                f"provider image {index} signature and decoded format disagree"
            )
        filename = f"{index:02d}{_MEDIA_EXTENSIONS[sniffed]}"
        validated.append((data, filename, sniffed, width, height, digest))
    return tuple(validated)


@dataclass(frozen=True, slots=True)
class IncompleteAttempt:
    """Handle for one uniquely named incomplete attempt directory."""

    set_id: str
    asset_id: str
    attempt_number: int
    directory: Path
    started_at: str
    prompt: str | None = None

    @property
    def path(self) -> Path:
        return self.directory


class AttemptRecorder:
    """Stage, validate, finalize, and list immutable attempt directories."""

    def __init__(self, store: ProjectStore, *, clock: object | None = None) -> None:
        if not isinstance(store, ProjectStore):
            raise ValidationFailed("AttemptRecorder requires a ProjectStore")
        self.store = store
        self._clock = _resolve_clock(clock)
        self._lock = threading.Lock()

    def _now_iso(self) -> str:
        return _format_clock_value(self._clock)

    def _require_writable(self) -> None:
        if not self.store.writable:
            raise ConflictError("project is open read-only")

    def _require_set(self, set_id: str) -> str:
        validated = validate_set_id(set_id)
        if not self.store.paths.set_metadata(validated).is_file():
            raise ValidationFailed(f"unknown set {validated!r}")
        return validated

    def _reserved_numbers(self, set_id: str, asset_id: str) -> set[int]:
        numbers: set[int] = set()
        asset_dir = self.store.paths.asset_attempts_dir(set_id, asset_id)
        try:
            if asset_dir.is_dir():
                entries = list(asset_dir.iterdir())
            else:
                entries = []
        except OSError as exc:
            raise IntegrityError(
                f"cannot inspect attempt directory {asset_dir}: {exc}"
            ) from exc
        for entry in entries:
            name = entry.name
            if _NUMERIC_DIR_RE.fullmatch(name):
                numbers.add(int(name))
                continue
            match = _INCOMPLETE_NUMBER_RE.match(name)
            if match:
                numbers.add(int(match.group(1)))

        quarantine_dir = (
            self.store.root / "quarantine" / "attempts" / set_id / asset_id
        )
        try:
            if quarantine_dir.is_dir() and not quarantine_dir.is_symlink():
                quarantined_entries = list(quarantine_dir.iterdir())
            else:
                quarantined_entries = []
        except OSError as exc:
            raise IntegrityError(
                f"cannot inspect quarantined attempts {quarantine_dir}: {exc}"
            ) from exc
        for entry in quarantined_entries:
            name = entry.name
            match = _INCOMPLETE_NUMBER_RE.match(name)
            if match:
                numbers.add(int(match.group(1)))
                continue
            match = _QUARANTINE_NUMBER_RE.fullmatch(name)
            if match:
                numbers.add(int(match.group(1)))
        return numbers

    def _allocate_number(
        self, set_id: str, asset_id: str, requested: int | None
    ) -> int:
        reserved = self._reserved_numbers(set_id, asset_id)
        if requested is not None:
            if (
                isinstance(requested, bool)
                or not isinstance(requested, int)
                or requested <= 0
            ):
                raise ValidationFailed("attempt_number must be a positive integer")
            if requested in reserved:
                raise ConflictError(
                    f"attempt number {requested} is already reserved for "
                    f"{asset_id!r} in set {set_id!r}"
                )
            return requested
        return (max(reserved) if reserved else 0) + 1

    def begin(
        self,
        set_id: str,
        asset_id: str,
        prompt: str | None = None,
        *,
        started_at: str | None = None,
        attempt_number: int | None = None,
    ) -> IncompleteAttempt:
        """Create a uniquely named incomplete directory and reserve a number."""

        self._require_writable()
        validated_set = self._require_set(set_id)
        validated_asset = validate_asset_id(asset_id)
        if prompt is not None and not isinstance(prompt, str):
            raise ValidationFailed("attempt prompt must be a string or None")
        if started_at is None:
            start = self._now_iso()
        else:
            start = _validate_timestamp("started_at", started_at)

        with self._lock:
            number = self._allocate_number(
                validated_set, validated_asset, attempt_number
            )
            asset_dir = self.store.paths.asset_attempts_dir(
                validated_set, validated_asset
            )
            try:
                asset_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot create attempts directory {asset_dir}: {exc}"
                ) from exc
            staging = asset_dir / f".incomplete-{number:03d}-{uuid4().hex}"
            try:
                staging.mkdir()
            except OSError as exc:
                raise IntegrityError(
                    f"cannot create incomplete attempt directory {staging}: {exc}"
                ) from exc
            if prompt is not None:
                try:
                    atomic.atomic_write_text(staging / "prompt.txt", prompt)
                except BaseException as exc:
                    self._write_failure_diagnostic(
                        staging,
                        reason=str(exc) or type(exc).__name__,
                        error_type=type(exc).__name__,
                    )
                    raise
        return IncompleteAttempt(
            set_id=validated_set,
            asset_id=validated_asset,
            attempt_number=number,
            directory=staging,
            started_at=start,
            prompt=prompt,
        )

    def _write_failure_diagnostic(
        self,
        directory: Path,
        *,
        reason: str,
        error_type: str | None,
    ) -> None:
        try:
            payload = {
                "error": reason,
                "error_type": error_type,
                "failed_at": self._now_iso(),
            }
            atomic.atomic_write_text(directory / "failure.json", dumps_json(payload))
        except Exception:
            # The incomplete directory itself is the recoverable diagnostic; a
            # disk-full failure must not hide the original error.
            pass

    def fail(
        self,
        incomplete: IncompleteAttempt,
        reason: str | BaseException = "provider call failed",
        *,
        error_type: str | None = None,
    ) -> None:
        """Leave diagnostic incomplete data in place for startup recovery."""

        if not isinstance(incomplete, IncompleteAttempt):
            raise ValidationFailed("fail requires an IncompleteAttempt handle")
        if isinstance(reason, BaseException):
            if error_type is None:
                error_type = type(reason).__name__
            reason_text = str(reason) or type(reason).__name__
        elif isinstance(reason, str):
            reason_text = reason
        else:
            raise ValidationFailed("failure reason must be a string or exception")
        if incomplete.directory.is_dir():
            self._write_failure_diagnostic(
                incomplete.directory,
                reason=reason_text or "provider call failed",
                error_type=error_type,
            )

    def complete(
        self,
        incomplete: IncompleteAttempt,
        *,
        provider: str,
        model: str,
        elapsed_s: float,
        cost_usd: Decimal | None,
        images: Sequence[ProviderImage],
        completed_at: str | None = None,
        attached_references: Sequence[Any] = (),
        missing_references: Sequence[str] = (),
        specification: Mapping[str, Any] | None = None,
        inventory_sha256: str | None = None,
        warnings: Sequence[str] = (),
        notes: Sequence[str] = (),
        copied_from: Mapping[str, Any] | None = None,
        prompt_unavailable_marker: str | None = None,
        prompt: str | None = None,
    ) -> AttemptRecord:
        """Validate all data, write images/prompt then metadata, and rename."""

        self._require_writable()
        if not isinstance(incomplete, IncompleteAttempt):
            raise ValidationFailed("complete requires an IncompleteAttempt handle")
        if prompt is not None:
            if not isinstance(prompt, str):
                raise ValidationFailed("prompt must be a string or None")
            incomplete = IncompleteAttempt(
                set_id=incomplete.set_id,
                asset_id=incomplete.asset_id,
                attempt_number=incomplete.attempt_number,
                directory=incomplete.directory,
                started_at=incomplete.started_at,
                prompt=prompt,
            )
        staging = incomplete.directory
        if not staging.is_dir():
            raise IntegrityError(
                f"incomplete attempt directory {staging} no longer exists"
            )
        try:
            if not isinstance(provider, str) or provider.strip() == "":
                raise ValidationFailed("provider must be a non-empty string")
            if not isinstance(model, str) or model.strip() == "":
                raise ValidationFailed("model must be a non-empty string")
            if (
                isinstance(elapsed_s, bool)
                or not isinstance(elapsed_s, (int, float))
                or not math.isfinite(float(elapsed_s))
                or elapsed_s < 0
            ):
                raise ProviderResponseError(
                    "provider returned an invalid elapsed duration"
                )
            if cost_usd is not None:
                if not isinstance(cost_usd, Decimal):
                    raise ProviderResponseError(
                        "provider returned an invalid cost"
                    )
                if not cost_usd.is_finite() or cost_usd < 0:
                    raise ProviderResponseError(
                        "provider returned an invalid cost"
                    )
            completed = (
                self._now_iso()
                if completed_at is None
                else _validate_timestamp("completed_at", completed_at)
            )

            validated_images = _validate_provider_images(images)

            if incomplete.prompt is not None:
                if prompt_unavailable_marker is not None:
                    raise ValidationFailed(
                        "prompt_unavailable_marker cannot be used when a prompt exists"
                    )
                prompt_path: str | None = "prompt.txt"
                prompt_sha256: str | None = sha256_text(incomplete.prompt)
                marker: str | None = None
                prompt_text: str | None = incomplete.prompt
            else:
                if prompt_unavailable_marker != PROMPT_NOT_RECORDED:
                    raise ValidationFailed(
                        "attempt without a prompt requires the prompt-not-recorded marker"
                    )
                prompt_path = None
                prompt_sha256 = None
                marker = PROMPT_NOT_RECORDED
                prompt_text = None

            image_records: list[AttemptImage] = []
            for data, filename, media_type, width, height, digest in validated_images:
                atomic.atomic_write_bytes(staging / filename, data)
                image_records.append(
                    AttemptImage(
                        filename=filename,
                        media_type=media_type,
                        width=width,
                        height=height,
                        sha256=digest,
                    )
                )
            if prompt_text is not None:
                atomic.atomic_write_text(staging / "prompt.txt", prompt_text)
            elif (staging / "prompt.txt").exists():
                raise IntegrityError(
                    "unexpected prompt.txt for an attempt marked prompt-unavailable"
                )

            spec_mapping = {} if specification is None else specification
            if not isinstance(spec_mapping, Mapping):
                raise ValidationFailed("specification must be a mapping")
            if inventory_sha256 is None:
                derived_sha = spec_mapping.get("inventory_sha256", "")
                inventory_sha256 = derived_sha if isinstance(derived_sha, str) else ""
            attached = _attempt_references(attached_references)

            record = AttemptRecord(
                set_id=incomplete.set_id,
                asset_id=incomplete.asset_id,
                attempt_number=incomplete.attempt_number,
                provider=provider,
                model=model,
                started_at=incomplete.started_at,
                completed_at=completed,
                elapsed_s=elapsed_s,
                cost_usd=cost_usd,
                images=tuple(image_records),
                specification=spec_mapping,
                prompt_path=prompt_path,
                prompt_sha256=prompt_sha256,
                prompt_unavailable_marker=marker,
                attached_references=attached,
                missing_references=tuple(missing_references),
                inventory_sha256=inventory_sha256,
                warnings=tuple(warnings),
                notes=tuple(notes),
                copied_from=copied_from,
            )

            # Write metadata last; only a complete attempt.json carries the
            # completion marker, and only then is the directory promoted.
            atomic.atomic_write_text(
                staging / "attempt.json", dumps_json(record.to_dict())
            )
            _fsync_directory(staging)

            final_dir = self.store.paths.attempt_dir(
                record.set_id, record.asset_id, record.attempt_number
            )
            if final_dir.exists() or final_dir.is_symlink():
                raise IntegrityError(
                    f"attempt directory {final_dir} already exists"
                )
            try:
                os.replace(staging, final_dir)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot finalize attempt directory {final_dir}: {exc}"
                ) from exc
            _fsync_directory(final_dir.parent)

            attempt_relative = (
                f"sets/{record.set_id}/attempts/{record.asset_id}/"
                f"{record.attempt_dir_name}"
            )
            event = Event(
                id=f"evt-{uuid4().hex}",
                type="attempt.recorded",
                timestamp=record.completed_at,
                payload={
                    "set_id": record.set_id,
                    "asset_id": record.asset_id,
                    "attempt_number": record.attempt_number,
                    "attempt_dir": attempt_relative,
                    "provider": record.provider,
                    "model": record.model,
                    "cost_status": record.cost_status,
                    "cost_usd": (
                        format(record.cost_usd, "f")
                        if record.cost_usd is not None
                        else None
                    ),
                    "image_count": len(record.images),
                    "primary_image": record.primary_image.filename,
                    "primary_sha256": record.primary_image.sha256,
                    "prompt_path": record.prompt_path,
                    "prompt_marker": record.prompt_unavailable_marker,
                },
            )
            try:
                self.store.append_event(event)
            except BaseException:
                # Keep the project consistent: no completed attempt without
                # its event history entry.
                try:
                    os.replace(final_dir, staging)
                except OSError:
                    pass
                raise
            return record
        except BaseException as exc:
            error: BaseException = exc
            if isinstance(exc, OSError):
                error = IntegrityError(
                    f"cannot complete attempt directory {staging}: {exc}"
                )
            if staging.is_dir():
                self._write_failure_diagnostic(
                    staging,
                    reason=str(error) or type(error).__name__,
                    error_type=type(error).__name__,
                )
            if error is exc:
                raise
            raise error from exc

    def list(self, set_id: str, asset_id: str) -> tuple[AttemptRecord, ...]:
        """Return completed, validated attempts ordered by attempt number."""

        validated_set = self._require_set(set_id)
        validated_asset = validate_asset_id(asset_id)
        asset_dir = self.store.paths.asset_attempts_dir(
            validated_set, validated_asset
        )
        try:
            if not asset_dir.is_dir():
                return ()
            entries = sorted(asset_dir.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            raise IntegrityError(
                f"cannot inspect attempts directory {asset_dir}: {exc}"
            ) from exc
        records: list[AttemptRecord] = []
        for entry in entries:
            if not _NUMERIC_DIR_RE.fullmatch(entry.name):
                continue
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                record = validate_completed_attempt_directory(
                    entry,
                    expected_set_id=validated_set,
                    expected_asset_id=validated_asset,
                    expected_attempt_number=int(entry.name),
                )
            except (IntegrityError, ValidationFailed):
                # Incomplete or invalid directories are left for startup
                # recovery to quarantine; they are never presented as valid.
                continue
            records.append(record)
        records.sort(key=lambda item: item.attempt_number)
        return tuple(records)

    def get(
        self, set_id: str, asset_id: str, attempt_number: int
    ) -> AttemptRecord:
        """Return one validated completed attempt."""

        validated_set = self._require_set(set_id)
        validated_asset = validate_asset_id(asset_id)
        if (
            isinstance(attempt_number, bool)
            or not isinstance(attempt_number, int)
            or attempt_number <= 0
        ):
            raise ValidationFailed("attempt_number must be a positive integer")
        directory = self.store.paths.attempt_dir(
            validated_set, validated_asset, attempt_number
        )
        try:
            return validate_completed_attempt_directory(
                directory,
                expected_set_id=validated_set,
                expected_asset_id=validated_asset,
                expected_attempt_number=attempt_number,
            )
        except IntegrityError as exc:
            raise IntegrityError(
                f"invalid completed attempt directory {directory}: {exc}"
            ) from exc

    def directory(
        self, set_id: str, asset_id: str, attempt_number: int
    ) -> Path:
        """Return the immutable directory path for a completed attempt."""

        return self.store.paths.attempt_dir(set_id, asset_id, attempt_number)


class GenerationService:
    """Prepare, confirm, and execute one sequential paid generation call."""

    def __init__(
        self,
        store: ProjectStore,
        provider: ImageProvider,
        *,
        clock: object | None = None,
    ) -> None:
        if not isinstance(store, ProjectStore):
            raise ValidationFailed("GenerationService requires a ProjectStore")
        if provider is None or not callable(getattr(provider, "generate", None)):
            raise ValidationFailed("GenerationService requires an ImageProvider")
        self.store = store
        self.provider = provider
        self.attempts = AttemptRecorder(store, clock=clock)
        self._clock = _resolve_clock(clock)
        self._working = WorkingRepository(store)
        self._inventory = InventoryService(store)
        self._references = ReferenceLoader(store)
        self._preflight = PreflightService()
        self._catalog = ModelCatalog(provider)
        self._active_assets: set[tuple[str, str]] = set()
        self._active_lock = threading.Lock()
        self._call_lock = threading.Lock()
        self._used_confirmations: set[str] = set()
        self._confirmation_lock = threading.Lock()

    def _now_iso(self) -> str:
        return _format_clock_value(self._clock)

    def _require_writable(self) -> None:
        if not self.store.writable:
            raise ConflictError("project is open read-only")

    def _require_set(self, set_id: str) -> str:
        validated = validate_set_id(set_id)
        if not self.store.paths.set_metadata(validated).is_file():
            raise ValidationFailed(f"unknown set {validated!r}")
        return validated

    def _resolve_model(self, model: object) -> ModelInfo:
        if isinstance(model, ModelInfo):
            return model
        if isinstance(model, str):
            return self._catalog.require(model)
        raise ValidationFailed("model must be a ModelInfo or a model ID string")

    def _assert_prepared_current(self, prepared: PreparedGeneration) -> None:
        try:
            self._require_set(prepared.set_id)
            current_asset = self._inventory.asset(prepared.asset_id)
            if canonical_hash(_asset_snapshot(current_asset)) != (
                prepared.asset_specification_sha256
            ):
                raise ConflictError(
                    "prepared generation is stale: asset specification changed"
                )
            current_prompt = self._working.working_prompt(
                prepared.set_id, prepared.asset_id
            )
            if (
                current_prompt != prepared.prompt
                or sha256_text(current_prompt) != prepared.prompt_sha256
            ):
                raise ConflictError(
                    "prepared generation is stale: working prompt changed"
                )
            resolution = self._references.resolve(
                prepared.set_id, prepared.asset_id
            )
            current_hashes = tuple(
                (reference.asset_id, reference.sha256)
                for reference in resolution.attached
            )
            if current_hashes != prepared.reference_hashes:
                raise ConflictError(
                    "prepared generation is stale: attached references changed"
                )
            if tuple(resolution.missing) != prepared.missing_references:
                raise ConflictError(
                    "prepared generation is stale: missing references changed"
                )
        except ConflictError:
            raise
        except ValidationFailed as exc:
            raise ConflictError(f"prepared generation is stale: {exc}") from exc

    def prepare(
        self,
        set_id: str,
        asset_id: str,
        model: ModelInfo | str,
    ) -> PreparedGeneration:
        """Build the exact preflight request without making any provider call."""

        self._require_writable()
        validated_set = self._require_set(set_id)
        validated_asset = validate_asset_id(asset_id)
        model_info = self._resolve_model(model)
        asset = self._inventory.asset(validated_asset)
        prompt = self._working.working_prompt(validated_set, asset.id)
        resolution = self._references.resolve(validated_set, asset.id)
        preflight = self._preflight.build(model_info, asset, prompt, resolution)
        if preflight.is_blocked:
            details = "; ".join(
                f"{block.code}: {block.message}" for block in preflight.blocks
            )
            raise CapabilityError(f"generation blocked by preflight: {details}")
        inventory_sha256 = self.store.inventory_hash()
        references = _attempt_references(preflight.references)
        specification = _build_specification(
            asset=asset,
            model_info=model_info,
            prompt=prompt,
            preflight=preflight,
            inventory_sha256=inventory_sha256,
            references=references,
            missing_references=tuple(preflight.missing_references),
        )
        return PreparedGeneration(
            set_id=validated_set,
            asset_id=asset.id,
            model=model_info.id,
            prompt=prompt,
            asset=asset,
            preflight=preflight,
            specification=specification,
            inventory_sha256=inventory_sha256,
            prepared_at=self._now_iso(),
        )

    def confirm(self, prepared: PreparedGeneration) -> GenerationConfirmation:
        """Create one explicit paid-call confirmation for the current request."""

        self._require_writable()
        if not isinstance(prepared, PreparedGeneration):
            raise ValidationFailed("confirm requires a PreparedGeneration")
        self._assert_prepared_current(prepared)
        return GenerationConfirmation(
            confirmation_id=f"confirm-{uuid4().hex}",
            set_id=prepared.set_id,
            asset_id=prepared.asset_id,
            model=prepared.model,
            request_hash=prepared.request_hash,
            prompt_sha256=prepared.prompt_sha256,
            reference_hashes=prepared.reference_hashes,
            missing_references=prepared.missing_references,
            specification_sha256=prepared.specification_sha256,
            prepared_fingerprint=prepared.fingerprint,
            confirmed_at=self._now_iso(),
        )

    def _validate_provider_result(self, result: object) -> ProviderResult:
        if not isinstance(result, ProviderResult):
            raise ProviderResponseError("provider returned a malformed result")
        if not isinstance(result.images, tuple) or not result.images:
            raise ProviderResponseError("provider returned no images")
        cost = result.cost_usd
        if cost is not None:
            if not isinstance(cost, Decimal) or not cost.is_finite() or cost < 0:
                raise ProviderResponseError("provider returned an invalid cost")
        elapsed = result.elapsed_s
        if (
            isinstance(elapsed, bool)
            or not isinstance(elapsed, (int, float))
            or not math.isfinite(float(elapsed))
            or elapsed < 0
        ):
            raise ProviderResponseError(
                "provider returned an invalid elapsed duration"
            )
        return result

    def _verify_provider_request(
        self, request: ProviderRequest, prepared: PreparedGeneration
    ) -> None:
        if request.model != prepared.model or request.prompt != prepared.prompt:
            raise IntegrityError("provider request does not match the prepared request")
        if request.n != 1:
            raise IntegrityError("provider request n must be 1")

    def generate(
        self,
        prepared: PreparedGeneration,
        confirmation: GenerationConfirmation,
    ) -> AttemptRecord:
        """Execute one confirmed provider call and record one immutable attempt."""

        if not isinstance(prepared, PreparedGeneration):
            raise ValidationFailed("generate requires a PreparedGeneration")
        if not isinstance(confirmation, GenerationConfirmation):
            raise ValidationFailed("generate requires a GenerationConfirmation")
        self._require_writable()
        if not confirmation.matches(prepared):
            raise ConflictError(
                "confirmation does not match the prepared generation"
            )

        key = (prepared.set_id, prepared.asset_id)
        with self._active_lock:
            if key in self._active_assets:
                raise ConflictError(
                    f"generation is already running for asset "
                    f"{prepared.asset_id!r} in set {prepared.set_id!r}"
                )
            self._active_assets.add(key)

        acquired_call_lock = False
        try:
            self._call_lock.acquire()
            acquired_call_lock = True
            # State may have changed while this call waited for the queue.
            self._assert_prepared_current(prepared)
            with self._confirmation_lock:
                if confirmation.confirmation_id in self._used_confirmations:
                    raise ConflictError("confirmation has already been used")
                self._used_confirmations.add(confirmation.confirmation_id)

            started_at = self._now_iso()
            handle = self.attempts.begin(
                prepared.set_id,
                prepared.asset_id,
                prompt=prepared.prompt,
                started_at=started_at,
            )
            request = prepared.to_provider_request()
            self._verify_provider_request(request, prepared)
            try:
                result = self.provider.generate(request)
            except ProviderError as exc:
                self.attempts.fail(
                    handle, str(exc), error_type=type(exc).__name__
                )
                raise
            except ValidationFailed as exc:
                error = ProviderResponseError(
                    f"provider returned a malformed response: {exc}"
                )
                self.attempts.fail(
                    handle, str(error), error_type="ProviderResponseError"
                )
                raise error from exc
            except Exception as exc:
                self.attempts.fail(
                    handle,
                    str(exc) or type(exc).__name__,
                    error_type=type(exc).__name__,
                )
                raise
            try:
                validated_result = self._validate_provider_result(result)
            except ProviderResponseError as exc:
                self.attempts.fail(
                    handle, str(exc), error_type="ProviderResponseError"
                )
                raise
            try:
                return self.attempts.complete(
                    handle,
                    provider="openrouter",
                    model=prepared.model,
                    elapsed_s=validated_result.elapsed_s,
                    cost_usd=validated_result.cost_usd,
                    images=validated_result.images,
                    attached_references=prepared.references,
                    missing_references=prepared.missing_references,
                    specification=prepared.specification,
                    inventory_sha256=prepared.inventory_sha256,
                    warnings=tuple(
                        warning.message for warning in prepared.warnings
                    ),
                    notes=(),
                    copied_from=None,
                )
            except OSError as exc:
                raise IntegrityError(
                    f"cannot record completed attempt: {exc}"
                ) from exc
        finally:
            if acquired_call_lock:
                self._call_lock.release()
            with self._active_lock:
                self._active_assets.discard(key)
