# AssetGen — standalone desktop asset-production workspace

**Status:** Draft for Dan's approval; independent builder review incorporated

**Date:** 2026-12-15

**Source workflow:** `playa77/exitwound/tools/imagegen`, revision 2026-12-03-r25

**Implementation direction selected by Dan:** native Python desktop application with PySide6/Qt Widgets

## 1. Intent

AssetGen is a local-first desktop application for defining, generating, reviewing, iterating, approving, and exporting visual assets. It turns the Exit Wound image-generation CLI into a general-purpose visual workspace that can serve unrelated projects without inheriting Exit Wound's repository layout as its native data model.

The main user is the project operator producing art. A second person can review work on the same local project after the first person closes it. Reviewer names are self-reported and recorded; they are not authenticated accounts.

The central experience is:

> choose an asset → understand its requirements → generate → inspect and compare → revise or change model → approve the chosen attempt → export or synchronize deliberately

The inventory is as important as generation. A user can create a blank project, paste or import an LLM-generated text inventory, and then maintain every asset definition inside the GUI. Exit Wound is the first import and integration adapter, not a permanent compatibility constraint.

## 2. Decisions already made

These are Dan's decisions, not proposals left to the builder:

1. AssetGen is a standalone, multi-project application.
2. Existing Exit Wound work receives a one-time import into a new native project format. Continued two-way compatibility with the CLI's live state is not required.
3. The application includes a full inventory editor, not just importers for existing documents.
4. Version one is local-first, without accounts, a server, concurrent editing, or remote collaboration.
5. Reviewer identities and review events are recorded in project history.
6. The application is a native Python desktop app using PySide6/Qt Widgets.
7. Project data is plain UTF-8 text that is readable and generatable by an LLM. There is no SQLite database or binary metadata format. Images remain ordinary image files.

Decisions marked **our call** below are design proposals for Dan to approve with this document.

## 3. Goals

- Make the generation, comparison, iteration, review, and approval loop primarily visual and understandable without knowledge of the old CLI.
- Preserve every meaningful capability of the source CLI, including its safety rules and less visible data-integrity behavior.
- Support blank projects, LLM-authored projects, reusable templates, and imported Exit Wound projects.
- Provide a complete structured inventory editor and a canonical plain-text representation.
- Keep all attempts immutable and all approvals and review actions attributable and auditable.
- Make external file changes explicit through export/synchronization previews and confirmations.
- Keep the UI responsive during network and image-processing work.
- Persist project, working, and UI state across restarts.
- Support light and dark themes and keyboard-driven operation without making either the sole interaction method.
- Package and verify a Linux desktop executable. Keep the implementation portable, but do not make Windows or macOS packaging a version-one acceptance requirement. **This platform scope is our call.**

## 4. Non-goals for version one

- Real-time collaboration, user accounts, authenticated reviewer identities, or a network service.
- Continued read/write sharing of `state.json` and asset-set folders with the old CLI after import.
- Built-in LLM chat or automatic inventory generation. The application supports LLM-authored text; it does not need to call an LLM to produce that text. **Our call.**
- Providers other than OpenRouter. Provider boundaries must permit later additions without changing project data. **Our call.**
- Bulk generation that spends money without a separate confirmation for each call.
- Generation above the source CLI's Full HD policy, local 4K upscaling, automatic resizing, cropping, background removal, or alpha cleanup.
- Automatic approval of generated images.
- Arbitrary executable scripts imported from project text. Project capabilities and integrations are declarative and use trusted built-in implementations.
- Literal reproduction of terminal flags or menu keystrokes when a GUI action expresses the same capability better.

## 5. Anti-goals and failure conditions

The result fails even if it technically generates images when:

- it is a settings form with a Generate button rather than a visual review workspace;
- project-specific behavior is hardcoded into generic inventory or set logic;
- an LLM-authored inventory cannot be validated with precise, actionable errors;
- a paid request can occur without the operator choosing a model and confirming that request;
- an old attempt's prompt, model, references, specification, or images can be rewritten by later edits;
- switching sets or exporting can silently overwrite externally changed files;
- image export loses pixels or misrepresents a container format;
- the UI blocks for minutes during generation or lossless WebP encoding;
- a reviewer action is recorded without the reviewer label and the exact attempt reviewed;
- an incomplete or damaged import is reported as fully successful; or
- the application requires a dark-only, blue-dominant, or otherwise inaccessible presentation.

## 6. Approaches considered

### 6.1 Native PySide6 application — selected

A GUI-independent Python core owns parsing, project storage, generation, immutable attempts, approvals, sets, import, and export. Qt Widgets provides the native desktop interface. Background workers handle provider and image-processing operations.

This keeps the proven Python behavior and its tests close to the new implementation, avoids a second runtime, and supports offscreen automated UI tests and PyInstaller packaging.

