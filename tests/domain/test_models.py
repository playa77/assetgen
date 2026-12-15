import dataclasses
from pathlib import PurePosixPath

import pytest

import assetgen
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
    parse_aspect,
    parse_size,
    validate_asset_id,
    validate_destination,
)


def make_output(**overrides):
    values = {
        "size": (1200, 1600),
        "aspect": (3, 4),
        "alpha": Alpha.TRANSPARENT,
        "format": ImageFormat.PNG,
        "destination": PurePosixPath("game/images/CH-NI-neutral.png"),
    }
    values.update(overrides)
    return OutputSpec(**values)


def make_asset(**overrides):
    values = {
        "id": "CH-NI-neutral",
        "title": "Nika Voss — neutral sprite",
        "kind": "sprite",
        "order": 20,
        "generate": True,
        "output": make_output(),
        "prompt": "Create Nika Voss's neutral character sprite…",
    }
    values.update(overrides)
    return AssetDefinition(**values)


def test_package_version_is_exposed():
    assert isinstance(assetgen.__version__, str)
    assert assetgen.__version__


def test_asset_id_and_paths_are_strict():
    assert validate_asset_id("CH-NI-neutral") == "CH-NI-neutral"
    assert str(validate_destination("game/images/CH-NI.png")) == "game/images/CH-NI.png"
    for value in ("", "../x", "/absolute.png", "a//b.png", "a/./b.png", "a/../b.png"):
        with pytest.raises(ValidationFailed):
            validate_destination(value)


@pytest.mark.parametrize(
    "value",
    [
        "A",
        "0",
        "CH-NI-neutral",
        "a.b_c-D9",
        "Z9",
        "REF-PC",
        "x",
    ],
)
def test_asset_id_accepts_spec_syntax(value):
    assert validate_asset_id(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        " leading",
        "trailing ",
        "A B",
        ".leading-dot",
        "-leading-dash",
        "_leading-underscore",
        "A/B",
        "A:B",
        "A@B",
        "A\n",
        "é",
        "资产",
        "A\tB",
    ],
)
def test_asset_id_rejects_invalid_syntax(value):
    with pytest.raises(ValidationFailed):
        validate_asset_id(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "../x",
        "/absolute.png",
        "a//b.png",
        "a/./b.png",
        "a/../b.png",
        "a/b/",
        ".",
        "..",
        "game//",
        "C:/drive.png",
        "C:relative.png",
        "a\\b.png",
        "//server/share.png",
        "game/images/\x00bad.png",
        "game/images/bad\nname.png",
    ],
)
def test_destination_rejects_unsafe_paths(value):
    with pytest.raises(ValidationFailed):
        validate_destination(value)


def test_destination_preserves_exact_relative_path():
    value = "game/images/CH-NI-neutral.png"
    destination = validate_destination(value)
    assert destination == PurePosixPath(value)
    assert str(destination) == value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1x1", (1, 1)),
        ("1200x1600", (1200, 1600)),
        ("3840x2160", (3840, 2160)),
    ],
)
def test_parse_size_accepts_positive_dimensions(value, expected):
    assert parse_size(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0x10",
        "10x0",
        "0x0",
        "-1x10",
        "10x-1",
        "+1x10",
        "10 x 10",
        " 10x10",
        "10x10 ",
        "10X10",
        "10x",
        "x10",
        "10x10x10",
        "10.5x10",
        "tenx10",
    ],
)
def test_parse_size_rejects_invalid_values(value):
    with pytest.raises(ValidationFailed):
        parse_size(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1:1", (1, 1)),
        ("16:9", (16, 9)),
        ("24:5", (24, 5)),
        ("3:4", (3, 4)),
        ("1200:1600", (1200, 1600)),
    ],
)
def test_parse_aspect_accepts_positive_ratios(value, expected):
    assert parse_aspect(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0:1",
        "1:0",
        "0:0",
        "-1:2",
        "1:-2",
        "+1:2",
        "16/9",
        "16 : 9",
        " 16:9",
        "16:9 ",
        "16:9:4",
        "16:",
        ":9",
        "a:b",
        "16.0:9",
    ],
)
def test_parse_aspect_rejects_invalid_values(value):
    with pytest.raises(ValidationFailed):
        parse_aspect(value)


def test_parse_size_and_aspect_reject_oversized_integers():
    oversized = "9" * 5000
    with pytest.raises(ValidationFailed):
        parse_size(f"{oversized}x1")
    with pytest.raises(ValidationFailed):
        parse_aspect(f"{oversized}:1")


def test_aspect_must_agree_exactly_with_size():
    assert make_output(size=(1920, 1080), aspect=(16, 9)).size == (1920, 1080)
    assert make_output(size=(1200, 250), aspect=(24, 5)).size == (1200, 250)
    with pytest.raises(ValidationFailed):
        make_output(size=(1920, 1081), aspect=(16, 9))
    with pytest.raises(ValidationFailed):
        make_output(size=(1200, 1600), aspect=(4, 5))
    with pytest.raises(ValidationFailed):
        make_output(size=(1600, 1200), aspect=(3, 4))


def test_output_spec_rejects_nonpositive_dimensions():
    with pytest.raises(ValidationFailed):
        make_output(size=(0, 1600))
    with pytest.raises(ValidationFailed):
        make_output(size=(1200, -1))
    with pytest.raises(ValidationFailed):
        make_output(source_size=(0, 1600))
    with pytest.raises(ValidationFailed):
        make_output(aspect=(0, 1))


