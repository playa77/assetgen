"""Previewed generic folder export with additive and mirror modes."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from assetgen.domain.approval import Approval
from assetgen.domain.errors import (
    ConflictError,
    IntegrityError,
    SyncConflict,
    ValidationFailed,
)
from assetgen.domain.models import AssetDefinition, validate_asset_id, validate_destination
from assetgen.domain.project import Event, utc_now, validate_set_id
from assetgen.formats.jsonio import dumps_json, read_json
from assetgen.integrations.base import (
    SyncAction,
    SyncActionKind,
    SyncConflictDetail,
    SyncConfirmation,
    SyncPlan,
    SyncReport,
    TargetLink,
    TargetTransaction,
    resolve_target_path,
    restore_file_bytes,
)
from assetgen.integrations.targets import target_fingerprint
from assetgen.project.atomic import atomic_write_text, safe_join
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore

GENERIC_FOLDER_ADAPTER_ID = "folder-export"
INTEGRATION_FORMAT_VERSION = 1
MANIFEST_FILENAME = "manifest.txt"

_SHA256_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class ZipExportEntry:
    """One approved image included in a zip export."""

    asset_id: str
    destination: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class ZipExportResult:
    """Summary of a completed zip export and its plain-text manifest."""

    set_id: str
    zip_path: Path
    manifest_name: str
    entries: tuple[ZipExportEntry, ...]
    missing_approvals: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _ApprovedExport:
    asset: AssetDefinition
    approval: Approval
    export_relative: str
    export_path: Path
    sha256: str


def _require_key(name: Any, value: object) -> str:
    if not isinstance(value, str):
        raise ValidationFailed(f"{name} must be a string")
    if value.strip() == "":
        raise ValidationFailed(f"{name} must not be empty")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValidationFailed(f"{name} must not contain control characters")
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


class GenericFolderExporter:
    """Export approved runtime images to a chosen folder or zip archive."""

    def __init__(
        self,
        store: ProjectStore,
        *,
        adapter_id: str = GENERIC_FOLDER_ADAPTER_ID,
    ) -> None:
        if not isinstance(store, ProjectStore):
            raise ValidationFailed("GenericFolderExporter requires a ProjectStore")
        self.store = store
        self.adapter_id = _require_key("adapter_id", adapter_id)

    # ---- validation / lookup helpers -----------------------------------

    def _require_writable(self) -> None:
        if not self.store.writable:
            raise ConflictError("project is open read-only")

    def _require_set(self, set_id: str) -> str:
        validated = validate_set_id(set_id)
        if not self.store.paths.set_metadata(validated).is_file():
            raise ValidationFailed(f"unknown set {validated!r}")
        return validated

    def _resolve_target(self, target: TargetLink | Path | str) -> TargetLink:
        if isinstance(target, TargetLink):
            link = target
        elif isinstance(target, (str, Path)):
            try:
                root = Path(target).expanduser()
            except TypeError as exc:
                raise ValidationFailed(
                    "target must be a TargetLink or absolute folder path"
                ) from exc
            if not root.is_absolute():
                raise ValidationFailed(
                    "target must be a TargetLink or absolute folder path"
                )
            link = TargetLink(
                project_uuid=self.store.load_config().project_uuid,
                adapter_id=self.adapter_id,
                root=root,
                fingerprint=target_fingerprint(root),
            )
        else:
            raise ValidationFailed(
                "target must be a TargetLink or absolute folder path"
            )
        try:
            resolved = link.root.expanduser().resolve(strict=False)
        except OSError as exc:
            raise SyncConflict(
                f"cannot resolve target root {link.root}: {exc}"
            ) from exc
        if not resolved.is_dir():
            raise ValidationFailed(
                f"target root {link.root} is not an existing directory"
            )
        return link

    def _approved_exports(
        self, set_id: str
    ) -> tuple[tuple[_ApprovedExport, ...], tuple[str, ...]]:
        assets = InventoryService(self.store).assets()
        state = self.store.load_state(set_id)
        approved: list[_ApprovedExport] = []
        missing: list[str] = []
        for asset in assets:
            asset_state = state.asset_state(asset.id)
            if asset_state.approval is None:
                missing.append(asset.id)
                continue
            approval = Approval.from_asset_approval(
                set_id, asset.id, asset_state.approval
            )
            suffix = f".{asset.output.format.value}"
            expected_path = f"sets/{set_id}/exports/{asset.id}{suffix}"
            if approval.export_path != expected_path:
                raise IntegrityError(
                    f"approval export path {approval.export_path!r} for "
                    f"{asset.id!r} does not match {expected_path!r}"
                )
            lexical = self.store.root / approval.export_path
            if lexical.is_symlink():
                raise IntegrityError(
                    f"approved export {approval.export_path!r} must not be a symlink"
                )
            try:
                export_path = safe_join(self.store.root, approval.export_path)
            except IntegrityError as exc:
                raise IntegrityError(
                    f"invalid approved export path {approval.export_path!r}: {exc}"
                ) from exc
            if export_path.is_symlink() or not export_path.is_file():
                raise IntegrityError(
                    f"approved export {approval.export_path!r} is missing"
                )
            try:
                data = export_path.read_bytes()
            except OSError as exc:
                raise IntegrityError(
                    f"cannot read approved export {approval.export_path!r}: {exc}"
                ) from exc
            digest = hashlib.sha256(data).hexdigest()
            if digest != approval.export_sha256:
                raise IntegrityError(
                    f"approved export {approval.export_path!r} does not match "
                    "its recorded SHA-256"
                )
            approved.append(
                _ApprovedExport(
                    asset=asset,
                    approval=approval,
                    export_relative=approval.export_path,
                    export_path=export_path,
                    sha256=digest,
                )
            )
        return tuple(approved), tuple(missing)

    # ---- integration record persistence --------------------------------

    def _read_integration(self, set_id: str) -> dict[str, Any]:
        path = self.store.paths.integration_file(set_id)
        if path.is_symlink():
            raise IntegrityError(
                f"integration records {path} must not be a symlink"
            )
        if not path.exists():
            return {"format_version": INTEGRATION_FORMAT_VERSION, "targets": {}}
        if not path.is_file():
            raise IntegrityError(f"integration records {path} is not a file")
        raw = read_json(path)
        if not isinstance(raw, dict):
            raise IntegrityError(
                f"integration records {path} must contain a JSON object"
            )
        if "targets" in raw and not isinstance(raw["targets"], Mapping):
            raise IntegrityError(
                f"integration records {path} targets must be a JSON object"
            )
        return raw

    def _target_record(
        self, raw: Mapping[str, Any], fingerprint: str
    ) -> tuple[Mapping[str, Any] | None, dict[str, Mapping[str, Any]]]:
        targets = raw.get("targets", {})
        if not isinstance(targets, Mapping):
            raise IntegrityError("integration targets must be a JSON object")
        record = targets.get(fingerprint)
        if record is None:
            return None, {}
        if not isinstance(record, Mapping):
            raise IntegrityError(
                f"integration target record {fingerprint!r} must be a JSON object"
            )
        files_raw = record.get("files", {})
        if not isinstance(files_raw, Mapping):
            raise IntegrityError(
                f"integration target record {fingerprint!r} files must be an object"
            )
        files: dict[str, Mapping[str, Any]] = {}
        for destination, entry in files_raw.items():
            if not isinstance(destination, str):
                raise IntegrityError(
                    f"integration target record {fingerprint!r} has a non-string "
                    "destination"
                )
            try:
                validate_destination(destination)
            except ValidationFailed as exc:
                raise IntegrityError(
                    f"integration record destination {destination!r} is invalid"
                ) from exc
            if not isinstance(entry, Mapping):
                raise IntegrityError(
                    f"integration record for {destination!r} must be an object"
                )
            digest = entry.get("sha256")
            if not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
                raise IntegrityError(
                    f"integration record for {destination!r} has an invalid hash"
                )
            asset_id = entry.get("asset_id")
            if asset_id is not None:
                try:
                    validate_asset_id(asset_id)
                except ValidationFailed as exc:
                    raise IntegrityError(
                        f"integration record for {destination!r} has an invalid "
                        "asset ID"
                    ) from exc
            files[destination] = entry
        return record, files

    # ---- preview / apply ------------------------------------------------

    def preview(
        self,
        set_id: str,
        target: TargetLink | Path | str,
        mirror: bool = False,
    ) -> SyncPlan:
        """Compute a complete preview without reading or writing outside target."""

        if not isinstance(mirror, bool):
            raise ValidationFailed("mirror must be a boolean")
        validated_set = self._require_set(set_id)
        link = self._resolve_target(target)
        approved, missing = self._approved_exports(validated_set)
        raw = self._read_integration(validated_set)
        target_record, recorded_files = self._target_record(
            raw, link.fingerprint
        )
        target_validated = target_record is not None
        if mirror and not target_validated:
            raise SyncConflict(
                f"mirror deletion is unavailable for target "
                f"{link.fingerprint!r} until that target has been validated by "
                "a completed export"
            )

        actions: list[SyncAction] = []
        conflicts: list[SyncConflictDetail] = []
        approved_destinations: set[str] = set()
        for item in approved:
            destination = str(item.asset.output.destination)
            approved_destinations.add(destination)
            resolved = resolve_target_path(link.root, destination)
            try:
                info = resolved.lstat()
            except FileNotFoundError:
                info = None
            except OSError as exc:
                raise SyncConflict(
                    f"cannot inspect target path {destination!r}: {exc}"
                ) from exc
            recorded_entry = recorded_files.get(destination)
            recorded_sha = (
                recorded_entry.get("sha256")
                if recorded_entry is not None
                else None
            )
            if info is not None:
                if stat.S_ISLNK(info.st_mode):
                    raise SyncConflict(
                        f"target path {destination!r} is a symlink"
                    )
                if not stat.S_ISREG(info.st_mode):
                    conflicts.append(
                        SyncConflictDetail(
                            destination=destination,
                            reason="target path exists and is not a regular file",
                            expected_sha256=recorded_sha,
                            asset_id=item.asset.id,
                        )
                    )
                    continue
                try:
                    current_bytes = resolved.read_bytes()
                except OSError as exc:
                    raise SyncConflict(
                        f"cannot read target file {destination!r}: {exc}"
                    ) from exc
                current_sha = hashlib.sha256(current_bytes).hexdigest()
                if recorded_sha is not None and current_sha != recorded_sha:
                    conflicts.append(
                        SyncConflictDetail(
                            destination=destination,
                            reason=(
                                "target file hash differs from the last "
                                "synchronized hash"
                            ),
                            expected_sha256=recorded_sha,
                            actual_sha256=current_sha,
                            asset_id=item.asset.id,
                        )
                    )
                    continue
                if current_sha == item.sha256:
                    actions.append(
                        SyncAction(
                            SyncActionKind.RETAIN,
                            destination,
                            asset_id=item.asset.id,
                            source_path=item.export_relative,
                            source_sha256=item.sha256,
                            expected_target_sha256=current_sha,
                            target_sha256=current_sha,
                        )
                    )
                else:
                    actions.append(
                        SyncAction(
                            SyncActionKind.UPDATE,
                            destination,
                            asset_id=item.asset.id,
                            source_path=item.export_relative,
                            source_sha256=item.sha256,
                            expected_target_sha256=current_sha,
                            target_sha256=item.sha256,
                        )
                    )
            else:
                actions.append(
                    SyncAction(
                        SyncActionKind.CREATE,
                        destination,
                        asset_id=item.asset.id,
                        source_path=item.export_relative,
                        source_sha256=item.sha256,
                        expected_target_sha256=None,
                        target_sha256=item.sha256,
                    )
                )

        if mirror:
            for destination in sorted(recorded_files):
                if destination in approved_destinations:
                    continue
                entry = recorded_files[destination]
                recorded_sha = str(entry["sha256"])
                raw_asset_id = entry.get("asset_id")
                asset_id = (
                    raw_asset_id if isinstance(raw_asset_id, str) else None
                )
                resolved = resolve_target_path(link.root, destination)
                try:
                    info = resolved.lstat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise SyncConflict(
                        f"cannot inspect target path {destination!r}: {exc}"
                    ) from exc
                if stat.S_ISLNK(info.st_mode):
                    raise SyncConflict(
                        f"target path {destination!r} is a symlink"
                    )
                if not stat.S_ISREG(info.st_mode):
                    conflicts.append(
                        SyncConflictDetail(
                            destination=destination,
                            reason=(
                                "tracked target path is not a regular file"
                            ),
                            expected_sha256=recorded_sha,
                            asset_id=asset_id,
                        )
                    )
                    continue
                try:
                    current_bytes = resolved.read_bytes()
                except OSError as exc:
                    raise SyncConflict(
                        f"cannot read target file {destination!r}: {exc}"
                    ) from exc
                current_sha = hashlib.sha256(current_bytes).hexdigest()
                if current_sha != recorded_sha:
                    conflicts.append(
                        SyncConflictDetail(
                            destination=destination,
                            reason=(
                                "tracked target file hash differs from the last "
                                "synchronized hash"
                            ),
                            expected_sha256=recorded_sha,
                            actual_sha256=current_sha,
                            asset_id=asset_id,
                        )
                    )
                    continue
                actions.append(
                    SyncAction(
                        SyncActionKind.DELETE,
                        destination,
                        asset_id=asset_id,
                        expected_target_sha256=recorded_sha,
                        target_sha256=None,
                    )
                )

        return SyncPlan(
            set_id=validated_set,
            target=link,
            mirror=mirror,
            actions=tuple(actions),
            conflicts=tuple(conflicts),
            missing_approvals=missing,
            target_validated=target_validated,
        )

    def _updated_integration(
        self,
        raw: Mapping[str, Any],
        link: TargetLink,
        plan: SyncPlan,
        timestamp: str,
    ) -> dict[str, Any]:
        updated: dict[str, Any] = dict(raw)
        targets_raw = updated.get("targets", {})
        if not isinstance(targets_raw, Mapping):
            raise IntegrityError("integration targets must be a JSON object")
        targets: dict[str, Any] = dict(targets_raw)
        existing = targets.get(link.fingerprint)
        record: dict[str, Any] = (
            dict(existing) if isinstance(existing, Mapping) else {}
        )
        files_raw = record.get("files", {})
        files: dict[str, Any] = (
            dict(files_raw) if isinstance(files_raw, Mapping) else {}
        )
        for action in plan.actions:
            if action.kind is SyncActionKind.DELETE:
                files.pop(action.destination, None)
                continue
            if action.target_sha256 is None:
                raise IntegrityError(
                    f"planned action for {action.destination!r} has no target hash"
                )
            files[action.destination] = {
                "asset_id": action.asset_id,
                "sha256": action.target_sha256,
                "source_export_path": action.source_path,
                "source_export_sha256": action.source_sha256,
                "synced_at": timestamp,
            }
        record["adapter_id"] = link.adapter_id
        record["files"] = {
            destination: files[destination]
            for destination in sorted(files)
        }
        record["last_sync_at"] = timestamp
        record["last_plan_hash"] = plan.plan_hash
        targets[link.fingerprint] = record
        updated.setdefault("format_version", INTEGRATION_FORMAT_VERSION)
        updated["targets"] = {
            fingerprint: targets[fingerprint]
            for fingerprint in sorted(targets)
        }
        return updated

    def apply(
        self, plan: SyncPlan, confirmation: SyncConfirmation
    ) -> SyncReport:
        """Apply a matching confirmed plan with hash checks and full rollback."""

        if not isinstance(plan, SyncPlan):
            raise ValidationFailed("apply requires a SyncPlan")
        if not isinstance(confirmation, SyncConfirmation):
            raise ValidationFailed("apply requires a SyncConfirmation")
        self._require_writable()
        if confirmation.plan_hash != plan.plan_hash:
            raise ConflictError(
                "confirmation does not match the synchronization plan"
            )
        if plan.conflicts:
            raise SyncConflict(
                "synchronization plan has external conflicts: "
                + "; ".join(str(conflict) for conflict in plan.conflicts)
            )
        if plan.deletions and not confirmation.allow_deletions:
            raise ValidationFailed(
                "synchronization plan includes deletions; confirmation must "
                "allow deletions"
            )
        if confirmation.allow_deletions and not plan.mirror:
            raise ValidationFailed(
                "deletions were not enabled in this synchronization plan"
            )

        validated_set = self._require_set(plan.set_id)
        link = plan.target
        if not isinstance(link, TargetLink):
            raise ValidationFailed("plan target must be a TargetLink")

        fresh = self.preview(validated_set, link, mirror=plan.mirror)
        if fresh.conflicts:
            raise SyncConflict(
                "synchronization conflict detected: "
                + "; ".join(str(conflict) for conflict in fresh.conflicts)
            )
        if fresh.plan_hash != plan.plan_hash:
            raise ConflictError(
                "synchronization plan is stale; preview again before applying"
            )

        source_payloads: dict[str, bytes] = {}
        for action in plan.actions:
            if action.kind in (
                SyncActionKind.CREATE,
                SyncActionKind.UPDATE,
            ):
                if action.source_path is None or action.source_sha256 is None:
                    raise IntegrityError(
                        f"planned action for {action.destination!r} has no "
                        "source export"
                    )
                lexical = self.store.root / action.source_path
                if lexical.is_symlink():
                    raise IntegrityError(
                        f"source export {action.source_path!r} must not be a symlink"
                    )
                try:
                    source_path = safe_join(self.store.root, action.source_path)
                except IntegrityError as exc:
                    raise IntegrityError(
                        f"invalid source export {action.source_path!r}: {exc}"
                    ) from exc
                if source_path.is_symlink() or not source_path.is_file():
                    raise IntegrityError(
                        f"source export {action.source_path!r} is missing"
                    )
                try:
                    data = source_path.read_bytes()
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot read source export {action.source_path!r}: {exc}"
                    ) from exc
                digest = hashlib.sha256(data).hexdigest()
                if digest != action.source_sha256:
                    raise IntegrityError(
                        f"source export {action.source_path!r} changed after preview"
                    )
                if digest != action.target_sha256:
                    raise IntegrityError(
                        f"source export {action.source_path!r} does not match the "
                        "planned target hash"
                    )
                source_payloads[action.destination] = data

        tx = TargetTransaction(link.root)
        integration_path = self.store.paths.integration_file(validated_set)
        events_path = self.store.paths.events
        old_integration: bytes | None = None
        old_events: bytes | None = None
        project_changed = False
        try:
            for action in plan.actions:
                if action.kind in (
                    SyncActionKind.CREATE,
                    SyncActionKind.UPDATE,
                ):
                    tx.add_write(
                        action.destination,
                        source_payloads[action.destination],
                        expected_sha256=action.expected_target_sha256,
                    )
                elif action.kind is SyncActionKind.DELETE:
                    if action.expected_target_sha256 is None:
                        raise IntegrityError(
                            f"deletion for {action.destination!r} has no hash "
                            "precondition"
                        )
                    tx.add_delete(
                        action.destination,
                        expected_sha256=action.expected_target_sha256,
                    )
            tx.commit()

            if integration_path.is_symlink():
                raise IntegrityError(
                    f"integration records {integration_path} must not be a symlink"
                )
            if integration_path.is_file():
                try:
                    old_integration = integration_path.read_bytes()
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot read integration records {integration_path}: {exc}"
                    ) from exc
            elif integration_path.exists():
                raise IntegrityError(
                    f"integration records {integration_path} is not a file"
                )
            try:
                old_events = events_path.read_bytes()
            except OSError as exc:
                raise IntegrityError(
                    f"cannot read event log {events_path}: {exc}"
                ) from exc

            now = utc_now()
            raw = self._read_integration(validated_set)
            new_integration = self._updated_integration(raw, link, plan, now)
            project_changed = True
            atomic_write_text(integration_path, dumps_json(new_integration))
            event = Event(
                id=f"evt-{uuid4().hex}",
                type="export.synced",
                timestamp=now,
                payload={
                    "set_id": validated_set,
                    "adapter_id": link.adapter_id,
                    "target_fingerprint": link.fingerprint,
                    "plan_hash": plan.plan_hash,
                    "mirror": plan.mirror,
                    "actions": [
                        action.to_dict() for action in plan.actions
                    ],
                    "missing_approvals": list(plan.missing_approvals),
                    "conflicts": [],
                    "created": [
                        action.destination for action in plan.creates
                    ],
                    "updated": [
                        action.destination for action in plan.updates
                    ],
                    "retained": [
                        action.destination for action in plan.retains
                    ],
                    "deleted": [
                        action.destination for action in plan.deletions
                    ],
                    "timestamp": now,
                },
            )
            self.store.append_event(event)
            return SyncReport(
                set_id=validated_set,
                adapter_id=link.adapter_id,
                target_fingerprint=link.fingerprint,
                plan_hash=plan.plan_hash,
                actions=plan.actions,
                mirror=plan.mirror,
                missing_approvals=plan.missing_approvals,
                conflicts=(),
                target_validated=True,
                timestamp=now,
            )
        except BaseException:
            if project_changed:
                restore_file_bytes(events_path, old_events)
                restore_file_bytes(integration_path, old_integration)
            tx.rollback()
            raise
        finally:
            tx.close()

    # ---- zip export -----------------------------------------------------

    def _manifest_text(
        self, set_id: str, entries: tuple[ZipExportEntry, ...]
    ) -> str:
        lines = [
            "# AssetGen export manifest",
            "format_version=1",
            f"set_id={set_id}",
            f"entries={len(entries)}",
            "sha256\tbytes\tdestination\tasset_id",
        ]
        for entry in entries:
            lines.append(
                f"{entry.sha256}\t{entry.size}\t{entry.destination}\t"
                f"{entry.asset_id}"
            )
        return "\n".join(lines) + "\n"

    def export_zip(
        self, set_id: str, zip_path: Path | str
    ) -> ZipExportResult:
        """Write approved exports plus a plain-text hashed manifest to a zip."""

        validated_set = self._require_set(set_id)
        if not isinstance(zip_path, (str, Path)) or str(zip_path) == "":
            raise ValidationFailed("zip_path must be a non-empty path")
        target_path = Path(zip_path)
        if target_path.is_symlink():
            raise IntegrityError(f"zip output path {target_path} must not be a symlink")
        if target_path.exists() and not target_path.is_file():
            raise IntegrityError(
                f"zip output path {target_path} is not a regular file"
            )
        approved, missing = self._approved_exports(validated_set)
        zip_entries: list[ZipExportEntry] = []
        payloads: list[tuple[str, bytes]] = []
        seen_destinations: set[str] = set()
        for item in approved:
            destination = str(item.asset.output.destination)
            if destination == MANIFEST_FILENAME:
                raise IntegrityError(
                    "export destination collides with the zip manifest name"
                )
            if destination in seen_destinations:
                raise IntegrityError(
                    f"duplicate zip export destination {destination!r}"
                )
            seen_destinations.add(destination)
            try:
                data = item.export_path.read_bytes()
            except OSError as exc:
                raise IntegrityError(
                    f"cannot read approved export {item.export_relative!r}: {exc}"
                ) from exc
            digest = hashlib.sha256(data).hexdigest()
            if digest != item.approval.export_sha256:
                raise IntegrityError(
                    f"approved export {item.export_relative!r} changed while "
                    "building the zip"
                )
            payloads.append((destination, data))
            zip_entries.append(
                ZipExportEntry(
                    asset_id=item.asset.id,
                    destination=destination,
                    sha256=digest,
                    size=len(data),
                )
            )
        entries_tuple = tuple(zip_entries)
        manifest = self._manifest_text(validated_set, entries_tuple)
        manifest_bytes = manifest.encode("utf-8")

        parent = target_path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise IntegrityError(
                f"cannot create zip output directory {parent}: {exc}"
            ) from exc
        try:
            fd, temporary_name = tempfile.mkstemp(
                prefix=f".{target_path.name}.",
                suffix=".zip.tmp",
                dir=str(parent),
            )
        except OSError as exc:
            raise IntegrityError(
                f"cannot create temporary zip file next to {target_path}: {exc}"
            ) from exc
        os.close(fd)
        temporary: Path | None = Path(temporary_name)
        try:
            with zipfile.ZipFile(
                temporary, "w", compression=zipfile.ZIP_DEFLATED
            ) as archive:
                for destination, data in payloads:
                    info = zipfile.ZipInfo(
                        filename=destination,
                        date_time=(1980, 1, 1, 0, 0, 0),
                    )
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = (0o100644 & 0xFFFF) << 16
                    archive.writestr(info, data)
                manifest_info = zipfile.ZipInfo(
                    filename=MANIFEST_FILENAME,
                    date_time=(1980, 1, 1, 0, 0, 0),
                )
                manifest_info.compress_type = zipfile.ZIP_DEFLATED
                manifest_info.external_attr = (0o100644 & 0xFFFF) << 16
                archive.writestr(manifest_info, manifest_bytes)

            with zipfile.ZipFile(temporary, "r") as archive:
                expected_names = [
                    destination for destination, _data in payloads
                ] + [MANIFEST_FILENAME]
                if archive.namelist() != expected_names:
                    raise IntegrityError(
                        "zip archive entries do not match the export plan"
                    )
                bad_entry = archive.testzip()
                if bad_entry is not None:
                    raise IntegrityError(
                        f"zip archive entry {bad_entry!r} failed CRC verification"
                    )
                for (destination, data), entry in zip(payloads, entries_tuple):
                    archived = archive.read(destination)
                    if archived != data:
                        raise IntegrityError(
                            f"zip entry {destination!r} bytes do not match the "
                            "approved export"
                        )
                    if hashlib.sha256(archived).hexdigest() != entry.sha256:
                        raise IntegrityError(
                            f"zip entry {destination!r} does not match its "
                            "manifest hash"
                        )
                if archive.read(MANIFEST_FILENAME) != manifest_bytes:
                    raise IntegrityError(
                        "zip manifest bytes failed verification"
                    )
            fd = -1
            try:
                fd = os.open(temporary, os.O_RDONLY)
                os.fsync(fd)
            except OSError:
                pass
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            try:
                os.replace(temporary, target_path)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot atomically install zip export {target_path}: {exc}"
                ) from exc
            temporary = None
            _fsync_directory(parent)
        except BaseException as exc:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            if isinstance(exc, OSError):
                raise IntegrityError(
                    f"cannot write zip export {target_path}: {exc}"
                ) from exc
            raise
        return ZipExportResult(
            set_id=validated_set,
            zip_path=target_path,
            manifest_name=MANIFEST_FILENAME,
            entries=entries_tuple,
            missing_approvals=missing,
        )
