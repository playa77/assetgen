"""Confirmed generation, stale confirmations, and immutable attempt tests."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from PIL import Image

from assetgen.domain.attempts import (
    PROMPT_NOT_RECORDED,
    AttemptImage,
    AttemptRecord,
    GenerationConfirmation,
    PreparedGeneration,
)
from assetgen.domain.errors import ConflictError, IntegrityError
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from assetgen.domain.project import AssetApproval, AssetState, AssetStatus, SetState
from assetgen.formats.inventory import write_inventory
from assetgen.generation import (
    ModelCapabilities,
    ModelInfo,
    ProviderImage,
    ProviderRequest,
    ProviderResult,
)
from assetgen.generation.errors import (
    ProviderRefusal,
    ProviderResponseError,
    ProviderTransportError,
)
from assetgen.generation.service import AttemptRecorder, GenerationService
from assetgen.project.inventory import InventoryService
from assetgen.project.recovery import recover_incomplete_attempts
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository


def make_png(size=(32, 20), color=(255, 0, 0, 255)) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def make_jpeg(size=(40, 30), color=(0, 255, 0)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return buffer.getvalue()


def make_webp(size=(16, 16), color=(0, 0, 255, 255)) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="WEBP", lossless=True)
    return buffer.getvalue()


PNG_A = make_png()
PNG_B = make_png((20, 12), (0, 128, 255, 255))
JPEG_C = make_jpeg()
WEBP_D = make_webp()

BASE_CAPABILITIES = {
    "output_format": {"values": ["png", "jpeg", "webp"]},
    "background": {"values": ["auto", "transparent", "opaque"]},
    "aspect_ratio": {"values": ["1:1", "3:4", "16:9", "auto"]},
    "resolution": {"values": ["1K", "1.5K", "2K", "4K"]},
    "input_references": {"max": 10},
}


def make_model(model_id: str = "test/model", name: str = "Test Model") -> ModelInfo:
    return ModelInfo(
        id=model_id,
        name=name,
        capabilities=ModelCapabilities.from_supported_parameters(BASE_CAPABILITIES),
    )


MODEL = make_model()
MODEL_ALT = make_model("test/other-model", "Other Model")


def make_asset(
    asset_id: str = "BG01",
    *,
    order: int = 10,
    prompt: str = "Inventory prompt for BG01",
    references: tuple[str, ...] = (),
    alpha: Alpha = Alpha.OPAQUE,
    size: tuple[int, int] = (1024, 1024),
    aspect: tuple[int, int] = (1, 1),
    destination: str | None = None,
) -> AssetDefinition:
    return AssetDefinition(
        id=asset_id,
        title=f"{asset_id} title",
        kind="sprite",
        order=order,
        generate=True,
        output=OutputSpec(
            size=size,
            aspect=aspect,
            alpha=alpha,
            format=ImageFormat.PNG,
            destination=destination or f"assets/{asset_id}.png",
        ),
        prompt=prompt,
        references=references,
    )


def valid_result(
    *,
    images: tuple[ProviderImage, ...] | None = None,
    cost_usd: Decimal | None = Decimal("0.0123"),
    elapsed_s: float = 1.5,
) -> ProviderResult:
    if images is None:
        images = (ProviderImage(PNG_A, "image/png"),)
    return ProviderResult(images=images, cost_usd=cost_usd, elapsed_s=elapsed_s)


class RecordingProvider:
    """In-process fake provider; never opens a socket."""

    def __init__(self, *, result_factory=None, models=(MODEL, MODEL_ALT)):
        self.result_factory = result_factory or (lambda request: valid_result())
        self.calls: list[ProviderRequest] = []
        self.models = tuple(models)
        self.error: BaseException | None = None
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block = False
        self.delay = 0.0
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def list_models(self) -> tuple[ModelInfo, ...]:
        return self.models

    def generate(self, request: ProviderRequest) -> ProviderResult:
        with self._lock:
            self.calls.append(request)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.entered.set()
            if self.block:
                if not self.release.wait(5):
                    raise AssertionError("test failed to release blocked provider")
            if self.delay:
                time.sleep(self.delay)
            if self.error is not None:
                raise self.error
            return self.result_factory(request)
        finally:
            with self._lock:
                self.active -= 1


def configure_store(store: ProjectStore) -> None:
    assets = (
        make_asset("BG01", order=10, prompt="Inventory prompt for BG01"),
        make_asset("BG02", order=20, prompt="Inventory prompt for BG02"),
        make_asset(
            "CH-NI",
            order=30,
            prompt="Child inventory prompt",
            references=("BG01",),
        ),
    )
    store.paths.inventory.write_text(write_inventory(assets), encoding="utf-8")


def approve_reference(store: ProjectStore, asset_id: str, data: bytes) -> Path:
    relative = f"sets/original/exports/{asset_id}.png"
    target = store.root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    state = store.load_state("original")
    states = dict(state.assets)
    states[asset_id] = AssetState(
        status=AssetStatus.APPROVED,
        approval=AssetApproval(
            attempt_number=1,
            master_sha256=hashlib.sha256(b"master:" + data).hexdigest(),
            export_path=relative,
            export_sha256=hashlib.sha256(data).hexdigest(),
            model=MODEL.id,
            specification_revision="rev-1",
            actor="tester",
            timestamp="2026-12-15T00:00:00Z",
        ),
    )
    store.save_state("original", SetState(set_id="original", assets=states))
    return target


@pytest.fixture
def store(tmp_path):
    project = ProjectStore.create(tmp_path / "Demo.assetgen", "Demo")
    configure_store(project)
    try:
        yield project
    finally:
        project.close()


@pytest.fixture
def provider():
    return RecordingProvider()


@pytest.fixture
def service(store, provider):
    return GenerationService(store, provider)


@pytest.fixture
def prepared(service):
    return service.prepare("original", "BG01", MODEL)


# ---- confirmation and attempt integrity ---------------------------------


def test_bad_image_never_completes_attempt(service, prepared, provider, store):
    provider.result_factory = lambda request: valid_result(
        images=(ProviderImage(b"\x89PNG\r\n\x1a\n", "image/png"),)
    )
    confirmation = service.confirm(prepared)
    with pytest.raises(ProviderResponseError):
        service.generate(prepared, confirmation)
    assert service.attempts.list("original", prepared.asset_id) == ()
    assert len(recover_incomplete_attempts(store.root).quarantined) == 1


@pytest.mark.parametrize(
    "case",
    [
        "truncated-png",
        "unknown-signature",
        "duplicate-images",
        "empty-images",
        "invalid-cost-negative",
        "invalid-cost-nan",
        "wrong-media-type",
    ],
)
def test_malformed_provider_result_never_completes_attempt(
    store, case
):
    if case == "truncated-png":
        image = ProviderImage(PNG_A[:12], "image/png")
        factory = lambda request: valid_result(images=(image,))
    elif case == "unknown-signature":
        image = ProviderImage(b"GIF89a not allowed", "image/gif")
        factory = lambda request: valid_result(images=(image,))
    elif case == "duplicate-images":
        image = ProviderImage(PNG_A, "image/png")
        factory = lambda request: valid_result(images=(image, image))
    elif case == "empty-images":
        factory = lambda request: valid_result(images=())
    elif case == "invalid-cost-negative":
        def factory(request):
            return ProviderResult(
                images=(ProviderImage(PNG_A, "image/png"),),
                cost_usd=Decimal("-0.01"),
                elapsed_s=0.5,
            )
    elif case == "invalid-cost-nan":
        def factory(request):
            return ProviderResult(
                images=(ProviderImage(PNG_A, "image/png"),),
                cost_usd=Decimal("NaN"),
                elapsed_s=0.5,
            )
    else:
        factory = lambda request: ProviderResult(
            images=(ProviderImage(PNG_A, "image/jpeg"),),
            cost_usd=Decimal("0.01"),
            elapsed_s=0.5,
        )
    provider = RecordingProvider(result_factory=factory)
    service = GenerationService(store, provider)
    prepared = service.prepare("original", "BG01", MODEL)
    confirmation = service.confirm(prepared)
    with pytest.raises(ProviderResponseError):
        service.generate(prepared, confirmation)
    assert service.attempts.list("original", "BG01") == ()
    assert len(provider.calls) == 1
    assert not store.paths.attempt_dir("original", "BG01", 1).exists()
    assert len(recover_incomplete_attempts(store.root).quarantined) == 1


def test_decompression_bomb_image_never_completes_attempt(store, monkeypatch):
    # A tiny Pillow limit turns a normal PNG into an oversized/decompression
    # bomb response without editing any global project settings.
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)
    provider = RecordingProvider()
    service = GenerationService(store, provider)
    prepared = service.prepare("original", "BG01", MODEL)
    confirmation = service.confirm(prepared)
    with pytest.raises(ProviderResponseError):
        service.generate(prepared, confirmation)
    assert service.attempts.list("original", "BG01") == ()
    assert len(recover_incomplete_attempts(store.root).quarantined) == 1


def test_provider_refusal_leaves_diagnostic_incomplete_and_no_attempt(service, provider, prepared, store):
    provider.error = ProviderRefusal(400, "moderation refused")
    confirmation = service.confirm(prepared)
    with pytest.raises(ProviderRefusal) as raised:
        service.generate(prepared, confirmation)
    assert "moderation refused" in str(raised.value)
    assert service.attempts.list("original", "BG01") == ()
    assert len(recover_incomplete_attempts(store.root).quarantined) == 1
    # A confirmation authorizes one paid call only.
    with pytest.raises(ConflictError):
        service.generate(prepared, confirmation)


def test_stale_confirmation_rejected_when_prompt_changes(service, provider, store, prepared):
    confirmation = service.confirm(prepared)
    WorkingRepository(store).save_prompt_override("original", "BG01", "Edited prompt.")
    with pytest.raises(ConflictError):
        service.generate(prepared, confirmation)
    assert provider.calls == []
    assert service.attempts.list("original", "BG01") == ()
    with pytest.raises(ConflictError):
        service.confirm(prepared)


def test_stale_confirmation_rejected_when_asset_specification_changes(service, provider, store, prepared):
    confirmation = service.confirm(prepared)
    inventory = InventoryService(store)
    asset = inventory.asset("BG01")
    changed = replace(
        asset,
        output=replace(asset.output, destination=PurePosixPath("assets/changed.png")),
    )
    inventory.update_asset(changed, store.inventory_hash(), actor="tester")
    with pytest.raises(ConflictError):
        service.generate(prepared, confirmation)
    assert provider.calls == []
    assert service.attempts.list("original", "BG01") == ()


def test_stale_confirmation_rejected_when_reference_changes(store):
    approve_reference(store, "BG01", PNG_A)
    provider = RecordingProvider()
    service = GenerationService(store, provider)
    prepared = service.prepare("original", "CH-NI", MODEL)
    confirmation = service.confirm(prepared)
    # Replace the approved export and its recorded hash with different bytes.
    approve_reference(store, "BG01", PNG_B)
    with pytest.raises(ConflictError):
        service.generate(prepared, confirmation)
    assert provider.calls == []
    assert service.attempts.list("original", "CH-NI") == ()


def test_mismatched_confirmation_rejected(service, provider, prepared):
    confirmation = service.confirm(prepared)
    other_prepared = service.prepare("original", "BG01", MODEL_ALT)
    with pytest.raises(ConflictError):
        service.generate(other_prepared, confirmation)
    with pytest.raises(ConflictError):
        service.generate(prepared, replace(confirmation, request_hash="0" * 64))
    with pytest.raises(ConflictError):
        service.generate(prepared, replace(confirmation, model="other/model"))
    with pytest.raises(ConflictError):
        service.generate(prepared, replace(confirmation, prompt_sha256="0" * 64))
    with pytest.raises(ConflictError):
        service.generate(prepared, replace(confirmation, prepared_fingerprint="0" * 64))
    assert provider.calls == []


def test_confirmation_is_single_use(service, provider, prepared):
    confirmation = service.confirm(prepared)
    record = service.generate(prepared, confirmation)
    assert record.attempt_number == 1
    with pytest.raises(ConflictError):
        service.generate(prepared, confirmation)
    assert len(provider.calls) == 1
    # A fresh explicit confirmation permits a later regeneration attempt.
    second = service.generate(prepared, service.confirm(prepared))
    assert second.attempt_number == 2
    assert len(provider.calls) == 2


def test_confirmation_fields_match_prepared_hashes(service, prepared):
    confirmation = service.confirm(prepared)
    assert isinstance(prepared, PreparedGeneration)
    assert isinstance(confirmation, GenerationConfirmation)
    assert confirmation.set_id == prepared.set_id
    assert confirmation.asset_id == prepared.asset_id
    assert confirmation.model == prepared.model
    assert confirmation.request_hash == prepared.request_hash
    assert confirmation.prompt_sha256 == prepared.prompt_sha256
    assert confirmation.reference_hashes == prepared.reference_hashes
    assert confirmation.missing_references == prepared.missing_references
    assert confirmation.specification_sha256 == prepared.specification_sha256
    assert confirmation.matches(prepared)


# ---- serialization and same-asset concurrency ---------------------------


def test_no_duplicate_same_asset_concurrent_call(service, provider, store, prepared):
    provider.block = True
    confirmation_one = service.confirm(prepared)
    outcomes: list[AttemptRecord] = []
    errors: list[BaseException] = []

    def run_first():
        try:
            outcomes.append(service.generate(prepared, confirmation_one))
        except BaseException as exc:  # pragma: no cover - assertion path
            errors.append(exc)

    thread = threading.Thread(target=run_first)
    thread.start()
    try:
        assert provider.entered.wait(5)
        second_prepared = service.prepare("original", "BG01", MODEL)
        second_confirmation = service.confirm(second_prepared)
        with pytest.raises(ConflictError):
            service.generate(second_prepared, second_confirmation)
        assert len(provider.calls) == 1
    finally:
        provider.release.set()
        thread.join(5)
    assert thread.is_alive() is False
    assert errors == []
    assert len(outcomes) == 1
    assert outcomes[0].attempt_number == 1
    assert len(provider.calls) == 1
    assert len(service.attempts.list("original", "BG01")) == 1


def test_different_asset_calls_are_serialized(store, provider):
    provider.delay = 0.08
    service = GenerationService(store, provider)
    first_prepared = service.prepare("original", "BG01", MODEL)
    second_prepared = service.prepare("original", "BG02", MODEL)
    first_confirmation = service.confirm(first_prepared)
    second_confirmation = service.confirm(second_prepared)
    records: list[AttemptRecord] = []
    errors: list[BaseException] = []

    def run(prepared, confirmation):
        try:
            records.append(service.generate(prepared, confirmation))
        except BaseException as exc:  # pragma: no cover - assertion path
            errors.append(exc)

    first = threading.Thread(target=run, args=(first_prepared, first_confirmation))
    second = threading.Thread(target=run, args=(second_prepared, second_confirmation))
    first.start()
    second.start()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert errors == []
    assert provider.max_active == 1
    assert len(provider.calls) == 2
    assert sorted(record.asset_id for record in records) == ["BG01", "BG02"]
    assert service.attempts.list("original", "BG01")[0].attempt_number == 1
    assert service.attempts.list("original", "BG02")[0].attempt_number == 1


# ---- immutable attempt layout and metadata -------------------------------


def test_attempt_directory_layout_and_multi_image_order(service, provider, prepared, store):
    provider.result_factory = lambda request: valid_result(
        images=(
            ProviderImage(PNG_A, "image/png"),
            ProviderImage(JPEG_C, "image/jpeg"),
            ProviderImage(WEBP_D, "image/webp"),
        ),
        elapsed_s=2.25,
    )
    record = service.generate(prepared, service.confirm(prepared))
    assert record.attempt_number == 1
    assert record.attempt_dir_name == "001"
    assert record.primary_image_index == 0
    assert record.primary_image == record.images[0]
    assert record.primary_image.filename == "01.png"
    assert [image.filename for image in record.images] == ["01.png", "02.jpg", "03.webp"]
    assert [image.media_type for image in record.images] == [
        "image/png",
        "image/jpeg",
        "image/webp",
    ]
    assert [image.sha256 for image in record.images] == [
        hashlib.sha256(PNG_A).hexdigest(),
        hashlib.sha256(JPEG_C).hexdigest(),
        hashlib.sha256(WEBP_D).hexdigest(),
    ]
    assert [(image.width, image.height) for image in record.images] == [
        (32, 20),
        (40, 30),
        (16, 16),
    ]
    assert record.images[0].width == 32 and record.images[0].height == 20
    attempt_dir = store.paths.attempt_dir("original", "BG01", 1)
    assert sorted(entry.name for entry in attempt_dir.iterdir()) == [
        "01.png",
        "02.jpg",
        "03.webp",
        "attempt.json",
        "prompt.txt",
    ]
    assert (attempt_dir / "01.png").read_bytes() == PNG_A
    assert (attempt_dir / "02.jpg").read_bytes() == JPEG_C
    assert (attempt_dir / "03.webp").read_bytes() == WEBP_D
    raw = json.loads((attempt_dir / "attempt.json").read_text(encoding="utf-8"))
    assert [image["filename"] for image in raw["images"]] == [
        "01.png",
        "02.jpg",
        "03.webp",
    ]
    assert raw["completion_marker"] == "attempt-complete-v1"
    assert raw["attempt_number"] == 1
    assert raw["set_id"] == "original"
    assert raw["asset_id"] == "BG01"
    assert raw["provider"] == "openrouter"
    assert raw["model"] == MODEL.id
    assert raw["elapsed_s"] == 2.25
    request = provider.calls[0]
    assert isinstance(request, ProviderRequest)
    assert request.model == MODEL.id
    assert request.prompt == prepared.prompt
    assert request.n == 1
    # Event history records the completed, validated attempt directory.
    events = store.event_log.read()
    assert len(events) == 1
    assert events[0].type == "attempt.recorded"
    assert events[0].payload["attempt_dir"] == "sets/original/attempts/BG01/001"
    assert events[0].payload["attempt_number"] == 1


def test_exact_prompt_and_specification_snapshot(service, provider, store):
    odd_prompt = "Line one\n\n  line two with unicode — ✓\n\n"
    WorkingRepository(store).save_prompt_override("original", "BG01", odd_prompt)
    prepared = service.prepare("original", "BG01", MODEL)
    assert prepared.prompt == odd_prompt
    assert prepared.prompt_sha256 == hashlib.sha256(odd_prompt.encode("utf-8")).hexdigest()
    record = service.generate(prepared, service.confirm(prepared))
    attempt_dir = store.paths.attempt_dir("original", "BG01", 1)
    assert (attempt_dir / "prompt.txt").read_text(encoding="utf-8") == odd_prompt
    assert (attempt_dir / "prompt.txt").read_bytes() == odd_prompt.encode("utf-8")
    assert record.prompt_path == "prompt.txt"
    assert record.prompt_sha256 == hashlib.sha256(odd_prompt.encode("utf-8")).hexdigest()
    assert record.inventory_sha256 == store.inventory_hash()
    specification = record.specification
    assert specification["inventory_sha256"] == store.inventory_hash()
    assert specification["asset"]["id"] == "BG01"
    assert specification["output"]["size"] == "1024x1024"
    assert specification["output"]["aspect"] == "1:1"
    assert specification["output"]["alpha"] == "opaque"
    assert specification["output"]["format"] == "png"
    assert specification["output"]["destination"] == "assets/BG01.png"
    assert specification["request"]["model"] == MODEL.id
    assert specification["request"]["prompt"] == odd_prompt
    assert specification["request"]["prompt_sha256"] == record.prompt_sha256
    assert specification["request"]["n"] == 1
    assert specification["request"]["image_config"]["output_format"] == "png"
    assert specification["request"]["image_config"]["background"] == "opaque"
    assert specification["request"]["image_config"]["aspect_ratio"] == "1:1"
    raw = json.loads((attempt_dir / "attempt.json").read_text(encoding="utf-8"))
    assert raw["prompt"]["path"] == "prompt.txt"
    assert raw["prompt"]["marker"] is None
    assert raw["prompt"]["sha256"] == record.prompt_sha256
    assert raw["specification"]["request"]["prompt"] == odd_prompt
    assert raw["specification"]["inventory_sha256"] == store.inventory_hash()
    assert raw["inventory_sha256"] == store.inventory_hash()
    assert len(store.event_log.read()) == 1

    # A later attempt gets its own immutable directory and prompt snapshot.
    second_prompt = "A later working prompt."
    WorkingRepository(store).save_prompt_override("original", "BG01", second_prompt)
    second_prepared = service.prepare("original", "BG01", MODEL)
    second_record = service.generate(second_prepared, service.confirm(second_prepared))
    assert second_record.attempt_number == 2
    assert (attempt_dir / "prompt.txt").read_text(encoding="utf-8") == odd_prompt
    second_dir = store.paths.attempt_dir("original", "BG01", 2)
    assert (second_dir / "prompt.txt").read_text(encoding="utf-8") == second_prompt
    records = service.attempts.list("original", "BG01")
    assert [item.attempt_number for item in records] == [1, 2]
    assert records[0].prompt_sha256 == record.prompt_sha256


def test_imported_old_attempt_prompt_unavailable_marker(store):
    recorder = AttemptRecorder(store)
    handle = recorder.begin("original", "BG01", prompt=None)
    record = recorder.complete(
        handle,
        provider="openrouter",
        model=MODEL.id,
        elapsed_s=0.25,
        cost_usd=None,
        images=(ProviderImage(PNG_A, "image/png"),),
        specification={"legacy": True},
        prompt_unavailable_marker=PROMPT_NOT_RECORDED,
    )
    assert record.prompt_path is None
    assert record.prompt_sha256 is None
    assert record.prompt_unavailable_marker == PROMPT_NOT_RECORDED
    assert record.prompt_available is False
    attempt_dir = store.paths.attempt_dir("original", "BG01", 1)
    assert not (attempt_dir / "prompt.txt").exists()
    raw = json.loads((attempt_dir / "attempt.json").read_text(encoding="utf-8"))
    assert raw["prompt"]["path"] is None
    assert raw["prompt"]["sha256"] is None
    assert raw["prompt"]["marker"] == "prompt not recorded"
    assert recorder.list("original", "BG01") == (record,)
    assert recover_incomplete_attempts(store.root).quarantined == ()


def test_unknown_cost_is_distinct_from_zero(store):
    provider = RecordingProvider(
        result_factory=lambda request: valid_result(cost_usd=None, elapsed_s=0.1)
    )
    service = GenerationService(store, provider)
    prepared = service.prepare("original", "BG01", MODEL)
    unknown_record = service.generate(prepared, service.confirm(prepared))
    assert unknown_record.cost_usd is None
    assert unknown_record.cost_status == "unknown"
    unknown_raw = json.loads(
        (store.paths.attempt_dir("original", "BG01", 1) / "attempt.json").read_text(
            encoding="utf-8"
        )
    )
    assert unknown_raw["cost_usd"] is None
    assert unknown_raw["cost_status"] == "unknown"

    provider.result_factory = lambda request: valid_result(
        cost_usd=Decimal("0"), elapsed_s=0.1
    )
    second_prepared = service.prepare("original", "BG01", MODEL)
    zero_record = service.generate(second_prepared, service.confirm(second_prepared))
    assert zero_record.cost_usd == Decimal("0")
    assert zero_record.cost_status == "known"
    assert zero_record.cost_usd != unknown_record.cost_usd
    zero_raw = json.loads(
        (store.paths.attempt_dir("original", "BG01", 2) / "attempt.json").read_text(
            encoding="utf-8"
        )
    )
    assert zero_raw["cost_usd"] == "0"
    assert zero_raw["cost_status"] == "known"


def test_attempt_numbers_are_monotonic_after_gaps(service, provider, prepared, store):
    first = service.generate(prepared, service.confirm(prepared))
    assert first.attempt_number == 1
    source = store.paths.attempt_dir("original", "BG01", 1)
    gap = store.paths.attempt_dir("original", "BG01", 3)
    shutil.copytree(source, gap)
    payload = json.loads((gap / "attempt.json").read_text(encoding="utf-8"))
    payload["attempt_number"] = 3
    (gap / "attempt.json").write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    second = service.generate(prepared, service.confirm(prepared))
    assert second.attempt_number == 4
    assert [item.attempt_number for item in service.attempts.list("original", "BG01")] == [
        1,
        3,
        4,
    ]
    assert store.paths.attempt_dir("original", "BG01", 2).exists() is False


def test_disk_full_completion_failure_leaves_no_completed_attempt(
    service, provider, prepared, store, monkeypatch
):
    import assetgen.generation.service as service_module

    original_write = service_module.atomic.atomic_write_text
    events_before = store.paths.events.read_bytes()

    def failing_write(path, text):
        if Path(path).name == "attempt.json":
            raise IntegrityError("No space left on device")
        return original_write(path, text)

    monkeypatch.setattr(service_module.atomic, "atomic_write_text", failing_write)
    with pytest.raises(IntegrityError):
        service.generate(prepared, service.confirm(prepared))
    assert service.attempts.list("original", "BG01") == ()
    assert not store.paths.attempt_dir("original", "BG01", 1).exists()
    assert store.paths.events.read_bytes() == events_before
    assert len(recover_incomplete_attempts(store.root).quarantined) == 1


def test_finalize_rename_failure_leaves_no_completed_attempt(
    service, provider, prepared, store, monkeypatch
):
    import assetgen.generation.service as service_module

    real_replace = os.replace

    def failing_rename(source, destination):
        if (
            Path(source).name.startswith(".incomplete-")
            and Path(destination).parent
            == store.paths.asset_attempts_dir("original", "BG01")
        ):
            raise OSError(28, "No space left on device")
        return real_replace(source, destination)

    monkeypatch.setattr(service_module.os, "replace", failing_rename)
    with pytest.raises(IntegrityError):
        service.generate(prepared, service.confirm(prepared))
    assert service.attempts.list("original", "BG01") == ()
    assert not store.paths.attempt_dir("original", "BG01", 1).exists()
    assert len(recover_incomplete_attempts(store.root).quarantined) == 1


class MutableClock:
    def __init__(self, value: datetime):
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def test_clock_regression_does_not_reuse_attempt_ids(store, provider):
    late = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    early = late - timedelta(hours=6)
    clock = MutableClock(late)
    service = GenerationService(store, provider, clock=clock)
    prepared = service.prepare("original", "BG01", MODEL)
    first = service.generate(prepared, service.confirm(prepared))
    first_dir = store.paths.attempt_dir("original", "BG01", 1)
    snapshot = {
        path.name: path.read_bytes()
        for path in sorted(first_dir.iterdir())
        if path.is_file()
    }
    clock.value = early
    second_prepared = service.prepare("original", "BG01", MODEL)
    second = service.generate(second_prepared, service.confirm(second_prepared))
    assert first.attempt_number == 1
    assert second.attempt_number == 2
    assert first.started_at == "2026-12-16T12:00:00.000000Z"
    assert second.started_at == "2026-12-16T06:00:00.000000Z"
    assert second.started_at < first.started_at
    assert {
        path.name: path.read_bytes()
        for path in sorted(first_dir.iterdir())
        if path.is_file()
    } == snapshot
    records = service.attempts.list("original", "BG01")
    assert [item.attempt_number for item in records] == [1, 2]
    assert records[0].started_at == first.started_at


def test_prepare_requires_explicit_model_and_writable_project(store, provider):
    service = GenerationService(store, provider)
    with pytest.raises(Exception):
        service.prepare("original", "BG01", "")
    readonly = ProjectStore.open(store.root, writable=False)
    try:
        read_only_service = GenerationService(readonly, provider)
        with pytest.raises(ConflictError):
            read_only_service.prepare("original", "BG01", MODEL)
    finally:
        readonly.close()
