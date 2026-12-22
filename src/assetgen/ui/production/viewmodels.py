"""Qt models and presentation view models for the production workspace.

The module is UI-layer code: it may import Qt, but it only reads project
state through the core services and never writes files or calls providers.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QSortFilterProxyModel,
    Qt,
)
from PySide6.QtGui import QColor, QPainter, QPixmap

from assetgen.domain.attempts import PROMPT_NOT_RECORDED, AttemptRecord
from assetgen.domain.errors import AssetGenError, IntegrityError, ValidationFailed
from assetgen.domain.models import AssetDefinition
from assetgen.generation.references import ReferenceLoader
from assetgen.generation.service import AttemptRecorder
from assetgen.project.atomic import safe_join
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.sets import SetService
from assetgen.ui.theme import ThemeManager

STATUS_ALL = "all"
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
VALID_STATUS_FILTERS = frozenset({STATUS_ALL, STATUS_PENDING, STATUS_APPROVED})
GENERATION_SORT = "generation"
GENERATION_DESC_SORT = "generation_desc"
VALID_SORT_MODES = frozenset({GENERATION_SORT, GENERATION_DESC_SORT})
PRESENTATION_LIST = "list"
PRESENTATION_GRID = "grid"
VALID_PRESENTATIONS = frozenset({PRESENTATION_LIST, PRESENTATION_GRID})


def _size_text(size: tuple[int, int]) -> str:
    return f"{size[0]}x{size[1]}"


@dataclass(frozen=True, slots=True)
class AssetItemData:
    """Presentation data for one asset row in the production browser."""

    asset: AssetDefinition
    status: str
    attempt_count: int
    review_marker: str
    warning: str
    thumbnail_path: Path | None
    thumbnail_source: str
    approved_attempt_number: int | None = None
    latest_attempt_number: int | None = None

    @property
    def asset_id(self) -> str:
        return self.asset.id

    @property
    def title(self) -> str:
        return self.asset.title

    @property
    def kind(self) -> str:
        return self.asset.kind

    @property
    def order(self) -> int:
        return self.asset.order

    @property
    def generate(self) -> bool:
        return self.asset.generate

    @property
    def mood(self) -> str | None:
        return self.asset.mood

    @property
    def acceptance(self) -> str | None:
        return self.asset.acceptance

    @property
    def references(self) -> tuple[str, ...]:
        return self.asset.references

    @property
    def groups(self) -> tuple[str, ...]:
        return self.asset.groups

    @property
    def search_text(self) -> str:
        output = self.asset.output
        parts: list[str] = [
            self.asset.id,
            self.asset.title,
            self.asset.kind,
            self.asset.mood or "",
            self.asset.acceptance or "",
            str(output.destination),
            _size_text(output.size),
            f"{output.aspect[0]}:{output.aspect[1]}",
            output.alpha.value,
            output.format.value,
            "generate yes" if self.asset.generate else "generate no",
            str(self.asset.order),
            *self.asset.groups,
            *self.asset.references,
            *self.asset.extensions.keys(),
            *self.asset.extensions.values(),
        ]
        if output.source_size is not None:
            parts.append(_size_text(output.source_size))
        return "\n".join(parts).casefold()


def _missing_reference_ids(
    asset: AssetDefinition,
    state: Any,
    store: ProjectStore,
) -> list[str]:
    missing: list[str] = []
    for reference_id in asset.references:
        reference_state = state.assets.get(reference_id)
        if (
            reference_state is None
            or not reference_state.is_approved
            or reference_state.approval is None
        ):
            missing.append(reference_id)
            continue
        try:
            export_path = safe_join(store.root, reference_state.approval.export_path)
        except IntegrityError:
            missing.append(reference_id)
            continue
        if not export_path.is_file():
            missing.append(reference_id)
    return missing


def build_asset_items(
    store: ProjectStore, set_id: str
) -> tuple[AssetItemData, ...]:
    """Read the active inventory and set state into browser presentation rows."""

    assets = sorted(InventoryService(store).assets(), key=lambda model: (model.order, model.id))
    state = store.load_state(set_id)
    recorder = AttemptRecorder(store)
    items: list[AssetItemData] = []

    for asset in assets:
        asset_state = state.asset_state(asset.id)
        warning_parts: list[str] = []
        try:
            attempts = recorder.list(set_id, asset.id)
        except AssetGenError as exc:
            attempts = ()
            warning_parts.append(f"Attempts unreadable: {exc}")
        latest = attempts[-1] if attempts else None
        thumbnail_path: Path | None = None
        thumbnail_source = "placeholder"
        approved_attempt_number: int | None = None

        if asset_state.is_approved and asset_state.approval is not None:
            approval = asset_state.approval
            approved_attempt_number = approval.attempt_number
            try:
                export_path = safe_join(store.root, approval.export_path)
            except IntegrityError as exc:
                warning_parts.append(f"Approved export path is invalid: {exc}")
            else:
                if export_path.is_file():
                    thumbnail_path = export_path
                    thumbnail_source = "approved"
                else:
                    warning_parts.append("Approved export is missing")

        if thumbnail_path is None and latest is not None:
            try:
                attempt_dir = store.paths.attempt_dir(
                    set_id, asset.id, latest.attempt_number
                )
                primary_path = safe_join(attempt_dir, latest.primary_image.filename)
            except (IntegrityError, ValidationFailed) as exc:
                warning_parts.append(f"Latest attempt image is invalid: {exc}")
            else:
                if primary_path.is_file():
                    thumbnail_path = primary_path
                    thumbnail_source = "attempt"
                else:
                    warning_parts.append(
                        f"Latest attempt primary image {latest.primary_image.filename!r} is missing"
                    )

        missing_references = _missing_reference_ids(asset, state, store)
        if missing_references:
            if len(missing_references) == 1:
                warning_parts.append(
                    f"Missing reference: {missing_references[0]}"
                )
            else:
                warning_parts.append(
                    "Missing references: " + ", ".join(missing_references)
                )

        review_parts: list[str] = []
        if asset_state.review_assignment is not None:
            review_parts.append(
                f"Review: {asset_state.review_assignment.reviewer}"
            )
        if asset_state.specification_changed:
            review_parts.append("Specification changed")

        items.append(
            AssetItemData(
                asset=asset,
                status=asset_state.status.value,
                attempt_count=len(attempts),
                review_marker=" · ".join(review_parts),
                warning="; ".join(warning_parts),
                thumbnail_path=thumbnail_path,
                thumbnail_source=thumbnail_source,
                approved_attempt_number=approved_attempt_number,
                latest_attempt_number=(
                    latest.attempt_number if latest is not None else None
                ),
            )
        )
    return tuple(items)


def next_suggested_asset_id(items: Sequence[AssetItemData]) -> str | None:
    """Return the first eligible pending asset in generation order."""

    for item in sorted(items, key=lambda entry: (entry.order, entry.asset_id)):
        if item.status == STATUS_PENDING and item.generate:
            return item.asset_id
    return None


def requirement_rows(asset: AssetDefinition) -> tuple[tuple[str, str], ...]:
    """Return labelled requirement rows in the order shown by details."""

    output = asset.output
    mood = asset.mood if asset.mood and asset.mood.strip() else "Not specified"
    acceptance = (
        asset.acceptance
        if asset.acceptance and asset.acceptance.strip()
        else "No acceptance text specified."
    )
    rows = (
        ("Kind", asset.kind),
        ("Generate", "yes" if asset.generate else "no"),
        ("Target size", _size_text(output.size)),
        (
            "Preferred source size",
            _size_text(output.source_size)
            if output.source_size is not None
            else "Not set",
        ),
        ("Aspect", f"{output.aspect[0]}:{output.aspect[1]}"),
        ("Alpha", output.alpha.value),
        ("Export format", output.format.value),
        ("Destination", str(output.destination)),
        ("Mood", mood),
        ("Acceptance", acceptance),
    )
    if asset.groups:
        rows = rows + (("Groups", ", ".join(asset.groups)),)
    else:
        rows = rows + (("Groups", "None"),)
    return rows


@dataclass(frozen=True, slots=True)
class GroupCopyOption:
    """One available group-copy action for a missing reference."""

    group_id: str
    source_set: str
    display_name: str
    preview: Any = None


@dataclass(frozen=True, slots=True)
class ReferenceEntry:
    """Presentation data for one required reference of an asset."""

    asset_id: str
    approved: bool
    status_text: str
    thumbnail_path: Path | None
    issue_messages: tuple[str, ...] = ()
    group_copy_options: tuple[GroupCopyOption, ...] = ()


def build_reference_entries(
    store: ProjectStore,
    set_id: str,
    asset: AssetDefinition,
) -> tuple[ReferenceEntry, ...]:
    """Resolve an asset's references with Task 5 and Task 10 services."""

    if not asset.references:
        return ()
    resolution = ReferenceLoader(store).resolve(set_id, asset.id)
    attached_by_id = {image.asset_id: image for image in resolution.attached}
    issues_by_id: dict[str, list[str]] = {}
    issue_codes_by_id: dict[str, set[str]] = {}
    for issue in resolution.issues:
        issues_by_id.setdefault(issue.asset_id, []).append(issue.message)
        issue_codes_by_id.setdefault(issue.asset_id, set()).add(issue.code)

    config = store.load_config()
    display_names = {group.id: group.display_name for group in config.groups}
    assets_by_id = {model.id: model for model in InventoryService(store).assets()}
    summaries = SetService(store).summaries()
    sets_service = SetService(store)
    entries: list[ReferenceEntry] = []

    for reference_id in asset.references:
        issue_messages = tuple(issues_by_id.get(reference_id, ()))
        attached = attached_by_id.get(reference_id)
        if attached is not None:
            thumbnail_path: Path | None = None
            try:
                candidate = safe_join(store.root, attached.export_path)
            except IntegrityError:
                candidate = None
            if candidate is not None and candidate.is_file():
                thumbnail_path = candidate
            entries.append(
                ReferenceEntry(
                    asset_id=reference_id,
                    approved=True,
                    status_text="Approved",
                    thumbnail_path=thumbnail_path,
                    issue_messages=issue_messages,
                )
            )
            continue

        options: list[GroupCopyOption] = []
        reference_asset = assets_by_id.get(reference_id)
        if reference_asset is not None and reference_asset.groups:
            seen: set[tuple[str, str]] = set()
            for summary in summaries:
                if summary.set_id == set_id:
                    continue
                try:
                    other_state = store.load_state(summary.set_id)
                except AssetGenError:
                    continue
                other_asset_state = other_state.asset_state(reference_id)
                if (
                    not other_asset_state.is_approved
                    or other_asset_state.approval is None
                ):
                    continue
                for group_id in reference_asset.groups:
                    key = (group_id, summary.set_id)
                    if key in seen:
                        continue
                    try:
                        preview = sets_service.preview_copy(group_id, summary.set_id)
                    except Exception:
                        continue
                    if reference_id not in preview.approved_members:
                        continue
                    seen.add(key)
                    options.append(
                        GroupCopyOption(
                            group_id=group_id,
                            source_set=summary.set_id,
                            display_name=display_names.get(group_id, group_id),
                            preview=preview,
                        )
                    )

        issue_codes = issue_codes_by_id.get(reference_id, set())
        if "missing_approval" in issue_codes:
            status_text = "Missing approval"
        elif issue_codes & {
            "missing_export",
            "export_path_invalid",
            "export_outside_active_set",
            "export_unreadable",
            "export_hash_mismatch",
            "unknown_media_type",
        }:
            status_text = "Missing export"
        else:
            status_text = "Missing"
        entries.append(
            ReferenceEntry(
                asset_id=reference_id,
                approved=False,
                status_text=status_text,
                thumbnail_path=None,
                issue_messages=issue_messages,
                group_copy_options=tuple(options),
            )
        )
    return tuple(entries)


