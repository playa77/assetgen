"""Capability matrix, resolution policy, and provider contract tests."""

from __future__ import annotations

import base64
import hashlib
from decimal import Decimal

import pytest

from assetgen.domain.errors import CapabilityError, ValidationFailed
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from assetgen.generation import (
    ImageProvider,
    ModelCapabilities,
    ModelCatalog,
    ModelInfo,
    PreparedPayload,
    PreflightService,
    ProviderImage,
    ProviderRequest,
    ProviderResult,
    ReferenceImage,
    ReferenceResolution,
)

BASE_CAPABILITIES = {
    "output_format": {"values": ["png", "jpeg"]},
    "background": {"values": ["auto", "transparent", "opaque"]},
    "aspect_ratio": {"values": ["1:1", "3:4", "16:9", "auto"]},
    "resolution": {"values": ["1K", "1.5K", "2K", "4K"]},
    "input_references": {"max": 10},
}


def model_capabilities(*, remove=(), overrides=None):
    data = {
        key: value
        for key, value in BASE_CAPABILITIES.items()
        if key not in remove
    }
    if overrides:
        data.update(overrides)
    return ModelCapabilities.from_supported_parameters(data)


def make_model(capabilities=None, *, model_id="test/model", name="Test Model"):
    if capabilities is None:
        capabilities = model_capabilities()
    return ModelInfo(id=model_id, name=name, capabilities=capabilities)


def make_asset(
    asset_id="ASSET-1",
    *,
    size=(1024, 1024),
    aspect=(1, 1),
    alpha=Alpha.OPAQUE,
    source_size=None,
    fmt=ImageFormat.PNG,
    references=(),
):
    return AssetDefinition(
        id=asset_id,
        title="Test asset",
        kind="sprite",
        order=1,
        generate=True,
        output=OutputSpec(
            size=size,
            aspect=aspect,
            alpha=alpha,
            format=fmt,
            destination=f"assets/{asset_id}.{fmt.value}",
            source_size=source_size,
        ),
        prompt="Inventory prompt",
        references=references,
    )


def reference_image(index=1, data=None):
    if data is None:
        data = b"\x89PNG\r\n\x1a\n" + bytes([index % 256]) * 8
    asset_id = f"REF-{index:02d}"
    return ReferenceImage(
        asset_id=asset_id,
        media_type="image/png",
        data_url="data:image/png;base64," + base64.b64encode(data).decode("ascii"),
        sha256=hashlib.sha256(data).hexdigest(),
        export_path=f"sets/original/exports/{asset_id}.png",
        suffix_media_type="image/png",
    )


MATRIX_CASES = [
    pytest.param(
        make_model(model_capabilities(overrides={"output_format": {"values": ["jpeg"]}})),
        {},
        (),
        "output_format_png_unsupported",
        None,
        {"output_format"},
        {},
        id="output_format_png_unsupported",
    ),
    pytest.param(
        make_model(model_capabilities(overrides={"background": {"values": ["opaque"]}})),
        {"alpha": Alpha.TRANSPARENT},
        (),
        "background_unavailable",
        None,
        {"background"},
        {},
        id="background_unavailable",
    ),
    pytest.param(
        make_model(model_capabilities(overrides={"aspect_ratio": {"values": ["1:1", "auto"]}})),
        {"aspect": (3, 4), "size": (1200, 1600)},
        (),
        None,
        "aspect_ratio_auto_substitution",
        set(),
        {"aspect_ratio": "auto"},
        id="aspect_ratio_absent_auto_available",
    ),
    pytest.param(
        make_model(model_capabilities(overrides={"aspect_ratio": {"values": ["1:1"]}})),
        {"aspect": (3, 4), "size": (1200, 1600)},
        (),
        "aspect_ratio_unavailable",
        None,
        {"aspect_ratio"},
        {},
        id="aspect_ratio_absent_auto_unavailable",
    ),
    pytest.param(
        make_model(model_capabilities(remove=("aspect_ratio",))),
        {"aspect": (3, 4), "size": (1200, 1600)},
        (),
        None,
        "aspect_ratio_omitted",
        {"aspect_ratio"},
        {},
        id="aspect_ratio_not_advertised",
    ),
    pytest.param(
        make_model(model_capabilities(remove=("background",))),
        {"alpha": Alpha.TRANSPARENT},
        (),
        None,
        "missing_transparency_control",
        {"background"},
        {},
        id="background_not_advertised_needs_transparency",
    ),
    pytest.param(
        make_model(model_capabilities(remove=("output_format",))),
        {},
        (),
        None,
        "output_format_omitted",
        {"output_format"},
        {},
        id="output_format_not_advertised",
    ),
    pytest.param(
        make_model(model_capabilities(overrides={"input_references": {"max": 1}})),
        {},
        (reference_image(1), reference_image(2)),
        "reference_limit_exceeded",
        None,
        {"input_references"},
        {},
        id="more_references_than_declared_maximum",
    ),
    pytest.param(
        make_model(model_capabilities(overrides={"resolution": {"values": ["1K", "1.5K"]}})),
        {"size": (1920, 1080), "aspect": (16, 9)},
        (),
        None,
        "resolution_below_target",
        set(),
        {"resolution": "1.5K"},
        id="highest_usable_resolution_below_target",
    ),
]


