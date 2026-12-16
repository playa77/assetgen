"""Isolated set management and group redo/copy transactions."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from assetgen.domain.attempts import (
    AttemptRecord,
    AttemptReference,
    canonical_hash,
)
from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.models import GroupDefinition, validate_asset_id
from assetgen.domain.project import (
    AssetApproval,
    AssetState,
    AssetStatus,
    Event,
    ProjectConfig,
    SetMetadata,
    SetState,
    validate_set_id,
)
from assetgen.domain.sets import (
    GroupOperationConfirmation,
    GroupOperationKind,
    GroupOperationPreview,
    GroupSummary,
    SetSummary,
)
from assetgen.formats.jsonio import dumps_json, read_json
from assetgen.generation.service import AttemptRecorder
from assetgen.project.atomic import (
    atomic_write_bytes,
    atomic_write_text,
    safe_join,
    sha256_file,
)
from assetgen.project.inventory import InventoryService
from assetgen.project.recovery import validate_completed_attempt_directory
from assetgen.project.store import ProjectStore

_NUMERIC_DIR_RE = re.compile(r"[0-9]+")
_INCOMPLETE_NUMBER_RE = re.compile(r"^\.incomplete-([0-9]+)-")
_COPY_STAGE_NUMBER_RE = re.compile(r"^\.copy-([0-9]+)-")
_QUARANTINE_NUMBER_RE = re.compile(r"^([0-9]+)(?:-[0-9]+)?$")
_EXPORT_SUFFIXES = frozenset({".png", ".webp"})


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
    raise ValidationFailed("clock must be callable or provide a callable now() method")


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


def _read_bytes(path: Path, description: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise IntegrityError(f"cannot read {description} {path}: {exc}") from exc


def _restore_file(path: Path, data: bytes | None) -> None:
    try:
        if data is None:
            path.unlink(missing_ok=True)
            return
        try:
            if path.is_file() and path.read_bytes() == data:
                return
        except OSError:
            pass
        try:
            atomic_write_bytes(path, data)
        except Exception:
            # If atomic replacement itself is the injected failure, fall back
            # to a direct best-effort restoration of the previous bytes.
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    except Exception:
        # Rollback is best effort; the original exception remains primary.
        pass


def _slugify_set_name(name: str) -> str:
    normalized = (
        unicodedata.normalize("NFKD", name)
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
    )
    slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")
    if slug == "":
        slug = "set"
    if len(slug) > 48:
        slug = slug[:48].rstrip("-") or "set"
    if not slug[0].isalnum():
        slug = f"set-{slug}"
    return slug


def _rewrite_path_string(value: str, source_set: str, destination_set: str) -> str:
    source_prefix = f"sets/{source_set}"
    destination_prefix = f"sets/{destination_set}"
    if value == source_prefix or value.startswith(source_prefix + "/"):
        return destination_prefix + value[len(source_prefix) :]
    if value.startswith("sets/"):
        if value == destination_prefix or value.startswith(destination_prefix + "/"):
            return value
        raise IntegrityError(
            f"cross-set path {value!r} is not permitted in copied data"
        )
    return value


def _rewrite_json_paths(
    value: Any, source_set: str, destination_set: str
) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _rewrite_json_paths(item, source_set, destination_set)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _rewrite_json_paths(item, source_set, destination_set)
            for item in value
        ]
    if isinstance(value, str):
        return _rewrite_path_string(value, source_set, destination_set)
    return value


def _rewrite_reference(
    reference: AttemptReference, source_set: str, destination_set: str
) -> AttemptReference:
    if reference.export_path is None:
        return reference
    rewritten = _rewrite_path_string(
        reference.export_path, source_set, destination_set
    )
    expected_prefix = f"sets/{destination_set}/exports/"
    if not rewritten.startswith(expected_prefix):
        raise IntegrityError(
            f"attached reference export path {reference.export_path!r} is not "
            f"owned by set {destination_set!r}"
        )
    return AttemptReference(
        asset_id=reference.asset_id,
        sha256=reference.sha256,
        media_type=reference.media_type,
        export_path=rewritten,
    )


def _group_scope(group: GroupDefinition) -> dict[str, Any]:
    return {
        "id": group.id,
        "display_name": group.display_name,
        "aliases": list(group.aliases),
        "description": group.description,
    }


def _scrub_integration_value(
    value: Any, member_ids: set[str], removed: set[str]
) -> tuple[Any, bool]:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        changed = False
        for key, item in value.items():
            if isinstance(key, str) and key in member_ids:
                removed.add(key)
                changed = True
                continue
            if isinstance(item, Mapping):
                marker = item.get("asset_id") or item.get("assetId")
                if isinstance(marker, str) and marker in member_ids:
                    removed.add(marker)
                    changed = True
                    continue
            new_item, item_changed = _scrub_integration_value(
                item, member_ids, removed
            )
            result[key] = new_item
            changed = changed or item_changed
        return result, changed
    if isinstance(value, list):
        result_list: list[Any] = []
        changed = False
        for item in value:
            if isinstance(item, str) and item in member_ids:
                removed.add(item)
                changed = True
                continue
            if isinstance(item, Mapping):
                marker = item.get("asset_id") or item.get("assetId")
                if isinstance(marker, str) and marker in member_ids:
                    removed.add(marker)
                    changed = True
                    continue
            new_item, item_changed = _scrub_integration_value(
                item, member_ids, removed
            )
            result_list.append(new_item)
            changed = changed or item_changed
        return result_list, changed
    return value, False


@dataclass(frozen=True, slots=True)
class _CopyItem:
    asset_id: str
    source_attempt_number: int
    destination_attempt_number: int
    source_attempt_dir: Path
    source_record: AttemptRecord
    copied_record: AttemptRecord
    source_state: AssetState
    source_approval: AssetApproval
    source_export_path: Path
    source_export_relative: str
    destination_export_path: Path
    destination_export_relative: str
    destination_export_suffix: str
    destination_asset_state: AssetState


@dataclass(frozen=True, slots=True)
class _CopyPlan:
    preview: GroupOperationPreview
    source_set: str
    destination_set: str
    group: GroupDefinition
    members: tuple[str, ...]
    approved_members: tuple[str, ...]
    unapproved_members: tuple[str, ...]
    items: tuple[_CopyItem, ...]
    source_state: SetState
    destination_state: SetState


@dataclass(frozen=True, slots=True)
class _RedoPlan:
    preview: GroupOperationPreview
    set_id: str
    group: GroupDefinition
    members: tuple[str, ...]
    state: SetState
    integration_path: Path
    integration_existed: bool
    integration_scrubbed: Mapping[str, Any] | None
    integration_changed: bool
    integration_members: tuple[str, ...]


class SetService:
    """Create, switch, delete, and operate on isolated production sets."""

    def __init__(
        self,
        store: ProjectStore,
        *,
        actor: str | None = None,
        clock: object | None = None,
    ) -> None:
        if not isinstance(store, ProjectStore):
            raise ValidationFailed("SetService requires a ProjectStore")
        if actor is not None:
            actor = _require_text("actor", actor)
        self.store = store
        self.actor = actor
        self._clock = _resolve_clock(clock)
        self._inventory = InventoryService(store)
        self._attempts = AttemptRecorder(store)
        self._lock = threading.RLock()

    # ---- validation / clock helpers ------------------------------------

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

    def _set_ids(self) -> tuple[str, ...]:
        sets_dir = self.store.paths.sets
        if not sets_dir.is_dir():
            return ()
        try:
            children = list(sets_dir.iterdir())
        except OSError as exc:
            raise IntegrityError(
                f"cannot inspect sets directory {sets_dir}: {exc}"
            ) from exc
        names: list[str] = []
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            try:
                validated = validate_set_id(child.name)
            except ValidationFailed:
                continue
            if (child / "set.json").is_file():
                names.append(validated)
        return tuple(sorted(names))

    # ---- group resolution ----------------------------------------------

    def _resolve_group(
        self, group_ref: str, config: ProjectConfig
    ) -> GroupDefinition:
        if not isinstance(group_ref, str):
            raise ValidationFailed("group reference must be a string")
        raw = group_ref.strip()
        if raw == "":
            raise ValidationFailed("group reference must not be empty")
        if any(ord(character) < 32 or ord(character) == 127 for character in group_ref):
            raise ValidationFailed("group reference must not contain control characters")

        exact = [
            group
            for group in config.groups
            if group.id == group_ref or group.id == raw
        ]
        if exact:
            return exact[0]

        folded = raw.casefold()
        matches: list[GroupDefinition] = []
        seen_ids: set[str] = set()
        for group in config.groups:
            names = {group.display_name.strip().casefold()}
            names.update(alias.strip().casefold() for alias in group.aliases)
            if folded in names and group.id not in seen_ids:
                matches.append(group)
                seen_ids.add(group.id)
        if not matches:
            raise ValidationFailed(f"unknown group {group_ref!r}")
        if len(matches) > 1:
            raise ValidationFailed(
                f"ambiguous group reference {group_ref!r}: matches "
                + ", ".join(group.id for group in matches)
            )
        return matches[0]

    def _group_context(
        self, group_ref: str
    ) -> tuple[ProjectConfig, GroupDefinition, tuple[str, ...]]:
        config = self.store.load_config()
        assets = self._inventory.assets()
        group = self._resolve_group(group_ref, config)
        members = tuple(
            asset.id for asset in assets if group.id in asset.groups
        )
        return config, group, members

    def groups(self) -> tuple[GroupSummary, ...]:
        """Return all defined groups with current inventory membership."""

        config = self.store.load_config()
        assets = self._inventory.assets()
        result: list[GroupSummary] = []
        for group in config.groups:
            members = tuple(
                asset.id for asset in assets if group.id in asset.groups
            )
            result.append(
                GroupSummary(
                    group_id=group.id,
                    display_name=group.display_name,
                    aliases=group.aliases,
                    description=group.description,
                    members=members,
                )
            )
        return tuple(result)

    def resolve_group(self, group_ref: str) -> GroupSummary:
        """Resolve one group by ID, display name, or alias."""

        _, group, members = self._group_context(group_ref)
        return GroupSummary(
            group_id=group.id,
            display_name=group.display_name,
            aliases=group.aliases,
            description=group.description,
            members=members,
        )

    # ---- summaries -----------------------------------------------------

    def _summarize_set(self, set_id: str, *, active: bool) -> SetSummary:
        metadata = self.store.load_set_metadata(set_id)
        state = self.store.load_state(set_id)
        asset_count = len(self._inventory.assets())
        approved_count = sum(
            1 for asset_state in state.assets.values() if asset_state.is_approved
        )
        attempt_count = 0
        known_cost = Decimal("0")
        has_unknown_cost = False
        attempts_root = self.store.paths.attempts_dir(set_id)
        if attempts_root.is_dir():
            try:
                asset_dirs = sorted(
                    attempts_root.iterdir(), key=lambda entry: entry.name
                )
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
                for record in self._attempts.list(set_id, asset_id):
                    attempt_count += 1
                    if record.cost_usd is None:
                        has_unknown_cost = True
                    else:
                        known_cost += record.cost_usd
        return SetSummary(
            set_id=set_id,
            name=metadata.name,
            created_at=metadata.created_at,
            active=active,
            asset_count=asset_count,
            approved_count=approved_count,
            attempt_count=attempt_count,
            known_cost_usd=known_cost,
            has_unknown_cost=has_unknown_cost,
        )

    def summaries(self) -> tuple[SetSummary, ...]:
        """List every set with progress, attempts, and known cost."""

        config = self.store.load_config()
        result = [
            self._summarize_set(
                set_id, active=(set_id == config.active_set)
            )
            for set_id in self._set_ids()
        ]
        result.sort(key=lambda summary: (summary.created_at, summary.set_id))
        return tuple(result)

    # ---- set lifecycle -------------------------------------------------

    def _unique_set_id(self, name: str) -> str:
        base = _slugify_set_name(name)
        existing = set(self._set_ids())
        candidate = base
        counter = 2
        while candidate in existing or self.store.paths.set_dir(candidate).exists():
            candidate = f"{base}-{counter}"
            counter += 1
        return candidate

    def create_empty(self, name: str) -> SetSummary:
        """Create a new isolated empty set and return its summary."""

        with self._lock:
            self._require_writable()
            validated_name = _require_text("set name", name)
            config = self.store.load_config()
            set_id = self._unique_set_id(validated_name)
            created_at = self._now_iso()
            metadata = SetMetadata(
                set_id=set_id, name=validated_name, created_at=created_at
            )
            state = SetState(set_id=set_id)
            sets_dir = self.store.paths.sets
            try:
                sets_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot create sets directory {sets_dir}: {exc}"
                ) from exc
            temp_dir = sets_dir / f".creating-{uuid4().hex}"
            final_dir = self.store.paths.set_dir(set_id)
            installed = False
            try:
                try:
                    temp_dir.mkdir()
                    for subdirectory in ("prompts", "attempts", "exports"):
                        (temp_dir / subdirectory).mkdir()
                    atomic_write_text(
                        temp_dir / "set.json",
                        dumps_json(metadata.to_dict()),
                    )
                    atomic_write_text(
                        temp_dir / "state.json",
                        dumps_json(state.to_dict()),
                    )
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot create set layout for {set_id!r}: {exc}"
                    ) from exc
                if final_dir.exists() or final_dir.is_symlink():
                    raise ConflictError(f"set {set_id!r} already exists")
                try:
                    os.replace(temp_dir, final_dir)
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot finalize set directory {final_dir}: {exc}"
                    ) from exc
                installed = True
                _fsync_directory(final_dir.parent)
                events_path = self.store.paths.events
                old_events_bytes = _read_bytes(events_path, "event log")
                event = Event(
                    id=f"evt-{uuid4().hex}",
                    type="set.created",
                    timestamp=created_at,
                    actor=self.actor,
                    payload={
                        "set_id": set_id,
                        "name": validated_name,
                        "created_at": created_at,
                        "active_set": config.active_set,
                        "timestamp": created_at,
                    },
                )
                try:
                    self.store.append_event(event)
                except BaseException:
                    _restore_file(events_path, old_events_bytes)
                    shutil.rmtree(final_dir, ignore_errors=True)
                    installed = False
                    raise
            except BaseException:
                if temp_dir.exists():
                    shutil.rmtree(temp_dir, ignore_errors=True)
                if installed and final_dir.exists():
                    shutil.rmtree(final_dir, ignore_errors=True)
                raise
            return self._summarize_set(
                set_id, active=(set_id == config.active_set)
            )

    def switch(self, set_id: str) -> SetSummary:
        """Persistently select the active set."""

        with self._lock:
            self._require_writable()
            validated = validate_set_id(set_id)
            if not self.store.paths.set_metadata(validated).is_file():
                raise ValidationFailed(f"unknown set {validated!r}")
            metadata = self.store.load_set_metadata(validated)
            self.store.load_state(validated)
            config = self.store.load_config()
            if config.active_set == validated:
                return self._summarize_set(validated, active=True)
            now = self._now_iso()
            new_config = replace(config, active_set=validated)
            project_path = self.store.paths.project
            events_path = self.store.paths.events
            old_config_bytes = _read_bytes(project_path, "project metadata")
            old_events_bytes = _read_bytes(events_path, "event log")
            try:
                self.store.save_config(new_config)
                event = Event(
                    id=f"evt-{uuid4().hex}",
                    type="set.switched",
                    timestamp=now,
                    actor=self.actor,
                    payload={
                        "previous_set": config.active_set,
                        "set_id": validated,
                        "name": metadata.name,
                        "timestamp": now,
                    },
                )
                self.store.append_event(event)
            except BaseException:
                _restore_file(events_path, old_events_bytes)
                _restore_file(project_path, old_config_bytes)
                raise
            return self._summarize_set(validated, active=True)

    def delete(self, set_id: str, confirmation_name: str) -> SetSummary:
        """Delete an inactive set after an exact typed-name confirmation."""

        with self._lock:
            self._require_writable()
            validated = validate_set_id(set_id)
            if not self.store.paths.set_metadata(validated).is_file():
                raise ValidationFailed(f"unknown set {validated!r}")
            config = self.store.load_config()
            if config.active_set == validated:
                raise ConflictError(
                    f"cannot delete active set {validated!r}; switch sets first"
                )
            metadata = self.store.load_set_metadata(validated)
            if (
                not isinstance(confirmation_name, str)
                or confirmation_name != metadata.name
            ):
                raise ValidationFailed(
                    "set deletion requires the exact typed display name "
                    f"{metadata.name!r}"
                )
            set_dir = self.store.paths.set_dir(validated)
            if set_dir.is_symlink() or not set_dir.is_dir():
                raise IntegrityError(
                    f"set directory {set_dir} is missing or not a directory"
                )
            summary = self._summarize_set(validated, active=False)
            try:
                affected_files = sorted(
                    path.relative_to(self.store.root).as_posix()
                    for path in set_dir.rglob("*")
                    if path.is_file() and not path.is_symlink()
                )
            except OSError as exc:
                raise IntegrityError(
                    f"cannot enumerate affected files in {set_dir}: {exc}"
                ) from exc
            events_path = self.store.paths.events
            old_events_bytes = _read_bytes(events_path, "event log")
            staging = self.store.paths.sets / f".deleting-{validated}-{uuid4().hex}"
            try:
                os.replace(set_dir, staging)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot stage deletion of set {validated!r}: {exc}"
                ) from exc
            now = self._now_iso()
            try:
                event = Event(
                    id=f"evt-{uuid4().hex}",
                    type="set.deleted",
                    timestamp=now,
                    actor=self.actor,
                    payload={
                        "set_id": validated,
                        "name": metadata.name,
                        "affected_files": affected_files,
                        "file_count": len(affected_files),
                        "timestamp": now,
                    },
                )
                self.store.append_event(event)
            except BaseException:
                _restore_file(events_path, old_events_bytes)
                try:
                    if staging.exists() and not set_dir.exists():
                        os.replace(staging, set_dir)
                except OSError:
                    pass
                raise
            try:
                shutil.rmtree(staging)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot remove deleted set directory {staging}: {exc}"
                ) from exc
            return summary

    # ---- redo planning / execution -------------------------------------

    def _attempt_scope(
        self, set_id: str, members: Sequence[str]
    ) -> list[dict[str, Any]]:
        scope: list[dict[str, Any]] = []
        for asset_id in members:
            records = self._attempts.list(set_id, asset_id)
            scope.append(
                {
                    "asset_id": asset_id,
                    "attempts": [
                        {
                            "attempt_number": record.attempt_number,
                            "complex_record": record.to_dict(),
                        }
                        for record in records
                    ],
                }
            )
        return scope

    def _integration_for_redo(
        self,
        set_id: str,
        members: tuple[str, ...],
    ) -> tuple[
        Path,
        bool,
        Mapping[str, Any] | None,
        bool,
        tuple[str, ...],
        bytes | None,
    ]:
        path = self.store.paths.integration_file(set_id)
        if not path.is_file():
            return path, False, None, False, (), None
        raw = _read_bytes(path, "integration records")
        try:
            decoded = read_json(path)
        except IntegrityError:
            raise
        if not isinstance(decoded, Mapping):
            raise IntegrityError(
                f"integration records {path} must contain a JSON object"
            )
        member_ids = set(members)
        removed: set[str] = set()
        scrubbed, _ = _scrub_integration_value(decoded, member_ids, removed)
        changed = scrubbed != decoded
        integration_members = tuple(
            member for member in members if member in removed
        )
        return (
            path,
            True,
            scrubbed if changed else None,
            changed,
            integration_members,
            raw,
        )

    def _build_redo_plan(self, group_ref: str) -> _RedoPlan:
        config, group, members = self._group_context(group_ref)
        active_set = config.active_set
        state = self.store.load_state(active_set)
        approved_members = tuple(
            member
            for member in members
            if state.asset_state(member).is_approved
        )
        unapproved_members = tuple(
            member for member in members if member not in approved_members
        )
        (
            integration_path,
            integration_existed,
            integration_scrubbed,
            integration_changed,
            integration_members,
            integration_bytes,
        ) = self._integration_for_redo(active_set, members)

        attempt_scope = self._attempt_scope(active_set, members)
        inventory_sha = self.store.inventory_hash()
        config_sha = self.store.config_hash()
        integration_sha = (
            hashlib.sha256(integration_bytes).hexdigest()
            if integration_bytes is not None
            else None
        )
        state_scope = [
            [
                member,
                state.assets[member].to_dict()
                if member in state.assets
                else None,
            ]
            for member in members
        ]
        plan_payload = {
            "operation": "redo",
            "group": _group_scope(group),
            "set_id": active_set,
            "source_set": active_set,
            "destination_set": active_set,
            "members": list(members),
            "approved_members": list(approved_members),
            "unapproved_members": list(unapproved_members),
            "state_assets": state_scope,
            "integration_sha256": integration_sha,
            "attempts": attempt_scope,
            "inventory_sha256": inventory_sha,
            "configuration_sha256": config_sha,
        }
        plan_hash = canonical_hash(plan_payload)
        details = {
            "cleared_approvals": list(approved_members),
            "state_entries": [
                member for member in members if member in state.assets
            ],
            "integration_members": list(integration_members),
            "integration_changed": integration_changed,
            "attempt_numbers": [
                {
                    "asset_id": entry["asset_id"],
                    "attempt_numbers": [
                        attempt["attempt_number"] for attempt in entry["attempts"]
                    ],
                }
                for entry in attempt_scope
            ],
            "inventory_sha256": inventory_sha,
            "configuration_sha256": config_sha,
            "integration_sha256": integration_sha,
        }
        preview = GroupOperationPreview(
            operation=GroupOperationKind.REDO,
            group_id=group.id,
            display_name=group.display_name,
            aliases=group.aliases,
            members=members,
            source_set=active_set,
            destination_set=active_set,
            plan_hash=plan_hash,
            approved_members=approved_members,
            unapproved_members=unapproved_members,
            details=details,
        )
        return _RedoPlan(
            preview=preview,
            set_id=active_set,
            group=group,
            members=members,
            state=state,
            integration_path=integration_path,
            integration_existed=integration_existed,
            integration_scrubbed=integration_scrubbed,
            integration_changed=integration_changed,
            integration_members=integration_members,
        )

    def preview_redo(self, group_id: str) -> GroupOperationPreview:
        """Preview clearing approvals and integration membership in active set."""

        with self._lock:
            return self._build_redo_plan(group_id).preview

    def redo_group(
        self, group_id: str, confirmation: GroupOperationConfirmation
    ) -> GroupOperationPreview:
        """Clear group approvals and integration membership, retaining attempts."""

        with self._lock:
            self._require_writable()
            if not isinstance(confirmation, GroupOperationConfirmation):
                raise ValidationFailed(
                    "redo_group requires a GroupOperationConfirmation"
                )
            plan = self._build_redo_plan(group_id)
            preview = plan.preview
            if confirmation.plan_hash != preview.plan_hash:
                raise ConflictError(
                    "confirmation does not match the current group redo preview"
                )
            active_set = plan.set_id
            state = plan.state
            default_state = AssetState()
            new_assets = dict(state.assets)
            state_changed = False
            for member in plan.members:
                if member not in new_assets:
                    continue
                current_state = new_assets[member]
                normalized = AssetState(
                    status=AssetStatus.PENDING,
                    approval=None,
                    review_assignment=current_state.review_assignment,
                    specification_changed=False,
                )
                if normalized == default_state:
                    del new_assets[member]
                    state_changed = True
                elif normalized != current_state:
                    new_assets[member] = normalized
                    state_changed = True
            if state_changed:
                new_state = SetState(
                    set_id=active_set,
                    assets=new_assets,
                    format_version=state.format_version,
                )
            else:
                new_state = state

            state_path = self.store.paths.state_file(active_set)
            events_path = self.store.paths.events
            old_state_bytes = _read_bytes(state_path, "set state")
            old_events_bytes = _read_bytes(events_path, "event log")
            old_integration_bytes = (
                _read_bytes(plan.integration_path, "integration records")
                if plan.integration_existed
                else None
            )
            now = self._now_iso()
            try:
                if state_changed:
                    self.store.save_state(active_set, new_state)
                if plan.integration_changed and plan.integration_scrubbed is not None:
                    atomic_write_text(
                        plan.integration_path,
                        dumps_json(plan.integration_scrubbed),
                    )
                event = Event(
                    id=f"evt-{uuid4().hex}",
                    type="group.redone",
                    timestamp=now,
                    actor=self.actor,
                    payload={
                        "operation": "redo",
                        "set_id": active_set,
                        "source_set": active_set,
                        "destination_set": active_set,
                        "group_id": plan.group.id,
                        "display_name": plan.group.display_name,
                        "aliases": list(plan.group.aliases),
                        "members": list(plan.members),
                        "approved_members": list(preview.approved_members),
                        "unapproved_members": list(preview.unapproved_members),
                        "cleared_approvals": list(preview.approved_members),
                        "integration_membership": list(plan.integration_members),
                        "plan_hash": preview.plan_hash,
                        "inventory_sha256": self.store.inventory_hash(),
                        "configuration_sha256": self.store.config_hash(),
                        "timestamp": now,
                    },
                )
                self.store.append_event(event)
            except BaseException:
                _restore_file(events_path, old_events_bytes)
                if plan.integration_changed:
                    _restore_file(plan.integration_path, old_integration_bytes)
                if state_changed:
                    _restore_file(state_path, old_state_bytes)
                raise
            return preview

    # ---- copy planning / execution -------------------------------------

    def _reserved_attempt_numbers(
        self, set_id: str, asset_id: str, state: SetState
    ) -> set[int]:
        reserved: set[int] = set()
        asset_dir = self.store.paths.asset_attempts_dir(set_id, asset_id)
        if asset_dir.is_dir():
            try:
                entries = list(asset_dir.iterdir())
            except OSError as exc:
                raise IntegrityError(
                    f"cannot inspect attempt directory {asset_dir}: {exc}"
                ) from exc
            for entry in entries:
                name = entry.name
                if _NUMERIC_DIR_RE.fullmatch(name):
                    reserved.add(int(name))
                    continue
                match = _INCOMPLETE_NUMBER_RE.match(name)
                if match:
                    reserved.add(int(match.group(1)))
                    continue
                match = _COPY_STAGE_NUMBER_RE.match(name)
                if match:
                    reserved.add(int(match.group(1)))
        quarantine_dir = (
            self.store.root / "quarantine" / "attempts" / set_id / asset_id
        )
        if quarantine_dir.is_dir() and not quarantine_dir.is_symlink():
            try:
                entries = list(quarantine_dir.iterdir())
            except OSError as exc:
                raise IntegrityError(
                    f"cannot inspect quarantined attempts {quarantine_dir}: {exc}"
                ) from exc
            for entry in entries:
                name = entry.name
                match = _INCOMPLETE_NUMBER_RE.match(name)
                if match:
                    reserved.add(int(match.group(1)))
                    continue
                match = _QUARANTINE_NUMBER_RE.fullmatch(name)
                if match:
                    reserved.add(int(match.group(1)))
        if asset_id in state.assets:
            existing_approval = state.assets[asset_id].approval
            if existing_approval is not None:
                reserved.add(existing_approval.attempt_number)
        return reserved

    def _validate_source_export(
        self, source_set: str, asset_id: str, approval: AssetApproval
    ) -> tuple[Path, str, str, str]:
        pure = PurePosixPath(approval.export_path)
        parts = pure.parts
        if (
            len(parts) != 4
            or parts[0] != "sets"
            or parts[1] != source_set
            or parts[2] != "exports"
        ):
            raise IntegrityError(
                f"approval export path {approval.export_path!r} is not owned by "
                f"source set {source_set!r}"
            )
        suffix = pure.suffix
        filename = pure.name
        if suffix not in _EXPORT_SUFFIXES or filename != f"{asset_id}{suffix}":
            raise IntegrityError(
                f"approval export path {approval.export_path!r} does not match "
                f"asset {asset_id!r}"
            )
        lexical = self.store.root / approval.export_path
        if lexical.is_symlink():
            raise IntegrityError(
                f"source export {approval.export_path!r} must not be a symlink"
            )
        try:
            source_export = safe_join(self.store.root, approval.export_path)
        except IntegrityError as exc:
            raise IntegrityError(
                f"invalid source export path {approval.export_path!r}: {exc}"
            ) from exc
        if source_export.is_symlink() or not source_export.is_file():
            raise IntegrityError(
                f"source export {approval.export_path!r} is missing"
            )
        try:
            digest = sha256_file(source_export)
        except IntegrityError as exc:
            raise IntegrityError(
                f"cannot verify source export {approval.export_path!r}: {exc}"
            ) from exc
        if digest != approval.export_sha256:
            raise IntegrityError(
                f"source export {approval.export_path!r} does not match its "
                "recorded SHA-256"
            )
        return source_export, approval.export_path, filename, suffix

    def _build_copy_item(
        self,
        source_set: str,
        destination_set: str,
        asset_id: str,
        source_state: AssetState,
        destination_state: SetState,
    ) -> _CopyItem:
        approval = source_state.approval
        assert approval is not None
        source_attempt_dir = self.store.paths.attempt_dir(
            source_set, asset_id, approval.attempt_number
        )
        try:
            source_record = validate_completed_attempt_directory(
                source_attempt_dir,
                expected_set_id=source_set,
                expected_asset_id=asset_id,
                expected_attempt_number=approval.attempt_number,
            )
        except IntegrityError as exc:
            raise IntegrityError(
                f"source attempt {approval.attempt_number} for {asset_id!r} in "
                f"set {source_set!r} is invalid: {exc}"
            ) from exc
        if source_record.primary_image.sha256 != approval.master_sha256:
            raise IntegrityError(
                f"source master image for {asset_id!r} in set {source_set!r} "
                "does not match its recorded approval SHA-256"
            )
        (
            source_export_path,
            source_export_relative,
            filename,
            suffix,
        ) = self._validate_source_export(source_set, asset_id, approval)
        destination_export_relative = f"sets/{destination_set}/exports/{filename}"
        destination_export_path = self.store.paths.export_file(
            destination_set, asset_id, suffix
        )
        if destination_export_path.is_symlink():
            raise IntegrityError(
                f"destination export path {destination_export_relative!r} "
                "must not be a symlink"
            )
        reserved = self._reserved_attempt_numbers(
            destination_set, asset_id, destination_state
        )
        destination_number = (max(reserved) if reserved else 0) + 1
        rewritten_specification = _rewrite_json_paths(
            source_record.specification, source_set, destination_set
        )
        rewritten_references = tuple(
            _rewrite_reference(reference, source_set, destination_set)
            for reference in source_record.attached_references
        )
        copied_record = AttemptRecord(
            set_id=destination_set,
            asset_id=asset_id,
            attempt_number=destination_number,
            provider=source_record.provider,
            model=source_record.model,
            started_at=source_record.started_at,
            completed_at=source_record.completed_at,
            elapsed_s=source_record.elapsed_s,
            cost_usd=source_record.cost_usd,
            images=source_record.images,
            specification=rewritten_specification,
            prompt_path=source_record.prompt_path,
            prompt_sha256=source_record.prompt_sha256,
            prompt_unavailable_marker=source_record.prompt_unavailable_marker,
            attached_references=rewritten_references,
            missing_references=source_record.missing_references,
            inventory_sha256=source_record.inventory_sha256,
            warnings=source_record.warnings,
            notes=source_record.notes,
            copied_from={
                "set_id": source_set,
                "asset_id": asset_id,
                "attempt_number": approval.attempt_number,
            },
            completion_marker=source_record.completion_marker,
            format_version=source_record.format_version,
        )
        new_approval = AssetApproval(
            attempt_number=destination_number,
            master_sha256=approval.master_sha256,
            export_path=destination_export_relative,
            export_sha256=approval.export_sha256,
            model=approval.model,
            specification_revision=approval.specification_revision,
            actor=approval.actor,
            timestamp=approval.timestamp,
            reviewer=approval.reviewer,
        )
        new_asset_state = AssetState(
            status=AssetStatus.APPROVED,
            approval=new_approval,
            review_assignment=source_state.review_assignment,
            specification_changed=source_state.specification_changed,
        )
        return _CopyItem(
            asset_id=asset_id,
            source_attempt_number=approval.attempt_number,
            destination_attempt_number=destination_number,
            source_attempt_dir=source_attempt_dir,
            source_record=source_record,
            copied_record=copied_record,
            source_state=source_state,
            source_approval=approval,
            source_export_path=source_export_path,
            source_export_relative=source_export_relative,
            destination_export_path=destination_export_path,
            destination_export_relative=destination_export_relative,
            destination_export_suffix=suffix,
            destination_asset_state=new_asset_state,
        )

    def _build_copy_plan(
        self, group_ref: str, source_set: str
    ) -> _CopyPlan:
        if not isinstance(source_set, str):
            raise ValidationFailed("source_set must be a set ID string")
        validated_source = validate_set_id(source_set)
        config, group, members = self._group_context(group_ref)
        destination_set = config.active_set
        if validated_source == destination_set:
            raise ConflictError(
                "source set must differ from the active destination set"
            )
        if not self.store.paths.set_metadata(validated_source).is_file():
            raise ValidationFailed(f"unknown set {validated_source!r}")
        self.store.load_set_metadata(validated_source)
        self.store.load_set_metadata(destination_set)
        source_state = self.store.load_state(validated_source)
        destination_state = self.store.load_state(destination_set)

        items: list[_CopyItem] = []
        approved_members: list[str] = []
        unapproved_members: list[str] = []
        for asset_id in members:
            asset_state = source_state.asset_state(asset_id)
            if asset_state.approval is None:
                unapproved_members.append(asset_id)
                continue
            items.append(
                self._build_copy_item(
                    validated_source,
                    destination_set,
                    asset_id,
                    asset_state,
                    destination_state,
                )
            )
            approved_members.append(asset_id)

        source_state_sha = sha256_file(
            self.store.paths.state_file(validated_source)
        )
        destination_state_sha = sha256_file(
            self.store.paths.state_file(destination_set)
        )
        inventory_sha = self.store.inventory_hash()
        config_sha = self.store.config_hash()
        copy_scope: list[dict[str, Any]] = []
        for item in items:
            destination_export = item.destination_export_path
            destination_exists = destination_export.exists()
            destination_digest: str | None = None
            if destination_exists:
                if destination_export.is_symlink() or not destination_export.is_file():
                    raise IntegrityError(
                        f"destination export path {destination_export} is not a "
                        "regular file"
                    )
                destination_digest = sha256_file(destination_export)
            copy_scope.append(
                {
                    "asset_id": item.asset_id,
                    "source_set": validated_source,
                    "source_attempt_number": item.source_attempt_number,
                    "source_attempt_sha256": sha256_file(
                        item.source_attempt_dir / "attempt.json"
                    ),
                    "master_sha256": item.source_approval.master_sha256,
                    "export_sha256": item.source_approval.export_sha256,
                    "source_export_path": item.source_export_relative,
                    "destination_set": destination_set,
                    "destination_attempt_number": item.destination_attempt_number,
                    "destination_export_path": item.destination_export_relative,
                    "destination_export_exists": destination_exists,
                    "destination_export_sha256": destination_digest,
                }
            )
        plan_payload = {
            "operation": "copy",
            "group": _group_scope(group),
            "source_set": validated_source,
            "destination_set": destination_set,
            "members": list(members),
            "approved_members": list(approved_members),
            "unapproved_members": list(unapproved_members),
            "copies": copy_scope,
            "source_state_sha256": source_state_sha,
            "destination_state_sha256": destination_state_sha,
            "inventory_sha256": inventory_sha,
            "configuration_sha256": config_sha,
        }
        plan_hash = canonical_hash(plan_payload)
        details = {
            "copied_assets": [
                {
                    "asset_id": item.asset_id,
                    "source_set": validated_source,
                    "source_attempt_number": item.source_attempt_number,
                    "destination_set": destination_set,
                    "destination_attempt_number": item.destination_attempt_number,
                    "master_sha256": item.source_approval.master_sha256,
                    "export_sha256": item.source_approval.export_sha256,
                    "export_path": item.destination_export_relative,
                }
                for item in items
            ],
            "skipped_unapproved": list(unapproved_members),
            "source_state_sha256": source_state_sha,
            "destination_state_sha256": destination_state_sha,
            "inventory_sha256": inventory_sha,
            "configuration_sha256": config_sha,
        }
        preview = GroupOperationPreview(
            operation=GroupOperationKind.COPY,
            group_id=group.id,
            display_name=group.display_name,
            aliases=group.aliases,
            members=members,
            source_set=validated_source,
            destination_set=destination_set,
            plan_hash=plan_hash,
            approved_members=tuple(approved_members),
            unapproved_members=tuple(unapproved_members),
            details=details,
        )
        return _CopyPlan(
            preview=preview,
            source_set=validated_source,
            destination_set=destination_set,
            group=group,
            members=members,
            approved_members=tuple(approved_members),
            unapproved_members=tuple(unapproved_members),
            items=tuple(items),
            source_state=source_state,
            destination_state=destination_state,
        )

    def preview_copy(
        self, group_id: str, source_set: str
    ) -> GroupOperationPreview:
        """Preview copying a group's approved assets into the active set."""

        with self._lock:
            return self._build_copy_plan(group_id, source_set).preview

    def _copy_verified_file(
        self,
        source: Path,
        destination: Path,
        expected_sha256: str,
    ) -> None:
        try:
            data = source.read_bytes()
        except OSError as exc:
            raise IntegrityError(
                f"cannot read source file {source}: {exc}"
            ) from exc
        digest = hashlib.sha256(data).hexdigest()
        if digest != expected_sha256:
            raise IntegrityError(
                f"source file {source} does not match its recorded SHA-256"
            )
        atomic_write_bytes(destination, data)
        try:
            destination_digest = sha256_file(destination)
        except IntegrityError:
            raise
        if destination_digest != expected_sha256:
            raise IntegrityError(
                f"copied file {destination} does not match its recorded SHA-256"
            )

    def copy_group(
        self,
        group_id: str,
        source_set: str,
        confirmation: GroupOperationConfirmation,
    ) -> GroupOperationPreview:
        """Copy approved group assets from source_set into the active set."""

        with self._lock:
            self._require_writable()
            if not isinstance(confirmation, GroupOperationConfirmation):
                raise ValidationFailed(
                    "copy_group requires a GroupOperationConfirmation"
                )
            plan = self._build_copy_plan(group_id, source_set)
            preview = plan.preview
            if confirmation.plan_hash != preview.plan_hash:
                raise ConflictError(
                    "confirmation does not match the current group copy preview"
                )
            destination_set = plan.destination_set
            state_path = self.store.paths.state_file(destination_set)
            events_path = self.store.paths.events
            old_state_bytes = _read_bytes(state_path, "set state")
            old_events_bytes = _read_bytes(events_path, "event log")
            export_backups: dict[Path, bytes | None] = {}
            for item in plan.items:
                target = item.destination_export_path
                if target.exists() or target.is_symlink():
                    if target.is_symlink() or not target.is_file():
                        raise IntegrityError(
                            f"destination export path {target} is not a regular file"
                        )
                    export_backups[target] = _read_bytes(
                        target, "destination export"
                    )
                else:
                    export_backups[target] = None

            staged_dirs: list[tuple[Path, Path]] = []
            staged_exports: list[tuple[Path, Path]] = []
            installed_dirs: list[Path] = []
            created_dirs: list[Path] = []

            def ensure_directory(directory: Path, description: str) -> None:
                if directory.exists():
                    if directory.is_symlink() or not directory.is_dir():
                        raise IntegrityError(
                            f"{description} {directory} is not a directory"
                        )
                    return
                try:
                    directory.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot create {description} {directory}: {exc}"
                    ) from exc
                created_dirs.append(directory)

            def cleanup() -> None:
                _restore_file(events_path, old_events_bytes)
                _restore_file(state_path, old_state_bytes)
                for target, backup in export_backups.items():
                    _restore_file(target, backup)
                for final_dir in reversed(installed_dirs):
                    try:
                        if final_dir.exists():
                            shutil.rmtree(final_dir, ignore_errors=True)
                    except Exception:
                        pass
                for staging, _final in staged_dirs:
                    try:
                        if staging.exists():
                            shutil.rmtree(staging, ignore_errors=True)
                    except Exception:
                        pass
                for staging_export, _target in staged_exports:
                    try:
                        if staging_export.exists() or staging_export.is_symlink():
                            staging_export.unlink(missing_ok=True)
                    except Exception:
                        pass
                for directory in reversed(created_dirs):
                    try:
                        if directory.is_dir():
                            directory.rmdir()
                    except OSError:
                        pass

            try:
                for item in plan.items:
                    asset_dir = self.store.paths.asset_attempts_dir(
                        destination_set, item.asset_id
                    )
                    ensure_directory(asset_dir, "attempts directory")
                    staging_dir = asset_dir / (
                        f".copy-{item.destination_attempt_number:03d}-"
                        f"{uuid4().hex}"
                    )
                    try:
                        staging_dir.mkdir()
                    except OSError as exc:
                        raise IntegrityError(
                            f"cannot create staging directory {staging_dir}: {exc}"
                        ) from exc
                    staged_dirs.append(
                        (
                            staging_dir,
                            self.store.paths.attempt_dir(
                                destination_set,
                                item.asset_id,
                                item.destination_attempt_number,
                            ),
                        )
                    )
                    for image in item.source_record.images:
                        try:
                            source_image = safe_join(
                                item.source_attempt_dir, image.filename
                            )
                        except IntegrityError as exc:
                            raise IntegrityError(
                                f"attempt image {image.filename!r} escapes "
                                f"{item.source_attempt_dir}: {exc}"
                            ) from exc
                        self._copy_verified_file(
                            source_image,
                            staging_dir / image.filename,
                            image.sha256,
                        )
                    if item.source_record.prompt_path is not None:
                        try:
                            source_prompt = safe_join(
                                item.source_attempt_dir,
                                item.source_record.prompt_path,
                            )
                        except IntegrityError as exc:
                            raise IntegrityError(
                                f"attempt prompt escapes {item.source_attempt_dir}: "
                                f"{exc}"
                            ) from exc
                        expected_prompt = item.source_record.prompt_sha256
                        if expected_prompt is None:
                            expected_prompt = sha256_file(source_prompt)
                        self._copy_verified_file(
                            source_prompt,
                            staging_dir / item.source_record.prompt_path,
                            expected_prompt,
                        )
                    try:
                        atomic_write_text(
                            staging_dir / "attempt.json",
                            dumps_json(item.copied_record.to_dict()),
                        )
                    except IntegrityError:
                        raise
                    except OSError as exc:
                        raise IntegrityError(
                            f"cannot write copied attempt metadata: {exc}"
                        ) from exc
                    try:
                        validate_completed_attempt_directory(
                            staging_dir,
                            expected_set_id=destination_set,
                            expected_asset_id=item.asset_id,
                            expected_attempt_number=item.destination_attempt_number,
                        )
                    except IntegrityError as exc:
                        raise IntegrityError(
                            f"copied attempt for {item.asset_id!r} failed hash "
                            f"verification: {exc}"
                        ) from exc

                    destination_export = item.destination_export_path
                    ensure_directory(
                        destination_export.parent, "export directory"
                    )
                    staged_export = destination_export.parent / (
                        f".{destination_export.name}.{uuid4().hex}.copy"
                    )
                    staged_exports.append((staged_export, destination_export))
                    self._copy_verified_file(
                        item.source_export_path,
                        staged_export,
                        item.source_approval.export_sha256,
                    )

                for staging, final in staged_dirs:
                    if final.exists() or final.is_symlink():
                        raise IntegrityError(
                            f"destination attempt directory {final} already exists"
                        )
                for staging, final in staged_dirs:
                    try:
                        os.replace(staging, final)
                    except OSError as exc:
                        raise IntegrityError(
                            f"cannot install copied attempt directory {final}: {exc}"
                        ) from exc
                    installed_dirs.append(final)
                    _fsync_directory(final.parent)
                for staged_export, final in staged_exports:
                    try:
                        os.replace(staged_export, final)
                    except OSError as exc:
                        raise IntegrityError(
                            f"cannot install copied export {final}: {exc}"
                        ) from exc
                    _fsync_directory(final.parent)

                for item in plan.items:
                    try:
                        validate_completed_attempt_directory(
                            self.store.paths.attempt_dir(
                                destination_set,
                                item.asset_id,
                                item.destination_attempt_number,
                            ),
                            expected_set_id=destination_set,
                            expected_asset_id=item.asset_id,
                            expected_attempt_number=item.destination_attempt_number,
                        )
                    except IntegrityError as exc:
                        raise IntegrityError(
                            f"installed attempt for {item.asset_id!r} failed "
                            f"verification: {exc}"
                        ) from exc
                    final_export_sha = sha256_file(item.destination_export_path)
                    if final_export_sha != item.source_approval.export_sha256:
                        raise IntegrityError(
                            f"installed export for {item.asset_id!r} does not "
                            "match its recorded SHA-256"
                        )

                if plan.items:
                    assets = dict(plan.destination_state.assets)
                    for item in plan.items:
                        assets[item.asset_id] = item.destination_asset_state
                    new_state = SetState(
                        set_id=destination_set,
                        assets=assets,
                        format_version=plan.destination_state.format_version,
                    )
                    self.store.save_state(destination_set, new_state)

                now = self._now_iso()
                event_payload = {
                    "operation": "copy",
                    "group_id": plan.group.id,
                    "display_name": plan.group.display_name,
                    "aliases": list(plan.group.aliases),
                    "source_set": plan.source_set,
                    "destination_set": destination_set,
                    "members": list(plan.members),
                    "approved_members": list(plan.approved_members),
                    "unapproved_members": list(plan.unapproved_members),
                    "copied_attempts": [
                        {
                            "asset_id": item.asset_id,
                            "source_set": plan.source_set,
                            "source_attempt_number": item.source_attempt_number,
                            "destination_set": destination_set,
                            "destination_attempt_number": (
                                item.destination_attempt_number
                            ),
                            "master_sha256": item.source_approval.master_sha256,
                            "export_path": item.destination_export_relative,
                            "export_sha256": item.source_approval.export_sha256,
                        }
                        for item in plan.items
                    ],
                    "plan_hash": preview.plan_hash,
                    "inventory_sha256": self.store.inventory_hash(),
                    "configuration_sha256": self.store.config_hash(),
                    "timestamp": now,
                }
                event = Event(
                    id=f"evt-{uuid4().hex}",
                    type="group.copied",
                    timestamp=now,
                    actor=self.actor,
                    payload=event_payload,
                )
                self.store.append_event(event)
            except BaseException:
                cleanup()
                raise
            return preview
