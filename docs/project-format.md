# AssetGen Project Text Format

- **Status:** Version 1 authoring and interchange specification
- **Audience:** people and automated agents preparing asset definitions for AssetGen
- **Canonical example:** [`examples/minimal.assetgen-template/`](../examples/minimal.assetgen-template/)

AssetGen consumes plain UTF-8 text: `inventory.txt`, JSON, JSON Lines, and prompt
text. It does not require a database, pickle file, executable plugin, account, or
server. Upstream authors normally deliver **definitions only**; AssetGen creates
and manages generated images, attempts, approvals, and history afterward.

This document is the public contract for producing AssetGen-compatible input.
It describes the existing version-one formats; it does not introduce a new
syntax or require a migration.

## 1. Quick start

Validate and instantiate the complete example from a source checkout:

```bash
assetgen validate examples/minimal.assetgen-template
assetgen create examples/minimal.assetgen-template /tmp/Example.assetgen
assetgen gui
```

For a single authored inventory file:

```bash
assetgen validate inventory.txt
assetgen create inventory.txt MyGame.assetgen --name "My Game"
```

`validate` and `create` are headless operations. They do not open the desktop,
contact a provider, require an API key, or generate images. `create` writes a
fresh local project and releases its writer lock before returning.

## 2. Conformance language

- **MUST** and **MUST NOT** are requirements for a conforming producer.
- **SHOULD** and **SHOULD NOT** are interoperability or quality recommendations
  that may have a justified exception.
- **MAY** marks an optional feature.

Some requirements are intentionally stricter than what a compatibility reader
accepts. Producers MUST emit the canonical rules below rather than relying on
legacy leniency. Section 13 describes accepted compatibility variations.

A file that parses is not necessarily a good art specification. Dimensions,
alpha, references, prompts, and acceptance criteria still need human review.
AssetGen does not silently resize, crop, remove backgrounds, or repair prompts to
make a weak definition succeed.

## 3. Choose the delivery form

| Form | Use it when | Contents | Project creation behavior |
| --- | --- | --- | --- |
| Standalone inventory | The simplest paste/load handoff is enough. | One `inventory.txt` file. | AssetGen derives group definitions from asset membership in first-use order. |
| **Portable template** — preferred for file handoffs | Group names, aliases, descriptions, policies, or adapter declarations must travel with the inventory. | Exactly `template.json`, `project.json`, and `inventory.txt` in one directory. | AssetGen preserves portable definitions, assigns a fresh UUID, and creates an empty `original` set. |
| Native project | An existing AssetGen project is being inspected, backed up, or opened. | `.assetgen` directory with project state and media. | Application-managed; **not** an upstream authoring target. |

### 3.1 Standalone inventory

A standalone file is enough for the GUI's **New → LLM-authored inventory text**
flow and for `assetgen create FILE DESTINATION`.

Without a companion `project.json`, validation defers only group-existence
checks. Asset IDs, references, duplicates, cycles, dimensions, paths, fences,
and every other inventory rule are still enforced. Standalone creation derives
any referenced groups from the inventory. Use a template when group display
names, aliases, descriptions, or project policies matter.

### 3.2 Portable template handoff

The conventional directory suffix is `.assetgen-template`:

```text
MyGame.assetgen-template/
  template.json
  project.json
  inventory.txt
```

The directory MUST contain exactly these three regular files. Missing files,
extra files or directories, and symlinked member files are rejected. Do not add
README files, images, `sets/`, attempts, exports, history, caches, locks, or
credentials to the handoff. Put explanatory prose in the prompts, acceptance
blocks, or group descriptions, or deliver it outside the template directory.

A template is definitions-only. Instantiation MUST create a new project UUID and
an empty `original` set rather than preserving the template's placeholder UUID
or manufacturing production history.

### 3.3 Native project directory

AssetGen writes a portable project directory, conventionally ending in
`.assetgen`, with this general layout:

```text
Example.assetgen/
  project.json
  inventory.txt
  events.jsonl
  sets/
    original/
      set.json
      state.json
      integration.json              # optional
      prompts/                      # working prompt overrides
      attempts/                     # immutable generated/imported attempts
      exports/                      # approved project-managed images
  history/inventory/                # prior canonical inventory revisions
  .cache/thumbnails/                # disposable UI data
  .lock                             # local writer lock, not project content
```

Native JSON, JSON Lines, prompts, and media have integrity rules beyond this
authoring specification. Upstream producers MUST NOT synthesize these state
files. Create a native project with AssetGen, then let the application manage
its state. `inventory.txt` and working prompt text remain the supported direct
text-authoring surfaces.