@pytest.mark.parametrize(
    "model,asset_kwargs,references,expected_block,expected_warning,"
    "absent_keys,expected_config",
    MATRIX_CASES,
)
def test_spec_9_3_matrix_rows(
    model,
    asset_kwargs,
    references,
    expected_block,
    expected_warning,
    absent_keys,
    expected_config,
):
    asset = make_asset(**asset_kwargs)
    result = PreflightService().build(model, asset, "prompt", references)

    block_codes = [block.code for block in result.blocks]
    warning_codes = [warning.code for warning in result.warnings]
    if expected_block is not None:
        assert block_codes == [expected_block]
        assert all(block.requires_acknowledgement is False for block in result.blocks)
    else:
        assert result.blocks == ()
    if expected_warning is not None:
        assert warning_codes == [expected_warning]
        assert all(warning.requires_acknowledgement is True for warning in result.warnings)
    else:
        assert result.warnings == ()

    image_config = result.payload["image_config"]
    for key in absent_keys:
        assert key not in image_config
    assert image_config | expected_config == image_config
    for key, value in expected_config.items():
        assert image_config[key] == value
    assert result.payload["model"] == model.id


def test_full_support_requests_n_one_and_png_output():
    asset = make_asset(size=(1024, 1024), aspect=(1, 1))
    result = PreflightService().build(make_model(), asset, "exact\n prompt  ", ())

    assert result.blocks == ()
    assert result.warnings == ()
    payload = result.payload
    assert isinstance(payload, PreparedPayload)
    assert payload["model"] == "test/model"
    assert payload["prompt"] == "exact\n prompt  "
    assert payload["n"] == 1
    assert payload["image_config"] == {
        "output_format": "png",
        "background": "opaque",
        "aspect_ratio": "1:1",
    }
    assert "input_references" not in payload


def test_missing_transparency_control_warns_but_does_not_block():
    transparent_asset = make_asset(alpha=Alpha.TRANSPARENT)
    model_without_background = make_model(model_capabilities(remove=("background",)))

    result = PreflightService().build(
        model_without_background, transparent_asset, "prompt", ()
    )

    assert result.blocks == ()
    assert "transparency" in result.warnings[0].code
    assert "background" not in result.payload["image_config"]
    assert result.warnings[0].requires_acknowledgement is True
    assert "real alpha" in result.warnings[0].message
    assert "alpha cleanup" in result.warnings[0].message


def test_missing_background_control_does_not_warn_for_opaque_asset():
    model_without_background = make_model(model_capabilities(remove=("background",)))
    result = PreflightService().build(
        model_without_background, make_asset(alpha=Alpha.OPAQUE), "prompt", ()
    )

    assert result.blocks == ()
    assert result.warnings == ()
    assert "background" not in result.payload["image_config"]


def test_requested_opaque_background_unavailable_blocks():
    model = make_model(
        model_capabilities(overrides={"background": {"values": ["transparent"]}})
    )
    asset = make_asset(alpha=Alpha.OPAQUE)

    result = PreflightService().build(model, asset, "prompt", ())

    assert [block.code for block in result.blocks] == ["background_unavailable"]
    assert "does not support opaque backgrounds" in result.blocks[0].message
    assert "background" not in result.payload["image_config"]


def test_alpha_either_does_not_require_transparency_warning():
    model_without_background = make_model(model_capabilities(remove=("background",)))
    asset = make_asset(alpha=Alpha.EITHER)

    result = PreflightService().build(model_without_background, asset, "prompt", ())

    assert result.blocks == ()
    assert result.warnings == ()
    assert "background" not in result.payload["image_config"]


