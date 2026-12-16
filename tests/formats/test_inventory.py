"""Tests for the canonical AssetGen inventory codec and validator."""

from __future__ import annotations

import dataclasses
from pathlib import Path, PurePosixPath

import pytest

from assetgen.domain.models import (
    Alpha,
    AssetDefinition,
    GroupDefinition,
    ImageFormat,
    OutputSpec,
)
from assetgen.formats import (
    InventoryParseResult,
    parse_inventory,
    validate_inventory,
    write_inventory,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "inventory"
BASIC = FIXTURES / "basic.txt"
INVALID = FIXTURES / "invalid"
FIXTURE_GROUPS = (
    GroupDefinition(id="character/protagonist", display_name="Protagonist"),
    GroupDefinition(id="character/nika", display_name="Nika"),
)


def build_asset(
    asset_id: str = "A-1",
    *,
    title: str = "Test asset",
    kind: str = "sprite",
    groups: str | None = None,
    order: object = 10,
    generate: str = "yes",
    references: str | None = None,
    size: str = "100x100",
    source_size: str | None = None,
    aspect: str = "1:1",
    alpha: str = "opaque",
    fmt: str = "png",
    destination: str = "a/test.png",
    mood: str | None = None,
    extensions: dict[str, str] | None = None,
    acceptance: str | None = None,
    prompt: str = "Draw it.",
    prompt_fence: str = "```",
) -> str:
    lines = [
        f"## Asset {asset_id}",
        f"Title: {title}",
        f"Kind: {kind}",
        f"Groups: {groups}" if groups else "Groups:",
        f"Order: {order}",
        f"Generate: {generate}",
        f"References: {references}" if references else "References:",
        f"Size: {size}",
    ]
    if source_size is not None:
        lines.append(f"Source size: {source_size}")
    lines.extend(
        [
            f"Aspect: {aspect}",
            f"Alpha: {alpha}",
            f"Format: {fmt}",
            f"Destination: {destination}",
        ]
    )
    if mood is not None:
        lines.append(f"Mood: {mood}")
    if extensions:
        for key, value in extensions.items():
            lines.append(f"{key}: {value}")
    if acceptance is not None:
        lines.extend(["Acceptance:", "```text", acceptance, "```"])
    lines.extend(["Prompt:", f"{prompt_fence}text", prompt, prompt_fence])
    return "\n".join(lines) + "\n"


def inventory(body: str | None = None) -> str:
    return "# AssetGen Inventory 1\n\n" + (build_asset() if body is None else body)


def line_of(text: str, needle: str, occurrence: int = 0) -> int:
    matches = [i for i, line in enumerate(text.splitlines(), 1) if needle in line]
    assert len(matches) > occurrence, f"{needle!r} not found {occurrence + 1} times in {text!r}"
    return matches[occurrence]


def make_output(**overrides) -> OutputSpec:
    values = {
        "size": (100, 100),
        "aspect": (1, 1),
        "alpha": Alpha.OPAQUE,
        "format": ImageFormat.PNG,
        "destination": PurePosixPath("a/test.png"),
    }
    values.update(overrides)
    return OutputSpec(**values)


def make_asset(**overrides) -> AssetDefinition:
    values = {
        "id": "A-1",
        "title": "Test asset",
        "kind": "sprite",
        "order": 10,
        "generate": True,
        "output": make_output(),
        "prompt": "Draw it.",
    }
    values.update(overrides)
    return AssetDefinition(**values)


def test_canonical_round_trip_preserves_prompt_exactly():
    source = BASIC.read_text(encoding="utf-8")
    parsed = parse_inventory(source, groups=FIXTURE_GROUPS)
    assert parsed.diagnostics == ()
    assert write_inventory(parsed.assets) == source
    assert "line one\n\n  line two with unicode — and ``` inline" in parsed.assets[0].prompt
    assert [asset.id for asset in parsed.assets] == ["REF-PC", "CH-NI-neutral"]
    assert parsed.assets[0].output.source_size == (2048, 2048)
    assert dict(parsed.assets[0].extensions) == {"X-owner": "art"}
    assert parsed.assets[1].output.source_size is None
    assert parsed.assets[0].output.alpha is Alpha.OPAQUE
    assert parsed.assets[1].output.alpha is Alpha.TRANSPARENT


def test_parse_result_is_an_immutable_tuple_record():
    result = parse_inventory(BASIC.read_text(encoding="utf-8"), groups=FIXTURE_GROUPS)
    assert isinstance(result, InventoryParseResult)
    assert isinstance(result.assets, tuple)
    assert isinstance(result.diagnostics, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.assets = ()


def test_formats_package_exports_the_codec():
    import assetgen.formats as formats
    import assetgen.formats.inventory as inventory_module

    for name in ("InventoryParseResult", "parse_inventory", "validate_inventory", "write_inventory"):
        assert getattr(formats, name) is getattr(inventory_module, name)


def test_empty_inventory_is_valid_and_writes_canonically():
    parsed = parse_inventory("# AssetGen Inventory 1\n")
    assert parsed.assets == ()
    assert parsed.diagnostics == ()
    assert write_inventory(()) == "# AssetGen Inventory 1\n"


def test_minimal_inventory_round_trips_canonically():
    source = inventory()
    parsed = parse_inventory(source)
    assert parsed.diagnostics == ()
    assert write_inventory(parsed.assets) == source


def test_parse_accepts_crlf_and_canonicalizes_to_lf():
    source = BASIC.read_text(encoding="utf-8")
    crlf_source = source.replace("\n", "\r\n")
    parsed = parse_inventory(crlf_source, groups=FIXTURE_GROUPS)
    assert parsed.diagnostics == ()
    assert all("\r" not in asset.prompt for asset in parsed.assets)
    assert all("\r" not in asset.acceptance for asset in parsed.assets if asset.acceptance)
    assert write_inventory(parsed.assets) == source


def test_lone_carriage_return_is_rejected():
    parsed = parse_inventory("stray\rline\n# AssetGen Inventory 1\n")
    diagnostic = next(d for d in parsed.diagnostics if d.code == "invalid_line_ending")
    assert diagnostic.line == 1


def test_writer_emits_stable_field_order_sorted_extensions_and_omits_absent_fields():
    asset = make_asset(
        generate=False,
        output=make_output(
            alpha=Alpha.EITHER,
            format=ImageFormat.WEBP,
            destination=PurePosixPath("out/test.webp"),
        ),
        prompt="Line\n",
        extensions={"X-zeta": "z", "X-alpha": "a"},
    )
    text = write_inventory([asset])
    assert text.endswith("\n")
    assert "\r" not in text
    lines = text.splitlines()
    assert lines[0] == "# AssetGen Inventory 1"
    assert lines[1] == ""
    assert lines[2] == "## Asset A-1"
    assert "Source size:" not in lines
    assert not any(line.startswith("Mood:") for line in lines)
    assert "Acceptance:" not in lines
    order = [
        "Title: Test asset",
        "Kind: sprite",
        "Groups:",
        "Order: 10",
        "Generate: no",
        "References:",
        "Size: 100x100",
        "Aspect: 1:1",
        "Alpha: either",
        "Format: webp",
        "Destination: out/test.webp",
        "X-alpha: a",
        "X-zeta: z",
        "Prompt:",
    ]
    positions = [lines.index(line) for line in order]
    assert positions == sorted(positions)
    assert "Prompt:\n```text\nLine\n\n```\n" in text
    parsed = parse_inventory(text)
    assert parsed.diagnostics == ()
    reparsed = parsed.assets[0]
    assert reparsed.prompt == "Line\n"
    assert reparsed.mood is None
    assert reparsed.acceptance is None
    assert reparsed.output.source_size is None
    assert list(reparsed.extensions.items()) == [("X-alpha", "a"), ("X-zeta", "z")]


def test_writer_uses_a_fence_longer_than_any_embedded_backtick_run():
    prompt = "````\ntext with ``` inline"
    acceptance = "`code` and ```block```"
    asset = make_asset(prompt=prompt, acceptance=acceptance)
    text = write_inventory([asset])
    assert "`````text\n" in text
    assert "````text\n" in text
    parsed = parse_inventory(text)
    assert parsed.diagnostics == ()
    assert parsed.assets[0].prompt == prompt
    assert parsed.assets[0].acceptance == acceptance


def test_parser_accepts_a_longer_fence_around_backticks():
    text = inventory(
        build_asset(
            prompt="line one\n\n  line two with unicode — and ``` inline",
            prompt_fence="````",
        )
    )
    parsed = parse_inventory(text)
    assert parsed.diagnostics == ()
    assert parsed.assets[0].prompt == "line one\n\n  line two with unicode — and ``` inline"


@pytest.mark.parametrize(
    ("removed", "field"),
    [
        ("Title: Test asset\n", "Title"),
        ("Kind: sprite\n", "Kind"),
        ("Order: 10\n", "Order"),
        ("Generate: yes\n", "Generate"),
        ("Size: 100x100\n", "Size"),
        ("Aspect: 1:1\n", "Aspect"),
        ("Alpha: opaque\n", "Alpha"),
        ("Format: png\n", "Format"),
        ("Destination: a/test.png\n", "Destination"),
        ("Prompt:\n```text\nDraw it.\n```\n", "Prompt"),
    ],
)
def test_missing_required_fields_are_reported(removed, field):
    body = build_asset().replace(removed, "", 1)
    assert body != build_asset()
    parsed = parse_inventory(inventory(body))
    diagnostic = next(
        d for d in parsed.diagnostics if d.code == "missing_field" and d.field == field
    )
    assert diagnostic.line is not None
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.message
    assert parsed.assets == ()


@pytest.mark.parametrize(
    ("old", "new", "code", "field"),
    [
        ("Order: 10", "Order: 0", "invalid_order", "Order"),
        ("Order: 10", "Order: -1", "invalid_order", "Order"),
        ("Order: 10", "Order: abc", "invalid_order", "Order"),
        ("Order: 10", "Order: 1.5", "invalid_order", "Order"),
        ("Generate: yes", "Generate: maybe", "invalid_generate", "Generate"),
        ("Size: 100x100", "Size: 0x100", "invalid_size", "Size"),
        ("Size: 100x100", "Size: 100", "invalid_size", "Size"),
        ("Size: 100x100", "Size: 100x100x100", "invalid_size", "Size"),
        ("Aspect: 1:1", "Aspect: 0:1", "invalid_aspect", "Aspect"),
        ("Aspect: 1:1", "Aspect: 1/1", "invalid_aspect", "Aspect"),
        ("Aspect: 1:1", "Aspect: 4:5", "aspect_mismatch", "Aspect"),
        ("Alpha: opaque", "Alpha: clear", "invalid_alpha", "Alpha"),
        ("Format: png", "Format: jpg", "invalid_format", "Format"),
        ("Destination: a/test.png", "Destination: ../test.png", "invalid_destination", "Destination"),
        ("Destination: a/test.png", "Destination: /test.png", "invalid_destination", "Destination"),
        ("Destination: a/test.png", "Destination: C:/test.png", "invalid_destination", "Destination"),
        ("Destination: a/test.png", "Destination: a//test.png", "invalid_destination", "Destination"),
        ("Destination: a/test.png", "Destination: a/./test.png", "invalid_destination", "Destination"),
        ("Destination: a/test.png", "Destination: a\\test.png", "invalid_destination", "Destination"),
        ("Destination: a/test.png", "Destination: a/test.webp", "suffix_mismatch", "Destination"),
        ("Destination: a/test.png", "Destination: a/test.PNG", "suffix_mismatch", "Destination"),
    ],
)
def test_invalid_field_values_report_located_diagnostics(old, new, code, field):
    text = inventory(build_asset().replace(old, new, 1))
    parsed = parse_inventory(text)
    diagnostic = next(
        d for d in parsed.diagnostics if d.code == code and d.field == field
    )
    assert diagnostic.line is not None
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.message
    assert parsed.assets == ()


def test_empty_title_and_kind_are_reported():
    for old, new, code, field in (
        ("Title: Test asset", "Title:", "invalid_title", "Title"),
        ("Kind: sprite", "Kind:", "invalid_kind", "Kind"),
    ):
        text = inventory(build_asset().replace(old, new, 1))
        parsed = parse_inventory(text)
        diagnostic = next(
            d for d in parsed.diagnostics if d.code == code and d.field == field
        )
        assert diagnostic.line == line_of(text, new)
        assert diagnostic.asset_id == "A-1"
        assert diagnostic.message


def test_format_webp_requires_webp_suffix():
    body = build_asset(fmt="webp", destination="a/test.webp")
    parsed = parse_inventory(inventory(body))
    assert parsed.diagnostics == ()
    assert parsed.assets[0].output.format is ImageFormat.WEBP
    bad = inventory(body.replace("a/test.webp", "a/test.png"))
    parsed_bad = parse_inventory(bad)
    diagnostic = next(d for d in parsed_bad.diagnostics if d.code == "suffix_mismatch")
    assert diagnostic.field == "Destination"
    assert diagnostic.line == line_of(bad, "Destination: a/test.png")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("opaque", Alpha.OPAQUE),
        ("transparent", Alpha.TRANSPARENT),
        ("either", Alpha.EITHER),
    ],
)
def test_all_alpha_values_are_accepted(value, expected):
    parsed = parse_inventory(inventory(build_asset(alpha=value)))
    assert parsed.diagnostics == ()
    assert parsed.assets[0].output.alpha is expected


