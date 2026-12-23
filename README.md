# AssetGen

AssetGen is a local desktop application and command-line validator for authoring,
generating, reviewing, and exporting game art assets. Project metadata is UTF-8
plain text only (`inventory.txt`, JSON, JSON Lines, and prompt text); there is
no database, server, account system, or realtime collaboration.

## Get AssetGen

- **Linux x86_64:** download the single standalone executable from the
  [latest GitHub Release](https://github.com/playa77/assetgen/releases/latest);
  no Python installation is required.
- **Python 3.11+ on any supported desktop platform:** install an isolated
  command with [pipx](https://pipx.pypa.io/) directly from GitHub:

```bash
pipx install "git+https://github.com/playa77/assetgen.git"
assetgen --help
```

- **Authors and delivering agents:** read the
  [public data-format specification](docs/project-format.md) and copy or adapt
  the validated [`examples/minimal.assetgen-template/`](examples/minimal.assetgen-template/)
  handoff. It defines standalone `inventory.txt`, the preferred three-file
  portable template, exact JSON keys, compatibility behavior, and a delivery
  checklist.

From a source checkout, the complete authoring workflow is:

```bash
assetgen validate examples/minimal.assetgen-template
assetgen create examples/minimal.assetgen-template /tmp/Example.assetgen
assetgen gui
```

Validation and project creation are headless and make no network, keyring, or
paid-provider calls.

## Requirements and installation

- Python **3.11 or newer** (the project is developed and verified with Python 3.14).
- A virtual environment with the project and its development/packaging extras:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev,packaging]"
```

Runtime dependencies are PySide6, Pillow, platformdirs, and keyring. The `dev`
extra adds pytest/pytest-qt; `packaging` adds PyInstaller. The `assetgen`
console script is installed in the virtual environment, and
`python -m assetgen` is equivalent.

## Format authoring

The public authoring and interchange contract is specified in
[`docs/project-format.md`](docs/project-format.md). Use standalone
`inventory.txt` for the simplest handoff, or a `.assetgen-template` directory
containing exactly `template.json`, `project.json`, and `inventory.txt` when
portable groups and policies must travel with the assets. The specification
includes exact field grammars, complete examples, compatibility notes, and a
producer checklist; native project state remains application-managed.

The canonical inventory is plain UTF-8 text with deterministic output. Prompts
and acceptance criteria use labelled fenced blocks without escaping long text
into JSON. Unknown ordinary fields are errors (`X-` extension fields are
preserved), references must name existing assets without cycles, destinations
must be safe relative POSIX paths matching the chosen format, and complete
projects require group IDs to exist in `project.json`.

The desktop Inventory workspace includes a structured editor, a raw-text editor
with line-level diagnostics and highlights, dependency and group views, revision
history, and templates. An LLM can produce the canonical Markdown-like form;
paste it into the raw editor to preview parsed assets and correct every
validation error before saving. Invalid raw text is never written to a project.

## Desktop usage

Launch the desktop shell with `assetgen` (or `assetgen gui`). The project
launcher lands on a recent-projects screen with **New**, **Open**, and
**Import**:

- **New** opens a chooser with three entry paths: a blank project, a built-in
  or user template from the template picker, or LLM-authored inventory text
  pasted or loaded from a file. LLM text must be validated and previewed before
  the project is created; the preview lists parsed assets and refuses invalid
  text. Group IDs referenced by the inventory are added to the new project.
- **Open** opens an existing project. If another AssetGen window holds the
  writer lock, the project opens read-only with every mutating action disabled.
- **Import** opens the Exit Wound import wizard even when no project is open;
  a committed import becomes the active project in the shell.
- The last-open project, chosen model, active set, selection, prompt, filters,
  pane layout, viewer preferences, theme, and window geometry persist and are
  restored on relaunch. If the last project is locked or unavailable, the
  launcher falls back to the landing screen with a readable error.

The shell embeds the four real workspaces behind a compact two-row header:
the title, project, theme selector, and Settings live on the first row, while
workspace navigation and a persistent top bar share the second row. The top bar
shows the active set selector, approved/total progress, the chosen model (or
“No model chosen”), generation activity, session cost, and known project cost:

- **Production** — searchable/filterable asset browser, dominant preview canvas
  with alpha backgrounds and zoom, comparison, and a candidate strip under the
  preview listing every attempt with the approved candidate marked Approved.
  Click a candidate to preview it large; right-click → Set as approved opens
  the approval summary; metadata is collapsed behind the Details button, and
  the details action footer stays pinned. Includes autosaved per-set working
  prompt, model picker, preflight/generation confirmation, approval, approval
  revocation with confirmation, queued-generation cancellation, and
  missing-reference group copy with preview/plan hash confirmation. The
  selected candidate persists with the selected asset for each set.
- **Review** — reviewer queue, attempt selection, second-review assignment,
  attributed approval and revocation, and committed review history.
- **Inventory** — structured and raw inventory editing, line-level validation
  diagnostics, dependency navigation, groups, history restoration, and reusable
  templates. The raw editor can repair an externally damaged stored inventory
  by saving a validated complete replacement while preserving history/events.
- **Project** — tabs for sets (create/switch/delete with destructive
  confirmations), progress and cost statistics, project activity from the event
  log, and settings (project rename and external viewer command); plus Exit
  Wound import, external export/sync preview with conflicts and mirror-deletion
  confirmation, approved zip export with verified manifest, and opening the
  internal exports folder. Imported Exit Wound projects automatically use the
  Exit Wound synchronizer with register and figure-measurement preview details.

The header **Settings…** button (or Ctrl+,) opens a non-modal Settings window
that is available with or without a project open. It edits the image provider
(OpenRouter), the endpoint base URL (blank uses the default
`https://openrouter.ai/api/v1`), the default model ID, the API key (a hidden
field with an optional “Remember in system keyring” checkbox;
`OPENROUTER_API_KEY` takes precedence over the keyring, which takes precedence
over a session-only key), the theme, and the external viewer command. Saving
applies changes live, preserves unknown settings fields in the settings JSON,
and never writes the API key to settings JSON.