def test_reference_limit_matches_declared_maximum_ten():
    model = make_model(capabilities=None)
    asset = make_asset()
    ten = tuple(reference_image(index) for index in range(1, 11))
    service = PreflightService()

    accepted = service.build(model, asset, "prompt", ten)
    assert accepted.blocks == ()
    assert len(accepted.references) == 10
    assert len(accepted.payload["input_references"]) == 10

    blocked = service.build(model, asset, "prompt", (*ten, reference_image(11)))
    assert [block.code for block in blocked.blocks] == ["reference_limit_exceeded"]
    assert "at most 10 references; 11 supplied" in blocked.blocks[0].message


def test_aspect_auto_warning_mentions_composition_and_export():
    model = make_model(
        model_capabilities(overrides={"aspect_ratio": {"values": ["1:1", "auto"]}})
    )
    asset = make_asset(size=(1200, 1600), aspect=(3, 4))

    result = PreflightService().build(model, asset, "prompt", ())

    assert result.blocks == ()
    warning = result.warnings[0]
    assert warning.code == "aspect_ratio_auto_substitution"
    assert "auto" in warning.message
    assert "composition" in warning.message.lower()
    assert "without stretching" in warning.message
    assert result.payload["image_config"]["aspect_ratio"] == "auto"
    assert "unsupported" not in warning.message.lower()


def test_aspect_omitted_warning_and_output_format_omitted_warning():
    model = make_model(
        model_capabilities(remove=("aspect_ratio", "output_format"))
    )
    asset = make_asset(size=(1200, 1600), aspect=(3, 4))

    result = PreflightService().build(model, asset, "prompt", ())

    assert result.blocks == ()
    assert [warning.code for warning in result.warnings] == [
        "output_format_omitted",
        "aspect_ratio_omitted",
    ]
    assert result.warnings[1].message == "model does not list aspect_ratio support; omitted"
    image_config = result.payload["image_config"]
    assert "output_format" not in image_config
    assert "aspect_ratio" not in image_config


RESOLUTION_CASES = [
    pytest.param(
        (1200, 1600),
        (3, 4),
        ["1K", "1.5K", "2K", "4K"],
        None,
        "2K",
        None,
        None,
        id="1200x1600_uses_2k",
    ),
    pytest.param(
        (1920, 1080),
        (16, 9),
        ["1K", "1.5K", "2K", "4K"],
        None,
        "2K",
        None,
        None,
        id="1920x1080_uses_2k",
    ),
    pytest.param(
        (3840, 2160),
        (16, 9),
        ["1K", "1.5K", "2K", "4K"],
        None,
        "2K",
        None,
        None,
        id="3840x2160_capped_never_4k",
    ),
    pytest.param(
        (3840, 2160),
        (16, 9),
        ["4K"],
        None,
        None,
        "resolution_unavailable",
        "4K",
        id="only_4k_is_never_requested",
    ),
    pytest.param(
        (1920, 1080),
        (16, 9),
        ["1K", "1.5K"],
        None,
        "1.5K",
        "resolution_below_target",
        "1.5K resolution tier",
        id="1_5k_below_1920_warns",
    ),
    pytest.param(
        (1200, 1600),
        (3, 4),
        ["1K", "1.5K"],
        None,
        "1.5K",
        "resolution_below_target",
        "1.5K resolution tier",
        id="1_5k_below_1600_warns",
    ),
    pytest.param(
        (1920, 1080),
        (16, 9),
        ["1K"],
        None,
        "1K",
        "resolution_below_target",
        "1K resolution tier",
        id="1k_below_1920_warns",
    ),
    pytest.param(
        (1024, 1024),
        (1, 1),
        ["1K", "1.5K", "2K", "4K"],
        None,
        None,
        None,
        None,
        id="below_1600_omits_resolution",
    ),
    pytest.param(
        (1920, 1080),
        (16, 9),
        ["1K", "1.5K", "2K", "4K"],
        (3840, 2160),
        "2K",
        None,
        None,
        id="preferred_source_size_is_target",
    ),
    pytest.param(
        (1200, 1600),
        (3, 4),
        ["1K", "1.5K", "2K"],
        None,
        "2K",
        None,
        None,
        id="smallest_tier_reaching_1600_is_2k",
    ),
    pytest.param(
        (1920, 1080),
        (16, 9),
        ["512", "768", "1K", "1.5K", "2K", "4K"],
        None,
        "2K",
        None,
        None,
        id="ignores_smaller_tiers_and_4k",
    ),
    pytest.param(
        (1920, 1080),
        (16, 9),
        ["4K", "1K", "1.5K", "2K"],
        None,
        "2K",
        None,
        None,
        id="unsorted_tiers_select_2k",
    ),
    pytest.param(
        (1920, 1080),
        (16, 9),
        None,
        None,
        None,
        None,
        None,
        id="resolution_not_advertised_omitted",
    ),
]


