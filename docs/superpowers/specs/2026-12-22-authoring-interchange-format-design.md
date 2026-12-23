# AssetGen Authoring and Interchange Format Design

## Intent

Make AssetGen a practical downstream target for people and delivering agents that
need to hand off game-art definitions. The public contract must explain exactly
what to deliver, how to validate it, and how to turn it into a project without
requiring the desktop UI or knowledge of AssetGen's internal state files.

## Goals

- Preserve `# AssetGen Inventory 1` and native `format_version: 1` compatibility.
- Define a small, stable authoring surface for both humans and automated agents.
- Make the existing three-file `.assetgen-template` directory the preferred
  portable handoff when groups and project policies matter.
- Keep standalone `inventory.txt` as the shortest path for paste/load workflows.
- Provide a complete copy-ready example and exact CLI commands for validation
  and headless project creation.
- Include the specification and example in source distributions and installed
  documentation, and retain the specification in frozen executables.
- Make repository, documentation, release, and issue URLs discoverable in Python
  package metadata.

## Non-goals and anti-goals

- Do not introduce Inventory 2, YAML, a second project model, or a database.
- Do not require generators to create native sets, attempts, approvals, events,
  history, media, locks, or cache files.
- Do not silently normalize unsafe paths, malformed identifiers, unknown fields,
  duplicate JSON keys, or non-finite JSON numbers.
- Do not copy credentials, machine-specific absolute roots, or production history
  from a handoff into a new project.
- Do not change the application version, tag, commit, publish, or release assets
  as part of this work.

## Current state and compatibility constraints

The inventory parser is already strict and deterministic. It accepts any field
order and LF/CRLF input, emits a stable field order, preserves fenced prompt and
acceptance content, supports `X-` extensions, and reports line-level diagnostics.
The GUI creates a project from standalone inventory text and derives missing
group definitions in first-use order.

The existing template service already defines the appropriate portable package:
`template.json`, `project.json`, and `inventory.txt`, with no production data.
Its validation logic is currently available only as part of instantiation, and
the CLI treats a template like a generic directory instead of checking its
manifest and complete native project configuration.

The CLI also accepts legacy group-only `project.json` shapes while finding
inventory groups. That behavior remains for standalone validation compatibility,
but the public specification will distinguish those files from complete native
`ProjectConfig` JSON. New authors will use the exact native keys `project_uuid`,
`name`, and `active_set`, not the legacy test aliases.

## Approaches

1. **Documentation only.** Rewrite the format document and add an example. This
   is small, but validation would still ignore important template errors and
   headless users could not instantiate a handoff.
2. **Version 1 handoff plus first-class CLI support (selected).** Reuse the
   current inventory and template formats, expose their validation and creation
   workflows through the CLI, and distribute an executable example and the
   specification. This meets the interoperability goal without a migration.
3. **New interchange syntax or native-project generation.** Rejected: it would
   split the ecosystem or make upstream tools reproduce application-managed
   state and integrity rules.

## Design

### Delivery forms

The public specification defines two authoring forms and one application-owned
form:

1. **Standalone inventory:** one UTF-8 `inventory.txt` document. This is valid
   input for `assetgen validate`, the GUI's LLM-authored inventory flow, and
   `assetgen create`. Group existence is deferred when no companion project file
   exists. Creation derives groups from assets in first-use order.
2. **Portable template handoff (preferred for files):** a directory named with
   the `.assetgen-template` convention containing exactly `template.json`,
   `project.json`, and `inventory.txt`. The template carries definitions and
   portable policies only. Instantiation assigns a fresh project UUID and an
   empty `original` set.
3. **Native project:** a `.assetgen` directory written by AssetGen. The document
   explains its layout for inspection but explicitly excludes native state from
   the upstream authoring contract.

### Core interfaces

`TemplateService.load(template_root) -> TemplateDefinition` performs read-only,
whole-template validation and returns the manifest, native project config,
parsed assets, and canonical inventory text. `TemplateService.instantiate` uses
that same loader so CLI validation cannot disagree with creation. Template
loading rejects secret-looking keys and absolute external-root values in
portable policy/adapter mappings rather than copying them into a new project.

`create_project_from_inventory_text(path, name, text, actor="Operator")` moves
the existing GUI creation behavior into a Qt-independent project factory. The
GUI and CLI both call it, preserving canonical inventory writes, derived groups,
history/event behavior, destination refusal, and a fresh native project.

### CLI

```text
assetgen validate PATH
assetgen create SOURCE DESTINATION [--name NAME]
```

`validate` accepts standalone inventory, a native/generic project directory, or
a template directory. A directory containing `template.json` receives full
template validation. Existing inventory diagnostics and exit codes remain:
0 valid, 1 inventory diagnostics, 2 read/package/project-metadata failure.

`create` accepts a template directory or inventory file. It creates a fresh
native project and closes its writer lock before returning. `--name` defaults
to the template manifest name or destination folder stem. Invalid input does not
create a destination; a non-empty destination is never overwritten.

### Public specification and example

`docs/project-format.md` remains the canonical human-readable document and keeps
its title for bundled-help compatibility. It uses explicit MUST/SHOULD/MAY
language, separates hard validation from recommendations, documents exact JSON
keys and compatibility behavior, and includes complete copy-ready examples.

`examples/minimal.assetgen-template/` contains exactly the three template files.
Its inventory demonstrates a reference asset, a dependent transparent sprite,
groups, stable ordering, acceptance text, and self-contained prompts. Automated
tests validate and instantiate this exact shipped example.

### Distribution

Python metadata names the README and project URLs. Source distributions include
the public specification and example. Wheel data files install them under the
environment's shared documentation/example directories, and installed format
help looks there after trying repository/frozen documentation. Both PyInstaller
specs continue bundling the canonical Markdown specification. The packaged gate
exercises template validation and headless creation with the frozen executable.

## Builder latitude

The builder may choose private helper names and diagnostic wording, provided
exit codes, compatibility behavior, canonical bytes, destination safety, and
public interfaces above remain intact. No new runtime dependency is needed.

## Verification

- New unit tests fail before each core/CLI implementation and pass afterward.
- Existing inventory, template, launcher, and CLI tests remain passing.
- The shipped example passes source CLI validation and instantiates with empty
  production state and a fresh UUID.
- A wheel contains the specification/example and installs them as data files.
- Full offscreen pytest and acceptance tests pass without network or paid calls.
- The packaged gate builds the executable and validates/creates from the public
  example under its isolated report sandbox.
