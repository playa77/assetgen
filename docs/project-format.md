# AssetGen Project Text Format

AssetGen project metadata is UTF-8 plain text only: canonical `inventory.txt`,
JSON, JSON Lines, and prompt text. No metadata requires SQLite, pickle, a
proprietary database, or an executable serialization format.

This document specifies the version-one canonical inventory format from the
AssetGen design, section 10.3. The syntax is deliberately close to a structured
Markdown document so an LLM can produce it without escaping a long prompt into
JSON. It is not free-form Markdown; only the documented constructs are accepted.

## Canonical inventory document

`inventory.txt` is a UTF-8 text document with this fixed structure:

````text
# AssetGen Inventory 1

## Asset REF-PC
Title: Protagonist identity reference sheet
Kind: reference
Groups: character/protagonist
Order: 10
Generate: yes
References:
Size: 2048x2048
Source size: 2048x2048
Aspect: 1:1
Alpha: opaque
Format: png
Destination: assets/references/REF-PC.png
Mood: Grounded, restrained, and visually consistent with the project style.
Acceptance:
```text
The three requested views are present, identity details agree, and the lower-right space is empty.
```
Prompt:
```text
Create the complete protagonist identity reference sheet…
```

## Asset CH-NI-neutral
Title: Nika Voss — neutral sprite
Kind: sprite
Groups: character/nika
Order: 20
Generate: yes
References: REF-PC
Size: 1200x1600
Aspect: 3:4
Alpha: transparent
Format: png
Destination: game/images/characters/CH-NI-neutral.png
Mood: Grounded and restrained.
Acceptance:
```text
The figure, clothing, expression, framing, and real alpha meet the project requirements.
```
Prompt:
```text
Create Nika Voss's neutral character sprite…
```
````

### Document rules

- The first line is exactly `# AssetGen Inventory 1` for format version one.
- Each asset begins with `## Asset <ID>`. IDs are unique, case-sensitive, begin
  with an ASCII letter or digit, and otherwise contain only letters, digits,
  `.`, `_`, and `-`.
- Only empty lines may appear between the header, assets, and fields. Fenced
  text blocks are the only place where arbitrary lines, blank lines, indentation,
  and Markdown-like content are preserved.
- Field lines are `Name: value` (a single space separates the name from a
  non-empty value) or `Name:` for an empty value. Field names are
  case-sensitive and must not be indented or preceded by other content.
- Required fields are `Title`, `Kind`, `Order`, `Generate`, `Size`, `Aspect`,
  `Alpha`, `Format`, `Destination`, and `Prompt`. `Source size`, `References`,
  `Groups`, `Mood`, and `Acceptance` may be empty or omitted.
- A field may appear at most once per asset. Fields may be written in any order
  on input; the canonical writer always emits the stable order shown above.
- Unknown field names are validation errors unless their names begin `X-`.
- The document is UTF-8. Parsing accepts both LF and CRLF line endings and
  converts them to LF on the first canonical save; a lone carriage return is an
  error. The canonical writer always emits LF endings and exactly one final
  newline.

### Field rules