def test_invalid_source_size_is_reported():
    text = inventory(build_asset(source_size="0x10"))
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "invalid_source_size")
    assert diagnostic.field == "Source size"
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.line == line_of(text, "Source size: 0x10")
    assert parsed.assets == ()


def test_source_size_empty_is_treated_as_absent():
    body = build_asset().replace("Size: 100x100", "Size: 100x100\nSource size:")
    parsed = parse_inventory(inventory(body))
    assert parsed.diagnostics == ()
    assert parsed.assets[0].output.source_size is None


def test_empty_prompt_is_rejected_by_validation():
    body = build_asset(prompt="")
    text = inventory(body)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "invalid_prompt")
    assert diagnostic.field == "Prompt"
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.line == line_of(text, "Prompt:")
    assert diagnostic.line is not None


def test_mood_is_optional_and_preserved_exactly():
    text = inventory(build_asset(mood="Grounded, restrained, and consistent."))
    parsed = parse_inventory(text)
    assert parsed.diagnostics == ()
    assert parsed.assets[0].mood == "Grounded, restrained, and consistent."
    assert write_inventory(parsed.assets) == text


def test_acceptance_may_be_omitted_empty_or_fenced():
    parsed = parse_inventory(inventory())
    assert parsed.assets[0].acceptance is None
    body_empty = build_asset().replace("Title: Test asset", "Title: Test asset\nAcceptance:")
    parsed_empty = parse_inventory(inventory(body_empty))
    assert parsed_empty.diagnostics == ()
    assert parsed_empty.assets[0].acceptance == ""
    text = inventory(build_asset(acceptance="Looks right."))
    parsed_text = parse_inventory(text)
    assert parsed_text.diagnostics == ()
    assert parsed_text.assets[0].acceptance == "Looks right."
    assert write_inventory(parsed_text.assets) == text