### 6.2 Tauri/React desktop shell with Python sidecar — rejected for version one

This would offer a large web-component ecosystem for galleries and comparison views. It would also introduce a Rust shell, TypeScript frontend, Python sidecar, interprocess protocol, and substantially larger testing and packaging surface. The visual requirements do not justify that complexity.

### 6.3 Browser-only local application — rejected

A local web server with a browser UI would make frontend iteration convenient but would weaken desktop lifecycle, local file integration, and the requested simple desktop-app experience.

## 7. Product structure

The main window has four destinations. **Production** is the default and receives nearly all daily use.

1. **Production** — asset browser, image viewer, attempt history, prompt iteration, generation, and approval.
2. **Review** — second-review queue, review history, and assets whose inventory specification changed after approval.
3. **Inventory** — structured asset and group editor, dependency view, raw-text import/export, and validation report.
4. **Project** — asset sets, export/synchronization, activity, costs, import report, and project settings.

A persistent top bar shows:

- project name;
- active asset-set selector and approved/total progress;
- chosen image model, or “No model chosen”;
- current generation activity; and
- session cost and known cumulative project cost.

Costs are actual provider-reported dollar amounts. Attempts without reported cost remain distinguishable from zero-cost attempts; totals are labelled “known cost” when any amount is unknown.

## 8. Production workspace

### 8.1 Layout

```text
┌ Project: Example ─ Set: original (42/113) ─ Model: chosen/model ─ $0.84 ┐
├ Production | Review | Inventory | Project                                ┤
│ ASSETS              │ ATTEMPT / COMPARISON              │ ASSET DETAILS │
│ [Next suggested]    │                                   │ ID and title  │
│ Search…             │       large image canvas          │ status        │
│ Filters ▾           │       fit / 1:1 / pan / zoom      │ output spec   │
│                     │       alpha background options    │ references    │
│ [thumbnail]         │                                   │ acceptance    │
│ REF-PC    approved  │ A: attempt 3  ↔  B: approved #2   │ prompt        │
│ [thumbnail]         │                                   │               │
│ CH-NI…    4 tries   │ attempt filmstrip and metadata    │ [Generate…]   │
│ …                   │                                   │ [Approve…]    │
└─────────────────────┴───────────────────────────────────┴───────────────┘
```

The three panes are resizable and their sizes persist. The asset browser supports list and thumbnail-grid presentations, search, type/group filters, status filters, and generation-order sorting. Each item shows the approved image or latest attempt when available, asset ID, title, approval state, attempt count, review marker, and integrity/dependency warning.

“Next suggested” selects the first eligible pending asset in inventory order. An asset marked `Generate: no` remains inspectable but is never suggested for generation.

### 8.2 Image inspection and comparison

The center viewer provides:

- fit-to-window, actual-size, zoom, and pan;
- fullscreen presentation;
- checkerboard, light, dark, and custom-solid alpha backgrounds;
- single-attempt and two-attempt comparison modes;
- synchronized zoom and pan in comparison mode;
- side-by-side and draggable before/after divider presentations;
- an attempt filmstrip, including every image returned by a multi-image response;
- visible model, attempt number, timestamp, elapsed time, actual dimensions, cost, attached references, and missing references; and
- “Open externally” using a configurable desktop viewer.

The first returned image is the attempt's **primary image**, matching the source CLI. Additional returned images can be inspected and compared, but version one approves only the primary image; approval identity therefore remains attempt-scoped. Selecting an additional image cannot silently redirect approval to it. Approving a different attempt later replaces the active approval, while all images remain archived. **This preserves existing behavior rather than adding image-level approval identities.**

The most recent attempt is selected after generation. When an earlier attempt or approval exists, the UI offers a comparison against it immediately rather than making the user search history.

### 8.3 Prompt and requirement inspection

The details pane separates four concerns:

- **Prompt:** the current working prompt, an edited/default badge, autosave state, reset-to-inventory action, and a read-only view of the exact prompt used by any selected historical attempt.
- **Requirements:** target and optional preferred-source dimensions, aspect ratio, alpha requirement, export format, destination, mood, and acceptance text.
- **References:** thumbnails and approval state for every permitted reference. Missing references offer navigation to that asset and, where applicable, a group-copy action from another set.
- **Attempt details:** the selected attempt's immutable request and result metadata.

Production prompt edits are per-set working overrides. They autosave after a short debounce and on focus loss. “Use inventory prompt” clears the override after confirmation. Changing the inventory prompt affects sets without an override; it never rewrites a set override or an old attempt.

## 9. Core workflows

### 9.1 New project

The project launcher offers **New**, **Open**, **Import**, and recent projects.

New-project choices are:

1. blank inventory;
2. a built-in or user template; or
3. LLM-authored inventory text, supplied by file or pasted into a validation editor.

