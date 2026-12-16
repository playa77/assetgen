"""Read-only Exit Wound Document 4 parser and import-plan primitives.

The parser ports the source CLI's ``Asset`` field extraction and suggested
generation order while keeping the Exit Wound checkout untouched. Parsing
collects diagnostics for the whole document instead of stopping at the first
problem, preserves prompt and acceptance content, and maps definitions onto the
Task 1 domain records.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from assetgen.domain.attempts import canonical_hash
from assetgen.domain.errors import ConflictError, ValidationFailed
from assetgen.domain.models import (
    Alpha,
    AssetDefinition,
    Diagnostic,
    GroupDefinition,
    ImageFormat,
    OutputSpec,
    parse_aspect,
    validate_asset_id,
    validate_destination,
)

from .rules import ExitWoundRules

__all__ = [
    "Document4Import",
    "ImportFile",
    "ImportIssue",
    "ImportPlan",
    "parse_document4",
    "stable_plan_hash",
]

_DECLARED_COUNT_RE = re.compile(r"contains (\d+) unique IDs")
_ASSET_HEADER_RE = re.compile(
    r"^### (\d+)\.(\d{3}) ([A-Za-z0-9][A-Za-z0-9-]*) \u2014 (.+?)\s*$"
)
_MALFORMED_ASSET_HEADER_RE = re.compile(r"^###\s+\d+\.\d{3}\b")
_REGISTER_ROW_RE = re.compile(
    r"^\| ([A-Za-z0-9][A-Za-z0-9-]*) \| .+ \| `[^`]+` \|\s*$"
)
_DESTINATION_RE = re.compile(r"^\*\*Destination:\*\*\s+`([^`]+)`\s*$")
_OUTPUT_RE = re.compile(r"^\*\*Output:\*\*\s+(.+?)\s*$")
_ACCEPTANCE_RE = re.compile(r"^\*\*Acceptance checks:\*\*\s*(.*?)\s*$")
_REFERENCES_RE = re.compile(
    r"^\*\*Permitted approved references:\*\*\s*(.*?)\s*$"
)
_PROMPT_LABEL_RE = re.compile(r"^\*\*Prompt:\*\*(.*)$")
_DIMENSIONS_RE = re.compile(r"(\d{3,4})\u00d7(\d{3,4})")
_ASPECT_RE = re.compile(r"\((\d+:\d+)\)")
_OPENING_FENCE_RE = re.compile(r"(`{3,})(?:text)?")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

_SURNAME_SPEAKERS = frozenset({"VO", "KE", "RO"})
_PLAN_FORMAT_VERSION = 1


# ---------------------------------------------------------------------------
# Document 4 parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Document4Import:
    """Result of parsing one Exit Wound Document 4 file."""

    assets: tuple[AssetDefinition, ...]
    groups: tuple[GroupDefinition, ...]
    diagnostics: tuple[Diagnostic, ...]
    declared_count: int | None

    def __post_init__(self) -> None:
        try:
            assets = tuple(self.assets)
            groups = tuple(self.groups)
            diagnostics = tuple(self.diagnostics)
        except TypeError as exc:
            raise ValidationFailed("document import fields must be sequences") from exc
        if any(not isinstance(asset, AssetDefinition) for asset in assets):
            raise ValidationFailed("Document4Import assets must be AssetDefinition values")
        if any(not isinstance(group, GroupDefinition) for group in groups):
            raise ValidationFailed("Document4Import groups must be GroupDefinition values")
        if any(not isinstance(item, Diagnostic) for item in diagnostics):
            raise ValidationFailed("Document4Import diagnostics must be Diagnostic values")
        if self.declared_count is not None:
            if (
                isinstance(self.declared_count, bool)
                or not isinstance(self.declared_count, int)
                or self.declared_count < 0
            ):
                raise ValidationFailed(
                    "Document4Import declared_count must be a non-negative integer or None"
                )
        object.__setattr__(self, "assets", assets)
        object.__setattr__(self, "groups", groups)
        object.__setattr__(self, "diagnostics", diagnostics)

    @property
    def asset_ids(self) -> tuple[str, ...]:
        return tuple(asset.id for asset in self.assets)

    @property
    def assets_by_id(self) -> Mapping[str, AssetDefinition]:
        return MappingProxyType({asset.id: asset for asset in self.assets})

    def diagnostics_for(self, asset_id: str) -> tuple[Diagnostic, ...]:
        return tuple(item for item in self.diagnostics if item.asset_id == asset_id)


@dataclass(slots=True)
class _Section:
    number: int
    asset_id: str
    title: str
    header_line: int
    lines: list[tuple[int, str]]


@dataclass(slots=True)
class _Candidate:
    number: int
    asset_id: str
    title: str
    kind: str
    prompt: str
    references: tuple[str, ...]
    mood: str | None
    acceptance: str | None
    output: OutputSpec
    header_line: int
    field_lines: dict[str, int]


@dataclass(slots=True)
class _Character:
    code: str
    name: str
    slug: str
    aliases: tuple[str, ...]
    group_id: str


def _kind_for_id(asset_id: str) -> str:
    if asset_id.startswith("REF-"):
        return "reference"
    if asset_id.startswith("CH-"):
        return "sprite"
    if asset_id.startswith("CALL-"):
        return "call"
    if asset_id.startswith("BG"):
        return "background"
    if asset_id.startswith("CG"):
        return "cg"
    if asset_id.startswith("MAP"):
        return "map"
    if asset_id.startswith("UI"):
        return "ui"
    if asset_id.startswith("IC"):
        return "icon"
    return "other"


def _order_group(asset_id: str) -> int:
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


def _extract_mood(prompt: str | None) -> str | None:
    if not prompt:
        return None
    for line in prompt.splitlines():
        if line.startswith("Mood:"):
            mood = line[len("Mood:") :].strip()
            for cut in (
                "Optional approved visual references:",
                "No visual reference image is required",
            ):
                index = mood.find(cut)
                if index >= 0:
                    mood = mood[:index].strip()
            return mood
    return None


def _read_document(path: Path) -> tuple[str | None, list[Diagnostic]]:
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        return None, [
            Diagnostic(
                code="unreadable_document",
                message=f"cannot read Document 4 {path}: {exc}",
            )
        ]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, [
            Diagnostic(
                code="invalid_document_encoding",
                message=f"Document 4 {path} is not valid UTF-8: {exc}",
            )
        ]
    return text, []


def _split_sections(
    lines: Sequence[str], diagnostics: list[Diagnostic]
) -> list[_Section]:
    sections: list[_Section] = []
    current: _Section | None = None
    for lineno, line in enumerate(lines, 1):
        match = _ASSET_HEADER_RE.match(line)
        if match is not None:
            current = _Section(
                number=int(match.group(2)),
                asset_id=match.group(3),
                title=match.group(4).strip(),
                header_line=lineno,
                lines=[],
            )
            sections.append(current)
        elif _MALFORMED_ASSET_HEADER_RE.match(line):
            diagnostics.append(
                Diagnostic(
                    code="malformed_asset_header",
                    message=f"asset heading is malformed: {line!r}.",
                    line=lineno,
                    field="Asset",
                )
            )
        elif current is not None:
            current.lines.append((lineno, line))
    return sections


def _prompt_span_indices(lines: Sequence[tuple[int, str]]) -> set[int]:
    """Return indices occupied by a closed prompt fence, excluding its label."""

    for index, (_, line) in enumerate(lines):
        if _PROMPT_LABEL_RE.match(line) is None:
            continue
        scan = index + 1
        while scan < len(lines) and lines[scan][1].strip() == "":
            scan += 1
        if scan >= len(lines):
            return set()
        match = _OPENING_FENCE_RE.fullmatch(lines[scan][1].strip())
        if match is None:
            return set()
        fence_length = len(match.group(1))
        cursor = scan + 1
        while cursor < len(lines):
            stripped = lines[cursor][1].strip()
            if (
                stripped != ""
                and set(stripped) == {"`"}
                and len(stripped) >= fence_length
            ):
                return set(range(scan, cursor + 1))
            cursor += 1
        return set()
    return set()


def _parse_section(
    section: _Section, diagnostics: list[Diagnostic]
) -> _Candidate | None:
    asset_id = section.asset_id
    header_line = section.header_line
    lines = section.lines
    failed = False
    field_lines: dict[str, int] = {}
    ignored_indices = _prompt_span_indices(lines)

    destinations: list[tuple[int, int, re.Match[str]]] = []
    outputs: list[tuple[int, int, re.Match[str]]] = []
    acceptances: list[tuple[int, int, re.Match[str]]] = []
    references_lines: list[tuple[int, int, re.Match[str]]] = []
    prompts: list[tuple[int, int, re.Match[str]]] = []

    for index, (lineno, line) in enumerate(lines):
        if index in ignored_indices:
            continue
        match = _DESTINATION_RE.match(line)
        if match is not None:
            destinations.append((index, lineno, match))
        match = _OUTPUT_RE.match(line)
        if match is not None:
            outputs.append((index, lineno, match))
        match = _ACCEPTANCE_RE.match(line)
        if match is not None:
            acceptances.append((index, lineno, match))
        match = _REFERENCES_RE.match(line)
        if match is not None:
            references_lines.append((index, lineno, match))
        match = _PROMPT_LABEL_RE.match(line)
        if match is not None:
            prompts.append((index, lineno, match))

    for name, occurrences in (
        ("Destination", destinations),
        ("Output", outputs),
        ("Acceptance", acceptances),
        ("References", references_lines),
        ("Prompt", prompts),
    ):
        for _, lineno, _ in occurrences[1:]:
            diagnostics.append(
                Diagnostic(
                    code="duplicate_field",
                    message=f"duplicate field {name!r}.",
                    line=lineno,
                    asset_id=asset_id,
                    field=name,
                )
            )

    if section.title.strip() == "":
        diagnostics.append(
            Diagnostic(
                code="missing_title",
                message="asset heading requires a non-empty title.",
                line=header_line,
                asset_id=asset_id,
                field="Title",
            )
        )
        failed = True

    # Destination and destination-derived runtime format.
    destination_path = None
    image_format = None
    if not destinations:
        malformed = next(
            (
                lineno
                for lineno, line in lines
                if line.startswith("**Destination:**")
            ),
            None,
        )
        if malformed is not None:
            diagnostics.append(
                Diagnostic(
                    code="invalid_destination",
                    message="Destination must be a backticked relative POSIX path.",
                    line=malformed,
                    asset_id=asset_id,
                    field="Destination",
                )
            )
        else:
            diagnostics.append(
                Diagnostic(
                    code="missing_destination",
                    message="Destination line is missing.",
                    line=header_line,
                    asset_id=asset_id,
                    field="Destination",
                )
            )
        failed = True
    else:
        _, lineno, match = destinations[0]
        field_lines["Destination"] = lineno
        raw_destination = match.group(1).strip()
        try:
            destination_path = validate_destination(raw_destination)
        except ValidationFailed as exc:
            diagnostics.append(
                Diagnostic(
                    code="invalid_destination",
                    message=str(exc),
                    line=lineno,
                    asset_id=asset_id,
                    field="Destination",
                )
            )
            failed = True
        else:
            suffix = destination_path.suffix
            if suffix == ".png":
                image_format = ImageFormat.PNG
            elif suffix == ".webp":
                image_format = ImageFormat.WEBP
            else:
                diagnostics.append(
                    Diagnostic(
                        code="invalid_format",
                        message=(
                            f"destination {str(destination_path)!r} must end with "
                            "'.png' or '.webp'."
                        ),
                        line=lineno,
                        asset_id=asset_id,
                        field="Destination",
                    )
                )
                failed = True

    # Output line: nominal size, optional preferred source size, aspect, alpha.
    nominal_size: tuple[int, int] | None = None
    source_size: tuple[int, int] | None = None
    aspect: tuple[int, int] | None = None
    alpha = Alpha.OPAQUE
    if not outputs:
        diagnostics.append(
            Diagnostic(
                code="missing_output",
                message="Output line is missing.",
                line=header_line,
                asset_id=asset_id,
                field="Output",
            )
        )
        failed = True
    else:
        _, lineno, match = outputs[0]
        field_lines["Output"] = lineno
        raw_output = match.group(1).strip()
        dimensions = _DIMENSIONS_RE.findall(raw_output)
        if dimensions:
            nominal_size = (int(dimensions[0][0]), int(dimensions[0][1]))
        if len(dimensions) > 1:
            source_size = (int(dimensions[1][0]), int(dimensions[1][1]))
        if nominal_size is None:
            diagnostics.append(
                Diagnostic(
                    code="invalid_output",
                    message=(
                        "Output line must contain <width>×<height> dimensions; "
                        f"found {raw_output!r}."
                    ),
                    line=lineno,
                    asset_id=asset_id,
                    field="Output",
                )
            )
            failed = True

        aspect_match = _ASPECT_RE.search(raw_output)
        if aspect_match is not None:
            try:
                aspect = parse_aspect(aspect_match.group(1))
            except ValidationFailed as exc:
                diagnostics.append(
                    Diagnostic(
                        code="invalid_aspect",
                        message=str(exc),
                        line=lineno,
                        asset_id=asset_id,
                        field="Output",
                    )
                )
                failed = True
        elif nominal_size is not None:
            divisor = math.gcd(*nominal_size)
            aspect = (nominal_size[0] // divisor, nominal_size[1] // divisor)

        alpha = (
            Alpha.TRANSPARENT if "transparent" in raw_output else Alpha.OPAQUE
        )

        if (
            nominal_size is not None
            and aspect is not None
            and nominal_size[0] * aspect[1] != nominal_size[1] * aspect[0]
        ):
            diagnostics.append(
                Diagnostic(
                    code="aspect_mismatch",
                    message=(
                        f"aspect {aspect[0]}:{aspect[1]} does not agree with size "
                        f"{nominal_size[0]}x{nominal_size[1]}."
                    ),
                    line=lineno,
                    asset_id=asset_id,
                    field="Output",
                )
            )
            failed = True

    # Acceptance checks line.
    acceptance: str | None = None
    if not acceptances:
        diagnostics.append(
            Diagnostic(
                code="missing_acceptance",
                message="Acceptance checks line is missing.",
                line=header_line,
                asset_id=asset_id,
                field="Acceptance",
            )
        )
        failed = True
    else:
        _, lineno, match = acceptances[0]
        field_lines["Acceptance"] = lineno
        raw_acceptance = match.group(1).strip()
        if raw_acceptance == "":
            diagnostics.append(
                Diagnostic(
                    code="invalid_acceptance",
                    message="Acceptance checks must not be empty.",
                    line=lineno,
                    asset_id=asset_id,
                    field="Acceptance",
                )
            )
            failed = True
        else:
            acceptance = raw_acceptance

    # References line; absent or "None" means no references, like the source.
    references: tuple[str, ...] = ()
    if references_lines:
        _, lineno, match = references_lines[0]
        field_lines["References"] = lineno
        raw_references = match.group(1).strip()
        if raw_references and not raw_references.startswith("None"):
            items = [
                item.strip().rstrip(".")
                for item in raw_references.split(",")
                if item.strip()
            ]
            validated: list[str] = []
            for item in items:
                try:
                    validated.append(validate_asset_id(item))
                except ValidationFailed as exc:
                    diagnostics.append(
                        Diagnostic(
                            code="invalid_reference",
                            message=str(exc),
                            line=lineno,
                            asset_id=asset_id,
                            field="References",
                        )
                    )
                    failed = True
            references = tuple(validated)
            if len(items) > 3:
                diagnostics.append(
                    Diagnostic(
                        code="too_many_references",
                        message=(
                            f"References lists {len(items)} assets; providers "
                            "accept at most three."
                        ),
                        line=lineno,
                        asset_id=asset_id,
                        field="References",
                    )
                )

    # Prompt fenced block, preserving exact content between the fence lines.
    prompt: str | None = None
    if not prompts:
        diagnostics.append(
            Diagnostic(
                code="missing_prompt",
                message="Prompt line is missing.",
                line=header_line,
                asset_id=asset_id,
                field="Prompt",
            )
        )
        failed = True
    else:
        prompt_index, prompt_lineno, prompt_match = prompts[0]
        field_lines["Prompt"] = prompt_lineno
        inline_value = prompt_match.group(1).strip()
        if inline_value != "":
            diagnostics.append(
                Diagnostic(
                    code="invalid_fence",
                    message=(
                        "Prompt must be followed by a fenced text block with no "
                        "inline value."
                    ),
                    line=prompt_lineno,
                    asset_id=asset_id,
                    field="Prompt",
                )
            )
            failed = True
        else:
            scan = prompt_index + 1
            while scan < len(lines) and lines[scan][1].strip() == "":
                scan += 1
            opening_fence: int | None = None
            opening_line: int | None = None
            if scan < len(lines):
                fence_match = _OPENING_FENCE_RE.fullmatch(lines[scan][1].strip())
                if fence_match is not None:
                    opening_fence = len(fence_match.group(1))
                    opening_line = lines[scan][0]
            if opening_fence is None:
                diagnostics.append(
                    Diagnostic(
                        code="invalid_fence",
                        message=(
                            "Prompt must be followed by a fenced text block opened "
                            "with ```text or a longer backtick fence."
                        ),
                        line=prompt_lineno,
                        asset_id=asset_id,
                        field="Prompt",
                    )
                )
                failed = True
            else:
                content_lines: list[str] = []
                cursor = scan + 1
                closed = False
                while cursor < len(lines):
                    candidate_line = lines[cursor][1]
                    stripped = candidate_line.strip()
                    if (
                        len(stripped) >= opening_fence
                        and stripped != ""
                        and set(stripped) == {"`"}
                    ):
                        closed = True
                        break
                    content_lines.append(candidate_line)
                    cursor += 1
                if not closed:
                    diagnostics.append(
                        Diagnostic(
                            code="unterminated_fence",
                            message="Prompt fenced text block is not closed.",
                            line=opening_line,
                            asset_id=asset_id,
                            field="Prompt",
                        )
                    )
                    failed = True
                else:
                    prompt = "\n".join(content_lines)

    kind = _kind_for_id(asset_id)
    if kind == "other":
        diagnostics.append(
            Diagnostic(
                code="unknown_kind",
                message=(
                    f"asset ID {asset_id!r} has no recognized Exit Wound kind prefix."
                ),
                line=header_line,
                asset_id=asset_id,
                field="ID",
            )
        )

    if failed:
        return None
    assert prompt is not None
    assert acceptance is not None
    assert destination_path is not None
    assert image_format is not None
    assert nominal_size is not None
    assert aspect is not None
    try:
        output = OutputSpec(
            size=nominal_size,
            aspect=aspect,
            alpha=alpha,
            format=image_format,
            destination=destination_path,
            source_size=source_size,
        )
    except ValidationFailed as exc:
        diagnostics.append(
            Diagnostic(
                code="invalid_output",
                message=str(exc),
                line=field_lines.get("Output", header_line),
                asset_id=asset_id,
                field="Output",
            )
        )
        return None

    return _Candidate(
        number=section.number,
        asset_id=asset_id,
        title=section.title,
        kind=kind,
        prompt=prompt,
        references=references,
        mood=_extract_mood(prompt),
        acceptance=acceptance,
        output=output,
        header_line=header_line,
        field_lines=field_lines,
    )


def _characters(candidates: Sequence[_Candidate]) -> list[_Character]:
    found: list[_Character] = []
    seen_group_ids: set[str] = set()
    for candidate in candidates:
        if candidate.kind != "reference":
            continue
        name = re.sub(r"\s+identity reference sheet$", "", candidate.title)
        code = candidate.asset_id[len("REF-") :]
        words = [
            word
            for word in name.replace(".", ". ").split()
            if word.lower() != "dr."
        ]
        if not words:
            words = [name or code]
        slug = (
            words[-1] if code in _SURNAME_SPEAKERS else words[0]
        ).lower()
        aliases = tuple(
            sorted(
                {
                    name.lower(),
                    " ".join(words).lower(),
                    words[0].lower(),
                    words[-1].lower(),
                    " ".join(words[1:]).lower(),
                    code.lower(),
                }
            )
        )
        group_id = f"character/{slug}"
        if group_id in seen_group_ids:
            continue
        seen_group_ids.add(group_id)
        found.append(
            _Character(
                code=code,
                name=name,
                slug=slug,
                aliases=aliases,
                group_id=group_id,
            )
        )
    return found


def _groups_for(
    asset_id: str,
    kind: str,
    references: tuple[str, ...],
    characters: Sequence[_Character],
) -> tuple[str, ...]:
    result: list[str] = []
    for character in characters:
        code = character.code.upper()
        reference_id = f"REF-{code}"
        if (
            asset_id == reference_id
            or asset_id.startswith(f"CH-{code}-")
            or asset_id.startswith(f"CALL-{code}-")
            or (kind == "cg" and reference_id in references)
        ):
            result.append(character.group_id)
    return tuple(result)


def parse_document4(path: Path | str) -> Document4Import:
    """Parse an Exit Wound Document 4 file without modifying the source."""

    document_path = Path(path)
    text, read_diagnostics = _read_document(document_path)
    if text is None:
        return Document4Import((), (), tuple(read_diagnostics), None)

    diagnostics: list[Diagnostic] = list(read_diagnostics)
    normalized = text.replace("\r\n", "\n")
    raw_lines = normalized.split("\n")
    lines: list[str] = []
    for lineno, line in enumerate(raw_lines, 1):
        if "\r" in line:
            diagnostics.append(
                Diagnostic(
                    code="invalid_line_ending",
                    message="only LF and CRLF line endings are allowed.",
                    line=lineno,
                )
            )
            line = line.replace("\r", "")
        lines.append(line)
    normalized = "\n".join(lines)

    # Declared prompt count and the section 2 register.
    declared_count: int | None = None
    declaration_matches = list(_DECLARED_COUNT_RE.finditer(normalized))
    if not declaration_matches:
        diagnostics.append(
            Diagnostic(
                code="missing_declared_count",
                message=(
                    "document does not declare its prompt count with "
                    "'contains N unique IDs'."
                ),
            )
        )
    else:
        declared_count = int(declaration_matches[0].group(1))
        if len(declaration_matches) > 1:
            line = normalized.count("\n", 0, declaration_matches[1].start()) + 1
            values = ", ".join(match.group(1) for match in declaration_matches)
            diagnostics.append(
                Diagnostic(
                    code="duplicate_declared_count",
                    message=(
                        f"document declares its prompt count more than once "
                        f"({values}); using {declared_count}."
                    ),
                    line=line,
                )
            )

    start_index = next(
        (
            index
            for index, line in enumerate(lines)
            if "## 2. Complete asset register" in line
        ),
        None,
    )
    end_index = next(
        (
            index
            for index, line in enumerate(lines)
            if "## 3. Individual complete prompts" in line
        ),
        None,
    )
    register_entries: list[tuple[str, int]] | None = None
    if start_index is None or end_index is None or end_index <= start_index:
        diagnostics.append(
            Diagnostic(
                code="missing_register",
                message=(
                    "document must contain the section 2 complete asset register "
                    "and the section 3 individual prompts."
                ),
            )
        )
    else:
        register_entries = []
        seen_register: set[str] = set()
        for index in range(start_index + 1, end_index):
            match = _REGISTER_ROW_RE.match(lines[index])
            if match is None:
                continue
            register_id = match.group(1)
            lineno = index + 1
            register_entries.append((register_id, lineno))
            if register_id in seen_register:
                diagnostics.append(
                    Diagnostic(
                        code="duplicate_register_id",
                        message=f"duplicate register row for {register_id!r}.",
                        line=lineno,
                        asset_id=register_id,
                        field="Register",
                    )
                )
            else:
                seen_register.add(register_id)

    sections = _split_sections(lines, diagnostics)
    if declared_count is not None and declared_count != len(sections):
        diagnostics.append(
            Diagnostic(
                code="declared_count_mismatch",
                message=(
                    f"document declares {declared_count} prompts but "
                    f"{len(sections)} asset sections were parsed."
                ),
            )
        )

    if register_entries is not None:
        header_ids = {section.asset_id for section in sections}
        register_ids = {register_id for register_id, _ in register_entries}
        for register_id, lineno in register_entries:
            if register_id not in header_ids:
                diagnostics.append(
                    Diagnostic(
                        code="register_unknown_asset",
                        message=(
                            f"register lists {register_id!r}, which has no prompt "
                            "section."
                        ),
                        line=lineno,
                        asset_id=register_id,
                        field="Register",
                    )
                )
        for section in sections:
            if section.asset_id not in register_ids:
                diagnostics.append(
                    Diagnostic(
                        code="missing_register_asset",
                        message=(
                            f"asset {section.asset_id!r} is missing from the "
                            "section 2 register."
                        ),
                        line=section.header_line,
                        asset_id=section.asset_id,
                        field="ID",
                    )
                )

    seen_header_ids: set[str] = set()
    for section in sections:
        if section.asset_id in seen_header_ids:
            diagnostics.append(
                Diagnostic(
                    code="duplicate_asset_id",
                    message=f"duplicate asset ID {section.asset_id!r}.",
                    line=section.header_line,
                    asset_id=section.asset_id,
                    field="ID",
                )
            )
        else:
            seen_header_ids.add(section.asset_id)

    candidates: list[_Candidate] = []
    for section in sections:
        candidate = _parse_section(section, diagnostics)
        if candidate is not None:
            candidates.append(candidate)

    candidates.sort(key=lambda item: (_order_group(item.asset_id), item.number))
    characters = _characters(candidates)
    groups = tuple(
        GroupDefinition(
            id=character.group_id,
            display_name=character.name,
            aliases=character.aliases,
            description="",
        )
        for character in characters
    )

    built: list[tuple[AssetDefinition, _Candidate]] = []
    for rank, candidate in enumerate(candidates, 1):
        groups_for_asset = _groups_for(
            candidate.asset_id,
            candidate.kind,
            candidate.references,
            characters,
        )
        try:
            asset = AssetDefinition(
                id=candidate.asset_id,
                title=candidate.title,
                kind=candidate.kind,
                order=rank * 10,
                generate=True,
                output=candidate.output,
                prompt=candidate.prompt,
                references=candidate.references,
                groups=groups_for_asset,
                mood=candidate.mood,
                acceptance=candidate.acceptance,
                extensions={},
            )
        except ValidationFailed as exc:
            diagnostics.append(
                Diagnostic(
                    code="invalid_asset",
                    message=str(exc),
                    line=candidate.header_line,
                    asset_id=candidate.asset_id,
                    field=None,
                )
            )
            continue
        built.append((asset, candidate))

    # Duplicate destinations across parsed assets.
    seen_destinations: set[str] = set()
    for asset, candidate in built:
        destination = str(asset.output.destination)
        if destination in seen_destinations:
            diagnostics.append(
                Diagnostic(
                    code="duplicate_destination",
                    message=f"duplicate destination {destination!r}.",
                    line=candidate.field_lines.get(
                        "Destination", candidate.header_line
                    ),
                    asset_id=asset.id,
                    field="Destination",
                )
            )
        else:
            seen_destinations.add(destination)

    # Unknown references and dependency cycles.
    known_ids = {asset.id for asset, _ in built}
    candidate_by_id: dict[str, _Candidate] = {}
    for asset, candidate in built:
        candidate_by_id.setdefault(asset.id, candidate)
    for asset, candidate in built:
        for reference in asset.references:
            if reference not in known_ids:
                diagnostics.append(
                    Diagnostic(
                        code="unknown_reference",
                        message=f"reference {reference!r} does not name an asset.",
                        line=candidate.field_lines.get(
                            "References", candidate.header_line
                        ),
                        asset_id=asset.id,
                        field="References",
                    )
                )

    graph: dict[str, tuple[str, ...]] = {}
    order_nodes: list[str] = []
    for asset, _ in built:
        if asset.id not in graph:
            graph[asset.id] = asset.references
            order_nodes.append(asset.id)
    color = {node: 0 for node in order_nodes}
    stack: list[str] = []
    reported_cycles: set[tuple[str, ...]] = set()

    def visit(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for reference in graph[node]:
            if reference not in color:
                continue
            if color[reference] == 1:
                start = stack.index(reference)
                cycle = stack[start:] + [reference]
                body = cycle[:-1]
                key = (
                    min(
                        tuple(body[i:] + body[:i])
                        for i in range(len(body))
                    )
                    if body
                    else ()
                )
                if key not in reported_cycles:
                    reported_cycles.add(key)
                    candidate = candidate_by_id[reference]
                    diagnostics.append(
                        Diagnostic(
                            code="reference_cycle",
                            message=f"reference cycle: {' -> '.join(cycle)}.",
                            line=candidate.field_lines.get(
                                "References", candidate.header_line
                            ),
                            asset_id=reference,
                            field="References",
                        )
                    )
            elif color[reference] == 0:
                visit(reference)
        stack.pop()
        color[node] = 2

    for node in order_nodes:
        if color[node] == 0:
            visit(node)

    diagnostics.sort(
        key=lambda item: (
            item.line is None,
            item.line if item.line is not None else 0,
        )
    )
    return Document4Import(
        assets=tuple(asset for asset, _ in built),
        groups=groups,
        diagnostics=tuple(diagnostics),
        declared_count=declared_count,
    )


# ---------------------------------------------------------------------------
# Import plan primitives
# ---------------------------------------------------------------------------


def _require_nonempty_text(name: str, value: Any) -> str:
    if not isinstance(value, str) or value == "":
        raise ValidationFailed(f"{name} must be a non-empty string")
    return value


def _plain_json(value: Any, location: str = "$") -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationFailed(f"{location} must not be a non-finite number")
        return value
    if isinstance(value, Mapping):
        keys = list(value.keys())
        if any(not isinstance(key, str) for key in keys):
            raise ValidationFailed(f"{location} keys must be strings")
        return {
            key: _plain_json(value[key], f"{location}.{key}")
            for key in sorted(keys)
        }
    if isinstance(value, (list, tuple)):
        return [
            _plain_json(item, f"{location}[{index}]")
            for index, item in enumerate(value)
        ]
    raise ValidationFailed(
        f"{location} is not JSON-compatible: {type(value).__name__}"
    )


def _freeze_json(name: str, value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationFailed(f"{name} must not contain non-finite numbers")
        return value
    if isinstance(value, Mapping):
        keys = list(value.keys())
        if any(not isinstance(key, str) for key in keys):
            raise ValidationFailed(f"{name} keys must be strings")
        return MappingProxyType(
            {
                key: _freeze_json(f"{name}.{key}", value[key])
                for key in sorted(keys)
            }
        )
    if isinstance(value, (list, tuple)):
        return tuple(
            _freeze_json(f"{name}[{index}]", item)
            for index, item in enumerate(value)
        )
    raise ValidationFailed(
        f"{name} must contain only JSON-compatible values; got "
        f"{type(value).__name__}"
    )


@dataclass(frozen=True, slots=True)
class ImportIssue:
    """One preflight issue or integrity marker in an import plan."""

    code: str
    message: str
    severity: str = "error"
    path: str | None = None
    line: int | None = None
    asset_id: str | None = None
    set_id: str | None = None
    field: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_text("ImportIssue code", self.code)
        _require_nonempty_text("ImportIssue message", self.message)
        if self.severity not in {"error", "warning"}:
            raise ValidationFailed(
                "ImportIssue severity must be 'error' or 'warning'"
            )
        if self.path is not None:
            _require_nonempty_text("ImportIssue path", self.path)
        if self.line is not None:
            if (
                isinstance(self.line, bool)
                or not isinstance(self.line, int)
                or self.line <= 0
            ):
                raise ValidationFailed("ImportIssue line must be a positive integer")
        if self.asset_id is not None:
            object.__setattr__(
                self, "asset_id", validate_asset_id(self.asset_id)
            )
        if self.set_id is not None:
            _require_nonempty_text("ImportIssue set_id", self.set_id)
        if self.field is not None:
            _require_nonempty_text("ImportIssue field", self.field)

    @property
    def is_blocking(self) -> bool:
        return self.severity == "error"

    @property
    def blocking(self) -> bool:
        return self.is_blocking

    @classmethod
    def from_diagnostic(
        cls,
        diagnostic: Diagnostic,
        *,
        path: str | None = None,
        set_id: str | None = None,
        severity: str = "error",
    ) -> ImportIssue:
        if not isinstance(diagnostic, Diagnostic):
            raise ValidationFailed("from_diagnostic requires a Diagnostic")
        return cls(
            code=diagnostic.code,
            message=diagnostic.message,
            severity=severity,
            path=path,
            line=diagnostic.line,
            asset_id=diagnostic.asset_id,
            set_id=set_id,
            field=diagnostic.field,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "asset_id": self.asset_id,
            "set_id": self.set_id,
            "field": self.field,
        }


@dataclass(frozen=True, slots=True)
class ImportFile:
    """One planned file copy for execution and verification in Task 13."""

    role: str
    source_path: str
    destination_path: str
    sha256: str | None = None
    size: int | None = None

    def __post_init__(self) -> None:
        _require_nonempty_text("ImportFile role", self.role)
        object.__setattr__(
            self,
            "source_path",
            str(validate_destination(self.source_path)),
        )
        object.__setattr__(
            self,
            "destination_path",
            str(validate_destination(self.destination_path)),
        )
        if self.sha256 is not None:
            if (
                not isinstance(self.sha256, str)
                or _SHA256_RE.fullmatch(self.sha256) is None
            ):
                raise ValidationFailed(
                    "ImportFile sha256 must be a lowercase 64-character "
                    "SHA-256 hex digest or None"
                )
        if self.size is not None:
            if (
                isinstance(self.size, bool)
                or not isinstance(self.size, int)
                or self.size < 0
            ):
                raise ValidationFailed(
                    "ImportFile size must be a non-negative integer or None"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "source_path": self.source_path,
            "destination_path": self.destination_path,
            "sha256": self.sha256,
            "size": self.size,
        }


def _asset_to_dict(asset: AssetDefinition) -> dict[str, Any]:
    return {
        "id": asset.id,
        "title": asset.title,
        "kind": asset.kind,
        "order": asset.order,
        "generate": asset.generate,
        "output": {
            "size": list(asset.output.size),
            "source_size": (
                list(asset.output.source_size)
                if asset.output.source_size is not None
                else None
            ),
            "aspect": list(asset.output.aspect),
            "alpha": asset.output.alpha.value,
            "format": asset.output.format.value,
            "destination": str(asset.output.destination),
        },
        "prompt": asset.prompt,
        "references": list(asset.references),
        "groups": list(asset.groups),
        "mood": asset.mood,
        "acceptance": asset.acceptance,
        "extensions": {
            key: asset.extensions[key] for key in sorted(asset.extensions)
        },
    }


def _document_to_dict(document: Document4Import) -> dict[str, Any]:
    diagnostics = sorted(
        document.diagnostics,
        key=lambda item: (
            item.line is None,
            item.line if item.line is not None else 0,
            item.code,
            item.asset_id or "",
            item.field or "",
            item.message,
        ),
    )
    return {
        "declared_count": document.declared_count,
        "assets": [_asset_to_dict(asset) for asset in document.assets],
        "groups": [
            {
                "id": group.id,
                "display_name": group.display_name,
                "aliases": list(group.aliases),
                "description": group.description,
            }
            for group in document.groups
        ],
        "diagnostics": [
            {
                "code": item.code,
                "message": item.message,
                "line": item.line,
                "asset_id": item.asset_id,
                "field": item.field,
            }
            for item in diagnostics
        ],
    }


def _issue_sort_key(issue: ImportIssue) -> tuple[Any, ...]:
    return (
        issue.code,
        issue.severity,
        issue.path or "",
        issue.line if issue.line is not None else 0,
        issue.asset_id or "",
        issue.set_id or "",
        issue.field or "",
        issue.message,
    )


def _file_sort_key(item: ImportFile) -> tuple[Any, ...]:
    return (
        item.destination_path,
        item.source_path,
        item.role,
        item.sha256 or "",
        item.size if item.size is not None else -1,
    )


@dataclass(frozen=True, slots=True)
class ImportPlan:
    """Immutable read-only preflight of a complete Exit Wound import.

    ``details`` carries Task 13's JSON-compatible set/attempt/register preview
    data. Its contents are frozen and included in the canonical plan hash.
    """

    source_root: Path
    destination: Path
    document_path: Path
    document: Document4Import
    rules: ExitWoundRules
    issues: tuple[ImportIssue, ...] = ()
    files: tuple[ImportFile, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict, hash=False)
    plan_hash: str = ""

    def __post_init__(self) -> None:
        for name in ("source_root", "destination", "document_path"):
            value = getattr(self, name)
            try:
                path = Path(value).expanduser().resolve()
            except (TypeError, OSError) as exc:
                raise ValidationFailed(
                    f"ImportPlan {name} must be a filesystem path"
                ) from exc
            object.__setattr__(self, name, path)
        if not isinstance(self.document, Document4Import):
            raise ValidationFailed("ImportPlan document must be a Document4Import")
        if not isinstance(self.rules, ExitWoundRules):
            raise ValidationFailed("ImportPlan rules must be ExitWoundRules")
        try:
            issues = tuple(self.issues)
            files = tuple(self.files)
        except TypeError as exc:
            raise ValidationFailed("ImportPlan issues and files must be sequences") from exc
        if any(not isinstance(issue, ImportIssue) for issue in issues):
            raise ValidationFailed("ImportPlan issues must be ImportIssue values")
        if any(not isinstance(item, ImportFile) for item in files):
            raise ValidationFailed("ImportPlan files must be ImportFile values")
        object.__setattr__(self, "issues", issues)
        object.__setattr__(self, "files", files)
        object.__setattr__(
            self, "details", _freeze_json("ImportPlan details", self.details)
        )

        computed = canonical_hash(self._hash_payload())
        if self.plan_hash:
            if (
                not isinstance(self.plan_hash, str)
                or _SHA256_RE.fullmatch(self.plan_hash) is None
            ):
                raise ValidationFailed(
                    "ImportPlan plan_hash must be a lowercase 64-character "
                    "SHA-256 hex digest"
                )
            if self.plan_hash != computed:
                raise ValidationFailed(
                    "ImportPlan plan_hash does not match the plan contents"
                )
        else:
            object.__setattr__(self, "plan_hash", computed)

    def _hash_payload(self) -> dict[str, Any]:
        return {
            "kind": "exitwound-import-plan",
            "format_version": _PLAN_FORMAT_VERSION,
            "source_root": str(self.source_root),
            "destination": str(self.destination),
            "document_path": str(self.document_path),
            "document": _document_to_dict(self.document),
            "rules": self.rules.to_dict(),
            "issues": [
                issue.to_dict() for issue in sorted(self.issues, key=_issue_sort_key)
            ],
            "files": [
                item.to_dict() for item in sorted(self.files, key=_file_sort_key)
            ],
            "details": _plain_json(self.details),
        }

    @property
    def blocking_issues(self) -> tuple[ImportIssue, ...]:
        return tuple(issue for issue in self.issues if issue.is_blocking)

    @property
    def warnings(self) -> tuple[ImportIssue, ...]:
        return tuple(issue for issue in self.issues if not issue.is_blocking)

    @property
    def can_execute(self) -> bool:
        return not self.blocking_issues

    @property
    def confirmation_hash(self) -> str:
        return self.plan_hash

    def matches_confirmation(self, confirmation_hash: str) -> bool:
        return (
            isinstance(confirmation_hash, str)
            and confirmation_hash == self.plan_hash
        )

    def confirm(self, confirmation_hash: str) -> None:
        """Verify the operator confirmation hash before execution."""

        if (
            not isinstance(confirmation_hash, str)
            or _SHA256_RE.fullmatch(confirmation_hash) is None
        ):
            raise ValidationFailed(
                "confirmation hash must be a lowercase 64-character SHA-256 "
                "hex digest"
            )
        if confirmation_hash != self.plan_hash:
            raise ConflictError(
                "import plan confirmation hash does not match the current plan"
            )

    def to_dict(self) -> dict[str, Any]:
        payload = self._hash_payload()
        payload["plan_hash"] = self.plan_hash
        return payload


def stable_plan_hash(plan: ImportPlan) -> str:
    """Return the stable confirmation hash for an import plan."""

    if not isinstance(plan, ImportPlan):
        raise ValidationFailed("stable_plan_hash requires an ImportPlan")
    return plan.plan_hash
