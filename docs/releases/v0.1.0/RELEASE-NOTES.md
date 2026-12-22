# AssetGen v0.1.0 — First Release

**Released:** 2026-12-22
**Version:** `0.1.0`

AssetGen is a local desktop application and command-line validator for
authoring, generating, reviewing, and exporting game art assets (including
Exit Wound projects). Project metadata is plain UTF-8 text only — there is no
database, server, account system, or realtime collaboration.

## Download and run

### Standalone Linux x86_64 executable (no Python installation required)

Download `assetgen-v0.1.0-linux-x86_64` from this release — a single
self-contained executable — and verify it:

```bash
sha256sum assetgen-v0.1.0-linux-x86_64
# edd6a5341651c1e31af97e83c6b29faf30c066bbecbc9f699a06caf5d3cfb2fc
```

Then make it executable and run it:

```bash
chmod +x assetgen-v0.1.0-linux-x86_64
./assetgen-v0.1.0-linux-x86_64            # desktop shell
./assetgen-v0.1.0-linux-x86_64 --smoke-test
```

### Linux x86_64 one-folder bundle (no Python installation required)

Download `assetgen-v0.1.0-linux-x86_64.tar.gz` from this release and verify it:

```bash
sha256sum assetgen-v0.1.0-linux-x86_64.tar.gz
# dd2842f13e653705459b342b5fc885115b0959a6a2e74336ae675a7a017bf307
```

Then extract and run:

```bash
tar -xzf assetgen-v0.1.0-linux-x86_64.tar.gz
./assetgen-v0.1.0-linux-x86_64/assetgen/assetgen            # desktop shell
./assetgen-v0.1.0-linux-x86_64/assetgen/assetgen --smoke-test
```

The bundle is a PyInstaller one-folder Linux executable (116 MB compressed,
335 MB extracted) built from the `v0.1.0` source; the standalone executable is
115 MB (119,778,528 bytes) and unpacks its runtime to a temporary directory at
launch. System keyring access is optional; API keys can also come from
`OPENROUTER_API_KEY` or a session-only field in Settings. No API key, project
data, or settings are bundled.

### From source

Requires Python 3.11 or newer (developed and verified with Python 3.14).

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev,packaging]"
assetgen            # or: python -m assetgen
```

## What's in this first release

### Workspaces and workflow

- **Production** — searchable/filterable asset browser, dominant preview canvas
  with fit/zoom/alpha backgrounds, side-by-side comparison, and a candidate
  strip listing every saved attempt for the selected asset. The approved
  candidate is marked **✓ Approved** and the newest attempt **Latest**; click
  any candidate to preview it and inspect its metadata. Right-click a
  candidate → **Set as approved** (or **Compare with approved**) runs the
  approval summary, warning acknowledgement, lossless export, and event
  history for that exact attempt. Already-approved and read-only cases are
  disabled. The selected candidate persists with the selected asset per set.
- **Production preview-first layout** — the image canvas now takes the center
  pane (688×401 px at 1440×900, previously 708×68), opens fit-to-window with
  whole-image visibility, and keeps full metadata behind a Details toggle and
  in the "Selected candidate" details section. Generate, Approve, Compare, and
  Revoke live in a pinned action footer.
- **Generation** — operator-selected OpenRouter model with a background-loaded
  model catalog, preflight checks, explicit per-call paid-call confirmation,
  queued-generation cancellation, multi-image attempts, cost tracking, and
  prompt editing with per-set working overrides. There is no built-in default
  model and no API key is written to project files.
- **Review** — reviewer queue, attempt selection, second-review assignment,
  attributed approvals/revocations, and committed review history.
- **Inventory** — structured editor plus raw-text editor with line-level
  diagnostics, dependency and group views, revision history, reusable
  templates, and validation preview for LLM-authored inventory text.
- **Project** — isolated project sets (create/switch/delete with destructive
  confirmations), redo/copy groups, missing-reference group copy with plan-hash
  confirmation, progress/cost statistics, activity event log, project rename,
  external viewer configuration, Exit Wound import wizard, external
  export/sync with conflict and mirror-deletion confirmations plus
  transactional rollback, and approved zip export with verified manifest.

### Application shell and settings

- Compact two-row header with workspace navigation, active set selector,
  approved progress, chosen model, generation activity, session and project
  cost, theme selector, and **Settings…** (Ctrl+,).
- Settings window edits the image provider endpoint/base URL, default model,
  API key (environment → optional system keyring → session-only precedence),
  theme, and external viewer command; saving applies live and preserves
  unknown settings JSON fields.
- Single-writer project locking: a second window on the same project opens
  read-only with every mutating action disabled.
- Persistent last-open project, active set, selected asset/candidate, prompt,
  filters, pane layout, viewer fit/zoom/background, theme, and window geometry.
- Light and dark stone/charcoal themes with muted sage accents, built on a
  tokenized Qt stylesheet.

### Command-line interface

```bash
assetgen validate PATH            # inventory file or project directory
assetgen gui                      # desktop shell (default)
assetgen --smoke-test             # isolated shell startup check, exit 0
assetgen --acceptance-report DIR  # nine isolated acceptance scenarios
```

`--acceptance-report` uses the deterministic local recording provider — no
network, API key, or paid call — and exits 0 only when all nine scenarios pass.

## Verification for this release

- Full offscreen test suite: **942 passed, 3 skipped**
  (the 3 skips are the real Exit Wound checkout tests, which require
  `EXITWOUND_CHECKOUT`).
- Acceptance harness: **9/9 scenarios passed**.
- Packaged executable gate (`tests/e2e/test_packaged.py`): **2 passed** on a
  fresh PyInstaller build; the release tarball was extracted and ran
  `--smoke-test` (exit 0) and `--acceptance-report` (9/9 passed).
- UI rendered and inspected offscreen at 1440×900 in light and dark themes:
  candidate strip shows every attempt with the approved candidate marked,
  clicking a candidate updates canvas and details, and images open fitted with
  no scrollbars.
- Design and UX research for the candidate workflow are documented in
  `docs/superpowers/specs/2026-12-22-production-candidates-and-preview-ux-design.md`
  and `docs/superpowers/plans/2026-12-22-production-candidates-and-preview-ux.md`.

## Known limitations and notes

- Automated completion uses the local recording provider. Live OpenRouter
  generation and visual review are an explicit operator-approved manual step
  (choose a model, confirm the paid call); no live network or paid calls are
  made by tests or acceptance.
- The packaged bundle in this release is Linux x86_64 one-folder only; macOS
  and Windows bundles are not produced yet.
- No built-in model default: the operator selects a model for each
  installation.
- Approval applies only to an attempt's primary image (image index 0); this is
  intentional and enforced by the approval service.
- Second review is recorded as a workflow state and attributed approval /
  revocation history; an automated visual second review is not part of this
  release.
- Minor non-blocking UI observations: the asset browser list keeps a pre-existing
  horizontal scrollbar at some window widths; the Production toolbar and the
  pinned details footer both expose Compare/Generate/Approve/Revoke
  intentionally (global actions vs. selected-candidate actions).