**Template scope is our call:** a template is a portable `.assetgen-template` directory containing a template manifest, `project.json`, and `inventory.txt`. It can define groups, ordering, policies, declarative validators, and an adapter type, but contains no sets, attempts, approvals, exports, history, secrets, or absolute external roots. Creating a project from it assigns a new project UUID and creates the initial empty set. **Save as template** exports the current project's definitions without production data. User templates live in the application data directory and can be renamed or deleted in the template picker; editing one means creating a project from it and saving that project as a new template, so version one needs no separate template editor.

The LLM authoring flow shows a canonical example and a link to the bundled format specification. Validation reports every error with asset ID, line number, field, and suggested correction where unambiguous. The project is created only after the user previews the parsed inventory. Unknown ordinary fields are errors so misspellings cannot pass silently; extension fields prefixed `X-` are preserved.

### 9.2 Generate and iterate

1. The user selects an asset and chooses **Generate**.
2. A preflight sheet shows the selected model, exact working prompt, output request, attached and missing approved references, capability substitutions or warnings, and the fact that the call may cost money.
3. If no model has been chosen, the model picker opens first. There is no built-in default or per-asset hidden routing.
4. A model not present in the live OpenRouter image catalog, or lacking capability metadata, is refused before a paid request.
5. Missing references default to cancellation of the preflight. Continuing without them requires a separate deliberate choice.
6. The user confirms the exact model and call. Only then does the worker send it.
7. The user can continue inspecting other assets while the single generation queue runs. The same asset cannot be submitted twice concurrently. Queued calls can be removed before they start; an already-running HTTP call is not described as cancellable.
8. All returned images and request metadata are saved before the result is presented as a complete attempt. The new attempt opens in the viewer.
9. The user can approve, regenerate with the same prompt and model, edit the working prompt, choose another model, compare with any earlier attempt, or leave the asset without approving.

OpenRouter calls are sequential. Transient transport, 429, and 5xx failures receive at most three total attempts with bounded exponential backoff and `Retry-After` support. Other 4xx responses, including moderation refusals, are shown verbatim and never retried. The provider client sends an explicit AssetGen User-Agent and the existing tool-identifying title header.

Closing the application during a running call displays a clear choice to wait for the response to be saved or close automatically after the current call. A forced process termination can leave an incomplete attempt directory, which recovery quarantines rather than presenting as a valid result.

### 9.3 Model comparison

The model picker reads the live image catalog once per application session and supports search by model ID or name. It displays declared input/output modalities and relevant capability summaries, not an invented compatibility claim.

Changing models does not require approving an intervening result. Each model change takes effect on the next explicitly confirmed call, and every attempt retains its own model. If a newly selected model hits one of the hard-block conditions below, the UI explains the incompatibility and keeps the previous model selected. Warning-only conditions remain available after explicit acknowledgement.

Resolution behavior preserves the source CLI:

- target long edge is capped at 1920 pixels;
- a model tier is requested only when the target long edge is at least 1600 pixels;
- the smallest supported tier reaching the capped target is selected, normally 2K;
- 4K is never requested.

The remaining preflight matrix also preserves the source CLI exactly:

| Model capability situation | Before any paid call |
|---|---|
| `output_format` is advertised but PNG is not supported | Block |
| `background` is advertised but the requested opaque/transparent value is unavailable | Block |
| `aspect_ratio` is advertised, the requested ratio is absent, and `auto` is available | Use `auto`, show a composition/export warning, and require acknowledgement |
| `aspect_ratio` is advertised, the requested ratio is absent, and `auto` is unavailable | Block |
| The model does not advertise `aspect_ratio` | Omit it and show a warning |
| The model does not advertise `background` and the asset needs transparency | Proceed only after a specific real-alpha/alpha-cleanup warning is acknowledged; this is not a hard block |
| The model does not advertise `output_format` | Omit it and rely on response media validation |
| The asset needs more references than the model's declared maximum | Block |
| The highest usable resolution tier is below the capped target | Use that tier and show an actual-dimension/export warning |

Every warning appears again on the paid-call confirmation. No warning or unsupported combination silently selects a different model.

### 9.4 Approve and revoke

Approval always selects a specific saved attempt and uses that attempt's primary image as its master. It never selects “the latest” implicitly or approves an additional returned image merely because that image is visible in the viewer.

Approval performs the following as one core operation:

1. verify that the selected master exists and matches its recorded hash;
2. run enabled validators, including the Exit Wound sprite reach check when configured;
3. create the project-managed runtime export without changing the master;
4. decode the export and compare its pixels with the master;
5. write the export and approval state atomically; and
6. append an approval event with attempt, master/export hashes, model, specification revision, actor, reviewer where applicable, and timestamp.

A master already in the destination format is copied byte for byte. Otherwise the exporter writes PNG or lossless WebP with exact transparent-pixel color preservation and an embedded color profile when present. Unreadable images, unsupported source precision or color modes, missing encoder support, failed validators, and pixel mismatches block approval without changing current approval state.