def test_duplicate_field_is_rejected():
    body = build_asset().replace("Title: Test asset", "Title: Test asset\nTitle: Other")
    text = inventory(body)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "duplicate_field")
    assert diagnostic.field == "Title"
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.line == line_of(text, "Title: Other")
    assert parsed.assets == ()


def test_unknown_field_is_rejected():
    body = build_asset().replace("Title: Test asset", "Title: Test asset\nOwner: art")
    text = inventory(body)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "unknown_field")
    assert diagnostic.field == "Owner"
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.line == line_of(text, "Owner: art")
    assert parsed.assets == ()


def test_extension_fields_are_preserved_and_written_in_stable_order():
    body = build_asset().replace(
        "Title: Test asset",
        "Title: Test asset\nX-zeta: last\nX-alpha: first",
    )
    parsed = parse_inventory(inventory(body))
    assert parsed.diagnostics == ()
    assert list(parsed.assets[0].extensions.items()) == [
        ("X-zeta", "last"),
        ("X-alpha", "first"),
    ]
    written = write_inventory(parsed.assets)
    assert written.index("X-alpha: first") < written.index("X-zeta: last")
    reparsed = parse_inventory(written)
    assert reparsed.diagnostics == ()
    assert dict(reparsed.assets[0].extensions) == {"X-alpha": "first", "X-zeta": "last"}


