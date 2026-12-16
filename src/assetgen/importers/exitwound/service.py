"""Exit Wound one-time import planning and atomic project execution."""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from assetgen.domain.attempts import AttemptReference
from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.project import (
    AssetApproval,
    AssetState,
    AssetStatus,
    Event,
    ProjectConfig,
    ReviewAssignment,
    SetMetadata,
    SetState,
    utc_now,
)
from assetgen.formats.inventory import write_inventory
from assetgen.formats.jsonio import dumps_json
from assetgen.generation.models import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.importers.exitwound.document import (
    Document4Import,
    ImportFile,
    ImportIssue,
    ImportPlan,
    parse_document4,
)
from assetgen.importers.exitwound.legacy import convert_legacy_sets
from assetgen.importers.exitwound.rules import ExitWoundRules
from assetgen.importers.exitwound.state import (
    ADAPTER_ID,
    DEFAULT_DOCUMENT_REL,
    TOOL_TITLE,
    IssueCollector,
    build_set_details,
    detect_source_mode,
    implicit_set,
    load_current_sets,
    load_live_state,
    portable_rules,
    sha256_text,
)
from assetgen.project.atomic import (
    atomic_write_bytes,
    atomic_write_text,
    safe_join,
    sha256_file,
)
from assetgen.project.store import ProjectStore

__all__ = [
    "ExitWoundImporter",
    "ImportReport",
    "ImportedSetCounts",
    "LegacySnapshotSkip",
]


@dataclass(frozen=True, slots=True)
class ImportedSetCounts:
    """Per-set imported record and media counts."""

    set_id: str
    name: str
    active: bool
    created_at: str
    asset_count: int
    approved_count: int
    attempt_count: int
    image_count: int
    export_count: int
    source_master_count: int
    prompt_override_count: int
    integrity_issue_count: int

    @property
    def issue_count(self) -> int:
        return self.integrity_issue_count

    def to_dict(self) -> dict[str, Any]:
        return {
            "set_id": self.set_id,
            "name": self.name,
            "active": self.active,
            "created_at": self.created_at,
            "asset_count": self.asset_count,
            "approved_count": self.approved_count,
            "attempt_count": self.attempt_count,
            "image_count": self.image_count,
            "export_count": self.export_count,
            "source_master_count": self.source_master_count,
            "prompt_override_count": self.prompt_override_count,
            "integrity_issue_count": self.integrity_issue_count,
        }


@dataclass(frozen=True, slots=True)
class LegacySnapshotSkip:
    """One legacy snapshot that was not kept during in-memory conversion."""

    name: str
    reason: str
    code: str = "skipped"

    def __str__(self) -> str:
        return f"{self.name}: {self.reason}"

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "reason": self.reason, "code": self.code}


@dataclass(frozen=True, slots=True)
class ImportReport:
    """Readable result of a completed Exit Wound import."""

    destination: Path
    plan_hash: str
    active_set: str
    sets: tuple[ImportedSetCounts, ...]
    asset_count: int
    set_count: int
    attempt_count: int
    image_count: int
    file_count: int
    total_bytes: int
    issues: tuple[ImportIssue, ...] = ()
    skipped_legacy_snapshots: tuple[LegacySnapshotSkip, ...] = ()
    legacy_converted: bool = False
    timestamp: str = field(default_factory=utc_now)

    @property
    def new_project_location(self) -> Path:
        return self.destination

    @property
    def set_counts(self) -> tuple[ImportedSetCounts, ...]:
        return self.sets

    @property
    def per_set_counts(self) -> tuple[ImportedSetCounts, ...]:
        return self.sets

    @property
    def integrity_issues(self) -> tuple[ImportIssue, ...]:
        return self.issues

    @property
    def blocking_issues(self) -> tuple[ImportIssue, ...]:
        return tuple(issue for issue in self.issues if issue.is_blocking)

    @property
    def skipped_duplicate_legacy_snapshots(self) -> tuple[LegacySnapshotSkip, ...]:
        return self.skipped_legacy_snapshots

    def to_dict(self) -> dict[str, Any]:
        return {
            "destination": str(self.destination),
            "plan_hash": self.plan_hash,
            "active_set": self.active_set,
            "sets": [item.to_dict() for item in self.sets],
            "asset_count": self.asset_count,
            "set_count": self.set_count,
            "attempt_count": self.attempt_count,
            "image_count": self.image_count,
            "file_count": self.file_count,
            "total_bytes": self.total_bytes,
            "issues": [issue.to_dict() for issue in self.issues],
            "skipped_legacy_snapshots": [
                item.to_dict() for item in self.skipped_legacy_snapshots
            ],
            "legacy_converted": self.legacy_converted,
            "timestamp": self.timestamp,
        }


