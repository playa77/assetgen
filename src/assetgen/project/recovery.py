"""Startup recovery for incomplete attempt directories.

Recovery never deletes recovered images or partial metadata: every incomplete or
invalid attempt directory is moved intact into project-owned quarantine and
reported to the caller.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from assetgen.domain.attempts import AttemptRecord
from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.domain.models import validate_asset_id
from assetgen.domain.project import validate_set_id
from assetgen.formats.jsonio import read_json
from assetgen.project.atomic import safe_join, sha256_file

_NUMERIC_ATTEMPT_RE = re.compile(r"[0-9]+")


@dataclass(frozen=True, slots=True)
class QuarantinedAttempt:
    """One incomplete or invalid attempt moved intact into quarantine."""

    original_path: Path
    quarantine_path: Path
    reason: str
    set_id: str | None = None
    asset_id: str | None = None


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """Startup recovery findings for incomplete attempt directories."""

    quarantined: tuple[QuarantinedAttempt, ...] = ()

    @property
    def has_findings(self) -> bool:
        return bool(self.quarantined)

    @property
    def messages(self) -> tuple[str, ...]:
        return tuple(
            f"Quarantined incomplete attempt {entry.original_path} to "
            f"{entry.quarantine_path}: {entry.reason}"
            for entry in self.quarantined
        )


def validate_completed_attempt_directory(
    directory: Path,
    *,
    expected_set_id: str,
    expected_asset_id: str,
    expected_attempt_number: int,
) -> AttemptRecord:
    """Load and verify one completed attempt directory and its files.

    Raises ``IntegrityError`` when metadata is missing, malformed, lacks the
    completion marker, identifies a different set/asset/attempt, or when any
    referenced image or prompt file is missing or no longer matches its
    recorded SHA-256.
    """

    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise IntegrityError(f"attempt path {directory} is not a directory")

    metadata_path = directory / "attempt.json"
    if metadata_path.is_symlink() or not metadata_path.is_file():
        raise IntegrityError(f"attempt directory {directory} has no attempt.json")
    try:
        raw = read_json(metadata_path)
    except IntegrityError as exc:
        raise IntegrityError(f"cannot read attempt.json in {directory}: {exc}") from exc
    if not isinstance(raw, dict):
        raise IntegrityError(f"attempt.json in {directory} must contain a JSON object")
    try:
        record = AttemptRecord.from_dict(raw)
    except (ValidationFailed, TypeError, ValueError, KeyError) as exc:
        raise IntegrityError(f"invalid attempt.json in {directory}: {exc}") from exc

    if record.set_id != expected_set_id:
        raise IntegrityError(
            f"attempt.json set_id {record.set_id!r} does not match {expected_set_id!r}"
        )
    if record.asset_id != expected_asset_id:
        raise IntegrityError(
            f"attempt.json asset_id {record.asset_id!r} does not match "
            f"{expected_asset_id!r}"
        )
    if record.attempt_number != expected_attempt_number:
        raise IntegrityError(
            f"attempt.json attempt_number {record.attempt_number!r} does not match "
            f"directory {expected_attempt_number!r}"
        )

    for image in record.images:
        try:
            image_path = safe_join(directory, image.filename)
        except IntegrityError as exc:
            raise IntegrityError(
                f"attempt image {image.filename!r} escapes {directory}: {exc}"
            ) from exc
        if image_path.is_symlink() or not image_path.is_file():
            raise IntegrityError(
                f"attempt image {image.filename!r} is missing in {directory}"
            )
        try:
            digest = sha256_file(image_path)
        except IntegrityError as exc:
            raise IntegrityError(
                f"cannot verify attempt image {image.filename!r} in {directory}: {exc}"
            ) from exc
        if digest != image.sha256:
            raise IntegrityError(
                f"attempt image {image.filename!r} in {directory} does not match "
                "its recorded SHA-256"
            )

    if record.prompt_path is not None:
        try:
            prompt_file = safe_join(directory, record.prompt_path)
        except IntegrityError as exc:
            raise IntegrityError(
                f"attempt prompt path {record.prompt_path!r} escapes {directory}: {exc}"
            ) from exc
        if prompt_file.is_symlink() or not prompt_file.is_file():
            raise IntegrityError(
                f"attempt prompt {record.prompt_path!r} is missing in {directory}"
            )
        if record.prompt_sha256 is not None:
            try:
                prompt_digest = sha256_file(prompt_file)
            except IntegrityError as exc:
                raise IntegrityError(
                    f"cannot verify attempt prompt in {directory}: {exc}"
                ) from exc
            if prompt_digest != record.prompt_sha256:
                raise IntegrityError(
                    f"attempt prompt in {directory} does not match its recorded SHA-256"
                )

    return record


def _quarantine_entry(
    root: Path,
    entry: Path,
    *,
    set_id: str,
    asset_id: str,
    reason: str,
) -> QuarantinedAttempt:
    try:
        quarantine_dir = safe_join(
            root, f"quarantine/attempts/{set_id}/{asset_id}"
        )
        quarantine_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise IntegrityError(
            f"cannot create attempt quarantine directory for {entry}: {exc}"
        ) from exc
    except IntegrityError:
        raise

    base_name = entry.name
    candidate = quarantine_dir / base_name
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = quarantine_dir / f"{base_name}-{counter}"
        counter += 1
    try:
        os.rename(entry, candidate)
    except OSError as exc:
        raise IntegrityError(
            f"cannot quarantine incomplete attempt {entry} to {candidate}: {exc}"
        ) from exc
    return QuarantinedAttempt(
        original_path=entry,
        quarantine_path=candidate,
        reason=reason,
        set_id=set_id,
        asset_id=asset_id,
    )


def recover_incomplete_attempts(project_root: Path | str) -> RecoveryReport:
    """Quarantine incomplete attempt writes without discarding recovered data."""

    root = Path(project_root).expanduser()
    try:
        resolved_root = root.resolve(strict=False)
    except OSError as exc:
        raise IntegrityError(f"cannot resolve project root {root}: {exc}") from exc
    sets_dir = resolved_root / "sets"
    if not sets_dir.is_dir() or sets_dir.is_symlink():
        return RecoveryReport()

    try:
        set_entries = sorted(sets_dir.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise IntegrityError(f"cannot inspect sets directory {sets_dir}: {exc}") from exc

    quarantined: list[QuarantinedAttempt] = []
    for set_dir in set_entries:
        if set_dir.is_symlink() or not set_dir.is_dir():
            continue
        try:
            set_id = validate_set_id(set_dir.name)
        except ValidationFailed:
            continue
        attempts_root = set_dir / "attempts"
        if attempts_root.is_symlink() or not attempts_root.is_dir():
            continue
        try:
            asset_dirs = sorted(attempts_root.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            raise IntegrityError(
                f"cannot inspect attempts directory {attempts_root}: {exc}"
            ) from exc
        for asset_dir in asset_dirs:
            if asset_dir.is_symlink() or not asset_dir.is_dir():
                continue
            try:
                asset_id = validate_asset_id(asset_dir.name)
            except ValidationFailed:
                continue
            try:
                entries = sorted(asset_dir.iterdir(), key=lambda item: item.name)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot inspect asset attempts directory {asset_dir}: {exc}"
                ) from exc
            for entry in entries:
                reason: str | None = None
                if entry.is_symlink():
                    reason = "unexpected symlink in attempts directory"
                elif entry.is_dir():
                    if _NUMERIC_ATTEMPT_RE.fullmatch(entry.name):
                        try:
                            validate_completed_attempt_directory(
                                entry,
                                expected_set_id=set_id,
                                expected_asset_id=asset_id,
                                expected_attempt_number=int(entry.name),
                            )
                        except (IntegrityError, ValidationFailed, OSError) as exc:
                            reason = f"invalid or incomplete attempt: {exc}"
                        else:
                            continue
                    else:
                        reason = "incomplete attempt directory"
                else:
                    reason = "unexpected entry in attempts directory"
                quarantined.append(
                    _quarantine_entry(
                        resolved_root,
                        entry,
                        set_id=set_id,
                        asset_id=asset_id,
                        reason=reason,
                    )
                )
    return RecoveryReport(quarantined=tuple(quarantined))