@pytest.mark.parametrize(
    "size,aspect,tiers,source_size,expected_tier,expected_warning,"
    "warning_substring",
    RESOLUTION_CASES,
)
def test_resolution_policy(
    size,
    aspect,
    tiers,
    source_size,
    expected_tier,
    expected_warning,
    warning_substring,
):
    if tiers is None:
        caps = model_capabilities(remove=("resolution",))
    else:
        caps = model_capabilities(overrides={"resolution": {"values": tiers}})
    model = make_model(caps)
    asset = make_asset(size=size, aspect=aspect, source_size=source_size)

    result = PreflightService().build(model, asset, "prompt", ())

    assert result.blocks == ()
    config = result.payload["image_config"]
    if expected_tier is None:
        assert "resolution" not in config
    else:
        assert config["resolution"] == expected_tier
        assert config["resolution"] != "4K"
    assert result.payload["n"] == 1
    assert result.payload["model"] == "test/model"

    warning_codes = [warning.code for warning in result.warnings]
    if expected_warning is None:
        assert warning_codes == []
    else:
        assert warning_codes == [expected_warning]
        if warning_substring is not None:
            assert warning_substring in result.warnings[0].message
        if expected_warning == "resolution_below_target":
            assert "verify actual dimensions" in result.warnings[0].message
            assert "prepare an export" in result.warnings[0].message


def test_reference_limit_accepts_exact_max_and_blocks_overflow():
    model = make_model(
        model_capabilities(overrides={"input_references": {"max": 2}})
    )
    asset = make_asset()
    refs = (reference_image(1), reference_image(2))
    service = PreflightService()

    accepted = service.build(model, asset, "prompt", refs)
    assert accepted.blocks == ()
    assert accepted.warnings == ()
    assert accepted.references == refs
    assert accepted.payload["input_references"] == [
        {"type": "image_url", "image_url": {"url": refs[0].data_url}},
        {"type": "image_url", "image_url": {"url": refs[1].data_url}},
    ]

    overflow = service.build(model, asset, "prompt", (*refs, reference_image(3)))
    assert [block.code for block in overflow.blocks] == ["reference_limit_exceeded"]
    assert "at most 2" in overflow.blocks[0].message
    assert "3 supplied" in overflow.blocks[0].message
    assert "input_references" not in overflow.payload
    assert overflow.references == ()


def test_model_without_input_references_blocks_supplied_reference():
    model = make_model(model_capabilities(remove=("input_references",)))
    asset = make_asset()
    service = PreflightService()

    empty = service.build(model, asset, "prompt", ())
    assert empty.blocks == ()
    assert "input_references" not in empty.payload

    blocked = service.build(model, asset, "prompt", (reference_image(1),))
    assert [block.code for block in blocked.blocks] == ["reference_limit_exceeded"]
    assert "at most 0" in blocked.blocks[0].message
    assert "input_references" not in blocked.payload


def test_missing_references_are_surfaced_and_warn():
    asset = make_asset()
    attached = reference_image(1)
    resolution = ReferenceResolution(attached=(attached,), missing=("REF-09",))

    result = PreflightService().build(make_model(), asset, "prompt", resolution)

    assert result.blocks == ()
    assert result.missing_references == ("REF-09",)
    assert [warning.code for warning in result.warnings] == ["missing_references"]
    assert "REF-09" in result.warnings[0].message
    assert result.references == (attached,)
    assert len(result.payload["input_references"]) == 1


