"""Exit Wound sprite staging formulas and approval validator tests."""

from __future__ import annotations

import hashlib
import sys
from io import BytesIO
from pathlib import Path, PurePosixPath

import pytest
from PIL import Image

from assetgen.approval import ApprovalService
from assetgen.domain.errors import ApprovalError, ValidationFailed
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from assetgen.export import ApprovalValidator, ValidationFinding
from assetgen.generation import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.importers import ExitWoundImporter
from assetgen.importers.exitwound.rules import ExitWoundRules
from assetgen.integrations.exitwound import (
    ExitWoundSpriteValidator,
    sprite_crown_y,
    sprite_reaches_floor,
    sprite_zoom,
)
from assetgen.project.store import ProjectStore

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "exitwound"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))

from synthetic_current import build_current_checkout  # noqa: E402


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def encode(image: Image.Image, fmt: str = "PNG", **options) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format=fmt, **options)
    return buffer.getvalue()


def figure_png(
    *,
    size: tuple[int, int] = (20, 280),
    rows: tuple[int, int] = (20, 220),
    mode: str = "RGBA",
    color: tuple[int, ...] = (120, 90, 70, 255),
) -> bytes:
    image = Image.new(mode, size, (0, 0, 0, 0) if mode == "RGBA" else color[:3])
    if mode == "RGBA":
        for row in range(rows[0], rows[1] + 1):
            image.putpixel((5, row), color)
    return encode(image)


def rules_fixture() -> ExitWoundRules:
    return ExitWoundRules.capture(FIXTURES / "rules_checkout")


def portable_rules() -> dict:
    rules = rules_fixture()
    return {
        "stage_height": rules.stage_height,
        "stage_px_per_cm": rules.stage_px_per_cm,
        "stage_cut_cm": rules.stage_cut_cm,
        "heads_per_height": rules.heads_per_height,
        "sprite_head_fraction": rules.sprite_head_fraction,
        "character_heights_cm": dict(rules.character_heights_cm),
        "source_sha256": rules.source_sha256,
    }


def sprite_asset(
    asset_id: str,
    *,
    kind: str = "sprite",
    size: tuple[int, int] = (20, 280),
    aspect: tuple[int, int] = (1, 14),
) -> AssetDefinition:
    return AssetDefinition(
        id=asset_id,
        title="Sprite fixture",
        kind=kind,
        order=10,
        generate=True,
        output=OutputSpec(
            size=size,
            aspect=aspect,
            alpha=Alpha.TRANSPARENT,
            format=ImageFormat.PNG,
            destination=PurePosixPath(f"game/images/characters/{asset_id}.png"),
        ),
        prompt="sprite prompt",
    )


def record_attempt(
    store: ProjectStore,
    set_id: str,
    asset_id: str,
    image_bytes: bytes,
    *,
    number: int,
) -> None:
    inventory = store.inventory_hash()
    recorder = AttemptRecorder(store)
    handle = recorder.begin(
        set_id,
        asset_id,
        prompt=f"attempt {number}",
        attempt_number=number,
    )
    recorder.complete(
        handle,
        provider="openrouter",
        model="test/model",
        elapsed_s=1.0,
        cost_usd=None,
        images=(ProviderImage(image_bytes, "image/png"),),
        specification={
            "asset": {"id": asset_id},
            "inventory_sha256": inventory,
        },
        inventory_sha256=inventory,
    )


@pytest.fixture
def imported_store(tmp_path):
    source = tmp_path / "source"
    info = build_current_checkout(source)
    destination = tmp_path / "Imported.assetgen"
    importer = ExitWoundImporter()
    plan = importer.plan(source, info["document_path"], destination)
    importer.execute(plan, plan.plan_hash)
    store = ProjectStore.open(destination, writable=True)
    try:
        yield store, source, info
    finally:
        store.close()


def test_sprite_formulas_match_approved_staging_values_exactly():
    rules = rules_fixture()
    assert (rules.stage_height, rules.stage_px_per_cm) == (1080, 9.85)
    assert (rules.stage_cut_cm, rules.heads_per_height) == (94.0, 7.5)
    assert rules.sprite_head_fraction == 0.23

    crown = sprite_crown_y(rules, "CH-RH")
    assert crown == 1080 - (161 - 94.0) * 9.85
    assert crown == pytest.approx(420.05)
    zoom = sprite_zoom(rules, "CH-RH", 280)
    assert zoom == (9.85 * 161 / 7.5) / (0.23 * 280)

    # CH-RH is 161 cm and rows 20..220 of a 280-row canvas stage to exactly
    # y=1080.0: equality reaches the floor and one row shorter floats.
    bottom = crown + (220 + 1 - 20) * zoom
    assert bottom == 1080.0
    assert sprite_reaches_floor(rules, "CH-RH", 280, 20, 220) is True
    assert sprite_reaches_floor(rules, "CH-RH", 280, 20, 219) is False


def test_sprite_formulas_reject_unknown_character_or_invalid_dimensions():
    rules = rules_fixture()
    with pytest.raises(ValidationFailed):
        sprite_crown_y(rules, "CH-ZZ")
    with pytest.raises(ValidationFailed):
        sprite_zoom(rules, "CH-RH", 0)


