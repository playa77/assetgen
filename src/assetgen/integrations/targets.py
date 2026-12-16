"""Machine-local external target links stored only in application settings."""

from __future__ import annotations

import hashlib
from pathlib import Path

from assetgen.domain.errors import ValidationFailed
from assetgen.integrations.base import TargetLink
from assetgen.project.settings import AppSettings


def target_fingerprint(root: Path | str) -> str:
    """Return a deterministic portable fingerprint for a folder target root.

    The fingerprint identifies a sync lineage without storing the absolute
    root path in project metadata.
    """

    try:
        path = Path(root).expanduser()
    except TypeError as exc:
        raise ValidationFailed("target root must be an absolute path") from exc
    if not path.is_absolute():
        raise ValidationFailed("target root must be an absolute path")
    try:
        resolved = path.resolve(strict=False)
    except OSError as exc:
        raise ValidationFailed(
            f"cannot resolve target root {path}: {exc}"
        ) from exc
    return hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()


def _require_key(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValidationFailed(f"{name} must be a string")
    if value.strip() == "":
        raise ValidationFailed(f"{name} must not be empty")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValidationFailed(f"{name} must not contain control characters")
    return value


class TargetService:
    """Connect, inspect, and disconnect external targets via app settings."""

    fingerprint = staticmethod(target_fingerprint)

    def __init__(self, settings: AppSettings | Path | str) -> None:
        if isinstance(settings, AppSettings):
            self.settings = settings
        elif isinstance(settings, (str, Path)):
            self.settings = AppSettings.load(settings)
        else:
            raise ValidationFailed(
                "TargetService requires AppSettings or a settings path"
            )

    def connect(
        self,
        project_uuid: str,
        adapter_id: str,
        root: Path | str,
        fingerprint: str,
    ) -> TargetLink:
        """Persist one absolute target root in application settings only."""

        project_key = _require_key("project_uuid", project_uuid)
        adapter_key = _require_key("adapter_id", adapter_id)
        fingerprint_key = _require_key("fingerprint", fingerprint)
        try:
            root_path = Path(root).expanduser()
        except TypeError as exc:
            raise ValidationFailed("target root must be an absolute path") from exc
        if not root_path.is_absolute():
            raise ValidationFailed("target root must be an absolute path")
        if not root_path.is_dir():
            raise ValidationFailed(
                f"target root {root_path} must be an existing directory"
            )
        previous = self.settings.get_external_root(project_key, adapter_key)
        self.settings.set_external_root(project_key, adapter_key, root_path)
        try:
            self.settings.save()
        except BaseException:
            if previous is None:
                self.settings.remove_external_root(project_key, adapter_key)
            else:
                self.settings.set_external_root(project_key, adapter_key, previous)
            raise
        return TargetLink(
            project_uuid=project_key,
            adapter_id=adapter_key,
            root=root_path,
            fingerprint=fingerprint_key,
        )

    def disconnect(self, project_uuid: str, adapter_id: str) -> bool:
        """Remove a target link without touching any external files."""

        project_key = _require_key("project_uuid", project_uuid)
        adapter_key = _require_key("adapter_id", adapter_id)
        previous = self.settings.get_external_root(project_key, adapter_key)
        if previous is None:
            return False
        self.settings.remove_external_root(project_key, adapter_key)
        try:
            self.settings.save()
        except BaseException:
            self.settings.set_external_root(project_key, adapter_key, previous)
            raise
        return True

    def current(
        self,
        project_uuid: str,
        adapter_id: str,
        fingerprint: str | None = None,
    ) -> TargetLink | None:
        """Return the linked target for this machine, or ``None`` if unlinked.

        When ``fingerprint`` is omitted, the deterministic folder-target
        fingerprint for the stored root is used.  Adapters with their own
        validation fingerprint pass it explicitly.
        """

        project_key = _require_key("project_uuid", project_uuid)
        adapter_key = _require_key("adapter_id", adapter_id)
        root = self.settings.get_external_root(project_key, adapter_key)
        if root is None:
            return None
        if fingerprint is None:
            fingerprint_key = target_fingerprint(root)
        else:
            fingerprint_key = _require_key("fingerprint", fingerprint)
        return TargetLink(
            project_uuid=project_key,
            adapter_id=adapter_key,
            root=Path(root),
            fingerprint=fingerprint_key,
        )