def test_invalid_extension_name_is_rejected():
    body = build_asset().replace("Title: Test asset", "Title: Test asset\nX-bad name: value")
    text = inventory(body)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "invalid_extension")
    assert diagnostic.field == "X-bad name"
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.line == line_of(text, "X-bad name: value")
    assert parsed.assets == ()


def test_duplicate_asset_id_is_reported():
    first = build_asset(asset_id="A-1")
    second = build_asset(asset_id="A-1", order=20, destination="a/second.png")
    text = inventory(first + "\n" + second)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "duplicate_asset_id")
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.field == "ID"
    assert diagnostic.line == line_of(text, "## Asset A-1", 1)
    assert len(parsed.assets) == 2


def test_duplicate_order_is_reported():
    first = build_asset(asset_id="A-1")
    second = build_asset(asset_id="A-2", order=10, destination="a/second.png")
    text = inventory(first + "\n" + second)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "duplicate_order")
    assert diagnostic.asset_id == "A-2"
    assert diagnostic.field == "Order"
    assert diagnostic.line == line_of(text, "Order: 10", 1)
    assert len(parsed.assets) == 2


def test_duplicate_destination_is_reported():
    first = build_asset(asset_id="A-1")
    second = build_asset(asset_id="A-2", order=20, destination="a/test.png")
    text = inventory(first + "\n" + second)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "duplicate_destination")
    assert diagnostic.asset_id == "A-2"
    assert diagnostic.field == "Destination"
    assert diagnostic.line == line_of(text, "Destination: a/test.png", 1)
    assert len(parsed.assets) == 2


