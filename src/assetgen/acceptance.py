"""End-to-end acceptance harness and local recording provider.

The harness runs the nine approved release scenarios against isolated projects
under a caller-supplied report directory.  It reuses production services and
widgets; no scenario duplicates business rules.  All generation uses the
supplied local provider (``RecordingImageProvider`` for the CLI) so the
acceptance run never opens a network connection, requires an API key, or makes
a paid call.
"""

from __future__ import annotations

import errno
import hashlib
import importlib
import json
import os
import platform
import re
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from PIL import Image, ImageDraw

from assetgen.approval import ApprovalService
from assetgen.domain.approval import normalize_reviewer_name
from assetgen.domain.attempts import (
    AttemptRecord,
    GenerationConfirmation,
    PreparedGeneration,
)
from assetgen.domain.errors import (
    ApprovalError,
    AssetGenError,
    CapabilityError,
    ConflictError,
    IntegrityError,
    SyncConflict,
    ValidationFailed,
)
from assetgen.domain.models import (
    Alpha,
    AssetDefinition,
    Diagnostic,
    GroupDefinition,
    ImageFormat,
    OutputSpec,
)
from assetgen.domain.project import AssetStatus
from assetgen.domain.sets import GroupOperationConfirmation
from assetgen.export import LosslessExporter
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.formats.jsonio import dumps_json, loads_json, read_json
from assetgen.generation import (
    ImageProvider,
    ModelCapabilities,
    ModelInfo,
    ProviderImage,
    ProviderRequest,
    ProviderResult,
)
from assetgen.generation.models import MAX_GENERATION_EDGE
from assetgen.generation.service import AttemptRecorder, GenerationService
from assetgen.importers import ExitWoundImporter
from assetgen.integrations import (
    GenericFolderExporter,
    SyncActionKind,
    TargetService,
    target_fingerprint,
)
from assetgen.integrations import base as integration_base
from assetgen.media.images import read_image_info
from assetgen.project.atomic import sha256_file
from assetgen.project.inventory import InventoryService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository
from assetgen.sets import SetService

__all__ = [
    "AcceptanceReport",
    "AcceptanceScenario",
    "RecordingImageProvider",
    "run_acceptance",
]

SCENARIO_IDS: tuple[str, ...] = (
    "inventory-validation",
    "exitwound-import",
    "generation-review",
    "generation-policy",
    "second-review-history",
    "set-isolation-groups",
    "lossless-export-sync",
    "workspace-restore",
    "first-run-bundle",
)

SCENARIO_TITLES: dict[str, str] = {
    "inventory-validation": (
        "Create a project from LLM-authored inventory and correct validation errors"
    ),
    "exitwound-import": (
        "Import a representative Exit Wound checkout without modifying the source"
    ),
    "generation-review": (
        "Generate, compare models, edit a prompt, approve an earlier attempt, "
        "and close during a call"
    ),
    "generation-policy": (
        "Refuse unconfirmed or model-less requests and enforce the Full HD policy"
    ),
    "second-review-history": (
        "Complete and inspect an attributed second review after restart"
    ),
    "set-isolation-groups": (
        "Create an empty set, redo and copy a group, and verify set isolation"
    ),
    "lossless-export-sync": (
        "Export losslessly, stop at conflicts, and roll back a failed sync"
    ),
    "workspace-restore": (
        "Relaunch and restore project, set, selection, prompt, filters, theme, "
        "and layout"
    ),
    "first-run-bundle": (
        "Verify isolated first-run configuration, permissions, and runtime imports"
    ),
}

REPORT_JSON_NAME = "acceptance-report.json"
REPORT_MARKDOWN_NAME = "acceptance-report.md"

RECORDING_PNG_MODEL_ID = "recording/studio-png"
RECORDING_MULTI_MODEL_ID = "recording/studio-multi"

_RECORDING_CAPABILITIES = {
    "output_format": {"values": ["png", "webp"]},
    "background": {"values": ["auto", "transparent", "opaque"]},
    "aspect_ratio": {"values": ["1:1", "3:4", "4:3", "16:9", "9:16", "auto"]},
    "resolution": {"values": ["1K", "1.5K", "2K", "4K"]},
    "input_references": {"max": 8},
}

_RESOLUTION_PIXELS = {
    "512": 512,
    "768": 768,
    "1K": 1024,
    "1.5K": 1536,
    "2K": 2048,
    "4K": 4096,
}


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _jsonable(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "to_dict"):
        try:
            return _jsonable(value.to_dict())
        except Exception:
            pass
    return str(value)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _solid_png(
    size: tuple[int, int] = (64, 64),
    color: tuple[int, int, int, int] = (200, 80, 60, 255),
) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _png_bytes(
    size: tuple[int, int] = (8, 8),
    color: tuple[int, int, int, int] = (255, 0, 0, 255),
) -> bytes:
    return _solid_png(size, color)


def _webp_bytes(
    size: tuple[int, int] = (16, 9),
    color: tuple[int, int, int, int] = (0, 0, 255, 255),
) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(
        buffer, format="WEBP", lossless=True, exact=True
    )
    return buffer.getvalue()