## 4. Common text and JSON rules

- Files MUST be UTF-8. Do not emit a byte-order mark.
- Canonical output uses LF line endings and exactly one final newline.
- Inventory parsing accepts LF and CRLF, and canonical saving converts both to
  LF. A lone carriage return in inventory input is an error.
- JSON parsing rejects duplicate object keys and non-finite numbers (`NaN`,
  `Infinity`, `-Infinity`, and numbers that overflow to infinity).
- JSON object keys are strings. Canonical AssetGen JSON uses sorted keys,
  two-space indentation, unescaped Unicode where JSON permits it, and a final
  newline. Readers accept other valid JSON whitespace and key order.
- IDs, enum values, field names, destinations, and suffix matching are
  case-sensitive.
- Project-owned paths are relative POSIX paths. Absolute external target roots
  belong in machine-specific application settings, never in a portable handoff.
- Templates MUST NOT contain API keys, tokens, passwords, authorization data,
  hidden provider defaults, or absolute external-root values in their portable
  policy and adapter mappings.

## 5. `template.json`

The manifest identifies the template itself:

```json
{
  "format_version": 1,
  "name": "Example Game Assets"
}
```

| Field | Required | Rule |
| --- | --- | --- |
| `format_version` | Yes | Integer `1`. Boolean values and other versions are invalid. |
| `name` | Yes | Non-empty display name with no control characters. |

No other manifest fields are accepted in version 1.

## 6. `project.json`

A complete version-one native or template project configuration has the
following shape. This is the native `ProjectConfig` schema, not merely a list of
inventory groups:

```json
{
  "active_set": "original",
  "export_adapters": {},
  "format_version": 1,
  "groups": [
    {
      "aliases": [],
      "description": "Shared character reference and sprite assets.",
      "display_name": "Character",
      "id": "character"
    }
  ],
  "name": "Example Game Assets",
  "project_uuid": "00000000-0000-0000-0000-000000000000",
  "reference_count_policy": {},
  "validation_capabilities": {}
}
```

### 6.1 Top-level fields

| Field | Required | Rule |
| --- | --- | --- |
| `format_version` | Yes | Integer `1`. |
| `project_uuid` | Yes | Canonical lowercase UUID string. Canonical templates use the all-zero placeholder above. Instantiation ignores it and assigns a fresh UUID. |
| `name` | Yes | Non-empty project display name without control characters. |
| `active_set` | Yes | Set ID beginning with an ASCII letter or digit and otherwise containing only letters, digits, `.`, `_`, or `-`. Canonical templates use `original`; instantiation always creates `original`. |
| `groups` | Yes | Array of group objects, possibly empty. Group IDs are unique. Membership is stored on inventory assets, not duplicated here. |
| `reference_count_policy` | No | JSON object containing portable declarative policy values. Defaults to `{}`. |
| `validation_capabilities` | No | JSON object containing portable declarative validator capabilities. Defaults to `{}`. |
| `export_adapters` | No | JSON object containing portable adapter declarations and options. Defaults to `{}`. |

Native `ProjectConfig` readers reject unknown top-level fields. The three
optional mappings may contain nested JSON objects, arrays, strings, finite
numbers, booleans, and null. They are data, not executable plugins. Keep adapter
configuration limited to portable values such as an adapter type, logical target
name, repository-identifying relative hints, and nonsecret options.

For compatibility, template instantiation accepts any valid canonical UUID and
syntactically valid active-set ID, then replaces both according to the new
project rules. New producers MUST use the all-zero UUID and `original` as shown.

### 6.2 Group objects

| Field | Required | Rule |
| --- | --- | --- |
| `id` | Yes | Non-empty group ID. Use the same membership-safe form as `Groups`: no whitespace or comma. Hierarchical IDs such as `character/nika` are recommended. |
| `display_name` | Yes | Non-empty human-readable name. |
| `aliases` | No | Array of strings used as alternate group names. Defaults to `[]`. |
| `description` | No | Human-readable description. Defaults to `""`. |

Unknown group fields are invalid. Every group referenced by an inventory asset
MUST have a definition here when the inventory is part of a complete template or
native project. Unused definitions are allowed.

## 7. `inventory.txt`

### 7.1 Minimal complete document

````text
# AssetGen Inventory 1