def test_validator_is_protocol_compatible_and_passes_edge_figure(tmp_path):
    rules = rules_fixture()
    master = tmp_path / "passing.png"
    master.write_bytes(figure_png(rows=(20, 220)))
    validator = ExitWoundSpriteValidator(rules)
    assert isinstance(validator, ApprovalValidator)

    findings = tuple(validator.validate(master, sprite_asset("CH-RH-neutral")))
    assert findings == ()


def test_validator_blocks_floating_figure_as_unacknowledgeable_error(tmp_path):
    rules = rules_fixture()
    master = tmp_path / "floating.png"
    master.write_bytes(figure_png(rows=(20, 220)))
    validator = ExitWoundSpriteValidator(rules)

    findings = tuple(validator.validate(master, sprite_asset("CH-NI-neutral")))

    assert len(findings) == 1
    finding = findings[0]
    assert isinstance(finding, ValidationFinding)
    assert finding.code == "sprite_floats"
    assert finding.severity == "error"
    assert finding.is_blocking is True
    assert "1080" in finding.message
    assert "CH-NI" in finding.message


def test_validator_reports_missing_data_and_bad_images_as_blocking_findings(tmp_path):
    rules = rules_fixture()
    good = tmp_path / "good.png"
    good.write_bytes(figure_png())
    asset = sprite_asset("CH-NI-neutral")

    missing_rules = tuple(ExitWoundSpriteValidator(None).validate(good, asset))
    assert missing_rules and all(f.is_blocking for f in missing_rules)
    assert any(f.code == "sprite_rules_missing" for f in missing_rules)

    no_heights = portable_rules()
    del no_heights["character_heights_cm"]
    missing_register = tuple(
        ExitWoundSpriteValidator(no_heights).validate(good, asset)
    )
    assert missing_register and all(f.is_blocking for f in missing_register)
    assert any(f.code == "sprite_register_missing" for f in missing_register)

    empty_register = tuple(
        ExitWoundSpriteValidator(rules, register={}).validate(good, asset)
    )
    assert empty_register and all(f.is_blocking for f in empty_register)
    assert any(f.code == "sprite_register_missing" for f in empty_register)

    missing_character = tuple(
        ExitWoundSpriteValidator(rules).validate(
            good, sprite_asset("CH-ZZ-neutral")
        )
    )
    assert missing_character and all(f.is_blocking for f in missing_character)
    assert any(f.code == "sprite_character_missing" for f in missing_character)

    transparent_missing = tmp_path / "empty-alpha.png"
    transparent_missing.write_bytes(figure_png(rows=(5, 4)))
    missing_figure = tuple(
        ExitWoundSpriteValidator(rules).validate(
            transparent_missing, asset
        )
    )
    assert missing_figure and all(f.is_blocking for f in missing_figure)
    assert any(f.code == "sprite_figure_missing" for f in missing_figure)

    opaque = tmp_path / "opaque.png"
    opaque.write_bytes(figure_png(mode="RGB"))
    opaque_figure = tuple(
        ExitWoundSpriteValidator(rules).validate(opaque, asset)
    )
    assert opaque_figure and all(f.is_blocking for f in opaque_figure)
    assert any(f.code == "sprite_figure_missing" for f in opaque_figure)

    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"not an image")
    bad_image = tuple(
        ExitWoundSpriteValidator(rules).validate(corrupt, asset)
    )
    assert bad_image and all(f.is_blocking for f in bad_image)
    assert any(f.code == "sprite_image_invalid" for f in bad_image)


def test_validator_accepts_portable_integration_rules_and_ignores_non_sprites(
    tmp_path,
):
    portable = portable_rules()
    validator = ExitWoundSpriteValidator(portable)
    master = tmp_path / "good.png"
    master.write_bytes(figure_png())
    assert tuple(validator.validate(master, sprite_asset("CH-RH-neutral"))) == ()

    background = sprite_asset("BG01", kind="background", size=(16, 9), aspect=(16, 9))
    assert tuple(validator.validate(tmp_path / "missing.png", background)) == ()


def test_validator_blocks_floating_approval_without_changing_previous(imported_store):
    store, _source, _info = imported_store
    integration_path = store.paths.integration_file("main")
    integration = __import__("json").loads(integration_path.read_text(encoding="utf-8"))
    validator = ExitWoundSpriteValidator(integration["rules"])

    before = ApprovalService(store).current_approval("main", "CH-NI-neutral")
    assert before is not None
    export_path = store.root / before.export_path
    export_bytes = export_path.read_bytes()

    record_attempt(
        store,
        "main",
        "CH-NI-neutral",
        figure_png(rows=(20, 220)),
        number=2,
    )
    events_before = store.events.read()
    state_before = store.paths.state_file("main").read_bytes()
    service = ApprovalService(store, validators={"exit_wound_sprite": validator})
    with pytest.raises(ApprovalError) as excinfo:
        service.approve("main", "CH-NI-neutral", 2, actor="operator")

    assert "sprite_floats" in str(excinfo.value)
    assert ApprovalService(store).current_approval("main", "CH-NI-neutral") == before
    assert export_path.read_bytes() == export_bytes
    assert store.events.read() == events_before
    assert store.paths.state_file("main").read_bytes() == state_before
    assert sorted(
        path.name for path in store.paths.exports_dir("main").iterdir()
    ) == ["BG01.webp", "CH-NI-neutral.png", "REF-NI.png", "REF-PC.png"]