| Field | Required | Rule |
| --- | --- | --- |
| `Title` | Yes | Non-empty single-line text. |
| `Kind` | Yes | Non-empty single-line text. |
| `Groups` | No | Comma-separated group IDs, for example `character/nika, character/protagonist`. Each group ID is non-empty and contains no whitespace or comma. Group definitions live in `project.json`; membership is derived from assets. |
| `Order` | Yes | Unique positive decimal integer. The structured editor spaces values when reordering so new assets can be inserted easily. |
| `Generate` | Yes | Exactly `yes` or `no`. |
| `References` | No | Comma-separated asset IDs. Every reference must name an existing asset, and references must form an acyclic graph. |
| `Size` | Yes | `<width>x<height>` with positive decimal integers. This is the nominal/runtime target. |
| `Source size` | No | `<width>x<height>` with positive decimal integers. This is the preferred generation source size. May be empty or omitted. |
| `Aspect` | Yes | Positive integer ratio `<width>:<height>` such as `16:9` or `24:5`. It must agree exactly with `Size` by cross-multiplication; a separate nonstandard generation aspect is never hidden by rounding. |
| `Alpha` | Yes | Exactly `opaque`, `transparent`, or `either`. |
| `Format` | Yes | Version-one runtime formats are exactly `png` or `webp`. Generated masters may also be JPEG when the provider returns it; their decoded pixels are preserved during export. |
| `Destination` | Yes | A relative POSIX path without a drive, absolute root, empty component, `.` or `..` component, backslash, or control characters. Paths are case-sensitive and never normalized. Its suffix must agree with `Format` (`png` ends `.png`, `webp` ends `.webp`, matching case), and destinations are unique. |
| `Mood` | No | A single-line optional summary. The complete prompt remains self-contained; mood never replaces prompt requirements. May be empty or omitted. |
| `Acceptance` | No | A labelled fenced text block, for example `Acceptance:` followed by a ` ```text ` fence. May be empty or omitted. |
| `Prompt` | Yes | A labelled fenced text block, for example `Prompt:` followed by a ` ```text ` fence. Must not be empty. |

`References` and `Groups` values are trimmed around commas when parsed and are
written with `", "` separators. `Title`, `Kind`, `Mood`, and `X-` extension
values are single-line text and may not contain line breaks.

### Fenced text blocks

`Acceptance` and `Prompt` use labelled fenced text blocks:

````text
Prompt:
````text
line one

  line two with unicode — and ``` inline
````
````

- The field label line is exactly `Prompt:` (or `Acceptance:`) with no inline
  value. The next line opens a backtick fence whose info string is `text`:
  three or more backticks followed by `text`.
- A closing fence is a line consisting only of backticks and at least as many
  backticks as the opening fence.
- The parser preserves block content exactly apart from the single newline that
  delimits the closing fence and the document-level LF/CRLF normalization.
- The canonical writer chooses a fence longer than any backtick run in the
  content (at minimum three backticks). For example, content containing
  ```` ``` ```` runs is written inside a four-backtick fence.
- An unterminated block, a missing fence, or an inline value on the label line
  is a validation error.

### Extension fields

- Extension field names begin `X-` and contain no whitespace or colons, for
  example `X-owner: art`.
- Extension values are single-line text and are preserved with their asset.
- The core application ignores extension fields. The canonical writer emits
  them in sorted name order after `Mood` and before `Acceptance`.

### Canonical serialization

The writer emits deterministic UTF-8 text:

1. `# AssetGen Inventory 1`, then one blank line before each asset.
2. For each asset, fields in this exact order:
   `Title`, `Kind`, `Groups`, `Order`, `Generate`, `References`, `Size`,
   `Source size` (omitted when absent), `Aspect`, `Alpha`, `Format`,
   `Destination`, `Mood` (omitted when absent), sorted `X-` extensions,
   `Acceptance` (omitted when absent), `Prompt`.
3. `Groups` and `References` are always written; empty values are written as
   `Groups:` and `References:` with no trailing space.
4. `Prompt` and a present `Acceptance` are always written as labelled fenced
   blocks with the `text` info string.
5. Empty scalar values are written without trailing whitespace (`Mood:` rather
   than `Mood: `). A final newline ends the document, and there are no carriage
   returns or trailing blank lines.

An inventory with no assets is exactly:

```text
# AssetGen Inventory 1
```

## Validation and diagnostics

`parse_inventory(text, groups=None) -> InventoryParseResult` returns a tuple of
parsed assets and a tuple of `Diagnostic(code, message, line, asset_id, field)`
records. Located diagnostics carry the 1-based source line, the asset ID where
known, and the specification field name where the finding applies.

- `groups=None` defers group-existence checks. A supplied sequence, including an
  empty sequence, enforces that every asset group ID is defined.