def test_unknown_reference_is_reported():
    body = build_asset(references="MISSING")
    text = inventory(body)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "unknown_reference")
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.field == "References"
    assert diagnostic.line == line_of(text, "References: MISSING")
    assert "MISSING" in diagnostic.message


def test_reference_cycle_is_reported():
    first = build_asset(asset_id="A-1", references="A-2")
    second = build_asset(
        asset_id="A-2",
        title="Second asset",
        order=20,
        references="A-1",
        destination="a/second.png",
    )
    text = inventory(first + "\n" + second)
    parsed = parse_inventory(text)
    cycles = [d for d in parsed.diagnostics if d.code == "reference_cycle"]
    assert len(cycles) == 1
    diagnostic = cycles[0]
    assert diagnostic.field == "References"
    assert diagnostic.asset_id in {"A-1", "A-2"}
    assert diagnostic.line is not None
    assert "A-1" in diagnostic.message
    assert "A-2" in diagnostic.message
    assert len(parsed.assets) == 2


def test_self_reference_is_reported_as_a_cycle():
    text = inventory(build_asset(references="A-1"))
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "reference_cycle")
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.field == "References"
    assert diagnostic.line == line_of(text, "References: A-1")


def test_acyclic_references_are_valid():
    first = build_asset(asset_id="A-1")
    second = build_asset(
        asset_id="A-2",
        title="Second asset",
        order=20,
        references="A-1",
        destination="a/second.png",
    )
    parsed = parse_inventory(inventory(first + "\n" + second))
    assert parsed.diagnostics == ()


