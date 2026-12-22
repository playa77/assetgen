# AssetGen Development Guide

## Architecture

The Python package uses a `src/` layout. Core modules outside `assetgen.ui`
never import Qt, so formats, storage, generation, approval, export, importers,
integrations, and set operations remain usable and testable independently of a
display. Only `assetgen.ui` and the acceptance harness (which lazily imports UI
modules inside scenario functions) touch PySide6.

| Package | Responsibility |
| --- | --- |
| `assetgen.domain` | Assets, groups, sets, attempts, approvals, review assignments, events, diagnostics, errors; provider/endpoint constants and validation (`provider_config.py`). |
| `assetgen.formats` | Canonical inventory parser/writer and strict JSON helpers. |
| `assetgen.project` | `ProjectStore` with exclusive lock, atomic writes, immutable attempts, recovery/quarantine, events JSONL, per-set working prompts, settings, secrets, templates. |
| `assetgen.generation` | Model capabilities/catalog, capability-aware preflight, reference loading, confirmed sequential generation, immutable attempt recording, provider construction from settings (`provider_factory.py`). |
| `assetgen.approval` | Primary-image approval/reapproval/revocation, second review, export transaction, attributable events. |
| `assetgen.export` / `assetgen.media` | Lossless PNG/WebP conversion with pixel verification, media sniffing, image inspection, validators, figure measurement. |
| `assetgen.importers.exitwound` | Read-only AST rules capture, Document 4 parsing, current/legacy state conversion, plan/execute import. |
| `assetgen.integrations` | Generic folder/zip export, target links, transactional target writes/rollback, Exit Wound synchronizer. |
| `assetgen.sets` | Empty-set creation, switch/delete, group copy/redo previews/confirmations, isolation. |
| `assetgen.ui` | Main shell, theme, launcher, job controller/workers, `SettingsDialog`, Production/Review/Inventory/Project workspaces. |
| `assetgen.acceptance` | Local recording provider and nine-scenario acceptance harness/report. |
| `assetgen.cli` | `validate`, GUI launch, isolated `--smoke-test`, `--acceptance-report`. |

Project metadata is UTF-8 plain text only: canonical `inventory.txt`, JSON,
JSON Lines, and prompt text. No SQLite, pickle, or binary metadata. The local
project is single-writer; a second writer opens read-only and every mutating
action is disabled. Every mutable write uses a same-directory temporary file,
fsync where supported, and atomic replacement.

## Development setup

Python **3.11+** is required.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev,packaging]"
```

`dev` provides pytest and pytest-qt; `packaging` provides PyInstaller. The
project venv in this repository is `.venv`.

## Verification commands

`tests/conftest.py` sets `QT_QPA_PLATFORM=offscreen` before any Qt import;
explicitly setting it on the command line is also recommended.

```bash
# Complete suite with no API key, paid call, or external network access
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q

# Acceptance harness (nine scenarios plus injected-violation tests)
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/e2e/test_acceptance.py -v

# Real Exit Wound checkout import (113 assets, source hashes unchanged)
EXITWOUND_CHECKOUT=/home/daniel/projects/exitwound QT_QPA_PLATFORM=offscreen \
  .venv/bin/python -m pytest tests/importers/exitwound -v

# Packaged executable tests
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/e2e/test_packaged.py -v

# Full source verification including packaged gate when built
EXITWOUND_CHECKOUT=/home/daniel/projects/exitwound QT_QPA_PLATFORM=offscreen \
  .venv/bin/python -m pytest -q