- Syntax, missing-field, type, or fence errors that prevent constructing a
  well-formed domain record exclude the affected asset from the parsed assets
  tuple. Once a record can be constructed, subsequent per-asset field rules
  (such as empty `Title`, `Kind`, or `Prompt`) and cross-asset findings
  (duplicate asset IDs, orders, or destinations; unknown references or groups;
  reference cycles) keep the constructed assets in the result so tools can
  display and repair them.
- `validate_inventory(assets, groups=None)` applies the same per-asset and
  cross-asset rules to already-constructed `AssetDefinition` values and returns
  diagnostics without line numbers.
- `write_inventory(assets)` serializes assets to the canonical form described
  above.

Diagnostic codes used by the codec:

| Code | Meaning |
| --- | --- |
| `invalid_header` | The first line is not exactly `# AssetGen Inventory 1`. |
| `invalid_line_ending` | A lone carriage return appears outside CRLF endings. |
| `invalid_asset_header` | A `##` heading is not of the form `## Asset <ID>`. |
| `invalid_asset_id` | The asset ID violates ID syntax or is missing. |
| `malformed_field` | A field line is indented, lacks a colon, uses the wrong separator, or puts an inline value on a block label. |
| `unexpected_line` | Content appears outside an asset or a stray heading appears inside one. |
| `duplicate_field` | A field appears more than once in one asset. |
| `unknown_field` | A field name is not defined and does not begin `X-`. |
| `invalid_extension` | An extension field name or value violates the `X-` rules. |
| `missing_field` | A required field is absent. |
| `invalid_title`, `invalid_kind` | A required single-line text field is empty or multiline. |
| `invalid_prompt` | The required prompt is empty. |
| `invalid_mood` | Mood contains a line break. |
| `invalid_group`, `invalid_reference` | A comma-separated list contains an invalid or empty item. |
| `unknown_reference` | A reference does not name an existing asset. |
| `reference_cycle` | Asset references form a directed cycle. |
| `unknown_group` | A group is not defined in the supplied group definitions. |
| `invalid_order` | Order is not a positive decimal integer without a sign. |
| `duplicate_order` | Two assets share an Order value. |
| `invalid_generate` | Generate is not `yes` or `no`. |
| `invalid_size`, `invalid_source_size` | A size is not positive `<width>x<height>` decimal integers. |
| `invalid_aspect`, `aspect_mismatch` | An aspect is malformed or does not agree with Size. |
| `invalid_alpha`, `invalid_format` | An enum value is not one of the documented values. |
| `invalid_destination`, `suffix_mismatch` | A destination is unsafe or its suffix disagrees with Format. |
| `duplicate_asset_id`, `duplicate_destination` | Asset IDs or destinations are not unique. |
| `invalid_fence`, `unterminated_fence` | A labelled block is missing a valid opening fence or has no closing fence. |
| `invalid_asset` | A constructed asset failed a final domain invariant check. |

## Project group definitions and the validator CLI

`project.json` carries a `format_version`, UUID, display name, active set, group
definitions, reference-count policy, optional validation capabilities, and
optional export-adapter configuration. Adapter configuration contains only
portable values such as adapter type, logical target name, repository-identifying
hints, and options; it contains no API key, hidden model default, or absolute
external path.

Group definitions are portable objects with an `id`, `display_name`, optional
`aliases`, and optional `description`:

```json
{
  "format_version": 1,
  "groups": [
    {
      "id": "character/nika",
      "display_name": "Nika",
      "aliases": ["Nika Voss", "NIKA"],
      "description": "Protagonist character assets."
    }
  ]
}
```

`assetgen validate PATH` validates an inventory file or a project directory:

- A project directory uses its `inventory.txt` and, when present, supplies group
  definitions from its `project.json`.
- A standalone inventory file uses a sibling `project.json` when present. When
  no project file is found, group-existence validation is deferred and the CLI
  reports that fact; references, duplicates, cycles, and all other inventory
  rules are still enforced.
- Exit code `0` means valid, `1` means validation diagnostics were reported, and
  `2` means an I/O or project-file read error.
