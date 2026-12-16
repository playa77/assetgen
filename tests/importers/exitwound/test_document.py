"""Tests for Exit Wound Document 4 parsing, rule capture, and import plans."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath

import pytest

from assetgen.domain import (
    Alpha,
    Diagnostic,
    ImageFormat,
)
from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.importers import (
    Document4Import,
    ExitWoundRules,
    ImportFile,
    ImportIssue,
    ImportPlan,
    parse_document4,
    stable_plan_hash,
)

FIXTURES = Path(__file__).resolve().parent.parent.parent / "fixtures" / "exitwound"
ALL_KINDS = FIXTURES / "doc4_all_kinds.md"
DUPLICATES = FIXTURES / "doc4_duplicates.md"
RULES_CHECKOUT = FIXTURES / "rules_checkout"
MALFORMED_CHECKOUT = FIXTURES / "malformed_checkout"
MODEL_RELATIVE = Path("game") / "python-packages" / "ew" / "model.py"

REAL_CHECKOUT = os.environ.get("EXITWOUND_CHECKOUT")
requires_checkout = pytest.mark.skipif(
    not REAL_CHECKOUT, reason="EXITWOUND_CHECKOUT is not set"
)

EXPECTED_HEIGHTS = {
    "CH-PC": 175,
    "CH-NI": 169,
    "CH-IV": 186,
    "CH-DA": 174,
    "CH-RH": 161,
    "CH-MA": 166,
    "CH-TA": 172,
    "CH-SA": 176,
    "CH-VO": 192,
    "CH-KE": 180,
    "CH-ES": 179,
    "CH-RO": 177,
}

EXPECTED_ALL_KINDS_ORDER = [
    "REF-PC",
    "REF-VO",
    "REF-MA",
    "REF-NI",
    "BG01",
    "BG02",
    "CALL-NI-neutral",
    "CH-NI-neutral",
    "CG01",
    "MAP01",
    "UI01",
    "UI02",
    "IC01",
]


def make_section(
    number: int,
    asset_id: str,
    title: str = "Test identity reference sheet",
    *,
    destination: str | None = None,
    output: str = "2048×2048 pixels (1:1); opaque.",
    refs: str | None = "None.",
    prompt: str = "ASSET ID: test.\n\nMood: calm.",
    acceptance: str | None = "Acceptance text.",
    omit: tuple[str, ...] = (),
    prompt_block: str | None = None,
) -> str:
    if destination is None:
        destination = f"assets/references/{asset_id}.png"
    lines = [f"### 3.{number:03d} {asset_id} — {title}", ""]
    if "destination" not in omit:
        lines.append(f"**Destination:** `{destination}`")
    if "output" not in omit:
        lines.append(f"**Output:** {output}")
    lines.append("**Scene/UI use:** Test.")
    if refs is not None and "refs" not in omit:
        lines.append(f"**Permitted approved references:** {refs}")
    lines.append("**Traceability:** Test.")
    lines.append("")
    if "prompt" not in omit:
        if prompt_block is None:
            lines.extend(["**Prompt:**", "", "```text", prompt, "```"])
        else:
            lines.append(prompt_block)
    if "acceptance" not in omit:
        if acceptance is not None:
            lines.append(f"**Acceptance checks:** {acceptance}")
    return "\n".join(lines)


def make_document(
    sections: list[str] | tuple[str, ...],
    *,
    declared: int | str | None = "auto",
    register_ids: list[str] | None | str = "auto",
    register_markers: bool = True,
    extra_declaration: str | None = None,
) -> str:
    text = "\n\n".join(sections)
    ids = re.findall(r"^### \d+\.\d{3} (\S+) ", text, re.M)
    if declared == "auto":
        declared = len(ids)
    lines = ["# Exit Wound — Synthetic Document 4", ""]
    if declared is None:
        lines.append("The register does not declare its count.")
    else:
        lines.append(
            f"The prompt register contains {declared} unique IDs and "
            f"{declared} distinct complete Prompt blocks."
        )
    if extra_declaration:
        lines.append(extra_declaration)
    if register_markers:
        lines.extend(["", "## 2. Complete asset register", ""])
        if register_ids == "auto":
            register_ids = ids
        if register_ids is not None:
            lines.append("| Asset ID | Kind / title | Exact destination |")
            lines.append("|---|---|---|")
            for row_id in register_ids:
                lines.append(f"| {row_id} | Test | `test/{row_id}.png` |")
        lines.extend(["", "## 3. Individual complete prompts", ""])
    lines.extend(["", text, ""])
    return "\n".join(lines)


def write_doc(tmp_path: Path, text: str, name: str = "doc.md") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def copy_rules_checkout(tmp_path: Path) -> Path:
    source = RULES_CHECKOUT / MODEL_RELATIVE
    destination = tmp_path / MODEL_RELATIVE
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(source.read_bytes())
    return tmp_path


def test_parse_document4_maps_every_kind_and_suggested_order():
    parsed = parse_document4(ALL_KINDS)

    assert parsed.diagnostics == ()
    assert parsed.declared_count == 13
    assert isinstance(parsed, Document4Import)
    assert isinstance(parsed.assets, tuple)
    assert isinstance(parsed.groups, tuple)
    assert isinstance(parsed.diagnostics, tuple)

    assets = {asset.id: asset for asset in parsed.assets}
    assert [asset.id for asset in parsed.assets] == EXPECTED_ALL_KINDS_ORDER
    assert [asset.order for asset in parsed.assets] == list(range(10, 140, 10))

    kinds = {}
    for asset in parsed.assets:
        kinds[asset.kind] = kinds.get(asset.kind, 0) + 1
    assert kinds == {
        "reference": 4,
        "sprite": 1,
        "call": 1,
        "background": 2,
        "cg": 1,
        "map": 1,
        "ui": 2,
        "icon": 1,
    }

    ref_pc = assets["REF-PC"]
    assert ref_pc.title == "Protagonist identity reference sheet"
    assert ref_pc.kind == "reference"
    assert ref_pc.generate is True
    assert ref_pc.output.size == (2048, 2048)
    assert ref_pc.output.source_size is None
    assert ref_pc.output.aspect == (1, 1)
    assert ref_pc.output.alpha is Alpha.OPAQUE
    assert ref_pc.output.format is ImageFormat.PNG
    assert ref_pc.output.destination == PurePosixPath("assets/references/REF-PC.png")
    assert ref_pc.references == ()
    assert ref_pc.groups == ("character/protagonist",)

    ui01 = assets["UI01"]
    assert ui01.output.size == (3600, 450)
    assert ui01.output.aspect == (8, 1)
    assert ui01.output.alpha is Alpha.TRANSPARENT
    assert ui01.output.format is ImageFormat.WEBP
    assert ui01.output.source_size is None

    ui02 = assets["UI02"]
    assert ui02.output.size == (3600, 450)
    assert ui02.output.aspect == (8, 1)
    assert ui02.output.alpha is Alpha.OPAQUE

    cg01 = assets["CG01"]
    assert cg01.kind == "cg"
    assert cg01.output.size == (1920, 1080)
    assert cg01.output.source_size == (3840, 2160)
    assert cg01.output.aspect == (16, 9)
    assert cg01.output.alpha is Alpha.OPAQUE
    assert cg01.output.format is ImageFormat.WEBP
    assert cg01.references == ("REF-NI", "REF-PC", "BG02")
    assert cg01.title == "Clinic scene"

    ch = assets["CH-NI-neutral"]
    assert ch.kind == "sprite"
    assert ch.title == "Nika Voss — neutral"
    assert ch.output.size == (1200, 1600)
    assert ch.output.aspect == (3, 4)
    assert ch.output.alpha is Alpha.TRANSPARENT
    assert ch.output.format is ImageFormat.PNG
    assert ch.references == ("REF-NI",)

    call = assets["CALL-NI-neutral"]
    assert call.kind == "call"
    assert call.output.alpha is Alpha.OPAQUE
    assert call.output.destination == PurePosixPath(
        "game/images/calls/CALL-NI-neutral.webp"
    )

    assert assets["MAP01"].kind == "map"
    assert assets["MAP01"].output.format is ImageFormat.WEBP
    assert assets["IC01"].kind == "icon"
    assert assets["IC01"].output.size == (256, 256)
    assert assets["IC01"].output.alpha is Alpha.TRANSPARENT
    assert assets["BG02"].references == ("REF-PC",)
    assert assets["BG02"].groups == ()
    assert assets["REF-NI"].references == ("REF-PC",)
    assert assets["REF-MA"].title == "Dr. Mara El Idrissi identity reference sheet"

    assert assets["REF-PC"].mood == "quiet resolve."
    assert assets["REF-NI"].mood == "precise self-possession under pressure."
    assert assets["BG01"].mood == "cold industrial quiet."
    assert assets["REF-PC"].acceptance == (
        "All views agree; no labels — keep “quotes” and **markup**."
    )


def test_prompt_fence_content_is_preserved_exactly():
    parsed = parse_document4(ALL_KINDS)
    prompt = {asset.id: asset for asset in parsed.assets}["REF-PC"].prompt
    expected = (
        "ASSET ID: REF-PC. Preserve this prompt exactly, including the inline "
        "``` backticks.\n"
        "\n"
        "Mood: quiet resolve. Optional approved visual references: REF-PC. "
        "Trailing prose removed from mood.\n"
        "\n"
        "  indented line — unicode “quotes”"
    )
    assert prompt == expected
    assert "\r" not in prompt
    assert "[[" not in prompt


def test_prompt_content_field_labels_are_not_parsed_as_fields(tmp_path):
    prompt = (
        "ASSET ID: REF-AA.\n"
        "\n"
        "**Destination:** `wrong/destination.gif`\n"
        "**Output:** nonsense\n"
        "**Acceptance checks:** wrong acceptance\n"
        "\n"
        "Mood: calm."
    )
    sections = [
        make_section(
            1,
            "REF-AA",
            "Ann Lee identity reference sheet",
            prompt=prompt,
        )
    ]
    parsed = parse_document4(write_doc(tmp_path, make_document(sections)))

    assert parsed.diagnostics == ()
    asset = parsed.assets[0]
    assert asset.prompt == prompt
    assert str(asset.output.destination) == "assets/references/REF-AA.png"
    assert asset.acceptance == "Acceptance text."


def test_crlf_document_parses_like_lf(tmp_path):
    source = ALL_KINDS.read_text(encoding="utf-8")
    crlf_path = write_doc(tmp_path, source.replace("\n", "\r\n"), "crlf.md")
    parsed = parse_document4(crlf_path)

    assert parsed.diagnostics == ()
    assert parsed.declared_count == 13
    assert [asset.id for asset in parsed.assets] == EXPECTED_ALL_KINDS_ORDER
    by_id = {asset.id: asset for asset in parsed.assets}
    assert by_id["REF-PC"].prompt == (
        "ASSET ID: REF-PC. Preserve this prompt exactly, including the inline "
        "``` backticks.\n"
        "\n"
        "Mood: quiet resolve. Optional approved visual references: REF-PC. "
        "Trailing prose removed from mood.\n"
        "\n"
        "  indented line — unicode “quotes”"
    )
    assert all("\r" not in asset.prompt for asset in parsed.assets)
    assert all(
        "\r" not in asset.acceptance
        for asset in parsed.assets
        if asset.acceptance is not None
    )


def test_character_groups_aliases_and_membership():
    parsed = parse_document4(ALL_KINDS)
    groups = {group.id: group for group in parsed.groups}
    assert [group.id for group in parsed.groups] == [
        "character/protagonist",
        "character/vos",
        "character/mara",
        "character/nika",
    ]
    assert groups["character/protagonist"].display_name == "Protagonist"
    assert set(groups["character/protagonist"].aliases) == {
        "",
        "pc",
        "protagonist",
    }
    assert groups["character/nika"].display_name == "Nika Voss"
    assert groups["character/nika"].aliases == (
        "ni",
        "nika",
        "nika voss",
        "voss",
    )
    assert groups["character/mara"].display_name == "Dr. Mara El Idrissi"
    assert set(groups["character/mara"].aliases) == {
        "dr. mara el idrissi",
        "el idrissi",
        "idrissi",
        "ma",
        "mara",
        "mara el idrissi",
    }
    assert groups["character/vos"].display_name == "Hendrik Vos"
    assert set(groups["character/vos"].aliases) == {
        "hendrik",
        "hendrik vos",
        "vo",
        "vos",
    }

    by_id = {asset.id: asset for asset in parsed.assets}
    assert by_id["REF-PC"].groups == ("character/protagonist",)
    assert by_id["REF-NI"].groups == ("character/nika",)
    assert by_id["CH-NI-neutral"].groups == ("character/nika",)
    assert by_id["CALL-NI-neutral"].groups == ("character/nika",)
    assert by_id["CG01"].groups == (
        "character/protagonist",
        "character/nika",
    )
    assert by_id["BG02"].groups == ()
    assert by_id["UI01"].groups == ()
    assert by_id["REF-MA"].groups == ("character/mara",)
    assert by_id["REF-VO"].groups == ("character/vos",)


def test_missing_declared_count_is_diagnosed(tmp_path):
    source = ALL_KINDS.read_text(encoding="utf-8").replace(
        "The prompt register contains 13 unique IDs and 13 distinct complete Prompt blocks.",
        "The prompt register does not state a total.",
    )
    parsed = parse_document4(write_doc(tmp_path, source))

    assert parsed.declared_count is None
    assert len(parsed.assets) == 13
    diagnostic = next(
        item for item in parsed.diagnostics if item.code == "missing_declared_count"
    )
    assert diagnostic.asset_id is None
    assert "declare" in diagnostic.message


def test_duplicate_declarations_are_diagnosed():
    parsed = parse_document4(DUPLICATES)

    assert parsed.declared_count == 2
    assert len(parsed.assets) == 2
    codes = [diagnostic.code for diagnostic in parsed.diagnostics]
    assert "duplicate_declared_count" in codes
    assert "duplicate_register_id" in codes
    assert "duplicate_asset_id" in codes
    assert "duplicate_destination" in codes

    duplicate_id = next(
        item for item in parsed.diagnostics if item.code == "duplicate_asset_id"
    )
    assert duplicate_id.asset_id == "REF-PC"
    assert duplicate_id.field == "ID"
    assert duplicate_id.line is not None
    duplicate_register = next(
        item for item in parsed.diagnostics if item.code == "duplicate_register_id"
    )
    assert duplicate_register.asset_id == "REF-PC"
    assert duplicate_register.line is not None


def test_declared_count_and_register_mismatches_are_diagnosed(tmp_path):
    sections = [
        make_section(1, "REF-AA", "Ann Lee identity reference sheet"),
        make_section(2, "REF-BB", "Ann Kim identity reference sheet"),
    ]
    doc = write_doc(
        tmp_path,
        make_document(
            sections,
            declared=3,
            register_ids=["REF-AA", "ZZ99"],
        ),
    )
    parsed = parse_document4(doc)

    assert parsed.declared_count == 3
    by_code = {diagnostic.code: diagnostic for diagnostic in parsed.diagnostics}
    assert "declared_count_mismatch" in by_code
    assert by_code["missing_register_asset"].asset_id == "REF-BB"
    assert by_code["register_unknown_asset"].asset_id == "ZZ99"
    assert len(parsed.assets) == 2


def test_missing_register_section_is_diagnosed(tmp_path):
    sections = [make_section(1, "REF-AA", "Ann Lee identity reference sheet")]
    doc = write_doc(tmp_path, make_document(sections, register_markers=False))
    parsed = parse_document4(doc)

    assert len(parsed.assets) == 1
    assert any(item.code == "missing_register" for item in parsed.diagnostics)


def test_missing_required_fields_return_all_diagnostics(tmp_path):
    sections = [
        make_section(
            1,
            "REF-AA",
            "Ann Lee identity reference sheet",
            omit=("prompt",),
        ),
        make_section(
            2,
            "REF-BB",
            "Ann Kim identity reference sheet",
            omit=("destination",),
        ),
        make_section(
            3,
            "REF-CC",
            "Ann Cole identity reference sheet",
            omit=("output",),
        ),
        make_section(
            4,
            "REF-DD",
            "Ann Dee identity reference sheet",
            omit=("acceptance",),
        ),
    ]
    parsed = parse_document4(write_doc(tmp_path, make_document(sections)))

    assert parsed.assets == ()
    by_asset = {}
    for diagnostic in parsed.diagnostics:
        assert diagnostic.line is not None
        assert diagnostic.field is not None
        by_asset.setdefault(diagnostic.asset_id, set()).add(diagnostic.code)
    assert by_asset["REF-AA"] == {"missing_prompt"}
    assert by_asset["REF-BB"] == {"missing_destination"}
    assert by_asset["REF-CC"] == {"missing_output"}
    assert by_asset["REF-DD"] == {"missing_acceptance"}


def test_malformed_and_unterminated_prompt_fences_are_diagnosed(tmp_path):
    first_block = "\n".join(
        [
            "**Prompt:**",
            "",
            "not a fence",
            "text",
            "",
            "**Acceptance checks:** Acceptance text.",
        ]
    )
    second_block = "\n".join(
        [
            "**Prompt:**",
            "",
            "```text",
            "never closed",
            "",
            "**Acceptance checks:** Acceptance text.",
        ]
    )
    sections = [
        make_section(
            1,
            "REF-AA",
            "Ann Lee identity reference sheet",
            prompt_block=first_block,
        ),
        make_section(
            2,
            "REF-BB",
            "Ann Kim identity reference sheet",
            prompt_block=second_block,
        ),
    ]
    parsed = parse_document4(write_doc(tmp_path, make_document(sections)))

    codes = {(item.asset_id, item.code) for item in parsed.diagnostics}
    assert ("REF-AA", "invalid_fence") in codes
    assert ("REF-BB", "unterminated_fence") in codes
    for diagnostic in parsed.diagnostics:
        if diagnostic.code in {"invalid_fence", "unterminated_fence"}:
            assert diagnostic.line is not None
            assert diagnostic.field == "Prompt"


def test_invalid_destination_and_aspect_are_diagnosed_without_hiding_other_assets(
    tmp_path,
):
    sections = [
        make_section(
            1,
            "REF-AA",
            "Ann Lee identity reference sheet",
        ),
        make_section(
            2,
            "UI01",
            "Wide strip",
            destination="/absolute/UI01.webp",
            output="3600×450 pixels (4:3); opaque.",
        ),
    ]
    parsed = parse_document4(write_doc(tmp_path, make_document(sections)))

    assert [asset.id for asset in parsed.assets] == ["REF-AA"]
    diagnostics = [item for item in parsed.diagnostics if item.asset_id == "UI01"]
    codes = {item.code for item in diagnostics}
    assert "invalid_destination" in codes
    assert "aspect_mismatch" in codes
    for diagnostic in diagnostics:
        assert diagnostic.line is not None
        assert diagnostic.field in {"Destination", "Output"}


def test_invalid_output_shape_unknown_kind_and_unsupported_destination_format(
    tmp_path,
):
    sections = [
        make_section(
            1,
            "XX01",
            "Mystery asset",
            destination="assets/mystery.gif",
            output="no dimensions here",
        ),
        make_section(2, "REF-AA", "Ann Lee identity reference sheet"),
    ]
    parsed = parse_document4(write_doc(tmp_path, make_document(sections)))

    by_asset = {}
    for diagnostic in parsed.diagnostics:
        by_asset.setdefault(diagnostic.asset_id, set()).add(diagnostic.code)
    assert "unknown_kind" in by_asset["XX01"]
    assert "invalid_output" in by_asset["XX01"]
    assert "invalid_format" in by_asset["XX01"]
    assert [asset.id for asset in parsed.assets] == ["REF-AA"]


def test_reference_diagnostics_collect_unknown_too_many_and_cycles(tmp_path):
    sections = [
        make_section(
            1,
            "REF-AA",
            "Ann Lee identity reference sheet",
        ),
        make_section(
            2,
            "CG01",
            "Scene one",
            destination="game/images/cg/CG01.webp",
            output="1920×1080 pixels (16:9); opaque.",
            refs="REF-AA, REF-ZZ, REF-YY, REF-WW.",
        ),
        make_section(
            3,
            "CG02",
            "Scene two",
            destination="game/images/cg/CG02.webp",
            output="1920×1080 pixels (16:9); opaque.",
            refs="CG03.",
        ),
        make_section(
            4,
            "CG03",
            "Scene three",
            destination="game/images/cg/CG03.webp",
            output="1920×1080 pixels (16:9); opaque.",
            refs="CG02.",
        ),
    ]
    parsed = parse_document4(write_doc(tmp_path, make_document(sections)))

    cg01_codes = {
        item.code for item in parsed.diagnostics if item.asset_id == "CG01"
    }
    assert "too_many_references" in cg01_codes
    unknown = [
        item
        for item in parsed.diagnostics
        if item.asset_id == "CG01" and item.code == "unknown_reference"
    ]
    assert {item.message for item in unknown} == {
        "reference 'REF-ZZ' does not name an asset.",
        "reference 'REF-YY' does not name an asset.",
        "reference 'REF-WW' does not name an asset.",
    }
    assert any(item.code == "reference_cycle" for item in parsed.diagnostics)
    assert {asset.id for asset in parsed.assets} == {"REF-AA", "CG01", "CG02", "CG03"}


def test_unreadable_document_returns_diagnostic(tmp_path):
    missing = tmp_path / "missing.md"
    parsed = parse_document4(missing)

    assert parsed.assets == ()
    assert parsed.groups == ()
    assert parsed.declared_count is None
    assert len(parsed.diagnostics) == 1
    assert parsed.diagnostics[0].code == "unreadable_document"


def test_capture_reads_literal_constants_without_executing_source(tmp_path):
    checkout = copy_rules_checkout(tmp_path)
    model_path = checkout / MODEL_RELATIVE
    before = model_path.read_bytes()

    rules = ExitWoundRules.capture(checkout)

    assert rules.stage_height == 1080
    assert rules.stage_px_per_cm == 9.85
    assert rules.stage_cut_cm == 94.0
    assert rules.heads_per_height == 7.5
    assert rules.sprite_head_fraction == 0.23
    assert dict(rules.character_heights_cm) == EXPECTED_HEIGHTS
    assert len(rules.character_heights_cm) == 12
    assert rules.STAGE_HEIGHT == 1080
    assert rules.STAGE_PX_PER_CM == 9.85
    assert rules.STAGE_CUT_CM == 94.0
    assert rules.HEADS_PER_HEIGHT == 7.5
    assert rules.SPRITE_HEAD_FRACTION == 0.23
    assert dict(rules.CHARACTER_HEIGHT_CM) == EXPECTED_HEIGHTS
    assert rules.source_sha256 == hashlib.sha256(before).hexdigest()
    assert rules.source_path == str(model_path.resolve())
    assert not model_path.with_name("executed.marker").exists()
    assert model_path.read_bytes() == before

    payload = rules.to_dict()
    assert payload["stage_height"] == 1080
    assert payload["character_heights_cm"] == EXPECTED_HEIGHTS
    assert payload["source_path"] == str(model_path.resolve())
    assert payload["source_sha256"] == hashlib.sha256(before).hexdigest()
    json.dumps(payload)


def test_capture_rejects_malformed_or_incomplete_rule_sources(tmp_path):
    malformed = MALFORMED_CHECKOUT
    with pytest.raises(IntegrityError):
        ExitWoundRules.capture(malformed)

    missing_root = tmp_path / "missing_checkout"
    with pytest.raises(IntegrityError):
        ExitWoundRules.capture(missing_root)

    checkout = tmp_path / "partial"
    model = checkout / MODEL_RELATIVE
    model.parent.mkdir(parents=True)
    model.write_text("STAGE_HEIGHT = 1080\n", encoding="utf-8")
    with pytest.raises(IntegrityError) as excinfo:
        ExitWoundRules.capture(checkout)
    assert "missing" in str(excinfo.value)


def test_capture_rejects_nonliteral_constant(tmp_path):
    checkout = tmp_path
    model = checkout / MODEL_RELATIVE
    model.parent.mkdir(parents=True)
    model.write_text(
        "\n".join(
            [
                "from os import environ",
                "CHARACTER_HEIGHT_CM = {'CH-PC': 175}",
                "STAGE_HEIGHT = int(environ.get('HEIGHT', '1080'))",
                "STAGE_PX_PER_CM = 9.85",
                "STAGE_CUT_CM = 94.0",
                "HEADS_PER_HEIGHT = 7.5",
                "SPRITE_HEAD_FRACTION = 0.23",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(IntegrityError) as excinfo:
        ExitWoundRules.capture(checkout)
    assert "STAGE_HEIGHT" in str(excinfo.value)


def test_import_issue_converts_diagnostic_and_validates_fields():
    diagnostic = Diagnostic(
        code="missing_file",
        message="referenced file is missing",
        line=12,
        asset_id="REF-PC",
        field="Destination",
    )
    issue = ImportIssue.from_diagnostic(
        diagnostic, path="assets/references/REF-PC.png"
    )
    assert issue.code == "missing_file"
    assert issue.message == "referenced file is missing"
    assert issue.severity == "error"
    assert issue.path == "assets/references/REF-PC.png"
    assert issue.line == 12
    assert issue.asset_id == "REF-PC"
    assert issue.field == "Destination"
    assert issue.is_blocking is True

    warning = ImportIssue(code="note", message="informational", severity="warning")
    assert warning.is_blocking is False

    with pytest.raises(ValidationFailed):
        ImportIssue(code="", message="bad")
    with pytest.raises(ValidationFailed):
        ImportIssue(code="bad", message="bad", severity="fatal")
    with pytest.raises(ValidationFailed):
        ImportIssue(code="bad", message="bad", line=0)


def test_import_plan_hash_is_stable_ordered_and_confirmation_bound(tmp_path):
    parsed = parse_document4(ALL_KINDS)
    rules = ExitWoundRules.capture(copy_rules_checkout(tmp_path / "source"))

    error = ImportIssue.from_diagnostic(
        Diagnostic(
            code="missing_file",
            message="asset export is missing",
            line=4,
            asset_id="REF-PC",
            field="Destination",
        ),
        path="game/images/ui/UI01.webp",
    )
    note = ImportIssue(
        code="legacy_note",
        message="legacy sets were found",
        severity="warning",
        set_id="old",
    )
    files = (
        ImportFile(
            role="export",
            source_path="game/images/ui/UI01.webp",
            destination_path="sets/original/exports/UI01.webp",
            sha256="a" * 64,
            size=8,
        ),
        ImportFile(
            role="attempt",
            source_path="tools/imagegen/attempts/REF-PC/01.png",
            destination_path="sets/original/attempts/REF-PC/001/01.png",
            sha256="b" * 64,
            size=4,
        ),
    )

    def build(issues, file_items, details):
        return ImportPlan(
            source_root=tmp_path,
            destination=tmp_path / "Imported.assetgen",
            document_path=ALL_KINDS,
            document=parsed,
            rules=rules,
            issues=issues,
            files=file_items,
            details=details,
        )

    plan = build(
        (error, note),
        files,
        {"zeta": 1, "alpha": {"b": [2, 1], "a": "x"}},
    )
    reordered_plan = build(
        (note, error),
        tuple(reversed(files)),
        {"alpha": {"a": "x", "b": [2, 1]}, "zeta": 1},
    )
    changed_issue_set = build(
        (error,),
        files,
        {"alpha": {"a": "x", "b": [2, 1]}, "zeta": 1},
    )

    assert re.fullmatch(r"[0-9a-f]{64}", plan.plan_hash)
    assert plan.plan_hash == reordered_plan.plan_hash
    assert plan.to_dict() == reordered_plan.to_dict()
    assert stable_plan_hash(plan) == plan.plan_hash
    assert plan.plan_hash != changed_issue_set.plan_hash
    json.dumps(plan.to_dict())

    changed_details = build((error, note), files, {"zeta": 2})
    changed_files = build(
        (error, note),
        (
            dataclasses.replace(files[0], sha256="c" * 64),
            files[1],
        ),
        {"zeta": 1, "alpha": {"b": [2, 1], "a": "x"}},
    )
    changed_destinations = ImportPlan(
        source_root=tmp_path,
        destination=tmp_path / "Other.assetgen",
        document_path=ALL_KINDS,
        document=parsed,
        rules=rules,
        issues=(error, note),
        files=files,
        details={"zeta": 1, "alpha": {"b": [2, 1], "a": "x"}},
    )
    assert changed_details.plan_hash != plan.plan_hash
    assert changed_files.plan_hash != plan.plan_hash
    assert changed_destinations.plan_hash != plan.plan_hash

    confirmed = ImportPlan(
        source_root=tmp_path,
        destination=tmp_path / "Imported.assetgen",
        document_path=ALL_KINDS,
        document=parsed,
        rules=rules,
        issues=(error, note),
        files=files,
        details={"zeta": 1, "alpha": {"b": [2, 1], "a": "x"}},
        plan_hash=plan.plan_hash,
    )
    assert confirmed.plan_hash == plan.plan_hash
    with pytest.raises(ValidationFailed):
        ImportPlan(
            source_root=tmp_path,
            destination=tmp_path / "Imported.assetgen",
            document_path=ALL_KINDS,
            document=parsed,
            rules=rules,
            plan_hash="0" * 64,
        )

    assert plan.blocking_issues == (error,)
    assert plan.can_execute is False
    with pytest.raises(ConflictError):
        reordered_plan.confirm("0" * 64)
    with pytest.raises(ValidationFailed):
        reordered_plan.confirm("not-a-hash")
    reordered_plan.confirm(plan.plan_hash)

    warning_only = build((note,), files, {})
    assert warning_only.can_execute is True
    assert warning_only.blocking_issues == ()
    assert warning_only.warnings == (note,)

    with pytest.raises(dataclasses.FrozenInstanceError):
        plan.destination = tmp_path / "x"
    with pytest.raises(TypeError):
        plan.details["zeta"] = 2


def test_import_file_validates_paths_and_hashes():
    item = ImportFile(
        role="export",
        source_path="game/images/ui/UI01.webp",
        destination_path="sets/original/exports/UI01.webp",
    )
    assert item.to_dict() == {
        "role": "export",
        "source_path": "game/images/ui/UI01.webp",
        "destination_path": "sets/original/exports/UI01.webp",
        "sha256": None,
        "size": None,
    }
    with pytest.raises(ValidationFailed):
        ImportFile(role="", source_path="a", destination_path="b")
    with pytest.raises(ValidationFailed):
        ImportFile(role="x", source_path="/abs", destination_path="b")
    with pytest.raises(ValidationFailed):
        ImportFile(role="x", source_path="a", destination_path="b", sha256="xyz")
    with pytest.raises(ValidationFailed):
        ImportFile(role="x", source_path="a", destination_path="b", size=-1)


def test_package_exports_document_and_rule_symbols():
    import assetgen.importers as importers
    import assetgen.importers.exitwound as exitwound
    import assetgen.importers.exitwound.document as document_module
    import assetgen.importers.exitwound.rules as rules_module

    names = {
        "Document4Import",
        "ExitWoundRules",
        "ImportFile",
        "ImportIssue",
        "ImportPlan",
        "parse_document4",
        "stable_plan_hash",
    }
    for name in names:
        assert getattr(exitwound, name) is getattr(importers, name)
    assert exitwound.Document4Import is document_module.Document4Import
    assert exitwound.parse_document4 is document_module.parse_document4
    assert exitwound.ImportPlan is document_module.ImportPlan
    assert exitwound.ImportIssue is document_module.ImportIssue
    assert exitwound.ImportFile is document_module.ImportFile
    assert exitwound.ExitWoundRules is rules_module.ExitWoundRules


@requires_checkout
def test_real_document4_parses_113_assets_and_expected_order():
    assert REAL_CHECKOUT is not None
    checkout = Path(REAL_CHECKOUT)
    doc_path = (
        checkout / "docs" / "exit-wound-visual-asset-prompts-v0.12.0.md"
    )
    parsed = parse_document4(doc_path)

    assert parsed.diagnostics == ()
    assert parsed.declared_count == 113
    assert len(parsed.assets) == 113
    assert len({asset.id for asset in parsed.assets}) == 113
    assert len({str(asset.output.destination) for asset in parsed.assets}) == 113

    kinds = {}
    for asset in parsed.assets:
        kinds[asset.kind] = kinds.get(asset.kind, 0) + 1
    assert kinds == {
        "reference": 12,
        "sprite": 36,
        "call": 5,
        "background": 29,
        "cg": 9,
        "map": 1,
        "ui": 9,
        "icon": 12,
    }

    text = doc_path.read_text(encoding="utf-8")
    numbers = {
        match.group(2): int(match.group(1))
        for match in re.finditer(
            r"^### \d+\.(\d{3}) ([A-Za-z0-9][A-Za-z0-9-]*) \u2014 .+$",
            text,
            re.M,
        )
    }
    assert len(numbers) == 113

    def order_group(asset_id: str) -> int:
        if asset_id == "REF-PC":
            return 0
        if asset_id.startswith("REF-"):
            return 1
        if asset_id == "BG01":
            return 2
        if asset_id.startswith("BG"):
            return 3
        if asset_id.startswith(("CH-", "CALL-")):
            return 4
        if asset_id.startswith("CG"):
            return 5
        if asset_id.startswith("MAP"):
            return 6
        if asset_id.startswith("UI"):
            return 7
        return 8

    expected_order = sorted(
        numbers, key=lambda asset_id: (order_group(asset_id), numbers[asset_id])
    )
    assert [asset.id for asset in parsed.assets] == expected_order
    assert [asset.order for asset in parsed.assets] == [
        index * 10 for index in range(1, 114)
    ]
    assert expected_order[0] == "REF-PC"
    assert expected_order[12] == "BG01"

    groups = {group.id: group for group in parsed.groups}
    assert [group.id for group in parsed.groups] == [
        "character/protagonist",
        "character/nika",
        "character/ivo",
        "character/daan",
        "character/rhea",
        "character/mara",
        "character/tarek",
        "character/sanne",
        "character/vos",
        "character/kern",
        "character/elias",
        "character/rook",
    ]
    assert groups["character/nika"].display_name == "Nika Voss"
    assert set(groups["character/nika"].aliases) == {
        "ni",
        "nika",
        "nika voss",
        "voss",
    }
    assert "dr. mara el idrissi" in groups["character/mara"].aliases
    assert "el idrissi" in groups["character/mara"].aliases
    assert groups["character/vos"].display_name == "Hendrik Vos"
    assert "vo" in groups["character/vos"].aliases
    assert "ro" in groups["character/rook"].aliases

    by_id = {asset.id: asset for asset in parsed.assets}
    assert by_id["CG01"].groups == (
        "character/protagonist",
        "character/nika",
    )
    assert by_id["CG03"].groups == (
        "character/protagonist",
        "character/nika",
    )
    assert by_id["CG04"].groups == ("character/elias",)
    assert by_id["CH-RO-masked-L"].groups == ("character/rook",)
    assert by_id["CALL-MA-neutral"].groups == ("character/mara",)
    assert "character/protagonist" in by_id["CG05"].groups

    cg04 = by_id["CG04"]
    assert cg04.output.size == (1920, 1080)
    assert cg04.output.source_size == (3840, 2160)
    assert cg04.output.aspect == (16, 9)
    assert cg04.output.alpha is Alpha.OPAQUE
    assert cg04.output.format is ImageFormat.WEBP

    # Compare one prompt and acceptance against an independent read of the source.
    section = re.search(
        r"^### \d+\.\d{3} REF-PC \u2014 .*?(?=^### |\Z)",
        text,
        re.M | re.S,
    )
    assert section is not None
    prompt_match = re.search(
        r"\*\*Prompt:\*\*\s*\n+```(?:text)?\s*\n(.*?)\n?```",
        section.group(0),
        re.S,
    )
    acceptance_match = re.search(
        r"^\*\*Acceptance checks:\*\* (.+?)\s*$",
        section.group(0),
        re.M,
    )
    assert prompt_match is not None and acceptance_match is not None
    assert by_id["REF-PC"].prompt == prompt_match.group(1)
    assert by_id["REF-PC"].acceptance == acceptance_match.group(1)


@requires_checkout
def test_real_exitwound_rules_capture():
    assert REAL_CHECKOUT is not None
    checkout = Path(REAL_CHECKOUT)
    rules = ExitWoundRules.capture(checkout)

    assert rules.stage_height == 1080
    assert rules.stage_px_per_cm == 9.85
    assert rules.stage_cut_cm == 94.0
    assert rules.heads_per_height == 7.5
    assert rules.sprite_head_fraction == 0.23
    assert dict(rules.character_heights_cm) == EXPECTED_HEIGHTS
    assert len(rules.character_heights_cm) == 12
    model = checkout / MODEL_RELATIVE
    assert rules.source_path == str(model.resolve())
    assert rules.source_sha256 == hashlib.sha256(model.read_bytes()).hexdigest()