```

Normal UI tests use real widgets and worker/controller paths offscreen. Only
the provider transport is faked or recorded; tests never require an API key or
make a paid/network call. The real Exit Wound checkout tests are skipped unless
`EXITWOUND_CHECKOUT` points at a checkout.

## Acceptance harness

`assetgen.acceptance.run_acceptance(report_dir: Path, provider: ImageProvider)
-> AcceptanceReport` runs all nine approved spec section 15.3 scenarios against
isolated temporary projects under `report_dir/work` and writes
`acceptance-report.json` and `acceptance-report.md`. Artifacts retained for
inspection include `report_dir/artifacts/llm-inventory.txt`, a canonical valid
inventory usable with `assetgen validate`.

Stable scenario IDs:

1. `inventory-validation` — creates a project through the real launcher
   New-project chooser (LLM-authored text mode): pastes a valid LLM-authored
   inventory, validates/previews it before creation, then in the production raw
   editor introduces and corrects each class of validation error
   (structural/required/unknown field/duplicate ID, destination, order/unknown
   reference, group/reference cycle/size/aspect/suffix-format/unsafe
   destination), verifies line-level diagnostics, highlights, refused invalid
   saves, and canonical commit with history/events.
2. `exitwound-import` — drives the launcher Import button and Exit Wound wizard
   (with injected source/document/destination choosers) for a synthetic current
   checkout with active, inactive, and empty sets and a synthetic legacy
   checkout with duplicate and automatic snapshots. Verifies the committed
   project opened in the shell, every planned copied hash, source checkout
   manifests before/after, counts, skipped snapshots, integrity issues, and
   secret/old-model exclusion.
3. `generation-review` — generates a multi-image attempt, compares two models,
   edits the working prompt and regenerates, approves the earlier attempt's
   primary image, and exercises close-during-call with production widgets
   (Wait and auto-close paths), checking complete attempt save and no duplicate
   provider call after reopen.
4. `generation-policy` — verifies no request occurs without a chosen model or
   explicit confirmation (absent/stale confirmations refused), and checks the
   Full HD policy: `n=1`, long edge capped at 1920, `4K` never requested, tier
   only at >=1600 long edge, and request dimensions remaining in policy.
5. `second-review-history` — requests/completes a second review on an earlier
   attempt, verifies active approval retention before completion and
   replacement after, closes/reopens the project store, and inspects
   reviewer/attempt/prior-approval/hashes/timestamp/note via
   `ReviewHistoryModel` and the committed event log.
6. `set-isolation-groups` — creates an empty set with no leaked attempts,
   approvals, exports, prompt overrides, or cross-set references; previews,
   confirms, and executes group copy (approved only, new destination attempts,
   `copied_from` provenance, verified hashes) and group redo (clears approvals,
   retains attempts, leaves non-members and other sets untouched).
7. `lossless-export-sync` — checks `LosslessExporter` pixel equality including
   PNG-to-WebP, syncs via `GenericFolderExporter`/`TargetService`, tampers with
   an external destination to verify conflict refusal without overwrite,
   previews/confirms mirror deletion for an incomplete active set, and injects
   a commit-boundary failure through the production sync dialog/transaction to
   verify whole-target rollback, unchanged project metadata, and a displayed
   terminal failure.
8. `workspace-restore` — launches the real `ProjectLauncher`/`MainWindow` shell
   with a saved model choice, creates/switches sets through the shell, sets
   selection/working prompt/filters/pane sizes/viewer background/zoom/comparison
   preferences/theme/window geometry, closes, and relaunches `ProjectLauncher`
   from persisted settings. Asserts automatic last-project reopen and exact
   restore of project, active set, sets, selected asset/attempt, working
   prompt, saved model/top bar, search/status/type/sort/presentation filters,
   theme, window geometry, splitter panes, and viewer preferences.
9. `first-run-bundle` — creates first-run settings under the isolated config
   root inside the report sandbox (never the ambient XDG/HOME config), verifies
   owner-only file permissions and no secret fields, checks runtime imports
   (PIL/PySide6/keyring/platformdirs/assetgen) and bundled format help data, and
   records `frozen`/executable information so packaged runs prove they exercised
   the frozen executable.

Each scenario raises real assertions on invariants; the harness catches and
reports failures while continuing so all nine always appear. CLI
`assetgen --acceptance-report DIR` exits `0` only when all nine pass.

### Recording provider

`RecordingImageProvider` is deterministic and local:

- synthesizes in-memory PNG (primary) and WebP (extra image for the multi model)
  with Pillow, sized from `aspect_ratio`/`resolution` without exceeding 1920 px;
- advertises two catalog models with declared `ModelCapabilities`;
- records every `ProviderRequest` (`calls`/`requests`), always `n=1`;
- returns `Decimal` costs and deterministic elapsed times;
- supports `hold_next_call()`/`release_call()`/`cancel_hold()` for slow
  close-during-call behavior without cancellation claims.

It uses no socket, API key, or paid provider. Acceptance uses it exclusively.
Live OpenRouter generation and visual review remain a separate operator-approved
manual step with an explicitly chosen model and paid-call confirmation; they
are not automated acceptance.

## Exit Wound import safety

The importer never modifies or deletes the source checkout:

- rules are captured from `game/python-packages/ew/model.py` via `ast` literal
  evaluation only; source Python is never executed or imported;
- preflight collects every issue and plans file copies with source hashes;
- execution copies to a temporary sibling project directory, verifies each copy
  hash and planned size, records blocking integrity markers for missing or
  mismatching files, and atomically renames the new project into place;
- legacy conversion runs entirely in memory and leaves the old `sets/` tree,
  old character versions, and source snapshots untouched;
- old model configuration and API keys are never imported into `project.json`
  or settings.

The test suite verifies the source tree manifest before and after import and
reports 113 assets for a real checkout with unchanged source hashes.

## Packaging and bundle notes

Build the one-folder Linux executable for the local packaged test gate (kept
under `build/`, never in `dist/`):

```bash
.venv/bin/python -m PyInstaller --clean --noconfirm \
  --distpath build/packaged-gate/dist --workpath build/packaged-gate/work \
  packaging/assetgen.spec
