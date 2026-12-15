"""Strict parser, validator, and canonical writer for ``inventory.txt``.

The inventory format is line oriented and deliberately small. It is not
free-form Markdown: only the header, asset headings, documented fields, and
labelled backtick fences are accepted. Prompt and acceptance content inside
fences is preserved exactly apart from line-ending normalization and the one
newline that delimits the closing fence.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from assetgen.domain.errors import ValidationFailed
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

HEADER = "# AssetGen Inventory 1"
ASSET_PREFIX = "## Asset "

_REQUIRED_FIELDS = (
    "Title",
    "Kind",
    "Order",
    "Generate",
    "Size",
    "Aspect",
    "Alpha",
    "Format",
    "Destination",
    "Prompt",
)
_BLOCK_FIELDS = frozenset({"Acceptance", "Prompt"})
_KNOWN_FIELDS = frozenset(
    {
        "Title",
        "Kind",
        "Groups",
        "Order",
        "Generate",
        "References",
        "Size",
        "Source size",
        "Aspect",
        "Alpha",
        "Format",
        "Destination",
        "Mood",
        "Acceptance",
        "Prompt",
    }
)
_EXTENSION_NAME_RE = re.compile(r"X-[^\s:]+")
_BACKTICK_RUN_RE = re.compile(r"`+")


@dataclass(frozen=True, slots=True)
class InventoryParseResult:
    """The result of parsing one inventory document."""

    assets: tuple[AssetDefinition, ...]
    diagnostics: tuple[Diagnostic, ...]


@dataclass(frozen=True, slots=True)
class _Entry:
    """Internal validation view of an asset with optional source lines."""

    asset: AssetDefinition
    header_line: int | None = None
    field_lines: Mapping[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class _AssetBuilder:
    header_line: int
    raw_id: str | None
    asset_id: str | None
    valid_id: bool
    failed: bool
    encountered: set[str]
    fields: dict[str, Any]
    field_lines: dict[str, int]
    extensions: dict[str, str]
    seen: set[str]


def _entry_line(entry: _Entry, field_name: str | None) -> int | None:
    if field_name is not None and field_name in entry.field_lines:
        return entry.field_lines[field_name]
    return entry.header_line


def _validate_entries(
    entries: Sequence[_Entry],
    groups: Sequence[GroupDefinition] | None,
) -> tuple[Diagnostic, ...]:
    diagnostics: list[Diagnostic] = []
    seen_ids: set[str] = set()
    seen_orders: set[int] = set()
    seen_destinations: set[str] = set()

    for entry in entries:
        asset = entry.asset

        if asset.title.strip() == "":
            diagnostics.append(
                Diagnostic(
                    code="invalid_title",
                    message="Title is required and must not be empty.",
                    line=_entry_line(entry, "Title"),
                    asset_id=asset.id,
                    field="Title",
                )
            )
        elif "\n" in asset.title or "\r" in asset.title:
            diagnostics.append(
                Diagnostic(
                    code="invalid_title",
                    message="Title must be a single line.",
                    line=_entry_line(entry, "Title"),
                    asset_id=asset.id,
                    field="Title",
                )
            )

        if asset.kind.strip() == "":
            diagnostics.append(
                Diagnostic(
                    code="invalid_kind",
                    message="Kind is required and must not be empty.",
                    line=_entry_line(entry, "Kind"),
                    asset_id=asset.id,
                    field="Kind",
                )
            )
        elif "\n" in asset.kind or "\r" in asset.kind:
            diagnostics.append(
                Diagnostic(
                    code="invalid_kind",
                    message="Kind must be a single line.",
                    line=_entry_line(entry, "Kind"),
                    asset_id=asset.id,
                    field="Kind",
                )
            )

        if asset.prompt.strip() == "":
            diagnostics.append(
                Diagnostic(
                    code="invalid_prompt",
                    message="Prompt is required and must not be empty.",
                    line=_entry_line(entry, "Prompt"),
                    asset_id=asset.id,
                    field="Prompt",
                )
            )

        if asset.mood is not None and ("\n" in asset.mood or "\r" in asset.mood):
            diagnostics.append(
                Diagnostic(
                    code="invalid_mood",
                    message="Mood must be a single line.",
                    line=_entry_line(entry, "Mood"),
                    asset_id=asset.id,
                    field="Mood",
                )
            )

        for key, value in asset.extensions.items():
            if _EXTENSION_NAME_RE.fullmatch(key) is None:
                diagnostics.append(
                    Diagnostic(
                        code="invalid_extension",
                        message=(
                            f"extension field name {key!r} must begin with 'X-' and "
                            "contain no whitespace or colons"
                        ),
                        line=_entry_line(entry, key),
                        asset_id=asset.id,
                        field=key,
                    )
                )
            if "\n" in value or "\r" in value:
                diagnostics.append(
                    Diagnostic(
                        code="invalid_extension",
                        message=f"extension field {key!r} value must be a single line.",
                        line=_entry_line(entry, key),
                        asset_id=asset.id,
                        field=key,
                    )
                )

        for group_id in asset.groups:
            if (
                group_id == ""
                or any(character.isspace() for character in group_id)
                or "," in group_id
            ):
                diagnostics.append(
                    Diagnostic(
                        code="invalid_group",
                        message=f"invalid group ID {group_id!r}.",
                        line=_entry_line(entry, "Groups"),
                        asset_id=asset.id,
                        field="Groups",
                    )
                )

        if asset.id in seen_ids:
            diagnostics.append(
                Diagnostic(
                    code="duplicate_asset_id",
                    message=f"duplicate asset ID {asset.id!r}.",
                    line=entry.header_line,
                    asset_id=asset.id,
                    field="ID",
                )
            )
        else:
            seen_ids.add(asset.id)

        if asset.order in seen_orders:
            diagnostics.append(
                Diagnostic(
                    code="duplicate_order",
                    message=f"duplicate Order value {asset.order}.",
                    line=_entry_line(entry, "Order"),
                    asset_id=asset.id,
                    field="Order",
                )
            )
        else:
            seen_orders.add(asset.order)

        destination = str(asset.output.destination)
        if destination in seen_destinations:
            diagnostics.append(
                Diagnostic(
                    code="duplicate_destination",
                    message=f"duplicate destination {destination!r}.",
                    line=_entry_line(entry, "Destination"),
                    asset_id=asset.id,
                    field="Destination",
                )
            )
        else:
            seen_destinations.add(destination)

    known_ids = {entry.asset.id for entry in entries}
    known_groups = None if groups is None else {group.id for group in groups}

    for entry in entries:
        asset = entry.asset
        for reference in asset.references:
            if reference not in known_ids:
                diagnostics.append(
                    Diagnostic(
                        code="unknown_reference",
                        message=f"reference {reference!r} does not name an asset.",
                        line=_entry_line(entry, "References"),
                        asset_id=asset.id,
                        field="References",
                    )
                )
        if known_groups is not None:
            reported_groups: set[str] = set()
            for group_id in asset.groups:
                if group_id not in known_groups and group_id not in reported_groups:
                    reported_groups.add(group_id)
                    diagnostics.append(
                        Diagnostic(
                            code="unknown_group",
                            message=f"group {group_id!r} is not defined in project.json.",
                            line=_entry_line(entry, "Groups"),
                            asset_id=asset.id,
                            field="Groups",
                        )
                    )

    order_nodes: list[str] = []
    graph: dict[str, tuple[str, ...]] = {}
    id_to_entry: dict[str, _Entry] = {}
    for entry in entries:
        asset = entry.asset
        id_to_entry.setdefault(asset.id, entry)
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
                key = min(
                    tuple(body[i:] + body[:i]) for i in range(len(body))
                ) if body else ()
                if key not in reported_cycles:
                    reported_cycles.add(key)
                    cycle_entry = id_to_entry[reference]
                    diagnostics.append(
                        Diagnostic(
                            code="reference_cycle",
                            message=f"reference cycle: {' -> '.join(cycle)}.",
                            line=_entry_line(cycle_entry, "References"),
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

    return tuple(diagnostics)


def validate_inventory(
    assets: Sequence[AssetDefinition],
    groups: Sequence[GroupDefinition] | None = None,
) -> tuple[Diagnostic, ...]:
    """Validate already-constructed asset definitions.

    ``groups=None`` defers group-existence checks; a supplied sequence, even
    an empty one, enforces that every referenced group ID is defined.
    """

    entries = tuple(_Entry(asset=asset) for asset in assets)
    return _validate_entries(entries, groups)


def _split_list(value: str) -> list[str]:
    if value.strip() == "":
        return []
    return [item.strip() for item in value.split(",")]


def _opening_fence_length(line: str) -> int | None:
    if not line.endswith("text"):
        return None
    prefix = line[:-4]
    if len(prefix) >= 3 and all(character == "`" for character in prefix):
        return len(prefix)
    return None


def _is_closing_fence(line: str, fence_length: int) -> bool:
    return (
        len(line) >= fence_length
        and all(character == "`" for character in line)
    )


def _start_builder(
    line: str,
    lineno: int,
    diagnostics: list[Diagnostic],
) -> _AssetBuilder:
    def make_builder(
        raw_id: str | None,
        asset_id: str | None,
        valid_id: bool,
        failed: bool,
    ) -> _AssetBuilder:
        return _AssetBuilder(
            header_line=lineno,
            raw_id=raw_id,
            asset_id=asset_id,
            valid_id=valid_id,
            failed=failed,
            encountered=set(),
            fields={},
            field_lines={},
            extensions={},
            seen=set(),
        )

    if line.startswith(ASSET_PREFIX):
        raw_id = line[len(ASSET_PREFIX) :]
        if raw_id:
            try:
                validated_id = validate_asset_id(raw_id)
            except ValidationFailed as exc:
                diagnostics.append(
                    Diagnostic(
                        code="invalid_asset_id",
                        message=str(exc),
                        line=lineno,
                        asset_id=raw_id,
                        field="ID",
                    )
                )
                return make_builder(raw_id, raw_id, False, True)
            return make_builder(raw_id, validated_id, True, False)
        diagnostics.append(
            Diagnostic(
                code="invalid_asset_id",
                message="asset heading requires an ID.",
                line=lineno,
                asset_id=None,
                field="ID",
            )
        )
        return make_builder(raw_id, None, False, True)

    diagnostics.append(
        Diagnostic(
            code="invalid_asset_header",
            message=f"asset heading must be '## Asset <ID>'; found {line!r}.",
            line=lineno,
            asset_id=None,
            field="Asset",
        )
    )
    return make_builder(None, None, False, True)


def _fail(
    builder: _AssetBuilder,
    diagnostics: list[Diagnostic],
    code: str,
    message: str,
    lineno: int,
    field_name: str | None,
) -> None:
    diagnostics.append(
        Diagnostic(
            code=code,
            message=message,
            line=lineno,
            asset_id=builder.asset_id,
            field=field_name,
        )
    )
    builder.failed = True


def _read_block(
    lines: Sequence[str],
    start_index: int,
    name: str,
    label_line: int,
    asset_id: str | None,
    builder: _AssetBuilder,
    diagnostics: list[Diagnostic],
) -> tuple[str | None, int]:
    if start_index >= len(lines):
        diagnostics.append(
            Diagnostic(
                code="invalid_fence",
                message=f"{name} must be followed by a labelled fenced text block.",
                line=label_line,
                asset_id=asset_id,
                field=name,
            )
        )
        builder.failed = True
        return None, start_index

    fence_length = _opening_fence_length(lines[start_index])
    if fence_length is None:
        diagnostics.append(
            Diagnostic(
                code="invalid_fence",
                message=(
                    f"{name} must be followed by a fenced text block opened with "
                    "```text or a longer backtick fence."
                ),
                line=label_line,
                asset_id=asset_id,
                field=name,
            )
        )
        builder.failed = True
        return None, start_index

    content_lines: list[str] = []
    index = start_index + 1
    while index < len(lines):
        if _is_closing_fence(lines[index], fence_length):
            return "\n".join(content_lines), index + 1
        content_lines.append(lines[index])
        index += 1

    diagnostics.append(
        Diagnostic(
            code="unterminated_fence",
            message=f"{name} fenced text block is not closed.",
            line=start_index + 1,
            asset_id=asset_id,
            field=name,
        )
    )
    builder.failed = True
    return None, len(lines)


def _parse_scalar_field(
    name: str,
    value: str,
    lineno: int,
    builder: _AssetBuilder,
    diagnostics: list[Diagnostic],
) -> None:
    if name == "Title":
        builder.fields["Title"] = value
        return
    if name == "Kind":
        builder.fields["Kind"] = value
        return
    if name == "Mood":
        builder.fields["Mood"] = value
        return
    if name == "Groups":
        items = _split_list(value)
        if any(item == "" for item in items):
            _fail(builder, diagnostics, "invalid_group", "Groups contains an empty group ID.", lineno, "Groups")
            return
        builder.fields["Groups"] = tuple(items)
        return
    if name == "References":
        items = _split_list(value)
        if any(item == "" for item in items):
            _fail(builder, diagnostics, "invalid_reference", "References contains an empty asset ID.", lineno, "References")
            return
        failed = False
        for item in items:
            try:
                validate_asset_id(item)
            except ValidationFailed as exc:
                _fail(builder, diagnostics, "invalid_reference", str(exc), lineno, "References")
                failed = True
        if not failed:
            builder.fields["References"] = tuple(items)
        return
    if name == "Order":
        try:
            if not value.isascii() or not value.isdigit():
                raise ValueError
            order = int(value)
            if order <= 0:
                raise ValueError
        except ValueError:
            _fail(builder, diagnostics, "invalid_order", "Order must be a positive integer.", lineno, "Order")
            return
        builder.fields["Order"] = order
        return
    if name == "Generate":
        if value == "yes":
            builder.fields["Generate"] = True
        elif value == "no":
            builder.fields["Generate"] = False
        else:
            _fail(builder, diagnostics, "invalid_generate", "Generate must be 'yes' or 'no'.", lineno, "Generate")
        return
    if name == "Size":
        try:
            builder.fields["Size"] = parse_size(value)
        except ValidationFailed as exc:
            _fail(builder, diagnostics, "invalid_size", str(exc), lineno, "Size")
        return
    if name == "Source size":
        if value == "":
            builder.fields["Source size"] = None
            return
        try:
            builder.fields["Source size"] = parse_size(value)
        except ValidationFailed as exc:
            _fail(builder, diagnostics, "invalid_source_size", str(exc), lineno, "Source size")
        return
    if name == "Aspect":
        try:
            builder.fields["Aspect"] = parse_aspect(value)
        except ValidationFailed as exc:
            _fail(builder, diagnostics, "invalid_aspect", str(exc), lineno, "Aspect")
        return
    if name == "Alpha":
        try:
            builder.fields["Alpha"] = Alpha(value)
        except ValueError:
            _fail(builder, diagnostics, "invalid_alpha", "Alpha must be one of: opaque, transparent, either.", lineno, "Alpha")
        return
    if name == "Format":
        try:
            builder.fields["Format"] = ImageFormat(value)
        except ValueError:
            _fail(builder, diagnostics, "invalid_format", "Format must be one of: png, webp.", lineno, "Format")
        return
    if name == "Destination":
        try:
            builder.fields["Destination"] = validate_destination(value)
        except ValidationFailed as exc:
            _fail(builder, diagnostics, "invalid_destination", str(exc), lineno, "Destination")
        return
    raise AssertionError(f"unhandled known field {name!r}")


def _parse_field_line(
    lines: Sequence[str],
    index: int,
    builder: _AssetBuilder,
    diagnostics: list[Diagnostic],
) -> int:
    line = lines[index]
    lineno = index + 1
    next_index = index + 1

    if line[0].isspace():
        _fail(builder, diagnostics, "malformed_field", "field lines must not be indented.", lineno, None)
        return next_index
    if ":" not in line:
        _fail(builder, diagnostics, "malformed_field", "field lines must be written as 'Name: value'.", lineno, None)
        return next_index

    name, rest = line.split(":", 1)
    if name == "" or name != name.strip():
        _fail(builder, diagnostics, "malformed_field", "field name is malformed.", lineno, name or None)
        return next_index
    if rest != "" and not rest.startswith(" "):
        _fail(
            builder,
            diagnostics,
            "malformed_field",
            f"field {name!r} must use ': ' between the field name and value.",
            lineno,
            name,
        )
        return next_index

    value = rest[1:] if rest else ""

    if name.startswith("X-"):
        if _EXTENSION_NAME_RE.fullmatch(name) is None:
            _fail(
                builder,
                diagnostics,
                "invalid_extension",
                f"extension field name {name!r} must begin with 'X-' and contain no whitespace or colons.",
                lineno,
                name,
            )
            return next_index
        if name in builder.seen:
            _fail(builder, diagnostics, "duplicate_field", f"duplicate field {name!r}.", lineno, name)
            return next_index
        builder.encountered.add(name)
        builder.seen.add(name)
        builder.field_lines[name] = lineno
        builder.extensions[name] = value
        return next_index

    if name not in _KNOWN_FIELDS:
        _fail(builder, diagnostics, "unknown_field", f"unknown field {name!r}.", lineno, name)
        return next_index

    builder.encountered.add(name)

    if name in _BLOCK_FIELDS:
        if rest != "":
            _fail(
                builder,
                diagnostics,
                "malformed_field",
                f"{name} must be followed by a fenced text block with no inline value.",
                lineno,
                name,
            )
            if next_index < len(lines) and _opening_fence_length(lines[next_index]) is not None:
                _, next_index = _read_block(
                    lines, next_index, name, lineno, builder.asset_id, builder, diagnostics
                )
            return next_index

        if name == "Acceptance":
            if next_index < len(lines) and _opening_fence_length(lines[next_index]) is not None:
                content, next_index = _read_block(
                    lines, next_index, name, lineno, builder.asset_id, builder, diagnostics
                )
            else:
                content = ""
        else:
            content, next_index = _read_block(
                lines, next_index, name, lineno, builder.asset_id, builder, diagnostics
            )

        if name in builder.seen:
            _fail(builder, diagnostics, "duplicate_field", f"duplicate field {name!r}.", lineno, name)
            return next_index
        builder.seen.add(name)
        if content is not None:
            builder.fields[name] = content
            builder.field_lines[name] = lineno
        return next_index

    if name in builder.seen:
        _fail(builder, diagnostics, "duplicate_field", f"duplicate field {name!r}.", lineno, name)
        return next_index
    builder.seen.add(name)
    builder.field_lines[name] = lineno
    _parse_scalar_field(name, value, lineno, builder, diagnostics)
    return next_index


def _finalize_builder(
    builder: _AssetBuilder,
    diagnostics: list[Diagnostic],
) -> _Entry | None:
    for name in _REQUIRED_FIELDS:
        if name not in builder.encountered:
            diagnostics.append(
                Diagnostic(
                    code="missing_field",
                    message=f"required field {name!r} is missing.",
                    line=builder.header_line,
                    asset_id=builder.asset_id,
                    field=name,
                )
            )
            builder.failed = True

    if builder.failed:
        return None
    missing_values = [name for name in _REQUIRED_FIELDS if name not in builder.fields]
    if missing_values or builder.asset_id is None:
        return None

    size = builder.fields["Size"]
    aspect = builder.fields["Aspect"]
    assert isinstance(size, tuple) and isinstance(aspect, tuple)
    if size[0] * aspect[1] != size[1] * aspect[0]:
        diagnostics.append(
            Diagnostic(
                code="aspect_mismatch",
                message=(
                    f"aspect {aspect[0]}:{aspect[1]} does not agree with size "
                    f"{size[0]}x{size[1]}."
                ),
                line=builder.field_lines.get("Aspect", builder.header_line),
                asset_id=builder.asset_id,
                field="Aspect",
            )
        )
        builder.failed = True

    image_format = builder.fields["Format"]
    destination = builder.fields["Destination"]
    assert isinstance(image_format, ImageFormat)
    assert hasattr(destination, "suffix")
    expected_suffix = f".{image_format.value}"
    if destination.suffix != expected_suffix:
        diagnostics.append(
            Diagnostic(
                code="suffix_mismatch",
                message=(
                    f"destination {str(destination)!r} must end with "
                    f"{expected_suffix!r} to agree with format {image_format.value!r}."
                ),
                line=builder.field_lines.get("Destination", builder.header_line),
                asset_id=builder.asset_id,
                field="Destination",
            )
        )
        builder.failed = True

    if builder.failed:
        return None

    try:
        output = OutputSpec(
            size=size,
            aspect=aspect,
            alpha=builder.fields["Alpha"],
            format=image_format,
            destination=destination,
            source_size=builder.fields.get("Source size"),
        )
        asset = AssetDefinition(
            id=builder.asset_id,
            title=builder.fields["Title"],
            kind=builder.fields["Kind"],
            order=builder.fields["Order"],
            generate=builder.fields["Generate"],
            output=output,
            prompt=builder.fields["Prompt"],
            references=builder.fields.get("References", ()),
            groups=builder.fields.get("Groups", ()),
            mood=builder.fields.get("Mood"),
            acceptance=builder.fields.get("Acceptance"),
            extensions=builder.extensions,
        )
    except ValidationFailed as exc:
        diagnostics.append(
            Diagnostic(
                code="invalid_asset",
                message=str(exc),
                line=builder.header_line,
                asset_id=builder.asset_id,
                field=None,
            )
        )
        return None

    return _Entry(
        asset=asset,
        header_line=builder.header_line,
        field_lines=MappingProxyType(dict(builder.field_lines)),
    )


def parse_inventory(
    text: str,
    groups: Sequence[GroupDefinition] | None = None,
) -> InventoryParseResult:
    """Parse canonical inventory text and validate its assets.

    Syntactic and field-value errors produce located diagnostics and exclude the
    affected asset from ``assets``. Cross-asset findings (duplicate IDs,
    destinations, or orders; unknown references or groups; reference cycles)
    retain the constructed assets in ``assets``. ``groups=None`` defers
    group-existence checks, while a supplied sequence enforces them.
    """

    diagnostics: list[Diagnostic] = []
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

    if not lines or lines[0] != HEADER:
        diagnostics.append(
            Diagnostic(
                code="invalid_header",
                message=f"first line must be exactly {HEADER!r}.",
                line=1,
            )
        )
        start = 1 if lines and lines[0].startswith("#") else 0
    else:
        start = 1

    builders: list[_AssetBuilder] = []
    current: _AssetBuilder | None = None
    index = start
    while index < len(lines):
        line = lines[index]
        lineno = index + 1
        if line == "":
            index += 1
            continue
        if line.startswith("##"):
            current = _start_builder(line, lineno, diagnostics)
            builders.append(current)
            index += 1
            continue
        if line.startswith("#"):
            if current is not None:
                _fail(
                    current,
                    diagnostics,
                    "unexpected_line",
                    f"unexpected line inside an asset: {line!r}.",
                    lineno,
                    None,
                )
            else:
                diagnostics.append(
                    Diagnostic(
                        code="unexpected_line",
                        message=f"unexpected heading line: {line!r}.",
                        line=lineno,
                    )
                )
            index += 1
            continue
        if current is None:
            diagnostics.append(
                Diagnostic(
                    code="unexpected_line",
                    message=f"unexpected content outside an asset: {line!r}.",
                    line=lineno,
                )
            )
            index += 1
            continue
        index = _parse_field_line(lines, index, current, diagnostics)

    entries: list[_Entry] = []
    for builder in builders:
        entry = _finalize_builder(builder, diagnostics)
        if entry is not None:
            entries.append(entry)

    diagnostics.extend(_validate_entries(entries, groups))
    diagnostics.sort(
        key=lambda diagnostic: (
            diagnostic.line is None,
            diagnostic.line if diagnostic.line is not None else 0,
        )
    )
    return InventoryParseResult(
        assets=tuple(entry.asset for entry in entries),
        diagnostics=tuple(diagnostics),
    )


def _normalize_content(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


def _fence_for(content: str) -> str:
    longest = max(
        (len(match.group(0)) for match in _BACKTICK_RUN_RE.finditer(content)),
        default=0,
    )
    return "`" * max(3, longest + 1)


def _field_line(name: str, value: str) -> str:
    return f"{name}: {value}" if value else f"{name}:"


def _block_lines(label: str, content: str) -> list[str]:
    content = _normalize_content(content)
    fence = _fence_for(content)
    return [f"{label}:", f"{fence}text", *content.split("\n"), fence]


def write_inventory(assets: Sequence[AssetDefinition]) -> str:
    """Serialize assets to canonical UTF-8 inventory text with LF endings."""

    lines = [HEADER]
    for asset in assets:
        lines.append("")
        lines.append(f"## Asset {asset.id}")
        lines.append(_field_line("Title", asset.title))
        lines.append(_field_line("Kind", asset.kind))
        lines.append(_field_line("Groups", ", ".join(asset.groups)))
        lines.append(f"Order: {asset.order}")
        lines.append(f"Generate: {'yes' if asset.generate else 'no'}")
        lines.append(_field_line("References", ", ".join(asset.references)))
        lines.append(f"Size: {asset.output.size[0]}x{asset.output.size[1]}")
        if asset.output.source_size is not None:
            lines.append(
                f"Source size: {asset.output.source_size[0]}x{asset.output.source_size[1]}"
            )
        lines.append(f"Aspect: {asset.output.aspect[0]}:{asset.output.aspect[1]}")
        lines.append(f"Alpha: {asset.output.alpha.value}")
        lines.append(f"Format: {asset.output.format.value}")
        lines.append(f"Destination: {asset.output.destination}")
        if asset.mood is not None:
            lines.append(_field_line("Mood", asset.mood))
        for key, value in sorted(asset.extensions.items()):
            lines.append(_field_line(key, value))
        if asset.acceptance is not None:
            lines.extend(_block_lines("Acceptance", asset.acceptance))
        lines.extend(_block_lines("Prompt", asset.prompt))
    return "\n".join(lines) + "\n"