def _verify_copied_file(path: Path, expected_sha256: str) -> None:
    """Verify one copied project file against its planned SHA-256."""

    try:
        actual = sha256_file(path)
    except IntegrityError as exc:
        raise IntegrityError(f"cannot verify copied file {path}: {exc}") from exc
    if actual != expected_sha256:
        raise IntegrityError(
            f"copied file {path} does not match its planned SHA-256"
        )


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _portable_issue_dict(
    issue: ImportIssue, source_root: Path
) -> dict[str, Any]:
    data = issue.to_dict()
    root_text = str(Path(source_root).resolve(strict=False))
    for key in ("path", "message"):
        value = data.get(key)
        if isinstance(value, str) and root_text in value:
            value = value.replace(root_text + "/", "").replace(root_text, "")
            data[key] = value
    return data


def _copy_planned_file(
    source_root: Path, temp_root: Path, item: ImportFile
) -> None:
    if item.sha256 is None:
        raise IntegrityError(
            f"planned file {item.destination_path!r} has no expected SHA-256"
        )
    source_path = safe_join(source_root, item.source_path)
    try:
        data = source_path.read_bytes()
    except OSError as exc:
        raise ConflictError(
            f"planned source file {item.source_path!r} cannot be read: {exc}"
        ) from exc
    digest = hashlib.sha256(data).hexdigest()
    if digest != item.sha256:
        raise ConflictError(
            f"source file {item.source_path!r} changed since the import plan"
        )
    if item.size is not None and len(data) != item.size:
        raise ConflictError(
            f"source file {item.source_path!r} size changed since the import plan"
        )
    destination = safe_join(temp_root, item.destination_path)
    atomic_write_bytes(destination, data)
    _verify_copied_file(destination, item.sha256)


def _select_document_path(source_root: Path, document_path: Any) -> Path:
    if document_path is not None:
        return Path(document_path).expanduser().resolve(strict=False)
    preferred = source_root / DEFAULT_DOCUMENT_REL
    if preferred.is_file():
        return preferred.resolve(strict=False)
    docs = source_root / "docs"
    candidates = sorted(docs.glob("exit-wound-visual-asset-prompts-*.md"))
    if candidates:
        return candidates[-1].resolve(strict=False)
    return preferred