```

Build the standalone single-file Linux executable (`dist/standalone/assetgen`),
the only release artifact under `dist/`:

```bash
.venv/bin/python -m PyInstaller --clean --noconfirm \
  --distpath dist/standalone --workpath build/standalone \
  packaging/assetgen-standalone.spec
```

**Release policy:** always build an executable for a release and always publish
a standalone executable (currently Linux x86_64 only) on every GitHub Release
as the single binary asset (`assetgen-<tag>-linux-x86_64`); do not publish the
one-folder bundle tarball. See `AGENTS.md` for the checklist, asset naming,
checksums, and post-upload verification.

Verify the release artifact you built (`dist/standalone/assetgen`; the local
test bundle is `build/packaged-gate/dist/assetgen/assetgen`):

```bash
tmp="$(mktemp -d)"
QT_QPA_PLATFORM=offscreen XDG_CONFIG_HOME="$tmp/config" XDG_DATA_HOME="$tmp/data" \
  dist/standalone/assetgen --smoke-test
QT_QPA_PLATFORM=offscreen XDG_CONFIG_HOME="$tmp/config" XDG_DATA_HOME="$tmp/data" \
  dist/standalone/assetgen --acceptance-report "$tmp/report"
```

`packaging/assetgen-standalone.spec` builds the single-file
`dist/standalone/assetgen` (the only release artifact in `dist/`);
`packaging/assetgen.spec` builds the one-folder test bundle
`build/packaged-gate/dist/assetgen/assetgen` plus `_internal/` (not published
and not in `dist/`).
It analyzes `src/assetgen/cli.py` (the same CLI used by
`python -m assetgen`), includes `docs/project-format.md` under
the bundle's `docs/` data directory, collects all `keyring.backends` modules
(the PyInstaller keyring hook copies package metadata for entry-point
discovery), keeps Pillow codecs and PySide6/platformdirs imports available, and
excludes `tests`, pytest, and caches. Build artifacts (`build/`, `dist/`) are
git-ignored and must not be committed.

The packaged tests run the executable offscreen with isolated temporary
`HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_CACHE_HOME`, and `TMPDIR`:

- `--smoke-test` exits 0 without creating persistent settings, touching the
  keyring, or opening a network connection;
- `--acceptance-report DIR` runs all nine scenarios with the recording
  provider, reports frozen runtime/executable evidence, validates the generated
  LLM inventory with the executable, and creates first-run configuration with
  owner-only permissions and no secrets inside the report sandbox (the ambient
  XDG config/data/cache roots are never created or written);
- the test compares git status and real-home config snapshots before/after and
  rejects writes outside the isolated temporary/report/build locations;
- the test inspects `build/packaged-gate/work/assetgen/warn-assetgen.txt` for
  missing required runtime imports (Pillow/PIL, PySide6, keyring,
  platformdirs, assetgen).

Known optional PyInstaller warnings: optional keyring/DBus backends report
missing platform-specific helper modules (`dbus`, `gi` for SecretService/
kwallet/libsecret on Linux; `win32cred`/`pywintypes` for the Windows backend).
Pillow reports optional helpers (`defusedxml`, `olefile`, `numpy` typing) and
optional codec modules, while tkinter is intentionally excluded. platformdirs
reports optional mobile helpers (`jnius`), and Python's cross-platform modules
report Windows-only names (`nt`, `winreg`, `_winapi`, `msvcrt`) on Linux. These
do not remove required runtime imports and are documented as optional; any
`missing module named` warning for `PIL`, `PySide6`, `keyring`,
`platformdirs`, or `assetgen` itself is a release-gate failure.

## Application shell wiring

`ProjectLauncher` owns the landing screen and single-writer project lifecycle.
It constructs one `MainWindow` with a shared `MutationGate`, `JobController`,
`SettingsController`, and `CredentialService`; on project attach the window
replaces all four workspace pages with freshly constructed `ProductionWorkspace`,
`ReviewWorkspace`, `InventoryWorkspace`, and `ProjectWorkspace` instances bound
to the same `ProjectStore` and gate. `ProductionController` is built with a lazy
provider factory (OpenRouter credentials are resolved only when a catalog or
generation actually needs the provider; no startup network/key call).

Application settings include `provider` (default `openrouter`) and `base_url`
(default `None`, which resolves to `https://openrouter.ai/api/v1`); settings
files written before these fields existed load with those defaults, and unknown
settings fields are preserved on save. `SettingsDialog` (opened from the header
**Settings…** button or Ctrl+, and available with or without a project) edits
provider, base URL, default model, API key, theme, and external viewer and
applies validated changes atomically. `generation.provider_factory.build_provider`
constructs the configured provider from settings and credentials when a catalog
or generation needs it.