@dataclass(frozen=True, slots=True)
class AttemptDisplay:
    """Read-only display data for one selected historical attempt."""

    attempt: AttemptRecord
    prompt_text: str
    prompt_available: bool
    prompt_error: str | None = None
    rows: tuple[tuple[str, str], ...] = ()

    def row_map(self) -> dict[str, str]:
        return dict(self.rows)


def attempt_display(store: ProjectStore, attempt: AttemptRecord) -> AttemptDisplay:
    """Read an attempt's exact prompt and metadata into display rows."""

    if not isinstance(attempt, AttemptRecord):
        raise ValidationFailed("attempt_display requires an AttemptRecord")
    attempt_dir = store.paths.attempt_dir(
        attempt.set_id, attempt.asset_id, attempt.attempt_number
    )
    prompt_text = PROMPT_NOT_RECORDED
    prompt_available = False
    prompt_error: str | None = None
    if attempt.prompt_path is not None:
        try:
            prompt_path = safe_join(attempt_dir, attempt.prompt_path)
            prompt_text = prompt_path.read_bytes().decode("utf-8")
            prompt_available = True
        except (OSError, IntegrityError, UnicodeDecodeError) as exc:
            prompt_error = f"Prompt unavailable: {exc}"
            prompt_text = prompt_error

    primary = attempt.primary_image
    images = ", ".join(image.filename for image in attempt.images)
    attached = (
        ", ".join(reference.asset_id for reference in attempt.attached_references)
        or "None"
    )
    missing = ", ".join(attempt.missing_references) or "None"
    warnings = "; ".join(attempt.warnings) or "None"
    notes = "; ".join(attempt.notes) or "None"
    if attempt.cost_usd is not None:
        cost = f"known (${format(attempt.cost_usd, 'f')})"
    else:
        cost = "unknown"
    if attempt.copied_from is not None:
        copied_from = str(dict(attempt.copied_from))
    else:
        copied_from = "None"
    rows = (
        ("Attempt", str(attempt.attempt_number)),
        ("Model", attempt.model),
        ("Provider", attempt.provider),
        ("Started", attempt.started_at),
        ("Completed", attempt.completed_at),
        ("Elapsed", f"{attempt.elapsed_s:.2f} s"),
        ("Cost", cost),
        ("Dimensions", f"{primary.width}x{primary.height}"),
        ("Images", f"{len(attempt.images)}: {images}"),
        ("Primary image", primary.filename),
        ("Attached references", attached),
        ("Missing references", missing),
        ("Warnings", warnings),
        ("Notes", notes),
        ("Copied from", copied_from),
        (
            "Prompt",
            "recorded" if prompt_available else PROMPT_NOT_RECORDED,
        ),
    )
    return AttemptDisplay(
        attempt=attempt,
        prompt_text=prompt_text,
        prompt_available=prompt_available,
        prompt_error=prompt_error,
        rows=rows,
    )