Approval does not resize, crop, stretch, remove a background, or claim that a PNG suffix proves alpha. Actual dimensions, alpha, and media-type warnings are shown for acknowledgement. Hard integrity and validator failures cannot be acknowledged away.

Revocation clears the active approval used for references and appends the previous approval to history. It retains the master, project export, and any already-synchronized external file. Retagging for second review does not revoke an existing approval.

### 9.5 Second review

The operator assigns a self-reported reviewer name to an asset. The asset remains approved if it already was.

The Review destination provides filters for assigned reviewer, awaiting review, specification changed, and completed review. The reviewer selects any saved attempt and enters the assigned name at approval. Case-insensitive matching preserves the CLI behavior; the canonical assigned spelling is stored. A mismatch changes nothing.

Every successful second review records the reviewer, selected attempt, prior approval, assignment, and timestamp, then clears the pending assignment. An optional review note is stored in the event. **The note is our usability addition, not a CLI parity requirement.**

### 9.6 Sets and groups

A set is an isolated production workspace containing prompt overrides, attempts, approvals, review assignments, exports, and integration records. Exactly one set is active, and the active selection persists across restarts.

The Project → Sets view supports:

- creating an empty set and switching to it;
- switching the active set;
- listing progress, creation date, attempt count, and known cost;
- deleting an inactive set after a typed-name confirmation;
- redoing a group in the active set; and
- copying a group's approved assets from another set.

Groups generalize the CLI's character scopes. Exit Wound import creates character groups with its existing names and aliases. Other projects can define arbitrary groups in the inventory editor.

A new set has no approvals, attempts, exports, prompt overrides, or references from another set. Group redo clears approvals and integration membership while retaining attempts. Group copy adds copied attempts to the destination set's history with their source set and attempt identified. Unapproved source assets remain unchanged in the destination.

Switching a native set does not modify an external repository. The subsequent **Sync active set** action performs that work explicitly. An incomplete-set warning shows exactly which outputs are missing before synchronization.

### 9.7 Inventory editing

The Inventory destination provides:

- sortable/filterable table and dependency-tree views;
- create, duplicate, reorder, edit, enable/disable generation, and delete actions;
- group creation, aliases, membership, and descriptions;
- structured fields for every supported asset property;
- a raw-text view with line-level validation;
- canonical text export and a copyable format specification;
- dependency graph inspection and cycle highlighting; and
- a validation summary equivalent to the CLI's document check.

Deleting is allowed only for an asset with no attempts, approvals, exports, working prompt overrides, set-specific state, or incoming references. Assets with production history can instead be marked `Generate: no`, which the UI labels **Retire from generation**. This is not a second lifecycle field: it disables new generation and next-asset suggestion while preserving the definition, working prompts, history, active approvals, approved-reference availability, exports, and synchronization membership. Removing a group never deletes member assets.

**Asset-ID policy is our call:** an ID may be renamed only while the asset has no attempts, approvals, exports, working prompt overrides, set-specific state, or incoming references. Otherwise it is permanent; the user can duplicate the definition under a new ID instead. This keeps IDs stable across immutable history and portable text references without introducing a second asset UUID. A permitted rename updates the canonical inventory atomically, and history retains the earlier revision containing the old ID.

Validation covers duplicate IDs and destinations, missing prompts or output definitions, invalid dimensions or formats, unsafe paths, unknown references and groups, duplicate order values, project reference-count policy, and dependency cycles. Model capability validation is a separate preflight concern.

Every structured save rewrites the canonical text deterministically and stores the previous version in inventory history. The UI can inspect or restore a prior inventory revision after confirmation. External edits are detected by file hash and modification notification. If the GUI also has pending edits, neither version is overwritten silently; the user chooses which to keep or exports one for manual merging.

Changing a prompt does not revoke existing approvals. Changing output, export, reference, or validator requirements marks affected approvals as “specification changed” for review while preserving their active state. Reapproving the same attempt evaluates it against the current specification.

## 10. Native project format

### 10.1 Interpretation of the plain-text requirement

**Our call:** “txt format” means human-readable UTF-8 text rather than a requirement that every filename end in `.txt`.

- `inventory.txt` and working/attempt prompts are the primary human and LLM authoring surfaces.
- JSON stores structured current state and configuration.
- JSON Lines stores append-only event history.
- Every text format has a version, a written specification, strict validation, and deterministic serialization.
- No metadata requires SQLite, pickle, a proprietary database, or an executable serialization format.

The application manages state and history files. LLMs and users are encouraged to author inventory and prompt files directly; manual state-file edits are validated but are not the normal workflow.

### 10.2 Project directory

A project is a portable directory whose name conventionally ends in `.assetgen`:

```text
Example.assetgen/
  project.json                 project identity, schema, groups, policies, adapters, active set
  inventory.txt                canonical LLM-authorable asset definitions
  events.jsonl                 append-only project, inventory, review, approval, and sync events
  sets/
    original/
      set.json                 set identity and creation metadata
      state.json               current per-asset status, approval, and review assignment
      integration.json         optional adapter records and last-sync preconditions
      prompts/
        ASSET-ID.txt           optional working prompt override
      attempts/
        ASSET-ID/
          001/
            attempt.json       immutable request/result metadata and spec snapshot
            prompt.txt         exact submitted prompt when known
            01.png             untouched returned master
            02.png             optional additional returned image
      exports/
        ASSET-ID.png           current project-managed lossless runtime export
  history/
    inventory/                 prior canonical inventory text revisions
  .cache/
    thumbnails/                disposable derived UI caches
  .lock                        local single-writer lock; not project content
```

All paths stored inside project metadata are relative POSIX paths for content owned by the project. Asset IDs and paths remain case-sensitive. The media type is detected from bytes, not inferred solely from a suffix. Absolute paths for external export or integration targets are machine-specific application settings, not project metadata; section 11.4 defines their persistence and retargeting.

Attempt directories are immutable after their completion marker is written. `attempt.json` contains:

- attempt number and stable asset/set identity;
- exact model and provider;
- UTC start/completion timestamps and elapsed seconds;
- provider-reported cost in USD, or an explicit unknown value;
- media type, dimensions, image filenames, and SHA-256 for every returned image;
- attached and missing references by asset ID, with attached source hashes;
- full output/request specification snapshot and inventory revision hash;
- relative prompt path, or a marker that an imported old attempt had no recorded prompt;
- provider notes/warnings and copied-from provenance where applicable; and
- a completion marker written only after every image and the prompt are durably saved.

### 10.3 Canonical inventory text

The syntax is deliberately close to a structured Markdown document so an LLM can produce it without escaping a long prompt into JSON. It is not free-form Markdown; only the documented constructs are accepted.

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
References: REF-NI
Size: 1200x1600
Aspect: 3:4
Alpha: transparent
Format: png
Destination: game/images/characters/CH-NI-neutral.png
Acceptance:
```text
The figure, clothing, expression, framing, and real alpha meet the project requirements.
```
Prompt:
```text
Create Nika Voss's neutral character sprite…
```
````

Field rules:

- The first line is exactly `# AssetGen Inventory 1` for format version one.
- Each asset begins with `## Asset <ID>`. IDs are unique, case-sensitive, begin with an ASCII letter or digit, and otherwise contain only letters, digits, `.`, `_`, and `-`.
- `Title`, `Kind`, `Order`, `Generate`, `Size`, `Aspect`, `Alpha`, `Format`, `Destination`, and `Prompt` are required. `Source size`, `References`, `Groups`, `Mood`, and `Acceptance` may be empty or omitted.
- `Order` is a unique positive integer. The structured editor spaces values when reordering so new assets can be inserted easily.
- `Generate` is `yes` or `no`.
- `References` and `Groups` are comma-separated IDs. References point to existing assets and form an acyclic graph. Group definitions live in `project.json` and support display names, aliases, descriptions, and membership derived from assets.
- `Size` and optional `Source size` use `<width>x<height>` with positive decimal integers. `Source size` is the preferred generation source; `Size` is the nominal/runtime target.
- `Aspect` uses positive integers such as `16:9` or `24:5` and must agree with `Size`. A separate nonstandard generation aspect is not hidden by rounding.
- `Alpha` is `opaque`, `transparent`, or `either`.
- Version-one runtime `Format` is `png` or `webp`. Generated masters may also be JPEG when the provider returns it; their decoded pixels are preserved during export.
- `Destination` is a relative POSIX path without a drive, absolute root, empty component, `.` or `..` component, or traversal. Its suffix must agree with `Format`, and destinations are unique.
- `Acceptance` and `Prompt` use labelled fenced text blocks. The parser preserves their content exactly apart from the single newline that delimits the closing fence. The canonical writer uses a fence longer than any backtick run in the content.
- `Mood` is a single-line optional summary. The complete prompt remains self-contained; mood never replaces prompt requirements.
- Unknown fields are validation errors unless their names begin `X-`. Extension fields are single-line text, preserved in their original asset, and ignored by the core.
- The canonical writer emits UTF-8 with LF line endings, stable field order, and a final newline. Parsing accepts CRLF and converts it on the first canonical save.

`project.json` has a `format_version`, UUID, display name, active set, group definitions, reference-count policy, optional validation capabilities, and optional export-adapter configuration. Adapter configuration contains only portable values such as adapter type, logical target name, repository-identifying hints, and options. It contains no API key, hidden model default, or absolute external path.

### 10.4 Storage integrity and locking

