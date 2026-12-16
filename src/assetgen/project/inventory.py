"""Structured inventory editing, drift marking, history, and group operations."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.history import (
    InventoryRevision,
    configuration_drift,
    specification_drift,
)
from assetgen.domain.models import AssetDefinition, GroupDefinition, validate_asset_id
from assetgen.domain.project import (
    Event,
    ProjectConfig,
    SetState,
    utc_now,
)
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.formats.jsonio import dumps_json, read_json
from assetgen.project.atomic import (
    atomic_write_bytes,
    atomic_write_text,
    safe_join,
)
from assetgen.project.store import ProjectStore

_REVISION_RE = re.compile(r"^(\d+)-(\d{8}T\d{12}Z)-([0-9a-f]{12})\.txt$")
_REVISION_SEQ_RE = re.compile(r"^(\d+)-")


def _format_diagnostics(diagnostics: Sequence[Any]) -> str:
    rendered: list[str] = []
    for diagnostic in diagnostics:
        parts: list[str] = []
        if diagnostic.line is not None:
            parts.append(f"line {diagnostic.line}")
        if diagnostic.asset_id is not None:
            parts.append(f"asset {diagnostic.asset_id}")
        if diagnostic.field is not None:
            parts.append(f"field {diagnostic.field}")
        prefix = " ".join(parts)
        detail = f"[{diagnostic.code}] {diagnostic.message}"
        rendered.append(f"{prefix}: {detail}" if prefix else detail)
    return "; ".join(rendered)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _compact_utc(iso_timestamp: str) -> str:
    return (
        iso_timestamp.replace("-", "")
        .replace(":", "")
        .replace(".", "")
    )


def _compact_to_iso(stamp: str) -> str | None:
    if (
        len(stamp) != 22
        or stamp[8] != "T"
        or stamp[21] != "Z"
        or not (stamp[:8] + stamp[9:21]).isdigit()
    ):
        return None
    date = stamp[:8]
    time = stamp[9:21]
    return (
        f"{date[0:4]}-{date[4:6]}-{date[6:8]}"
        f"T{time[0:2]}:{time[2:4]}:{time[4:6]}.{time[6:12]}Z"
    )


def _json_mentions_asset(value: Any, asset_id: str) -> bool:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key == asset_id:
                return True
            if _json_mentions_asset(item, asset_id):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_json_mentions_asset(item, asset_id) for item in value)
    if isinstance(value, str):
        basename = value.replace("\\", "/").rsplit("/", 1)[-1]
        return basename in (asset_id, f"{asset_id}.png", f"{asset_id}.webp")
    return False


class InventoryService:
    """Edit canonical inventory and group definitions through project storage."""

    def __init__(self, store: ProjectStore) -> None:
        self.store = store

    # ---- read helpers -------------------------------------------------

    def _require_writable(self) -> None:
        if not self.store.writable:
            raise ConflictError("project is open read-only")

    def _expect_inventory_hash(self, expected_hash: str) -> str:
        if not isinstance(expected_hash, str) or expected_hash == "":
            raise ValidationFailed("expected_hash must be a SHA-256 string")
        actual = self.store.inventory_hash()
        if actual != expected_hash:
            raise ConflictError("inventory changed since it was loaded")
        return actual

    def _expect_config_hash(self, expected_config_hash: str) -> str:
        if not isinstance(expected_config_hash, str) or expected_config_hash == "":
            raise ValidationFailed("expected_config_hash must be a SHA-256 string")
        actual = self.store.config_hash()
        if actual != expected_config_hash:
            raise ConflictError("project configuration changed since it was loaded")
        return actual

    def _read_inventory_bytes(self) -> bytes:
        path = self.store.paths.inventory
        try:
            return path.read_bytes()
        except OSError as exc:
            raise IntegrityError(f"cannot read inventory {path}: {exc}") from exc

    def _read_inventory_text(self) -> str:
        raw = self._read_inventory_bytes()
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IntegrityError(
                f"inventory {self.store.paths.inventory} is not valid UTF-8: {exc}"
            ) from exc

    def _parse_text(
        self,
        text: str,
        config: ProjectConfig,
    ) -> tuple[tuple[AssetDefinition, ...], tuple[Any, ...]]:
        result = parse_inventory(text, groups=config.groups)
        return result.assets, result.diagnostics

    def _load_current_lenient(
        self,
    ) -> tuple[ProjectConfig, bytes, str, tuple[AssetDefinition, ...], tuple[Any, ...]]:
        """Read the stored inventory even when it currently has diagnostics.

        This is only used by explicit whole-text recovery (raw save): the new
        text is still validated strictly before committing.
        """

        config = self.store.load_config()
        raw = self._read_inventory_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")
        assets, diagnostics = self._parse_text(text, config)
        return config, raw, text, assets, diagnostics

    def _load_current(
        self,
    ) -> tuple[ProjectConfig, bytes, str, tuple[AssetDefinition, ...]]:
        config = self.store.load_config()
        raw = self._read_inventory_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IntegrityError(
                f"inventory {self.store.paths.inventory} is not valid UTF-8: {exc}"
            ) from exc
        assets, diagnostics = self._parse_text(text, config)
        if diagnostics:
            raise IntegrityError(
                "stored inventory is invalid: " + _format_diagnostics(diagnostics)
            )
        return config, raw, text, assets

    def _validate_assets(
        self,
        assets: Sequence[AssetDefinition],
        config: ProjectConfig,
    ) -> None:
        text = write_inventory(assets)
        _, diagnostics = self._parse_text(text, config)
        if diagnostics:
            raise ValidationFailed(_format_diagnostics(diagnostics))

    def config(self) -> ProjectConfig:
        return self.store.load_config()

    def assets(self) -> tuple[AssetDefinition, ...]:
        config = self.store.load_config()
        assets, diagnostics = self._parse_text(self._read_inventory_text(), config)
        if diagnostics:
            raise IntegrityError(
                "stored inventory is invalid: " + _format_diagnostics(diagnostics)
            )
        return assets

    def asset(self, asset_id: str) -> AssetDefinition:
        validated = validate_asset_id(asset_id)
        for asset in self.assets():
            if asset.id == validated:
                return asset
        raise ValidationFailed(f"unknown asset {validated!r}")

    # ---- set and production-state helpers -----------------------------

    def _set_ids(self) -> tuple[str, ...]:
        sets_dir = self.store.paths.sets
        if not sets_dir.is_dir():
            return ()
        try:
            children = list(sets_dir.iterdir())
        except OSError as exc:
            raise IntegrityError(f"cannot inspect sets directory {sets_dir}: {exc}") from exc
        names: list[str] = []
        for child in children:
            if not child.is_dir():
                continue
            try:
                metadata = child / "set.json"
                if metadata.is_file():
                    names.append(child.name)
            except OSError as exc:
                raise IntegrityError(f"cannot inspect set directory {child}: {exc}") from exc
        return tuple(sorted(names))

    def _production_blocker(
        self,
        asset_id: str,
        config: ProjectConfig,
        assets: Sequence[AssetDefinition],
    ) -> str | None:
        return self._production_blocker_impl(
            asset_id, config, assets, include_incoming=True
        )

    def _production_blocker_without_inventory(
        self,
        asset_id: str,
        assets: Sequence[AssetDefinition],
    ) -> str | None:
        """Return production blockers for an asset missing from a damaged parse."""

        for other in assets:
            if other.id != asset_id and asset_id in other.references:
                return f"incoming reference from asset {other.id!r}"
        for set_id in self._set_ids():
            prompt_path = self.store.paths.prompt_file(set_id, asset_id)
            if prompt_path.exists():
                return f"a working prompt override in set {set_id!r}"
            attempts_dir = self.store.paths.asset_attempts_dir(set_id, asset_id)
            if attempts_dir.exists():
                return f"attempts in set {set_id!r}"
            for suffix in (".png", ".webp"):
                export_path = self.store.paths.export_file(set_id, asset_id, suffix)
                if export_path.exists():
                    return f"an export in set {set_id!r}"
            integration_path = self.store.paths.integration_file(set_id)
            if integration_path.is_file():
                record = read_json(integration_path)
                if _json_mentions_asset(record, asset_id):
                    return f"an integration record in set {set_id!r}"
            state = self.store.load_state(set_id)
            if asset_id in state.assets:
                if state.assets[asset_id].is_approved:
                    return f"an approval in set {set_id!r}"
                return f"set-specific state in set {set_id!r}"
        return None

    def _production_blocker_impl(
        self,
        asset_id: str,
        config: ProjectConfig,
        assets: Sequence[AssetDefinition],
        *,
        include_incoming: bool,
    ) -> str | None:
        if include_incoming:
            for other in assets:
                if other.id != asset_id and asset_id in other.references:
                    return f"incoming reference from asset {other.id!r}"
        for set_id in self._set_ids():
            prompt_path = self.store.paths.prompt_file(set_id, asset_id)
            if prompt_path.exists():
                return f"a working prompt override in set {set_id!r}"
            attempts_dir = self.store.paths.asset_attempts_dir(set_id, asset_id)
            if attempts_dir.exists():
                return f"attempts in set {set_id!r}"
            for suffix in (".png", ".webp"):
                export_path = self.store.paths.export_file(set_id, asset_id, suffix)
                if export_path.exists():
                    return f"an export in set {set_id!r}"
            integration_path = self.store.paths.integration_file(set_id)
            if integration_path.is_file():
                record = read_json(integration_path)
                if _json_mentions_asset(record, asset_id):
                    return f"an integration record in set {set_id!r}"
            state = self.store.load_state(set_id)
            if asset_id in state.assets:
                if state.assets[asset_id].is_approved:
                    return f"an approval in set {set_id!r}"
                return f"set-specific state in set {set_id!r}"
        return None

    def production_blocker(self, asset_id: str) -> str | None:
        """Return why an asset cannot be renamed or deleted, or ``None``.

        Public counterpart of the rename/delete production checks used by the
        UI.  Incoming references, attempts, approvals, exports, working prompt
        overrides, integration records, and set-specific state all block.
        """

        validated = validate_asset_id(asset_id)
        config, _, _, assets = self._load_current()
        if not any(asset.id == validated for asset in assets):
            raise ValidationFailed(f"unknown asset {validated!r}")
        return self._production_blocker(validated, config, assets)

    def has_production_history(self, asset_id: str) -> bool:
        """Return whether an asset has production history.

        Incoming references are a rename/delete restriction only and do not
        count as production history.
        """

        validated = validate_asset_id(asset_id)
        config, _, _, assets = self._load_current()
        if not any(asset.id == validated for asset in assets):
            raise ValidationFailed(f"unknown asset {validated!r}")
        return (
            self._production_blocker_impl(
                validated, config, assets, include_incoming=False
            )
            is not None
        )

    def _drift_state_updates(
        self,
        before_assets: Sequence[AssetDefinition],
        after_assets: Sequence[AssetDefinition],
        *,
        configuration_affects_approval: bool = False,
    ) -> list[tuple[str, SetState]]:
        before_map = {asset.id: asset for asset in before_assets}
        after_map = {asset.id: asset for asset in after_assets}
        affected: set[str] = set()
        for asset_id in before_map.keys() & after_map.keys():
            drift = specification_drift(before_map[asset_id], after_map[asset_id])
            if drift.affects_approval:
                affected.add(asset_id)
        if not affected and not configuration_affects_approval:
            return []
        updates: list[tuple[str, SetState]] = []
        for set_id in self._set_ids():
            state = self.store.load_state(set_id)
            states = dict(state.assets)
            changed = False
            for asset_id in sorted(affected):
                asset_state = states.get(asset_id)
                if (
                    asset_state is not None
                    and asset_state.is_approved
                    and not asset_state.specification_changed
                ):
                    states[asset_id] = replace(
                        asset_state, specification_changed=True
                    )
                    changed = True
            if configuration_affects_approval:
                for asset_id, asset_state in list(states.items()):
                    if (
                        asset_state.is_approved
                        and not asset_state.specification_changed
                    ):
                        states[asset_id] = replace(
                            asset_state, specification_changed=True
                        )
                        changed = True
            if changed:
                updates.append(
                    (
                        set_id,
                        SetState(
                            set_id=set_id,
                            assets=states,
                            format_version=state.format_version,
                        ),
                    )
                )
        return updates

    # ---- history helpers ----------------------------------------------

    def _history_dir(self) -> Path:
        return self.store.paths.inventory_history

    def _history_file_names(self) -> list[str]:
        directory = self._history_dir()
        if not directory.is_dir():
            return []
        try:
            entries = list(directory.iterdir())
        except OSError as exc:
            raise IntegrityError(
                f"cannot inspect inventory history {directory}: {exc}"
            ) from exc
        names: list[str] = []
        for entry in entries:
            name = entry.name
            if name.startswith(".") or not name.endswith(".txt"):
                continue
            path = safe_join(directory, name)
            if path.is_file():
                names.append(name)
        return sorted(names)

    def _read_revision(self, revision_id: str) -> InventoryRevision:
        if (
            not isinstance(revision_id, str)
            or revision_id == ""
            or "/" in revision_id
            or "\\" in revision_id
            or revision_id in (".", "..")
            or "\x00" in revision_id
        ):
            raise ValidationFailed(f"invalid inventory revision ID {revision_id!r}")
        try:
            path = safe_join(self._history_dir(), revision_id)
        except IntegrityError as exc:
            raise ValidationFailed(f"invalid inventory revision ID {revision_id!r}") from exc
        if not path.is_file():
            raise ValidationFailed(f"unknown inventory revision {revision_id!r}")
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
            mtime = path.stat().st_mtime
        except OSError as exc:
            raise IntegrityError(
                f"cannot read inventory revision {revision_id!r}: {exc}"
            ) from exc
        except UnicodeDecodeError as exc:
            raise IntegrityError(
                f"inventory revision {revision_id!r} is not valid UTF-8: {exc}"
            ) from exc
        digest = hashlib.sha256(raw).hexdigest()
        match = _REVISION_RE.fullmatch(revision_id)
        created_at = _compact_to_iso(match.group(2)) if match else None
        if created_at is None:
            created_at = (
                datetime.fromtimestamp(mtime, timezone.utc)
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z")
            )
        return InventoryRevision(
            revision_id=revision_id,
            sha256=digest,
            created_at=created_at,
            text=text,
        )

    def _write_revision(self, text: str) -> InventoryRevision:
        directory = self._history_dir()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise IntegrityError(
                f"cannot create inventory history directory {directory}: {exc}"
            ) from exc
        max_sequence = 0
        for name in self._history_file_names():
            match = _REVISION_SEQ_RE.match(name)
            if match:
                max_sequence = max(max_sequence, int(match.group(1)))
        iso_now = utc_now()
        compact = _compact_utc(iso_now)
        digest = _sha256_text(text)
        sequence = max_sequence + 1
        while True:
            revision_id = f"{sequence:06d}-{compact}-{digest[:12]}.txt"
            target = directory / revision_id
            if not target.exists():
                break
            sequence += 1
        atomic_write_text(target, text)
        return InventoryRevision(
            revision_id=revision_id,
            sha256=digest,
            created_at=iso_now,
            text=text,
        )

    def history(self) -> tuple[InventoryRevision, ...]:
        """Return stored prior inventory revisions, newest first."""

        revisions = [self._read_revision(name) for name in self._history_file_names()]
        return tuple(reversed(revisions))

    # ---- transactional inventory commit -------------------------------

    def _commit_inventory(
        self,
        before_assets: Sequence[AssetDefinition],
        new_assets: Sequence[AssetDefinition],
        expected_hash: str,
        *,
        action: str,
        event_type: str = "inventory.updated",
        payload: Mapping[str, Any] | None = None,
        actor: str | None = None,
        new_config: ProjectConfig | None = None,
    ) -> str:
        self._require_writable()
        current_hash = self._expect_inventory_hash(expected_hash)
        previous_bytes = self._read_inventory_bytes()
        try:
            previous_text = previous_bytes.decode("utf-8")
        except UnicodeDecodeError:
            # Explicit whole-text replacement is the recovery path for an
            # externally damaged inventory; retain a lossy history copy.
            previous_text = previous_bytes.decode("utf-8", errors="replace")
        if hashlib.sha256(previous_bytes).hexdigest() != current_hash:
            raise ConflictError("inventory changed while it was being read")

        current_config = self.store.load_config()
        target_config = new_config if new_config is not None else current_config
        new_assets_tuple = tuple(new_assets)
        new_text = write_inventory(new_assets_tuple)
        _, diagnostics = self._parse_text(new_text, target_config)
        if diagnostics:
            raise ValidationFailed(_format_diagnostics(diagnostics))
        new_hash = _sha256_text(new_text)

        state_updates = self._drift_state_updates(
            before_assets,
            new_assets_tuple,
            configuration_affects_approval=(
                configuration_drift(current_config, new_config).affects_approval
                if new_config is not None
                else False
            ),
        )

        config_old_bytes: bytes | None = None
        if new_config is not None:
            project_path = self.store.paths.project
            try:
                config_old_bytes = project_path.read_bytes()
            except OSError as exc:
                raise IntegrityError(f"cannot read project config {project_path}: {exc}") from exc

        revision: InventoryRevision | None = None
        history_path: Path | None = None
        revision = self._write_revision(previous_text)
        history_path = self._history_dir() / revision.revision_id

        config_written = False
        inventory_written = False
        states_written: list[tuple[str, bytes]] = []
        try:
            if new_config is not None:
                self.store.save_config(new_config)
                config_written = True
            atomic_write_text(self.store.paths.inventory, new_text)
            inventory_written = True
            for set_id, state in state_updates:
                state_path = self.store.paths.state_file(set_id)
                try:
                    old_state_bytes = state_path.read_bytes()
                except OSError as exc:
                    raise IntegrityError(
                        f"cannot read set state {state_path}: {exc}"
                    ) from exc
                self.store.save_state(set_id, state)
                states_written.append((set_id, old_state_bytes))

            event_payload: dict[str, Any] = dict(payload or {})
            event_payload.update(
                {
                    "action": action,
                    "previous_hash": current_hash,
                    "new_hash": new_hash,
                }
            )
            if new_config is not None:
                event_payload["config_hash"] = self.store.config_hash()
            if revision is not None:
                event_payload["revision_id"] = revision.revision_id
            event = Event(
                id=f"evt-{uuid4().hex}",
                type=event_type,
                actor=actor,
                payload=event_payload,
            )
            self.store.append_event(event)
        except BaseException:
            for set_id, old_state_bytes in reversed(states_written):
                try:
                    atomic_write_bytes(self.store.paths.state_file(set_id), old_state_bytes)
                except Exception:
                    pass
            if inventory_written:
                try:
                    atomic_write_bytes(self.store.paths.inventory, previous_bytes)
                except Exception:
                    pass
            if config_written and config_old_bytes is not None:
                try:
                    atomic_write_bytes(self.store.paths.project, config_old_bytes)
                except Exception:
                    pass
            if history_path is not None:
                try:
                    history_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        return new_hash

    # ---- asset mutations ----------------------------------------------

    def update_asset(
        self,
        asset: AssetDefinition,
        expected_hash: str,
        *,
        actor: str | None = None,
    ) -> str:
        self._require_writable()
        if not isinstance(asset, AssetDefinition):
            raise ValidationFailed("asset must be an AssetDefinition")
        self._expect_inventory_hash(expected_hash)
        config, _, _, before_assets = self._load_current()
        existing = next((item for item in before_assets if item.id == asset.id), None)
        if existing is None:
            raise ValidationFailed(f"unknown asset {asset.id!r}")
        drift = specification_drift(existing, asset)
        new_assets = tuple(
            asset if item.id == asset.id else item for item in before_assets
        )
        self._validate_assets(new_assets, config)
        return self._commit_inventory(
            before_assets,
            new_assets,
            expected_hash,
            action="update_asset",
            payload={
                "asset_id": asset.id,
                "changed_fields": list(drift.changed_fields),
                "affects_approval": drift.affects_approval,
            },
            actor=actor,
        )

    def create_asset(
        self,
        asset: AssetDefinition,
        expected_hash: str,
        *,
        actor: str | None = None,
    ) -> str:
        """Append a new asset definition through the transactional commit path."""

        self._require_writable()
        if not isinstance(asset, AssetDefinition):
            raise ValidationFailed("asset must be an AssetDefinition")
        self._expect_inventory_hash(expected_hash)
        config, _, _, before_assets = self._load_current()
        if any(item.id == asset.id for item in before_assets):
            raise ConflictError(f"asset ID {asset.id!r} already exists")
        new_assets = before_assets + (asset,)
        self._validate_assets(new_assets, config)
        return self._commit_inventory(
            before_assets,
            new_assets,
            expected_hash,
            action="create_asset",
            payload={"asset_id": asset.id},
            actor=actor,
        )

    def replace_inventory(
        self,
        text: str,
        expected_hash: str,
        *,
        actor: str | None = None,
    ) -> str:
        """Validate and commit a complete inventory text replacement.

        The previous canonical text is retained in history, canonical output is
        written atomically, drift/state updates and an event are recorded, and
        rollback applies on any failure.  Assets with production blockers may
        not be removed by the replacement.
        """

        self._require_writable()
        if not isinstance(text, str):
            raise ValidationFailed("inventory text must be a string")
        self._expect_inventory_hash(expected_hash)
        config, raw_before, previous_text, before_assets, previous_diagnostics = (
            self._load_current_lenient()
        )
        raw = raw_before
        if previous_diagnostics:
            # An externally damaged inventory can still be repaired by an
            # explicitly valid replacement, but never silently drop any asset
            # that retains production history or is referenced elsewhere.
            import re as _re

            heading_ids = set(
                _re.findall(r"(?m)^## Asset ([A-Za-z0-9][A-Za-z0-9._-]*)\s*$", previous_text)
            )
            parsed_before = {asset.id for asset in before_assets}
            result_preview = parse_inventory(text, groups=config.groups)
            after_ids_preview = {asset.id for asset in result_preview.assets}
            for removed_id in sorted(
                (heading_ids | parsed_before) - after_ids_preview
            ):
                existing = next(
                    (asset for asset in before_assets if asset.id == removed_id),
                    None,
                )
                if existing is not None:
                    blocker = self._production_blocker(
                        removed_id, config, before_assets
                    )
                else:
                    blocker = self._production_blocker_without_inventory(
                        removed_id, before_assets
                    )
                if blocker is not None:
                    raise ConflictError(
                        f"cannot remove asset {removed_id!r}: it has {blocker}"
                    )
        result = parse_inventory(text, groups=config.groups)
        if result.diagnostics:
            raise ValidationFailed(_format_diagnostics(result.diagnostics))
        after_assets = result.assets
        before_ids = {asset.id for asset in before_assets}
        if previous_diagnostics:
            import re as _re

            before_ids |= set(
                _re.findall(r"(?m)^## Asset ([A-Za-z0-9][A-Za-z0-9._-]*)\s*$", previous_text)
            )
        after_ids = {asset.id for asset in after_assets}
        for removed_id in sorted(before_ids - after_ids):
            blocker = self._production_blocker(removed_id, config, before_assets)
            if blocker is None:
                blocker = self._production_blocker_without_inventory(
                    removed_id, before_assets
                )
            if blocker is not None:
                raise ConflictError(
                    f"cannot remove asset {removed_id!r}: it has {blocker}"
                )
        del raw
        return self._commit_inventory(
            before_assets,
            after_assets,
            expected_hash,
            action="raw_save",
            payload={},
            actor=actor,
        )

    def rename_asset(
        self,
        old_id: str,
        new_id: str,
        expected_hash: str,
        *,
        actor: str | None = None,
    ) -> str:
        self._require_writable()
        self._expect_inventory_hash(expected_hash)
        old_validated = validate_asset_id(old_id)
        new_validated = validate_asset_id(new_id)
        if old_validated == new_validated:
            raise ValidationFailed("new asset ID must differ from the current ID")
        config, _, _, before_assets = self._load_current()
        asset = next((item for item in before_assets if item.id == old_validated), None)
        if asset is None:
            raise ValidationFailed(f"unknown asset {old_validated!r}")
        if any(item.id == new_validated for item in before_assets):
            raise ConflictError(f"asset ID {new_validated!r} already exists")
        blocker = self._production_blocker(old_validated, config, before_assets)
        if blocker is not None:
            raise ConflictError(
                f"cannot rename asset {old_validated!r}: it has {blocker}"
            )
        renamed = replace(asset, id=new_validated)
        new_assets = tuple(
            renamed if item.id == old_validated else item for item in before_assets
        )
        self._validate_assets(new_assets, config)
        return self._commit_inventory(
            before_assets,
            new_assets,
            expected_hash,
            action="rename_asset",
            payload={"old_id": old_validated, "new_id": new_validated},
            actor=actor,
        )

    def delete_asset(
        self,
        asset_id: str,
        expected_hash: str,
        *,
        actor: str | None = None,
    ) -> str:
        self._require_writable()
        self._expect_inventory_hash(expected_hash)
        validated = validate_asset_id(asset_id)
        config, _, _, before_assets = self._load_current()
        if not any(item.id == validated for item in before_assets):
            raise ValidationFailed(f"unknown asset {validated!r}")
        blocker = self._production_blocker(validated, config, before_assets)
        if blocker is not None:
            raise ConflictError(
                f"cannot delete asset {validated!r}: it has {blocker}"
            )
        new_assets = tuple(item for item in before_assets if item.id != validated)
        self._validate_assets(new_assets, config)
        return self._commit_inventory(
            before_assets,
            new_assets,
            expected_hash,
            action="delete_asset",
            payload={"asset_id": validated},
            actor=actor,
        )

    def reorder(
        self,
        asset_ids: Sequence[str],
        expected_hash: str,
        *,
        actor: str | None = None,
    ) -> str:
        self._require_writable()
        self._expect_inventory_hash(expected_hash)
        if isinstance(asset_ids, (str, bytes)) or not isinstance(asset_ids, Sequence):
            raise ValidationFailed("reorder requires a sequence of asset IDs")
        ordered_ids = tuple(asset_ids)
        if any(not isinstance(asset_id, str) for asset_id in ordered_ids):
            raise ValidationFailed("reorder asset IDs must be strings")
        validated_ids = tuple(validate_asset_id(asset_id) for asset_id in ordered_ids)
        config, _, _, before_assets = self._load_current()
        by_id = {item.id: item for item in before_assets}
        if len(validated_ids) != len(set(validated_ids)):
            raise ValidationFailed("reorder list contains duplicate asset IDs")
        if set(validated_ids) != set(by_id):
            missing = sorted(set(by_id) - set(validated_ids))
            unknown = sorted(set(validated_ids) - set(by_id))
            details: list[str] = []
            if missing:
                details.append(f"missing {', '.join(missing)}")
            if unknown:
                details.append(f"unknown {', '.join(unknown)}")
            raise ValidationFailed(
                "reorder list must contain every asset exactly once: "
                + "; ".join(details)
            )
        new_assets = tuple(
            replace(by_id[asset_id], order=index * 10)
            for index, asset_id in enumerate(validated_ids, 1)
        )
        self._validate_assets(new_assets, config)
        return self._commit_inventory(
            before_assets,
            new_assets,
            expected_hash,
            action="reorder",
            payload={"asset_ids": list(validated_ids)},
            actor=actor,
        )

    def set_generate(
        self,
        asset_id: str,
        generate: bool,
        expected_hash: str,
        *,
        actor: str | None = None,
    ) -> str:
        self._require_writable()
        if not isinstance(generate, bool):
            raise ValidationFailed("generate must be a boolean")
        self._expect_inventory_hash(expected_hash)
        validated = validate_asset_id(asset_id)
        config, _, _, before_assets = self._load_current()
        existing = next((item for item in before_assets if item.id == validated), None)
        if existing is None:
            raise ValidationFailed(f"unknown asset {validated!r}")
        updated = replace(existing, generate=generate)
        new_assets = tuple(
            updated if item.id == validated else item for item in before_assets
        )
        self._validate_assets(new_assets, config)
        return self._commit_inventory(
            before_assets,
            new_assets,
            expected_hash,
            action="set_generate",
            payload={"asset_id": validated, "generate": generate},
            actor=actor,
        )

    def restore(
        self,
        revision_id: str,
        expected_hash: str,
        *,
        confirmed: bool = False,
        actor: str | None = None,
    ) -> str:
        self._require_writable()
        if confirmed is not True:
            raise ConflictError("restoring an inventory revision requires confirmation")
        self._expect_inventory_hash(expected_hash)
        config, _, _, before_assets = self._load_current()
        revision = self._read_revision(revision_id)
        after_assets, diagnostics = self._parse_text(revision.text, config)
        if diagnostics:
            raise ValidationFailed(
                "inventory revision is not valid for current group definitions: "
                + _format_diagnostics(diagnostics)
            )
        before_ids = {asset.id for asset in before_assets}
        after_ids = {asset.id for asset in after_assets}
        for removed_id in sorted(before_ids - after_ids):
            blocker = self._production_blocker(removed_id, config, before_assets)
            if blocker is not None:
                raise ConflictError(
                    f"cannot restore: removing asset {removed_id!r} would discard {blocker}"
                )
        return self._commit_inventory(
            before_assets,
            after_assets,
            expected_hash,
            action="restore",
            event_type="inventory.restored",
            payload={
                "revision_id": revision.revision_id,
                "restored_hash": revision.sha256,
            },
            actor=actor,
        )

    # ---- group operations ---------------------------------------------

    def upsert_group(
        self,
        group: GroupDefinition,
        expected_config_hash: str,
        *,
        actor: str | None = None,
    ) -> str:
        self._require_writable()
        if not isinstance(group, GroupDefinition):
            raise ValidationFailed("group must be a GroupDefinition")
        self._expect_config_hash(expected_config_hash)
        config = self.store.load_config()
        groups = list(config.groups)
        index = next(
            (position for position, existing in enumerate(groups) if existing.id == group.id),
            None,
        )
        if index is None:
            action = "created"
            groups.append(group)
        else:
            action = "updated"
            groups[index] = group
        new_config = replace(config, groups=tuple(groups))
        project_path = self.store.paths.project
        try:
            old_bytes = project_path.read_bytes()
        except OSError as exc:
            raise IntegrityError(f"cannot read project config {project_path}: {exc}") from exc
        expected_new_hash = _sha256_text(dumps_json(new_config.to_dict()))
        config_written = False
        try:
            self.store.save_config(new_config)
            config_written = True
            event = Event(
                id=f"evt-{uuid4().hex}",
                type="group.updated",
                actor=actor,
                payload={
                    "action": action,
                    "group_id": group.id,
                    "display_name": group.display_name,
                    "aliases": list(group.aliases),
                    "description": group.description,
                    "previous_hash": expected_config_hash,
                    "new_hash": expected_new_hash,
                },
            )
            self.store.append_event(event)
        except BaseException:
            if config_written:
                try:
                    atomic_write_bytes(project_path, old_bytes)
                except Exception:
                    pass
            raise
        return expected_new_hash

    def delete_group(
        self,
        group_id: str,
        expected_config_hash: str,
        expected_inventory_hash: str,
        *,
        actor: str | None = None,
    ) -> str:
        self._require_writable()
        self._expect_config_hash(expected_config_hash)
        self._expect_inventory_hash(expected_inventory_hash)
        config, _, _, before_assets = self._load_current()
        if not isinstance(group_id, str) or group_id == "":
            raise ValidationFailed("group_id must be a non-empty string")
        if not any(group.id == group_id for group in config.groups):
            raise ValidationFailed(f"unknown group {group_id!r}")
        new_config = replace(
            config,
            groups=tuple(group for group in config.groups if group.id != group_id),
        )
        new_assets = tuple(
            replace(
                asset,
                groups=tuple(member for member in asset.groups if member != group_id),
            )
            for asset in before_assets
        )
        self._validate_assets(new_assets, new_config)
        removed_members = [
            asset.id
            for asset in before_assets
            if group_id in asset.groups
        ]
        return self._commit_inventory(
            before_assets,
            new_assets,
            expected_inventory_hash,
            action="delete_group",
            event_type="group.deleted",
            payload={
                "group_id": group_id,
                "affected_assets": removed_members,
                "previous_config_hash": expected_config_hash,
            },
            actor=actor,
            new_config=new_config,
        )
