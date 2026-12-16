"""Recovery and quarantine tests for incomplete attempt directories."""

from __future__ import annotations

import hashlib
import json
import shutil
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from assetgen.domain.attempts import (
    COMPLETION_MARKER,
    PROMPT_NOT_RECORDED,
    AttemptImage,
    AttemptRecord,
)
from assetgen.domain.errors import IntegrityError
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from assetgen.formats.inventory import write_inventory
from assetgen.generation import (
    ModelCapabilities,
    ModelInfo,
    ProviderImage,
    ProviderResult,
)
from assetgen.generation.service import AttemptRecorder, GenerationService
from assetgen.project.recovery import (
    QuarantinedAttempt,
    RecoveryReport,
    recover_incomplete_attempts,
)
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository
from assetgen.generation.errors import ProviderResponseError


def make_png(size=(24, 16), color=(120, 30, 200, 255)) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


PNG = make_png()
PNG_OTHER = make_png((12, 12), (1, 2, 3, 255))

BASE_CAPABILITIES = {
    "output_format": {"values": ["png"]},
    "background": {"values": ["auto", "opaque", "transparent"]},
    "aspect_ratio": {"values": ["1:1", "3:4", "auto"]},
    "resolution": {"values": ["1K", "2K"]},
    "input_references": {"max": 4},
}
MODEL = ModelInfo(
    id="test/model",
    name="Test Model",
    capabilities=ModelCapabilities.from_supported_parameters(BASE_CAPABILITIES),
)


def make_asset(asset_id: str = "BG01", *, order: int = 10) -> AssetDefinition:
    return AssetDefinition(
        id=asset_id,
        title=f"{asset_id} title",
        kind="sprite",
        order=order,
        generate=True,
        output=OutputSpec(
            size=(1024, 1024),
            aspect=(1, 1),
            alpha=Alpha.OPAQUE,
            format=ImageFormat.PNG,
            destination=f"assets/{asset_id}.png",
        ),
        prompt=f"Prompt for {asset_id}",
    )


@pytest.fixture
def store(tmp_path):
    project = ProjectStore.create(tmp_path / "Demo.assetgen", "Demo")
    project.paths.inventory.write_text(
        write_inventory((make_asset("BG01"), make_asset("BG02", order=20))),
        encoding="utf-8",
    )
    try:
        yield project
    finally:
        project.close()


def write_incomplete(
    store: ProjectStore,
    name: str = ".incomplete-001-deadbeef",
    *,
    set_id: str = "original",
    asset_id: str = "BG01",
    prompt: str = "Submitted prompt.",
    image: bytes = PNG,
) -> Path:
    directory = store.paths.asset_attempts_dir(set_id, asset_id) / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "prompt.txt").write_text(prompt, encoding="utf-8")
    (directory / "01.png").write_bytes(image)
    return directory


def write_completed_attempt(
    store: ProjectStore,
    *,
    set_id: str = "original",
    asset_id: str = "BG01",
) -> Path:
    recorder = AttemptRecorder(store)
    handle = recorder.begin(set_id, asset_id, prompt="Prompt snapshot.")
    record = recorder.complete(
        handle,
        provider="openrouter",
        model=MODEL.id,
        elapsed_s=0.5,
        cost_usd=Decimal("0.02"),
        images=(ProviderImage(PNG, "image/png"),),
        specification={"test": True},
    )
    return store.paths.attempt_dir(set_id, asset_id, record.attempt_number)


def test_recovery_quarantines_incomplete_attempt_and_preserves_image(store):
    incomplete = write_incomplete(store)
    original_files = {
        path.name: path.read_bytes() for path in incomplete.iterdir() if path.is_file()
    }
    report = recover_incomplete_attempts(store.root)
    assert isinstance(report, RecoveryReport)
    assert report.has_findings is True
    assert len(report.quarantined) == 1
    entry = report.quarantined[0]
    assert isinstance(entry, QuarantinedAttempt)
    assert entry.original_path == incomplete
    assert not incomplete.exists()
    assert entry.quarantine_path.is_dir()
    assert entry.quarantine_path.is_relative_to(store.root / "quarantine")
    assert {
        path.name: path.read_bytes()
        for path in entry.quarantine_path.iterdir()
        if path.is_file()
    } == original_files
    assert any(str(entry.original_path) in message for message in report.messages)
    # Recovery is idempotent.
    second = recover_incomplete_attempts(store.root)
    assert second.quarantined == ()
    assert second.has_findings is False


def test_recovery_quarantines_numeric_dir_without_completion_marker(store):
    directory = store.paths.attempt_dir("original", "BG01", 1)
    directory.mkdir(parents=True)
    (directory / "01.png").write_bytes(PNG)
    (directory / "prompt.txt").write_text("Prompt.", encoding="utf-8")
    (directory / "attempt.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "set_id": "original",
                "asset_id": "BG01",
                "attempt_number": 1,
            }
        ),
        encoding="utf-8",
    )
    report = recover_incomplete_attempts(store.root)
    assert len(report.quarantined) == 1
    assert not directory.exists()
    quarantined = report.quarantined[0].quarantine_path
    assert (quarantined / "01.png").read_bytes() == PNG
    assert AttemptRecorder(store).list("original", "BG01") == ()


