"""Shared synchronization plans, reports, and rollback-safe target writes."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from assetgen.domain.attempts import canonical_hash
from assetgen.domain.errors import (
    ConflictError,
    IntegrityError,
    SyncConflict,
    ValidationFailed,
)
from assetgen.domain.models import validate_asset_id, validate_destination
from assetgen.domain.project import utc_now, validate_set_id
from assetgen.project.atomic import atomic_write_bytes

_SHA256_RE = re.compile(r"[0-9a-f]{64}")

__all__ = [
    "SyncAction",
    "SyncActionKind",
    "SyncConflict",
    "SyncConflictDetail",
    "SyncConfirmation",
    "SyncPlan",
    "SyncReport",
    "TargetLink",
    "TargetTransaction",
    "resolve_target_path",
    "restore_file_bytes",
]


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


def _optional_sha256(name: str, value: Any) -> str | None:
    if value is None:
        return None
    return _require_sha256(name, value)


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


@dataclass(frozen=True, slots=True)
class TargetLink:
    """A machine-local link between a project, an adapter, and an external root.

    ``root`` is an absolute runtime directory path sourced from application
    settings.  ``to_dict`` deliberately omits it so project metadata only ever
    retains the portable identity (project UUID, adapter ID, fingerprint).
    """

    project_uuid: str
    adapter_id: str
    root: Path
    fingerprint: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "project_uuid", _require_text("project_uuid", self.project_uuid)
        )
        object.__setattr__(
            self, "adapter_id", _require_text("adapter_id", self.adapter_id)
        )
        object.__setattr__(
            self, "fingerprint", _require_text("fingerprint", self.fingerprint)
        )
        try:
            root_path = Path(self.root).expanduser()
        except TypeError as exc:
            raise ValidationFailed("target root must be an absolute path") from exc
        if not root_path.is_absolute():
            raise ValidationFailed("target root must be an absolute path")
        object.__setattr__(self, "root", root_path)

    def to_dict(self) -> dict[str, str]:
        return {
            "project_uuid": self.project_uuid,
            "adapter_id": self.adapter_id,
            "fingerprint": self.fingerprint,
        }


class SyncActionKind(StrEnum):
    """Kind of file-level change in a synchronization plan."""

    CREATE = "create"
    UPDATE = "update"
    RETAIN = "retain"
    DELETE = "delete"
    REMOVE = "delete"


@dataclass(frozen=True, slots=True)
class SyncAction:
    """One readable planned action against a target-relative destination."""

    kind: SyncActionKind
    destination: str
    asset_id: str | None = None
    source_path: str | None = None
    source_sha256: str | None = None
    expected_target_sha256: str | None = None
    target_sha256: str | None = None

    def __post_init__(self) -> None:
        try:
            kind = SyncActionKind(self.kind)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(
                f"invalid sync action kind {self.kind!r}"
            ) from exc
        object.__setattr__(self, "kind", kind)
        destination = validate_destination(self.destination)
        object.__setattr__(self, "destination", str(destination))
        if self.asset_id is not None:
            object.__setattr__(
                self, "asset_id", validate_asset_id(self.asset_id)
            )
        if self.source_path is not None:
            source = validate_destination(self.source_path)
            object.__setattr__(self, "source_path", str(source))
        object.__setattr__(
            self,
            "source_sha256",
            _optional_sha256("source_sha256", self.source_sha256),
        )
        object.__setattr__(
            self,
            "expected_target_sha256",
            _optional_sha256(
                "expected_target_sha256", self.expected_target_sha256
            ),
        )
        object.__setattr__(
            self, "target_sha256", _optional_sha256("target_sha256", self.target_sha256)
        )
        if kind is SyncActionKind.CREATE:
            if self.expected_target_sha256 is not None:
                raise ValidationFailed(
                    "create actions cannot have an expected target hash"
                )
            if self.target_sha256 is None:
                raise ValidationFailed("create actions require a target hash")
        elif kind is SyncActionKind.DELETE:
            if self.expected_target_sha256 is None:
                raise ValidationFailed(
                    "delete actions require an expected target hash"
                )
            if self.target_sha256 is not None:
                raise ValidationFailed("delete actions cannot have a target hash")
        else:
            if self.expected_target_sha256 is None:
                raise ValidationFailed(
                    f"{kind.value} actions require an expected target hash"
                )
            if self.target_sha256 is None:
                raise ValidationFailed(
                    f"{kind.value} actions require a target hash"
                )

    @property
    def is_create(self) -> bool:
        return self.kind is SyncActionKind.CREATE

    @property
    def is_update(self) -> bool:
        return self.kind is SyncActionKind.UPDATE

    @property
    def is_retain(self) -> bool:
        return self.kind is SyncActionKind.RETAIN

    @property
    def is_delete(self) -> bool:
        return self.kind is SyncActionKind.DELETE

    @property
    def is_write(self) -> bool:
        return self.kind in (SyncActionKind.CREATE, SyncActionKind.UPDATE)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "destination": self.destination,
            "asset_id": self.asset_id,
            "source_path": self.source_path,
            "source_sha256": self.source_sha256,
            "expected_target_sha256": self.expected_target_sha256,
            "target_sha256": self.target_sha256,
        }


@dataclass(frozen=True, slots=True)
class SyncConflictDetail:
    """A readable external conflict that stops synchronization."""

    destination: str
    reason: str
    expected_sha256: str | None = None
    actual_sha256: str | None = None
    asset_id: str | None = None

    def __post_init__(self) -> None:
        destination = validate_destination(self.destination)
        object.__setattr__(self, "destination", str(destination))
        object.__setattr__(self, "reason", _require_text("reason", self.reason))
        object.__setattr__(
            self,
            "expected_sha256",
            _optional_sha256("expected_sha256", self.expected_sha256),
        )
        object.__setattr__(
            self,
            "actual_sha256",
            _optional_sha256("actual_sha256", self.actual_sha256),
        )
        if self.asset_id is not None:
            object.__setattr__(
                self, "asset_id", validate_asset_id(self.asset_id)
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "destination": self.destination,
            "reason": self.reason,
            "expected_sha256": self.expected_sha256,
            "actual_sha256": self.actual_sha256,
            "asset_id": self.asset_id,
        }

    def __str__(self) -> str:
        return f"{self.destination}: {self.reason}"


@dataclass(frozen=True, slots=True)
class SyncConfirmation:
    """Explicit confirmation bound to one plan hash and deletion scope."""

    plan_hash: str
    allow_deletions: bool

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "plan_hash", _require_sha256("plan_hash", self.plan_hash)
        )
        if not isinstance(self.allow_deletions, bool):
            raise ValidationFailed("allow_deletions must be a boolean")


@dataclass(frozen=True, slots=True)
class SyncPlan:
    """Immutable pre-write preview of a synchronization operation."""

    set_id: str
    target: TargetLink
    mirror: bool
    actions: tuple[SyncAction, ...]
    conflicts: tuple[SyncConflictDetail, ...] = ()
    missing_approvals: tuple[str, ...] = ()
    target_validated: bool = False
    plan_hash: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        if not isinstance(self.target, TargetLink):
            raise ValidationFailed("plan target must be a TargetLink")
        if not isinstance(self.mirror, bool):
            raise ValidationFailed("mirror must be a boolean")
        if not isinstance(self.target_validated, bool):
            raise ValidationFailed("target_validated must be a boolean")
        if isinstance(self.actions, (str, bytes)) or not isinstance(
            self.actions, Sequence
        ):
            raise ValidationFailed("plan actions must be a sequence of SyncAction")
        actions = tuple(self.actions)
        destinations: set[str] = set()
        for action in actions:
            if not isinstance(action, SyncAction):
                raise ValidationFailed(
                    "plan actions must contain SyncAction values"
                )
            if action.destination in destinations:
                raise ValidationFailed(
                    f"duplicate planned destination {action.destination!r}"
                )
            destinations.add(action.destination)
        object.__setattr__(self, "actions", actions)

        if isinstance(self.conflicts, (str, bytes)) or not isinstance(
            self.conflicts, Sequence
        ):
            raise ValidationFailed(
                "plan conflicts must be a sequence of SyncConflictDetail"
            )
        conflicts = tuple(self.conflicts)
        for conflict in conflicts:
            if not isinstance(conflict, SyncConflictDetail):
                raise ValidationFailed(
                    "plan conflicts must contain SyncConflictDetail values"
                )
            if conflict.destination in destinations:
                raise ValidationFailed(
                    f"conflict destination {conflict.destination!r} also has an action"
                )
        object.__setattr__(self, "conflicts", conflicts)

        if isinstance(self.missing_approvals, (str, bytes)) or not isinstance(
            self.missing_approvals, Sequence
        ):
            raise ValidationFailed(
                "missing_approvals must be a sequence of asset IDs"
            )
        missing: list[str] = []
        for asset_id in self.missing_approvals:
            validated = validate_asset_id(asset_id)
            if validated in missing:
                raise ValidationFailed(
                    f"duplicate missing approval {validated!r}"
                )
            missing.append(validated)
        object.__setattr__(self, "missing_approvals", tuple(missing))

        computed = canonical_hash(self._hash_payload())
        if self.plan_hash:
            object.__setattr__(
                self, "plan_hash", _require_sha256("plan_hash", self.plan_hash)
            )
            if self.plan_hash != computed:
                raise ValidationFailed(
                    "plan_hash does not match the synchronization plan contents"
                )
        else:
            object.__setattr__(self, "plan_hash", computed)

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "kind": "sync-plan",
            "project_uuid": self.target.project_uuid,
            "set_id": self.set_id,
            "adapter_id": self.target.adapter_id,
            "target_fingerprint": self.target.fingerprint,
            "mirror": self.mirror,
            "target_validated": self.target_validated,
            "actions": [action.to_dict() for action in self.actions],
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "missing_approvals": list(self.missing_approvals),
        }

    @property
    def creates(self) -> tuple[SyncAction, ...]:
        return tuple(a for a in self.actions if a.kind is SyncActionKind.CREATE)

    @property
    def updates(self) -> tuple[SyncAction, ...]:
        return tuple(a for a in self.actions if a.kind is SyncActionKind.UPDATE)

    @property
    def retains(self) -> tuple[SyncAction, ...]:
        return tuple(a for a in self.actions if a.kind is SyncActionKind.RETAIN)

    @property
    def deletions(self) -> tuple[SyncAction, ...]:
        return tuple(a for a in self.actions if a.kind is SyncActionKind.DELETE)

    @property
    def deletions_enabled(self) -> bool:
        return self.mirror

    @property
    def has_deletions(self) -> bool:
        return bool(self.deletions)

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)

    @property
    def preconditions(self) -> dict[str, str | None]:
        return {
            action.destination: action.expected_target_sha256
            for action in self.actions
        }

    def confirm(self, allow_deletions: bool = False) -> SyncConfirmation:
        """Return a confirmation bound to this exact plan."""

        if not isinstance(allow_deletions, bool):
            raise ValidationFailed("allow_deletions must be a boolean")
        if self.conflicts:
            detail = "; ".join(str(conflict) for conflict in self.conflicts)
            raise SyncConflict(
                "cannot confirm a synchronization plan with external conflicts: "
                + detail
            )
        if allow_deletions and not self.mirror:
            raise ValidationFailed(
                "deletions were not enabled in this synchronization plan"
            )
        if self.deletions and not allow_deletions:
            raise ValidationFailed(
                f"synchronization plan includes {len(self.deletions)} deletion(s); "
                "confirm with allow_deletions=True"
            )
        return SyncConfirmation(
            plan_hash=self.plan_hash, allow_deletions=allow_deletions
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "sync-plan",
            "set_id": self.set_id,
            "adapter_id": self.target.adapter_id,
            "target_fingerprint": self.target.fingerprint,
            "mirror": self.mirror,
            "target_validated": self.target_validated,
            "plan_hash": self.plan_hash,
            "actions": [action.to_dict() for action in self.actions],
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "missing_approvals": list(self.missing_approvals),
        }


@dataclass(frozen=True, slots=True)
class SyncReport:
    """Readable result of an applied synchronization plan."""

    set_id: str
    adapter_id: str
    target_fingerprint: str
    plan_hash: str
    actions: tuple[SyncAction, ...]
    mirror: bool = False
    missing_approvals: tuple[str, ...] = ()
    conflicts: tuple[SyncConflictDetail, ...] = ()
    target_validated: bool = True
    timestamp: str = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "set_id", validate_set_id(self.set_id))
        object.__setattr__(
            self, "adapter_id", _require_text("adapter_id", self.adapter_id)
        )
        object.__setattr__(
            self,
            "target_fingerprint",
            _require_text("target_fingerprint", self.target_fingerprint),
        )
        object.__setattr__(
            self, "plan_hash", _require_sha256("plan_hash", self.plan_hash)
        )
        actions = tuple(self.actions)
        for action in actions:
            if not isinstance(action, SyncAction):
                raise ValidationFailed(
                    "report actions must contain SyncAction values"
                )
        object.__setattr__(self, "actions", actions)
        if not isinstance(self.mirror, bool):
            raise ValidationFailed("mirror must be a boolean")
        if not isinstance(self.target_validated, bool):
            raise ValidationFailed("target_validated must be a boolean")
        missing = tuple(
            validate_asset_id(asset_id) for asset_id in self.missing_approvals
        )
        object.__setattr__(self, "missing_approvals", missing)
        conflicts = tuple(self.conflicts)
        for conflict in conflicts:
            if not isinstance(conflict, SyncConflictDetail):
                raise ValidationFailed(
                    "report conflicts must contain SyncConflictDetail values"
                )
        object.__setattr__(self, "conflicts", conflicts)
        object.__setattr__(
            self, "timestamp", _validate_timestamp("timestamp", self.timestamp)
        )

    @property
    def creates(self) -> tuple[SyncAction, ...]:
        return tuple(a for a in self.actions if a.kind is SyncActionKind.CREATE)

    @property
    def updates(self) -> tuple[SyncAction, ...]:
        return tuple(a for a in self.actions if a.kind is SyncActionKind.UPDATE)

    @property
    def retains(self) -> tuple[SyncAction, ...]:
        return tuple(a for a in self.actions if a.kind is SyncActionKind.RETAIN)

    @property
    def deletions(self) -> tuple[SyncAction, ...]:
        return tuple(a for a in self.actions if a.kind is SyncActionKind.DELETE)

    @property
    def deletions_enabled(self) -> bool:
        return self.mirror

    @property
    def preconditions(self) -> dict[str, str | None]:
        return {
            action.destination: action.expected_target_sha256
            for action in self.actions
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "sync-report",
            "set_id": self.set_id,
            "adapter_id": self.adapter_id,
            "target_fingerprint": self.target_fingerprint,
            "plan_hash": self.plan_hash,
            "mirror": self.mirror,
            "target_validated": self.target_validated,
            "actions": [action.to_dict() for action in self.actions],
            "missing_approvals": list(self.missing_approvals),
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "timestamp": self.timestamp,
        }


def resolve_target_path(root: Path | str, relative: str) -> Path:
    """Resolve ``relative`` inside ``root`` while refusing symlink escapes.

    Every existing ancestor component is inspected with ``lstat`` so a
    lexically safe relative destination can never read or write through a
    symlink that leaves the allowed target root.
    """

    root_path = Path(root).expanduser()
    if not root_path.is_absolute():
        raise ValidationFailed("target root must be an absolute path")
    relative_path = validate_destination(relative)
    try:
        root_resolved = root_path.resolve(strict=False)
    except OSError as exc:
        raise SyncConflict(f"cannot resolve target root {root_path}: {exc}") from exc
    parts = relative_path.parts
    current = root_resolved
    for index, part in enumerate(parts):
        current = current / part
        is_last = index == len(parts) - 1
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        except OSError as exc:
            raise SyncConflict(
                f"cannot inspect target path {str(relative_path)!r}: {exc}"
            ) from exc
        if stat.S_ISLNK(info.st_mode):
            raise SyncConflict(
                f"target path {str(relative_path)!r} traverses symlink "
                f"{part!r}; refusing to leave the allowed target root"
            )
        if not is_last and not stat.S_ISDIR(info.st_mode):
            raise SyncConflict(
                f"target path {str(relative_path)!r} has a non-directory "
                f"ancestor {part!r}"
            )
    try:
        resolved = root_resolved.joinpath(*parts).resolve(strict=False)
    except OSError as exc:
        raise SyncConflict(
            f"cannot resolve target path {str(relative_path)!r}: {exc}"
        ) from exc
    if not resolved.is_relative_to(root_resolved):
        raise SyncConflict(
            f"target path {str(relative_path)!r} escapes the allowed target root"
        )
    return resolved


def restore_file_bytes(path: Path, data: bytes | None) -> None:
    """Best-effort restoration that survives injected ``os.replace`` failures."""

    destination = Path(path)
    if data is None:
        try:
            if destination.is_symlink() or destination.exists():
                destination.unlink()
        except OSError:
            pass
        return
    try:
        if (
            destination.is_file()
            and not destination.is_symlink()
            and destination.read_bytes() == data
        ):
            return
    except OSError:
        pass
    try:
        atomic_write_bytes(destination, data)
        return
    except Exception:
        pass
    try:
        if destination.is_symlink():
            destination.unlink(missing_ok=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    except Exception:
        pass


@dataclass(slots=True)
class _PreparedChange:
    destination: str
    resolved: Path
    data: bytes | None
    expected_sha256: str | None
    original: bytes | None = None
    existed: bool = False


class TargetTransaction:
    """Hash-preconditioned multi-file target writer with complete rollback.

    Existing files are backed up in a temporary sibling directory before any
    target mutation.  Every changed file is verified after writing; any
    failure (including injected write or ``os.replace`` failures) restores
    every changed destination and removes newly created files/directories.
    """

    def __init__(self, root: Path | str) -> None:
        root_path = Path(root).expanduser()
        if not root_path.is_absolute():
            raise ValidationFailed("target root must be an absolute path")
        self.root = root_path
        self._added: list[_PreparedChange] = []
        self._destinations: set[str] = set()
        self._backup_dir: Path | None = None
        self._backups: dict[Path, Path] = {}
        self._originals: dict[Path, bytes | None] = {}
        self._applied: list[Path] = []
        self._staged: set[Path] = set()
        self._created_dirs: list[Path] = []
        self._committed = False

    def add_write(
        self,
        destination: str,
        data: bytes,
        *,
        expected_sha256: str | None,
    ) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise ValidationFailed("target write data must be bytes")
        payload = bytes(data)
        validated = validate_destination(destination)
        destination_text = str(validated)
        if destination_text in self._destinations:
            raise ValidationFailed(
                f"duplicate target change destination {destination_text!r}"
            )
        expected = _optional_sha256("expected_sha256", expected_sha256)
        self._destinations.add(destination_text)
        self._added.append(
            _PreparedChange(
                destination=destination_text,
                resolved=Path(),
                data=payload,
                expected_sha256=expected,
            )
        )

    def add_delete(self, destination: str, *, expected_sha256: str) -> None:
        validated = validate_destination(destination)
        destination_text = str(validated)
        if destination_text in self._destinations:
            raise ValidationFailed(
                f"duplicate target change destination {destination_text!r}"
            )
        expected = _require_sha256("expected_sha256", expected_sha256)
        self._destinations.add(destination_text)
        self._added.append(
            _PreparedChange(
                destination=destination_text,
                resolved=Path(),
                data=None,
                expected_sha256=expected,
            )
        )

    def _read_existing(self, path: Path, destination: str) -> bytes:
        try:
            return path.read_bytes()
        except OSError as exc:
            raise SyncConflict(
                f"cannot read target file {destination!r}: {exc}"
            ) from exc

    def _precheck(self) -> list[_PreparedChange]:
        if not self.root.resolve(strict=False).is_dir():
            raise ValidationFailed(
                f"target root {self.root} is not an existing directory"
            )
        prepared: list[_PreparedChange] = []
        for change in self._added:
            resolved = resolve_target_path(self.root, change.destination)
            try:
                info = resolved.lstat()
            except FileNotFoundError:
                info = None
            except OSError as exc:
                raise SyncConflict(
                    f"cannot inspect target file {change.destination!r}: {exc}"
                ) from exc
            existed = info is not None
            if info is not None:
                if stat.S_ISLNK(info.st_mode):
                    raise SyncConflict(
                        f"target path {change.destination!r} is a symlink"
                    )
                if not stat.S_ISREG(info.st_mode):
                    raise SyncConflict(
                        f"target path {change.destination!r} is not a regular file"
                    )
            original: bytes | None = None
            if change.data is None:
                if not existed:
                    raise SyncConflict(
                        f"target file {change.destination!r} is missing"
                    )
                original = self._read_existing(resolved, change.destination)
                if hashlib.sha256(original).hexdigest() != change.expected_sha256:
                    raise SyncConflict(
                        f"target file {change.destination!r} differs from its "
                        "expected hash"
                    )
            elif change.expected_sha256 is None:
                if existed:
                    raise SyncConflict(
                        f"target file {change.destination!r} already exists"
                    )
            else:
                if not existed:
                    raise SyncConflict(
                        f"target file {change.destination!r} is missing"
                    )
                original = self._read_existing(resolved, change.destination)
                if hashlib.sha256(original).hexdigest() != change.expected_sha256:
                    raise SyncConflict(
                        f"target file {change.destination!r} changed since preview"
                    )
            prepared.append(
                _PreparedChange(
                    destination=change.destination,
                    resolved=resolved,
                    data=change.data,
                    expected_sha256=change.expected_sha256,
                    original=original,
                    existed=existed,
                )
            )
        return prepared

    def _ensure_parent_dirs(self, destination: str, resolved: Path) -> None:
        root_resolved = self.root.resolve(strict=False)
        parts = validate_destination(destination).parts[:-1]
        current = root_resolved
        for part in parts:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                try:
                    current.mkdir()
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot create target directory {current}: {exc}"
                    ) from exc
                self._created_dirs.append(current)
                continue
            except OSError as exc:
                raise SyncConflict(
                    f"cannot inspect target directory {current}: {exc}"
                ) from exc
            if stat.S_ISLNK(info.st_mode):
                raise SyncConflict(
                    f"target path {destination!r} traverses a symlink"
                )
            if not stat.S_ISDIR(info.st_mode):
                raise SyncConflict(
                    f"target path {destination!r} has a non-directory ancestor"
                )

    def _stage_write(self, destination: Path, data: bytes) -> Path:
        try:
            fd, temporary_name = tempfile.mkstemp(
                prefix=f".{destination.name}.",
                suffix=".tmp",
                dir=str(destination.parent),
            )
        except OSError as exc:
            raise IntegrityError(
                f"cannot create temporary target file next to {destination}: {exc}"
            ) from exc
        temporary = Path(temporary_name)
        closed = False
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "short write to target file")
                view = view[written:]
            os.fsync(fd)
            os.close(fd)
            closed = True
            self._staged.add(temporary)
            return temporary
        except BaseException as exc:
            if not closed:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                temporary.unlink()
            except OSError:
                pass
            if isinstance(exc, OSError):
                raise IntegrityError(
                    f"cannot write temporary target file for {destination}: {exc}"
                ) from exc
            raise

    def _install_staged(self, staged: Path, destination: Path) -> None:
        try:
            os.replace(staged, destination)
        except OSError as exc:
            raise IntegrityError(
                f"cannot install target file {destination}: {exc}"
            ) from exc

    def _make_backups(self, prepared: list[_PreparedChange]) -> None:
        try:
            root_resolved = self.root.resolve(strict=False)
            backup_dir = Path(
                tempfile.mkdtemp(
                    prefix=f".{root_resolved.name}.assetgen-rollback-",
                    dir=str(root_resolved.parent),
                )
            )
        except OSError as exc:
            raise IntegrityError(
                f"cannot create temporary backup directory for {self.root}: {exc}"
            ) from exc
        self._backup_dir = backup_dir
        for index, change in enumerate(prepared):
            if not change.existed:
                continue
            backup_path = backup_dir / f"{index:04d}.backup"
            try:
                backup_path.write_bytes(change.original or b"")
            except OSError as exc:
                raise IntegrityError(
                    f"cannot back up target file {change.destination!r}: {exc}"
                ) from exc
            self._backups[change.resolved] = backup_path

    def commit(self) -> None:
        if self._committed:
            raise ConflictError("target transaction has already been committed")
        prepared = self._precheck()
        if not prepared:
            self._committed = True
            return
        try:
            self._make_backups(prepared)
            for change in prepared:
                if change.data is None:
                    try:
                        change.resolved.unlink()
                    except OSError as exc:
                        raise IntegrityError(
                            f"cannot delete target file {change.destination!r}: "
                            f"{exc}"
                        ) from exc
                    self._applied.append(change.resolved)
                    self._originals[change.resolved] = change.original
                    if change.resolved.exists() or change.resolved.is_symlink():
                        raise IntegrityError(
                            f"target file {change.destination!r} still exists "
                            "after deletion"
                        )
                    _fsync_directory(change.resolved.parent)
                    continue

                assert change.data is not None
                self._ensure_parent_dirs(change.destination, change.resolved)
                staged = self._stage_write(change.resolved, change.data)
                self._install_staged(staged, change.resolved)
                self._staged.discard(staged)
                self._applied.append(change.resolved)
                self._originals[change.resolved] = (
                    change.original if change.existed else None
                )
                _fsync_directory(change.resolved.parent)
                try:
                    written = change.resolved.read_bytes()
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot verify written target file "
                        f"{change.destination!r}: {exc}"
                    ) from exc
                if hashlib.sha256(written).hexdigest() != hashlib.sha256(
                    change.data
                ).hexdigest():
                    raise IntegrityError(
                        f"written target file {change.destination!r} does not "
                        "match the planned hash"
                    )
            self._committed = True
        except BaseException:
            self.rollback()
            raise

    def rollback(self) -> None:
        for destination in reversed(self._applied):
            original = self._originals.get(destination)
            backup = self._backups.get(destination)
            if backup is not None and backup.is_file():
                try:
                    original = backup.read_bytes()
                except OSError:
                    pass
            if original is None:
                try:
                    if destination.is_symlink() or destination.is_file():
                        destination.unlink()
                except OSError:
                    pass
            else:
                restore_file_bytes(destination, original)
        self._applied.clear()
        for staged in list(self._staged):
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass
        self._staged.clear()
        for directory in reversed(self._created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        self._created_dirs.clear()

    def close(self) -> None:
        for staged in list(self._staged):
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass
        self._staged.clear()
        if self._backup_dir is not None:
            shutil.rmtree(self._backup_dir, ignore_errors=True)
            self._backup_dir = None

    def __enter__(self) -> TargetTransaction:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if exc_type is not None:
            self.rollback()
        self.close()