class ExitWoundImporter:
    """Read-only preflight planner and atomic project importer."""

    def plan(
        self,
        source_root: Path | str,
        document_path: Path | str | None,
        destination: Path | str,
    ) -> ImportPlan:
        source = Path(source_root).expanduser()
        if not source.is_dir():
            raise ValidationFailed(
                f"Exit Wound source root {source} does not exist or is not a directory"
            )
        source_resolved = source.resolve()
        destination_resolved = Path(destination).expanduser().resolve(strict=False)
        document_path_obj = _select_document_path(source_resolved, document_path)
        issues = IssueCollector()
        document = parse_document4(document_path_obj)
        document_label = Path(document_path_obj).name
        try:
            document_label = document_path_obj.relative_to(source_resolved).as_posix()
        except ValueError:
            document_label = document_path_obj.name
        for diagnostic in document.diagnostics:
            issues.add_diagnostic(diagnostic, path=document_label)
        rules = ExitWoundRules.capture(source_resolved)
        inventory_text = write_inventory(document.assets)
        inventory_sha = sha256_text(inventory_text)
        try:
            document_sha = sha256_file(document_path_obj)
        except IntegrityError:
            document_sha = ""

        mode = detect_source_mode(source_resolved)
        live = load_live_state(source_resolved, issues)
        if mode == "legacy":
            conversion = convert_legacy_sets(
                source_resolved, document, live, issues
            )
            source_sets = list(conversion.sets)
            legacy_info = {
                "used": True,
                "skipped_snapshots": [
                    {
                        "name": skip.name,
                        "reason": skip.reason,
                        "code": skip.code,
                    }
                    for skip in conversion.skipped
                ],
                "decisions": [dict(item) for item in conversion.decisions],
                "ignored_character_versions": list(
                    conversion.ignored_character_versions
                ),
            }
        elif mode == "current":
            source_sets = load_current_sets(
                source_resolved, document, live, issues
            )
            legacy_info = {
                "used": False,
                "skipped_snapshots": [],
                "decisions": [],
                "ignored_character_versions": [],
            }
        else:
            source_sets = implicit_set(source_resolved, document, live, issues)
            legacy_info = {
                "used": False,
                "skipped_snapshots": [],
                "decisions": [],
                "ignored_character_versions": [],
            }

        files_by_destination: dict[str, ImportFile] = {}
        details_sets = [
            build_set_details(
                source_resolved,
                document,
                rules,
                inventory_sha,
                source_set,
                issues,
                files_by_destination,
            )
            for source_set in source_sets
        ]
        active_candidates = [item for item in details_sets if item["active"]]
        if len(active_candidates) == 1:
            active_set = active_candidates[0]["set_id"]
        elif active_candidates:
            issues.add(
                "multiple_active_sets",
                "more than one set was marked active; using the first",
                severity="warning",
            )
            active_set = active_candidates[0]["set_id"]
        elif details_sets:
            issues.add(
                "missing_active_set",
                "no set was marked active; using the first set",
                severity="error",
            )
            active_set = details_sets[0]["set_id"]
        else:
            active_set = "original"

        details = {
            "import_format_version": 1,
            "tool_title": TOOL_TITLE,
            "adapter_id": ADAPTER_ID,
            "source_mode": mode,
            "document": {
                "path": document_label,
                "sha256": document_sha,
                "declared_count": document.declared_count,
            },
            "rules": portable_rules(rules),
            "inventory_sha256": inventory_sha,
            "active_set": active_set,
            "sets": details_sets,
            "legacy": legacy_info,
        }
        files = tuple(
            sorted(
                files_by_destination.values(),
                key=lambda item: (item.destination_path, item.source_path, item.role),
            )
        )
        return ImportPlan(
            source_root=source_resolved,
            destination=destination_resolved,
            document_path=document_path_obj,
            document=document,
            rules=rules,
            issues=issues.issues,
            files=files,
            details=details,
        )

    def execute(
        self, plan: ImportPlan, confirmation_hash: str
    ) -> ImportReport:
        return _execute_import(plan, confirmation_hash)