def test_output_spec_suffix_must_agree_with_format():
    webp = make_output(
        format=ImageFormat.WEBP,
        destination=PurePosixPath("game/images/CH-NI-neutral.webp"),
    )
    assert webp.format is ImageFormat.WEBP
    with pytest.raises(ValidationFailed):
        make_output(destination=PurePosixPath("game/images/CH-NI-neutral.webp"))
    with pytest.raises(ValidationFailed):
        make_output(
            format=ImageFormat.WEBP,
            destination=PurePosixPath("game/images/CH-NI-neutral.png"),
        )
    with pytest.raises(ValidationFailed):
        make_output(destination=PurePosixPath("game/images/CH-NI-neutral.PNG"))


def test_output_spec_preserves_preferred_source_size():
    output = make_output(source_size=(2048, 2048), alpha=Alpha.OPAQUE)
    assert output.size == (1200, 1600)
    assert output.source_size == (2048, 2048)
    assert output.alpha is Alpha.OPAQUE
    assert make_output().source_size is None


def test_all_alpha_values_are_supported():
    assert Alpha.OPAQUE.value == "opaque"
    assert Alpha.TRANSPARENT.value == "transparent"
    assert Alpha.EITHER.value == "either"
    assert {alpha.value for alpha in Alpha} == {"opaque", "transparent", "either"}
    for alpha in Alpha:
        assert make_output(alpha=alpha).alpha is alpha


def test_image_format_values():
    assert ImageFormat.PNG.value == "png"
    assert ImageFormat.WEBP.value == "webp"
    assert {fmt.value for fmt in ImageFormat} == {"png", "webp"}


def test_extension_fields_are_preserved_and_read_only():
    asset = make_asset(extensions={"X-owner": "art", "X-note": "keep me"})
    assert dict(asset.extensions) == {"X-owner": "art", "X-note": "keep me"}
    assert list(asset.extensions.items()) == [
        ("X-owner", "art"),
        ("X-note", "keep me"),
    ]
    with pytest.raises(TypeError):
        asset.extensions["X-new"] = "no"
    assert dict(asset.extensions) == {"X-owner": "art", "X-note": "keep me"}
    with pytest.raises(ValidationFailed):
        make_asset(extensions={"owner": "art"})
    with pytest.raises(ValidationFailed):
        make_asset(extensions={"X-note": "line one\nline two"})


def test_asset_definition_holds_spec_fields():
    asset = make_asset(
        references=["REF-NI"],
        groups=["character/nika"],
        mood="Grounded and restrained.",
        acceptance="The figure meets the project requirements.",
    )
    assert asset.id == "CH-NI-neutral"
    assert asset.title == "Nika Voss — neutral sprite"
    assert asset.kind == "sprite"
    assert asset.order == 20
    assert asset.generate is True
    assert asset.output == make_output()
    assert asset.prompt == "Create Nika Voss's neutral character sprite…"
    assert asset.references == ("REF-NI",)
    assert asset.groups == ("character/nika",)
    assert asset.mood == "Grounded and restrained."
    assert asset.acceptance == "The figure meets the project requirements."
    assert asset.extensions == {}


def test_asset_definition_rejects_invalid_id_and_nonpositive_order():
    with pytest.raises(ValidationFailed):
        make_asset(id="../bad")
    with pytest.raises(ValidationFailed):
        make_asset(order=0)
    with pytest.raises(ValidationFailed):
        make_asset(order=-3)
    with pytest.raises(ValidationFailed):
        make_asset(order=True)


def test_group_definition_holds_spec_fields():
    group = GroupDefinition(
        id="character/nika",
        display_name="Nika",
        aliases=["Nika Voss", "NIKA"],
        description="Protagonist character assets.",
    )
    assert group.id == "character/nika"
    assert group.display_name == "Nika"
    assert group.aliases == ("Nika Voss", "NIKA")
    assert group.description == "Protagonist character assets."
    default_group = GroupDefinition(id="character/nika", display_name="Nika")
    assert default_group.aliases == ()
    assert default_group.description == ""
    with pytest.raises(ValidationFailed):
        GroupDefinition(id="", display_name="Nika")
    with pytest.raises(ValidationFailed):
        GroupDefinition(id="character/nika", display_name="")


def test_diagnostic_holds_location_and_is_immutable():
    diagnostic = Diagnostic(
        code="invalid_size",
        message="Size must be positive.",
        line=12,
        asset_id="CH-NI-neutral",
        field="Size",
    )
    assert diagnostic.code == "invalid_size"
    assert diagnostic.message == "Size must be positive."
    assert diagnostic.line == 12
    assert diagnostic.asset_id == "CH-NI-neutral"
    assert diagnostic.field == "Size"
    optional = Diagnostic(code="cycle", message="Dependency cycle.")
    assert optional.line is None
    assert optional.asset_id is None
    assert optional.field is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        diagnostic.line = 13


def test_dataclasses_are_immutable():
    output = make_output()
    asset = make_asset()
    group = GroupDefinition(id="character/nika", display_name="Nika")
    cases = [
        (asset, "id", "OTHER"),
        (asset, "prompt", "changed"),
        (output, "size", (10, 10)),
        (group, "display_name", "Changed"),
    ]
    for instance, field_name, replacement in cases:
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(instance, field_name, replacement)


@pytest.mark.parametrize(
    "error_type",
    [
        ValidationFailed,
        ConflictError,
        IntegrityError,
        CapabilityError,
        ApprovalError,
        SyncConflict,
    ],
)
def test_domain_errors_derive_from_assetgen_error(error_type):
    assert issubclass(error_type, AssetGenError)
    assert issubclass(error_type, Exception)
    error = error_type("operation failed")
    assert str(error) == "operation failed"


def test_sync_conflict_is_distinct_from_general_conflict():
    assert SyncConflict is not ConflictError
    assert not issubclass(SyncConflict, ConflictError)
    assert not issubclass(ConflictError, SyncConflict)