In Production, **Choose model…** loads the live model catalog in a background
job and shows a visible loading status while it fetches. A missing API key or a
provider/catalog failure is shown in the Production error area instead of
failing silently.

The bundled theme uses neutral stone/charcoal surfaces with muted sage accents
in both light and dark modes. Approved imagery remains the visual focus. There
is no built-in model default: the operator chooses a model for every
installation, and every generation requires an explicit per-call confirmation
naming the selected model and references. The local project is single-writer:
a second window opens read-only and cannot generate, edit, approve, or
synchronize.

Project metadata never contains an API key. OpenRouter credentials come from
the environment, an optional operating-system keyring, or a hidden per-session
field in Settings; application settings live outside projects in the platform
config directory.

## Command-line interface

```bash
# Validate inventory, a complete template, or a project directory.
# Exit 0 valid, 1 inventory diagnostics, 2 read/package/metadata error.
assetgen validate PATH

# Create a fresh native project from inventory or a portable template.
# The destination must be new or empty; no production state is synthesized.
assetgen create SOURCE DESTINATION [--name NAME]

# Launch the desktop shell (also the default with no subcommand).
assetgen gui

# Create the shell with isolated temporary settings and exit without a project.
# This touches no persistent settings, OS keyring, network, or provider.
assetgen --smoke-test

# Run the nine release acceptance scenarios with the local recording provider.
assetgen --acceptance-report DIR
```

`assetgen --acceptance-report DIR` creates a `QApplication` if needed (use
`QT_QPA_PLATFORM=offscreen` in headless environments), runs all nine scenarios
from the design specification against isolated projects under `DIR`, and writes
`DIR/acceptance-report.json` and `DIR/acceptance-report.md` plus inspectable
artifacts such as `DIR/artifacts/llm-inventory.txt` (valid with
`assetgen validate`). It prints a summary and the report path and exits `0`
only when all nine scenarios pass (nonzero if any fails).

### Recording-provider operation

The acceptance harness and CLI acceptance mode use the local
`RecordingImageProvider` from `assetgen.acceptance`:

- deterministic in-memory PNG/WebP images synthesized with Pillow;
- two catalog models with declared `ModelCapabilities` metadata;
- recorded `ProviderRequest` values, always `n=1`;
- multi-image responses (the multi model returns a primary PNG plus a WebP
  image), known `Decimal` costs, and a slow/hold hook for close-during-call
  tests;
- **no network connection, no API key, and no paid call**.

The recording provider is the only provider used by automated acceptance.
Live OpenRouter generation and visual review are a separate explicit
operator-approved manual step (choosing a model and confirming the paid call);
they are not part of automated completion.

## Testing

Set `QT_QPA_PLATFORM=offscreen` before importing Qt; `tests/conftest.py` also
sets it for the test session. Tests never require an API key or make a
network/paid call.

```bash
# Full suite
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q

# Acceptance harness and injected integrity/confirmation/rollback violations
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/e2e/test_acceptance.py -v

# Real Exit Wound checkout import (read-only source, 113 assets, source unchanged)
EXITWOUND_CHECKOUT=/path/to/exitwound QT_QPA_PLATFORM=offscreen \
  .venv/bin/python -m pytest tests/importers/exitwound -v

# Packaged executable gate (builds build/packaged-gate/dist/assetgen/assetgen if stale)
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/e2e/test_packaged.py -v
```

The real checkout tests are skipped when `EXITWOUND_CHECKOUT` is not set; set
it to a local Exit Wound checkout to verify the 113-asset import and that every
source hash is unchanged.

## Import safety

The Exit Wound importer is read-only with respect to its source checkout:

- preflight parses the document and state without executing checkout code
  (rules are captured from the AST, never imported);
- execution copies verified files into the new project, checking every copied
  hash and planned size;
- the source checkout is never modified or deleted; legacy conversion happens
  in memory and leaves the old `sets/`/character snapshots in place;
