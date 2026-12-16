"""Approval, revocation, review assignment, and specification-drift transactions."""

from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from assetgen.domain.approval import (
    Approval,
    ApprovalReport,
    SecondReviewAssignment,
    normalize_reviewer_name,
)
from assetgen.domain.attempts import AttemptRecord
from assetgen.domain.errors import (
    ApprovalError,
    AssetGenError,
    ConflictError,
    IntegrityError,
    ValidationFailed,
)
from assetgen.domain.models import Alpha, AssetDefinition, validate_asset_id
from assetgen.domain.project import (
    AssetState,
    AssetStatus,
    Event,
    SetState,
    validate_set_id,
)
from assetgen.export import LosslessExporter, ValidationFinding
from assetgen.generation.service import AttemptRecorder
from assetgen.media.images import ImageInfo, read_image_info
from assetgen.project.atomic import atomic_write_bytes, safe_join, sha256_file
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore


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


def _resolve_clock(clock: object | None):
    if clock is None:
        return lambda: datetime.now(timezone.utc)
    if callable(clock):
        return clock
    now = getattr(clock, "now", None)
    if callable(now):
        return now
    raise ValidationFailed(
        "clock must be callable or provide a callable now() method"
    )


def _format_clock_value(clock) -> str:
    value = clock()
    if isinstance(value, str):
        return _validate_timestamp("clock timestamp", value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValidationFailed("clock datetime must be timezone-aware UTC")
        utc = value.astimezone(timezone.utc)
        return utc.isoformat(timespec="microseconds").replace("+00:00", "Z")
    raise ValidationFailed("clock must return a datetime or UTC ISO-8601 string")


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


def _normalize_validators(
    validators: object,
) -> tuple[tuple[str | None, Any], ...]:
    if isinstance(validators, Mapping):
        normalized: list[tuple[str | None, Any]] = []
        for name, validator in validators.items():
            if not isinstance(name, str) or name == "":
                raise ValidationFailed("validator capability names must be non-empty strings")
            if not callable(getattr(validator, "validate", None)):
                raise ValidationFailed(
                    f"validator for {name!r} must provide a callable validate() method"
                )
            normalized.append((name, validator))
        return tuple(normalized)
    if isinstance(validators, (str, bytes)) or not isinstance(validators, Iterable):
        raise ValidationFailed(
            "validators must be a sequence or mapping of approval validators"
        )
    items: list[tuple[str | None, Any]] = []
    for validator in validators:
        if not callable(getattr(validator, "validate", None)):
            raise ValidationFailed(
                "validators must provide a callable validate() method"
            )
        items.append((None, validator))
    return tuple(items)


def _normalize_acknowledged_warnings(value: object) -> frozenset[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ValidationFailed(
            "acknowledged_warnings must be a collection of warning codes or findings"
        )
    codes: set[str] = set()
    for item in value:
        if isinstance(item, ValidationFinding):
            codes.add(item.code)
        elif isinstance(item, str):
            if item == "":
                raise ValidationFailed("warning acknowledgement codes must not be empty")
            codes.add(item)
        else:
            raise ValidationFailed(
                "acknowledged_warnings must contain warning codes or ValidationFinding values"
            )
    return frozenset(codes)


@dataclass(frozen=True, slots=True)
class ApprovalCheck:
    """Pre-approval inspection of the selected attempt's primary image."""

    set_id: str
    asset_id: str
    attempt_number: int
    primary_image_index: int
    primary_image_filename: str
    master_sha256: str
    export_path: str
    export_suffix: str
    media_type: str
    width: int
    height: int
    has_alpha: bool
    has_transparency: bool
    findings: tuple[ValidationFinding, ...] = ()

    @property
    def blocking_findings(self) -> tuple[ValidationFinding, ...]:
        return tuple(finding for finding in self.findings if finding.is_blocking)

    @property
    def warnings(self) -> tuple[ValidationFinding, ...]:
        return tuple(finding for finding in self.findings if not finding.is_blocking)

    @property
    def warning_codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(finding.code for finding in self.warnings))


@dataclass(frozen=True, slots=True)
class _Inspection:
    check: ApprovalCheck
    attempt: AttemptRecord
    asset: AssetDefinition
    info: ImageInfo
    master_path: Path
    export_path: Path
    export_suffix: str


class ApprovalService:
    """Approve, revoke, and route second-review work for one project store."""

    def __init__(
        self,
        store: ProjectStore,
        validators: object = (),
        *,
        exporter: object | None = None,
        clock: object | None = None,
    ) -> None:
        if not isinstance(store, ProjectStore):
            raise ValidationFailed("ApprovalService requires a ProjectStore")
        if exporter is not None and not callable(getattr(exporter, "export", None)):
            raise ValidationFailed("exporter must provide a callable export() method")
        self.store = store
        self.exporter = exporter if exporter is not None else LosslessExporter()
        self._validators = _normalize_validators(validators)
        self._clock = _resolve_clock(clock)
        self._inventory = InventoryService(store)
        self._recorder = AttemptRecorder(store, clock=clock)
        self._lock = threading.RLock()

    # ---- small validation / clock helpers ------------------------------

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

    def _require_asset(self, asset_id: str) -> AssetDefinition:
        validated = validate_asset_id(asset_id)
        return self._inventory.asset(validated)

    def _validator_enabled(
        self, name: str | None, capabilities: Mapping[str, Any]
    ) -> bool:
        if name is None or name not in capabilities:
            return True
        entry = capabilities[name]
        if isinstance(entry, Mapping):
            return bool(entry.get("enabled", True))
        return bool(entry)

    # ---- inspection -----------------------------------------------------

    def inspect_attempt(
        self, set_id: str, asset_id: str, attempt_number: int
    ) -> ApprovalCheck:
        """Read-only inspection of one attempt for approval readiness."""

        validated_set = self._require_set(set_id)
        asset = self._require_asset(asset_id)
        return self._inspect(validated_set, asset, attempt_number).check

    def _verify_attempt_snapshot(self, attempt: AttemptRecord) -> None:
        specification = attempt.specification
        if not specification:
            return
        asset_snapshot = specification.get("asset")
        if asset_snapshot is not None:
            if not isinstance(asset_snapshot, Mapping):
                raise IntegrityError(
                    "attempt specification asset snapshot must be an object"
                )
            snapshot_id = asset_snapshot.get("id")
            if snapshot_id is not None and snapshot_id != attempt.asset_id:
                raise IntegrityError(
                    f"attempt specification asset ID {snapshot_id!r} does not match "
                    f"recorded asset {attempt.asset_id!r}"
                )
        request_snapshot = specification.get("request")
        if request_snapshot is not None:
            if not isinstance(request_snapshot, Mapping):
                raise IntegrityError(
                    "attempt specification request snapshot must be an object"
                )
            snapshot_model = request_snapshot.get("model")
            if snapshot_model is not None and snapshot_model != attempt.model:
                raise IntegrityError(
                    f"attempt specification model {snapshot_model!r} does not match "
                    f"recorded model {attempt.model!r}"
                )
        snapshot_inventory = specification.get("inventory_sha256")
        if (
            isinstance(snapshot_inventory, str)
            and snapshot_inventory != ""
            and attempt.inventory_sha256 != ""
            and snapshot_inventory != attempt.inventory_sha256
        ):
            raise IntegrityError(
                "attempt specification inventory hash does not match the attempt record"
            )

    def _inspect(
        self, set_id: str, asset: AssetDefinition, attempt_number: int
    ) -> _Inspection:
        if (
            isinstance(attempt_number, bool)
            or not isinstance(attempt_number, int)
            or attempt_number <= 0
        ):
            raise ValidationFailed("attempt_number must be a positive integer")

        attempt = self._recorder.get(set_id, asset.id, attempt_number)
        self._verify_attempt_snapshot(attempt)
        attempt_dir = self._recorder.directory(set_id, asset.id, attempt_number)
        primary = attempt.primary_image
        try:
            master = safe_join(attempt_dir, primary.filename)
        except IntegrityError as exc:
            raise IntegrityError(
                f"primary master image {primary.filename!r} escapes attempt "
                f"directory {attempt_dir}"
            ) from exc
        if master.is_symlink() or not master.is_file():
            raise IntegrityError(
                f"primary master image {primary.filename!r} is missing from "
                f"attempt {attempt_number} for {asset.id!r} in set {set_id!r}"
            )
        master_digest = sha256_file(master)
        if master_digest != primary.sha256:
            raise IntegrityError(
                f"primary master image {primary.filename!r} for {asset.id!r} "
                "does not match its recorded SHA-256"
            )
        try:
            info = read_image_info(master)
        except IntegrityError:
            raise
        if (
            info.media_type != primary.media_type
            or (info.width, info.height) != (primary.width, primary.height)
        ):
            raise IntegrityError(
                f"primary master image {primary.filename!r} for {asset.id!r} "
                "does not match the attempt record's media type or dimensions"
            )

        findings: list[ValidationFinding] = []
        expected_width, expected_height = asset.output.size
        if (info.width, info.height) != (expected_width, expected_height):
            findings.append(
                ValidationFinding(
                    "dimensions_mismatch",
                    f"image is {info.width}x{info.height}; specification requires "
                    f"{expected_width}x{expected_height}",
                    "warning",
                )
            )
        if asset.output.alpha is Alpha.OPAQUE and info.has_transparency:
            findings.append(
                ValidationFinding(
                    "alpha_mismatch",
                    "specification requires an opaque image but the master "
                    "contains transparent pixels",
                    "warning",
                )
            )
        elif asset.output.alpha is Alpha.TRANSPARENT and not info.has_transparency:
            findings.append(
                ValidationFinding(
                    "alpha_mismatch",
                    "specification requires transparency but the master has no "
                    "transparent pixels",
                    "warning",
                )
            )
        if info.media_type_mismatch:
            findings.append(
                ValidationFinding(
                    "media_type_mismatch",
                    f"master filename is labelled {info.suffix_media_type} but "
                    f"the image data is {info.media_type}",
                    "warning",
                )
            )

        capabilities = self.store.load_config().validation_capabilities
        for name, validator in self._validators:
            if not self._validator_enabled(name, capabilities):
                continue
            try:
                returned = validator.validate(master, asset)
            except AssetGenError:
                raise
            except Exception as exc:  # noqa: BLE001 - validator failures block
                label = name or type(validator).__name__
                raise ApprovalError(
                    f"approval validator {label!r} failed: {exc}"
                ) from exc
            if isinstance(returned, (str, bytes)):
                raise ApprovalError(
                    "approval validator returned malformed findings"
                )
            try:
                materialized = tuple(returned)
            except TypeError as exc:
                raise ApprovalError(
                    "approval validator did not return an iterable of findings"
                ) from exc
            for finding in materialized:
                if not isinstance(finding, ValidationFinding):
                    raise ApprovalError(
                        "approval validator returned a malformed finding"
                    )
                findings.append(finding)

        suffix = f".{asset.output.format.value}"
        export_path = self.store.paths.export_file(set_id, asset.id, suffix)
        relative_export = export_path.relative_to(self.store.paths.root).as_posix()
        check = ApprovalCheck(
            set_id=set_id,
            asset_id=asset.id,
            attempt_number=attempt_number,
            primary_image_index=0,
            primary_image_filename=primary.filename,
            master_sha256=master_digest,
            export_path=relative_export,
            export_suffix=suffix,
            media_type=info.media_type,
            width=info.width,
            height=info.height,
            has_alpha=info.has_alpha,
            has_transparency=info.has_transparency,
            findings=tuple(findings),
        )
        return _Inspection(
            check=check,
            attempt=attempt,
            asset=asset,
            info=info,
            master_path=master,
            export_path=export_path,
            export_suffix=suffix,
        )

    def _check_findings(
        self, check: ApprovalCheck, acknowledged_codes: frozenset[str]
    ) -> tuple[str, ...]:
        blocking = check.blocking_findings
        if blocking:
            detail = "; ".join(
                f"{finding.code}: {finding.message}" for finding in blocking
            )
            raise ApprovalError(
                f"approval blocked by validator errors: {detail}"
            )
        unacknowledged = [
            finding
            for finding in check.warnings
            if finding.code not in acknowledged_codes
        ]
        if unacknowledged:
            detail = ", ".join(
                dict.fromkeys(finding.code for finding in unacknowledged)
            )
            raise ApprovalError(
                f"approval requires acknowledgement of warnings: {detail}"
            )
        return tuple(
            dict.fromkeys(
                finding.code
                for finding in check.warnings
                if finding.code in acknowledged_codes
            )
        )

    # ---- transactional state/event helpers ------------------------------

    def _read_snapshot(self, path: Path, description: str) -> bytes:
        try:
            return path.read_bytes()
        except OSError as exc:
            raise IntegrityError(f"cannot read {description} {path}: {exc}") from exc

    def _commit_state_and_event(
        self, set_id: str, new_state: SetState, event: Event
    ) -> None:
        state_path = self.store.paths.state_file(set_id)
        events_path = self.store.paths.events
        old_state_bytes = self._read_snapshot(state_path, "set state")
        old_events_bytes = self._read_snapshot(events_path, "event log")
        state_attempted = False
        event_attempted = False
        try:
            state_attempted = True
            self.store.save_state(set_id, new_state)
            event_attempted = True
            self.store.append_event(event)
        except BaseException:
            if state_attempted:
                try:
                    if state_path.read_bytes() != old_state_bytes:
                        atomic_write_bytes(state_path, old_state_bytes)
                except Exception:  # pragma: no cover - best-effort rollback
                    pass
            if event_attempted:
                try:
                    if events_path.read_bytes() != old_events_bytes:
                        atomic_write_bytes(events_path, old_events_bytes)
                except Exception:  # pragma: no cover - best-effort rollback
                    pass
            raise

    def _commit_approval(
        self,
        set_id: str,
        new_state: SetState,
        event: Event,
        staged: Path,
        final: Path,
    ) -> None:
        state_path = self.store.paths.state_file(set_id)
        events_path = self.store.paths.events
        old_state_bytes = self._read_snapshot(state_path, "set state")
        old_events_bytes = self._read_snapshot(events_path, "event log")
        export_existed = final.exists() or final.is_symlink()
        old_export_bytes: bytes | None = None
        if export_existed:
            if final.is_symlink() or not final.is_file():
                raise IntegrityError(
                    f"existing export path {final} is not a regular file"
                )
            old_export_bytes = self._read_snapshot(final, "current export")

        export_replaced = False
        state_attempted = False
        event_attempted = False
        try:
            try:
                os.replace(staged, final)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot install staged export {final}: {exc}"
                ) from exc
            export_replaced = True
            _fsync_directory(final.parent)
            state_attempted = True
            self.store.save_state(set_id, new_state)
            event_attempted = True
            self.store.append_event(event)
        except BaseException:
            if state_attempted:
                try:
                    if state_path.read_bytes() != old_state_bytes:
                        atomic_write_bytes(state_path, old_state_bytes)
                except Exception:  # pragma: no cover - best-effort rollback
                    pass
            if event_attempted:
                try:
                    if events_path.read_bytes() != old_events_bytes:
                        atomic_write_bytes(events_path, old_events_bytes)
                except Exception:  # pragma: no cover - best-effort rollback
                    pass
            if export_replaced:
                try:
                    if old_export_bytes is not None:
                        atomic_write_bytes(final, old_export_bytes)
                    else:
                        final.unlink(missing_ok=True)
                except Exception:  # pragma: no cover - best-effort rollback
                    pass
            raise

    # ---- approval -------------------------------------------------------

    def approve(
        self,
        set_id: str,
        asset_id: str,
        attempt_number: int,
        actor: str,
        reviewer: str | None = None,
        review_note: str | None = None,
        acknowledged_warnings=frozenset(),
    ) -> Approval:
        """Approve the selected attempt's primary image as a lossless export."""

        with self._lock:
            self._require_writable()
            validated_set = self._require_set(set_id)
            asset = self._require_asset(asset_id)
            actor_text = _require_text("actor", actor)
            acknowledged_codes = _normalize_acknowledged_warnings(
                acknowledged_warnings
            )
            if review_note is not None and not isinstance(review_note, str):
                raise ValidationFailed("review_note must be a string or None")

            state = self.store.load_state(validated_set)
            asset_state = state.asset_state(asset.id)
            assignment: SecondReviewAssignment | None = None
            canonical_reviewer: str | None = None
            if asset_state.review_assignment is not None:
                if reviewer is None:
                    raise ApprovalError(
                        f"second review for {asset.id!r} is assigned to "
                        f"{asset_state.review_assignment.reviewer!r}; a reviewer "
                        "name is required"
                    )
                normalized_reviewer = normalize_reviewer_name(reviewer)
                assignment = SecondReviewAssignment.from_review_assignment(
                    validated_set, asset.id, asset_state.review_assignment
                )
                if not assignment.matches(normalized_reviewer):
                    raise ApprovalError(
                        f"reviewer {normalized_reviewer!r} does not match the "
                        f"pending second review assigned to {assignment.reviewer!r}; "
                        "second review is still pending"
                    )
                canonical_reviewer = assignment.canonical_reviewer
            elif reviewer is not None:
                raise ApprovalError(
                    f"no second review is assigned for {asset.id!r}"
                )

            inspection = self._inspect(validated_set, asset, attempt_number)
            check = inspection.check
            acknowledged = self._check_findings(check, acknowledged_codes)

            staged = (
                inspection.export_path.parent
                / f".{asset.id}.{uuid4().hex}.approval{inspection.export_suffix}"
            )
            try:
                try:
                    inspection.export_path.parent.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot create export directory "
                        f"{inspection.export_path.parent}: {exc}"
                    ) from exc
                try:
                    result = self.exporter.export(
                        inspection.master_path, staged
                    )
                except IntegrityError:
                    raise
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot write staged export for {asset.id!r}: {exc}"
                    ) from exc
                if not staged.is_file():
                    raise IntegrityError(
                        "the exporter did not produce a staged export"
                    )
                try:
                    staged_bytes = staged.read_bytes()
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot read staged export {staged}: {exc}"
                    ) from exc
                staged_sha256 = hashlib.sha256(staged_bytes).hexdigest()
                if staged_sha256 != result.export_sha256:
                    raise IntegrityError(
                        "staged export bytes do not match the exporter's recorded hash"
                    )
                if result.master_sha256 != check.master_sha256:
                    raise IntegrityError(
                        "the exporter reported a different master hash than the "
                        "selected attempt's primary image"
                    )
                if sha256_file(inspection.master_path) != check.master_sha256:
                    raise IntegrityError(
                        "the master image changed during export"
                    )

                now = self._now_iso()
                approval = Approval(
                    set_id=validated_set,
                    asset_id=asset.id,
                    attempt_number=attempt_number,
                    master_sha256=check.master_sha256,
                    export_path=check.export_path,
                    export_sha256=result.export_sha256,
                    model=inspection.attempt.model,
                    specification_revision=self.store.inventory_hash(),
                    actor=actor_text,
                    timestamp=now,
                    reviewer=canonical_reviewer,
                )
                previous = (
                    Approval.from_asset_approval(
                        validated_set, asset.id, asset_state.approval
                    )
                    if asset_state.approval is not None
                    else None
                )
                payload: dict[str, Any] = {
                    "set_id": validated_set,
                    "asset_id": asset.id,
                    "attempt_number": attempt_number,
                    "primary_image_index": 0,
                    "primary_image_filename": check.primary_image_filename,
                    "master_sha256": approval.master_sha256,
                    "export_path": approval.export_path,
                    "export_sha256": approval.export_sha256,
                    "export_format": inspection.asset.output.format.value,
                    "export_width": result.width,
                    "export_height": result.height,
                    "export_mode": result.mode,
                    "model": approval.model,
                    "specification_revision": approval.specification_revision,
                    "configuration_sha256": self.store.config_hash(),
                    "attempt_inventory_sha256": inspection.attempt.inventory_sha256,
                    "actor": actor_text,
                    "reviewer": canonical_reviewer,
                    "timestamp": now,
                    "previous_approval": (
                        previous.to_dict() if previous is not None else None
                    ),
                    "assignment": (
                        assignment.to_dict() if assignment is not None else None
                    ),
                    "review_note": review_note,
                    "specification_changed_before": bool(
                        asset_state.specification_changed
                    ),
                    "warnings_acknowledged": list(acknowledged),
                }
                event = Event(
                    id=f"evt-{uuid4().hex}",
                    type="approval.granted",
                    timestamp=now,
                    actor=actor_text,
                    reviewer=canonical_reviewer,
                    payload=payload,
                )
                assets = dict(state.assets)
                assets[asset.id] = AssetState(
                    status=AssetStatus.APPROVED,
                    approval=approval.to_asset_approval(),
                    review_assignment=None,
                    specification_changed=False,
                )
                new_state = SetState(
                    set_id=validated_set,
                    assets=assets,
                    format_version=state.format_version,
                )
                self._commit_approval(
                    validated_set,
                    new_state,
                    event,
                    staged,
                    inspection.export_path,
                )
                return approval
            finally:
                try:
                    if staged.exists() or staged.is_symlink():
                        staged.unlink()
                except OSError:
                    pass

    # ---- approval lookup / revocation -----------------------------------

    def current_approval(self, set_id: str, asset_id: str) -> Approval | None:
        validated_set = self._require_set(set_id)
        validated_asset = validate_asset_id(asset_id)
        state = self.store.load_state(validated_set)
        asset_state = state.asset_state(validated_asset)
        if asset_state.approval is None:
            return None
        return Approval.from_asset_approval(
            validated_set, validated_asset, asset_state.approval
        )

    def revoke(self, set_id: str, asset_id: str, actor: str) -> Approval:
        """Clear the active approval while retaining master and export files."""

        with self._lock:
            self._require_writable()
            validated_set = self._require_set(set_id)
            asset = self._require_asset(asset_id)
            actor_text = _require_text("actor", actor)
            state = self.store.load_state(validated_set)
            asset_state = state.asset_state(asset.id)
            if asset_state.approval is None:
                raise ApprovalError(
                    f"asset {asset.id!r} has no active approval to revoke"
                )
            previous = Approval.from_asset_approval(
                validated_set, asset.id, asset_state.approval
            )
            now = self._now_iso()
            assets = dict(state.assets)
            assets[asset.id] = AssetState(
                status=AssetStatus.PENDING,
                approval=None,
                review_assignment=asset_state.review_assignment,
                specification_changed=False,
            )
            new_state = SetState(
                set_id=validated_set,
                assets=assets,
                format_version=state.format_version,
            )
            event = Event(
                id=f"evt-{uuid4().hex}",
                type="approval.revoked",
                timestamp=now,
                actor=actor_text,
                payload={
                    "set_id": validated_set,
                    "asset_id": asset.id,
                    "actor": actor_text,
                    "timestamp": now,
                    "previous_approval": previous.to_dict(),
                    "review_assignment": (
                        asset_state.review_assignment.to_dict()
                        if asset_state.review_assignment is not None
                        else None
                    ),
                    "specification_changed_before": bool(
                        asset_state.specification_changed
                    ),
                },
            )
            self._commit_state_and_event(validated_set, new_state, event)
            return previous

    # ---- second review --------------------------------------------------

    def request_review(
        self,
        set_id: str,
        asset_id: str,
        reviewer_name: str,
        actor: str,
    ) -> SecondReviewAssignment:
        """Assign a self-reported reviewer without revoking an approval."""

        with self._lock:
            self._require_writable()
            validated_set = self._require_set(set_id)
            asset = self._require_asset(asset_id)
            canonical = normalize_reviewer_name(
                reviewer_name, name="reviewer_name"
            )
            actor_text = _require_text("actor", actor)
            state = self.store.load_state(validated_set)
            asset_state = state.asset_state(asset.id)
            now = self._now_iso()
            assignment = SecondReviewAssignment(
                set_id=validated_set,
                asset_id=asset.id,
                reviewer=canonical,
                assigned_by=actor_text,
                assigned_at=now,
            )
            previous_approval = (
                Approval.from_asset_approval(
                    validated_set, asset.id, asset_state.approval
                )
                if asset_state.approval is not None
                else None
            )
            previous_assignment = asset_state.review_assignment
            assets = dict(state.assets)
            assets[asset.id] = AssetState(
                status=asset_state.status,
                approval=asset_state.approval,
                review_assignment=assignment.to_review_assignment(),
                specification_changed=asset_state.specification_changed,
            )
            new_state = SetState(
                set_id=validated_set,
                assets=assets,
                format_version=state.format_version,
            )
            event = Event(
                id=f"evt-{uuid4().hex}",
                type="review.requested",
                timestamp=now,
                actor=actor_text,
                reviewer=assignment.reviewer,
                payload={
                    "set_id": validated_set,
                    "asset_id": asset.id,
                    "reviewer": assignment.reviewer,
                    "assigned_by": actor_text,
                    "assigned_at": now,
                    "timestamp": now,
                    "previous_approval": (
                        previous_approval.to_dict()
                        if previous_approval is not None
                        else None
                    ),
                    "previous_assignment": (
                        previous_assignment.to_dict()
                        if previous_assignment is not None
                        else None
                    ),
                    "status": asset_state.status.value,
                    "specification_changed": bool(
                        asset_state.specification_changed
                    ),
                },
            )
            self._commit_state_and_event(validated_set, new_state, event)
            return assignment

    def review_queue(
        self, set_id: str, reviewer: str | None = None
    ) -> tuple[ApprovalReport, ...]:
        """Return assets awaiting review or carrying specification drift."""

        validated_set = self._require_set(set_id)
        reviewer_filter: str | None = None
        if reviewer is not None:
            reviewer_filter = normalize_reviewer_name(
                reviewer, name="reviewer"
            )
        state = self.store.load_state(validated_set)
        reports: list[ApprovalReport] = []
        for asset_id in sorted(state.assets):
            asset_state = state.assets[asset_id]
            approval = (
                Approval.from_asset_approval(
                    validated_set, asset_id, asset_state.approval
                )
                if asset_state.approval is not None
                else None
            )
            assignment = (
                SecondReviewAssignment.from_review_assignment(
                    validated_set, asset_id, asset_state.review_assignment
                )
                if asset_state.review_assignment is not None
                else None
            )
            if reviewer_filter is not None:
                if assignment is None or not assignment.matches(reviewer_filter):
                    continue
            elif assignment is None and not asset_state.specification_changed:
                continue
            reports.append(
                ApprovalReport(
                    set_id=validated_set,
                    asset_id=asset_id,
                    status=asset_state.status,
                    approval=approval,
                    review_assignment=assignment,
                    specification_changed=asset_state.specification_changed,
                )
            )
        return tuple(reports)