@dataclass(frozen=True, slots=True)
class CandidateItemData:
    """Presentation data for one candidate attempt in the candidate strip."""

    attempt_number: int
    asset_id: str
    image_path: Path | None
    model: str
    timestamp: str
    width: int
    height: int
    cost_text: str
    is_approved: bool
    is_latest: bool
    warnings: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return f"Attempt {self.attempt_number}"

    @property
    def dimensions(self) -> str:
        return f"{self.width}x{self.height}"


def build_candidate_items(
    store: ProjectStore,
    set_id: str,
    asset_id: str,
    attempts: Sequence[AttemptRecord],
    *,
    approved_attempt_number: int | None = None,
) -> tuple[CandidateItemData, ...]:
    """Read recorded attempts into candidate strip presentation rows."""

    attempt_list = tuple(attempts)
    last_index = len(attempt_list) - 1
    items: list[CandidateItemData] = []
    for index, attempt in enumerate(attempt_list):
        image_path: Path | None = None
        try:
            attempt_dir = store.paths.attempt_dir(
                set_id, asset_id, attempt.attempt_number
            )
            primary_path = safe_join(attempt_dir, attempt.primary_image.filename)
        except (IntegrityError, ValidationFailed, OSError):
            primary_path = None
        if primary_path is not None and primary_path.is_file():
            image_path = primary_path
        primary = attempt.primary_image
        cost_text = (
            "unknown"
            if attempt.cost_usd is None
            else f"${format(attempt.cost_usd, 'f')}"
        )
        warnings = tuple(str(w) for w in getattr(attempt, "warnings", ()) or ())
        items.append(
            CandidateItemData(
                attempt_number=attempt.attempt_number,
                asset_id=asset_id,
                image_path=image_path,
                model=attempt.model,
                timestamp=attempt.completed_at,
                width=primary.width,
                height=primary.height,
                cost_text=cost_text,
                is_approved=attempt.attempt_number == approved_attempt_number,
                is_latest=index == last_index,
                warnings=warnings,
            )
        )
    return tuple(items)