## Asset ICON-SETTINGS
Title: Settings icon
Kind: icon
Groups:
Order: 10
Generate: yes
References:
Size: 256x256
Aspect: 1:1
Alpha: transparent
Format: png
Destination: assets/ui/settings.png
Acceptance:
```text
The gear is centered, fully visible, readable at 32x32 pixels, and has real transparency.
```
Prompt:
```text
Create one original settings icon as a simple mechanical gear with eight teeth.
Use a centered, symmetrical design with a clear circular opening and restrained
gray metal shading. Keep the entire gear inside the frame with transparent
padding on every side. Do not include text, a border, a background tile, shadows
outside the gear, or any additional symbol.
```
````

The complete two-asset example linked at the top also demonstrates groups,
references, source size, mood, and an `X-` extension field.

### 7.2 Document structure

- The first line MUST be exactly `# AssetGen Inventory 1`.
- Each asset begins with `## Asset <ID>`.
- Asset IDs are unique and match `[A-Za-z0-9][A-Za-z0-9._-]*` as a whole string.
  Choose stable IDs before generation; later production history can restrict
  renaming or deletion.
- Only empty lines may appear between the document header, asset headings, and
  fields. Comments and free-form Markdown outside fenced blocks are invalid.
- Scalar fields use `Name: value`; an empty scalar uses `Name:` with no trailing
  space. Field names are case-sensitive, unindented, and followed immediately by
  the colon.
- Each field MAY appear at most once per asset. Fields MAY arrive in any order;
  canonical output uses the order in Section 9.
- Required fields are `Title`, `Kind`, `Order`, `Generate`, `Size`, `Aspect`,
  `Alpha`, `Format`, `Destination`, and `Prompt`.
- Optional fields are `Groups`, `References`, `Source size`, `Mood`,
  `Acceptance`, and valid `X-` extension fields. Unknown ordinary fields are
  errors.
- Canonical writing preserves the sequence of asset records; it does not sort
  assets by `Order`. Authors SHOULD nevertheless write assets in ascending
  `Order` and place reference dependencies before their dependents for humans.

### 7.3 Field rules

| Field | Required | Validation and meaning |
| --- | --- | --- |
| `Title` | Yes | Non-empty, non-whitespace, single-line display title. |
| `Kind` | Yes | Non-empty, non-whitespace, single-line project-defined kind such as `reference`, `sprite`, or `icon`. Version 1 does not impose a closed vocabulary. |
| `Groups` | No | Comma-separated group IDs. Surrounding list-item whitespace is trimmed. Each ID is non-empty and contains no whitespace or comma. Complete projects require every ID to exist in `project.json`. Empty or omitted means no groups. |
| `Order` | Yes | Unique positive unsigned decimal integer. Values such as `10`, `20`, and `30` leave insertion room and are recommended. `0`, signs, decimals, and non-ASCII digits are invalid. |
| `Generate` | Yes | Exactly `yes` or `no`. `no` keeps the definition inspectable but excludes it from generation and next-suggested generation. |
| `References` | No | Comma-separated asset IDs. Every ID MUST exist and the graph MUST be acyclic. Empty or omitted means no references. Generation attaches approved reference images when available and warns about missing approvals. |
| `Size` | Yes | `<width>x<height>` with positive ASCII decimal integers. This is the nominal runtime target, not permission for silent resizing or cropping. |
| `Source size` | No | Preferred generation source size in the same positive `<width>x<height>` form. Empty or omitted means use `Size`. It SHOULD have the same aspect as `Size`. Generation preflight caps the requested long edge at 1920 pixels; actual provider output still requires inspection. |
| `Aspect` | Yes | Positive integer ratio `<width>:<height>`, such as `16:9` or `24:5`. It MUST agree exactly with `Size` by cross-multiplication. It need not be reduced; `2:2` is valid for a square size. |
| `Alpha` | Yes | Exactly `opaque`, `transparent`, or `either`. Transparency is a requirement to inspect, not an automatic background-removal operation. |
| `Format` | Yes | Runtime output format, exactly `png` or `webp`. Provider masters may also be JPEG; approved export preserves decoded pixels during supported lossless conversion. |
| `Destination` | Yes | Unique, safe, case-sensitive relative POSIX path for runtime export. The suffix MUST exactly match `Format`: `.png` or `.webp` in lowercase. |
| `Mood` | No | Optional single-line style summary. It does not replace any requirement in the self-contained prompt. Empty is allowed and canonicalized as `Mood:`. |
| `Acceptance` | No | Optional human-review criteria as a labelled fenced text block. A bare empty `Acceptance:` is also accepted. Objective, observable criteria are recommended. |
| `Prompt` | Yes | Non-empty, non-whitespace labelled fenced text block containing the complete generation prompt. |