def test_recovery_quarantines_truncated_attempt_json(store):
    directory = store.paths.attempt_dir("original", "BG01", 1)
    directory.mkdir(parents=True)
    (directory / "01.png").write_bytes(PNG)
    (directory / "prompt.txt").write_text("Prompt.", encoding="utf-8")
    (directory / "attempt.json").write_text("{\"format_version\": 1", encoding="utf-8")
    report = recover_incomplete_attempts(store.root)
    assert len(report.quarantined) == 1
    assert not directory.exists()
    assert report.quarantined[0].reason
    assert (report.quarantined[0].quarantine_path / "attempt.json").read_text(
        encoding="utf-8"
    ) == "{\"format_version\": 1"


def test_recovery_quarantines_attempt_with_missing_or_tampered_file(store):
    completed = write_completed_attempt(store)
    (completed / "01.png").write_bytes(PNG_OTHER)
    report = recover_incomplete_attempts(store.root)
    assert len(report.quarantined) == 1
    assert not completed.exists()
    moved = report.quarantined[0].quarantine_path
    assert (moved / "01.png").read_bytes() == PNG_OTHER
    assert AttemptRecorder(store).list("original", "BG01") == ()


def test_recovery_leaves_valid_completed_attempts_untouched(store):
    completed = write_completed_attempt(store)
    before = {
        path.name: path.read_bytes() for path in sorted(completed.iterdir()) if path.is_file()
    }
    report = recover_incomplete_attempts(store.root)
    assert report.quarantined == ()
    assert report.has_findings is False
    assert {
        path.name: path.read_bytes() for path in sorted(completed.iterdir()) if path.is_file()
    } == before
    records = AttemptRecorder(store).list("original", "BG01")
    assert len(records) == 1
    assert records[0].attempt_number == 1


def test_recovery_preserves_prompt_unavailable_imported_attempt(store):
    recorder = AttemptRecorder(store)
    handle = recorder.begin("original", "BG01", prompt=None)
    recorder.complete(
        handle,
        provider="openrouter",
        model=MODEL.id,
        elapsed_s=0.1,
        cost_usd=None,
        images=(ProviderImage(PNG, "image/png"),),
        prompt_unavailable_marker=PROMPT_NOT_RECORDED,
        specification={"legacy": True},
    )
    report = recover_incomplete_attempts(store.root)
    assert report.quarantined == ()
    assert len(recorder.list("original", "BG01")) == 1


def test_failed_generation_diagnostic_is_quarantined_and_number_not_reused(store):
    provider = RecordingProviderWithBadImage()
    service = GenerationService(store, provider)
    prepared = service.prepare("original", "BG01", MODEL)
    with pytest.raises(ProviderResponseError):
        service.generate(prepared, service.confirm(prepared))
    asset_dir = store.paths.asset_attempts_dir("original", "BG01")
    incomplete_entries = list(asset_dir.iterdir())
    assert len(incomplete_entries) == 1
    assert incomplete_entries[0].name.startswith(".incomplete-")
    assert (incomplete_entries[0] / "prompt.txt").read_text(encoding="utf-8") == (
        prepared.prompt
    )
    assert (incomplete_entries[0] / "attempt.json").exists() is False
    report = recover_incomplete_attempts(store.root)
    assert len(report.quarantined) == 1
    # A failed attempt consumes a number; recovery never reuses it.
    provider.result = ProviderResult(
        images=(ProviderImage(PNG, "image/png"),),
        cost_usd=Decimal("0.01"),
        elapsed_s=0.2,
    )
    provider.fail = False
    prepared2 = service.prepare("original", "BG01", MODEL)
    record = service.generate(prepared2, service.confirm(prepared2))
    assert record.attempt_number == 2


def test_quarantine_collision_uses_unique_name(store):
    first = write_incomplete(store, ".incomplete-001-same")
    report_one = recover_incomplete_attempts(store.root)
    assert len(report_one.quarantined) == 1
    second = write_incomplete(store, ".incomplete-001-same", image=PNG_OTHER)
    report_two = recover_incomplete_attempts(store.root)
    assert len(report_two.quarantined) == 1
    first_path = report_one.quarantined[0].quarantine_path
    second_path = report_two.quarantined[0].quarantine_path
    assert first_path != second_path
    assert first_path.is_dir() and second_path.is_dir()
    assert (first_path / "01.png").read_bytes() == PNG
    assert (second_path / "01.png").read_bytes() == PNG_OTHER


def test_recovery_ignores_unrelated_project_files(store):
    export = store.paths.export_file("original", "BG01", ".png")
    export.parent.mkdir(parents=True, exist_ok=True)
    export.write_bytes(PNG)
    state_bytes = store.paths.state_file("original").read_bytes()
    report = recover_incomplete_attempts(store.root)
    assert report.quarantined == ()
    assert export.read_bytes() == PNG
    assert store.paths.state_file("original").read_bytes() == state_bytes


class RecordingProviderWithBadImage:
    def __init__(self):
        self.fail = True
        self.result = ProviderResult(
            images=(ProviderImage(b"not-an-image", "image/png"),),
            cost_usd=Decimal("0.01"),
            elapsed_s=0.2,
        )
        self.calls = []

    def list_models(self):
        return (MODEL,)

    def generate(self, request):
        self.calls.append(request)
        if self.fail:
            return ProviderResult(
                images=(ProviderImage(b"not-an-image", "image/png"),),
                cost_usd=Decimal("0.01"),
                elapsed_s=0.2,
            )
        return self.result