def test_request_hash_is_deterministic_and_sensitive_to_confirmation_inputs():
    service = PreflightService()
    model = make_model()
    asset = make_asset(size=(1200, 1600), aspect=(3, 4))
    ref = reference_image(1)
    first = service.build(model, asset, "prompt one", (ref,))
    second = service.build(model, asset, "prompt one", (ref,))

    request_hash = first.request_hash()
    assert request_hash == second.request_hash()
    assert len(request_hash) == 64
    assert set(request_hash) <= set("0123456789abcdef")
    assert isinstance(service.build(model, asset, "prompt one", (ref,)).request_hash(), str)

    reversed_caps = ModelCapabilities.from_supported_parameters(
        dict(reversed(list(BASE_CAPABILITIES.items())))
    )
    same_request = service.build(
        make_model(reversed_caps), asset, "prompt one", (ref,)
    )
    assert same_request.request_hash() == request_hash

    assert service.build(model, asset, "prompt two", (ref,)).request_hash() != request_hash
    assert (
        service.build(
            make_model(model_id="test/other"), asset, "prompt one", (ref,)
        ).request_hash()
        != request_hash
    )
    transparent = make_asset(
        size=(1200, 1600), aspect=(3, 4), alpha=Alpha.TRANSPARENT
    )
    assert (
        service.build(model, transparent, "prompt one", (ref,)).request_hash()
        != request_hash
    )
    assert (
        service.build(model, asset, "prompt one", (reference_image(2),)).request_hash()
        != request_hash
    )
    limited = make_model(
        model_capabilities(overrides={"input_references": {"max": 1}})
    )
    two = service.build(limited, asset, "prompt one", (ref, reference_image(2)))
    three = service.build(
        limited, asset, "prompt one", (ref, reference_image(2), reference_image(3))
    )
    assert two.request_hash() != three.request_hash()


def test_prepared_payload_builds_provider_request_and_openrouter_payload():
    asset = make_asset(size=(1200, 1600), aspect=(3, 4))
    ref = reference_image(1)

    result = PreflightService().build(make_model(), asset, "exact prompt", (ref,))

    payload = result.payload
    assert isinstance(payload, PreparedPayload)
    assert payload["model"] == "test/model"
    assert payload["prompt"] == "exact prompt"
    assert payload["n"] == 1
    assert payload["input_references"] == [
        {"type": "image_url", "image_url": {"url": ref.data_url}}
    ]

    request = payload.to_provider_request()
    assert isinstance(request, ProviderRequest)
    assert request.model == "test/model"
    assert request.prompt == "exact prompt"
    assert request.n == 1
    assert dict(request.image_config) == payload["image_config"]
    assert request.input_references == (ref.data_url,)

    wire = request.to_payload()
    assert wire["model"] == "test/model"
    assert wire["prompt"] == "exact prompt"
    assert wire["n"] == 1
    for key in ("output_format", "background", "aspect_ratio", "resolution"):
        assert wire[key] == payload["image_config"][key]
    assert wire["input_references"] == payload["input_references"]
    assert "image_config" not in wire


def test_model_capabilities_accessors_and_declared_metadata():
    caps = ModelCapabilities.from_supported_parameters(BASE_CAPABILITIES)

    assert caps.declared is True
    assert caps.advertised("aspect_ratio") is True
    assert caps.advertised("transparency") is False
    assert caps.values("output_format") == ("png", "jpeg")
    assert caps.values("missing") == ()
    assert caps.max_references == 10

    assert ModelCapabilities({}).declared is False
    assert ModelCapabilities({"resolution": {"values": []}}).values("resolution") == ()
    assert ModelCapabilities({"resolution": ["2K"]}).values("resolution") == ()
    assert ModelCapabilities({"resolution": {"values": []}}).max_references == 0
    assert ModelCapabilities({"input_references": {"max": -1}}).max_references == 0