def test_group_existence_is_deferred_when_groups_is_none():
    text = inventory(build_asset(groups="character/unknown"))
    parsed = parse_inventory(text)
    assert parsed.diagnostics == ()
    assert parsed.assets[0].groups == ("character/unknown",)


def test_group_existence_is_enforced_when_groups_are_supplied():
    text = inventory(build_asset(groups="character/nika"))
    assert parse_inventory(text, groups=FIXTURE_GROUPS).diagnostics == ()
    parsed = parse_inventory(
        text,
        groups=(GroupDefinition(id="character/other", display_name="Other"),),
    )
    diagnostic = next(d for d in parsed.diagnostics if d.code == "unknown_group")
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.field == "Groups"
    assert diagnostic.line == line_of(text, "Groups: character/nika")
    assert "character/nika" in diagnostic.message
    parsed_empty = parse_inventory(text, groups=())
    assert any(d.code == "unknown_group" for d in parsed_empty.diagnostics)


def test_comma_separated_groups_and_references_are_trimmed_and_canonicalized():
    first = build_asset(asset_id="A-1", groups="character/protagonist,  character/nika")
    second = build_asset(
        asset_id="A-2",
        title="Second asset",
        order=20,
        groups="character/nika",
        references=" A-1 ",
        destination="a/second.png",
    )
    text = inventory(first + "\n" + second)
    parsed = parse_inventory(text, groups=FIXTURE_GROUPS)
    assert parsed.diagnostics == ()
    assert parsed.assets[0].groups == ("character/protagonist", "character/nika")
    assert parsed.assets[1].references == ("A-1",)
    written = write_inventory(parsed.assets)
    assert "Groups: character/protagonist, character/nika" in written
    assert "References: A-1" in written


def test_invalid_group_and_reference_list_items_are_reported():
    group_text = inventory(build_asset(groups="character/nika,,other"))
    parsed_groups = parse_inventory(group_text, groups=FIXTURE_GROUPS)
    diagnostic = next(d for d in parsed_groups.diagnostics if d.code == "invalid_group")
    assert diagnostic.field == "Groups"
    assert diagnostic.line == line_of(group_text, "Groups: character/nika,,other")
    assert diagnostic.asset_id == "A-1"

    spaced_group = inventory(build_asset(groups="bad group"))
    parsed_spaced = parse_inventory(spaced_group)
    assert any(
        d.code == "invalid_group" and d.field == "Groups" and d.line is not None
        for d in parsed_spaced.diagnostics
    )

    reference_text = inventory(build_asset(references="BAD ID"))
    parsed_refs = parse_inventory(reference_text)
    diagnostic = next(d for d in parsed_refs.diagnostics if d.code == "invalid_reference")
    assert diagnostic.field == "References"
    assert diagnostic.line == line_of(reference_text, "References: BAD ID")
    assert diagnostic.asset_id == "A-1"

    empty_reference_text = inventory(build_asset(references=","))
    parsed_empty = parse_inventory(empty_reference_text)
    assert any(
        d.code == "invalid_reference" and d.field == "References"
        for d in parsed_empty.diagnostics
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# AssetGen Inventory 2\n",
        "\n# AssetGen Inventory 1\n",
        "# AssetGen Inventory 1 extra\n",
    ],
)
def test_invalid_header_is_reported(text):
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "invalid_header")
    assert diagnostic.line == 1
    assert parsed.assets == ()


@pytest.mark.parametrize(
    ("heading", "code"),
    [
        ("## Asset", "invalid_asset_header"),
        ("##asset A-1", "invalid_asset_header"),
        ("## Asset  A-1", "invalid_asset_id"),
        ("## Asset bad id", "invalid_asset_id"),
    ],
)
def test_invalid_asset_heading_is_reported(heading, code):
    text = inventory(build_asset().replace("## Asset A-1", heading, 1))
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == code)
    assert diagnostic.line == 3
    assert parsed.assets == ()


