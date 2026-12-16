"""Template list, save-current-as-template, and instantiate-new-project UI."""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.errors import AssetGenError, IntegrityError
from assetgen.domain.project import ProjectConfig
from assetgen.formats.inventory import parse_inventory
from assetgen.formats.jsonio import dumps_json, read_json
from assetgen.project.atomic import atomic_write_text
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.project.templates import (
    TEMPLATE_FILES,
    TEMPLATE_INVENTORY_FILENAME,
    TEMPLATE_MANIFEST_FILENAME,
    TEMPLATE_PROJECT_FILENAME,
    TemplateManifest,
    TemplateService,
)
from assetgen.ui.controllers import MutationGate
from assetgen.ui.theme import ThemeManager

__all__ = [
    "TemplateEntry",
    "TemplatePicker",
    "default_templates_dir",
    "template_folder_slug",
]

TEMPLATE_SUFFIX = ".assetgen-template"
_SAFE_FOLDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def template_folder_slug(name: str) -> str:
    """Return a safe portable folder stem for a template name."""

    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip().lower())
    slug = slug.strip("-._")
    if not slug:
        slug = "template"
    return slug


def default_templates_dir(settings: AppSettings | None = None) -> Path:
    if settings is not None:
        return Path(settings.path).parent / "templates"
    try:
        from platformdirs import user_data_dir

        return Path(user_data_dir("AssetGen", appauthor=False)) / "templates"
    except Exception:
        return Path.home() / ".assetgen" / "templates"


@dataclass(frozen=True, slots=True)
class TemplateEntry:
    """One template directory listed by the picker."""

    path: Path
    name: str
    manifest: TemplateManifest | None
    valid: bool
    error: str | None = None

    @property
    def folder_name(self) -> str:
        return self.path.name


