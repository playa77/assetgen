"""Previewed Exit Wound repository synchronization with atomic rollback."""

from __future__ import annotations

import copy
import hashlib
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from assetgen.domain.errors import (
    AssetGenError,
    ConflictError,
    IntegrityError,
    SyncConflict,
    ValidationFailed,
)
from assetgen.domain.models import (
    AssetDefinition,
    validate_asset_id,
    validate_destination,
)
from assetgen.domain.project import AssetApproval, Event, utc_now, validate_set_id
from assetgen.formats.jsonio import dumps_json, loads_json, read_json
from assetgen.generation.service import AttemptRecorder
from assetgen.importers.exitwound.rules import ExitWoundRules, MODEL_RELATIVE_PATH
from assetgen.importers.exitwound.state import ADAPTER_ID, REGISTERS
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
from assetgen.media.figures import figure_rows
from assetgen.media.images import read_image_info
from assetgen.project.atomic import atomic_write_text, safe_join, sha256_file
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore

from .sprites import (
    _character_for_asset_id,
    load_captured_rules,
    sprite_reaches_floor,
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_KIND_NAMES = {
    "reference": "REFERENCE",
    "sprite": "SPRITE",
    "background": "BACKGROUND",
    "call": "CALL",
    "cg": "CG",
    "map": "MAP",
    "ui": "UI",
    "icon": "ICON",
}
_MEDIA_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


@dataclass(frozen=True, slots=True)
class _RegisterSnapshot:
    rel: str
    key: str
    entries: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class _PreparedAsset:
    asset: AssetDefinition
    approval: AssetApproval
    export_relative: str
    export_path: Path
    export_bytes: bytes
    export_sha256: str
    export_info: Any
    source_project_relative: str
    source_bytes: bytes
    source_sha256: str
    source_target: str
    figure: dict[str, int] | None


@dataclass(frozen=True, slots=True)
class _PlanBundle:
    plan: SyncPlan
    payloads: Mapping[str, bytes]
    roles: Mapping[str, str]
    figures: Mapping[str, dict[str, int]]
    register_snapshots: Mapping[str, dict[str, Any]]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def _copy_json(value: Any) -> Any:
    return copy.deepcopy(value)


def _register_key_map() -> dict[str, str]:
    return {rel: key for rel, key in REGISTERS}


def _parse_register_snapshots(
    raw_registers: Any,
) -> dict[str, _RegisterSnapshot]:
    if not isinstance(raw_registers, Mapping):
        raise IntegrityError(
            "Exit Wound integration record registers must be a JSON object"
        )
    snapshots: dict[str, _RegisterSnapshot] = {}
    for rel, key in REGISTERS:
        raw = raw_registers.get(rel)
        if not isinstance(raw, Mapping):
            raise IntegrityError(
                f"Exit Wound integration record is missing register snapshot {rel!r}"
            )
        snapshot_key = raw.get("key", key)
        if snapshot_key != key:
            raise IntegrityError(
                f"register snapshot {rel!r} has key {snapshot_key!r}; expected {key!r}"
            )
        entries_raw = raw.get("entries")
        if not isinstance(entries_raw, list):
            raise IntegrityError(
                f"register snapshot {rel!r} entries must be a JSON array"
            )
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, entry in enumerate(entries_raw):
            if not isinstance(entry, Mapping):
                raise IntegrityError(
                    f"register snapshot {rel!r} entry {index} must be an object"
                )
            copied = _copy_json(dict(entry))
            identifier = copied.get(key)
            if not isinstance(identifier, str) or identifier == "":
                raise IntegrityError(
                    f"register snapshot {rel!r} entry {index} has no valid {key!r}"
                )
            if identifier in seen:
                raise IntegrityError(
                    f"register snapshot {rel!r} repeats {identifier!r}"
                )
            seen.add(identifier)
            entries.append(copied)
        snapshots[rel] = _RegisterSnapshot(
            rel=rel, key=key, entries=tuple(entries)
        )
    return snapshots


def _parse_target_record(
    raw_integration: Mapping[str, Any], fingerprint: str
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    targets_raw = raw_integration.get("targets", {})
    if not isinstance(targets_raw, Mapping):
        raise IntegrityError(
            "Exit Wound integration record targets must be a JSON object"
        )
    record = targets_raw.get(fingerprint)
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
    files: dict[str, dict[str, Any]] = {}
    for destination, entry in files_raw.items():
        if not isinstance(destination, str):
            raise IntegrityError(
                f"integration target record {fingerprint!r} has a non-string destination"
            )
        try:
            validate_destination(destination)
        except ValidationFailed as exc:
            raise IntegrityError(
                f"integration target record destination {destination!r} is invalid"
            ) from exc
        if not isinstance(entry, Mapping):
            raise IntegrityError(
                f"integration target record for {destination!r} must be an object"
            )
        digest = entry.get("sha256")
        if not _is_sha256(digest):
            raise IntegrityError(
                f"integration target record for {destination!r} has an invalid hash"
            )
        asset_id = entry.get("asset_id")
        if asset_id is not None:
            try:
                validate_asset_id(asset_id)
            except ValidationFailed as exc:
                raise IntegrityError(
                    f"integration target record for {destination!r} has an invalid asset ID"
                ) from exc
        files[destination] = _copy_json(dict(entry))
    return _copy_json(dict(record)), files


def _captured_entry(
    snapshot: _RegisterSnapshot, asset_id: str
) -> dict[str, Any] | None:
    for entry in snapshot.entries:
        if entry.get(snapshot.key) == asset_id:
            return entry
    return None


class ExitWoundSynchronizer:
    """Preview and apply one asset set's files and registers to a checkout."""

    def __init__(self, store: ProjectStore) -> None:
        if not isinstance(store, ProjectStore):
            raise ValidationFailed(
                "ExitWoundSynchronizer requires a ProjectStore"
            )
        self.store = store
        self._inventory = InventoryService(store)

    # ---- target and project helpers ------------------------------------

    def _require_writable(self) -> None:
        if not self.store.writable:
            raise ConflictError("project is open read-only")

    def _require_set(self, set_id: str) -> str:
        validated = validate_set_id(set_id)
        if not self.store.paths.set_metadata(validated).is_file():
            raise ValidationFailed(f"unknown set {validated!r}")
        return validated

    def _resolve_target(self, target: Any, project_uuid: str) -> TargetLink:
        if isinstance(target, TargetLink):
            link = target
            if link.project_uuid != project_uuid:
                raise ValidationFailed(
                    "target link belongs to a different project"
                )
            if link.adapter_id != ADAPTER_ID:
                raise ValidationFailed(
                    f"target link adapter {link.adapter_id!r} is not "
                    f"{ADAPTER_ID!r}"
                )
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
                project_uuid=project_uuid,
                adapter_id=ADAPTER_ID,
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
        if link.fingerprint != target_fingerprint(link.root):
            raise ValidationFailed(
                "target link fingerprint does not match its target root"
            )
        return link

    def _read_integration(self, set_id: str) -> dict[str, Any]:
        path = self.store.paths.integration_file(set_id)
        if path.is_symlink():
            raise IntegrityError(
                f"Exit Wound integration record {path} must not be a symlink"
            )
        if not path.exists():
            raise ValidationFailed(
                f"set {set_id!r} has no Exit Wound integration record; "
                "import an Exit Wound project first"
            )
        if not path.is_file():
            raise IntegrityError(
                f"Exit Wound integration record {path} is not a regular file"
            )
        raw = read_json(path)
        if not isinstance(raw, dict):
            raise IntegrityError(
                f"Exit Wound integration record {path} must be a JSON object"
            )
        adapter = raw.get("adapter")
        if adapter is not None:
            if not isinstance(adapter, Mapping):
                raise IntegrityError(
                    "Exit Wound integration record adapter must be an object"
                )
            adapter_type = adapter.get("type")
            if adapter_type not in (None, "exitwound"):
                raise ValidationFailed(
                    f"set {set_id!r} uses unsupported integration adapter "
                    f"{adapter_type!r}"
                )
        if "rules" not in raw and not (
            isinstance(adapter, Mapping) and "rules" in adapter
        ):
            raise IntegrityError(
                f"Exit Wound integration record for {set_id!r} has no captured rules"
            )
        if "registers" not in raw:
            raise IntegrityError(
                f"Exit Wound integration record for {set_id!r} has no register snapshots"
            )
        assets_meta = raw.get("assets")
        if assets_meta is not None and not isinstance(assets_meta, Mapping):
            raise IntegrityError(
                f"Exit Wound integration record for {set_id!r} assets must be an object"
            )
        integrity = raw.get("integrity")
        if isinstance(integrity, Mapping):
            blocking = integrity.get("blocking")
            if isinstance(blocking, list) and blocking:
                raise IntegrityError(
                    f"set {set_id!r} has {len(blocking)} unresolved Exit Wound "
                    "import integrity issue(s); resolve them before synchronizing"
                )
        return raw

    def _captured_rules(self, raw_integration: Mapping[str, Any]) -> ExitWoundRules:
        rules_raw = raw_integration.get("rules")
        if not isinstance(rules_raw, Mapping):
            adapter = raw_integration.get("adapter")
            if isinstance(adapter, Mapping):
                rules_raw = adapter.get("rules")
        try:
            return load_captured_rules(rules_raw)
        except ValidationFailed as exc:
            raise IntegrityError(
                f"Exit Wound integration record has invalid captured rules: {exc}"
            ) from exc

    def _captured_baseline(
        self,
        raw_integration: Mapping[str, Any],
        asset_id: str,
        slot: str,
    ) -> str | None:
        assets_meta = raw_integration.get("assets")
        if not isinstance(assets_meta, Mapping):
            return None
        meta = assets_meta.get(asset_id)
        if not isinstance(meta, Mapping):
            return None
        if slot == "export":
            item = meta.get("export")
        else:
            item = meta.get("source_master")
        if not isinstance(item, Mapping):
            return None
        digest = item.get("sha256")
        return digest if _is_sha256(digest) else None

    def _source_matches_import(
        self, raw_integration: Mapping[str, Any], asset_id: str, approval: AssetApproval
    ) -> bool:
        """Return True only when imported metadata positively matches ``approval``.

        Imported source masters are distinct from attempt masters, so their own
        SHA-256 cannot be compared to the approval master hash. The metadata
        recorded alongside the master (approval record or export hashes) must
        therefore contain at least one usable SHA-256 that matches the current
        approval, and no contradicted hash; missing metadata never authorizes
        using the imported source.
        """

        assets_meta = raw_integration.get("assets")
        if not isinstance(assets_meta, Mapping):
            return False
        meta = assets_meta.get(asset_id)
        if not isinstance(meta, Mapping):
            return False
        matched = False
        approval_record = meta.get("approval_record")
        if isinstance(approval_record, Mapping):
            old_master = approval_record.get("master_sha256")
            if _is_sha256(old_master):
                if old_master != approval.master_sha256:
                    return False
                matched = True
            old_sha = approval_record.get("sha256")
            if _is_sha256(old_sha):
                if old_sha not in (
                    approval.master_sha256,
                    approval.export_sha256,
                ):
                    return False
                matched = True
        export_meta = meta.get("export")
        if isinstance(export_meta, Mapping):
            for value in (
                export_meta.get("recorded_sha256"),
                export_meta.get("sha256"),
            ):
                if _is_sha256(value):
                    if value != approval.export_sha256:
                        return False
                    matched = True
        return matched

    # ---- project set file preparation ----------------------------------

    def _prepare_asset(
        self,
        set_id: str,
        asset: AssetDefinition,
        approval: AssetApproval,
        raw_integration: Mapping[str, Any],
        snapshots: Mapping[str, _RegisterSnapshot],
        rules: ExitWoundRules,
    ) -> _PreparedAsset:
        expected_export = (
            f"sets/{set_id}/exports/{asset.id}.{asset.output.format.value}"
        )
        if approval.export_path != expected_export:
            raise IntegrityError(
                f"approval export path {approval.export_path!r} for {asset.id!r} "
                f"does not match {expected_export!r}"
            )
        lexical_export = self.store.root / approval.export_path
        if lexical_export.is_symlink():
            raise IntegrityError(
                f"approved export {approval.export_path!r} must not be a symlink"
            )
        try:
            export_path = safe_join(self.store.root, approval.export_path)
        except IntegrityError as exc:
            raise IntegrityError(
                f"invalid approved export path {approval.export_path!r}: {exc}"
            ) from exc
        if not export_path.is_file():
            raise IntegrityError(
                f"approved export {approval.export_path!r} for {asset.id!r} is missing"
            )
        try:
            export_bytes = export_path.read_bytes()
        except OSError as exc:
            raise IntegrityError(
                f"cannot read approved export {approval.export_path!r}: {exc}"
            ) from exc
        export_sha = _sha256_bytes(export_bytes)
        if export_sha != approval.export_sha256:
            raise IntegrityError(
                f"approved export {approval.export_path!r} for {asset.id!r} does "
                "not match its recorded SHA-256"
            )
        try:
            export_info = read_image_info(export_path)
        except IntegrityError as exc:
            raise IntegrityError(
                f"approved export {approval.export_path!r} for {asset.id!r} is not "
                f"a supported readable image: {exc}"
            ) from exc

        assets_meta = raw_integration.get("assets")
        meta = (
            assets_meta.get(asset.id)
            if isinstance(assets_meta, Mapping)
            else None
        )
        source_meta = meta.get("source_master") if isinstance(meta, Mapping) else None
        use_imported_source = (
            isinstance(source_meta, Mapping)
            and self._source_matches_import(raw_integration, asset.id, approval)
        )
        provenance_snapshot = snapshots["assets/source/provenance.json"]
        provenance_template = _captured_entry(provenance_snapshot, asset.id)
        captured_source_path = (
            provenance_template.get("path")
            if isinstance(provenance_template, Mapping)
            else None
        )

        if use_imported_source and isinstance(source_meta, Mapping):
            raw_project_path = source_meta.get("path")
            if not isinstance(raw_project_path, str):
                raise IntegrityError(
                    f"source master record for {asset.id!r} has no project path"
                )
            try:
                validate_destination(raw_project_path)
            except ValidationFailed as exc:
                raise IntegrityError(
                    f"source master record for {asset.id!r} has an invalid path: {exc}"
                ) from exc
            expected_sha = source_meta.get("sha256")
            if not _is_sha256(expected_sha):
                raise IntegrityError(
                    f"source master record for {asset.id!r} has no recorded SHA-256"
                )
            lexical_source = self.store.root / raw_project_path
            if lexical_source.is_symlink():
                raise IntegrityError(
                    f"source master {raw_project_path!r} for {asset.id!r} must not be a symlink"
                )
            try:
                source_path = safe_join(self.store.root, raw_project_path)
            except IntegrityError as exc:
                raise IntegrityError(
                    f"invalid source master path {raw_project_path!r} for {asset.id!r}: {exc}"
                ) from exc
            sources_dir = self.store.paths.set_dir(set_id) / "sources"
            if not source_path.is_relative_to(sources_dir.resolve(strict=False)):
                raise IntegrityError(
                    f"source master path {raw_project_path!r} for {asset.id!r} is "
                    "outside the set source directory"
                )
            if not source_path.is_file():
                raise IntegrityError(
                    f"source master {raw_project_path!r} for {asset.id!r} is missing"
                )
            try:
                source_bytes = source_path.read_bytes()
            except OSError as exc:
                raise IntegrityError(
                    f"cannot read source master {raw_project_path!r}: {exc}"
                ) from exc
            source_sha = _sha256_bytes(source_bytes)
            if source_sha != expected_sha:
                raise IntegrityError(
                    f"source master {raw_project_path!r} for {asset.id!r} does not "
                    "match its recorded SHA-256"
                )
            source_project_relative = raw_project_path
            target_source_raw = source_meta.get("source_path")
            if not isinstance(target_source_raw, str) or target_source_raw == "":
                target_source_raw = captured_source_path
            source_suffix = PurePosixPath(raw_project_path).suffix.lower()
            if source_suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
                source_suffix = _MEDIA_EXTENSIONS.get(
                    export_info.media_type, ".png"
                )
            if isinstance(target_source_raw, str) and target_source_raw != "":
                try:
                    source_target = str(validate_destination(target_source_raw))
                except ValidationFailed as exc:
                    raise IntegrityError(
                        f"source master target path {target_source_raw!r} for "
                        f"{asset.id!r} is invalid: {exc}"
                    ) from exc
            else:
                source_target = f"assets/source/{asset.id}{source_suffix}"
        else:
            recorder = AttemptRecorder(self.store)
            attempt = recorder.get(set_id, asset.id, approval.attempt_number)
            primary = attempt.primary_image
            if primary.sha256 != approval.master_sha256:
                raise IntegrityError(
                    f"attempt {approval.attempt_number} primary image for {asset.id!r} "
                    "does not match the approval master SHA-256"
                )
            attempt_dir = recorder.directory(
                set_id, asset.id, approval.attempt_number
            )
            lexical_master = attempt_dir / primary.filename
            if lexical_master.is_symlink():
                raise IntegrityError(
                    f"attempt master {primary.filename!r} for {asset.id!r} must not be a symlink"
                )
            try:
                master_path = safe_join(attempt_dir, primary.filename)
            except IntegrityError as exc:
                raise IntegrityError(
                    f"invalid attempt master path for {asset.id!r}: {exc}"
                ) from exc
            if not master_path.is_file():
                raise IntegrityError(
                    f"attempt master {primary.filename!r} for {asset.id!r} is missing"
                )
            try:
                source_bytes = master_path.read_bytes()
            except OSError as exc:
                raise IntegrityError(
                    f"cannot read attempt master for {asset.id!r}: {exc}"
                ) from exc
            source_sha = _sha256_bytes(source_bytes)
            if source_sha != approval.master_sha256:
                raise IntegrityError(
                    f"attempt master for {asset.id!r} does not match its recorded SHA-256"
                )
            source_project_relative = (
                f"sets/{set_id}/attempts/{asset.id}/"
                f"{approval.attempt_number:03d}/{primary.filename}"
            )
            suffix = PurePosixPath(primary.filename).suffix.lower()
            if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
                suffix = ".png"
            if isinstance(captured_source_path, str) and captured_source_path != "":
                try:
                    source_target = str(validate_destination(captured_source_path))
                except ValidationFailed as exc:
                    raise IntegrityError(
                        f"source master target path {captured_source_path!r} for "
                        f"{asset.id!r} is invalid: {exc}"
                    ) from exc
            else:
                source_target = f"assets/source/{asset.id}{suffix}"

        figure: dict[str, int] | None = None
        if asset.kind == "sprite":
            character = _character_for_asset_id(asset.id)
            if character is None or character not in rules.character_heights_cm:
                raise ValidationFailed(
                    f"approved sprite {asset.id!r} has no character height in the "
                    "captured Exit Wound rules"
                )
            try:
                rows = figure_rows(export_path)
            except IntegrityError as exc:
                raise IntegrityError(
                    f"approved sprite export {approval.export_path!r} cannot be "
                    f"measured: {exc}"
                ) from exc
            if rows is None:
                raise IntegrityError(
                    f"approved sprite export {approval.export_path!r} for "
                    f"{asset.id!r} has no measurable transparent figure"
                )
            if sha256_file(export_path) != approval.export_sha256:
                raise IntegrityError(
                    f"approved sprite export {approval.export_path!r} changed while measuring"
                )
            if not sprite_reaches_floor(
                rules, character, export_info.height, rows.crown_row, rows.base_row
            ):
                raise ValidationFailed(
                    f"approved sprite {asset.id!r} floats: its measured figure "
                    f"(crown row {rows.crown_row}, base row {rows.base_row} of "
                    f"{export_info.height}) does not reach the screen bottom at "
                    f"{character}'s captured height; regenerate it with the "
                    "Document 4 sprite layout"
                )
            figure = {
                "crown_row": rows.crown_row,
                "base_row": rows.base_row,
                "height": export_info.height,
            }

        return _PreparedAsset(
            asset=asset,
            approval=approval,
            export_relative=approval.export_path,
            export_path=export_path,
            export_bytes=export_bytes,
            export_sha256=export_sha,
            export_info=export_info,
            source_project_relative=source_project_relative,
            source_bytes=source_bytes,
            source_sha256=source_sha,
            source_target=source_target,
            figure=figure,
        )

    # ---- register entry construction -----------------------------------

    def _manifest_path(self, asset: AssetDefinition) -> str:
        destination = str(asset.output.destination)
        if asset.kind == "reference" or asset.id.startswith("REF-"):
            return destination
        if destination.startswith("game/"):
            return destination[len("game/") :]
        return destination

    def _manifest_entry(
        self,
        asset: AssetDefinition,
        prepared: _PreparedAsset,
        captured: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        entry = _copy_json(dict(captured)) if captured is not None else {}
        entry["id"] = asset.id
        if not isinstance(entry.get("kind"), str) or entry["kind"] == "":
            entry["kind"] = _KIND_NAMES.get(
                asset.kind.lower(), asset.kind.upper()
            )
        if not isinstance(entry.get("path"), str) or entry["path"] == "":
            entry["path"] = self._manifest_path(asset)
        entry["width"] = prepared.export_info.width
        entry["height"] = prepared.export_info.height
        if not isinstance(entry.get("alpha"), bool):
            entry["alpha"] = prepared.export_info.has_alpha
        if not isinstance(entry.get("scene_uses"), list):
            entry["scene_uses"] = []
        if not isinstance(entry.get("references"), list):
            entry["references"] = list(asset.references)
        entry["approval"] = "APPROVED"
        entry["sha256"] = prepared.export_sha256
        if prepared.figure is not None:
            entry["crown_row"] = prepared.figure["crown_row"]
            entry["base_row"] = prepared.figure["base_row"]
        else:
            entry.pop("crown_row", None)
            entry.pop("base_row", None)
        return entry

    def _unapproved_manifest_entry(
        self, captured: Mapping[str, Any]
    ) -> dict[str, Any]:
        entry = _copy_json(dict(captured))
        entry["approval"] = "DEVELOPMENT"
        entry["sha256"] = None
        entry.pop("crown_row", None)
        entry.pop("base_row", None)
        return entry

    def _license_note(
        self,
        asset_id: str,
        approval: AssetApproval,
        snapshots: Mapping[str, _RegisterSnapshot],
        raw_integration: Mapping[str, Any],
    ) -> str:
        approval_template = _captured_entry(
            snapshots["assets/approvals.json"], asset_id
        )
        if approval_template is None:
            assets_meta = raw_integration.get("assets")
            meta = (
                assets_meta.get(asset_id)
                if isinstance(assets_meta, Mapping)
                else None
            )
            record = meta.get("approval_record") if isinstance(meta, Mapping) else None
            if isinstance(record, Mapping):
                approval_template = record
        license_template = _captured_entry(
            snapshots["licenses/assets.json"], asset_id
        )
        template_model = (
            approval_template.get("source_version")
            if isinstance(approval_template, Mapping)
            else None
        )
        note: str | None = None
        if isinstance(approval_template, Mapping):
            candidate = approval_template.get("license_note")
            if (
                isinstance(candidate, str)
                and candidate.strip() != ""
                and template_model == approval.model
            ):
                note = candidate
        if note is None and isinstance(license_template, Mapping):
            candidate = license_template.get("license_note")
            if (
                isinstance(candidate, str)
                and candidate.strip() != ""
                and template_model in (None, approval.model)
            ):
                note = candidate
        if note is None:
            note = f"Generated for Exit Wound using {approval.model}."
        return note

    def _approval_entry(
        self,
        asset: AssetDefinition,
        prepared: _PreparedAsset,
        source_hashes: Mapping[str, str],
        snapshots: Mapping[str, _RegisterSnapshot],
        raw_integration: Mapping[str, Any],
    ) -> dict[str, Any]:
        approval = prepared.approval
        approval_template = _captured_entry(
            snapshots["assets/approvals.json"], asset.id
        )
        matches_import = self._source_matches_import(
            raw_integration, asset.id, approval
        )
        source_tool = "AssetGen"
        if matches_import and isinstance(approval_template, Mapping):
            candidate = approval_template.get("source_tool")
            if isinstance(candidate, str) and candidate.strip() != "":
                source_tool = candidate
        reference_hashes: dict[str, str] = {}
        for reference in asset.references:
            if reference in source_hashes:
                reference_hashes[reference] = source_hashes[reference]
        return {
            "asset_id": asset.id,
            "source_sha256": prepared.source_sha256,
            "export_sha256": approval.export_sha256,
            "approved_by": approval.actor,
            "approved_date": approval.timestamp[:10],
            "source_tool": source_tool,
            "source_version": approval.model,
            "license_note": self._license_note(
                asset.id, approval, snapshots, raw_integration
            ),
            "prompt_id": asset.id,
            "reference_hashes": reference_hashes,
        }

    def _provenance_entry(
        self,
        set_id: str,
        asset: AssetDefinition,
        prepared: _PreparedAsset,
        snapshots: Mapping[str, _RegisterSnapshot],
    ) -> dict[str, Any]:
        approval = prepared.approval
        template = _captured_entry(
            snapshots["assets/source/provenance.json"], asset.id
        )
        entry = _copy_json(dict(template)) if isinstance(template, Mapping) else {}
        entry["asset_id"] = asset.id
        entry["path"] = prepared.source_target
        entry["attempt_number"] = approval.attempt_number
        entry["selected_at"] = approval.timestamp
        captured_attempt_number = (
            template.get("attempt_number")
            if isinstance(template, Mapping)
            else None
        )
        captured_selected = (
            template.get("selected_attempt")
            if isinstance(template, Mapping)
            else None
        )
        if not (
            captured_attempt_number == approval.attempt_number
            and isinstance(captured_selected, str)
            and captured_selected != ""
        ):
            selected = prepared.source_project_relative
            if "/attempts/" not in selected:
                try:
                    attempt = AttemptRecorder(self.store).get(
                        set_id, asset.id, approval.attempt_number
                    )
                except AssetGenError:
                    attempt = None
                if attempt is not None:
                    selected = (
                        f"sets/{set_id}/attempts/{asset.id}/"
                        f"{approval.attempt_number:03d}/"
                        f"{attempt.primary_image.filename}"
                    )
            entry["selected_attempt"] = selected
        if not isinstance(entry.get("attached_reference_hashes"), Mapping):
            entry["attached_reference_hashes"] = {}
        return entry

    def _assemble_register(
        self,
        *,
        rel: str,
        key: str,
        snapshot: _RegisterSnapshot,
        desired: Mapping[str, dict[str, Any]],
        unapproved: Mapping[str, dict[str, Any]],
        assets: tuple[AssetDefinition, ...],
        approved_ids: set[str],
        keep_unapproved: bool,
    ) -> list[dict[str, Any]]:
        inventory_ids = {asset.id for asset in assets}
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for captured in snapshot.entries:
            identifier = captured.get(key)
            if not isinstance(identifier, str) or identifier == "":
                raise IntegrityError(
                    f"captured register {rel!r} entry has no valid {key!r}"
                )
            if identifier in seen:
                raise IntegrityError(
                    f"captured register {rel!r} repeats {identifier!r}"
                )
            seen.add(identifier)
            if identifier not in inventory_ids:
                result.append(_copy_json(captured))
                continue
            if identifier in approved_ids and identifier in desired:
                result.append(_copy_json(desired[identifier]))
                continue
            if keep_unapproved and identifier in unapproved:
                result.append(_copy_json(unapproved[identifier]))
        for asset in assets:
            if (
                asset.id in approved_ids
                and asset.id in desired
                and asset.id not in seen
            ):
                result.append(_copy_json(desired[asset.id]))
                seen.add(asset.id)
        return result

    # ---- preview plan --------------------------------------------------

    def preview(
        self,
        set_id: str,
        target: Any,
        mirror_incomplete: bool = False,
    ) -> SyncPlan:
        """Compute a complete preview without writing project or external files."""

        if not isinstance(mirror_incomplete, bool):
            raise ValidationFailed("mirror_incomplete must be a boolean")
        validated_set = self._require_set(set_id)
        config = self.store.load_config()
        link = self._resolve_target(target, config.project_uuid)
        bundle = self._prepare(validated_set, link, mirror_incomplete)
        return bundle.plan

    def plan_details(self, plan: SyncPlan) -> dict[str, Any]:
        """Return Exit Wound-specific preview details for a computed plan."""

        if not isinstance(plan, SyncPlan):
            raise ValidationFailed("plan_details requires a SyncPlan")
        bundle = self._prepare(plan.set_id, plan.target, plan.mirror)
        if bundle.plan.plan_hash != plan.plan_hash:
            raise ConflictError("synchronization plan is stale; preview again")
        action_by_destination = {
            action.destination: action for action in plan.actions
        }
        registers: dict[str, Any] = {}
        for rel, key in REGISTERS:
            action = action_by_destination.get(rel)
            snapshot = bundle.register_snapshots[rel]
            registers[rel] = {
                "key": key,
                "entry_count": len(snapshot.get("entries", ())),
                "action": action.kind.value if action is not None else "absent",
            }
        return {
            "figures": {
                asset_id: dict(figure)
                for asset_id, figure in sorted(bundle.figures.items())
            },
            "registers": registers,
            "source_destinations": {
                action.destination: action.source_path
                for action in plan.actions
                if action.source_path is not None
            },
        }

    def _prepare(
        self,
        set_id: str,
        link: TargetLink,
        mirror_incomplete: bool,
    ) -> _PlanBundle:
        assets = self._inventory.assets()
        state = self.store.load_state(set_id)
        raw_integration = self._read_integration(set_id)
        rules = self._captured_rules(raw_integration)
        snapshots = _parse_register_snapshots(raw_integration["registers"])
        target_record, recorded_files = _parse_target_record(
            raw_integration, link.fingerprint
        )
        target_validated = target_record is not None
        if mirror_incomplete and not target_validated:
            raise SyncConflict(
                f"mirror deletion is unavailable for target "
                f"{link.fingerprint!r} until that target has been validated by "
                "a completed synchronization"
            )

        approved: dict[str, _PreparedAsset] = {}
        missing_approvals: list[str] = []
        for asset in assets:
            asset_state = state.asset_state(asset.id)
            approval = (
                asset_state.approval
                if asset_state.is_approved and asset_state.approval is not None
                else None
            )
            if approval is None:
                missing_approvals.append(asset.id)
                continue
            approved[asset.id] = self._prepare_asset(
                set_id,
                asset,
                approval,
                raw_integration,
                snapshots,
                rules,
            )

        source_hashes = {
            asset_id: prepared.source_sha256
            for asset_id, prepared in approved.items()
        }
        approved_ids = set(approved)

        manifest_desired: dict[str, dict[str, Any]] = {}
        unapproved_manifest: dict[str, dict[str, Any]] = {}
        approvals_desired: dict[str, dict[str, Any]] = {}
        provenance_desired: dict[str, dict[str, Any]] = {}
        licenses_desired: dict[str, dict[str, Any]] = {}
        for asset in assets:
            captured_manifest = _captured_entry(
                snapshots["game/content/assets.json"], asset.id
            )
            if asset.id in approved:
                prepared = approved[asset.id]
                manifest_desired[asset.id] = self._manifest_entry(
                    asset, prepared, captured_manifest
                )
                approval_entry = self._approval_entry(
                    asset,
                    prepared,
                    source_hashes,
                    snapshots,
                    raw_integration,
                )
                approvals_desired[asset.id] = approval_entry
                provenance_desired[asset.id] = self._provenance_entry(
                    set_id, asset, prepared, snapshots
                )
                licenses_desired[asset.id] = {
                    "asset_id": asset.id,
                    "license_note": approval_entry["license_note"],
                }
            elif captured_manifest is not None:
                unapproved_manifest[asset.id] = self._unapproved_manifest_entry(
                    captured_manifest
                )

        register_entries: dict[str, list[dict[str, Any]]] = {}
        register_snapshots: dict[str, dict[str, Any]] = {}
        for rel, key in REGISTERS:
            if rel == "game/content/assets.json":
                desired = manifest_desired
                unapproved = unapproved_manifest
                keep_unapproved = True
            elif rel == "assets/approvals.json":
                desired = approvals_desired
                unapproved = {}
                keep_unapproved = False
            elif rel == "assets/source/provenance.json":
                desired = provenance_desired
                unapproved = {}
                keep_unapproved = False
            else:
                desired = licenses_desired
                unapproved = {}
                keep_unapproved = False
            entries = self._assemble_register(
                rel=rel,
                key=key,
                snapshot=snapshots[rel],
                desired=desired,
                unapproved=unapproved,
                assets=assets,
                approved_ids=approved_ids,
                keep_unapproved=keep_unapproved,
            )
            register_entries[rel] = entries
            order = [
                entry.get(key) if isinstance(entry.get(key), str) else ""
                for entry in entries
            ]
            register_snapshots[rel] = {
                "key": key,
                "order": order,
                "entries": _copy_json(entries),
            }

        # Every desired target path and register is resolved before reading
        # any target file, so a symlinked ancestor can never lead outside the
        # allowed target root for a read or write.
        desired_files: list[tuple[str, str]] = []
        seen_file_destinations: set[str] = set()
        for asset in assets:
            prepared = approved.get(asset.id)
            if prepared is None:
                continue
            export_destination = str(asset.output.destination)
            if export_destination in seen_file_destinations:
                raise IntegrityError(
                    f"duplicate Exit Wound destination {export_destination!r}"
                )
            seen_file_destinations.add(export_destination)
            desired_files.append((export_destination, "export"))
            if prepared.source_target in seen_file_destinations:
                raise IntegrityError(
                    f"duplicate Exit Wound source destination {prepared.source_target!r}"
                )
            seen_file_destinations.add(prepared.source_target)
            desired_files.append((prepared.source_target, "source_master"))
        register_destinations = {rel for rel, _key in REGISTERS}
        all_desired_destinations = set(seen_file_destinations) | register_destinations
        for rel in register_destinations:
            if rel in seen_file_destinations:
                raise IntegrityError(
                    f"asset destination collides with register {rel!r}"
                )

        deletion_candidates: list[str] = []
        if mirror_incomplete and target_validated:
            for destination in sorted(recorded_files):
                entry = recorded_files[destination]
                role = entry.get("role")
                if destination in all_desired_destinations:
                    continue
                if role not in ("export", "source_master"):
                    continue
                deletion_candidates.append(destination)

        resolved_paths: dict[str, Path] = {}
        for destination in (
            list(register_destinations)
            + [dest for dest, _role in desired_files]
            + deletion_candidates
        ):
            if destination in resolved_paths:
                continue
            resolved_paths[destination] = resolve_target_path(
                link.root, destination
            )

        target_registers: dict[str, list[dict[str, Any]]] = {}
        target_register_bytes: dict[str, bytes] = {}
        target_register_sha: dict[str, str] = {}
        for rel, _key in REGISTERS:
            resolved = resolved_paths[rel]
            try:
                info = resolved.lstat()
            except FileNotFoundError as exc:
                raise ValidationFailed(
                    f"target repository is missing required register {rel!r}"
                ) from exc
            except OSError as exc:
                raise ValidationFailed(
                    f"cannot inspect target register {rel!r}: {exc}"
                ) from exc
            if not stat.S_ISREG(info.st_mode):
                raise ValidationFailed(
                    f"target register {rel!r} is not a regular file"
                )
            try:
                raw_bytes = resolved.read_bytes()
            except OSError as exc:
                raise IntegrityError(
                    f"cannot read target register {rel!r}: {exc}"
                ) from exc
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise IntegrityError(
                    f"target register {rel!r} is not valid UTF-8: {exc}"
                ) from exc
            try:
                parsed = loads_json(text)
            except IntegrityError as exc:
                raise IntegrityError(
                    f"target register {rel!r} is not valid JSON: {exc}"
                ) from exc
            if not isinstance(parsed, list) or any(
                not isinstance(item, Mapping) for item in parsed
            ):
                raise IntegrityError(
                    f"target register {rel!r} must contain a JSON array of objects"
                )
            target_registers[rel] = _copy_json(parsed)
            target_register_bytes[rel] = raw_bytes
            target_register_sha[rel] = _sha256_bytes(raw_bytes)

        actions: list[SyncAction] = []
        conflicts: list[SyncConflictDetail] = []
        payloads: dict[str, bytes] = {}
        roles: dict[str, str] = {}
        captured_register_entries = {
            rel: _copy_json(list(snapshots[rel].entries))
            for rel, _key in REGISTERS
        }

        def target_matches_import_baseline() -> bool:
            """Return whether the target retains any captured import artifact.

            External edits to all four registers cannot turn an imported
            checkout into a new target: the captured model source, exports, or
            source masters still identify it (and unchanged artifacts), while
            a wholly unrelated/empty target has no positive match at all.
            """

            if any(
                target_registers[rel] == captured_register_entries[rel]
                for rel, _key in REGISTERS
            ):
                return True
            if _is_sha256(rules.source_sha256):
                marker_rel = MODEL_RELATIVE_PATH.as_posix()
                marker = resolve_target_path(link.root, marker_rel)
                try:
                    marker_info = marker.lstat()
                except FileNotFoundError:
                    marker_info = None
                except OSError as exc:
                    raise SyncConflict(
                        f"cannot inspect target model source {marker_rel!r}: {exc}"
                    ) from exc
                if marker_info is not None:
                    if not stat.S_ISREG(marker_info.st_mode):
                        return True
                    try:
                        marker_bytes = marker.read_bytes()
                    except OSError as exc:
                        raise SyncConflict(
                            f"cannot read target model source {marker_rel!r}: {exc}"
                        ) from exc
                    if _sha256_bytes(marker_bytes) == rules.source_sha256:
                        return True
            for asset in assets:
                prepared = approved.get(asset.id)
                if prepared is None:
                    continue
                for destination, slot in (
                    (str(asset.output.destination), "export"),
                    (prepared.source_target, "source_master"),
                ):
                    baseline = self._captured_baseline(
                        raw_integration, asset.id, slot
                    )
                    if baseline is None:
                        continue
                    resolved = resolved_paths.get(destination)
                    if resolved is None:
                        continue
                    try:
                        info = resolved.lstat()
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        raise SyncConflict(
                            f"cannot inspect target path {destination!r}: {exc}"
                        ) from exc
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    try:
                        current_bytes = resolved.read_bytes()
                    except OSError as exc:
                        raise SyncConflict(
                            f"cannot read target file {destination!r}: {exc}"
                        ) from exc
                    if _sha256_bytes(current_bytes) == baseline:
                        return True
            return False

        import_baseline_active = target_matches_import_baseline()

        def add_file_action(
            *,
            destination: str,
            payload: bytes,
            desired_sha: str,
            asset_id: str,
            role: str,
            source_path: str,
            source_sha: str,
            baseline_sha: str | None,
        ) -> None:
            resolved = resolved_paths[destination]
            try:
                info = resolved.lstat()
            except FileNotFoundError:
                info = None
            except OSError as exc:
                raise SyncConflict(
                    f"cannot inspect target path {destination!r}: {exc}"
                ) from exc
            if info is None:
                actions.append(
                    SyncAction(
                        SyncActionKind.CREATE,
                        destination,
                        asset_id=asset_id,
                        source_path=source_path,
                        source_sha256=source_sha,
                        expected_target_sha256=None,
                        target_sha256=desired_sha,
                    )
                )
                payloads[destination] = payload
                roles[destination] = role
                return
            if not stat.S_ISREG(info.st_mode):
                conflicts.append(
                    SyncConflictDetail(
                        destination=destination,
                        reason="target path exists and is not a regular file",
                        expected_sha256=baseline_sha,
                        asset_id=asset_id,
                    )
                )
                return
            try:
                current_bytes = resolved.read_bytes()
            except OSError as exc:
                raise SyncConflict(
                    f"cannot read target file {destination!r}: {exc}"
                ) from exc
            current_sha = _sha256_bytes(current_bytes)
            recorded_entry = recorded_files.get(destination)
            recorded_sha = (
                recorded_entry.get("sha256")
                if isinstance(recorded_entry, Mapping)
                else None
            )
            if _is_sha256(recorded_sha) and current_sha != recorded_sha:
                conflicts.append(
                    SyncConflictDetail(
                        destination=destination,
                        reason=(
                            "target file hash differs from the last "
                            "synchronized hash"
                        ),
                        expected_sha256=recorded_sha,
                        actual_sha256=current_sha,
                        asset_id=asset_id,
                    )
                )
                return
            if (
                not _is_sha256(recorded_sha)
                and import_baseline_active
                and baseline_sha is not None
                and current_sha != baseline_sha
                and current_sha != desired_sha
            ):
                conflicts.append(
                    SyncConflictDetail(
                        destination=destination,
                        reason=(
                            "target file differs from the imported Exit Wound "
                            "snapshot"
                        ),
                        expected_sha256=baseline_sha,
                        actual_sha256=current_sha,
                        asset_id=asset_id,
                    )
                )
                return
            if current_sha == desired_sha:
                action = SyncAction(
                    SyncActionKind.RETAIN,
                    destination,
                    asset_id=asset_id,
                    source_path=source_path,
                    source_sha256=source_sha,
                    expected_target_sha256=current_sha,
                    target_sha256=current_sha,
                )
            else:
                action = SyncAction(
                    SyncActionKind.UPDATE,
                    destination,
                    asset_id=asset_id,
                    source_path=source_path,
                    source_sha256=source_sha,
                    expected_target_sha256=current_sha,
                    target_sha256=desired_sha,
                )
                payloads[destination] = payload
            actions.append(action)
            roles[destination] = role

        for asset in assets:
            prepared = approved.get(asset.id)
            if prepared is None:
                continue
            export_destination = str(asset.output.destination)
            add_file_action(
                destination=export_destination,
                payload=prepared.export_bytes,
                desired_sha=prepared.export_sha256,
                asset_id=asset.id,
                role="export",
                source_path=prepared.export_relative,
                source_sha=prepared.export_sha256,
                baseline_sha=self._captured_baseline(
                    raw_integration, asset.id, "export"
                ),
            )
            add_file_action(
                destination=prepared.source_target,
                payload=prepared.source_bytes,
                desired_sha=prepared.source_sha256,
                asset_id=asset.id,
                role="source_master",
                source_path=prepared.source_project_relative,
                source_sha=prepared.source_sha256,
                baseline_sha=self._captured_baseline(
                    raw_integration, asset.id, "source_master"
                ),
            )

        for rel, key in REGISTERS:
            resolved = resolved_paths[rel]
            actual_sha = target_register_sha[rel]
            parsed_target = target_registers[rel]
            desired_entries = register_entries[rel]
            recorded_entry = recorded_files.get(rel)
            recorded_sha = (
                recorded_entry.get("sha256")
                if isinstance(recorded_entry, Mapping)
                else None
            )
            if _is_sha256(recorded_sha) and actual_sha != recorded_sha:
                conflicts.append(
                    SyncConflictDetail(
                        destination=rel,
                        reason=(
                            "target register hash differs from the last "
                            "synchronized hash"
                        ),
                        expected_sha256=recorded_sha,
                        actual_sha256=actual_sha,
                    )
                )
                continue
            baseline_entries = captured_register_entries[rel]
            if parsed_target == desired_entries:
                actions.append(
                    SyncAction(
                        SyncActionKind.RETAIN,
                        rel,
                        source_path=None,
                        source_sha256=None,
                        expected_target_sha256=actual_sha,
                        target_sha256=actual_sha,
                    )
                )
                roles[rel] = "register"
                continue
            if (
                not _is_sha256(recorded_sha)
                and import_baseline_active
                and parsed_target != baseline_entries
            ):
                baseline_bytes = dumps_json(baseline_entries).encode("utf-8")
                conflicts.append(
                    SyncConflictDetail(
                        destination=rel,
                        reason=(
                            "target register differs from the imported Exit "
                            "Wound register snapshot"
                        ),
                        expected_sha256=_sha256_bytes(baseline_bytes),
                        actual_sha256=actual_sha,
                    )
                )
                continue
            desired_bytes = dumps_json(desired_entries).encode("utf-8")
            desired_sha = _sha256_bytes(desired_bytes)
            actions.append(
                SyncAction(
                    SyncActionKind.UPDATE,
                    rel,
                    source_path=None,
                    source_sha256=None,
                    expected_target_sha256=actual_sha,
                    target_sha256=desired_sha,
                )
            )
            payloads[rel] = desired_bytes
            roles[rel] = "register"

        if mirror_incomplete and target_validated:
            for destination in deletion_candidates:
                entry = recorded_files[destination]
                recorded_sha = entry["sha256"]
                resolved = resolved_paths[destination]
                try:
                    info = resolved.lstat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise SyncConflict(
                        f"cannot inspect target path {destination!r}: {exc}"
                    ) from exc
                if not stat.S_ISREG(info.st_mode):
                    conflicts.append(
                        SyncConflictDetail(
                            destination=destination,
                            reason="tracked target path is not a regular file",
                            expected_sha256=recorded_sha,
                            asset_id=entry.get("asset_id"),
                        )
                    )
                    continue
                try:
                    current_bytes = resolved.read_bytes()
                except OSError as exc:
                    raise SyncConflict(
                        f"cannot read target file {destination!r}: {exc}"
                    ) from exc
                current_sha = _sha256_bytes(current_bytes)
                if current_sha != recorded_sha:
                    conflicts.append(
                        SyncConflictDetail(
                            destination=destination,
                            reason=(
                                "tracked target file hash differs from the "
                                "last synchronized hash"
                            ),
                            expected_sha256=recorded_sha,
                            actual_sha256=current_sha,
                            asset_id=entry.get("asset_id"),
                        )
                    )
                    continue
                actions.append(
                    SyncAction(
                        SyncActionKind.DELETE,
                        destination,
                        asset_id=entry.get("asset_id"),
                        expected_target_sha256=recorded_sha,
                        target_sha256=None,
                    )
                )
                roles[destination] = entry.get("role") or "export"

        figures = {
            asset_id: dict(prepared.figure)
            for asset_id, prepared in approved.items()
            if prepared.figure is not None
        }
        plan = SyncPlan(
            set_id=set_id,
            target=link,
            mirror=mirror_incomplete,
            actions=tuple(actions),
            conflicts=tuple(conflicts),
            missing_approvals=tuple(missing_approvals),
            target_validated=target_validated,
        )
        return _PlanBundle(
            plan=plan,
            payloads=payloads,
            roles=roles,
            figures=figures,
            register_snapshots=register_snapshots,
        )

    # ---- apply ---------------------------------------------------------

    def _updated_integration(
        self,
        raw_integration: Mapping[str, Any],
        link: TargetLink,
        plan: SyncPlan,
        bundle: _PlanBundle,
        timestamp: str,
    ) -> dict[str, Any]:
        updated = _copy_json(dict(raw_integration))
        targets_raw = updated.get("targets", {})
        if not isinstance(targets_raw, Mapping):
            raise IntegrityError(
                "Exit Wound integration record targets must be a JSON object"
            )
        targets: dict[str, Any] = _copy_json(dict(targets_raw))
        existing = targets.get(link.fingerprint)
        record: dict[str, Any] = (
            _copy_json(dict(existing)) if isinstance(existing, Mapping) else {}
        )
        files_raw = record.get("files", {})
        files: dict[str, Any] = (
            _copy_json(dict(files_raw)) if isinstance(files_raw, Mapping) else {}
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
                "role": bundle.roles.get(action.destination),
                "sha256": action.target_sha256,
                "source_path": action.source_path,
                "source_sha256": action.source_sha256,
                "synced_at": timestamp,
            }
        record["adapter_id"] = link.adapter_id
        record["files"] = {
            destination: files[destination] for destination in sorted(files)
        }
        record["last_plan_hash"] = plan.plan_hash
        record["last_sync_at"] = timestamp
        targets[link.fingerprint] = record
        updated["targets"] = {
            fingerprint: targets[fingerprint]
            for fingerprint in sorted(targets)
        }
        updated["registers"] = {
            rel: {
                "key": bundle.register_snapshots[rel]["key"],
                "order": list(bundle.register_snapshots[rel]["order"]),
                "entries": _copy_json(
                    bundle.register_snapshots[rel]["entries"]
                ),
            }
            for rel, _key in REGISTERS
        }
        assets_meta = updated.get("assets")
        if isinstance(assets_meta, Mapping):
            assets_dict: dict[str, Any] = _copy_json(dict(assets_meta))
            for asset_id, figure in bundle.figures.items():
                meta = assets_dict.get(asset_id)
                if isinstance(meta, Mapping):
                    meta_dict = _copy_json(dict(meta))
                else:
                    meta_dict = {}
                meta_dict["figure"] = dict(figure)
                assets_dict[asset_id] = meta_dict
            updated["assets"] = {
                asset_id: assets_dict[asset_id]
                for asset_id in sorted(assets_dict)
            }
        updated.setdefault("format_version", 1)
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
        config = self.store.load_config()
        link = self._resolve_target(link, config.project_uuid)

        fresh_bundle = self._prepare(validated_set, link, plan.mirror)
        fresh = fresh_bundle.plan
        if fresh.conflicts:
            raise SyncConflict(
                "synchronization conflict detected: "
                + "; ".join(str(conflict) for conflict in fresh.conflicts)
            )
        if fresh.plan_hash != plan.plan_hash:
            raise ConflictError(
                "synchronization plan is stale; preview again before applying"
            )

        raw_integration = self._read_integration(validated_set)
        integration_path = self.store.paths.integration_file(validated_set)
        events_path = self.store.paths.events
        try:
            old_integration = integration_path.read_bytes()
        except OSError as exc:
            raise IntegrityError(
                f"cannot read integration records {integration_path}: {exc}"
            ) from exc
        try:
            old_events = events_path.read_bytes()
        except OSError as exc:
            raise IntegrityError(
                f"cannot read event log {events_path}: {exc}"
            ) from exc

        now = utc_now()
        updated_integration = self._updated_integration(
            raw_integration, link, plan, fresh_bundle, now
        )
        new_integration_text = dumps_json(updated_integration)
        payload_event = {
            "kind": "exitwound-sync",
            "set_id": validated_set,
            "adapter_id": link.adapter_id,
            "target_fingerprint": link.fingerprint,
            "plan_hash": plan.plan_hash,
            "mirror": plan.mirror,
            "actions": [action.to_dict() for action in plan.actions],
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
            "before_hashes": {
                action.destination: action.expected_target_sha256
                for action in plan.actions
            },
            "after_hashes": {
                action.destination: (
                    action.target_sha256
                    if action.kind is not SyncActionKind.DELETE
                    else None
                )
                for action in plan.actions
            },
            "figures": {
                asset_id: dict(figure)
                for asset_id, figure in sorted(fresh_bundle.figures.items())
            },
            "timestamp": now,
        }
        event = Event(
            id=f"evt-{uuid4().hex}",
            type="export.synced",
            timestamp=now,
            payload=payload_event,
        )

        transaction = TargetTransaction(link.root)
        try:
            for action in plan.actions:
                if action.kind in (
                    SyncActionKind.CREATE,
                    SyncActionKind.UPDATE,
                ):
                    payload = fresh_bundle.payloads.get(action.destination)
                    if payload is None:
                        raise IntegrityError(
                            f"planned action for {action.destination!r} has no "
                            "prepared payload"
                        )
                    if _sha256_bytes(payload) != action.target_sha256:
                        raise IntegrityError(
                            f"prepared payload for {action.destination!r} does not "
                            "match the planned target hash"
                        )
                    transaction.add_write(
                        action.destination,
                        payload,
                        expected_sha256=action.expected_target_sha256,
                    )
                elif action.kind is SyncActionKind.DELETE:
                    if action.expected_target_sha256 is None:
                        raise IntegrityError(
                            f"deletion for {action.destination!r} has no hash "
                            "precondition"
                        )
                    transaction.add_delete(
                        action.destination,
                        expected_sha256=action.expected_target_sha256,
                    )
            transaction.commit()
            try:
                atomic_write_text(integration_path, new_integration_text)
                self.store.append_event(event)
            except BaseException:
                restore_file_bytes(integration_path, old_integration)
                restore_file_bytes(events_path, old_events)
                raise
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
            transaction.rollback()
            raise
        finally:
            transaction.close()


__all__ = ["ExitWoundSynchronizer"]