- Opening a project for writing acquires an exclusive local lock. A second instance may open read-only but cannot generate, edit, approve, or synchronize until it acquires the lock.
- Network folders and concurrent writers are unsupported in version one.
- Every mutable text write uses a same-directory temporary file, flush and fsync where supported, and atomic replacement.
- Generation saves into an incomplete attempt directory, validates all returned images, writes metadata last, and then renames the directory into its immutable final location.
- Startup recovery reports and quarantines incomplete writes. It never silently discards a recovered image.
- Before export synchronization, source and destination preconditions are hash-checked. Conflicts stop the affected operation.
- Set deletion and external mirror deletion require explicit confirmation with a complete affected-file summary.
- The UI persists the open project, active set, selected asset/attempt, filters, pane sizes, theme, and viewer preferences on change, not merely on close.

## 11. Import and integration adapters

### 11.1 Exit Wound one-time importer

The importer selects an Exit Wound checkout and optionally an alternative Document 4 path. It performs a read-only preflight and then presents a complete import plan before creating the new project.

The import covers:

- every parsed asset's ID, title, kind, destination, output and preferred-source size, aspect, alpha, mood, acceptance text, full prompt, references, and suggested generation order;
- all current and inactive asset sets, active-set identity, prompt overrides, attempts, extra images, approvals, review assignments, reviewer names, figure measurements, copied-from records, timestamps, model names, costs, dimensions, and logs;
- source masters, current exports, game manifest entries, approvals, provenance and license records, and register ordering needed by the Exit Wound integration adapter; and
- old-format snapshot conversion rules when only legacy sets exist: named sets, intentionally empty sets, duplicate automatic backups, active-set selection, and retained creation dates.

Attempt paths from every set are resolved against the source checkout and copied into the new project's per-set immutable attempt directories. Imported old attempts without a recorded prompt remain honestly marked “prompt not recorded.” The old model setting and API key are not imported as generation configuration; the operator chooses a model in AssetGen.

The preflight verifies readable JSON, document consistency, paths, and available hashes. Missing or mismatching files are itemized. Readable records are imported with blocking integrity markers rather than silently dropped or described as healthy. An approval with unavailable files cannot supply a reference or synchronize until the issue is resolved.

The source checkout is never modified. In particular, legacy conversion does not delete the old `sets/` directory. The final report states imported counts, skipped duplicate legacy snapshots, integrity issues, and the new project location.

### 11.2 Generic folder export

Every project can export the active set's approved runtime images to a chosen folder using each asset's relative `Destination`.

The default is additive/update-only. A mirror mode that removes outputs absent from an incomplete active set is a separate deliberate option with a deletion preview. External files whose current hash differs from the last-sync record are conflicts and are never overwritten silently.

A project without an external integration can also open its internal `exports/` folder directly or produce a zip containing approved exports and a plain-text manifest.

### 11.3 Exit Wound synchronization

The Exit Wound adapter adds the source CLI's repository integration as an explicit **Preview sync** / **Sync active set** operation.

The preview lists destination files and source masters to create, update, retain, or remove; the four JSON register changes; missing approvals; figure measurements; and external conflicts. Synchronization then:

- verifies stored set files before changing the checkout;
- preserves register entry order except for documented group-copy additions;
- writes the game manifest, approvals, source provenance, and license records;
- measures and records approved sprite figures using the ported trusted implementation;
- restores the active set's exact approved files and records, including an incomplete set's missing outputs after confirmation;
- writes atomically and rolls back the whole synchronization on failure; and
- records before/after hashes and the completed sync event in AssetGen history.

No source generation or approval operation modifies the checkout in the background. The user always initiates synchronization through a preview.

### 11.4 External target roots and moved projects

**External-root persistence is our call:** an external export/integration root is an absolute native directory path stored in application settings, keyed by the project UUID and a portable adapter-instance ID. It is not stored in `project.json`, set metadata, events, templates, or exported archives. Portable adapter configuration retains the adapter type, logical target name, and nonsecret repository-identifying hints; `integration.json` stores last-sync hashes under a target fingerprint, not an absolute path.

The Exit Wound importer can remember the selected checkout as the initial target on that machine. A generic export remembers the last chosen folder the same way. Moving or copying a project does not carry those links to another installation.

If a project has no linked target on the current machine, synchronization is disabled until the user chooses **Connect target folder**. The adapter validates the expected structure and displays the target identity before enabling preview. Retargeting starts a separate sync lineage: preconditions from the old target are never applied to the new one, the first preview is complete, and mirror deletion remains unavailable until the new target has been explicitly validated and the deletion scope confirmed. Disconnecting a target changes no external files.

## 12. Application architecture

The Python package uses a `src/` layout and separates these responsibilities:

- **Domain model:** assets, groups, sets, attempts, approvals, review assignments, events, and specification revisions.
- **Text formats:** inventory parser/writer, JSON schemas, JSONL event reader/writer, migrations, and validation diagnostics.
- **Project store:** locking, atomic writes, recovery, immutable media, current state, history, and UI-independent queries.
- **Generation:** preflight, model catalog, capability handling, sequential job queue, retry policy, and attempt completion.
- **Approval and export:** validators, media sniffing, lossless conversion, pixel comparison, hashes, and approval transactions.
- **Set operations:** create/switch/delete, group redo/copy, isolation, and progress statistics.
- **Importers and integrations:** Exit Wound import/synchronization and generic folder export behind narrow interfaces.
- **PySide6 UI:** panes, models/delegates, dialogs, background workers, persisted settings, and accessible presentation.

Core modules do not import Qt. UI workers call application services and emit terminal success/failure signals on every path. Provider responses are represented by domain objects rather than raw dictionaries passed into widgets.

OpenRouter is the first provider implementation. A provider interface covers catalog retrieval, capability-aware request construction, generation, and normalized usage/error results. This is an extension boundary, not a promise of additional providers in version one.

Application settings live outside projects in the platform configuration directory. They contain recent projects, selected model, theme, viewer command, window state, and machine-specific external target roots. The API key comes from the environment or a hidden per-session field, with optional operating-system keyring storage. It is never written into a project or the ordinary JSON settings file.

## 13. Source CLI capability map

| Source CLI capability | AssetGen equivalent |
|---|---|
| Document parsing and `--check` | Continuous inventory validation plus full project validation report |
| Default or alternate `--doc` | Exit Wound importer with optional document path; generic text inventory import |
| `--list`, pending/all lists | Searchable/filterable asset table and thumbnail browser |
| Direct asset selection / `--asset` | Persistent selected asset in Production |
| Suggested next asset | “Next suggested” action using inventory eligibility and order |
| Model catalog and saved installation choice | Searchable model picker and per-installation settings, with no default |
| Capability-aware request construction | Generation preflight with exact substitutions, warnings, and blocks |
| Approved-reference attachment | Reference pane and automatic attachment at generation |
| Missing-reference consent and cross-set hints | Blocking warning with navigation/group-copy actions and separate override |
| Paid-call confirmation | Per-call confirmation sheet naming model and references |
| Transient retries and verbatim refusals | Background job status, bounded retries, and preserved error details |
| Prompt edit/reset | Autosaved per-set working prompt and restore-inventory action |
| Every returned image archived | Immutable attempt directory with all images, prompt, spec, and metadata |
| Built-out viewer / `--no-open` | Built-in viewer at all times; optional external viewer |
| Regenerate same or different model | Attempt actions with a new confirmed call each time |
| History and approval of an older attempt | Filmstrip/history browser, comparison, and explicit attempt approval |
| Approval revocation | Revoke action retaining images and external files |
| Second-review tag, queue, name check | Review workspace and reviewer-attributed approval events |
| Lossless runtime export and dual hashes | Approval transaction and pixel-identity verification |
| Sprite measurement/reach refusal | Declarative Exit Wound validator at approval and synchronization |
| Active/inactive sets and set persistence | Project Sets workspace and portable per-set directories |
| New empty set, switch, delete | Set actions with progress and destructive confirmation |
| Character redo/copy/list | Generic grouped-asset redo/copy and group browser |
| Missing outputs in incomplete set | Sync preview and confirmed adapter-specific mirror behavior |
| Legacy snapshot conversion | Read-only import conversion without deleting source data |
| Statistics and session/cumulative costs | Project activity and cost views, including unknown-cost accounting |
| Byte-verified set restore and rollback | Hash-checked import and explicit atomic external synchronization |

The GUI does not need a literal `--yes` bypass: its confirmation click is already the explicit GUI action. Paid and destructive operations cannot disable confirmation globally.

## 14. Visual and interaction design

The proposed visual direction is **neutral and utilitarian rather than theatrical**:

- light theme: warm-neutral white and stone surfaces with dark charcoal text;
- dark theme: neutral charcoal surfaces, not blue-black, with off-white text;
- accent: muted sage green for selection and primary actions;
- amber for warnings and red for destructive/error states;
- status always uses text/iconography as well as color;
- approved imagery remains the visual focus, with subdued chrome and no decorative gradients behind artwork.

**This palette is our proposal and requires Dan's explicit approval with the design.** Both themes ship together and follow an initial system-theme setting with an in-app override. Contrast meets WCAG AA for ordinary text and controls. Dan's blue-light readability constraint rules out a blue-dominant theme.

Primary actions are labelled verbs: Generate, Compare, Approve, Request review, Switch set, Preview sync. Destructive actions name their target and consequence. Every background job has visible state and a completion notification. No essential action exists only as an unlabeled icon, hover affordance, or keyboard shortcut.