- missing or mismatching files are itemized with blocking integrity markers
  rather than silently dropped;
- the source checkout's old model setting and API key are never imported as
  generation configuration.

The final import report lists imported counts, skipped duplicate legacy
snapshots, integrity issues, and the new project location.

## Packaging and release gate

The project produces a single-file standalone Linux executable for release and
a one-folder bundle used by the local packaged test gate. **Every release must
build the executable and publish the standalone executable (currently Linux
x86_64 only) as the single binary GitHub Release asset — no tarball/bundle
asset**; see [`AGENTS.md`](AGENTS.md) for the full release checklist.

Release artifact — standalone single-file executable:

```bash
.venv/bin/python -m PyInstaller --clean --noconfirm \
  --distpath dist/standalone --workpath build/standalone \
  packaging/assetgen-standalone.spec
```

One-folder bundle (local packaged test gate only, built under `build/`):

```bash
.venv/bin/python -m PyInstaller --clean --noconfirm \
  --distpath build/packaged-gate/dist --workpath build/packaged-gate/work \
  packaging/assetgen.spec
```

Verify the standalone release executable (`dist/standalone/assetgen`):

```bash
tmp="$(mktemp -d)"
QT_QPA_PLATFORM=offscreen XDG_CONFIG_HOME="$tmp/config" XDG_DATA_HOME="$tmp/data" \
  dist/standalone/assetgen --smoke-test
QT_QPA_PLATFORM=offscreen XDG_CONFIG_HOME="$tmp/config" XDG_DATA_HOME="$tmp/data" \
  dist/standalone/assetgen --acceptance-report "$tmp/report"
```

`dist/` holds only the release artifact: `dist/standalone/assetgen` (a single
self-contained file). The one-folder test bundle is built under
`build/packaged-gate/dist/assetgen` (plus its `_internal` runtime directory) and
stays out of `dist/`. Both artifacts are verified with `--smoke-test` and
`--acceptance-report` under isolated XDG directories.
The bundle entry point is `assetgen.cli` (also runnable through
`src/assetgen/__main__.py` for `python -m assetgen`), includes
`docs/project-format.md` under the bundle's `docs/` data directory, collects
keyring backends, Pillow codecs, platformdirs, and PySide6 runtime modules,
and excludes tests and caches. Acceptance scenario 9 records whether the run is
source or frozen (`runtime.frozen`, executable path), verifies first-run
configuration creation under the isolated config root inside the report sandbox
with owner-only permissions and no secrets, and verifies runtime imports are
available.

`build/` and `dist/` are git-ignored build artifacts; do not commit them. The
packaged acceptance run writes only under the report sandbox and temporary
directories and never touches the source checkout or the ambient XDG/HOME
configuration. See [`docs/development.md`](docs/development.md) for bundle
notes and known optional PyInstaller warnings.

## Review and workspace overview

- **Production** stores the open project, active set, selected asset and
  candidate attempt, filters, pane sizes, viewer background/zoom/comparison
  preferences, theme, and window geometry with debounced writes flushed on
  focus loss/close. A candidate strip under the preview lists every attempt
  with the approved candidate marked Approved; click a candidate to preview it
  large, right-click → Set as approved (with approval summary), metadata is
  collapsed behind Details, and the details action footer stays pinned.
  Attempt images, prompts, and metadata are immutable after completion;
  approval uses only an attempt's first image and exports it losslessly
  (PNG/WebP pixel equality). Revocation requires confirmation naming the asset
  and attempt and retains masters, exports, and external files; queued calls
  can be cancelled before they start, while a running call is never falsely
  described as cancelled.
- **Review** requests a second review without revoking the active approval,
  records reviewer-attributed approval/revocation events, and displays them in
  a committed-event history model (reviewer, attempt, previous approval,
  master/export hashes, timestamp, note) that survives close/reopen.
- **Inventory** keeps canonical text history, validates every mutation against
  the current project groups, and refuses stale-hash edits, while allowing an
  explicitly validated whole-text replacement to repair an externally damaged
  stored inventory.
- **Project sets** are isolated: a new empty set has no attempts, approvals,
  exports, prompt overrides, or cross-set references. Group copy copies only
  approved assets into new destination attempts with `copied_from` provenance
  and verified hashes; missing-reference group copy is previewed, confirmed by
  plan hash, and refreshes the details/references view. Group redo clears
  approvals for the active group while retaining attempts and other sets.
- **Export/sync** previews exact creates/updates/retains/deletes, stops on
  external hash conflicts without overwriting, requires explicit deletion
  scope for mirror sync, and rolls back the whole target transaction and
  project metadata on a commit-boundary failure (the UI displays the terminal
  failure and verified rollback state). Imported Exit Wound projects default to
  the Exit Wound synchronizer with register/figure preview details; approved
  exports can also be written to a verified zip with a plain-text manifest.

Live OpenRouter visual review remains a separate, explicit operator-approved
manual verification step with an explicitly chosen model and paid-call
confirmation.