def _write_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _write_json(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return path


def _tree_manifest(root: Path) -> dict[str, str]:
    manifest: dict[str, str] = {}
    root = Path(root)
    if not root.exists():
        return manifest
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            manifest[path.relative_to(root).as_posix()] = (
                "symlink:" + os.readlink(path)
            )
        elif path.is_file():
            manifest[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return manifest


def _tree_snapshot(root: Path) -> dict[str, bytes | None]:
    snapshot: dict[str, bytes | None] = {}
    root = Path(root)
    if not root.exists():
        return snapshot
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            snapshot[relative] = ("symlink:" + os.readlink(path)).encode("utf-8")
        elif path.is_dir():
            snapshot[relative] = None
        else:
            snapshot[relative] = path.read_bytes()
    return snapshot


def _decode_pixels(path: Path) -> tuple[bytes, tuple[int, int], str]:
    with Image.open(path) as image:
        image.load()
        width, height = image.size
        mode = image.mode
        rgba = image.convert("RGBA")
        return rgba.tobytes(), (width, height), mode


def _pixels_equal(first: Path, second: Path) -> bool:
    first_pixels, first_size, _ = _decode_pixels(first)
    second_pixels, second_size, _ = _decode_pixels(second)
    return first_size == second_size and first_pixels == second_pixels


def _make_asset(
    asset_id: str,
    *,
    order: int = 10,
    title: str | None = None,
    kind: str = "sprite",
    size: tuple[int, int] = (64, 64),
    aspect: tuple[int, int] | None = None,
    alpha: Alpha = Alpha.OPAQUE,
    image_format: ImageFormat = ImageFormat.PNG,
    destination: str | None = None,
    prompt: str | None = None,
    references: tuple[str, ...] = (),
    groups: tuple[str, ...] = (),
    mood: str | None = "Grounded, restrained, and clear.",
    acceptance: str | None = "Readable at game scale.",
) -> AssetDefinition:
    if aspect is None:
        aspect = (1, 1) if size[0] == size[1] else size
    if destination is None:
        destination = f"assets/{asset_id}.{image_format.value}"
    return AssetDefinition(
        id=asset_id,
        title=title or f"{asset_id} title",
        kind=kind,
        order=order,
        generate=True,
        output=OutputSpec(
            size=size,
            aspect=aspect,
            alpha=alpha,
            format=image_format,
            destination=destination,
        ),
        prompt=prompt if prompt is not None else f"Inventory prompt for {asset_id}",
        references=tuple(references),
        groups=tuple(groups),
        mood=mood,
        acceptance=acceptance,
    )


def _new_project(
    root: Path,
    name: str,
    *,
    assets: Sequence[AssetDefinition] = (),
    groups: Sequence[GroupDefinition] = (),
) -> tuple[ProjectStore, InventoryService]:
    store = ProjectStore.create(root, name)
    inventory = InventoryService(store)
    for group in groups:
        inventory.upsert_group(group, store.config_hash())
    if assets:
        inventory.replace_inventory(
            write_inventory(tuple(assets)), store.inventory_hash()
        )
    return store, inventory


def _record_attempt(
    store: ProjectStore,
    asset_id: str,
    *,
    set_id: str = "original",
    number: int = 1,
    color: tuple[int, int, int, int] = (180, 70, 50, 255),
    prompt: str | None = "Recorded prompt",
    images: Sequence[ProviderImage] | None = None,
    model: str = "recording/studio-png",
    cost: Decimal | None = Decimal("0.0125"),
) -> AttemptRecord:
    recorder = AttemptRecorder(store)
    handle = recorder.begin(
        set_id, asset_id, prompt=prompt, attempt_number=number
    )
    if images is None:
        images = (ProviderImage(_solid_png((64, 64), color), "image/png"),)
    inventory = store.inventory_hash()
    return recorder.complete(
        handle,
        provider="openrouter",
        model=model,
        elapsed_s=0.25,
        cost_usd=cost,
        images=tuple(images),
        specification={"asset": {"id": asset_id}, "inventory_sha256": inventory},
        inventory_sha256=inventory,
    )


def _generate_with_service(
    service: GenerationService,
    set_id: str,
    asset_id: str,
    model_id: str,
) -> AttemptRecord:
    prepared = service.prepare(set_id, asset_id, model_id)
    confirmation = service.confirm(prepared)
    return service.generate(prepared, confirmation)


def _dispose_qt_widgets(qapp: Any, *widgets: Any) -> None:
    """Close and delete scenario-owned top-level Qt widgets deterministically."""

    from PySide6.QtCore import QEvent

    for widget in widgets:
        if widget is None:
            continue
        try:
            widget.close()
        except Exception:
            pass
        try:
            widget.deleteLater()
        except Exception:
            pass
    if qapp is not None:
        try:
            qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            qapp.processEvents()
        except Exception:
            pass


def _wait_until(
    qapp: Any,
    predicate: Callable[[], bool],
    *,
    timeout: float = 8.0,
    description: str = "condition",
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if qapp is not None:
            qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    if qapp is not None:
        qapp.processEvents()
    if not predicate():
        raise AssertionError(f"timed out waiting for {description}")


# ---------------------------------------------------------------------------
# Recording provider
# ---------------------------------------------------------------------------


def _recording_models() -> tuple[ModelInfo, ...]:
    capabilities = ModelCapabilities.from_supported_parameters(
        _RECORDING_CAPABILITIES
    )
    return (
        ModelInfo(
            id=RECORDING_PNG_MODEL_ID,
            name="Recording Studio PNG",
            capabilities=capabilities,
            input_modalities=("text", "image"),
            output_modalities=("image",),
        ),
        ModelInfo(
            id=RECORDING_MULTI_MODEL_ID,
            name="Recording Studio Multi",
            capabilities=ModelCapabilities.from_supported_parameters(
                _RECORDING_CAPABILITIES
            ),
            input_modalities=("text", "image"),
            output_modalities=("image",),
        ),
    )


class RecordingImageProvider:
    """Deterministic local ``ImageProvider`` for acceptance and tests.

    Images are synthesized in memory with Pillow.  No socket, credential, or
    paid OpenRouter call is ever touched.  Every request is recorded, two
    catalog models are advertised with declared capabilities, and the
    "studio-multi" model returns a primary PNG plus an additional WebP image.
    ``hold_next_call``/``release_call`` provide the slow provider behavior used
    by close-during-call acceptance.
    """

    def __init__(
        self, *, models: Sequence[ModelInfo] | None = None
    ) -> None:
        self._models = tuple(models) if models is not None else _recording_models()
        if len(self._models) < 2:
            raise ValidationFailed(
                "RecordingImageProvider requires at least two catalog models"
            )
        self.calls: list[ProviderRequest] = []
        self.requests = self.calls
        self.list_models_calls = 0
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self._hold_next = False

    # ---- ImageProvider protocol ----------------------------------------

    def list_models(self) -> tuple[ModelInfo, ...]:
        with self._lock:
            self.list_models_calls += 1
        return self._models

    def hold_next_call(self) -> None:
        with self._lock:
            self._hold_next = True
            self.entered.clear()
            self.release.clear()

    def release_call(self) -> None:
        self.release.set()

    def cancel_hold(self) -> None:
        with self._lock:
            self._hold_next = False
        self.release.set()

    def generate(self, request: ProviderRequest) -> ProviderResult:
        if not isinstance(request, ProviderRequest):
            raise ValidationFailed("generate requires a ProviderRequest")
        if request.n != 1:
            raise ValidationFailed("recording provider only accepts n=1")
        should_wait = False
        with self._lock:
            self.calls.append(request)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            if self._hold_next:
                self._hold_next = False
                should_wait = True
        try:
            if should_wait:
                self.entered.set()
                if not self.release.wait(30):
                    raise RuntimeError(
                        "recording provider hold timed out before release"
                    )
            return self._result_for(request)
        finally:
            with self._lock:
                self.active -= 1

    # ---- deterministic image synthesis ---------------------------------

    @staticmethod
    def _aspect_dimensions(request: ProviderRequest) -> tuple[int, int]:
        config = request.image_config
        aspect_raw = str(config.get("aspect_ratio", "1:1"))
        if aspect_raw == "auto" or ":" not in aspect_raw:
            aspect_raw = "1:1"
        try:
            left_text, right_text = aspect_raw.split(":", 1)
            aspect_w = max(1, int(left_text))
            aspect_h = max(1, int(right_text))
        except (TypeError, ValueError):
            aspect_w, aspect_h = 1, 1
        tier = config.get("resolution")
        if isinstance(tier, str) and tier in _RESOLUTION_PIXELS:
            long_edge = min(_RESOLUTION_PIXELS[tier], MAX_GENERATION_EDGE)
            if aspect_w >= aspect_h:
                unit = max(1, long_edge // aspect_w)
                width, height = aspect_w * unit, aspect_h * unit
            else:
                unit = max(1, long_edge // aspect_h)
                width, height = aspect_w * unit, aspect_h * unit
        else:
            unit = max(1, 64 // max(aspect_w, aspect_h))
            width, height = aspect_w * unit, aspect_h * unit
        return max(1, width), max(1, height)

    def _synth_image(
        self, request: ProviderRequest, index: int
    ) -> tuple[bytes, str]:
        width, height = self._aspect_dimensions(request)
        config = request.image_config
        background = str(config.get("background", "auto"))
        seed_text = json.dumps(
            {
                "model": request.model,
                "prompt": request.prompt,
                "config": _jsonable(dict(config)),
                "index": index,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        digest = hashlib.sha256(seed_text.encode("utf-8")).digest()
        base = (40 + digest[0] % 180, 40 + digest[1] % 180, 40 + digest[2] % 180)
        accent = (
            40 + digest[3] % 180,
            40 + digest[4] % 180,
            40 + digest[5] % 180,
        )
        if background == "transparent":
            image = Image.new("RGBA", (width, height), (*base, 0))
            draw = ImageDraw.Draw(image)
            margin_x = max(1, width // 8)
            margin_y = max(1, height // 8)
            draw.rectangle(
                (
                    margin_x,
                    margin_y,
                    max(margin_x, width - margin_x - 1),
                    max(margin_y, height - margin_y - 1),
                ),
                fill=(*accent, 255),
            )
        else:
            image = Image.new("RGBA", (width, height), (*base, 255))
            draw = ImageDraw.Draw(image)
            band = max(1, min(width, height) // 4)
            draw.rectangle((0, 0, max(0, width - 1), band * (index + 1) // 2), fill=(*accent, 255))
        buffer = BytesIO()
        if index == 0:
            image.save(buffer, format="PNG")
            return buffer.getvalue(), "image/png"
        image.save(buffer, format="WEBP", lossless=True, exact=True)
        return buffer.getvalue(), "image/webp"

    def _result_for(self, request: ProviderRequest) -> ProviderResult:
        is_multi = "multi" in request.model.lower()
        indices = (0, 1) if is_multi else (0,)
        images = []
        for index in indices:
            data, media_type = self._synth_image(request, index)
            images.append(ProviderImage(data=data, media_type=media_type))
        cost = (
            Decimal("0.0250") if is_multi else Decimal("0.0125")
        )
        elapsed = 0.5 if is_multi else 0.25
        return ProviderResult(
            images=tuple(images), cost_usd=cost, elapsed_s=elapsed
        )


# ---------------------------------------------------------------------------
# Reporting data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AcceptanceScenario:
    """One scenario outcome inside an acceptance report."""

    scenario_id: str
    title: str
    status: str
    details: dict[str, Any]
    started_at: str
    completed_at: str
    error: str | None = None

    @property
    def id(self) -> str:
        return self.scenario_id

    @property
    def passed(self) -> bool:
        return self.status == "passed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.scenario_id,
            "scenario_id": self.scenario_id,
            "title": self.title,
            "status": self.status,
            "passed": self.passed,
            "details": _jsonable(self.details),
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class AcceptanceReport:
    """Nine-scenario acceptance report with JSON and Markdown writers."""

    report_dir: Path
    scenarios: tuple[AcceptanceScenario, ...]
    provider_mode: str = "recording"
    started_at: str = ""
    completed_at: str = ""
    artifacts: dict[str, str] = field(default_factory=dict)
    report_version: int = 1

    @property
    def all_passed(self) -> bool:
        return (
            len(self.scenarios) == len(SCENARIO_IDS)
            and tuple(s.scenario_id for s in self.scenarios) == SCENARIO_IDS
            and all(scenario.passed for scenario in self.scenarios)
        )

    @property
    def passed(self) -> bool:
        return self.all_passed

    def scenario(self, scenario_id: str) -> AcceptanceScenario | None:
        for scenario in self.scenarios:
            if scenario.scenario_id == scenario_id:
                return scenario
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_version": self.report_version,
            "kind": "assetgen-acceptance-report",
            "provider_mode": self.provider_mode,
            "report_dir": str(self.report_dir),
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "all_passed": self.all_passed,
            "passed": self.passed,
            "scenario_count": len(self.scenarios),
            "artifacts": _jsonable(self.artifacts),
            "scenarios": [scenario.to_dict() for scenario in self.scenarios],
        }

    def to_json(self) -> str:
        return (
            json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n"
        )

    def markdown(self) -> str:
        lines = [
            "# AssetGen Acceptance Report",
            "",
            f"- Provider mode: `{self.provider_mode}` (local recording provider; no network or paid calls)",
            f"- Report directory: `{self.report_dir}`",
            f"- Started: `{self.started_at}`",
            f"- Completed: `{self.completed_at}`",
            f"- Result: **{'PASSED' if self.all_passed else 'FAILED'}** ({sum(1 for s in self.scenarios if s.passed)}/{len(self.scenarios)} scenarios passed)",
            "",
        ]
        if self.artifacts:
            lines.extend(["## Artifacts", ""])
            for name, path in sorted(self.artifacts.items()):
                lines.append(f"- `{name}`: `{path}`")
            lines.append("")
        lines.extend(["## Scenarios", ""])
        for scenario in self.scenarios:
            lines.extend(
                [
                    f"### {scenario.status.upper()} — `{scenario.scenario_id}`",
                    "",
                    f"**{scenario.title}**",
                    "",
                    f"- Started: `{scenario.started_at}`",
                    f"- Completed: `{scenario.completed_at}`",
                ]
            )
            if scenario.error:
                lines.append(f"- Error: `{scenario.error}`")
            lines.append("")
            lines.append("```json")
            lines.append(
                json.dumps(
                    _jsonable(scenario.details), indent=2, ensure_ascii=False
                )
            )
            lines.append("```")
            lines.append("")
        return "\n".join(lines) + "\n"

    def write(self) -> tuple[Path, Path]:
        self.report_dir.mkdir(parents=True, exist_ok=True)
        json_path = self.report_dir / REPORT_JSON_NAME
        markdown_path = self.report_dir / REPORT_MARKDOWN_NAME
        json_path.write_text(self.to_json(), encoding="utf-8")
        markdown_path.write_text(self.markdown(), encoding="utf-8")
        return json_path, markdown_path


# ---------------------------------------------------------------------------
# Scenario helpers
# ---------------------------------------------------------------------------


def _request_summary(request: ProviderRequest, result: ProviderResult | None = None) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "model": request.model,
        "prompt": request.prompt,
        "n": request.n,
        "image_config": _jsonable(dict(request.image_config)),
        "input_reference_count": len(request.input_references),
    }
    if result is not None:
        summary["images"] = [
            {
                "media_type": image.media_type,
                "sha256": _sha256_bytes(image.data),
                "bytes": len(image.data),
            }
            for image in result.images
        ]
        summary["cost_usd"] = str(result.cost_usd)
    return summary


def _attempt_directory(store: ProjectStore, set_id: str, asset_id: str, number: int) -> Path:
    return store.paths.attempt_dir(set_id, asset_id, number)


# ---------------------------------------------------------------------------
# Scenario 1: LLM-authored inventory validation
# ---------------------------------------------------------------------------

LLM_INVENTORY_TEXT = """# AssetGen Inventory 1

## Asset BG01
Title: Clinic corridor background
Kind: background
Groups: environment
Order: 10
Generate: yes
References:
Size: 128x72
Aspect: 16:9
Alpha: opaque
Format: png
Destination: game/images/backgrounds/BG01.png
Mood: Quiet, neutral, and uncluttered.
X-Reviewer: Recording protocol
Acceptance:
```text
The corridor reads clearly at game scale.
```
Prompt:
```text
Create a quiet clinic corridor background — cool light, no characters.
```
## Asset CH-NI
Title: Nika Voss — neutral sprite
Kind: sprite
Groups: character/nika
Order: 20
Generate: yes
References: BG01
Size: 64x64
Aspect: 1:1
Alpha: opaque
Format: png
Destination: game/images/characters/CH-NI-neutral.png
Mood: Grounded and calm.
Prompt:
```text
Create Nika Voss's neutral character sprite.
```
"""


def _inventory_error_cases() -> list[dict[str, Any]]:
    valid = LLM_INVENTORY_TEXT

    def part(old: str, new: str, count: int = 1) -> str:
        if old not in valid:
            raise AssertionError(f"fixture fragment missing: {old!r}")
        return valid.replace(old, new, count)

    return [
        {
            "case": "structural_header",
            "expected_code": "invalid_header",
            "expected_field": None,
            "text": part(
                "# AssetGen Inventory 1", "# AssetGen Inventory 2"
            ),
        },
        {
            "case": "structural_asset_header",
            "expected_code": "invalid_asset_header",
            "expected_field": "Asset",
            "text": part("## Asset CH-NI", "## CH-NI"),
        },
        {
            "case": "structural_malformed_field",
            "expected_code": "malformed_field",
            "expected_field": None,
            "text": part(
                "Title: Clinic corridor background",
                "Title Clinic corridor background",
            ),
        },
        {
            "case": "structural_unexpected_line",
            "expected_code": "unexpected_line",
            "expected_field": None,
            "text": part(
                "# AssetGen Inventory 1\n",
                "# AssetGen Inventory 1\n\nStray outside asset\n\n",
            ),
        },
        {
            "case": "structural_invalid_fence",
            "expected_code": "invalid_fence",
            "expected_field": "Prompt",
            "text": part(
                "Prompt:\n```text\nCreate a quiet clinic corridor background — cool light, no characters.",
                "Prompt:\n```\nCreate a quiet clinic corridor background — cool light, no characters.",
            ),
        },
        {
            "case": "required_missing_title",
            "expected_code": "missing_field",
            "expected_field": "Title",
            "text": part("Title: Clinic corridor background\n", ""),
        },
        {
            "case": "required_empty_title",
            "expected_code": "invalid_title",
            "expected_field": "Title",
            "text": part(
                "Title: Clinic corridor background", "Title:"
            ),
        },
        {
            "case": "format_invalid_generate",
            "expected_code": "invalid_generate",
            "expected_field": "Generate",
            "text": part("Generate: yes", "Generate: maybe"),
        },
        {
            "case": "unknown_field",
            "expected_code": "unknown_field",
            "expected_field": "Bogus",
            "text": part(
                "Kind: background",
                "Bogus: not allowed\nKind: background",
            ),
        },
        {
            "case": "duplicate_field",
            "expected_code": "duplicate_field",
            "expected_field": "Kind",
            "text": part(
                "Kind: background", "Kind: background\nKind: other"
            ),
        },
        {
            "case": "duplicate_asset_id",
            "expected_code": "duplicate_asset_id",
            "expected_field": "ID",
            "text": part("## Asset CH-NI", "## Asset BG01"),
        },
        {
            "case": "duplicate_destination",
            "expected_code": "duplicate_destination",
            "expected_field": "Destination",
            "text": part(
                "Destination: game/images/characters/CH-NI-neutral.png",
                "Destination: game/images/backgrounds/BG01.png",
            ),
        },
        {
            "case": "duplicate_order",
            "expected_code": "duplicate_order",
            "expected_field": "Order",
            "text": part("Order: 20", "Order: 10"),
        },
        {
            "case": "unknown_reference",
            "expected_code": "unknown_reference",
            "expected_field": "References",
            "text": part("References: BG01", "References: GHOST"),
        },
        {
            "case": "unknown_group",
            "expected_code": "unknown_group",
            "expected_field": "Groups",
            "text": part(
                "Groups: character/nika", "Groups: character/ghost"
            ),
        },
        {
            "case": "reference_cycle",
            "expected_code": "reference_cycle",
            "expected_field": "References",
            "text": part(
                "References:\nSize: 128x72",
                "References: CH-NI\nSize: 128x72",
            ),
        },
        {
            "case": "invalid_size",
            "expected_code": "invalid_size",
            "expected_field": "Size",
            "text": part("Size: 128x72", "Size: 0x72"),
        },
        {
            "case": "invalid_aspect",
            "expected_code": "invalid_aspect",
            "expected_field": "Aspect",
            "text": part("Aspect: 16:9", "Aspect: sixteen"),
        },
        {
            "case": "aspect_mismatch",
            "expected_code": "aspect_mismatch",
            "expected_field": "Aspect",
            "text": part("Size: 128x72", "Size: 128x80"),
        },
        {
            "case": "invalid_format",
            "expected_code": "invalid_format",
            "expected_field": "Format",
            "text": part("Format: png", "Format: bmp"),
        },
        {
            "case": "suffix_mismatch",
            "expected_code": "suffix_mismatch",
            "expected_field": "Destination",
            "text": part("Format: png", "Format: webp"),
        },
        {
            "case": "unsafe_destination",
            "expected_code": "invalid_destination",
            "expected_field": "Destination",
            "text": part(
                "Destination: game/images/backgrounds/BG01.png",
                "Destination: ../escape.png",
            ),
        },
        {
            "case": "empty_prompt",
            "expected_code": "invalid_prompt",
            "expected_field": "Prompt",
            "text": part(
                "Create a quiet clinic corridor background — cool light, no characters.",
                "",
            ),
        },
    ]


def _scenario_inventory_validation(
    report_dir: Path, work_dir: Path, provider: Any, qapp: Any = None
) -> dict[str, Any]:
    from assetgen.project.secrets import CredentialService
    from assetgen.ui.inventory.raw_editor import RawInventoryEditor
    from assetgen.ui.launcher import ProjectLauncher

    artifact_path = report_dir / "artifacts" / "llm-inventory.txt"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_text(LLM_INVENTORY_TEXT, encoding="utf-8")

    settings = AppSettings.load(work_dir / "llm-project-settings.json")
    launcher = ProjectLauncher(
        settings,
        credentials=CredentialService(env={}, keyring_backend=None),
    )
    window = launcher.window
    dialog = None
    editor = None
    store = None
    try:
        window.show()
        if qapp is not None:
            qapp.processEvents()
        # Create the project through the real New-project LLM-text entry path:
        # paste the text, validate/preview it, then create.
        dialog = launcher.open_new_project_dialog()
        llm_index = dialog.mode_combo.findData("llm")
        assert llm_index >= 0
        dialog.mode_combo.setCurrentIndex(llm_index)
        dialog.llm_name_edit.setText("LLM Inventory")
        dialog.llm_path_edit.setText(str(work_dir / "llm-inventory.assetgen"))
        dialog.inventory_text_edit.setPlainText(LLM_INVENTORY_TEXT)
        if qapp is not None:
            qapp.processEvents()
        assert not dialog.create_button.isEnabled()  # preview required first
        dialog.validate_inventory_button.click()
        if qapp is not None:
            qapp.processEvents()
        assert dialog._preview_valid is True
        assert "Valid" in dialog.validation_summary_label.text()
        assert "BG01" in dialog.preview_text.toPlainText()
        assert dialog.create_button.isEnabled()
        dialog.create_button.click()
        if qapp is not None:
            qapp.processEvents()
        assert dialog.last_error is None
        assert launcher.store is not None
        store = launcher.store
        inventory = InventoryService(store)
        config = store.load_config()
        assert {group.id for group in config.groups} == {
            "environment",
            "character/nika",
        }
        valid_result = parse_inventory(LLM_INVENTORY_TEXT, groups=config.groups)
        assert valid_result.diagnostics == ()
        assert [asset.id for asset in valid_result.assets] == ["BG01", "CH-NI"]
        assert store.paths.inventory.read_text(encoding="utf-8") == write_inventory(
            valid_result.assets
        )
        editor = RawInventoryEditor(store)
        expected_canonical = write_inventory(valid_result.assets)

        # Paste the valid LLM-authored inventory into the production raw editor.
        editor.text_edit.setPlainText(LLM_INVENTORY_TEXT)
        paste_result = editor.validate_text()
        assert paste_result.diagnostics == ()
        assert editor.canonical_text() == expected_canonical
        assert editor.save() is True
        assert store.paths.inventory.read_text(encoding="utf-8") == expected_canonical
        baseline_hash = store.inventory_hash()
        baseline_events = len(store.events.read())
        baseline_history = len(inventory.history())

        cases: list[dict[str, Any]] = []
        all_located = True
        for case in _inventory_error_cases():
            editor.text_edit.setPlainText(case["text"])
            result = editor.validate_text()
            codes = [diagnostic.code for diagnostic in result.diagnostics]
            assert case["expected_code"] in codes, (
                case["case"],
                case["expected_code"],
                codes,
            )
            diagnostic = next(
                item
                for item in result.diagnostics
                if item.code == case["expected_code"]
            )
            assert diagnostic.line is not None and diagnostic.line >= 1, diagnostic
            if case["expected_field"] is not None:
                assert diagnostic.field == case["expected_field"], (
                    case["case"],
                    diagnostic,
                )
            assert all(
                item.line is not None and item.line >= 1
                for item in result.diagnostics
            ), [item for item in result.diagnostics if item.line is None]
            assert editor.diagnostics_table.rowCount() == len(result.diagnostics)
            assert diagnostic.line in editor.highlighted_lines
            assert all(
                item.line in editor.highlighted_lines
                for item in result.diagnostics
                if item.line is not None
            )
            assert editor.save() is False
            assert store.inventory_hash() == baseline_hash
            assert len(store.events.read()) == baseline_events
            assert len(inventory.history()) == baseline_history
            assert "validation" in editor.error_label.text().lower()

            # Correcting the text clears every diagnostic and yields canonical text.
            editor.text_edit.setPlainText(LLM_INVENTORY_TEXT)
            corrected = editor.validate_text()
            assert corrected.diagnostics == ()
            assert editor.canonical_text() == expected_canonical
            cases.append(
                {
                    "case": case["case"],
                    "expected_code": case["expected_code"],
                    "line": diagnostic.line,
                    "field": diagnostic.field,
                    "diagnostic_count": len(result.diagnostics),
                    "codes": sorted(set(codes)),
                    "save_refused": True,
                    "corrected_valid": True,
                }
            )

        # A final valid edit commits canonical text and records history/events.
        final_text = LLM_INVENTORY_TEXT.replace(
            "Mood: Grounded and calm.",
            "Mood: Grounded, calm, and acceptance-validated.",
        )
        editor.text_edit.setPlainText(final_text)
        final_result = editor.validate_text()
        assert final_result.diagnostics == ()
        assert editor.save() is True
        final_canonical = editor.canonical_text()
        assert store.paths.inventory.read_text(encoding="utf-8") == final_canonical
        assert store.inventory_hash() != baseline_hash
        assert len(inventory.history()) >= 2
        events = store.events.read()
        assert len(events) > baseline_events
        assert events[-1].type == "inventory.updated"
        reparsed = parse_inventory(
            store.paths.inventory.read_text(encoding="utf-8"),
            groups=config.groups,
        )
        assert reparsed.diagnostics == ()
        assert [asset.id for asset in reparsed.assets] == ["BG01", "CH-NI"]

        return {
            "artifact_path": str(artifact_path),
            "project_path": str(store.root),
            "entry_path": "launcher-new-llm-text",
            "assets": [asset.id for asset in reparsed.assets],
            "cases": cases,
            "diagnostic_classes_covered": len(
                {case["expected_code"] for case in cases}
            ),
            "all_diagnostics_located": all_located,
            "invalid_saves_refused": True,
            "canonical_saved": True,
            "history_revisions": len(inventory.history()),
            "event_count": len(store.events.read()),
            "final_canonical_sha256": store.inventory_hash(),
        }
    finally:
        try:
            launcher.close_project()
        except Exception:
            pass
        _dispose_qt_widgets(qapp, editor, dialog, window)


# ---------------------------------------------------------------------------
# Synthetic Exit Wound checkout builders (scenario 2)
# ---------------------------------------------------------------------------

_EXITWOUND_RULES_MODEL = """CHARACTER_HEIGHT_CM = {
    "CH-NI": 169,
}
STAGE_HEIGHT = 1080
STAGE_PX_PER_CM = 9.85
STAGE_CUT_CM = 94.0
HEADS_PER_HEIGHT = 7.5
SPRITE_HEAD_FRACTION = 0.23
"""


def _exitwound_document_text() -> str:
    specs = (
        (
            "REF-PC",
            "Protagonist identity reference sheet",
            "assets/references/REF-PC.png",
            "1024×1024 pixels (1:1); opaque.",
            "None.",
            "REF-PC synthetic prompt.",
        ),
        (
            "BG01",
            "Clinic corridor background",
            "game/images/backgrounds/BG01.webp",
            "1920×1080 pixels (16:9); opaque.",
            "REF-PC.",
            "BG01 synthetic prompt.",
        ),
    )
    lines = [
        "# Exit Wound — Synthetic Document 4",
        "",
        "**Version:** acceptance synthetic 1",
        "The prompt register contains 2 unique IDs and 2 distinct complete Prompt blocks.",
        "",
        "## 2. Complete asset register",
        "",
        "| Asset ID | Kind / title | Exact destination |",
        "|---|---|---|",
    ]
    for asset_id, title, destination, _, _, _ in specs:
        lines.append(f"| {asset_id} | {title} | `{destination}` |")
    lines.extend(["", "## 3. Individual complete prompts", ""])
    for index, (asset_id, title, destination, output, refs, prompt) in enumerate(
        specs, 1
    ):
        lines.extend(
            [
                f"### 3.{index:03d} {asset_id} — {title}",
                "",
                f"**Destination:** `{destination}`",
                f"**Output:** {output}",
                "**Scene/UI use:** Acceptance synthetic.",
                f"**Permitted approved references:** {refs}",
                "**Traceability:** Acceptance synthetic.",
                "",
                "**Prompt:**",
                "",
                "```text",
                prompt,
                "```",
                "",
                f"**Acceptance checks:** Synthetic acceptance for {asset_id}.",
                "",
            ]
        )
    return "\n".join(lines) + "\n"


def _write_exitwound_base(root: Path) -> Path:
    model = root / "game" / "python-packages" / "ew" / "model.py"
    _write_bytes(model, _EXITWOUND_RULES_MODEL.encode("utf-8"))
    document = root / "docs" / "doc.md"
    _write_bytes(document, _exitwound_document_text().encode("utf-8"))
    return document


_EXITWOUND_DESTINATIONS = {
    "REF-PC": "assets/references/REF-PC.png",
    "BG01": "game/images/backgrounds/BG01.webp",
}
_EXITWOUND_REGISTER_KEYS = (
    ("game/content/assets.json", "id"),
    ("assets/approvals.json", "asset_id"),
    ("assets/source/provenance.json", "asset_id"),
    ("licenses/assets.json", "asset_id"),
)


def _ew_manifest(
    asset_id: str, export_sha: str, *, path: str | None = None
) -> dict[str, Any]:
    if asset_id == "REF-PC":
        kind, default_path, width, height, alpha = (
            "REFERENCE",
            "assets/references/REF-PC.png",
            8,
            8,
            False,
        )
    else:
        kind, default_path, width, height, alpha = (
            "BACKGROUND",
            "images/backgrounds/BG01.webp",
            16,
            9,
            False,
        )
    return {
        "id": asset_id,
        "kind": kind,
        "path": path or default_path,
        "width": width,
        "height": height,
        "alpha": alpha,
        "scene_uses": ["SC01"],
        "references": [] if asset_id == "REF-PC" else ["REF-PC"],
        "approval": "APPROVED",
        "sha256": export_sha,
    }


def _ew_approval(
    asset_id: str,
    source_sha: str,
    export_sha: str,
    model: str,
    *,
    approved_by: str = "Acceptance Operator",
) -> dict[str, Any]:
    return {
        "asset_id": asset_id,
        "source_sha256": source_sha,
        "export_sha256": export_sha,
        "approved_by": approved_by,
        "approved_date": "2026-12-01",
        "source_tool": "exitwound_imagegen via OpenRouter",
        "source_version": model,
        "license_note": f"Generated for Exit Wound using {model}.",
        "prompt_id": asset_id,
        "reference_hashes": {},
    }


def _ew_provenance(
    asset_id: str, attempt_rel: str, attempt_number: int, selected_at: str
) -> dict[str, Any]:
    return {
        "asset_id": asset_id,
        "path": f"assets/source/{asset_id}.png",
        "selected_attempt": attempt_rel,
        "attempt_number": attempt_number,
        "selected_at": selected_at,
        "attached_reference_hashes": {},
    }


def _ew_license(asset_id: str) -> dict[str, Any]:
    return {"asset_id": asset_id, "license_note": f"License note for {asset_id}."}


def _build_synthetic_current_checkout(root: Path) -> tuple[Path, str]:
    """Build a current-mode checkout with active, inactive, and empty sets."""

    document_path = _write_exitwound_base(root)
    export_bytes = {
        "REF-PC": _png_bytes(color=(11, 11, 11, 255)),
        "BG01": _webp_bytes(color=(13, 13, 13, 255)),
    }
    source_bytes = {
        "REF-PC": _png_bytes(color=(10, 10, 10, 255)),
        "BG01": _png_bytes(color=(20, 20, 20, 255)),
    }
    master_ref = _png_bytes(color=(30, 30, 30, 255))
    extra_ref = _png_bytes(color=(31, 31, 31, 255))
    master_bg = _png_bytes(size=(16, 9), color=(40, 40, 40, 255))
    spare_export = _png_bytes(color=(60, 60, 60, 255))
    spare_source = _png_bytes(color=(61, 61, 61, 255))
    spare_master = _png_bytes(color=(62, 62, 62, 255))
    for asset_id, data in source_bytes.items():
        _write_bytes(root / "assets" / "source" / f"{asset_id}.png", data)
    for asset_id, data in export_bytes.items():
        _write_bytes(root / _EXITWOUND_DESTINATIONS[asset_id], data)
    attempt_root = root / "tools" / "imagegen" / "attempts"
    _write_bytes(attempt_root / "REF-PC" / "001-primary.png", master_ref)
    _write_bytes(attempt_root / "REF-PC" / "001-extra.png", extra_ref)
    _write_bytes(attempt_root / "BG01" / "001-primary.png", master_bg)
    _write_bytes(attempt_root / "REF-PC" / "spare-001.png", spare_master)

    state = {
        "version": 1,
        "assets": {
            "REF-PC": {
                "status": "approved",
                "prompt_override": "Edited REF-PC prompt for active set.",
                "attempts": [
                    {
                        "n": 1,
                        "file": "tools/imagegen/attempts/REF-PC/001-primary.png",
                        "model": "test/flux",
                        "cost": 0.014,
                        "ts": "2026-12-01T09:00:00Z",
                        "prompt": "REF-PC synthetic prompt.",
                        "media_type": "image/png",
                        "refs_attached": [],
                        "refs_missing": [],
                        "width": 8,
                        "height": 8,
                        "extra_files": [
                            "tools/imagegen/attempts/REF-PC/001-extra.png"
                        ],
                        "elapsed_s": 1.5,
                    }
                ],
                "approved": {
                    "n": 1,
                    "file": "tools/imagegen/attempts/REF-PC/001-primary.png",
                    "dest": _EXITWOUND_DESTINATIONS["REF-PC"],
                    "sha256": _sha256_bytes(export_bytes["REF-PC"]),
                    "master_sha256": _sha256_bytes(master_ref),
                    "ts": "2026-12-01T09:02:00Z",
                    "model": "test/flux",
                },
            },
            "BG01": {
                "status": "approved",
                "attempts": [
                    {
                        "n": 1,
                        "file": "tools/imagegen/attempts/BG01/001-primary.png",
                        "model": "test/bg",
                        "cost": 0.02,
                        "ts": "2026-12-01T10:00:00Z",
                        "prompt": "BG01 synthetic prompt.",
                        "media_type": "image/png",
                        "refs_attached": ["REF-PC (REF-PC.png)"],
                        "refs_missing": [],
                        "width": 16,
                        "height": 9,
                        "extra_files": [],
                        "elapsed_s": 2.0,
                    }
                ],
                "approved": {
                    "n": 1,
                    "file": "tools/imagegen/attempts/BG01/001-primary.png",
                    "dest": _EXITWOUND_DESTINATIONS["BG01"],
                    "sha256": _sha256_bytes(export_bytes["BG01"]),
                    "master_sha256": _sha256_bytes(master_bg),
                    "ts": "2026-12-01T10:02:00Z",
                    "model": "test/bg",
                },
            },
        },
        "log": [],
    }
    _write_json(root / "tools" / "imagegen" / "state.json", state)

    models = {"REF-PC": "test/flux", "BG01": "test/bg"}
    manifests = {
        aid: _ew_manifest(aid, _sha256_bytes(export_bytes[aid]))
        for aid in ("REF-PC", "BG01")
    }
    approvals = {
        aid: _ew_approval(
            aid,
            _sha256_bytes(source_bytes[aid]),
            _sha256_bytes(export_bytes[aid]),
            models[aid],
        )
        for aid in ("REF-PC", "BG01")
    }
    provenance = {
        "REF-PC": _ew_provenance(
            "REF-PC",
            "tools/imagegen/attempts/REF-PC/001-primary.png",
            1,
            "2026-12-01T09:02:00Z",
        ),
        "BG01": _ew_provenance(
            "BG01",
            "tools/imagegen/attempts/BG01/001-primary.png",
            1,
            "2026-12-01T10:02:00Z",
        ),
    }
    licenses = {aid: _ew_license(aid) for aid in ("REF-PC", "BG01")}
    root_registers = {
        "game/content/assets.json": [
            manifests["BG01"],
            manifests["REF-PC"],
        ],
        "assets/approvals.json": [approvals["REF-PC"], approvals["BG01"]],
        "assets/source/provenance.json": [
            provenance["BG01"],
            provenance["REF-PC"],
        ],
        "licenses/assets.json": [licenses["REF-PC"], licenses["BG01"]],
    }
    for relative, entries in root_registers.items():
        _write_json(root / relative, entries)

    grouped = {
        aid: {
            "game/content/assets.json": manifests[aid],
            "assets/approvals.json": approvals[aid],
            "assets/source/provenance.json": provenance[aid],
            "licenses/assets.json": licenses[aid],
        }
        for aid in ("REF-PC", "BG01")
    }
    blank_records: dict[str, dict[str, Any]] = {}
    for aid in ("REF-PC", "BG01"):
        blank_records[aid] = {
            "tool": {"status": "pending", "attempts": []},
            "registers": {
                relative: (manifests[aid] if relative == "game/content/assets.json" else None)
                for relative, _ in _EXITWOUND_REGISTER_KEYS
            },
            "destination": {
                "path": _EXITWOUND_DESTINATIONS[aid],
                "sha256": None,
            },
            "source": {
                "path": f"assets/source/{aid}.png",
                "sha256": None,
            },
        }
    spare_manifest = _ew_manifest("REF-PC", _sha256_bytes(spare_export))
    spare_approval = _ew_approval(
        "REF-PC",
        _sha256_bytes(spare_source),
        _sha256_bytes(spare_export),
        "test/spare-model",
        approved_by="Spare Operator",
    )
    spare_provenance = _ew_provenance(
        "REF-PC",
        "tools/imagegen/attempts/REF-PC/spare-001.png",
        1,
        "2026-12-02T11:21:00Z",
    )
    spare_license = _ew_license("REF-PC")
    spare_records = dict(blank_records)
    spare_records["REF-PC"] = {
        "tool": {
            "status": "approved",
            "prompt_override": "Spare REF-PC prompt override.",
            "attempts": [
                {
                    "n": 1,
                    "file": "tools/imagegen/attempts/REF-PC/spare-001.png",
                    "model": "test/spare-model",
                    "cost": 0.02,
                    "ts": "2026-12-02T11:20:00Z",
                    "prompt": "Spare attempt prompt.",
                    "media_type": "image/png",
                    "refs_attached": [],
                    "refs_missing": [],
                    "width": 8,
                    "height": 8,
                    "extra_files": [],
                    "elapsed_s": 3.0,
                }
            ],
            "approved": {
                "n": 1,
                "file": "tools/imagegen/attempts/REF-PC/spare-001.png",
                "dest": _EXITWOUND_DESTINATIONS["REF-PC"],
                "sha256": _sha256_bytes(spare_export),
                "master_sha256": _sha256_bytes(spare_master),
                "ts": "2026-12-02T11:21:00Z",
                "model": "test/spare-model",
            },
        },
        "registers": {
            "game/content/assets.json": spare_manifest,
            "assets/approvals.json": spare_approval,
            "assets/source/provenance.json": spare_provenance,
            "licenses/assets.json": spare_license,
        },
        "destination": {
            "path": _EXITWOUND_DESTINATIONS["REF-PC"],
            "sha256": _sha256_bytes(spare_export),
        },
        "source": {
            "path": "assets/source/REF-PC.png",
            "sha256": _sha256_bytes(spare_source),
        },
    }
    spare_dir = root / "tools" / "imagegen" / "asset-sets" / "spare"
    _write_json(
        spare_dir / "set.json",
        {
            "format": 3,
            "name": "spare",
            "saved": "2026-12-02T11:30:00+00:00",
            "tool_revision": "acceptance",
            "document": "docs/doc.md",
            "register_order": {
                "game/content/assets.json": ["BG01", "REF-PC"],
                "assets/approvals.json": ["REF-PC"],
                "assets/source/provenance.json": ["REF-PC"],
                "licenses/assets.json": ["REF-PC"],
            },
            "assets": spare_records,
        },
    )
    _write_bytes(
        spare_dir / "files" / _EXITWOUND_DESTINATIONS["REF-PC"], spare_export
    )
    _write_bytes(
        spare_dir / "files" / "assets" / "source" / "REF-PC.png", spare_source
    )
    empty_dir = root / "tools" / "imagegen" / "asset-sets" / "empty"
    _write_json(
        empty_dir / "set.json",
        {
            "format": 3,
            "name": "empty",
            "saved": "2026-12-03T12:45:00+00:00",
            "tool_revision": "acceptance",
            "document": "docs/doc.md",
            "register_order": None,
            "assets": blank_records,
        },
    )
    (empty_dir / "files").mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "tools" / "imagegen" / "asset-sets" / "sets.json",
        {
            "format": 3,
            "active": "main",
            "sets": {
                "main": {"created": "2026-12-01T08:00:00+00:00"},
                "spare": {"created": "2026-12-02T11:30:00+00:00"},
                "empty": {"created": "2026-12-03T12:45:00+00:00"},
            },
        },
    )
    _write_json(
        root / "tools" / "imagegen" / "config.local.json",
        {
            "model": "old/model",
            "api_key": "acceptance-secret-do-not-import",
            "viewer": "xdg-open",
        },
    )
    return document_path, "current"


def _legacy_snapshot_records(
    root: Path,
    live_assets: Mapping[str, Any],
    root_registers: Mapping[str, list[dict[str, Any]]],
    *,
    clear_approvals: bool = False,
) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for asset_id in ("REF-PC", "BG01"):
        tool = json.loads(json.dumps(live_assets.get(asset_id) or {"status": "pending", "attempts": []}))
        approved = None if clear_approvals else tool.get("approved")
        legacy_tool = {
            "status": "approved" if approved else "pending",
            "approved": approved,
        }
        entries = {}
        for relative, key in _EXITWOUND_REGISTER_KEYS:
            entries[relative] = next(
                (
                    entry
                    for entry in root_registers.get(relative, [])
                    if entry.get(key) == asset_id
                ),
                None,
            )
        destination_rel = _EXITWOUND_DESTINATIONS[asset_id]
        destination = root / destination_rel
        source = root / "assets" / "source" / f"{asset_id}.png"
        records[asset_id] = {
            "tool": legacy_tool,
            "registers": entries,
            "destination": {
                "path": destination_rel,
                "sha256": _sha256_bytes(destination.read_bytes())
                if destination.is_file()
                else None,
            },
            "source": {
                "path": f"assets/source/{asset_id}.png",
                "sha256": _sha256_bytes(source.read_bytes())
                if source.is_file()
                else None,
            },
        }
    return records


def _write_legacy_snapshot(
    root: Path,
    name: str,
    created: str,
    note: str,
    records: Mapping[str, Mapping[str, Any]],
    *,
    files: Mapping[str, bytes] | None = None,
    copy_live: bool = True,
) -> None:
    folder = root / "tools" / "imagegen" / "sets" / "full" / name
    _write_json(
        folder / "set.json",
        {
            "format": 2,
            "kind": "full",
            "name": name,
            "created": created,
            "note": note,
            "assets": records,
        },
    )
    if files:
        for relative, data in files.items():
            _write_bytes(folder / "files" / relative, data)
    if copy_live:
        for record in records.values():
            for slot in ("destination", "source"):
                item = record.get(slot)
                if not isinstance(item, Mapping):
                    continue
                if not isinstance(item.get("sha256"), str):
                    continue
                relative = item.get("path")
                if not isinstance(relative, str):
                    continue
                source = root / relative
                if source.is_file():
                    _write_bytes(
                        folder / "files" / relative, source.read_bytes()
                    )


def _build_synthetic_legacy_checkout(root: Path) -> tuple[Path, str]:
    document_path = _write_exitwound_base(root)
    live_master = _png_bytes(color=(21, 21, 21, 255))
    live_export = _png_bytes(color=(22, 22, 22, 255))
    live_source = _png_bytes(color=(23, 23, 23, 255))
    live_attempt_rel = "tools/imagegen/attempts/REF-PC/live-001.png"
    _write_bytes(root / live_attempt_rel, live_master)
    _write_bytes(root / _EXITWOUND_DESTINATIONS["REF-PC"], live_export)
    _write_bytes(root / "assets" / "source" / "REF-PC.png", live_source)
    live_state = {
        "version": 1,
        "assets": {
            "REF-PC": {
                "status": "approved",
                "attempts": [
                    {
                        "n": 1,
                        "file": live_attempt_rel,
                        "model": "test/live-model",
                        "cost": 0.01,
                        "ts": "2026-12-02T08:10:00Z",
                        "prompt": "Live REF-PC prompt.",
                        "media_type": "image/png",
                        "refs_attached": [],
                        "refs_missing": [],
                        "width": 8,
                        "height": 8,
                        "extra_files": [],
                        "elapsed_s": 1.0,
                    }
                ],
                "approved": {
                    "n": 1,
                    "file": live_attempt_rel,
                    "dest": _EXITWOUND_DESTINATIONS["REF-PC"],
                    "sha256": _sha256_bytes(live_export),
                    "master_sha256": _sha256_bytes(live_master),
                    "ts": "2026-12-02T08:11:00Z",
                    "model": "test/live-model",
                },
            }
        },
        "log": [],
    }
    _write_json(root / "tools" / "imagegen" / "state.json", live_state)
    root_registers = {
        "game/content/assets.json": [
            _ew_manifest("REF-PC", _sha256_bytes(live_export))
        ],
        "assets/approvals.json": [
            _ew_approval(
                "REF-PC",
                _sha256_bytes(live_source),
                _sha256_bytes(live_export),
                "test/live-model",
            )
        ],
        "assets/source/provenance.json": [
            _ew_provenance("REF-PC", live_attempt_rel, 1, "2026-12-02T08:11:00Z")
        ],
        "licenses/assets.json": [_ew_license("REF-PC")],
    }
    for relative, entries in root_registers.items():
        _write_json(root / relative, entries)

    records = _legacy_snapshot_records(
        root, live_state["assets"], root_registers
    )
    cleared_records = _legacy_snapshot_records(
        root, live_state["assets"], root_registers, clear_approvals=True
    )
    older_master = _png_bytes(size=(16, 9), color=(41, 41, 41, 255))
    older_export = _webp_bytes(color=(42, 42, 42, 255))
    older_source = _png_bytes(size=(16, 9), color=(43, 43, 43, 255))
    older_attempt_rel = "tools/imagegen/attempts/BG01/older-001.png"
    _write_bytes(root / older_attempt_rel, older_master)
    older_manifest = _ew_manifest("BG01", _sha256_bytes(older_export))
    older_approval = _ew_approval(
        "BG01",
        _sha256_bytes(older_source),
        _sha256_bytes(older_export),
        "test/legacy-model",
        approved_by="Legacy Operator",
    )
    older_provenance = _ew_provenance(
        "BG01", older_attempt_rel, 1, "2026-12-01T06:01:00Z"
    )
    older_license = _ew_license("BG01")
    older_records: dict[str, dict[str, Any]] = {}
    for asset_id in ("REF-PC", "BG01"):
        if asset_id == "BG01":
            older_records[asset_id] = {
                "tool": {
                    "status": "approved",
                    "approved": {
                        "n": 1,
                        "file": older_attempt_rel,
                        "dest": _EXITWOUND_DESTINATIONS["BG01"],
                        "sha256": _sha256_bytes(older_export),
                        "master_sha256": _sha256_bytes(older_master),
                        "ts": "2026-12-01T06:01:00Z",
                        "model": "test/legacy-model",
                    },
                },
                "registers": {
                    "game/content/assets.json": older_manifest,
                    "assets/approvals.json": older_approval,
                    "assets/source/provenance.json": older_provenance,
                    "licenses/assets.json": older_license,
                },
                "destination": {
                    "path": _EXITWOUND_DESTINATIONS["BG01"],
                    "sha256": _sha256_bytes(older_export),
                },
                "source": {
                    "path": "assets/source/BG01.png",
                    "sha256": _sha256_bytes(older_source),
                },
            }
        else:
            older_records[asset_id] = {
                "tool": {"status": "pending", "approved": None},
                "registers": {
                    relative: None for relative, _ in _EXITWOUND_REGISTER_KEYS
                },
                "destination": {
                    "path": _EXITWOUND_DESTINATIONS[asset_id],
                    "sha256": None,
                },
                "source": {
                    "path": f"assets/source/{asset_id}.png",
                    "sha256": None,
                },
            }
    older_files = {
        _EXITWOUND_DESTINATIONS["BG01"]: older_export,
        "assets/source/BG01.png": older_source,
    }
    _write_legacy_snapshot(
        root,
        "older",
        "2026-12-01T07:00:00+00:00",
        "",
        older_records,
        files=older_files,
        copy_live=False,
    )
    _write_legacy_snapshot(
        root,
        "firstset",
        "2026-12-02T08:49:01+00:00",
        "",
        records,
    )
    _write_legacy_snapshot(
        root,
        "secondset",
        "2026-12-02T08:49:30+00:00",
        "saved before starting a new set",
        records,
    )
    _write_legacy_snapshot(
        root,
        "set-001",
        "2026-12-02T09:13:00+00:00",
        "automatic backup before loading secondset",
        cleared_records,
    )
    _write_legacy_snapshot(
        root,
        "set-002",
        "2026-12-02T10:00:00+00:00",
        "automatic backup before loading secondset",
        records,
    )
    _write_bytes(
        root
        / "tools"
        / "imagegen"
        / "sets"
        / "characters"
        / "nika-001"
        / "old.png",
        _png_bytes(color=(44, 44, 44, 255)),
    )
    _write_json(
        root / "tools" / "imagegen" / "config.local.json",
        {"model": "old/model", "api_key": "acceptance-legacy-secret"},
    )
    return document_path, "legacy"


def _verify_import(
    source: Path,
    destination: Path,
    document_path: Path | None,
    *,
    expect_legacy: bool,
    qapp: Any = None,
) -> dict[str, Any]:
    from PySide6.QtWidgets import QApplication

    from assetgen.project.secrets import CredentialService
    from assetgen.project.settings import AppSettings
    from assetgen.ui.launcher import ProjectLauncher

    if qapp is None:
        qapp = QApplication.instance()
    if qapp is None:
        raise AssertionError("import acceptance requires a QApplication")
    before = _tree_manifest(source)
    settings_path = destination.parent / f"{destination.stem}-import-settings.json"
    settings = AppSettings.load(settings_path)
    launcher = ProjectLauncher(
        settings,
        credentials=CredentialService(env={}, keyring_backend=None),
        import_source_chooser=lambda: source,
        import_document_chooser=lambda: document_path,
        import_destination_chooser=lambda: destination,
    )
    window = launcher.window
    wizard = None
    try:
        window.show()
        qapp.processEvents()
        launcher.import_project_button.click()
        qapp.processEvents()
        wizard = launcher.import_wizard
        assert wizard is not None
        wizard.browse_source_button.click()
        wizard.browse_document_button.click()
        wizard.browse_destination_button.click()
        qapp.processEvents()
        assert wizard.source_edit.text() == str(source)
        if document_path is not None:
            assert wizard.document_edit.text() == str(document_path)
        assert wizard.destination_edit.text() == str(destination)
        wizard.analyze_button.click()
        _wait_until(
            qapp,
            lambda: wizard.current_plan is not None
            or wizard.last_error is not None,
            description="Exit Wound import analysis",
        )
        plan = wizard.current_plan
        assert plan is not None, wizard.error_label.text()
        assert plan.issues == (), [issue.to_dict() for issue in plan.issues]
        assert plan.can_execute is True
        assert launcher.store is None
        wizard.confirm_checkbox.setChecked(True)
        wizard.execute_button.click()
        _wait_until(
            qapp,
            lambda: (
                wizard.last_report is not None
                and launcher.store is not None
                and not wizard.busy
            )
            or wizard.last_error is not None,
            timeout=15.0,
            description="Exit Wound import commit through the launcher",
        )
        assert wizard.last_error is None, wizard.error_label.text()
        report = wizard.last_report
        assert report is not None
        assert wizard.source_unchanged is True
        source_ui_unchanged = wizard.source_unchanged
        assert launcher.store is not None
        assert Path(launcher.store.root).resolve(strict=False) == destination.resolve(
            strict=False
        )
    finally:
        try:
            launcher.close_project()
        except Exception:
            pass
        _dispose_qt_widgets(qapp, wizard, window)

    after = _tree_manifest(source)
    assert after == before
    assert report.issues == (), [issue.to_dict() for issue in report.issues]

    copied_verified = 0
    for item in plan.files:
        copied = destination / item.destination_path
        assert copied.is_file(), item.destination_path
        assert _sha256_bytes(copied.read_bytes()) == item.sha256, item.destination_path
        copied_verified += 1

    assert destination.is_dir()
    secret_absent = True
    for relative in ("project.json", "inventory.txt", "events.jsonl"):
        path = destination / relative
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            if "acceptance-secret-do-not-import" in text or "acceptance-legacy-secret" in text:
                secret_absent = False
            if str(source) in text:
                secret_absent = False
    assert secret_absent

    if expect_legacy:
        assert report.legacy_converted is True
        assert report.active_set == "firstset"
        skipped = [
            item.to_dict() for item in report.skipped_legacy_snapshots
        ]
        assert skipped
        assert (source / "tools/imagegen/sets/characters/nika-001/old.png").is_file()
    else:
        assert report.legacy_converted is False
        assert report.active_set == "main"
        set_ids = {item.set_id for item in report.sets}
        assert set_ids == {"main", "spare", "empty"}
        skipped = []
    return {
        "source_root": str(source),
        "destination": str(report.destination),
        "document_path": str(plan.document_path),
        "plan_hash": report.plan_hash,
        "active_set": report.active_set,
        "set_count": report.set_count,
        "asset_count": report.asset_count,
        "attempt_count": report.attempt_count,
        "image_count": report.image_count,
        "file_count": report.file_count,
        "sets": [item.to_dict() for item in report.sets],
        "skipped_legacy_snapshots": skipped,
        "legacy_converted": report.legacy_converted,
        "issues": len(report.issues),
        "copied_files_verified": copied_verified,
        "copied_hashes_verified": copied_verified,
        "source_manifest_unchanged": after == before,
        "source_ui_unchanged": source_ui_unchanged,
        "secret_absent": secret_absent,
        "legacy_skipped_codes": sorted(
            {item.get("code", "") for item in skipped}
        ),
    }


def _scenario_exitwound_import(
    report_dir: Path, work_dir: Path, provider: Any, qapp: Any = None
) -> dict[str, Any]:
    current_source = work_dir / "current-checkout"
    current_source.mkdir(parents=True, exist_ok=True)
    document_path, _mode = _build_synthetic_current_checkout(current_source)
    current_details = _verify_import(
        current_source,
        work_dir / "ImportedCurrent.assetgen",
        document_path,
        expect_legacy=False,
        qapp=qapp,
    )
    # Confirm imported attempts, images, approvals, and prompt overrides exist.
    current_store = ProjectStore.open(
        work_dir / "ImportedCurrent.assetgen", writable=False
    )
    try:
        assert current_store.load_config().active_set == "main"
        main_state = current_store.load_state("main")
        assert main_state.asset_state("REF-PC").status is AssetStatus.APPROVED
        assert main_state.asset_state("BG01").status is AssetStatus.APPROVED
        ref_attempts = AttemptRecorder(current_store).list("main", "REF-PC")
        assert len(ref_attempts) == 1
        assert [image.filename for image in ref_attempts[0].images] == [
            "01.png",
            "02.png",
        ]
        assert current_store.paths.prompt_file("main", "REF-PC").is_file()
        spare_state = current_store.load_state("spare")
        assert spare_state.asset_state("REF-PC").is_approved
        empty_state = current_store.load_state("empty")
        assert not any(item.is_approved for item in empty_state.assets.values())
        assert not list(current_store.paths.exports_dir("empty").iterdir())
        key = "acceptance-secret-do-not-import"
        assert key not in (current_store.root / "project.json").read_text(
            encoding="utf-8"
        )
    finally:
        current_store.close()

    legacy_source = work_dir / "legacy-checkout"
    legacy_source.mkdir(parents=True, exist_ok=True)
    legacy_doc, _legacy_mode = _build_synthetic_legacy_checkout(legacy_source)
    legacy_details = _verify_import(
        legacy_source,
        work_dir / "ImportedLegacy.assetgen",
        legacy_doc,
        expect_legacy=True,
        qapp=qapp,
    )
    legacy_store = ProjectStore.open(
        work_dir / "ImportedLegacy.assetgen", writable=False
    )
    try:
        assert legacy_store.load_config().active_set == "firstset"
        assert legacy_store.load_state("older").asset_state("BG01").is_approved
        assert (
            legacy_store.load_set_metadata("older").created_at
            == "2026-12-01T07:00:00Z"
        )
        assert (legacy_source / "tools/imagegen/sets/full/older/set.json").is_file()
        assert (legacy_source / "tools/imagegen/sets/full/firstset/set.json").is_file()
    finally:
        legacy_store.close()

    return {
        "current": current_details,
        "legacy": legacy_details,
        "source_unchanged": (
            current_details["source_manifest_unchanged"]
            and legacy_details["source_manifest_unchanged"]
        ),
    }


# ---------------------------------------------------------------------------
# Scenario 3: generation, comparison, approval, and close-during-call
# ---------------------------------------------------------------------------


def _drive_modal_dialogs(
    qapp: Any,
    trigger: Callable[[], Any],
    handlers: Sequence[tuple[type, Callable[[Any], None]]],
) -> Any:
    """Drive modal Qt dialogs deterministically while ``trigger`` runs."""

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    timer = QTimer()
    timer.setInterval(4)
    seen: list[tuple[type, Any]] = []
    state: dict[str, Any] = {"error": None}

    def poll() -> None:
        qapp.processEvents()
        widget = QApplication.activeModalWidget()
        if widget is None:
            return
        for widget_type, handler in handlers:
            if not isinstance(widget, widget_type):
                continue
            if any(
                kind is widget_type and previous is widget
                for kind, previous in seen
            ):
                return
            try:
                handler(widget)
            except BaseException as exc:  # pragma: no cover - re-raised
                state["error"] = exc
                timer.stop()
                try:
                    widget.reject()
                except Exception:
                    pass
                return
            seen.append((widget_type, widget))
            return

    timer.timeout.connect(poll)
    timer.start()
    try:
        result = trigger()
    finally:
        timer.stop()
        qapp.processEvents()
    if state["error"] is not None:
        raise state["error"]
    return result


def _provider_model_ids(provider: Any) -> tuple[str, str]:
    models = tuple(provider.list_models())
    if len(models) < 2:
        raise AssertionError("acceptance provider must advertise two models")
    multi = next(
        (model for model in models if "multi" in model.id.lower()),
        None,
    )
    if multi is None:
        multi = models[0]
    alternate = next(model for model in models if model.id != multi.id)
    return multi.id, alternate.id


def _close_during_call_details(
    store: ProjectStore,
    provider: Any,
    work_dir: Path,
    qapp: Any,
    model_id: str,
) -> dict[str, Any]:
    from assetgen.project.secrets import CredentialService
    from assetgen.ui.main_window import CloseDuringJobDialog, MainWindow
    from assetgen.ui.production.controller import ProductionController
    from assetgen.ui.production.generation_dialog import GenerationDialog
    from assetgen.ui.production.model_picker import ModelPicker
    from assetgen.ui.production.workspace import ProductionWorkspace

    def start_blocked(asset_id: str, settings_name: str):
        settings = AppSettings.load(work_dir / settings_name)
        window = MainWindow(
            settings=settings,
            credentials=CredentialService(env={}, keyring_backend=None),
        )
        workspace = ProductionWorkspace(
            store=store,
            settings=settings,
            mutation_gate=window.mutation_gate,
        )
        workspace.select_asset(asset_id)
        controller = ProductionController(
            store,
            provider,
            workspace=workspace,
            window=window,
            settings=settings,
        )
        assert controller.job_controller is window.job_controller
        calls_before = len(getattr(provider, "calls", []))
        provider.hold_next_call()
        driver_handlers = [
            (
                ModelPicker,
                lambda picker: picker.choose_model(model_id),
            ),
            (
                GenerationDialog,
                lambda dialog: (
                    dialog.acknowledge_all_warnings(),
                    dialog.continue_button.click(),
                    dialog.confirm_button.click(),
                ),
            ),
        ]
        accepted = _drive_modal_dialogs(
            qapp, lambda: controller.request_generate(asset_id), driver_handlers
        )
        assert accepted is True, getattr(controller, "last_error", None)
        _wait_until(
            qapp,
            lambda: provider.entered.is_set(),
            timeout=5.0,
            description="provider call to enter hold",
        )
        extra_widgets = (
            getattr(controller, "last_model_picker", None),
            getattr(controller, "last_generation_dialog", None),
        )
        return settings, window, workspace, controller, calls_before, extra_widgets

    wait_details: dict[str, Any]
    auto_details: dict[str, Any]
    reopen_details: dict[str, Any]

    # ---- Wait path ----
    settings = window = workspace = controller = None
    extra_widgets: tuple[Any, ...] = ()
    try:
        settings, window, workspace, controller, calls_before, extra_widgets = (
            start_blocked("HERO-B", "close-wait-settings.json")
        )
        window.show()
        qapp.processEvents()
        assert window.job_controller.active_count >= 1
        assert controller.is_generating
        assert AttemptRecorder(store).list("original", "HERO-B") == ()
        assert len(provider.calls) == calls_before + 1

        window.close()
        qapp.processEvents()
        dialog = window.close_confirmation_dialog
        assert isinstance(dialog, CloseDuringJobDialog)
        assert dialog.isVisible()
        assert dialog.wait_button.text() == "Wait for the response to be saved"
        assert dialog.close_after_button.text() == "Close after the current call"
        assert window.isVisible()

        dialog.wait_button.click()
        qapp.processEvents()
        assert not dialog.isVisible()
        assert window.isVisible()
        assert len(provider.calls) == calls_before + 1
        assert AttemptRecorder(store).list("original", "HERO-B") == ()

        # The UI never claims that an already-running call was cancelled.
        cancelled = controller.cancel_queued_generation("HERO-B")
        assert cancelled is False
        assert "cannot be cancelled" in controller.status_text.lower()
        assert len(provider.calls) == calls_before + 1

        provider.release_call()
        _wait_until(
            qapp,
            lambda: controller.last_record is not None
            and window.job_controller.active_count == 0,
            timeout=8.0,
            description="wait-path attempt save",
        )
        record = controller.last_record
        assert record is not None and record.asset_id == "HERO-B"
        attempts = AttemptRecorder(store).list("original", "HERO-B")
        assert [attempt.attempt_number for attempt in attempts] == [1]
        attempt_dir = _attempt_directory(store, "original", "HERO-B", 1)
        assert (attempt_dir / "attempt.json").is_file()
        assert (attempt_dir / "01.png").is_file()
        assert len(provider.calls) == calls_before + 1
        assert window.isVisible()
        wait_details = {
            "attempt_saved": True,
            "attempt_number": record.attempt_number,
            "provider_calls": 1,
            "cancel_claim_refused": True,
            "status_text": controller.status_text,
            "window_remained_open_on_wait": True,
        }
        window.close()
        qapp.processEvents()
        assert not window.isVisible()
        workspace.close()
        _dispose_qt_widgets(qapp, window, workspace, *extra_widgets)
        workspace = None
        window = None
        extra_widgets = ()
    finally:
        provider.release_call()
        provider.cancel_hold()
        if window is not None or workspace is not None:
            _dispose_qt_widgets(qapp, window, workspace, *extra_widgets)

    # ---- Auto-close after current call path ----
    cancelled_events: list[tuple[str, str]] = []
    settings = window = workspace = controller = None
    extra_widgets = ()
    try:
        settings, window, workspace, controller, calls_before, extra_widgets = (
            start_blocked("HERO-C", "close-after-settings.json")
        )
        controller.generation_cancelled.connect(
            lambda set_id, asset_id: cancelled_events.append((set_id, asset_id))
        )
        window.show()
        qapp.processEvents()
        window.close()
        qapp.processEvents()
        dialog = window.close_confirmation_dialog
        assert isinstance(dialog, CloseDuringJobDialog)
        assert dialog.isVisible()
        dialog.close_after_button.click()
        qapp.processEvents()
        assert not dialog.isVisible()
        assert not getattr(window, "_closed_emitted", False)
        assert len(provider.calls) == calls_before + 1
        assert AttemptRecorder(store).list("original", "HERO-C") == ()

        provider.release_call()
        _wait_until(
            qapp,
            lambda: getattr(window, "_closed_emitted", False),
            timeout=8.0,
            description="auto-close after attempt save",
        )
        assert getattr(window, "_closed_emitted", False) is True
        assert not window.isVisible()
        attempts = AttemptRecorder(store).list("original", "HERO-C")
        assert [attempt.attempt_number for attempt in attempts] == [1]
        attempt_dir = _attempt_directory(store, "original", "HERO-C", 1)
        assert (attempt_dir / "attempt.json").is_file()
        assert (attempt_dir / "01.png").is_file()
        assert len(provider.calls) == calls_before + 1
        assert cancelled_events == []
        auto_details = {
            "attempt_saved": True,
            "attempt_number": 1,
            "provider_calls": 1,
            "cancelled_signals": list(cancelled_events),
            "closed_after_current_call": True,
        }
        workspace.close()
        _dispose_qt_widgets(qapp, window, workspace, *extra_widgets)
        workspace = None
        window = None
        extra_widgets = ()
    finally:
        provider.release_call()
        provider.cancel_hold()
        if window is not None or workspace is not None:
            _dispose_qt_widgets(qapp, window, workspace, *extra_widgets)

    # ---- Reopen/restart: no duplicate provider call is replayed ----
    project_root = store.root
    store.close()
    reopened = ProjectStore.open(project_root, writable=True)
    reopened_provider = RecordingImageProvider()
    workspace2 = ProductionWorkspace(store=reopened)
    try:
        workspace2.select_asset("HERO-C")
        controller2 = ProductionController(
            reopened, reopened_provider, workspace=workspace2
        )
        qapp.processEvents()
        _wait_until(
            qapp,
            lambda: controller2.viewer.canvas.has_image,
            timeout=8.0,
            description="reopened viewer image",
        )
        qapp.processEvents()
        attempts = AttemptRecorder(reopened).list("original", "HERO-C")
        assert [attempt.attempt_number for attempt in attempts] == [1]
        assert reopened_provider.calls == []
        assert reopened_provider.list_models_calls == 0
        assert controller2.is_generating is False
        assert controller2.last_record is None
        reopen_details = {
            "duplicate_calls": len(reopened_provider.calls),
            "list_models_calls": reopened_provider.list_models_calls,
            "attempt_numbers": [attempt.attempt_number for attempt in attempts],
            "generating": controller2.is_generating,
        }
        controller2.viewer.close()
        workspace2.close()
    finally:
        try:
            workspace2.close()
        except Exception:
            pass
        _dispose_qt_widgets(qapp, workspace2)
        reopened.close()

    return {
        "wait_path": wait_details,
        "auto_close": auto_details,
        "reopen": reopen_details,
        "no_false_cancellation": (
            wait_details["cancel_claim_refused"] is True
            and cancelled_events == []
        ),
    }


def _scenario_generation_review(
    report_dir: Path, work_dir: Path, provider: Any, qapp: Any
) -> dict[str, Any]:
    assets = (
        _make_asset("HERO-A", order=10, title="Hero alpha"),
        _make_asset("HERO-B", order=20, title="Hero beta"),
        _make_asset("HERO-C", order=30, title="Hero gamma"),
    )
    store, _inventory = _new_project(
        work_dir / "generation-review.assetgen", "Generation Review", assets=assets
    )
    try:
        multi_model, alternate_model = _provider_model_ids(provider)
        calls_start = len(provider.calls)
        service = GenerationService(store, provider)
        working = WorkingRepository(store)

        first_prepared = service.prepare("original", "HERO-A", multi_model)
        assert len(provider.calls) == calls_start
        first_confirmation = service.confirm(first_prepared)
        attempt1 = service.generate(first_prepared, first_confirmation)
        assert attempt1.attempt_number == 1
        assert attempt1.model == multi_model
        assert len(attempt1.images) >= 2
        assert len({image.sha256 for image in attempt1.images}) == len(
            attempt1.images
        )
        attempt1_dir = _attempt_directory(store, "original", "HERO-A", 1)
        for image in attempt1.images:
            path = attempt1_dir / image.filename
            assert path.is_file()
            assert _sha256_bytes(path.read_bytes()) == image.sha256

        second_prepared = service.prepare("original", "HERO-A", alternate_model)
        second_confirmation = service.confirm(second_prepared)
        attempt2 = service.generate(second_prepared, second_confirmation)
        assert attempt2.attempt_number == 2
        assert attempt2.model == alternate_model
        assert attempt2.model != attempt1.model
        assert len(attempt2.images) >= 1

        original_prompt = _make_asset("HERO-A").prompt
        edited_prompt = (
            "Regenerated with an edited working prompt: crisp silhouette, "
            "consistent lighting, no text."
        )
        working.save_prompt_override("original", "HERO-A", edited_prompt)
        assert working.working_prompt("original", "HERO-A") == edited_prompt
        assert (
            attempt1_dir / "prompt.txt"
        ).read_text(encoding="utf-8") == original_prompt
        third_prepared = service.prepare("original", "HERO-A", alternate_model)
        assert third_prepared.prompt == edited_prompt
        third_confirmation = service.confirm(third_prepared)
        attempt3 = service.generate(third_prepared, third_confirmation)
        assert attempt3.attempt_number == 3
        attempt3_dir = _attempt_directory(store, "original", "HERO-A", 3)
        assert (
            attempt3_dir / "prompt.txt"
        ).read_text(encoding="utf-8") == edited_prompt
        assert (
            attempt1_dir / "prompt.txt"
        ).read_text(encoding="utf-8") == original_prompt

        approvals = ApprovalService(store)
        approval = approvals.approve(
            "original", "HERO-A", 1, actor="Acceptance operator"
        )
        assert approval.attempt_number == 1
        assert approval.master_sha256 == attempt1.primary_image.sha256
        assert attempt1.images[1].sha256 != attempt1.primary_image.sha256
        export_path = store.root / approval.export_path
        assert export_path.is_file()
        assert _sha256_bytes(export_path.read_bytes()) == approval.export_sha256
        assert approvals.current_approval("original", "HERO-A").attempt_number == 1

        recorder = AttemptRecorder(store)
        recorded = recorder.list("original", "HERO-A")
        assert [record.attempt_number for record in recorded] == [1, 2, 3]
        models_used = [record.model for record in recorded]
        assert len(set(models_used)) >= 2

        close_details = _close_during_call_details(
            store, provider, work_dir, qapp, multi_model
        )

        return {
            "project_path": str(store.root),
            "attempt_numbers": [record.attempt_number for record in recorded],
            "multi_image_count": len(attempt1.images),
            "multi_image_filenames": [
                image.filename for image in attempt1.images
            ],
            "models_used": sorted(set(models_used)),
            "approved_attempt": approval.attempt_number,
            "approval": {
                "attempt_number": approval.attempt_number,
                "master_sha256": approval.master_sha256,
                "export_sha256": approval.export_sha256,
                "export_path": approval.export_path,
                "model": approval.model,
            },
            "primary_is_first_image": (
                approval.master_sha256 == attempt1.primary_image.sha256
            ),
            "prompt_edit": {
                "original_prompt": original_prompt,
                "edited_prompt": edited_prompt,
                "attempt1_prompt_unchanged": True,
                "attempt3_used_edited_prompt": True,
            },
            "close_during_call": close_details,
            "requests": [
                _request_summary(request)
                for request in provider.calls[calls_start:]
            ],
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Scenario 4: model choice, explicit confirmation, and Full HD policy
# ---------------------------------------------------------------------------


def _scenario_generation_policy(
    report_dir: Path, work_dir: Path, provider: Any, qapp: Any
) -> dict[str, Any]:
    assets = (
        _make_asset(
            "BIG-BG",
            order=10,
            title="Large background policy target",
            kind="background",
            size=(3840, 2160),
            aspect=(16, 9),
            destination="assets/BIG-BG.png",
        ),
        _make_asset(
            "SMALL-CARD",
            order=20,
            title="Small card policy target",
            size=(64, 64),
            aspect=(1, 1),
            destination="assets/SMALL-CARD.png",
        ),
    )
    store, _inventory = _new_project(
        work_dir / "generation-policy.assetgen", "Generation Policy", assets=assets
    )
    try:
        model_id, _alternate = _provider_model_ids(provider)
        service = GenerationService(store, provider)
        working = WorkingRepository(store)
        calls_start = len(provider.calls)
        refusals: dict[str, Any] = {}

        # No request can occur without a chosen model.
        for label, model_argument in (("blank_model", ""), ("none_model", None)):
            try:
                service.prepare("original", "BIG-BG", model_argument)
            except ValidationFailed as exc:
                refusals[label] = {
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                }
            else:
                raise AssertionError(
                    f"generation prepared without a chosen model ({label})"
                )
        assert len(provider.calls) == calls_start
        missing_model_refused = True

        prepared_big = service.prepare("original", "BIG-BG", model_id)
        assert len(provider.calls) == calls_start

        # Absent confirmation is refused with no request.
        try:
            service.generate(prepared_big, None)
        except ValidationFailed as exc:
            refusals["absent_confirmation"] = {
                "error_type": type(exc).__name__,
                "message": str(exc),
            }
        else:
            raise AssertionError(
                "unconfirmed generation was accepted without explicit confirmation"
            )
        assert len(provider.calls) == calls_start

        # A stale confirmation (working prompt changed after confirmation) is refused.
        stale_confirmation = service.confirm(prepared_big)
        working.save_prompt_override(
            "original", "BIG-BG", "Changed prompt after confirmation"
        )
        try:
            service.generate(prepared_big, stale_confirmation)
        except ConflictError as exc:
            refusals["stale_confirmation"] = {
                "error_type": type(exc).__name__,
                "message": str(exc),
            }
        else:
            raise AssertionError(
                "stale confirmation was accepted after the prepared prompt changed"
            )
        assert len(provider.calls) == calls_start
        working.clear_prompt_override("original", "BIG-BG")

        requests_before_confirmation = len(provider.calls) - calls_start

        # Validly confirmed large request: capped to Full HD policy.
        big_prepared = service.prepare("original", "BIG-BG", model_id)
        big_confirmation = service.confirm(big_prepared)
        big_attempt = service.generate(big_prepared, big_confirmation)
        big_request = provider.calls[-1]
        assert big_attempt.attempt_number == 1
        big_dims = [
            (image.width, image.height) for image in big_attempt.images
        ]
        assert max(max(width, height) for width, height in big_dims) <= MAX_GENERATION_EDGE

        # Validly confirmed small request: below 1600 long edge, no tier.
        small_prepared = service.prepare("original", "SMALL-CARD", model_id)
        small_confirmation = service.confirm(small_prepared)
        small_attempt = service.generate(small_prepared, small_confirmation)
        small_request = provider.calls[-1]
        assert small_attempt.attempt_number == 1
        small_dims = [
            (image.width, image.height) for image in small_attempt.images
        ]

        policy_errors: list[str] = []
        for request in provider.calls[calls_start:]:
            if request.n != 1:
                policy_errors.append(f"request n={request.n} is not 1")
            tier = request.image_config.get("resolution")
            if tier == "4K":
                policy_errors.append("requested forbidden 4K resolution tier")
            if tier is not None and tier not in _RESOLUTION_PIXELS:
                policy_errors.append(f"unrecognized resolution tier {tier!r}")
            if tier is not None and tier == "4K":
                policy_errors.append("4K tier present")
        if big_request.image_config.get("resolution") != "2K":
            policy_errors.append(
                "large target did not request the expected 2K tier: "
                f"{big_request.image_config!r}"
            )
        if "resolution" in small_request.image_config:
            policy_errors.append(
                "small target below 1600 long edge requested a resolution tier"
            )
        for width, height in big_dims + small_dims:
            if max(width, height) > MAX_GENERATION_EDGE:
                policy_errors.append(
                    f"returned attempt image {width}x{height} exceeds Full HD policy"
                )
        if max(max(width, height) for width, height in big_dims) <= 1600:
            # The recording provider should make the tier effect observable.
            policy_errors.append(
                "large target attempt was not capped at the Full HD long edge"
            )
        if policy_errors:
            raise AssertionError("; ".join(policy_errors))
        full_hd_policy_valid = True
        resolution_tier = big_request.image_config.get("resolution")
        small_target_tier_omitted = "resolution" not in small_request.image_config

        return {
            "model_id": model_id,
            "asset_targets": {
                "BIG-BG": {"size": [3840, 2160], "aspect": [16, 9]},
                "SMALL-CARD": {"size": [64, 64], "aspect": [1, 1]},
            },
            "missing_model_refused": missing_model_refused,
            "absent_confirmation_refused": "absent_confirmation" in refusals,
            "stale_confirmation_refused": "stale_confirmation" in refusals,
            "refusals": refusals,
            "requests_before_confirmation": requests_before_confirmation,
            "full_hd_policy_valid": full_hd_policy_valid,
            "resolution_tier": resolution_tier,
            "small_target_tier_omitted": small_target_tier_omitted,
            "max_generation_edge": MAX_GENERATION_EDGE,
            "big_request": _request_summary(big_request),
            "small_request": _request_summary(small_request),
            "big_attempt_dimensions": [list(pair) for pair in big_dims],
            "small_attempt_dimensions": [list(pair) for pair in small_dims],
            "big_attempt_images": len(big_attempt.images),
            "small_attempt_images": len(small_attempt.images),
            "scenario_request_count": len(provider.calls) - calls_start,
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Scenario 5: second review and attributable history after restart
# ---------------------------------------------------------------------------


def _scenario_second_review_history(
    report_dir: Path, work_dir: Path, provider: Any, qapp: Any
) -> dict[str, Any]:
    from assetgen.ui.review.history import (
        COLUMN_ATTEMPT,
        COLUMN_EXPORT_SHA256,
        COLUMN_MASTER_SHA256,
        COLUMN_NOTE,
        COLUMN_PRIOR_APPROVAL,
        COLUMN_REVIEWER,
        ReviewHistoryModel,
    )

    asset = _make_asset("BG01", order=10, title="Review backdrop")
    store, _inventory = _new_project(
        work_dir / "second-review.assetgen", "Second Review", assets=(asset,)
    )
    root = store.root
    try:
        model_id, alternate_model = _provider_model_ids(provider)
        service = GenerationService(store, provider)
        attempt1 = _generate_with_service(service, "original", "BG01", model_id)
        attempt2 = _generate_with_service(
            service, "original", "BG01", alternate_model
        )
        assert [attempt1.attempt_number, attempt2.attempt_number] == [1, 2]
        assert attempt1.primary_image.sha256 != attempt2.primary_image.sha256

        approvals = ApprovalService(store)
        first_approval = approvals.approve(
            "original", "BG01", 2, actor="Operator"
        )
        assert first_approval.attempt_number == 2

        assignment = approvals.request_review(
            "original", "BG01", "Alice", actor="Lead"
        )
        retained = approvals.current_approval("original", "BG01")
        assert retained is not None and retained.attempt_number == 2
        assert retained.export_sha256 == first_approval.export_sha256
        assert retained.master_sha256 == first_approval.master_sha256
        approval_retained = True

        note = "Use the earlier framing."
        reviewed = approvals.approve(
            "original",
            "BG01",
            1,
            actor="Operator",
            reviewer="alice",
            review_note=note,
        )
        assert reviewed.attempt_number == 1
        assert reviewed.reviewer == normalize_reviewer_name("Alice")
        assert reviewed.master_sha256 == attempt1.primary_image.sha256
        assert reviewed.master_sha256 != first_approval.master_sha256
        active = approvals.current_approval("original", "BG01")
        assert active is not None and active.attempt_number == 1
        assert active.reviewer == "Alice"
        assert active.export_sha256 == reviewed.export_sha256
        export_path = root / reviewed.export_path
        assert export_path.is_file()
        assert _sha256_bytes(export_path.read_bytes()) == reviewed.export_sha256
    finally:
        store.close()

    reopened = ProjectStore.open(root, writable=True)
    try:
        history_model = ReviewHistoryModel()
        history_model.load(reopened, "original")
        rows = history_model.rows()
        assert len(rows) == 3, [row.event_type for row in rows]
        assert [row.event_type for row in rows] == [
            "approval.granted",
            "review.requested",
            "approval.granted",
        ]

        review_events = [
            event
            for event in reopened.events.read()
            if event.type in ("approval.granted", "review.requested", "approval.revoked")
            and isinstance(event.payload, Mapping)
            and event.payload.get("set_id") == "original"
        ]
        assert len(review_events) == 3

        first_row, request_row, review_row = rows
        assert first_row.selected_attempt == 2
        assert first_row.reviewer is None
        assert first_row.prior_attempt_number is None
        assert first_row.master_sha256 == first_approval.master_sha256
        assert first_row.export_sha256 == first_approval.export_sha256
        assert first_row.timestamp == first_approval.timestamp
        assert first_row.actor == "Operator"

        assert request_row.reviewer == "Alice"
        assert request_row.selected_attempt is None
        assert request_row.prior_attempt_number == 2
        assert request_row.prior_master_sha256 == first_approval.master_sha256
        assert request_row.prior_export_sha256 == first_approval.export_sha256
        assert request_row.timestamp == assignment.assigned_at
        assert request_row.actor == "Lead"

        assert review_row.reviewer == "Alice"
        assert review_row.selected_attempt == 1
        assert review_row.prior_attempt_number == 2
        assert review_row.prior_master_sha256 == first_approval.master_sha256
        assert review_row.prior_export_sha256 == first_approval.export_sha256
        assert review_row.master_sha256 == reviewed.master_sha256
        assert review_row.export_sha256 == reviewed.export_sha256
        assert review_row.timestamp == reviewed.timestamp
        assert review_row.review_note == note
        assert review_row.actor == "Operator"

        review_payload = dict(review_events[-1].payload)
        previous_payload = review_payload["previous_approval"]
        assert review_payload["reviewer"] == "Alice"
        assert review_payload["attempt_number"] == 1
        assert review_payload["master_sha256"] == reviewed.master_sha256
        assert review_payload["export_sha256"] == reviewed.export_sha256
        assert review_payload["timestamp"] == reviewed.timestamp
        assert review_payload["review_note"] == note
        assert review_payload["actor"] == "Operator"
        assert previous_payload["attempt_number"] == 2
        assert previous_payload["master_sha256"] == first_approval.master_sha256
        assert previous_payload["export_sha256"] == first_approval.export_sha256

        # Cell presentation exposes the attributable details.
        assert history_model.data(
            history_model.index(2, COLUMN_REVIEWER)
        ) == "Alice"
        assert history_model.data(
            history_model.index(2, COLUMN_ATTEMPT)
        ) == "1"
        assert history_model.data(history_model.index(2, COLUMN_NOTE)) == note
        assert history_model.data(
            history_model.index(2, COLUMN_MASTER_SHA256)
        ) == reviewed.master_sha256
        assert history_model.data(
            history_model.index(2, COLUMN_EXPORT_SHA256)
        ) == reviewed.export_sha256
        assert "Attempt 2" in history_model.data(
            history_model.index(2, COLUMN_PRIOR_APPROVAL)
        )

        return {
            "project_path": str(root),
            "approval_retained_during_review": approval_retained,
            "approval_replaced_after_review": active.attempt_number == 1,
            "history_rows_after_reopen": len(rows),
            "reviewer": reviewed.reviewer,
            "attempt_number": reviewed.attempt_number,
            "review_note": note,
            "event_types": [row.event_type for row in rows],
            "event_payload_details": {
                "reviewer": review_payload["reviewer"],
                "attempt_number": review_payload["attempt_number"],
                "master_sha256": review_payload["master_sha256"],
                "export_sha256": review_payload["export_sha256"],
                "timestamp": review_payload["timestamp"],
                "review_note": review_payload["review_note"],
                "actor": review_payload["actor"],
                "previous_approval": previous_payload,
            },
            "rows": [
                {
                    "event_type": row.event_type,
                    "attempt": row.selected_attempt,
                    "reviewer": row.reviewer,
                    "prior_attempt": row.prior_attempt_number,
                    "note": row.review_note,
                    "timestamp": row.timestamp,
                }
                for row in rows
            ],
        }
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# Scenario 6: empty set, group copy/redo, and isolation
# ---------------------------------------------------------------------------


def _scenario_set_isolation_groups(
    report_dir: Path, work_dir: Path, provider: Any, qapp: Any
) -> dict[str, Any]:
    groups = (
        GroupDefinition(
            id="character/nika",
            display_name="Nika",
            aliases=("Nika Voss", "NIKA"),
            description="Nika character assets.",
        ),
        GroupDefinition(
            id="props",
            display_name="Props",
            aliases=("objects",),
            description="Environment props.",
        ),
    )
    assets = (
        _make_asset("CH-NI", order=10, groups=("character/nika",)),
        _make_asset("CH-NI-ALT", order=20, groups=("character/nika",)),
        _make_asset("CH-NI-UN", order=30, groups=("character/nika",)),
        _make_asset("BG01", order=40, groups=("props",)),
    )
    store, _inventory = _new_project(
        work_dir / "set-isolation.assetgen",
        "Set Isolation",
        assets=assets,
        groups=groups,
    )
    try:
        working = WorkingRepository(store)
        approvals = ApprovalService(store)
        working.save_prompt_override(
            "original", "CH-NI", "Original override prompt"
        )

        _record_attempt(
            store, "CH-NI", number=1, color=(210, 40, 40, 255), prompt="Nika shot"
        )
        approvals.approve("original", "CH-NI", 1, actor="Operator")
        _record_attempt(
            store,
            "CH-NI",
            number=2,
            color=(150, 30, 30, 255),
            prompt="Nika later unapproved",
        )
        _record_attempt(
            store,
            "CH-NI-ALT",
            number=1,
            color=(40, 190, 80, 255),
            prompt="Alt shot",
        )
        approvals.approve("original", "CH-NI-ALT", 1, actor="Operator")
        _record_attempt(
            store,
            "CH-NI-UN",
            number=1,
            color=(120, 120, 120, 255),
            prompt="Unapproved member",
        )
        _record_attempt(
            store,
            "BG01",
            number=1,
            color=(40, 80, 210, 255),
            prompt="Backdrop shot",
        )
        approvals.approve("original", "BG01", 1, actor="Operator")

        set_service = SetService(store)
        backup = set_service.create_empty("Clean Slate")
        assert backup.set_id == "clean-slate"
        assert store.load_config().active_set == "original"

        backup_dir = store.paths.set_dir(backup.set_id)
        assert list((backup_dir / "prompts").iterdir()) == []
        assert list((backup_dir / "attempts").iterdir()) == []
        assert list((backup_dir / "exports").iterdir()) == []
        assert not store.paths.integration_file(backup.set_id).exists()
        assert dict(store.load_state(backup.set_id).assets) == {}
        assert approvals.current_approval(backup.set_id, "CH-NI") is None
        assert AttemptRecorder(store).list(backup.set_id, "CH-NI") == ()
        assert not working.has_prompt_override(backup.set_id, "CH-NI")
        assert working.working_prompt(backup.set_id, "CH-NI") == (
            "Inventory prompt for CH-NI"
        )
        empty_set_isolation = True
        for path in backup_dir.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                assert "sets/original" not in text
                assert "Original override prompt" not in text

        # A pre-existing destination attempt ensures copy allocates a new number.
        _record_attempt(
            store,
            "CH-NI",
            set_id=backup.set_id,
            number=1,
            color=(200, 180, 20, 255),
            prompt="Destination existing attempt",
        )
        set_service.switch(backup.set_id)
        assert store.load_config().active_set == backup.set_id

        original_before_copy = _tree_snapshot(store.paths.set_dir("original"))
        backup_before_preview = _tree_snapshot(backup_dir)
        copy_preview = set_service.preview_copy("character/nika", "original")
        assert copy_preview.operation == "copy"
        assert copy_preview.source_set == "original"
        assert copy_preview.destination_set == backup.set_id
        assert copy_preview.members == ("CH-NI", "CH-NI-ALT", "CH-NI-UN")
        assert copy_preview.approved_members == ("CH-NI", "CH-NI-ALT")
        assert copy_preview.unapproved_members == ("CH-NI-UN",)
        assert _tree_snapshot(backup_dir) == backup_before_preview
        copy_confirmation = copy_preview.confirmation()
        assert isinstance(copy_confirmation, GroupOperationConfirmation)
        assert copy_confirmation.plan_hash == copy_preview.plan_hash
        copy_result = set_service.copy_group(
            "character/nika", "original", copy_confirmation
        )
        assert copy_result.plan_hash == copy_preview.plan_hash

        recorder = AttemptRecorder(store)
        dest_attempts = recorder.list(backup.set_id, "CH-NI")
        assert [record.attempt_number for record in dest_attempts] == [1, 2]
        copied = recorder.get(backup.set_id, "CH-NI", 2)
        copied_from = dict(copied.copied_from or {})
        assert copied_from["set_id"] == "original"
        assert copied_from["asset_id"] == "CH-NI"
        assert copied_from["attempt_number"] == 1
        source_attempt = recorder.get("original", "CH-NI", 1)
        assert copied.primary_image.sha256 == source_attempt.primary_image.sha256
        assert copied.images == source_attempt.images
        cop_dir = _attempt_directory(store, backup.set_id, "CH-NI", 2)
        src_dir = _attempt_directory(store, "original", "CH-NI", 1)
        for image in copied.images:
            assert (cop_dir / image.filename).read_bytes() == (
                src_dir / image.filename
            ).read_bytes()
            assert _sha256_bytes((cop_dir / image.filename).read_bytes()) == (
                image.sha256
            )

        alt_copied = recorder.get(backup.set_id, "CH-NI-ALT", 1)
        assert dict(alt_copied.copied_from or {})["set_id"] == "original"
        assert recorder.list(backup.set_id, "CH-NI-UN") == ()
        assert recorder.list(backup.set_id, "BG01") == ()
        assert approvals.current_approval(backup.set_id, "CH-NI-UN") is None
        assert approvals.current_approval(backup.set_id, "BG01") is None
        assert not working.has_prompt_override(backup.set_id, "CH-NI")

        source_approval = approvals.current_approval("original", "CH-NI")
        dest_approval = approvals.current_approval(backup.set_id, "CH-NI")
        assert source_approval is not None and dest_approval is not None
        assert dest_approval.attempt_number == 2
        assert dest_approval.master_sha256 == source_approval.master_sha256
        assert dest_approval.export_sha256 == source_approval.export_sha256
        assert dest_approval.export_path == f"sets/{backup.set_id}/exports/CH-NI.png"
        source_export = store.paths.export_file("original", "CH-NI")
        dest_export = store.paths.export_file(backup.set_id, "CH-NI")
        assert dest_export.read_bytes() == source_export.read_bytes()
        assert _sha256_bytes(dest_export.read_bytes()) == dest_approval.export_sha256
        dest_alt = approvals.current_approval(backup.set_id, "CH-NI-ALT")
        assert dest_alt is not None and dest_alt.attempt_number == 1
        copied_hashes_verified = True
        approved_only_copy = True
        copied_from_provenance = True

        for path in backup_dir.rglob("*"):
            if path.is_file() and path.suffix in {".json", ".txt"}:
                text = path.read_text(encoding="utf-8")
                assert "sets/original" not in text
        source_after_copy = _tree_snapshot(store.paths.set_dir("original"))
        source_set_unchanged = source_after_copy == original_before_copy
        assert source_set_unchanged

        # Redo the group in the original active set after copying.
        backup_before_redo = _tree_snapshot(backup_dir)
        set_service.switch("original")
        original_before_redo = _tree_snapshot(store.paths.set_dir("original"))
        redo_preview = set_service.preview_redo("character/nika")
        assert redo_preview.operation == "redo"
        assert redo_preview.source_set == "original"
        assert redo_preview.destination_set == "original"
        assert redo_preview.approved_members == ("CH-NI", "CH-NI-ALT")
        assert redo_preview.unapproved_members == ("CH-NI-UN",)
        assert _tree_snapshot(store.paths.set_dir("original")) == (
            original_before_redo
        )
        redo_confirmation = redo_preview.confirmation()
        assert redo_confirmation.plan_hash == redo_preview.plan_hash
        redo_result = set_service.redo_group("character/nika", redo_confirmation)
        assert redo_result.plan_hash == redo_preview.plan_hash

        assert approvals.current_approval("original", "CH-NI") is None
        assert approvals.current_approval("original", "CH-NI-ALT") is None
        bg_approval = approvals.current_approval("original", "BG01")
        assert bg_approval is not None and bg_approval.attempt_number == 1
        assert [record.attempt_number for record in recorder.list("original", "CH-NI")] == [
            1,
            2,
        ]
        assert working.working_prompt("original", "CH-NI") == "Original override prompt"
        assert _tree_snapshot(backup_dir) == backup_before_redo
        assert store.events.read()[-1].type == "group.redone"

        return {
            "project_path": str(store.root),
            "empty_set_id": backup.set_id,
            "empty_set_isolation": empty_set_isolation,
            "copy_preview_matches_confirmation": (
                copy_preview.plan_hash == copy_confirmation.plan_hash
            ),
            "redo_preview_matches_confirmation": (
                redo_preview.plan_hash == redo_confirmation.plan_hash
            ),
            "members": list(copy_preview.members),
            "approved_members": list(copy_preview.approved_members),
            "unapproved_members": list(copy_preview.unapproved_members),
            "copied_from_provenance": copied_from_provenance,
            "approved_only_copy": approved_only_copy,
            "copied_hashes_verified": copied_hashes_verified,
            "source_set_unchanged": source_set_unchanged,
            "destination_untouched_by_source_redo": (
                _tree_snapshot(backup_dir) == backup_before_redo
            ),
            "copied_attempts": {
                "CH-NI": {
                    "attempt_number": 2,
                    "copied_from": copied_from,
                    "primary_sha256": copied.primary_image.sha256,
                },
                "CH-NI-ALT": {
                    "attempt_number": 1,
                    "copied_from": dict(alt_copied.copied_from or {}),
                },
            },
            "redo_cleared": ["CH-NI", "CH-NI-ALT"],
            "redo_preserved_outside_group": ["BG01"],
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Scenario 7: lossless export, sync conflicts, and transactional rollback
# ---------------------------------------------------------------------------


def _scenario_lossless_export_sync(
    report_dir: Path, work_dir: Path, provider: Any, qapp: Any
) -> dict[str, Any]:
    from assetgen.integrations import SyncConfirmation
    from assetgen.ui.project.sync_dialog import SyncDialog

    assets = (
        _make_asset(
            "CARD-A",
            order=10,
            title="Card A",
            destination="assets/cards/CARD-A.png",
        ),
        _make_asset(
            "CARD-B",
            order=20,
            title="Card B",
            image_format=ImageFormat.WEBP,
            destination="assets/cards/CARD-B.webp",
        ),
        _make_asset(
            "CARD-C",
            order=30,
            title="Card C",
            destination="assets/cards/CARD-C.png",
        ),
    )
    store, _inventory = _new_project(
        work_dir / "export-sync.assetgen", "Export Sync", assets=assets
    )
    try:
        models = tuple(provider.list_models())
        model_id = models[0].id
        alternate_model_id = models[1].id if len(models) > 1 else model_id
        service = GenerationService(store, provider)
        approvals = ApprovalService(store)
        generation_records: dict[str, AttemptRecord] = {}
        approval_records: dict[str, Any] = {}
        pixel_checks: dict[str, bool] = {}
        for asset in assets:
            record = _generate_with_service(
                service, "original", asset.id, model_id
            )
            approval = approvals.approve(
                "original", asset.id, record.attempt_number, actor="Operator"
            )
            generation_records[asset.id] = record
            approval_records[asset.id] = approval
            master_path = (
                _attempt_directory(
                    store, "original", asset.id, record.attempt_number
                )
                / record.primary_image.filename
            )
            export_path = store.root / approval.export_path
            assert export_path.is_file()
            assert _sha256_bytes(export_path.read_bytes()) == approval.export_sha256
            equal = _pixels_equal(master_path, export_path)
            if not equal:
                raise AssertionError(
                    f"lossless export pixel mismatch for {asset.id}"
                )
            if asset.output.format is ImageFormat.PNG:
                assert export_path.read_bytes() == master_path.read_bytes()
            pixel_checks[asset.id] = equal

        # Direct LosslessExporter pixel equality checks, including conversion.
        lossless_dir = work_dir / "lossless-check"
        lossless_dir.mkdir(parents=True, exist_ok=True)
        direct_results: dict[str, Any] = {}
        exporter_tool = LosslessExporter()
        conversions = (
            ("CARD-A", ".png"),
            ("CARD-B", ".webp"),
        )
        for asset_id, suffix in conversions:
            record = generation_records[asset_id]
            master_path = (
                _attempt_directory(store, "original", asset_id, record.attempt_number)
                / record.primary_image.filename
            )
            destination = lossless_dir / f"{asset_id}-lossless{suffix}"
            result = exporter_tool.export(master_path, destination)
            assert result.master_sha256 == _sha256_bytes(master_path.read_bytes())
            assert result.export_sha256 == _sha256_bytes(destination.read_bytes())
            if not _pixels_equal(master_path, destination):
                raise AssertionError(
                    f"direct lossless export pixel mismatch for {asset_id}"
                )
            direct_results[asset_id] = {
                "destination": str(destination),
                "master_sha256": result.master_sha256,
                "export_sha256": result.export_sha256,
                "pixel_equal": True,
            }
        lossless_pixel_equality = all(pixel_checks.values()) and all(
            item["pixel_equal"] for item in direct_results.values()
        )

        # Connect an external target through production TargetService settings.
        target = (work_dir / "external-target").resolve()
        target.mkdir(parents=True, exist_ok=True)
        settings_path = work_dir / "sync-settings.json"
        settings = AppSettings.load(settings_path)
        target_service = TargetService(settings)
        project_uuid = store.load_config().project_uuid
        link = target_service.connect(
            project_uuid,
            "folder-export",
            target,
            target_fingerprint(target),
        )
        assert settings_path.is_file()
        assert settings.get_external_root(project_uuid, "folder-export") == str(
            target
        )
        current_link = target_service.current(project_uuid, "folder-export")
        assert current_link is not None
        assert current_link.root.resolve() == target

        exporter = GenericFolderExporter(store)
        initial_plan = exporter.preview("original", link, mirror=False)
        assert initial_plan.conflicts == ()
        assert initial_plan.target_validated is False
        assert initial_plan.mirror is False
        assert {action.kind for action in initial_plan.actions} == {
            SyncActionKind.CREATE
        }
        assert len(initial_plan.actions) == 3
        initial_report = exporter.apply(
            initial_plan, initial_plan.confirm()
        )
        assert initial_report.target_validated is True
        assert len(initial_report.creates) == 3
        for asset_id, approval in approval_records.items():
            destination = target / str(
                next(
                    asset.output.destination
                    for asset in assets
                    if asset.id == asset_id
                )
            )
            assert destination.is_file()
            source_export = store.root / approval.export_path
            assert destination.read_bytes() == source_export.read_bytes()
        integration_path = store.paths.integration_file("original")
        assert integration_path.is_file()
        integration_text = integration_path.read_text(encoding="utf-8")
        assert str(target) not in integration_text
        assert str(target) not in (store.root / "project.json").read_text(
            encoding="utf-8"
        )

        # Tamper with an external target: preview/apply must stop at conflict.
        target_card_a = target / "assets" / "cards" / "CARD-A.png"
        tampered = b"tampered external destination bytes"
        target_card_a.write_bytes(tampered)
        before_conflict_integration = integration_path.read_bytes()
        before_conflict_events = store.paths.events.read_bytes()
        conflict_plan = exporter.preview("original", link, mirror=False)
        assert conflict_plan.conflicts, "tampering was not detected"
        conflict_destinations = [
            conflict.destination for conflict in conflict_plan.conflicts
        ]
        assert conflict_destinations == ["assets/cards/CARD-A.png"]
        conflict_error = None
        try:
            conflict_plan.confirm()
        except SyncConflict as exc:
            conflict_error = str(exc)
        else:
            raise AssertionError("conflicting plan was confirmable")
        forged_confirmation = SyncConfirmation(
            plan_hash=conflict_plan.plan_hash, allow_deletions=False
        )
        try:
            exporter.apply(conflict_plan, forged_confirmation)
        except SyncConflict as exc:
            apply_conflict_error = str(exc)
        else:
            raise AssertionError("conflicting plan was applied")
        assert "conflict" in apply_conflict_error.lower()
        assert target_card_a.read_bytes() == tampered
        assert integration_path.read_bytes() == before_conflict_integration
        assert store.paths.events.read_bytes() == before_conflict_events
        conflict_detected = True
        conflict_preserved = target_card_a.read_bytes() == tampered

        # Restore the external file to the last-synced hash so mirror sync can proceed.
        source_card_a = store.paths.export_file("original", "CARD-A")
        target_card_a.write_bytes(source_card_a.read_bytes())

        # New attempts for two assets + revoked approval for CARD-C create an
        # incomplete active set with an update/update/delete mirror plan.
        for asset_id in ("CARD-A", "CARD-B"):
            new_record = _generate_with_service(
                service, "original", asset_id, alternate_model_id
            )
            approvals.approve(
                "original",
                asset_id,
                new_record.attempt_number,
                actor="Operator",
            )
        approvals.revoke("original", "CARD-C", actor="Operator")
        assert approvals.current_approval("original", "CARD-C") is None
        mirror_plan = exporter.preview("original", link, mirror=True)
        assert mirror_plan.mirror is True
        assert mirror_plan.target_validated is True
        assert mirror_plan.conflicts == ()
        assert mirror_plan.missing_approvals == ("CARD-C",)
        updates = mirror_plan.updates
        deletions = mirror_plan.deletions
        assert {action.destination for action in updates} == {
            "assets/cards/CARD-A.png",
            "assets/cards/CARD-B.webp",
        }
        assert [action.destination for action in deletions] == [
            "assets/cards/CARD-C.png"
        ]
        try:
            mirror_plan.confirm()
        except ValidationFailed:
            pass
        else:
            raise AssertionError("mirror plan confirmed without deletion scope")

        before_target = _tree_snapshot(target)
        before_integration = integration_path.read_bytes()
        before_events = store.paths.events.read_bytes()

        # Exercise the production SyncDialog and its rollback verification.
        dialog = SyncDialog(store, settings)
        try:
            assert dialog.current_link is not None
            dialog.mirror_checkbox.setChecked(True)
            qapp.processEvents()
            ui_plan = dialog.preview_sync()
            assert ui_plan is not None and ui_plan.mirror is True
            assert len(ui_plan.deletions) == 1
            dialog.allow_deletions_checkbox.setChecked(True)
            qapp.processEvents()

            real_replace = os.replace
            target_replacements: list[Path] = []

            def failing_replace(source, destination, *args, **kwargs):
                destination_path = Path(destination)
                try:
                    destination_path.relative_to(target)
                except ValueError:
                    return real_replace(source, destination, *args, **kwargs)
                target_replacements.append(destination_path)
                if len(target_replacements) >= 2:
                    raise OSError(
                        errno.EIO, "injected commit-boundary failure"
                    )
                return real_replace(source, destination, *args, **kwargs)

            with patch.object(
                integration_base.os, "replace", failing_replace
            ):
                started = dialog.confirm_sync()
                assert started is True, dialog.last_error
                _wait_until(
                    qapp,
                    lambda: not dialog.busy and dialog.last_error is not None,
                    timeout=12.0,
                    description="rollback failure terminal display",
                )
            assert len(target_replacements) >= 2, (
                "fault injection did not reach the commit boundary"
            )
            assert dialog.last_report is None
            failure_message = dialog.last_error or ""
            assert "injected commit-boundary failure" in failure_message
            error_display = dialog.error_label.text()
            assert "sync failed" in error_display.lower(), error_display
            rollback_status = dialog.rollback_status or dialog.rollback_label.text()
            assert "preserved" in rollback_status.lower(), (
                "rollback status did not confirm preserved target state: "
                f"{rollback_status}"
            )
            assert dialog.prior_state_preserved is True, (
                "rollback did not preserve the previous target state"
            )
            assert _tree_snapshot(target) == before_target, (
                "target bytes changed after the failed sync rollback"
            )
            assert integration_path.read_bytes() == before_integration, (
                "integration records changed after the failed sync rollback"
            )
            assert store.paths.events.read_bytes() == before_events, (
                "events changed after the failed sync rollback"
            )
            leftovers = [
                path.name
                for path in target.parent.iterdir()
                if path.name.startswith(f".{target.name}.")
            ]
            assert leftovers == [], leftovers
            rollback_verified = True
            rollback_failure_recorded = True
            rollback_failure_displayed = True
        finally:
            _dispose_qt_widgets(qapp, dialog)

        # Confirm and apply the mirror deletion sync after the rolled-back attempt.
        final_plan = exporter.preview("original", link, mirror=True)
        assert final_plan.conflicts == ()
        final_report = exporter.apply(
            final_plan, final_plan.confirm(allow_deletions=True)
        )
        assert len(final_report.deletions) == 1
        assert not (target / "assets" / "cards" / "CARD-C.png").exists()
        for asset_id in ("CARD-A", "CARD-B"):
            destination = next(
                str(asset.output.destination)
                for asset in assets
                if asset.id == asset_id
            )
            approval = approvals.current_approval("original", asset_id)
            assert approval is not None
            assert (target / destination).read_bytes() == (
                store.root / approval.export_path
            ).read_bytes()
        mirror_deleted = not (target / "assets" / "cards" / "CARD-C.png").exists()

        return {
            "project_path": str(store.root),
            "target": str(target),
            "lossless_pixel_equality": lossless_pixel_equality,
            "approval_pixel_checks": pixel_checks,
            "direct_lossless_exports": direct_results,
            "initial_sync": {
                "creates": [action.destination for action in initial_report.creates],
                "plan_hash": initial_plan.plan_hash,
            },
            "tamper": {
                "tampered_destination": "assets/cards/CARD-A.png",
                "conflict_destinations": conflict_destinations,
                "conflict_error": conflict_error,
                "apply_conflict_error": apply_conflict_error,
                "preview_stopped": conflict_detected,
                "external_bytes_preserved": conflict_preserved,
            },
            "conflict_detected": conflict_detected,
            "conflict_preserved_external_bytes": conflict_preserved,
            "rollback": {
                "failure_message": failure_message,
                "error_display": error_display,
                "rollback_status": rollback_status,
                "prior_state_preserved": True,
                "target_bytes_preserved": True,
                "integration_unchanged": True,
                "events_unchanged": True,
                "injected_replacements": len(target_replacements),
            },
            "rollback_verified": rollback_verified,
            "rollback_failure_recorded": rollback_failure_recorded,
            "rollback_failure_displayed": rollback_failure_displayed,
            "mirror_sync": {
                "plan_hash": final_plan.plan_hash,
                "deleted": [action.destination for action in final_report.deletions],
                "missing_approvals": list(final_report.missing_approvals),
                "target_validated": final_report.target_validated,
            },
            "mirror_deleted": mirror_deleted,
        }
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Scenario 8: relaunch and restore exact workspace state
# ---------------------------------------------------------------------------


def _scenario_workspace_restore(
    report_dir: Path, work_dir: Path, provider: Any, qapp: Any
) -> dict[str, Any]:
    from PySide6.QtGui import QPalette

    from assetgen.project.secrets import CredentialService
    from assetgen.ui.launcher import ProjectLauncher
    from assetgen.ui.production.workspace import (
        WORKSPACE_STATE_KEY,
        ProductionWorkspace,
    )
    from assetgen.ui.theme import DARK_THEME, ThemeManager

    assets = (
        _make_asset("A", order=10, title="Alpha", prompt="Inventory prompt A"),
        _make_asset("B", order=20, title="Beta", prompt="Inventory prompt B"),
        _make_asset("C", order=30, title="Gamma", prompt="Inventory prompt C"),
    )
    store, _inventory = _new_project(
        work_dir / "workspace-restore.assetgen",
        "Workspace Restore",
        assets=assets,
    )
    project_root = store.root
    settings_path = work_dir / "settings.json"
    initial_theme = ThemeManager.current_mode()
    launcher = None
    launcher2 = None
    window = None
    restored_window = None
    try:
        approvals = ApprovalService(store)
        working = WorkingRepository(store)
        _record_attempt(store, "A", number=1, prompt="Attempt A1")
        approvals.approve("original", "A", 1, actor="Operator")
        _record_attempt(store, "B", number=1, prompt="Original B attempt")
        _record_attempt(store, "C", number=1, prompt="Attempt C1")
        approvals.approve("original", "C", 1, actor="Operator")
        working_prompt = "Persisted working prompt B"
        working.save_prompt_override("original", "B", working_prompt)
        store.close()
        store = None

        model_id = RecordingImageProvider().list_models()[0].id
        settings = AppSettings.load(settings_path)
        settings.model_id = model_id
        settings.save()

        launcher = ProjectLauncher(
            settings,
            credentials=CredentialService(env={}, keyring_backend=None),
            provider_factory=lambda: RecordingImageProvider(),
        )
        window = launcher.window
        window.resize(1110, 760)
        window.move(33, 44)
        window.set_theme("dark")
        window.show()
        qapp.processEvents()
        opened = launcher.open_project(project_root)
        assert opened.writable
        qapp.processEvents()
        assert window.current_destination == "Production"
        assert isinstance(window.production_workspace, ProductionWorkspace)
        workspace = window.production_workspace
        assert workspace.store is opened
        controller = window.production_controller
        assert controller is not None
        assert controller.chosen_model_id == model_id
        assert window.model_label.text() == f"Model: {model_id}"
        assert "No model chosen" not in window.model_label.text()
        assert "Approved: 2/3" in window.progress_label.text()

        # Create and switch sets through the real Project workspace and the
        # persistent top-bar selector, then return to the original set.
        created = window.project_workspace.set_manager.create_empty_set("Backup")
        assert created is not None and created.set_id == "backup"
        qapp.processEvents()
        assert window.set_selector.count() == 2
        backup_index = window.set_selector.findData("backup")
        assert backup_index >= 0
        window.set_selector.setCurrentIndex(backup_index)
        qapp.processEvents()
        assert opened.load_config().active_set == "backup"
        assert workspace.active_set_id == "backup"
        original_index = window.set_selector.findData("original")
        assert original_index >= 0
        window.set_selector.setCurrentIndex(original_index)
        qapp.processEvents()
        assert opened.load_config().active_set == "original"
        assert workspace.active_set_id == "original"

        assert workspace.select_asset("B") is True
        assert workspace.select_attempt(1) is True
        assert workspace.details.prompt_editor.toPlainText() == working_prompt
        assert workspace.details.prompt_badge_label.text() == "Edited"

        workspace.browser.search_edit.setText("beta")
        workspace.browser.status_combo.setCurrentIndex(
            workspace.browser.status_combo.findData("pending")
        )
        workspace.browser.type_combo.setCurrentIndex(
            workspace.browser.type_combo.findData("sprite")
        )
        workspace.browser.sort_combo.setCurrentIndex(
            workspace.browser.sort_combo.findData("generation_desc")
        )
        workspace.browser.grid_button.click()
        qapp.processEvents()
        width = workspace.splitter.width()
        assert width > 0
        # Respect the embedded pane minimum-size hints while choosing a
        # layout distinct from the default split.
        requested = [300, 594, max(120, width - 300 - 594)]
        workspace.set_pane_sizes(requested)
        qapp.processEvents()
        pane_sizes = list(workspace.pane_sizes())
        assert len(pane_sizes) == 3 and all(size > 0 for size in pane_sizes)

        # Viewer/comparison preferences persist with the workspace state.
        controller.set_viewer_background("dark")
        controller.viewer.canvas.set_zoom(1.75)
        controller.comparison.set_mode("divider")
        qapp.processEvents()
        assert workspace.viewer_preferences()["viewer_background"] == "dark"
        assert workspace.viewer_preferences()["comparison_mode"] == "divider"
        assert workspace.selected_asset_id == "B"
        assert workspace.selected_attempt_number == 1
        workspace.persist_state()
        qapp.processEvents()

        original_geometry = (
            window.width(),
            window.height(),
            window.x(),
            window.y(),
        )
        window.close()
        qapp.processEvents()
        assert launcher.store is None
        window = None
        launcher = None

        saved = AppSettings.load(settings_path)
        assert saved.theme == "dark"
        assert WORKSPACE_STATE_KEY in saved.window_state
        assert saved.window_state["width"] == original_geometry[0]
        assert saved.window_state["height"] == original_geometry[1]
        assert saved.window_state["last_open_project"] == str(
            project_root.resolve(strict=False)
        )
        assert saved.recent_projects == [str(project_root)]

        # Relaunch the real application shell: the last project opens
        # automatically, the saved model is restored, and workspace state is
        # reapplied without any network call.
        launcher2 = ProjectLauncher(
            saved,
            credentials=CredentialService(env={}, keyring_backend=None),
            provider_factory=lambda: RecordingImageProvider(),
        )
        restored_window = launcher2.window
        reopened_store = launcher2.store
        assert reopened_store is not None
        restored_window.show()
        qapp.processEvents()
        qapp.processEvents()
        assert restored_window.current_destination == "Production"
        assert restored_window.width() == original_geometry[0]
        assert restored_window.height() == original_geometry[1]
        assert restored_window.x() == original_geometry[2]
        assert restored_window.y() == original_geometry[3]
        assert restored_window.theme_selector.currentData() == "dark"
        assert ThemeManager.current_mode() == "dark"
        assert qapp.palette().color(QPalette.ColorRole.Window).name().lower() == (
            DARK_THEME["surface"].lower()
        )
        assert reopened_store.load_config().active_set == "original"
        assert {item.id for item in reopened_store.load_config().groups} == set()
        reopened_workspace = restored_window.production_workspace
        assert isinstance(reopened_workspace, ProductionWorkspace)
        assert reopened_workspace.store is reopened_store
        restored_controller = restored_window.production_controller
        assert restored_controller is not None
        assert restored_controller.chosen_model_id == model_id
        assert restored_window.model_label.text() == f"Model: {model_id}"
        assert restored_window.set_selector.count() == 2
        assert (
            restored_window.set_selector.currentData() == "original"
        )
        assert "Approved: 2/3" in restored_window.progress_label.text()
        assert "Project cost:" in restored_window.project_cost_label.text()
        assert restored_window.project_workspace.tabs.count() == 4
        assert restored_window.project_workspace.activity_table.rowCount() > 0

        assert reopened_workspace.active_set_id == "original"
        assert reopened_workspace.selected_asset_id == "B"
        assert reopened_workspace.selected_attempt_number == 1
        assert reopened_workspace.details.prompt_editor.toPlainText() == working_prompt
        assert reopened_workspace.browser.search_edit.text() == "beta"
        assert reopened_workspace.browser.status_combo.currentData() == "pending"
        assert reopened_workspace.browser.type_combo.currentData() == "sprite"
        assert (
            reopened_workspace.browser.sort_combo.currentData()
            == "generation_desc"
        )
        assert reopened_workspace.browser.presentation == "grid"
        assert list(reopened_workspace.pane_sizes()) == pane_sizes
        assert restored_controller.viewer.canvas.background_mode == "dark"
        assert abs(restored_controller.viewer.canvas.zoom_factor - 1.75) < 1e-6
        assert restored_controller.comparison.mode == "divider"

        return {
            "project_root": str(project_root),
            "settings_path": str(settings_path),
            "restored": True,
            "relaunch_via_launcher": True,
            "entry_path": "launcher-restore-last-project",
            "active_set": reopened_workspace.active_set_id,
            "set_ids": sorted(
                item.set_id for item in SetService(reopened_store).summaries()
            ),
            "selected_asset_id": reopened_workspace.selected_asset_id,
            "selected_attempt_number": reopened_workspace.selected_attempt_number,
            "working_prompt": reopened_workspace.details.prompt_editor.toPlainText(),
            "model_id": restored_controller.chosen_model_id,
            "top_bar": {
                "model": restored_window.model_label.text(),
                "progress": restored_window.progress_label.text(),
                "project_cost": restored_window.project_cost_label.text(),
                "activity": restored_window.activity_label.text(),
            },
            "viewer_preferences": reopened_workspace.viewer_preferences(),
            "filters": {
                "search": reopened_workspace.browser.search_edit.text(),
                "status": reopened_workspace.browser.status_combo.currentData(),
                "type": reopened_workspace.browser.type_combo.currentData(),
                "sort": reopened_workspace.browser.sort_combo.currentData(),
                "presentation": reopened_workspace.browser.presentation,
            },
            "theme": saved.theme,
            "window_state_present": WORKSPACE_STATE_KEY in saved.window_state,
            "window_geometry": list(original_geometry),
            "pane_sizes": pane_sizes,
            "recent_projects": saved.recent_projects,
        }
    finally:
        for item in (launcher2, launcher):
            if item is not None:
                try:
                    item.close_project()
                except Exception:
                    pass
        _dispose_qt_widgets(qapp, restored_window, window)
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        try:
            ThemeManager.apply(initial_theme)
            if qapp is not None:
                qapp.processEvents()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Scenario 9: isolated first-run configuration and bundled runtime imports
# ---------------------------------------------------------------------------


def _isolated_config_root(work_dir: Path) -> tuple[Path, str]:
    # Acceptance always stays inside the report/work sandbox; never reuse an
    # ambient XDG_CONFIG_HOME even when it points outside the real ~/.config.
    return (work_dir / "isolated-config").resolve(), "report_isolated_config"


def _scenario_first_run_bundle(
    report_dir: Path, work_dir: Path, provider: Any, qapp: Any
) -> dict[str, Any]:
    from assetgen.ui.inventory import raw_editor

    config_root, config_strategy = _isolated_config_root(work_dir)
    data_root = (work_dir / "isolated-data").resolve()
    cache_root = (work_dir / "isolated-cache").resolve()
    env_keys = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME")
    previous_env = {key: os.environ.get(key) for key in env_keys}
    try:
        os.environ["XDG_CONFIG_HOME"] = str(config_root)
        os.environ["XDG_DATA_HOME"] = str(data_root)
        os.environ["XDG_CACHE_HOME"] = str(cache_root)

        default_path = AppSettings.default_path()
        assert default_path.resolve(strict=False).is_relative_to(
            config_root.resolve(strict=False)
        ), (default_path, config_root)
        assert not default_path.exists()
        settings = AppSettings.load(default_path)
        assert settings.theme == "system"
        settings.theme = "light"
        settings.save()
        assert default_path.is_file()
        settings_path = default_path
        settings_text = settings_path.read_text(encoding="utf-8")
        loaded_settings = loads_json(settings_text)
        assert isinstance(loaded_settings, dict)
        mode = stat.S_IMODE(settings_path.stat().st_mode)
        mode_owner_only = (mode & 0o077) == 0 and bool(mode & 0o400)
        assert mode_owner_only, oct(mode)
        directory_exists = settings_path.parent.is_dir()
        assert directory_exists
        lowered = settings_text.lower()
        forbidden_markers = ("api_key", "secret", "password", "token", "sk-")
        no_secret_fields = not any(
            marker in lowered for marker in forbidden_markers
        )
        assert no_secret_fields
        expected_keys = {
            "model_id",
            "theme",
            "viewer",
            "window_state",
            "recent_projects",
            "external_roots",
        }
        assert expected_keys <= set(loaded_settings)
        assert loaded_settings["theme"] == "light"

        runtime_imports: dict[str, dict[str, Any]] = {}
        for module_name in (
            "PIL",
            "PIL.Image",
            "PySide6",
            "keyring",
            "platformdirs",
            "assetgen",
        ):
            module = importlib.import_module(module_name)
            version = getattr(module, "__version__", None)
            if module_name == "PIL":
                version = getattr(module, "__version__", version)
            runtime_imports[module_name] = {
                "available": True,
                "version": str(version) if version is not None else None,
                "origin": str(getattr(module, "__file__", "") or ""),
            }
        assert all(
            entry["available"] for entry in runtime_imports.values()
        )

        frozen = bool(getattr(sys, "frozen", False))
        runtime = {
            "frozen": frozen,
            "source_or_frozen": "frozen" if frozen else "source",
            "executable": str(Path(sys.executable)),
            "argv0": sys.argv[0] if sys.argv else "",
            "bundle_dir": str(getattr(sys, "_MEIPASS", "") or ""),
            "python_version": platform.python_version(),
            "platform": sys.platform,
        }

        format_help_text = raw_editor.load_format_help_text()
        assert format_help_text.strip()
        assert "# AssetGen Project Text Format" in format_help_text
        repo_docs_path = raw_editor._repo_docs_path()
        meipass = getattr(sys, "_MEIPASS", None)
        candidate_docs = []
        if meipass:
            candidate_docs.append(
                Path(meipass) / "docs" / "project-format.md"
            )
        candidate_docs.append(
            Path(__file__).resolve().parents[2] / "docs" / "project-format.md"
        )
        bundled_docs_path = next(
            (path for path in candidate_docs if path.is_file()), None
        )
        assert bundled_docs_path is not None
        bundled_data_available = True
        format_help = {
            "available": True,
            "bundled_data_available": bundled_data_available,
            "bundled_data_path": str(bundled_docs_path),
            "loaded_from_repo_docs": repo_docs_path.is_file(),
            "chars": len(format_help_text),
            "is_fallback": format_help_text == raw_editor.FORMAT_HELP_FALLBACK,
        }

        return {
            "isolated_config": {
                "config_strategy": config_strategy,
                "config_root": str(config_root),
                "settings_file": str(settings_path),
                "settings_exists": settings_path.is_file(),
                "settings_mode": oct(mode),
                "mode_owner_only": mode_owner_only,
                "directory_exists": directory_exists,
                "directory_mode": oct(
                    stat.S_IMODE(settings_path.parent.stat().st_mode)
                ),
                "settings_keys": sorted(loaded_settings),
                "no_secret_fields": no_secret_fields,
                "theme": loaded_settings["theme"],
            },
            "runtime_imports": runtime_imports,
            "runtime": runtime,
            "format_help": format_help,
        }
    finally:
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ---------------------------------------------------------------------------
# Acceptance entry point
# ---------------------------------------------------------------------------


def run_acceptance(
    report_dir: Path, provider: ImageProvider
) -> AcceptanceReport:
    """Run all nine approved scenarios with isolated project data.

    Every scenario failure is captured in the report while remaining scenarios
    still run, so the returned report always lists all nine scenarios.
    """

    report_root = Path(report_dir).expanduser().resolve()
    report_root.mkdir(parents=True, exist_ok=True)
    for subdirectory in ("work", "artifacts"):
        target_dir = report_root / subdirectory
        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

    from assetgen.ui.application import create_application

    qapp = create_application(
        ["assetgen", "--acceptance-report", str(report_root)]
    )
    previous_quit = qapp.quitOnLastWindowClosed()
    qapp.setQuitOnLastWindowClosed(False)
    started_at = _utc_now()
    scenarios: list[AcceptanceScenario] = []
    runners: list[tuple[str, Any]] = [
        ("inventory-validation", _scenario_inventory_validation),
        ("exitwound-import", _scenario_exitwound_import),
        ("generation-review", _scenario_generation_review),
        ("generation-policy", _scenario_generation_policy),
        ("second-review-history", _scenario_second_review_history),
        ("set-isolation-groups", _scenario_set_isolation_groups),
        ("lossless-export-sync", _scenario_lossless_export_sync),
        ("workspace-restore", _scenario_workspace_restore),
        ("first-run-bundle", _scenario_first_run_bundle),
    ]
    try:
        for scenario_id, runner in runners:
            scenario_started = _utc_now()
            work_dir = report_root / "work" / scenario_id
            work_dir.mkdir(parents=True, exist_ok=True)
            status = "passed"
            error: str | None = None
            details: dict[str, Any]
            try:
                details = runner(report_root, work_dir, provider, qapp)
                if not isinstance(details, dict):
                    details = {"value": details}
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                status = "failed"
                error = f"{type(exc).__name__}: {exc}"
                details = {
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                    "traceback": traceback.format_exc(),
                }
            finally:
                try:
                    qapp.processEvents()
                except Exception:
                    pass
            scenario_completed = _utc_now()
            scenarios.append(
                AcceptanceScenario(
                    scenario_id=scenario_id,
                    title=SCENARIO_TITLES[scenario_id],
                    status=status,
                    details=details,
                    started_at=scenario_started,
                    completed_at=scenario_completed,
                    error=error,
                )
            )
    finally:
        try:
            qapp.setQuitOnLastWindowClosed(previous_quit)
        except Exception:
            pass

    artifacts = {
        "llm_inventory": str(
            report_root / "artifacts" / "llm-inventory.txt"
        ),
        "report_json": str(report_root / REPORT_JSON_NAME),
        "report_markdown": str(report_root / REPORT_MARKDOWN_NAME),
    }
    report = AcceptanceReport(
        report_dir=report_root,
        scenarios=tuple(scenarios),
        provider_mode="recording",
        started_at=started_at,
        completed_at=_utc_now(),
        artifacts=artifacts,
    )
    report.write()
    return report