Keyboard support includes asset navigation, search, next pending, compare, approve dialog, prompt editing, and escape/back behavior. Shortcuts supplement buttons and are listed in menus and tooltips.

## 15. Verification and acceptance scenarios

### 15.1 Core and parity tests

The existing CLI unit and end-to-end suites serve as a behavioral specification. Their cases are ported to the new core rather than calling terminal menus through the GUI.

Tests cover:

- all 113 Exit Wound definitions and import counts/kinds/order;
- document/inventory self-consistency and every validation failure;
- canonical text parse/write round trips and exact prompt preservation;
- malformed LLM input with stable line-level diagnostics;
- unknown fields, extension fields, Unicode prompts, CRLF, and long fence handling;
- model choice, catalog caching, every preflight warning/block matrix row, resolution caps, and reference limits;
- request prompts unchanged, media-type sniffing, and attached reference hashes;
- paid-call refusal paths and sequential job behavior;
- transient retries, `Retry-After`, permanent errors, and empty responses;
- multi-image attempts, primary-only approval, additional-image inspection, and incomplete-attempt recovery;
- same-format copy, PNG/WebP lossless conversion, profile preservation, precision refusal, and pixel comparison;
- approval/revocation/reapproval, old-attempt selection, second review, and specification drift;
- sprite figure measurement and floating-figure refusal;
- empty-set semantics, isolation, persistence, group redo/copy, generation disablement, ID immutability/rename rules, and deletion rules;
- template save/instantiate behavior and stripping of production data and machine-specific roots;
- legacy-set import planning and source-checkout non-modification;
- export conflict detection, target reconnection/retargeting, incomplete-set preview, register order, figure backfill, and rollback; and
- known/unknown cost accounting.

Only the provider transport is faked in normal tests; no test requires an API key or makes a paid call.

### 15.2 UI tests

Pytest-qt runs offscreen from collection onward. UI tests exercise real widgets and worker/controller paths for:

- new blank project and LLM-text project creation;
- inventory create/edit/reorder/generation-disable and raw-text conflict handling;
- asset filtering and next-suggested selection;
- model selection and generation preflight;
- generation completion, multi-image display, failure, and retry status;
- comparison zoom/pan and alpha presentation;
- old-attempt approval and blocked approval without state corruption;
- reviewer mismatch/success and review-event display;
- set switching, redo/copy, and active-set restoration;
- sync preview confirmation/cancel/conflict/rollback;
- light/dark theme switching and keyboard-only primary flows; and
- restart persistence of every user-entered field and workspace selection.

Worker tests cover success and every guarded failure path, including failures before the network stage, so controls never remain disabled without a terminal signal.

### 15.3 End-to-end acceptance

Version one is accepted only when these scenarios pass against a packaged Linux build using isolated configuration and temporary projects:

1. Create a project by pasting a valid LLM-authored inventory, then intentionally introduce and correct each class of validation error.
2. Import a representative Exit Wound checkout with active/inactive and legacy sets, verify every copied hash, and prove the source checkout did not change.
3. Generate with a recording provider, inspect a multi-image result, compare models, edit a prompt, regenerate, and approve an earlier attempt.
4. Verify no request occurs without a chosen model and explicit confirmation, and no test request exceeds the Full HD policy.
5. Request and complete a second review, then inspect the attributable event history after restart.
6. Create an empty set, verify no cross-set references leak, redo and copy a group, and confirm set isolation.
7. Export losslessly, tamper with an external destination, and verify sync stops at the conflict; then verify a confirmed incomplete-set sync rolls back on an injected failure.
8. Relaunch and recover the exact project, set, selection, working prompt, filters, theme, and window layout.
9. Launch the PyInstaller executable offscreen with isolated settings, verify first-run configuration creation and permissions, and inspect bundle warnings for runtime imports.

Visual quality and live provider behavior still require operator review; automated tests do not claim to prove either.

## 16. Builder latitude

Unless the design says otherwise, the builder may choose:

- concrete Python package/module names and Qt widget decomposition;
- Qt model/view delegates and thumbnail-cache implementation;
- exact dialog sizing, spacing, icon set, and responsive breakpoints within the approved visual direction;
- JSON Schema or equivalent validation library, provided all formats remain plain text and dependencies are packageable;
- operating-system keyring library and its per-session fallback;
- internal job and event identifiers beyond the stable external format;
- performance improvements that do not alter observable semantics or file compatibility; and
- additional nonessential convenience tests.

The builder must not add a database, accounts/server behavior, another provider, automatic paid work, executable project plugins, or lossy export without returning to Dan.

## 17. Size

This is a full desktop application project, not a small UI wrapper. The substantial work is the visual workflow, strict text formats, immutable project storage, Exit Wound import/synchronization, and behavioral/UI verification. A detailed implementation plan follows only after Dan approves this design.