class FakeProvider:
    def __init__(self, models=(), *, error=None):
        self.models = tuple(models)
        self.error = error
        self.calls = 0

    def list_models(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.models

    def generate(self, request):
        raise AssertionError("no generation expected in preflight tests")


def test_model_catalog_fetches_once_per_instance_unless_refreshed():
    with_caps = ModelInfo.from_catalog_entry(
        {
            "id": "test/model",
            "name": "Test Model",
            "architecture": {
                "input_modalities": ["text", "image"],
                "output_modalities": ["image"],
            },
            "supported_parameters": BASE_CAPABILITIES,
        }
    )
    without_caps = ModelInfo.from_catalog_entry(
        {
            "id": "test/no-caps",
            "name": "No Capabilities",
            "supported_parameters": {},
        }
    )
    provider = FakeProvider((with_caps, without_caps))
    catalog = ModelCatalog(provider)

    assert catalog.is_loaded is False
    assert catalog.models() == (with_caps, without_caps)
    assert catalog.is_loaded is True
    assert catalog.models() == (with_caps, without_caps)
    assert provider.calls == 1
    assert catalog.require("test/model") is with_caps
    assert provider.calls == 1

    assert catalog.models(refresh=True) == (with_caps, without_caps)
    assert catalog.is_loaded is True
    assert provider.calls == 2


def test_catalog_refuses_missing_models_and_missing_capabilities():
    with_caps = ModelInfo.from_catalog_entry(
        {
            "id": "test/model",
            "name": "Test Model",
            "architecture": {
                "input_modalities": ["text", "image"],
                "output_modalities": ["image"],
            },
            "supported_parameters": BASE_CAPABILITIES,
        }
    )
    no_caps = ModelInfo.from_catalog_entry(
        {"id": "test/no-caps", "name": "No Capabilities"}
    )
    no_parameters = ModelInfo.from_catalog_entry(
        {
            "id": "test/no-parameters",
            "name": "No Parameters",
            "supported_parameters": {},
        }
    )
    catalog = ModelCatalog(FakeProvider((with_caps, no_caps, no_parameters)))

    assert with_caps.input_modalities == ("text", "image")
    assert with_caps.output_modalities == ("image",)
    assert with_caps.capabilities.declared is True
    assert no_caps.capabilities.declared is False
    assert no_parameters.capabilities.declared is False

    with pytest.raises(CapabilityError):
        catalog.require("test/no-caps")
    with pytest.raises(CapabilityError):
        catalog.require("test/no-parameters")
    with pytest.raises(CapabilityError):
        catalog.require("test/not-present")


def test_preflight_refuses_model_without_capability_metadata():
    model = ModelInfo(
        id="test/no-caps", name="No Caps", capabilities=ModelCapabilities({})
    )

    with pytest.raises(CapabilityError):
        PreflightService().build(model, make_asset(), "prompt", ())


def test_provider_contract_records_preserve_exact_values():
    image = ProviderImage(data=b"\x89PNG\r\n\x1a\n bytes", media_type="image/png")
    result = ProviderResult(
        images=(image,), cost_usd=Decimal("0.0500"), elapsed_s=1.5
    )

    assert result.images == (image,)
    assert result.cost_usd == Decimal("0.05")
    assert result.elapsed_s == 1.5

    unknown = ProviderResult(images=(), cost_usd=None, elapsed_s=0.0)
    assert unknown.cost_usd is None
    zero = ProviderResult(images=(), cost_usd=Decimal("0"), elapsed_s=0.0)
    assert zero.cost_usd == Decimal("0")
    assert zero.cost_usd is not None

    request = ProviderRequest(
        model="test/model",
        prompt="prompt",
        image_config={"output_format": "png"},
        input_references=("data:image/png;base64,AAAA",),
    )
    assert request.n == 1
    assert request.to_payload() == {
        "model": "test/model",
        "prompt": "prompt",
        "n": 1,
        "output_format": "png",
        "input_references": [
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,AAAA"},
            }
        ],
    }
    with pytest.raises(ValidationFailed):
        ProviderRequest(model="test/model", prompt="prompt", n=2)
    for reserved_key, value in {
        "model": "other/model",
        "prompt": "other prompt",
        "n": 2,
        "input_references": (),
    }.items():
        with pytest.raises(ValidationFailed):
            ProviderRequest(
                model="test/model",
                prompt="prompt",
                image_config={reserved_key: value},
            )
    with pytest.raises(ValidationFailed):
        ProviderImage(data="not bytes", media_type="image/png")
    with pytest.raises(ValidationFailed):
        ProviderResult(images=(), cost_usd=0.1, elapsed_s=0.0)
    assert isinstance(FakeProvider(), ImageProvider)


def test_preflight_never_silently_chooses_a_different_model_on_blocks():
    model = make_model(
        model_capabilities(overrides={"output_format": {"values": ["jpeg"]}}),
        model_id="test/jpeg-only",
    )

    result = PreflightService().build(model, make_asset(), "prompt", ())

    assert result.blocks
    assert result.payload["model"] == "test/jpeg-only"
    assert "output_format" not in result.payload["image_config"]