@pytest.mark.parametrize(
    "bad_line",
    ["Title Test asset", "Title:Test asset", "   indented line"],
)
def test_malformed_field_lines_are_reported(bad_line):
    body = build_asset().replace("Title: Test asset", bad_line, 1)
    text = inventory(body)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "malformed_field")
    assert diagnostic.line == line_of(text, bad_line)
    assert diagnostic.asset_id == "A-1"
    assert parsed.assets == ()


def test_unexpected_line_outside_an_asset_is_reported():
    text = "# AssetGen Inventory 1\n\nstray text\n\n" + build_asset()
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "unexpected_line")
    assert diagnostic.line == 3
    assert diagnostic.asset_id is None
    assert len(parsed.assets) == 1


def test_missing_fence_for_inline_prompt_is_reported():
    body = build_asset().replace(
        "Prompt:\n```text\nDraw it.\n```",
        "Prompt: inline prompt",
    )
    text = inventory(body)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "malformed_field")
    assert diagnostic.field == "Prompt"
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.line == line_of(text, "Prompt: inline prompt")
    assert parsed.assets == ()


def test_missing_fence_opener_after_prompt_label_is_reported():
    body = build_asset().replace(
        "Prompt:\n```text\nDraw it.\n```",
        "Prompt:\nDraw it unstructured.",
    )
    text = inventory(body)
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "invalid_fence")
    assert diagnostic.field == "Prompt"
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.line == line_of(text, "Prompt:")
    assert parsed.assets == ()


def test_unterminated_prompt_fence_is_reported():
    text = (
        "# AssetGen Inventory 1\n\n"
        "## Asset A-1\n"
        "Title: T\n"
        "Kind: K\n"
        "Order: 1\n"
        "Generate: yes\n"
        "Size: 10x10\n"
        "Aspect: 1:1\n"
        "Alpha: opaque\n"
        "Format: png\n"
        "Destination: a/t.png\n"
        "Prompt:\n"
        "```text\n"
        "unclosed\n"
    )
    parsed = parse_inventory(text)
    diagnostic = next(d for d in parsed.diagnostics if d.code == "unterminated_fence")
    assert diagnostic.field == "Prompt"
    assert diagnostic.asset_id == "A-1"
    assert diagnostic.line == line_of(text, "```text")
    assert parsed.assets == ()


def test_closing_fence_must_be_at_least_as_long_as_the_opening_fence():
    body = build_asset(prompt="content", prompt_fence="````")
    assert body.endswith("````\n")
    body = body[: -len("````\n")] + "```\n"
    parsed = parse_inventory(inventory(body))
    assert any(d.code == "unterminated_fence" for d in parsed.diagnostics)


def test_validate_inventory_checks_duplicates_references_groups_and_cycles():
    duplicate_one = make_asset(id="A-1", order=10)
    duplicate_two = make_asset(id="A-1", order=10)
    diagnostics = validate_inventory([duplicate_one, duplicate_two])
    diagnostic_map = {(d.code, d.field) for d in diagnostics}
    assert ("duplicate_asset_id", "ID") in diagnostic_map
    assert ("duplicate_order", "Order") in diagnostic_map
    assert ("duplicate_destination", "Destination") in diagnostic_map
    for diagnostic in diagnostics:
        assert diagnostic.line is None
        assert diagnostic.asset_id == "A-1"

    referenced = make_asset(references=("A-9",), groups=("character/missing",))
    deferred = validate_inventory([referenced])
    assert {(d.code, d.field) for d in deferred} == {
        ("unknown_reference", "References"),
    }
    enforced = validate_inventory([referenced], groups=FIXTURE_GROUPS)
    assert ("unknown_group", "Groups") in {(d.code, d.field) for d in enforced}

    cycle_one = make_asset(id="A-1", references=("A-2",))
    cycle_two = make_asset(
        id="A-2",
        order=20,
        output=make_output(destination=PurePosixPath("a/two.png")),
        references=("A-1",),
    )
    cycle_diagnostics = validate_inventory([cycle_one, cycle_two])
    cycles = [d for d in cycle_diagnostics if d.code == "reference_cycle"]
    assert len(cycles) == 1
    assert cycles[0].field == "References"
    assert cycles[0].line is None
    assert cycles[0].asset_id in {"A-1", "A-2"}