`Groups` and `References` are written with comma-space separators. Repeated
list items are not useful and SHOULD be avoided.

A `Destination` MUST NOT contain:

- an absolute root or drive prefix;
- a backslash;
- an empty path component;
- a `.` or `..` component;
- an ASCII control character; or
- a suffix that disagrees with `Format`.

AssetGen rejects these paths rather than normalizing them. For example,
`assets/ui/icon.png` is valid, while `/tmp/icon.png`, `assets\\icon.png`,
`assets/../icon.png`, and `assets/icon.PNG` are not valid version-one canonical
inputs.

### 7.4 Extension fields

Extension fields allow upstream provenance or project-specific metadata without
changing the core schema:

```text
X-owner: environment-team
X-source-ticket: ART-142
```

- Names MUST begin with uppercase `X-` and contain no whitespace or colon after
  that prefix.
- Values are single-line text and MAY be empty.
- The core application ignores but preserves extensions with their asset.
- Canonical output sorts extension fields by name and places them after `Mood`
  and before `Acceptance`.

Use a distinctive prefix for organization-specific fields. Do not hide prompts,
credentials, absolute paths, or executable instructions in extensions.

### 7.5 Fenced `Prompt` and `Acceptance` blocks

A non-empty block has this exact structure:

````text
Prompt:
```text
First line of the prompt.

  Indented and otherwise Markdown-like content is preserved.
```
````

- The label is exactly `Prompt:` or `Acceptance:` with no inline value.
- The immediately following line opens three or more backticks followed
  directly by the lowercase info string `text`, for example ```` ```text ````.
- A closing line contains only backticks and is at least as long as the opening
  fence. Tilde fences are not supported.
- Content may contain blank lines, indentation, Unicode, and inline backticks.
  If content contains a run that could close the fence, use a longer outer
  fence. The canonical writer chooses a fence longer than every backtick run in
  the content, with a minimum of three.
- Content is preserved exactly except for document-level CRLF normalization and
  the single newline that delimits the closing fence. A trailing content newline
  is preserved when present.
- A missing opener, inline value, or unterminated block is an error. `Prompt`
  must contain non-whitespace text. A bare empty `Acceptance:` is allowed; when
  canonicalized, a present acceptance value is written as a fenced block.

## 8. Canonical inventory serialization

The canonical writer emits deterministic UTF-8 text:

1. `# AssetGen Inventory 1`, then one blank line before each asset in its
   existing sequence.
2. Fields in this exact order: `Title`, `Kind`, `Groups`, `Order`, `Generate`,
   `References`, `Size`, `Source size` when present, `Aspect`, `Alpha`, `Format`,
   `Destination`, `Mood` when present, sorted `X-` extensions, `Acceptance` when
   present, and `Prompt`.
3. `Groups` and `References` are always written, including as `Groups:` and
   `References:` when empty.
4. `Source size` is omitted when absent. A present `Mood` is emitted even when
   empty. `Prompt` and a present `Acceptance` are always fenced.
5. Empty scalar values have no trailing space. Output has LF endings, no
   trailing blank lines, and exactly one final newline.

An inventory with no assets is exactly:

```text
# AssetGen Inventory 1
```

Input field order and LF/CRLF choice need not already be canonical. Creation or
an explicit canonical save produces the stable representation above.

## 9. Validation and diagnostics

### 9.1 CLI behavior

```bash
assetgen validate PATH
```

| Input | What is checked |
| --- | --- |
| Standalone inventory file | The complete inventory grammar and cross-asset rules. A sibling `project.json`, when present, also supplies group definitions. Otherwise group-existence checking is explicitly reported as deferred. |
| Template directory containing `template.json` | Exact three-file package shape, strict manifest and native project config, portable policy values, and the inventory against those groups. |
| Generic/native project directory | `inventory.txt` plus group definitions loaded from `project.json`. This mode does not prove the integrity of every native set, event, attempt, approval, or media file. |

Exit codes are:

| Code | Meaning |
| --- | --- |
| `0` | The requested input is valid for the checks above. |
| `1` | Inventory diagnostics were reported. |
| `2` | The input could not be read, UTF-8/JSON/package/native project metadata was invalid, or another read/package error occurred. |

Validation is read-only. It does not create a project, acquire a writer lock,
write settings, contact a provider, or use an API key.