The launcher also owns the New-project chooser (blank, template, or validated
LLM-text preview) and the no-project Exit Wound import wizard. Cross-workspace
updates flow through shared signals: inventory changes refresh Production,
Review, and Project; set changes from the Project tab or persistent top bar
refresh Production/Review and the statistics/top bar; approvals and revocations
from either Production or Review refresh the other workspace and the top bar;
group-copy commits refresh references and project statistics. The top bar shows
the active set selector, approved/total progress, chosen model or “No model
chosen”, generation activity, session cost, and known project cost. Window and
workspace state writes are debounced and flushed on focus loss/close; viewer
background/zoom/comparison preferences persist with per-set workspace state,
and the last-open project plus saved model are restored on relaunch.

## Review focus and invariants

- Attempt and prompt directories are immutable after completion; multi-image
  attempts retain every image and the primary is always the first returned image.
- Approval exports use lossless PNG/WebP conversion with post-export pixel
  comparison; approval of an older attempt is explicit and retains model
  metadata.
- Requests are still capped at long edge 1920; `4K` is never requested; a
  resolution tier is requested only when the target long edge is >= 1600.
- Closing during an active call offers Wait or auto-close after the current
  call; the attempt is saved completely before exit and reopening never
  replays a provider call. A running call is not falsely described as cancelled.
- Imported/synced files are hash-checked; external target conflicts stop sync
  without overwriting; mirror deletion requires an explicit incomplete-set
  confirmation; commit-boundary failures roll back target and metadata writes.
- All paid generation requires the explicitly chosen model and per-call
  confirmation; the UI never bypasses confirmation.
