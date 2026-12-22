"""Shared UI controllers for settings persistence and the read-only gate."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from assetgen.project.settings import AppSettings
from assetgen.ui.theme import ThemeManager
from assetgen.ui.workers import JobController, JobId

MAX_RECENT_PROJECTS = 10
LAST_PROJECT_STATE_KEY = "last_open_project"

__all__ = [
    "JobController",
    "JobId",
    "MAX_RECENT_PROJECTS",
    "MutationGate",
    "SettingsController",
]


class SettingsController:
    """Persist application settings changes without clobbering unknown JSON."""

    MAX_RECENT_PROJECTS = MAX_RECENT_PROJECTS

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings

    def save(self) -> None:
        # AppSettings.save merges unknown fields already on disk before writing.
        self.settings.save()

    def set_theme(self, mode: str) -> str:
        validated = ThemeManager.validate_mode(mode)
        self.settings.theme = validated
        self.save()
        return validated

    def update_window_state(self, changes: Mapping[str, Any]) -> dict[str, Any]:
        state = dict(self.settings.window_state)
        state.update(changes)
        self.settings.window_state = state
        self.save()
        return dict(state)

    def add_recent_project(self, path: Path | str) -> list[str]:
        normalized = str(Path(path).expanduser().resolve(strict=False))
        recent = [
            existing
            for existing in self.settings.recent_projects
            if existing != normalized
        ]
        recent.insert(0, normalized)
        self.settings.recent_projects = recent[: self.MAX_RECENT_PROJECTS]
        self.save()
        return list(self.settings.recent_projects)

    def remove_recent_project(self, path: Path | str) -> bool:
        normalized = str(Path(path).expanduser().resolve(strict=False))
        recent = [item for item in self.settings.recent_projects if item != normalized]
        if len(recent) == len(self.settings.recent_projects):
            return False
        self.settings.recent_projects = recent
        self.save()
        return True

    @property
    def last_project(self) -> str | None:
        value = self.settings.window_state.get(LAST_PROJECT_STATE_KEY)
        return value if isinstance(value, str) and value != "" else None

    def set_last_project(self, path: Path | str | None) -> str | None:
        state = dict(self.settings.window_state)
        if path is None:
            state.pop(LAST_PROJECT_STATE_KEY, None)
            normalized = None
        else:
            normalized = str(Path(path).expanduser().resolve(strict=False))
            state[LAST_PROJECT_STATE_KEY] = normalized
        self.settings.window_state = state
        self.save()
        return normalized

    def set_viewer(self, viewer: str | None) -> str | None:
        text = viewer.strip() if isinstance(viewer, str) else None
        self.settings.viewer = text if text else None
        self.save()
        return self.settings.viewer

    def update_application_settings(
        self,
        *,
        provider: Any,
        base_url: Any,
        model_id: Any,
        theme: Any,
        viewer: Any,
    ) -> dict[str, Any]:
        """Validate and persist the editable settings as one atomic update.

        Candidates are normalized before assignment; validation remains in
        ``AppSettings.save``.  On any failure the previous in-memory values are
        restored so callers never observe a partially applied update.
        """

        def _trim_required(value: Any) -> Any:
            return value.strip() if isinstance(value, str) else value

        def _trim_optional(value: Any) -> Any:
            if isinstance(value, str):
                text = value.strip()
                return text or None
            return value

        candidates = {
            "provider": _trim_required(provider),
            "base_url": _trim_optional(base_url),
            "model_id": _trim_optional(model_id),
            "theme": _trim_required(theme),
            "viewer": _trim_optional(viewer),
        }
        previous = {name: getattr(self.settings, name) for name in candidates}
        try:
            for name, value in candidates.items():
                setattr(self.settings, name, value)
            self.save()
        except Exception:
            for name, value in previous.items():
                setattr(self.settings, name, value)
            raise
        return {name: getattr(self.settings, name) for name in candidates}


@dataclass
class _GateEntry:
    target: Any
    writable_enabled: bool
    original_tooltip: str
    has_tooltip: bool


class MutationGate(QObject):
    """Central read-only/writable gate for mutating UI controls.

    Workspace code registers every mutating ``QWidget`` or ``QAction`` here.
    When the gate is read-only (for example, the project is also open in a
    second instance), every registered target is disabled with explanatory
    tooltip text.  Restoring writable mode restores each target's intended
    enabled state and original tooltip.
    """

    changed = Signal(bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._read_only = False
        self._reason = ""
        self._entries: dict[int, _GateEntry] = {}

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def can_mutate(self) -> bool:
        return not self._read_only

    @property
    def reason(self) -> str:
        return self._reason

    def register(self, target: Any) -> Any:
        key = id(target)
        if key not in self._entries:
            has_tooltip = hasattr(target, "toolTip") and hasattr(target, "setToolTip")
            original_tooltip = target.toolTip() if has_tooltip else ""
            writable_enabled = bool(target.isEnabled())
            self._entries[key] = _GateEntry(
                target=target,
                writable_enabled=writable_enabled,
                original_tooltip=original_tooltip,
                has_tooltip=has_tooltip,
            )
        entry = self._entries[key]
        self._apply_entry(entry)
        return target

    def unregister(self, target: Any) -> None:
        entry = self._entries.pop(id(target), None)
        if entry is None:
            return
        self._restore_entry(entry)

    def set_writable_enabled(self, target: Any, enabled: bool) -> None:
        entry = self._entries.get(id(target))
        if entry is None:
            return
        entry.writable_enabled = bool(enabled)
        if not self._read_only:
            self._apply_entry(entry)

    def is_registered(self, target: Any) -> bool:
        return id(target) in self._entries

    def writable_enabled(self, target: Any) -> bool | None:
        entry = self._entries.get(id(target))
        if entry is None:
            return None
        return bool(entry.writable_enabled)

    def set_original_tooltip(self, target: Any, tooltip: str) -> None:
        """Update a registered target's writable-state tooltip."""

        text = str(tooltip)
        entry = self._entries.get(id(target))
        if entry is None:
            if hasattr(target, "setToolTip"):
                target.setToolTip(text)
            return
        if not entry.has_tooltip:
            return
        entry.original_tooltip = text
        if not self._read_only:
            target.setToolTip(text)

    def registered_targets(self) -> tuple[Any, ...]:
        return tuple(entry.target for entry in self._entries.values())

    def set_read_only(self, read_only: bool, reason: str = "") -> None:
        new_state = bool(read_only)
        new_reason = str(reason)
        changed = new_state != self._read_only or new_reason != self._reason
        self._read_only = new_state
        self._reason = new_reason
        for entry in list(self._entries.values()):
            self._apply_entry(entry)
        if changed:
            self.changed.emit(self._read_only)

    def _apply_entry(self, entry: _GateEntry) -> None:
        target = entry.target
        try:
            if self._read_only:
                target.setEnabled(False)
                if entry.has_tooltip and self._reason:
                    target.setToolTip(self._reason)
            else:
                self._restore_entry(entry)
        except RuntimeError:
            # The underlying C++ object was already deleted by Qt.
            self._entries.pop(id(target), None)

    def _restore_entry(self, entry: _GateEntry) -> None:
        target = entry.target
        try:
            target.setEnabled(entry.writable_enabled)
            if entry.has_tooltip:
                target.setToolTip(entry.original_tooltip)
        except RuntimeError:
            self._entries.pop(id(target), None)