def _execute_import(
    plan: ImportPlan, confirmation_hash: str
) -> ImportReport:
    if not isinstance(plan, ImportPlan):
        raise ValidationFailed("execute requires an ImportPlan")
    plan.confirm(confirmation_hash)
    details = _plain(plan.details)
    source_root = plan.source_root
    destination = plan.destination
    if destination.exists():
        if destination.is_symlink() or not destination.is_dir():
            raise ConflictError(
                f"destination {destination} exists and is not a directory"
            )
        try:
            existing = list(destination.iterdir())
        except OSError as exc:
            raise IntegrityError(
                f"cannot inspect destination {destination}: {exc}"
            ) from exc
        if existing:
            raise ConflictError(f"destination {destination} is not empty")
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise IntegrityError(
            f"cannot create destination parent {destination.parent}: {exc}"
        ) from exc

    temp_root = Path(
        tempfile.mkdtemp(
            prefix=f".{destination.name}.import-",
            dir=str(destination.parent),
        )
    )
    store: ProjectStore | None = None
    renamed = False
    try:
        project_name = destination.name
        if project_name.endswith(".assetgen") and len(project_name) > len(
            ".assetgen"
        ):
            project_name = project_name[: -len(".assetgen")]
        store = ProjectStore.create(temp_root, project_name)
        config = store.load_config()
        sets_details = details["sets"]
        planned_ids = [item["set_id"] for item in sets_details]

        for set_plan in sets_details:
            set_id = set_plan["set_id"]
            set_dir = store.paths.set_dir(set_id)
            try:
                for subdirectory in ("prompts", "attempts", "exports", "sources"):
                    (set_dir / subdirectory).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise IntegrityError(
                    f"cannot create set directory layout for {set_id!r}: {exc}"
                ) from exc
            store.save_set_metadata(
                SetMetadata(
                    set_id=set_id,
                    name=set_plan["name"],
                    created_at=set_plan["created_at"],
                )
            )
        sets_root = store.paths.sets
        for child in list(sets_root.iterdir()):
            if (
                child.is_dir()
                and not child.name.startswith(".")
                and child.name not in planned_ids
            ):
                shutil.rmtree(child)

        inventory_text = write_inventory(plan.document.assets)
        if sha256_text(inventory_text) != details["inventory_sha256"]:
            raise IntegrityError(
                "canonical inventory no longer matches the import plan"
            )
        atomic_write_text(store.paths.inventory, inventory_text)

        adapter_config = {
            "exitwound": {
                "type": "exitwound",
                "adapter_id": ADAPTER_ID,
                "tool_title": TOOL_TITLE,
                "document": {
                    "path": details["document"]["path"],
                    "sha256": details["document"]["sha256"],
                },
                "options": {"source_mode": details["source_mode"]},
            }
        }
        new_config = ProjectConfig(
            project_uuid=config.project_uuid,
            name=config.name,
            active_set=details["active_set"],
            groups=plan.document.groups,
            reference_count_policy=config.reference_count_policy,
            validation_capabilities=config.validation_capabilities,
            export_adapters=adapter_config,
        )
        store.save_config(new_config)
        imported_at = utc_now()
        config_sha = store.config_hash()

        for set_plan in sets_details:
            set_id = set_plan["set_id"]
            for asset_id, prompt in set_plan["prompt_overrides"].items():
                atomic_write_text(
                    store.paths.prompt_file(set_id, asset_id), prompt
                )

        for item in plan.files:
            if item.role == "attempt_image":
                continue
            _copy_planned_file(source_root, temp_root, item)

        recorder = AttemptRecorder(store)
        asset_by_id = {asset.id: asset for asset in plan.document.assets}
        for set_plan in sets_details:
            set_id = set_plan["set_id"]
            for asset_id, attempts in set_plan["attempts"].items():
                for attempt in attempts:
                    images: list[ProviderImage] = []
                    for image in attempt["images"]:
                        source_path = safe_join(source_root, image["source_path"])
                        try:
                            data = source_path.read_bytes()
                        except OSError as exc:
                            raise ConflictError(
                                f"attempt image {image['source_path']!r} cannot be read: {exc}"
                            ) from exc
                        if hashlib.sha256(data).hexdigest() != image["sha256"]:
                            raise ConflictError(
                                f"attempt image {image['source_path']!r} changed since the import plan"
                            )
                        images.append(
                            ProviderImage(data=data, media_type=image["media_type"])
                        )
                    prompt_text = attempt.get("prompt_text")
                    handle = recorder.begin(
                        set_id,
                        asset_id,
                        prompt=prompt_text,
                        started_at=attempt["started_at"],
                        attempt_number=attempt["attempt_number"],
                    )
                    attached = tuple(
                        AttemptReference(
                            asset_id=reference["asset_id"],
                            sha256=reference["sha256"],
                            media_type=reference.get("media_type"),
                            export_path=reference.get("export_path"),
                        )
                        for reference in attempt.get("attached_references", [])
                    )
                    cost_usd = (
                        Decimal(attempt["cost_usd"])
                        if attempt.get("cost_usd") is not None
                        else None
                    )
                    marker = (
                        attempt.get("prompt_unavailable_marker")
                        if prompt_text is None
                        else None
                    )
                    record = recorder.complete(
                        handle,
                        provider=attempt["provider"],
                        model=attempt["model"],
                        elapsed_s=attempt["elapsed_s"],
                        cost_usd=cost_usd,
                        images=tuple(images),
                        completed_at=attempt["completed_at"],
                        attached_references=attached,
                        missing_references=tuple(
                            attempt.get("missing_references", [])
                        ),
                        specification=attempt["specification"],
                        inventory_sha256=attempt["inventory_sha256"],
                        warnings=tuple(attempt.get("warnings", [])),
                        notes=tuple(attempt.get("notes", [])),
                        copied_from=attempt.get("copied_from"),
                        prompt_unavailable_marker=marker,
                    )
                    expected_filenames = [
                        image["filename"] for image in attempt["images"]
                    ]
                    if [image.filename for image in record.images] != expected_filenames:
                        raise IntegrityError(
                            f"imported attempt {attempt['attempt_number']} for "
                            f"{asset_id!r} has different image filenames than planned"
                        )
                    attempt_dir = recorder.directory(
                        set_id, asset_id, attempt["attempt_number"]
                    )
                    for image, planned in zip(
                        record.images, attempt["images"], strict=True
                    ):
                        _verify_copied_file(
                            attempt_dir / image.filename, planned["sha256"]
                        )

        for set_plan in sets_details:
            set_id = set_plan["set_id"]
            asset_states: dict[str, AssetState] = {}
            for asset in plan.document.assets:
                approval_data = set_plan["approvals"].get(asset.id)
                review_data = set_plan["review_assignments"].get(asset.id)
                approval = (
                    AssetApproval(
                        attempt_number=approval_data["attempt_number"],
                        master_sha256=approval_data["master_sha256"],
                        export_path=approval_data["export_path"],
                        export_sha256=approval_data["export_sha256"],
                        model=approval_data["model"],
                        specification_revision=approval_data[
                            "specification_revision"
                        ],
                        actor=approval_data["actor"],
                        reviewer=approval_data.get("reviewer"),
                        timestamp=approval_data["timestamp"],
                    )
                    if approval_data is not None
                    else None
                )
                review = (
                    ReviewAssignment(
                        reviewer=review_data["reviewer"],
                        assigned_by=review_data["assigned_by"],
                        assigned_at=review_data["assigned_at"],
                    )
                    if review_data is not None
                    else None
                )
                asset_states[asset.id] = AssetState(
                    status=(
                        AssetStatus.APPROVED
                        if approval is not None
                        else AssetStatus.PENDING
                    ),
                    approval=approval,
                    review_assignment=review,
                    specification_changed=False,
                )
            store.save_state(
                set_id,
                SetState(set_id=set_id, assets=asset_states),
            )

        all_issues = list(plan.issues)
        for set_plan in sets_details:
            set_id = set_plan["set_id"]
            set_issues = [
                issue
                for issue in all_issues
                if issue.set_id is None or issue.set_id == set_id
            ]
            integration = {
                "format_version": 1,
                "adapter": {
                    "id": ADAPTER_ID,
                    "type": "exitwound",
                    "tool_title": TOOL_TITLE,
                    "source_mode": details["source_mode"],
                    "document": details["document"],
                    "rules": details["rules"],
                    "imported_at": imported_at,
                },
                "tool_title": TOOL_TITLE,
                "rules": details["rules"],
                "source": {
                    "set_id": set_id,
                    "source_name": set_plan["source_name"],
                    "origin": set_plan["origin"],
                    "active": set_plan["active"],
                    "created_at": set_plan["created_at"],
                    "legacy_note": set_plan.get("legacy_note"),
                    "log": set_plan["log"],
                    "unresolved_attempts": set_plan["unresolved_attempts"],
                    "unknown_asset_records": set_plan["unknown_asset_records"],
                },
                "registers": set_plan["registers"],
                "assets": set_plan["assets"],
                "integrity": {
                    "blocking": [
                        _portable_issue_dict(issue, source_root)
                        for issue in set_issues
                        if issue.is_blocking
                    ],
                    "warnings": [
                        _portable_issue_dict(issue, source_root)
                        for issue in set_issues
                        if not issue.is_blocking
                    ],
                },
                "legacy": (
                    details["legacy"]
                    if details["source_mode"] == "legacy"
                    else None
                ),
                "import_plan_hash": plan.plan_hash,
            }
            atomic_write_text(
                store.paths.integration_file(set_id), dumps_json(integration)
            )

        for set_plan in sets_details:
            set_id = set_plan["set_id"]
            for asset_id, approval in set_plan["approvals"].items():
                asset = asset_by_id.get(asset_id)
                if asset is None:
                    continue
                primary_filename = "01.png"
                for attempt in set_plan["attempts"].get(asset_id, []):
                    if (
                        attempt["attempt_number"] == approval["attempt_number"]
                        and attempt.get("images")
                    ):
                        primary_filename = attempt["images"][0]["filename"]
                        break
                review_data = set_plan["review_assignments"].get(asset_id)
                event = Event(
                    id=f"evt-{uuid4().hex}",
                    type="approval.granted",
                    timestamp=approval["timestamp"],
                    actor=approval["actor"],
                    reviewer=approval.get("reviewer"),
                    payload={
                        "set_id": set_id,
                        "asset_id": asset_id,
                        "attempt_number": approval["attempt_number"],
                        "primary_image_index": 0,
                        "primary_image_filename": primary_filename,
                        "master_sha256": approval["master_sha256"],
                        "export_path": approval["export_path"],
                        "export_sha256": approval["export_sha256"],
                        "export_format": approval["export_format"],
                        "export_width": approval["export_width"],
                        "export_height": approval["export_height"],
                        "export_mode": None,
                        "model": approval["model"],
                        "specification_revision": approval[
                            "specification_revision"
                        ],
                        "configuration_sha256": config_sha,
                        "attempt_inventory_sha256": details["inventory_sha256"],
                        "actor": approval["actor"],
                        "reviewer": approval.get("reviewer"),
                        "timestamp": approval["timestamp"],
                        "previous_approval": None,
                        "assignment": review_data,
                        "review_note": "imported from Exit Wound",
                        "specification_changed_before": False,
                        "warnings_acknowledged": [],
                        "imported_from": "exitwound",
                    },
                )
                store.append_event(event)
            for asset_id, review in set_plan["review_assignments"].items():
                event = Event(
                    id=f"evt-{uuid4().hex}",
                    type="review.requested",
                    timestamp=review["assigned_at"],
                    actor=review["assigned_by"],
                    reviewer=review["reviewer"],
                    payload={
                        "set_id": set_id,
                        "asset_id": asset_id,
                        "reviewer": review["reviewer"],
                        "assigned_by": review["assigned_by"],
                        "assigned_at": review["assigned_at"],
                        "timestamp": review["assigned_at"],
                        "imported_from": "exitwound",
                    },
                )
                store.append_event(event)

        for item in plan.files:
            copied_path = safe_join(temp_root, item.destination_path)
            if not copied_path.is_file():
                raise IntegrityError(
                    f"planned copied file {item.destination_path!r} is missing"
                )
            if item.size is not None and copied_path.stat().st_size != item.size:
                raise IntegrityError(
                    f"copied file {item.destination_path!r} has the wrong size"
                )
            if item.sha256 is not None:
                _verify_copied_file(copied_path, item.sha256)

        set_counts: list[ImportedSetCounts] = []
        total_attempts = 0
        total_images = 0
        for set_plan in sets_details:
            set_id = set_plan["set_id"]
            attempt_count = sum(
                len(items) for items in set_plan["attempts"].values()
            )
            image_count = sum(
                len(attempt["images"])
                for items in set_plan["attempts"].values()
                for attempt in items
            )
            export_count = sum(
                1
                for approval in set_plan["approvals"].values()
                if approval.get("export_file") is not None
            )
            source_count = sum(
                1
                for meta in set_plan["assets"].values()
                if meta.get("source_master") is not None
            )
            issue_count = sum(
                1
                for issue in all_issues
                if issue.set_id is None or issue.set_id == set_id
            )
            counts = ImportedSetCounts(
                set_id=set_id,
                name=set_plan["name"],
                active=bool(set_plan["active"]),
                created_at=set_plan["created_at"],
                asset_count=len(plan.document.assets),
                approved_count=len(set_plan["approvals"]),
                attempt_count=attempt_count,
                image_count=image_count,
                export_count=export_count,
                source_master_count=source_count,
                prompt_override_count=len(set_plan["prompt_overrides"]),
                integrity_issue_count=issue_count,
            )
            set_counts.append(counts)
            total_attempts += attempt_count
            total_images += image_count

        file_count = len(plan.files)
        total_bytes = sum(item.size or 0 for item in plan.files)
        skipped = tuple(
            LegacySnapshotSkip(
                name=item["name"],
                reason=item["reason"],
                code=item.get("code", "skipped"),
            )
            for item in details["legacy"].get("skipped_snapshots", [])
        )
        store.append_event(
            Event(
                id=f"evt-{uuid4().hex}",
                type="import.completed",
                timestamp=imported_at,
                actor=TOOL_TITLE,
                payload={
                    "plan_hash": plan.plan_hash,
                    "active_set": details["active_set"],
                    "set_count": len(sets_details),
                    "asset_count": len(plan.document.assets),
                    "attempt_count": total_attempts,
                    "image_count": total_images,
                    "file_count": file_count,
                    "integrity_issue_count": len(all_issues),
                    "legacy_converted": details["source_mode"] == "legacy",
                    "skipped_legacy_snapshot_count": len(skipped),
                    "imported_at": imported_at,
                },
            )
        )
        store.close()
        store = None
        validation_store = ProjectStore.open(temp_root, writable=False)
        try:
            validation_store.load_config()
            validation_store.events.read()
        finally:
            validation_store.close()
        if destination.exists():
            try:
                entries = list(destination.iterdir())
            except OSError as exc:
                raise IntegrityError(
                    f"cannot inspect destination {destination}: {exc}"
                ) from exc
            if entries:
                raise ConflictError(f"destination {destination} is not empty")
            destination.rmdir()
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            import os

            os.replace(temp_root, destination)
        except OSError as exc:
            raise IntegrityError(
                f"cannot atomically install imported project at {destination}: {exc}"
            ) from exc
        renamed = True
        return ImportReport(
            destination=destination,
            plan_hash=plan.plan_hash,
            active_set=details["active_set"],
            sets=tuple(set_counts),
            asset_count=len(plan.document.assets),
            set_count=len(sets_details),
            attempt_count=total_attempts,
            image_count=total_images,
            file_count=file_count,
            total_bytes=total_bytes,
            issues=plan.issues,
            skipped_legacy_snapshots=skipped,
            legacy_converted=details["source_mode"] == "legacy",
            timestamp=utc_now(),
        )
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        if not renamed and temp_root.exists():
            shutil.rmtree(temp_root, ignore_errors=True)
