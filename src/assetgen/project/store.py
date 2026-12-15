"""Atomic local project store with locking, recovery, and strict metadata."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Callable, TypeVar
from uuid import uuid4

from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.project import (
    Event,
    ProjectConfig,
    SetMetadata,
    SetState,
    utc_now,
    validate_set_id,
)
from assetgen.formats.inventory import write_inventory
from assetgen.formats.jsonio import dumps_json, read_json
from assetgen.project.atomic import atomic_write_bytes, atomic_write_text, sha256_file
from assetgen.project.events import EventLog, EventRecoveryReport
from assetgen.project.lock import ProjectLock
from assetgen.project.paths import ProjectPaths

_T = TypeVar("_T")


def _read_record(
    path: Path,
    parser: Callable[[Any], _T],
    description: str,
) -> _T:
    raw = read_json(path)
    if not isinstance(raw, dict):
        raise IntegrityError(f"{description} at {path} must contain a JSON object")
    try:
        return parser(raw)
    except IntegrityError:
        raise
    except (ValidationFailed, TypeError, ValueError, KeyError) as exc:
        raise IntegrityError(f"invalid {description} at {path}: {exc}") from exc


class ProjectStore:
    """Single-writer, plain-text local project store."""

    def __init__(
        self,
        paths: ProjectPaths,
        *,
        writable: bool,
        lock: ProjectLock | None = None,
        recovery: EventRecoveryReport | None = None,
    ) -> None:
        self.paths = paths
        self.root = paths.root
        self.writable = writable
        self._lock = lock
        self._closed = False
        self.recovery = recovery if recovery is not None else EventRecoveryReport()
        self.event_log = EventLog(
            self.paths.events,
            self.paths.quarantine,
            writable=writable,
        )

    @property
    def events(self) -> EventLog:
        return self.event_log

    def _ensure_open(self) -> None:
        if self._closed:
            raise ConflictError("project store is closed")

    def _require_writable(self) -> None:
        self._ensure_open()
        if not self.writable or self._lock is None or not self._lock.active:
            raise ConflictError("project is open read-only")

    @classmethod
    def create(cls, root: Path, name: str) -> ProjectStore:
        """Create a project directory with an empty ``original`` set."""

        # Validate before touching the filesystem.
        config = ProjectConfig(
            project_uuid=str(uuid4()),
            name=name,
            active_set="original",
        )
        paths = ProjectPaths(root)
        root_path = paths.root
        created_root = False
        if root_path.exists():
            if not root_path.is_dir():
                raise ConflictError(
                    f"project root {root_path} exists and is not a directory"
                )
            try:
                entries = list(root_path.iterdir())
            except OSError as exc:
                raise IntegrityError(
                    f"cannot inspect project root {root_path}: {exc}"
                ) from exc
            if entries:
                raise ConflictError(f"project root {root_path} is not empty")
        else:
            try:
                root_path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot create project root {root_path}: {exc}"
                ) from exc
            created_root = True

        lock = ProjectLock(paths.lock)
        try:
            lock.acquire()
            store = cls(paths, writable=True, lock=lock)
            store._initialize(config)
            return store
        except BaseException:
            lock.release()
            if created_root:
                shutil.rmtree(root_path, ignore_errors=True)
            else:
                for candidate in (
                    paths.sets,
                    paths.history,
                    paths.cache,
                    paths.quarantine,
                    paths.project,
                    paths.inventory,
                    paths.events,
                    paths.lock,
                ):
                    try:
                        if candidate.is_dir() and not candidate.is_symlink():
                            shutil.rmtree(candidate, ignore_errors=True)
                        elif candidate.exists() or candidate.is_symlink():
                            candidate.unlink(missing_ok=True)
                    except OSError:
                        pass
            raise

    def _initialize(self, config: ProjectConfig) -> None:
        set_id = config.active_set
        try:
            for directory in (
                self.paths.set_dir(set_id),
                self.paths.prompts_dir(set_id),
                self.paths.attempts_dir(set_id),
                self.paths.exports_dir(set_id),
                self.paths.inventory_history,
                self.paths.thumbnails,
            ):
                directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise IntegrityError(
                f"cannot create project directory layout for {self.root}: {exc}"
            ) from exc

        atomic_write_bytes(self.paths.events, b"")
        atomic_write_text(self.paths.inventory, write_inventory(()))
        metadata = SetMetadata(
            set_id=set_id,
            name=set_id,
            created_at=utc_now(),
        )
        self.save_set_metadata(metadata)
        self.save_state(set_id, SetState(set_id=set_id))
        self.save_config(config)

    @classmethod
    def open(cls, root: Path, writable: bool = True) -> ProjectStore:
        """Open an existing project, acquiring the exclusive lock if writable."""

        paths = ProjectPaths(root)
        root_path = paths.root
        if not root_path.is_dir():
            raise IntegrityError(
                f"project root {root_path} does not exist or is not a directory"
            )
        for required in (paths.project, paths.inventory, paths.events):
            if not required.is_file():
                raise IntegrityError(
                    f"project is missing required file {required}"
                )

        lock = ProjectLock(paths.lock) if writable else None
        if lock is not None:
            lock.acquire()
        try:
            store = cls(paths, writable=writable, lock=lock)
            if writable:
                store.recovery = store.event_log.recover()
            config = store.load_config()
            store.load_set_metadata(config.active_set)
            store.load_state(config.active_set)
            store.event_log.read()
            return store
        except BaseException:
            if lock is not None:
                lock.release()
            raise

    def close(self) -> None:
        """Release the local writer lock; safe to call repeatedly."""

        if self._closed:
            return
        self._closed = True
        self.writable = False
        self.event_log.disable()
        if self._lock is not None:
            self._lock.release()

    def __enter__(self) -> ProjectStore:
        self._ensure_open()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def load_config(self) -> ProjectConfig:
        self._ensure_open()
        return _read_record(
            self.paths.project,
            ProjectConfig.from_dict,
            "project metadata",
        )

    def save_config(self, config: ProjectConfig) -> None:
        self._require_writable()
        if not isinstance(config, ProjectConfig):
            raise ValidationFailed("config must be a ProjectConfig")
        atomic_write_text(self.paths.project, dumps_json(config.to_dict()))

    def load_set_metadata(self, set_id: str) -> SetMetadata:
        self._ensure_open()
        validated = validate_set_id(set_id)
        metadata = _read_record(
            self.paths.set_metadata(validated),
            SetMetadata.from_dict,
            "set metadata",
        )
        if metadata.set_id != validated:
            raise IntegrityError(
                f"set.json set_id {metadata.set_id!r} does not match {validated!r}"
            )
        return metadata

    def save_set_metadata(self, metadata: SetMetadata) -> None:
        self._require_writable()
        if not isinstance(metadata, SetMetadata):
            raise ValidationFailed("metadata must be a SetMetadata")
        path = self.paths.set_metadata(metadata.set_id)
        if not path.parent.is_dir():
            raise IntegrityError(f"set directory {path.parent} does not exist")
        atomic_write_text(path, dumps_json(metadata.to_dict()))

    def load_state(self, set_id: str) -> SetState:
        self._ensure_open()
        validated = validate_set_id(set_id)
        state = _read_record(
            self.paths.state_file(validated),
            SetState.from_dict,
            "set state",
        )
        if state.set_id != validated:
            raise IntegrityError(
                f"state.json set_id {state.set_id!r} does not match {validated!r}"
            )
        return state

    def save_state(self, set_id: str, state: SetState) -> None:
        self._require_writable()
        validated = validate_set_id(set_id)
        if not isinstance(state, SetState):
            raise ValidationFailed("state must be a SetState")
        if state.set_id != validated:
            raise ValidationFailed(
                f"state set_id {state.set_id!r} does not match {validated!r}"
            )
        if not self.paths.set_dir(validated).is_dir() or not self.paths.set_metadata(
            validated
        ).is_file():
            raise IntegrityError(f"set {validated!r} does not exist")
        atomic_write_text(
            self.paths.state_file(validated),
            dumps_json(state.to_dict()),
        )

    def inventory_hash(self) -> str:
        self._ensure_open()
        return sha256_file(self.paths.inventory)

    def config_hash(self) -> str:
        self._ensure_open()
        return sha256_file(self.paths.project)

    def append_event(self, event: Event) -> Event:
        self._require_writable()
        return self.event_log.append(event)