def test_validate_inventory_rejects_empty_required_and_multiline_fields():
    asset = make_asset(title="", kind="", prompt="", mood="line one\nline two")
    diagnostics = validate_inventory([asset])
    assert {(d.code, d.field) for d in diagnostics} >= {
        ("invalid_title", "Title"),
        ("invalid_kind", "Kind"),
        ("invalid_prompt", "Prompt"),
        ("invalid_mood", "Mood"),
    }
    assert all(d.line is None and d.asset_id == "A-1" for d in diagnostics)

    multiline_cases = [
        ({"title": "line one\nline two"}, "invalid_title", "Title"),
        ({"kind": "line one\rline two"}, "invalid_kind", "Kind"),
        ({"mood": "line one\nline two"}, "invalid_mood", "Mood"),
    ]
    for overrides, code, field in multiline_cases:
        found = validate_inventory([make_asset(**overrides)])
        assert any(d.code == code and d.field == field for d in found)


def test_validate_inventory_rejects_invalid_extension_names_and_group_ids():
    extension_asset = make_asset(extensions={"X-bad key": "value"})
    diagnostics = validate_inventory([extension_asset])
    assert any(
        d.code == "invalid_extension" and d.field == "X-bad key" for d in diagnostics
    )
    group_asset = make_asset(groups=("bad group",))
    diagnostics = validate_inventory([group_asset])
    assert any(
        d.code == "invalid_group" and d.field == "Groups" for d in diagnostics
    )


INVALID_EXPECTATIONS = {
    "aspect_mismatch.txt": "aspect_mismatch",
    "duplicate_destination.txt": "duplicate_destination",
    "duplicate_field.txt": "duplicate_field",
    "duplicate_id.txt": "duplicate_asset_id",
    "duplicate_order.txt": "duplicate_order",
    "invalid_alpha.txt": "invalid_alpha",
    "invalid_aspect.txt": "invalid_aspect",
    "invalid_fence.txt": "unterminated_fence",
    "invalid_format.txt": "invalid_format",
    "invalid_generate.txt": "invalid_generate",
    "invalid_header.txt": "invalid_header",
    "invalid_order.txt": "invalid_order",
    "invalid_reference.txt": "invalid_reference",
    "invalid_size.txt": "invalid_size",
    "missing_required.txt": "missing_field",
    "reference_cycle.txt": "reference_cycle",
    "suffix_mismatch.txt": "suffix_mismatch",
    "unknown_field.txt": "unknown_field",
    "unknown_group.txt": "unknown_group",
    "unknown_reference.txt": "unknown_reference",
    "unsafe_destination.txt": "invalid_destination",
}


def test_invalid_fixture_directory_is_fully_covered():
    assert {path.name for path in INVALID.glob("*.txt")} == set(INVALID_EXPECTATIONS)


@pytest.mark.parametrize(("filename", "expected_code"), sorted(INVALID_EXPECTATIONS.items()))
def test_invalid_fixtures_report_the_expected_diagnostic(filename, expected_code):
    text = (INVALID / filename).read_text(encoding="utf-8")
    parsed = parse_inventory(text, groups=FIXTURE_GROUPS)
    codes = {diagnostic.code for diagnostic in parsed.diagnostics}
    assert expected_code in codes, f"{filename}: {parsed.diagnostics}"
    for diagnostic in parsed.diagnostics:
        assert diagnostic.code
        assert diagnostic.message
        assert diagnostic.line is not None