A located diagnostic has this general form:

```text
line 7 asset A-1 field Order: [invalid_order] Order must be a positive integer.
```

### 9.2 Inventory diagnostic codes

| Code | Meaning |
| --- | --- |
| `invalid_header` | The first line is not exactly `# AssetGen Inventory 1`. |
| `invalid_line_ending` | A lone carriage return appears outside CRLF endings. |
| `invalid_asset_header` | A `##` heading is not `## Asset <ID>`. |
| `invalid_asset_id` | The asset ID is missing or violates ID syntax. |
| `malformed_field` | A field is indented, lacks a colon, uses the wrong separator, or gives a block field an inline value. |
| `unexpected_line` | Content appears outside an asset or a stray heading appears inside one. |
| `duplicate_field` | A field occurs more than once in one asset. |
| `unknown_field` | A field is neither defined nor an `X-` extension. |
| `invalid_extension` | An extension name or value violates the `X-` rules. |
| `missing_field` | A required field is absent. |
| `invalid_title`, `invalid_kind` | A required single-line text field is empty or multiline. |
| `invalid_prompt` | The required prompt is empty or whitespace-only. |
| `invalid_mood` | Mood contains a line break. |
| `invalid_group`, `invalid_reference` | A comma-separated list contains an invalid or empty item. |
| `unknown_reference` | A reference does not name an existing asset. |
| `reference_cycle` | Asset references form a directed cycle. |
| `unknown_group` | An asset group is absent from supplied group definitions. |
| `invalid_order` | Order is not a positive unsigned decimal integer. |
| `duplicate_order` | Two assets share an Order value. |
| `invalid_generate` | Generate is not `yes` or `no`. |
| `invalid_size`, `invalid_source_size` | A size is not positive `<width>x<height>` decimal integers. |
| `invalid_aspect`, `aspect_mismatch` | Aspect is malformed or does not agree with Size. |
| `invalid_alpha`, `invalid_format` | An enum value is outside the documented set. |
| `invalid_destination`, `suffix_mismatch` | A destination is unsafe or its suffix disagrees with Format. |
| `duplicate_asset_id`, `duplicate_destination` | Asset IDs or destinations are not unique. |
| `invalid_fence`, `unterminated_fence` | A labelled block lacks a valid opening or closing fence. |
| `invalid_asset` | A constructed asset fails a final domain invariant. |

Syntax, missing-field, type, and fence errors that prevent constructing an asset
exclude that asset from the parsed asset tuple. Cross-asset diagnostics retain
constructible assets so tools can display and repair them. Any diagnostic makes
CLI validation fail; there is no warning-only success in the inventory codec.

## 10. Creating a project

### 10.1 Headless CLI

```bash
# Preferred complete handoff.
assetgen validate MyGame.assetgen-template
assetgen create MyGame.assetgen-template MyGame.assetgen

# Standalone inventory with an explicit display name.
assetgen validate inventory.txt
assetgen create inventory.txt MyGame.assetgen --name "My Game"
```

`SOURCE` is an inventory file or a template directory. `DESTINATION` must be a
new or empty directory. AssetGen refuses a non-empty destination without
altering its contents.

- Without `--name`, template creation uses the manifest name and inventory
  creation uses the destination folder stem.
- Both forms create a fresh UUID and an empty `original` set.
- Template creation preserves portable groups, policies, and adapter
  declarations.
- Standalone creation derives group IDs and display names from asset membership
  in first-use order.
- Inventory syntax diagnostics return exit `1` before destination creation.
  Read, package, metadata, name, or occupied-destination failures return `2`.
- Success returns `0`, prints the created project path and asset count, and
  closes the project writer lock.

No attempts, approvals, exports, working prompts, review assignments, or
provider credentials are invented by either creation path.

### 10.2 Desktop GUI

For standalone text, choose **New → LLM-authored inventory text**, paste or load
the complete document, select **Validate and preview**, correct every error,
and then create the project.

For a reusable template, place the `.assetgen-template` directory in the
`templates/` directory beside AssetGen's `settings.json`, choose **New →
Template**, select it, and choose the new project name and destination. The CLI
is simpler for a one-off template path because it does not require copying the
template into the user template directory.

The Inventory workspace's **Copy format help** action exposes this
specification when the full documentation is available, with a concise fallback
otherwise.

## 11. Authoring recommendations

These recommendations improve downstream results without changing validation:

1. Use stable, readable asset IDs and order values spaced by 10 or 100.
2. Give each prompt complete visual requirements: subject, identity, clothing,
   pose, composition, framing, style, palette, background/alpha, exclusions,
   and any text that must or must not appear. Do not rely on “as above” or an
   unavailable conversation.
3. Use `References` for identity or style dependencies, and make the prompt
   meaningful even before a reviewer opens the referenced image.
4. Write acceptance criteria that another person can check visually. Include
   required views, identity consistency, framing, dimensions when relevant,
   and real alpha requirements.
5. Keep `Mood` short; put all binding requirements in `Prompt` and `Acceptance`.
6. Choose `Generate: no` deliberately for definitions that should not enter the
   generation queue.
7. Do not assume generation will exactly hit `Size` or `Source size`, produce
   clean alpha, or remove unwanted content automatically.
8. Keep destinations lowercase, relative, unique, and stable. Do not embed a
   username, checkout location, drive letter, or machine-specific root.
9. Use `X-` fields for upstream provenance rather than inventing ordinary field
   names or adding comments around the inventory.
10. Do not wrap the entire inventory in a Markdown fence and do not add prose
    before or after it. Deliver the file contents themselves.

## 12. Delivery checklist

A human or delivering agent SHOULD complete every applicable item before
handoff:

- [ ] Use `# AssetGen Inventory 1` and native/template `format_version: 1`.
- [ ] Deliver either one standalone `inventory.txt` or exactly the three
      template files; do not manufacture native project state.
- [ ] Define every referenced asset and group, keep references acyclic, and keep
      asset IDs, orders, and destinations unique.
- [ ] Check that every `Aspect` agrees with `Size` and every destination suffix
      agrees with `Format`.
- [ ] Make every prompt self-contained and every acceptance block reviewable.
- [ ] Remove credentials, hidden provider configuration, absolute external
      roots, local usernames, and unrelated files.
- [ ] Run `assetgen validate PATH` and fix all diagnostics; do not claim success
      from inspection alone.
- [ ] When possible, run `assetgen create SOURCE TEMP-DESTINATION`, reopen the
      result, and confirm the expected assets/groups with empty production
      state. Remove the temporary project only through an explicit, safe local
      cleanup decision.
- [ ] Deliver the actual file or template directory and tell the recipient the
      exact validation/creation commands.

## 13. Compatibility notes

Version-one readers accept several variations that new producers should not
emit:

- Inventory fields may arrive in any order; optional fields may be omitted;
  CRLF input and longer backtick fences are accepted.
- `Groups`, `References`, `Source size`, `Mood`, and `Acceptance` have documented
  empty/omitted behavior. Canonical output can therefore differ from valid
  input bytes without changing asset meaning.
- Standalone CLI validation can load legacy group-only companion JSON. It
  accepts `groups` or `group_definitions`, a group list or object keyed by ID,
  and `display_name`, `displayName`, or `name` for the display name. These
  compatibility shapes are **not** complete native `ProjectConfig` documents.
  New template/native producers MUST use `project_uuid`, `name`, `active_set`,
  and a `groups` list as specified in Section 6.
- A sibling `project.json` used by standalone validation supplies groups only.
  The GUI and standalone creation flow derive groups from inventory membership;
  use a complete template to preserve richer group and policy definitions.
- Template instantiation tolerates a non-placeholder but valid UUID and a
  different syntactically valid active-set ID, then replaces them with a fresh
  UUID and `original`. Canonical producers use the all-zero UUID and `original`.
- Generated provider masters may be JPEG even though runtime inventory `Format`
  is restricted to `png` or `webp`.

Future format changes require an explicit new inventory or native
`format_version`; producers MUST NOT invent version `2` fields while continuing
to label input as version `1`.

## 14. Python integration

The inventory codec is Qt-independent and can be used directly by Python tools:

```python
from assetgen.formats import parse_inventory, write_inventory

result = parse_inventory(text, groups=None)
if result.diagnostics:
    for diagnostic in result.diagnostics:
        print(diagnostic.line, diagnostic.code, diagnostic.message)
else:
    canonical_text = write_inventory(result.assets)
```

Passing `groups=None` defers group-existence checks. Passing a sequence,
including an empty sequence, enforces it. `validate_inventory(assets,
groups=None)` applies per-asset and cross-asset rules to already constructed
`AssetDefinition` values. For whole-template validation and fresh native project
creation, prefer `TemplateService.load`, `TemplateService.instantiate`, or the
CLI rather than reproducing package and storage rules in another tool.