class TemplatePicker(QWidget):
    """List user templates and save or instantiate portable templates."""

    templates_changed = Signal()
    template_saved = Signal(str)
    project_instantiated = Signal(str)
    error_occurred = Signal(str)
    status_message = Signal(str)

    def __init__(
        self,
        store: ProjectStore | None = None,
        mutation_gate: MutationGate | None = None,
        parent: QWidget | None = None,
        *,
        templates_dir: Path | str | None = None,
        settings: AppSettings | None = None,
        confirm: Callable[[str], bool] | None = None,
        actor: str = "Operator",
        service: Any = TemplateService,
    ) -> None:
        super().__init__(parent)
        self._owns_gate = mutation_gate is None
        self._gate = mutation_gate if mutation_gate is not None else MutationGate(self)
        self.mutation_gate = self._gate
        self.actor = actor if isinstance(actor, str) and actor.strip() else "Operator"
        self.confirm = confirm
        self._service = service
        self._store: ProjectStore | None = None
        self._settings = settings
        self._templates_dir = (
            Path(templates_dir).expanduser()
            if templates_dir is not None
            else default_templates_dir(settings)
        )
        self._entries: tuple[TemplateEntry, ...] = ()
        self.last_instantiated_store: ProjectStore | None = None

        self._build_ui()
        self._connect_signals()
        if store is not None:
            self.attach_project(store)
        self.refresh()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    @property
    def templates_dir(self) -> Path:
        return self._templates_dir

    @property
    def store(self) -> ProjectStore | None:
        return self._store

    def _build_ui(self) -> None:
        tokens = ThemeManager.current_tokens()
        self.setObjectName("templatePicker")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.templates_heading = QLabel("User templates")
        self.templates_heading.setObjectName("templatesHeadingLabel")
        top.addWidget(self.templates_heading)
        top.addStretch(1)
        self.refresh_templates_button = QPushButton("Refresh templates")
        self.refresh_templates_button.setObjectName("refreshTemplatesButton")
        self.rename_template_button = QPushButton("Rename selected template")
        self.rename_template_button.setObjectName("renameTemplateButton")
        self.delete_template_button = QPushButton("Delete selected template")
        self.delete_template_button.setObjectName("deleteTemplateButton")
        top.addWidget(self.refresh_templates_button)
        top.addWidget(self.rename_template_button)
        top.addWidget(self.delete_template_button)
        layout.addLayout(top)

        self.templates_list_widget = QListWidget(self)
        self.templates_list_widget.setObjectName("templatesListWidget")
        self.templates_list_widget.setAccessibleName("Templates")
        self.templates_list_widget.setMaximumHeight(140)
        layout.addWidget(self.templates_list_widget)
        self.templates_list = self.templates_list_widget

        self.template_details_label = QLabel("No template selected.")
        self.template_details_label.setObjectName("templateDetailsLabel")
        self.template_details_label.setWordWrap(True)
        self.template_details_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.template_details_label)

        save_row = QHBoxLayout()
        save_row.setSpacing(6)
        self.template_name_input = QLineEdit()
        self.template_name_input.setObjectName("templateNameInput")
        self.template_name_input.setAccessibleName("Template name")
        self.template_name_input.setPlaceholderText("Template name")
        self.save_template_button = QPushButton("Save current project as template")
        self.save_template_button.setObjectName("saveTemplateButton")
        save_row.addWidget(QLabel("Template name:"))
        save_row.addWidget(self.template_name_input, 1)
        save_row.addWidget(self.save_template_button)
        layout.addLayout(save_row)

        instantiate_grid = QGridLayout()
        instantiate_grid.setContentsMargins(0, 0, 0, 0)
        instantiate_grid.setHorizontalSpacing(6)
        instantiate_grid.setVerticalSpacing(4)
        self.project_name_input = QLineEdit()
        self.project_name_input.setObjectName("templateProjectNameInput")
        self.project_name_input.setAccessibleName("New project name")
        self.project_name_input.setPlaceholderText("New project name")
        self.project_directory_input = QLineEdit()
        self.project_directory_input.setObjectName("templateProjectDirectoryInput")
        self.project_directory_input.setAccessibleName("New project directory")
        self.project_directory_input.setPlaceholderText(
            "New project directory (for example /path/Name.assetgen)"
        )
        self.instantiate_button = QPushButton("Create project from template")
        self.instantiate_button.setObjectName("instantiateTemplateButton")
        self.instantiate_button.setProperty("primary", True)
        instantiate_grid.addWidget(QLabel("New project name:"), 0, 0)
        instantiate_grid.addWidget(self.project_name_input, 0, 1)
        instantiate_grid.addWidget(QLabel("New project directory:"), 1, 0)
        instantiate_grid.addWidget(self.project_directory_input, 1, 1)
        instantiate_grid.addWidget(self.instantiate_button, 2, 0, 1, 2)
        instantiate_grid.setColumnStretch(1, 1)
        layout.addLayout(instantiate_grid)

        self.error_label = QLabel("")
        self.error_label.setObjectName("templateErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {tokens['danger']};")
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)
        self.status_label = QLabel("")
        self.status_label.setObjectName("templateStatusLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {tokens['success']};")
        self.status_label.setVisible(False)
        layout.addWidget(self.status_label)
        layout.addStretch(1)

        for target in (
            self.template_name_input,
            self.save_template_button,
            self.project_name_input,
            self.project_directory_input,
            self.instantiate_button,
            self.rename_template_button,
            self.delete_template_button,
        ):
            self._gate.register(target)

    def _connect_signals(self) -> None:
        self.refresh_templates_button.clicked.connect(
            lambda _checked=False: self.refresh()
        )
        self.save_template_button.clicked.connect(
            lambda _checked=False: self.save_current_project_as_template()
        )
        self.instantiate_button.clicked.connect(
            lambda _checked=False: self.instantiate_selected()
        )
        self.rename_template_button.clicked.connect(
            lambda _checked=False: self.rename_template()
        )
        self.delete_template_button.clicked.connect(
            lambda _checked=False: self.delete_template()
        )
        self.templates_list_widget.currentItemChanged.connect(
            self._on_template_selected
        )
        self.project_directory_input.textChanged.connect(
            lambda _text: self._update_action_enabled()
        )
        self.project_name_input.textChanged.connect(
            lambda _text: self._update_action_enabled()
        )

    # ------------------------------------------------------------------
    # State and gating
    # ------------------------------------------------------------------

    def attach_project(self, store: ProjectStore) -> None:
        if not isinstance(store, ProjectStore):
            raise TypeError("TemplatePicker requires a ProjectStore")
        self._store = store
        self._update_action_enabled()

    set_project = attach_project

    def mutation_block_reason(self, *, require_store: bool = False) -> str | None:
        if require_store and self._store is None:
            return "No project is open."
        if not self._gate.can_mutate:
            reason = self._gate.reason.strip() if isinstance(self._gate.reason, str) else ""
            if reason:
                return f"Project is open read-only: {reason}"
            return "Project is open read-only."
        if self._store is not None and not self._store.writable:
            return "Project is open read-only."
        return None

    def _update_action_enabled(self) -> None:
        store_ok = self._store is not None and self._store.writable
        project_mutable = (
            self._gate.can_mutate
            and (self._store is None or self._store.writable)
        )
        self._gate.set_writable_enabled(
            self.template_name_input, bool(store_ok and self._gate.can_mutate)
        )
        self._gate.set_writable_enabled(
            self.save_template_button, bool(store_ok and self._gate.can_mutate)
        )
        self._gate.set_writable_enabled(
            self.project_name_input, bool(project_mutable)
        )
        self._gate.set_writable_enabled(
            self.project_directory_input, bool(project_mutable)
        )
        has_template = self._selected_entry() is not None or bool(self._entries)
        self._gate.set_writable_enabled(
            self.instantiate_button, bool(project_mutable and has_template)
        )
        has_selected = self._selected_entry() is not None
        self._gate.set_writable_enabled(
            self.rename_template_button, bool(project_mutable and has_selected)
        )
        self._gate.set_writable_enabled(
            self.delete_template_button, bool(project_mutable and has_selected)
        )

    def _set_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))
        self.status_label.clear()
        self.status_label.setVisible(False)
        if message:
            self.error_occurred.emit(message)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.status_label.setVisible(bool(message))

    def _clear_messages(self) -> None:
        self.error_label.clear()
        self.error_label.setVisible(False)
        self.status_label.clear()
        self.status_label.setVisible(False)

    # ------------------------------------------------------------------
    # Listing and loading templates
    # ------------------------------------------------------------------

    def templates(self) -> tuple[TemplateEntry, ...]:
        return self._entries

    def _contained_template_path(self, path: Path) -> bool:
        candidate = Path(path).expanduser()
        if candidate.is_symlink() or not candidate.is_dir():
            return False
        if not candidate.name.endswith(TEMPLATE_SUFFIX):
            return False
        try:
            root = self._templates_dir.expanduser().resolve()
            resolved = candidate.resolve()
        except OSError:
            return False
        return resolved.parent == root and resolved != root

    def _describe_template(self, child: Path) -> TemplateEntry:
        if child.is_symlink() or not child.is_dir():
            return TemplateEntry(
                path=child,
                name=child.name,
                manifest=None,
                valid=False,
                error="template is not a directory",
            )
        manifest_path = child / TEMPLATE_MANIFEST_FILENAME
        if not manifest_path.is_file():
            return TemplateEntry(
                path=child,
                name=child.name,
                manifest=None,
                valid=False,
                error="template.json is missing",
            )
        try:
            child_entries = sorted(path.name for path in child.iterdir())
            if set(child_entries) != set(TEMPLATE_FILES):
                missing = sorted(set(TEMPLATE_FILES) - set(child_entries))
                extra = sorted(set(child_entries) - set(TEMPLATE_FILES))
                details: list[str] = []
                if missing:
                    details.append("missing " + ", ".join(missing))
                if extra:
                    details.append("unexpected " + ", ".join(extra))
                raise ValueError(
                    "template directory must contain only template.json, "
                    "project.json, and inventory.txt: " + "; ".join(details)
                )
            raw = read_json(manifest_path)
            if not isinstance(raw, dict):
                raise ValueError("template.json must contain a JSON object")
            manifest = TemplateManifest.from_dict(raw)
            project_raw = read_json(child / TEMPLATE_PROJECT_FILENAME)
            if not isinstance(project_raw, dict):
                raise ValueError("template project.json must contain a JSON object")
            project_config = ProjectConfig.from_dict(project_raw)
            inventory_text = (child / TEMPLATE_INVENTORY_FILENAME).read_text(
                encoding="utf-8"
            )
            result = parse_inventory(inventory_text, groups=project_config.groups)
            if result.diagnostics:
                first = result.diagnostics[0]
                raise ValueError(
                    f"template inventory is invalid at line {first.line}: "
                    f"[{first.code}] {first.message}"
                )
        except Exception as exc:
            return TemplateEntry(
                path=child,
                name=child.name,
                manifest=None,
                valid=False,
                error=str(exc),
            )
        return TemplateEntry(
            path=child,
            name=manifest.name,
            manifest=manifest,
            valid=True,
        )

    def _scan(self) -> tuple[TemplateEntry, ...]:
        directory = self._templates_dir
        if not directory.is_dir():
            return ()
        try:
            children = sorted(directory.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            self._set_error(f"cannot list templates: {exc}")
            return ()
        entries: list[TemplateEntry] = []
        for child in children:
            if child.is_symlink() or not child.is_dir():
                continue
            if not child.name.endswith(TEMPLATE_SUFFIX):
                continue
            entries.append(self._describe_template(child))
        return tuple(entries)

    def refresh(self) -> tuple[TemplateEntry, ...]:
        selected_path = self._selected_path()
        try:
            entries = self._scan()
        except Exception as exc:
            self._set_error(str(exc))
            entries = ()
        self._entries = entries
        self.templates_list_widget.blockSignals(True)
        try:
            self.templates_list_widget.clear()
            for entry in entries:
                label = entry.name
                if not entry.valid:
                    label = f"{entry.name} (invalid)"
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, str(entry.path))
                if entry.error:
                    item.setToolTip(entry.error)
                self.templates_list_widget.addItem(item)
        finally:
            self.templates_list_widget.blockSignals(False)
        if selected_path is not None:
            self._select_path(selected_path)
        if self._selected_entry() is None and entries:
            self.templates_list_widget.setCurrentRow(0)
        if self._selected_entry() is None:
            self.template_details_label.setText("No template selected.")
        else:
            self._update_details(self._selected_entry())
        self._update_action_enabled()
        self.templates_changed.emit()
        return entries

    refresh_templates = refresh

    def _selected_path(self) -> Path | None:
        entry = self._selected_entry()
        return entry.path if entry is not None else None

    def _selected_entry(self) -> TemplateEntry | None:
        item = self.templates_list_widget.currentItem()
        if item is None:
            return None
        raw_path = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(raw_path, str):
            return None
        for entry in self._entries:
            if str(entry.path) == raw_path:
                return entry
        return None

    def _select_path(self, path: Path) -> bool:
        for row in range(self.templates_list_widget.count()):
            item = self.templates_list_widget.item(row)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == str(path):
                self.templates_list_widget.blockSignals(True)
                try:
                    self.templates_list_widget.setCurrentRow(row)
                finally:
                    self.templates_list_widget.blockSignals(False)
                entry = self._selected_entry()
                if entry is not None:
                    self._update_details(entry)
                    self._update_action_enabled()
                return True
        return False

    def _update_details(self, entry: TemplateEntry) -> None:
        lines = [entry.name, str(entry.path)]
        if entry.valid:
            lines.append("Valid template.")
        else:
            lines.append(f"Invalid template: {entry.error or 'unknown error'}")
        self.template_details_label.setText("\n".join(lines))

    def _on_template_selected(self, current: QListWidgetItem | None, _previous) -> None:
        entry = self._selected_entry()
        if entry is None:
            self.template_details_label.setText("No template selected.")
            self._update_action_enabled()
            return
        if not entry.valid:
            self._set_error(entry.error or "invalid template")
        else:
            self.error_label.clear()
            self.error_label.setVisible(False)
        self._update_details(entry)
        self._update_action_enabled()

    def select_template(self, reference: TemplateEntry | str | Path) -> TemplateEntry | None:
        entry = self._find_entry(reference)
        if entry is None:
            self._set_error(f"unknown template {reference!r}")
            return None
        self._select_path(entry.path)
        self._update_details(entry)
        if not entry.valid:
            self._set_error(entry.error or "invalid template")
        else:
            self.error_label.clear()
            self.error_label.setVisible(False)
        self._update_action_enabled()
        return entry

    load_template = select_template

    def _find_entry(
        self, reference: TemplateEntry | str | Path
    ) -> TemplateEntry | None:
        if isinstance(reference, TemplateEntry):
            for entry in self._entries:
                if entry.path == reference.path:
                    return entry
            return reference
        if isinstance(reference, Path):
            for entry in self._entries:
                if entry.path == reference or str(entry.path) == str(reference):
                    return entry
            return None
        text = str(reference)
        path_candidate = Path(text).expanduser()
        for entry in self._entries:
            if (
                entry.name == text
                or entry.path.name == text
                or str(entry.path) == text
                or entry.path == path_candidate
                or template_folder_slug(entry.name) == text
            ):
                return entry
        if path_candidate.exists():
            for entry in self._entries:
                if entry.path == path_candidate:
                    return entry
        return None

    def _resolve_template_path(
        self, reference: TemplateEntry | str | Path
    ) -> Path | None:
        if isinstance(reference, TemplateEntry):
            return reference.path
        if isinstance(reference, Path):
            return reference
        entry = self._find_entry(reference)
        if entry is not None:
            return entry.path
        candidate = Path(reference).expanduser()
        if candidate.exists():
            return candidate
        folder = self._templates_dir / reference
        if folder.exists():
            return folder
        with_suffix = self._templates_dir / f"{reference}{TEMPLATE_SUFFIX}"
        if with_suffix.exists():
            return with_suffix
        return None

    # ------------------------------------------------------------------
    # Save current project as template
    # ------------------------------------------------------------------

    def _safe_folder_name(self, folder_name: str) -> str:
        name = folder_name.strip()
        if not name.endswith(TEMPLATE_SUFFIX):
            name = f"{name}{TEMPLATE_SUFFIX}"
        if (
            name in ("", ".", "..")
            or "/" in name
            or "\\" in name
            or ".." in name
            or not name.endswith(TEMPLATE_SUFFIX)
            or _SAFE_FOLDER_RE.fullmatch(name) is None
        ):
            raise ValueError(f"invalid template folder name {folder_name!r}")
        return name

    def save_current_project_as_template(
        self,
        name: str | None = None,
        *,
        folder_name: str | None = None,
    ) -> Path | None:
        reason = self.mutation_block_reason(require_store=True)
        if reason is not None:
            self._set_error(reason)
            return None
        assert self._store is not None
        self._clear_messages()
        try:
            project_config = self._store.load_config()
        except AssetGenError as exc:
            self._set_error(str(exc))
            return None
        manifest_name = (
            name
            if name is not None
            else self.template_name_input.text().strip()
        )
        if manifest_name is None or manifest_name.strip() == "":
            manifest_name = project_config.name
        try:
            manifest = TemplateManifest(name=manifest_name)
            if folder_name is not None:
                folder = self._safe_folder_name(folder_name)
            else:
                folder = f"{template_folder_slug(manifest.name)}{TEMPLATE_SUFFIX}"
        except (AssetGenError, ValueError) as exc:
            self._set_error(str(exc))
            return None
        target = self._templates_dir / folder
        if target.exists():
            self._set_error(
                f"template {manifest.name!r} already exists at {target}; "
                "refusing to overwrite it."
            )
            return None
        try:
            self._templates_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._set_error(f"cannot create templates directory: {exc}")
            return None
        try:
            saved = self._service.save_template(
                self._store.root, target, name=manifest.name
            )
        except (AssetGenError, OSError) as exc:
            self._set_error(str(exc))
            return None
        saved_path = Path(saved)
        self._clear_messages()
        self.refresh()
        self._select_path(saved_path)
        entry = self._selected_entry()
        if entry is not None:
            self._update_details(entry)
        self._set_status(f"Saved template {manifest.name!r}.")
        self.template_saved.emit(str(saved_path))
        return saved_path

    save_template = save_current_project_as_template

    def _selected_or_find_entry(
        self, reference: TemplateEntry | str | Path | None
    ) -> TemplateEntry | None:
        if reference is None:
            return self._selected_entry()
        entry = self._find_entry(reference)
        if entry is not None:
            return entry
        if not isinstance(reference, (str, Path)):
            return None
        candidate = Path(reference).expanduser()
        if not candidate.is_absolute() and len(candidate.parts) == 1:
            candidate = self._templates_dir / candidate
        if not self._contained_template_path(candidate):
            return None
        return self._describe_template(candidate)

    def _lookup_failure_message(
        self, reference: TemplateEntry | str | Path | None, action: str
    ) -> str:
        if isinstance(reference, (str, Path)):
            candidate = Path(reference).expanduser()
            if candidate.exists() and not self._contained_template_path(candidate):
                return (
                    "template is outside the configured templates directory "
                    "or not a valid template directory"
                )
        return f"Select a template to {action}."

    def rename_template(
        self,
        reference: TemplateEntry | str | Path | None = None,
        new_name: str | None = None,
    ) -> Path | None:
        reason = self.mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return None
        entry = self._selected_or_find_entry(reference)
        if entry is None:
            self._set_error(self._lookup_failure_message(reference, "rename"))
            return None
        if not self._contained_template_path(entry.path):
            self._set_error(
                "template is outside the configured templates directory"
            )
            return None
        entry = self._describe_template(entry.path)
        if not entry.valid:
            self._set_error(
                f"invalid template: {entry.error or 'unknown error'}"
            )
            return None
        candidate_name = (
            new_name if new_name is not None else self.template_name_input.text().strip()
        )
        if not isinstance(candidate_name, str) or candidate_name.strip() == "":
            self._set_error("template name must not be empty")
            return None
        try:
            manifest = TemplateManifest(name=candidate_name)
        except AssetGenError as exc:
            self._set_error(str(exc))
            return None
        old_path = entry.path
        new_folder = f"{template_folder_slug(manifest.name)}{TEMPLATE_SUFFIX}"
        new_path = self._templates_dir / new_folder
        if new_path != old_path and new_path.exists():
            self._set_error(
                f"template {manifest.name!r} already exists at {new_path}; "
                "refusing to overwrite it."
            )
            return None
        moved = False
        try:
            if new_path != old_path:
                old_path.rename(new_path)
                moved = True
            atomic_write_text(
                new_path / TEMPLATE_MANIFEST_FILENAME,
                dumps_json(manifest.to_dict()),
            )
        except (OSError, AssetGenError) as exc:
            if moved:
                try:
                    new_path.rename(old_path)
                except OSError:
                    pass
            self._set_error(f"cannot rename template: {exc}")
            return None
        self._clear_messages()
        self.refresh()
        self._select_path(new_path)
        entry = self._selected_entry()
        if entry is not None:
            self._update_details(entry)
        self._set_status(f"Renamed template to {manifest.name!r}.")
        return new_path

    def delete_template(
        self,
        reference: TemplateEntry | str | Path | None = None,
        *,
        confirmed: bool | None = None,
    ) -> bool:
        reason = self.mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return False
        entry = self._selected_or_find_entry(reference)
        if entry is None:
            self._set_error(self._lookup_failure_message(reference, "delete"))
            return False
        if not self._contained_template_path(entry.path):
            self._set_error(
                "template is outside the configured templates directory"
            )
            return False
        message = (
            f"Delete template {entry.name!r}?\n\n"
            f"This removes the template directory {entry.path}. "
            "Projects already created from it are not affected."
        )
        if confirmed is None:
            if self.confirm is not None:
                confirmed = bool(self.confirm(message))
            else:
                confirmed = False
        if not confirmed:
            self._set_status("Deletion cancelled.")
            return False
        try:
            shutil.rmtree(entry.path)
        except OSError as exc:
            self._set_error(f"cannot delete template: {exc}")
            return False
        self._clear_messages()
        self.refresh()
        self._set_status(f"Deleted template {entry.name!r}.")
        return True

    # ------------------------------------------------------------------
    # Instantiate a template into a new project
    # ------------------------------------------------------------------

    def instantiate_template(
        self,
        template: TemplateEntry | str | Path,
        project_root: Path | str,
        name: str,
    ) -> ProjectStore | None:
        reason = self.mutation_block_reason()
        if reason is not None:
            self._set_error(reason)
            return None
        self._clear_messages()
        if not isinstance(name, str) or name.strip() == "":
            self._set_error("project name must not be empty")
            return None
        template_path = self._resolve_template_path(template)
        if template_path is None or not template_path.is_dir():
            self._set_error(f"unknown template {template!r}")
            return None
        destination = Path(project_root).expanduser()
        if destination.exists():
            if not destination.is_dir():
                self._set_error(
                    f"project destination {destination} exists and is not a directory"
                )
                return None
            try:
                entries = list(destination.iterdir())
            except OSError as exc:
                self._set_error(f"cannot inspect project destination: {exc}")
                return None
            if entries:
                self._set_error(
                    f"project destination {destination} already exists and is not empty; "
                    "refusing to overwrite it."
                )
                return None
        try:
            store = self._service.instantiate(template_path, destination, name)
        except (AssetGenError, OSError) as exc:
            self._set_error(str(exc))
            return None
        self.last_instantiated_store = store
        self._clear_messages()
        self._set_status(
            f"Created project {name!r} from template at {store.root}."
        )
        self.project_instantiated.emit(str(store.root))
        return store

    instantiate = instantiate_template

    def instantiate_selected(self) -> ProjectStore | None:
        entry = self._selected_entry()
        if entry is None:
            if len(self._entries) == 1:
                entry = self._entries[0]
            else:
                self._set_error("Select a template to instantiate.")
                return None
        directory_text = self.project_directory_input.text().strip()
        if directory_text == "":
            self._set_error("Choose a new project directory.")
            return None
        name = self.project_name_input.text().strip() or entry.name
        return self.instantiate_template(entry.path, Path(directory_text).expanduser(), name)