class AssetListModel(QAbstractListModel):
    """List model exposing asset browser rows with named presentation roles."""

    AssetIdRole = int(Qt.ItemDataRole.UserRole) + 1
    TitleRole = int(Qt.ItemDataRole.UserRole) + 2
    KindRole = int(Qt.ItemDataRole.UserRole) + 3
    OrderRole = int(Qt.ItemDataRole.UserRole) + 4
    GenerateRole = int(Qt.ItemDataRole.UserRole) + 5
    StatusRole = int(Qt.ItemDataRole.UserRole) + 6
    AttemptCountRole = int(Qt.ItemDataRole.UserRole) + 7
    ReviewMarkerRole = int(Qt.ItemDataRole.UserRole) + 8
    WarningRole = int(Qt.ItemDataRole.UserRole) + 9
    ThumbnailPathRole = int(Qt.ItemDataRole.UserRole) + 10
    ThumbnailSourceRole = int(Qt.ItemDataRole.UserRole) + 11
    MoodRole = int(Qt.ItemDataRole.UserRole) + 12
    AcceptanceRole = int(Qt.ItemDataRole.UserRole) + 13
    DestinationRole = int(Qt.ItemDataRole.UserRole) + 14
    FormatRole = int(Qt.ItemDataRole.UserRole) + 15
    AlphaRole = int(Qt.ItemDataRole.UserRole) + 16
    SizeRole = int(Qt.ItemDataRole.UserRole) + 17
    AspectRole = int(Qt.ItemDataRole.UserRole) + 18
    ReferencesRole = int(Qt.ItemDataRole.UserRole) + 19
    GroupsRole = int(Qt.ItemDataRole.UserRole) + 20
    SearchTextRole = int(Qt.ItemDataRole.UserRole) + 21

    THUMBNAIL_SIZE = 128

    def __init__(
        self,
        items: Sequence[AssetItemData] = (),
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self._items: tuple[AssetItemData, ...] = ()
        self._by_id: dict[str, int] = {}
        self._thumb_cache: dict[tuple[str, int], QPixmap] = {}
        self._placeholder: QPixmap | None = None
        self.set_items(items)

    def set_items(self, items: Sequence[AssetItemData]) -> None:
        normalized = tuple(items)
        self.beginResetModel()
        self._items = normalized
        self._by_id = {item.asset_id: row for row, item in enumerate(normalized)}
        self.endResetModel()

    def items(self) -> tuple[AssetItemData, ...]:
        return self._items

    def item_at(self, row: int) -> AssetItemData:
        if row < 0 or row >= len(self._items):
            raise IndexError(row)
        return self._items[row]

    def item_for_id(self, asset_id: str) -> AssetItemData | None:
        row = self._by_id.get(asset_id)
        return None if row is None else self._items[row]

    def row_for_id(self, asset_id: str) -> int:
        return self._by_id.get(asset_id, -1)

    def index_for_id(self, asset_id: str) -> QModelIndex:
        row = self.row_for_id(asset_id)
        return self.index(row, 0) if row >= 0 else QModelIndex()

    def rowCount(self, parent: Any = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._items)

    def columnCount(self, parent: Any = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return 1

    def roleNames(self) -> dict[int, bytes]:  # noqa: N802
        return {
            self.AssetIdRole: b"assetId",
            self.TitleRole: b"title",
            self.KindRole: b"kind",
            self.OrderRole: b"order",
            self.GenerateRole: b"generate",
            self.StatusRole: b"status",
            self.AttemptCountRole: b"attemptCount",
            self.ReviewMarkerRole: b"reviewMarker",
            self.WarningRole: b"warning",
            self.ThumbnailPathRole: b"thumbnailPath",
            self.ThumbnailSourceRole: b"thumbnailSource",
            self.MoodRole: b"mood",
            self.AcceptanceRole: b"acceptance",
            self.DestinationRole: b"destination",
            self.FormatRole: b"format",
            self.AlphaRole: b"alpha",
            self.SizeRole: b"size",
            self.AspectRole: b"aspect",
            self.ReferencesRole: b"references",
            self.GroupsRole: b"groups",
            self.SearchTextRole: b"searchText",
        }

    def _placeholder_pixmap(self) -> QPixmap:
        if self._placeholder is not None:
            return self._placeholder
        tokens = ThemeManager.tokens()
        pixmap = QPixmap(self.THUMBNAIL_SIZE, self.THUMBNAIL_SIZE)
        pixmap.fill(QColor(tokens["surface_alt"]))
        painter = QPainter(pixmap)
        try:
            painter.setPen(QColor(tokens["border"]))
            painter.drawRect(0, 0, self.THUMBNAIL_SIZE - 1, self.THUMBNAIL_SIZE - 1)
            painter.setPen(QColor(tokens["text_muted"]))
            painter.drawText(
                pixmap.rect(),
                Qt.AlignmentFlag.AlignCenter,
                "No image",
            )
        finally:
            painter.end()
        self._placeholder = pixmap
        return pixmap

    def _thumbnail_pixmap(self, item: AssetItemData) -> QPixmap:
        path = item.thumbnail_path
        if path is None:
            return self._placeholder_pixmap()
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            return self._placeholder_pixmap()
        key = (str(path), stamp)
        cached = self._thumb_cache.get(key)
        if cached is not None:
            return cached
        source = QPixmap(str(path))
        if source.isNull():
            return self._placeholder_pixmap()
        thumb = source.scaled(
            self.THUMBNAIL_SIZE,
            self.THUMBNAIL_SIZE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._thumb_cache[key] = thumb
        return thumb

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        item = self._items[index.row()]
        asset = item.asset
        output = asset.output
        if role == Qt.ItemDataRole.DisplayRole:
            parts = [
                f"{item.asset_id} — {item.title}",
                "Approved" if item.status == "approved" else "Pending",
                self._attempt_text(item),
            ]
            if item.review_marker:
                parts.append(item.review_marker)
            if item.warning:
                parts.append(item.warning)
            return "\n".join(parts)
        if role == Qt.ItemDataRole.DecorationRole:
            return self._thumbnail_pixmap(item)
        if role == Qt.ItemDataRole.ToolTipRole:
            summary = f"{item.asset_id} — {item.title}\nStatus: {item.status}\n{self._attempt_text(item)}"
            if item.review_marker:
                summary += f"\n{item.review_marker}"
            if item.warning:
                summary += f"\nWarning: {item.warning}"
            return summary
        if role == Qt.ItemDataRole.AccessibleTextRole:
            parts = [item.asset_id, item.title, item.status, self._attempt_text(item)]
            if item.review_marker:
                parts.append(item.review_marker)
            if item.warning:
                parts.append(item.warning)
            return ", ".join(parts)
        if role == self.AssetIdRole:
            return item.asset_id
        if role == self.TitleRole:
            return item.title
        if role == self.KindRole:
            return item.kind
        if role == self.OrderRole:
            return item.order
        if role == self.GenerateRole:
            return item.generate
        if role == self.StatusRole:
            return item.status
        if role == self.AttemptCountRole:
            return item.attempt_count
        if role == self.ReviewMarkerRole:
            return item.review_marker
        if role == self.WarningRole:
            return item.warning
        if role == self.ThumbnailPathRole:
            return str(item.thumbnail_path) if item.thumbnail_path is not None else None
        if role == self.ThumbnailSourceRole:
            return item.thumbnail_source
        if role == self.MoodRole:
            return asset.mood or ""
        if role == self.AcceptanceRole:
            return asset.acceptance or ""
        if role == self.DestinationRole:
            return str(output.destination)
        if role == self.FormatRole:
            return output.format.value
        if role == self.AlphaRole:
            return output.alpha.value
        if role == self.SizeRole:
            return _size_text(output.size)
        if role == self.AspectRole:
            return f"{output.aspect[0]}:{output.aspect[1]}"
        if role == self.ReferencesRole:
            return list(asset.references)
        if role == self.GroupsRole:
            return list(asset.groups)
        if role == self.SearchTextRole:
            return item.search_text
        return None

    @staticmethod
    def _attempt_text(item: AssetItemData) -> str:
        count = item.attempt_count
        return f"{count} attempt" if count == 1 else f"{count} attempts"


class AssetFilterModel(QSortFilterProxyModel):
    """Search, status/type/group filters, and generation-order sorting."""

    def __init__(self, source_model: AssetListModel | None = None, parent: Any = None) -> None:
        super().__init__(parent)
        self._search_text = ""
        self._status_filter = STATUS_ALL
        self._type_filter = STATUS_ALL
        self._group_filter = STATUS_ALL
        self._sort_mode = GENERATION_SORT
        self.setDynamicSortFilter(True)
        self.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        if source_model is not None:
            self.setSourceModel(source_model)

    def setSourceModel(self, source_model: Any) -> None:  # noqa: N802
        super().setSourceModel(source_model)
        self.sort(0, Qt.SortOrder.AscendingOrder)

    @property
    def search_text(self) -> str:
        return self._search_text

    @property
    def status_filter(self) -> str:
        return self._status_filter

    @property
    def type_filter(self) -> str:
        return self._type_filter

    @property
    def group_filter(self) -> str:
        return self._group_filter

    @property
    def sort_mode(self) -> str:
        return self._sort_mode

    def set_search_text(self, text: str) -> None:
        normalized = text if isinstance(text, str) else ""
        if normalized == self._search_text:
            return
        self._search_text = normalized
        self.invalidate()

    def set_status_filter(self, status: str) -> None:
        normalized = status if isinstance(status, str) else STATUS_ALL
        normalized = normalized.casefold()
        if normalized not in VALID_STATUS_FILTERS:
            normalized = STATUS_ALL
        if normalized == self._status_filter:
            return
        self._status_filter = normalized
        self.invalidate()

    def set_type_filter(self, kind: str) -> None:
        normalized = kind if isinstance(kind, str) and kind else STATUS_ALL
        if normalized == self._type_filter:
            return
        self._type_filter = normalized
        self.invalidate()

    def set_group_filter(self, group: str) -> None:
        normalized = group if isinstance(group, str) and group else STATUS_ALL
        if normalized == self._group_filter:
            return
        self._group_filter = normalized
        self.invalidate()

    def set_sort_mode(self, mode: str) -> None:
        normalized = mode if isinstance(mode, str) else GENERATION_SORT
        if normalized not in VALID_SORT_MODES:
            normalized = GENERATION_SORT
        if normalized == self._sort_mode:
            self.sort(0, Qt.SortOrder.AscendingOrder)
            return
        self._sort_mode = normalized
        self.invalidate()
        self.sort(0, Qt.SortOrder.AscendingOrder)

    def reset_filters(self) -> None:
        self._search_text = ""
        self._status_filter = STATUS_ALL
        self._type_filter = STATUS_ALL
        self._group_filter = STATUS_ALL
        self.invalidate()

    def _item_at_source_row(self, row: int) -> AssetItemData | None:
        model = self.sourceModel()
        if isinstance(model, AssetListModel):
            if 0 <= row < model.rowCount():
                return model.item_at(row)
            return None
        if model is None:
            return None
        index = model.index(row, 0)
        asset_id = model.data(index, AssetListModel.AssetIdRole)
        if not asset_id:
            return None
        for candidate_row in range(model.rowCount()):
            candidate = model.index(candidate_row, 0)
            if model.data(candidate, AssetListModel.AssetIdRole) == asset_id:
                if isinstance(model, AssetListModel):
                    return model.item_at(candidate_row)
        return None

    def filterAcceptsRow(  # noqa: N802
        self, source_row: int, source_parent: QModelIndex
    ) -> bool:
        item = self._item_at_source_row(source_row)
        if item is None:
            return True
        if self._status_filter != STATUS_ALL and item.status != self._status_filter:
            return False
        if (
            self._type_filter != STATUS_ALL
            and item.kind.casefold() != self._type_filter.casefold()
        ):
            return False
        if self._group_filter != STATUS_ALL:
            folded = self._group_filter.casefold()
            if not any(group.casefold() == folded for group in item.groups):
                return False
        if self._search_text.strip():
            needle = self._search_text.casefold()
            if needle not in item.search_text:
                return False
        return True

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:  # noqa: N802
        left_item = self._item_at_source_row(left.row())
        right_item = self._item_at_source_row(right.row())
        if left_item is None or right_item is None:
            return left.row() < right.row()
        left_key = (left_item.order, left_item.asset_id)
        right_key = (right_item.order, right_item.asset_id)
        if self._sort_mode == GENERATION_DESC_SORT:
            return left_key > right_key
        return left_key < right_key


__all__ = [
    "AssetFilterModel",
    "AssetItemData",
    "AssetListModel",
    "AttemptDisplay",
    "CandidateItemData",
    "GENERATION_DESC_SORT",
    "GENERATION_SORT",
    "GroupCopyOption",
    "PRESENTATION_GRID",
    "PRESENTATION_LIST",
    "ReferenceEntry",
    "STATUS_ALL",
    "STATUS_APPROVED",
    "STATUS_PENDING",
    "build_asset_items",
    "build_candidate_items",
    "build_reference_entries",
    "attempt_display",
    "next_suggested_asset_id",
    "requirement_rows",
]
