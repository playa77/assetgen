# AssetGen Production Candidate Workflow and Preview UX — Design

**Date:** 2026-12-22
**Status:** Approved for implementation (autonomous plan-and-implement request)

## Intent

The Production workspace exists to generate several image candidates for an
asset, inspect them, and choose which one is approved. Today it hides the
candidates and crushes the preview:

1. Selecting an asset shows one attempt in the viewer and exposes no overview
   of the other attempts for that asset. The details pane only describes one
   "selected attempt", and there is no UI control that selects a different
   attempt (`select_attempt()` exists but nothing calls it and it never updates
   the preview anyway).
2. The preview is unusable. At 1440×900 the center viewer stack is 708×455 px,
   but the image canvas is only **708×68 px**. Two layout defects cause this:
   the workspace keeps a hidden placeholder plus two competing `addStretch(1)`
   items in the viewer-pane layout (the controller inserts its panel between
   them with stretch 1, so the panel loses a third of the height), and the
   `AttemptViewer` spends ~190 px on an eleven-row metadata grid plus a 129 px
   filmstrip plus the toolbar before the canvas gets the remainder.
3. Approval can only be reached through the details/toolbar **Approve** button
   for the currently selected attempt. The operator cannot right-click a
   candidate and set it as approved.
4. A UI/UX review with the installed `ui-ux-pro-max` skill found the shell and
   workspace chrome consuming vertical space (title row, top bar, nav row,
   in-page menu bar, duplicate toolbar, headings in every pane) and the
   details pane burying primary actions at the end of a long scroll area.

The redesign must make the candidate workflow the center of Production:
**select asset → see every candidate with the approved one clearly marked →
click any candidate to preview it large → right-click any candidate to set it
as approved**.

## Goals

- Every candidate (saved attempt) for the selected asset is visible at once in
  a candidate strip under the preview, with its thumbnail, attempt number,
  model, an explicit **Approved** badge on the currently approved candidate,
  and a **Latest** marker on the newest attempt.
- Clicking a candidate previews that candidate in the large center canvas and
  shows its metadata in the details pane. The preview really changes; the
  viewer and details never disagree with the selection.
- Right-clicking any candidate opens a context menu with **Set as approved**
  (and **Compare with approved** when an approved candidate exists). Choosing it
  selects the candidate and runs the existing approval flow (approval summary
  dialog, warnings acknowledgement, committed event/export) for that exact
  attempt. Already-approved candidates and read-only projects disable the
  action; selection and inspection stay available.
- The preview canvas dominates the center pane: at a 1440×900 window the canvas
  is at least 300 px tall and at least 55% of the viewer stack height, with the
  metadata grid collapsed behind a **Details** toggle and the metadata moved to
  the details pane's "Selected candidate" section.
- The UI follows the `ui-ux-pro-max` guidance: one visual focus per screen
  (the preview), 8 px spacing rhythm, 32 px minimum interactive height, visible
  hover/selected/focus states, non-color-only status (text + check), empty
  states, keyboard-reachable selection and context menu, light and dark theme
  parity.
- Existing persisted state (selected asset and now-meaningful selected
  candidate per set), read-only gate semantics, approval integrity, generation
  flow, comparison behaviour, and all existing acceptance scenarios keep
  working.

## Non-goals

- Changing the approval service, export format, project metadata format, or
  the rule that only an attempt's primary image (index 0) can be approved.
- Changing Review, Inventory, or Project workspace workflows beyond the shared
  `AttemptViewer` layout and app-wide chrome/spacing polish.
- New image editor features (cropping, filters, annotations).
- Removing the modal approval summary dialog. It is the safety/acknowledgement
  step for approval warnings and blocking findings; right-click invokes the
  same flow.
- Adding runtime dependencies or changing the approved stone/sage palette
  (light and dark themes stay, no blue-dominant tokens).

## Constraints

- `assetgen.domain`/core modules stay Qt-free; UI code lives under
  `assetgen.ui`.
- Keep the public test-facing attributes and object names that existing tests
  use (`ProductionWorkspace.splitter/center_pane/browser/details/toolbar/
  production_menu`, `AttemptViewer.canvas/metadata_labels/metadata()/
  filmstrip/filmstrip_container`, `AssetDetailsPane.*` widgets, `MainWindow.*`
  attributes). New tests pin the new behavior; old tests are updated only where
  the redesign deliberately changes the expected workflow.
- Approval mutations go through `ApprovalService` via
  `ProductionController.request_approval()`; the UI never writes approval state
  directly and never inserts optimistic state before the service commits.
- Read-only mode (`MutationGate` or store not writable) disables all approval
  mutations including the candidate context menu action; inspection, search,
  selection, compare, and navigation stay enabled.
- Tests run fully offscreen (`QT_QPA_PLATFORM=offscreen`), never hit the
  network, keyring, or paid provider, and must not block on modal dialogs
  (use the existing modal driver pattern for approval dialogs).
- Thumbnails decode off the GUI thread through `ImageLoader` and are cached by
  path + mtime + target size; no full-resolution decoding in `data()` or
  `paint()`. Large candidate lists use Qt model/view, not one widget per card.

## UX research (ui-ux-pro-max skill, installed at `~/.hermes/skills/ui-ux-pro-max`)

- `search.py "creative studio asset management review tool" --design-system
  --density 8 -p AssetGen` → **App Shell (Sidebar + Filterable Data Table +
  Detail Panel)** pattern, dense internal-tool density, toolbar/status strip,
  light and dark support, visible focus and keyboard navigation. The generated
  indigo palette and display-serif typography were rejected because the project
  has an approved stone/sage theme and the operator finds blue-dominant UI hard
  to read; the App Shell pattern, density, hierarchy, and checklist guidance
  were applied.
- `pyside6-qss` stack rules applied: #3 size content cards to content / do not
  give content cards a stretch factor; #5–6 `QSizePolicy` maximum vertical for
  content-sized widgets; #16 body text not below 14 px; #23 hover + selected
  states on interactive rows; #27 minimum 32×32 hit area; #28 accessible names
  on icon-only controls; #29 focus visible and keyboard reachable; #36 do not
  fill the viewport with equally weighted panels — give the primary task the
  largest area (the preview); #45 concrete impact text in confirmations; #65
  scroll area for overflowing content; #68 minimum window size fits the layout.
- Quick-reference rules applied: `color-not-only` (Approved badge uses text and
  check, not just color), `empty-states` (no-candidates and no-asset prompts),
  `keyboard-shortcuts` / `keyboard-nav` (arrow selection, Shift+F10/Menu opens
  the context menu, existing action shortcuts preserved), `focus-states`
  (2 px focus border), `confirmation-dialogs` + `destructive-emphasis`
  (approval summary dialog stays; revoke stays distinct), `state-clarity`
  (hover/selected/disabled states), `progressive-disclosure` (metadata grid
  collapsed behind Details), `loading-states` (async thumbnails with
  placeholders), `visual-hierarchy` (canvas first, columns secondary).
- `--domain product` / `--domain style` searches for creative/photo-editor
  products returned minimal dark editor / professional tool directions; their
  common thread — image-first canvas, filmstrip of alternatives, right-side
  inspector — matches the chosen design.

## Evidence

Offscreen render of a demo project (4 assets, 3 attempts + 1 approval) in the
real `MainWindow` at 1440×900:

```
window 1440x900, splitter [280, 732, 380]
viewer_pane 732x679, center_panel 708x490, viewer_stack 708x455,
viewer 708x455, canvas 708x68, filmstrip_container 708x129,
metadata rows 11 x ~19px
select_attempt(2) left viewer metadata at attempt 3
```

The last line is a functional bug: `ProductionWorkspace.select_attempt()`
updates only the details pane and never tells the controller/viewer.

## Approaches considered

### Candidate overview

- **A. A combo box / dropdown "Saved attempt" in the details pane.** Small
  change, but it hides candidates one at a time, gives no visual overview, and
  cannot satisfy "overview of all candidates ... approved clearly marked".
  Rejected.
- **B. A horizontal candidate strip of cards under the preview, in the same
  role as a filmstrip.** Every candidate is visible as a thumbnail card, the
  approved one gets an explicit badge and accent border, click selects and
  previews, right-click opens the action menu. Mirrors professional creative
  tools and keeps the preview largest. **Chosen.**
- **C. A separate gallery dialog or second workspace.** Adds navigation and
  context switching for an action that belongs next to the preview. Rejected.

### Preview area

- **A. Only enlarge window/minimum heights.** Fragile; metadata grid and hidden
  layout stretches still win the height contest. Rejected.
- **B. Restructure the center pane: canvas is the only expanding child; full
  metadata moves to the details pane "Selected candidate" section and the
  viewer's metadata grid becomes a collapsed Details panel; the workspace's
  viewer-pane layout contains only the header, viewer host, and candidate
  strip.** Fixes the root cause and the workflow. **Chosen.**
- **C. Open every image in a separate external viewer.** Leaves the in-app
  workflow broken. Rejected.

### Approval interaction

- **A. Right-click only.** Meets the literal request but hides approval from
  keyboard-only users and first-time users. Rejected.
- **B. Right-click context menu + existing Approve button/action + approval
  dialog.** Right-click is the fast path; the button stays visible; the dialog
  remains the integrity/warning gate and keyboard path. **Chosen.**

## Design

### 1. Candidate data and strip (`viewmodels.py`, new `candidates.py`)

`viewmodels.py`:

- `CandidateItemData` frozen dataclass: `attempt_number`, `asset_id`,
  `image_path: Path | None`, `model`, `timestamp`, `width`, `height`,
  `cost_text`, `is_approved`, `is_latest`, `warnings: tuple[str, ...]`.
  Properties: `label` (`"Attempt N"`), `dimensions` (`"WxH"`).
- `build_candidate_items(store, set_id, asset_id, attempts, *,
  approved_attempt_number=None) -> tuple[CandidateItemData, ...]`: ordered as
  given; resolves each attempt's primary image path safely (invalid/missing
  path → `None`, no exception); fills model/timestamp/dimensions/cost
  (`"unknown"` or `"$0.0125"`), approval flag (attempt number equals
  `approved_attempt_number`), latest flag (last item), warning texts.

New `src/assetgen/ui/production/candidates.py`:

- `CandidateListModel(QAbstractListModel)` with named roles
  (`AttemptNumberRole`, `ApprovedRole`, `LatestRole`, `ModelRole`,
  `DimensionsRole`, `CostRole`, `TimestampRole`, `ImagePathRole`,
  `WarningRole`, plus `DisplayRole` = `"Attempt N"`, `ToolTipRole`,
  `AccessibleTextRole`, `DecorationRole` = loaded thumbnail or null pixmap).
  `set_items()`, `set_thumbnail(attempt_number, pixmap)`, `item_at(row)`,
  `row_for_attempt(n)`, `items()`.
- `CandidateCardDelegate(QStyledItemDelegate)`: card 164×118 px; paints
  rounded card on `surface_raised`, hover (`surface_alt`, accent border) and
  selected (`selection` fill, 2 px `focus` border); thumbnail area
  (`surface_alt`, contain-scaled pixmap or "No image" text); approved badge
  pill (`accent` fill, `on_accent` text, text `"✓ Approved"`) on the card;
  `"Attempt N"` bold; `"Latest"` muted marker when latest and not approved;
  elided model line; elided warning line when warnings exist. Tooltip and
  accessible text include attempt number, approved/not approved, model,
  dimensions, cost, timestamp, warnings, and the hint `Right-click to set as
  approved`.
- `CandidateStrip(QWidget)` (object name `candidateStrip`):
  - header row: bold `Candidates` label, count label (`"3 candidates"` /
    `"0 candidates"`), muted hint `Click to preview · Right-click to set as
    approved`, stretch.
  - `QListView` (`ObjectName candidateListView`) in single-row horizontal
    IconMode, single selection, no edit, horizontal scrollbar as needed, no
    vertical scrollbar, height fixed to card + scrollbar, accessible name
    `Candidates for selected asset`; keyboard arrows change selection;
    Shift+F10 / Menu key opens the context menu for the current card.
  - `empty_label` (object `candidateEmptyLabel`): `No candidates yet. Generate
    an attempt to see its candidates here.` shown when empty.
  - `set_candidates(items, *, selected_attempt=None)` resets model, clears
    thumbnail cache, loads thumbnails asynchronously through `ImageLoader`
    (`max_size=(328, 236)`), restores selection, updates count/empty state.
  - signals: `candidate_selected = Signal(int)`,
    `approve_requested = Signal(int)`, `compare_requested = Signal(int)`.
  - methods: `candidates()`, `selected_attempt_number()`,
    `approved_attempt_number()`, `select_attempt(n, *, emit=True)`,
    `set_read_only(bool)`, `context_menu_for(attempt_number) -> QMenu | None`.
  - `context_menu_for`: QMenu (`candidateContextMenu`) with
    `candidateSetApprovedAction` (`"Set as approved"`, enabled only when the
    candidate is not approved and the strip is not read-only; tooltip explains
    `Already approved` / `Project is read-only`), and when an approved
    candidate exists and differs from this candidate, `candidateCompareAction`
    (`"Compare with approved"`). Triggering emits `approve_requested(n)` /
    `compare_requested(n)`.
  - Right-click (`customContextMenuRequested`): selects the clicked candidate
    first (so the preview follows the click), then shows the menu through
    `_exec_menu(menu, global_pos)` (default `menu.exec(global_pos)`, overridable
    in tests so no test blocks on a modal menu).

### 2. Production workspace (`workspace.py`)

- Center column (`viewer_pane`, also `center_pane`):
  - header row: `viewer_heading_label` (asset id + title, or `"Select an
    asset"`) and `viewer_status_badge` (object `viewerStatusBadge`, property
    `badge` = `approved`/`pending`, text `Approved` / `Pending`; updated from
    committed asset state; hidden with no selection).
  - `viewer_host` (object `productionViewerHost`, layout with zero margins,
    stretch 1): holds the controller's center panel; in a standalone workspace
    shows `viewer_empty_label` (`Select an asset to preview its candidates.`).
    No hidden placeholder widgets or stray stretches remain.
  - `candidate_strip` under the host.
- Toolbar: keeps `QToolBar` object `productionToolbar` with primary actions
  (`Next suggested`, `Compare`, `Generate`, `Approve`, `Revoke approval`,
  `Cancel queued`, plus the controller-added `Choose model…`) and an
  `Actions` menu button (`QToolButton`, InstantPopup) backed by the existing
  `production_menu` (`QMenu`) which holds every action including Search,
  Previous asset, Next asset. The in-page `QMenuBar` is removed (it only
  duplicated the toolbar and spent a row). Keyboard shortcuts stay on the same
  actions.
- Default candidate selection in `_load_asset_details`:
  - resolve approved attempt number from committed state;
  - `approved_attempt_number` passed to candidate strip;
  - selected attempt = explicit restored/requested attempt if it exists, else
    the approved attempt if it exists, else the latest attempt;
  - build candidate items and call `candidate_strip.set_candidates(items,
    selected_attempt=target)`; call `_display_attempt_number(target,
    emit=False)`; if no attempts clear details attempt and strip selection.
  - `viewer_heading_label` / status badge updated here.
- New signal `attempt_selected = Signal(int)`; `_display_attempt_number` now
  also selects the candidate card and emits `attempt_selected` when not
  loading/restoring. `select_attempt(n)` (re)displays details + card selection,
  emits, records state, updates actions; `select_attempt(None)` clears the
  selection (details attempt hidden, card selection cleared) and persists.
- Candidate strip wiring: `candidate_selected` → `select_attempt(n)`;
  `approve_requested` → select/ensure candidate then emit
  `approve_requested(n)` (workspace signal to controller); `compare_requested`
  → emit `compare_requested(selected_asset_id, n)`.
- `_request_approve` target = selected attempt if set, else latest attempt;
  approval action/button enabled only when an asset is selected, attempts
  exist, target is not the already-approved attempt, and the workspace is
  writable.
- `set_read_only` propagates to `candidate_strip.set_read_only`.
- `clear_project` clears the strip, header, and empty-state visibility.
- Persist selection as before (`selected_attempt_number` now actually reflects
  the visible candidate and restores on reopen/set switch).

### 3. Controller wiring (`controller.py`)

- `_attach_workspace`: insert `center_panel` into `workspace.viewer_host`
  layout with stretch 1 and hide `viewer_empty_label`; connect
  `workspace.attempt_selected` → `_on_attempt_selected` (and disconnect in
  `dispose`).
- `_on_asset_selected`: target = workspace selected attempt if valid, else
  approved attempt, else latest attempt; show it in the viewer and offer
  comparison. Stale comparison is cleared and the stack returns to the viewer.
- `_on_attempt_selected(attempt_number)`: look up the saved attempt for the
  selected asset; set `_current_attempt`; clear comparison; show the viewer;
  `viewer.show_attempt(store, set_id, attempt, image_index=0)`; recompute the
  comparison offer.
- `_on_workspace_set_loaded`: after applying viewer preferences, re-sync the
  viewer to the restored selected asset/candidate (so switching sets does not
  leave another set's image on screen).
- Approval success/revoke/generation paths keep refreshing from committed
  store state; approval refreshes the strip so the badge moves, keeps the
  approved candidate selected, updates `center` status and comparison offer.
  Generation still selects the new attempt and previews it.
- No optimistic UI state: `_on_attempt_selected` and approval handlers read
  saved attempts/state from the store.

### 4. `AttemptViewer` (`viewer.py`)

- Layout: toolbar row → one-line `summary_label` (`Attempt N · model ·
  W×H · cost`, muted) → `canvas` with stretch 1 and minimum height 200 →
  `filmstrip_container` only when the attempt has more than one image →
  `metadata_panel` (the existing 11-row metadata grid, object name
  `viewerMetadataPanel`) **hidden by default**.
- Toolbar: `Fit`, `1:1`, `Zoom out`, `Zoom in`, `Fullscreen`, background
  selector, `Open externally`, stretch, checkable `Details` button
  (`viewerDetailsButton`, accessible name and tooltip) that toggles the
  metadata panel. All controls get tooltips and 28–32 px minimum height.
- `metadata_labels` dict, `_update_metadata_labels`, `metadata()`,
  `filmstrip`, `filmstrip_container`, `image_index` and all selection behavior
  stay intact so existing tests and the Review workspace keep working.
- `clear()` resets the summary, hides/empties metadata panel appropriately.
- Canvas keeps fit/zoom/pan/fullscreen behavior unchanged.

### 5. Details pane (`details.py`)

- Structure: outer VBox (0 margins) → scroll area (horizontal scrollbar always
  off, widgetResizable) → scroll content (12 px margins, 12 px spacing) →
  pinned action footer (`detailsActionBar`, object name) outside the scroll.
- Scroll content order:
  1. Header: `asset_id_label` (bold, +2 pt), `title_label` (word-wrapped),
     `status_label` (`Status: Approved` / `Status: Pending`, property `badge`
     for the pill style; text keeps the existing prefix/substring contract).
  2. `attempt_section` titled `Selected candidate`; `attempt_summary_label`
     bold; `attempt_status_label` badge (`Approved candidate` / `Not
     approved`); two-column grid of muted key labels and `attempt_value_labels`
     value labels (values word-wrapped/selectable); recorded prompt label +
     `attempt_prompt_view` (read-only, compact). Hidden when no attempt.
  3. `prompt_group`: badge row (Default/Edited, status, Save prompt, Use
     inventory prompt), `prompt_editor` (min height 120), inline error label.
  4. `requirements_group`: two-column grid of muted key labels and
     `requirement_labels` value labels (word-wrapped, selectable).
  5. `references_group`: unchanged semantics and widget dict, tighter spacing.
- `_ATTEMPT_KEYS`: keep the existing display rows from `attempt_display`;
  `set_attempt(display, *, approved: bool | None = None)` keeps the existing
  positional call compatible and adds the candidate status badge.
- Pinned footer: 2×2 grid — Generate (primary) and Approve on row 0, Compare
  and Revoke approval on row 1; buttons expand horizontally; all keep their
  existing object names and gate registration. Actions are reachable without
  scrolling.
- `requirement_rows()`, `attempt_rows()`, `_requirement_values`,
  `_attempt_values` keep returning the same value data as before.

### 6. Shell chrome and theme (`main_window.py`, `theme.py`)

- MainWindow rows (2 instead of 4):
  1. `AssetGen` title, `Project: …`, stretch, `Theme:` selector, `Settings…`.
  2. Navigation buttons (Production / Review / Inventory / Project), stretch,
     then the persistent top bar content: `Set:` selector, `Approved: n/m`,
     `Model: …`, `Generation: …`, `Session cost: …`, `Project cost: …`.
  Read-only banner stays below. All existing widgets, object names, signals,
  and persistence handlers are unchanged. Minimum window 1000×700.
- `DEFAULT_SPLITTER_SIZES` = `(280, 620, 400)`; browser min width 240, details
  min width 340, center min width 400.
- Theme stylesheet additions (both themes via tokens): compact toolbar and
  tool-button hover/pressed/disabled/focus states; `QPushButton` focus border,
  `[danger="true"]` styling, `QLabel[badge="approved"|"pending"]` pills,
  muted hint labels, `QWidget#detailsActionBar` top border/surface, focused
  input borders, `QMenu` styling.

### 7. Docs

- README "Desktop usage" Production bullet and "Review and workspace overview"
  describe the candidate strip, right-click **Set as approved**, the
  preview-first layout, and persisted selected candidate.
- This design doc and the implementation plan are committed under
  `docs/superpowers/`.

## Verification

- New unit/UI tests cover: candidate data building, candidate strip model and
  delegate-facing roles, selection/click updates, context menu enablement and
  emitted signals, read-only behavior, workspace default selection and
  `attempt_selected`, details "Selected candidate" metadata, pinned actions,
  viewer canvas height (≥ 300 px and ≥ 55% of viewer stack in a 1440×900
  window) and collapsed metadata panel, controller selection sync, clearing
  stale comparison, set-load sync, and end-to-end right-click approval
  (including modal approval dialog) moving the approved badge/export/event.
- Offscreen screenshots at 1440×900 (before/after) inspected with vision to
  confirm the preview is large, candidates are visible, approved candidate is
  unambiguous, and no pane overflows horizontally.
- Targeted UI test files plus the full offscreen suite and the packaged
  acceptance gate.

## Workflow after the redesign

1. Pick an asset in the left list (or Next suggested).
2. The center heading names the asset and its status; the candidate strip
   shows every attempt. The approved candidate wears an **Approved** badge and
   accent border; the newest pending attempt is marked **Latest**.
3. Click a candidate: the big canvas and the right "Selected candidate" panel
   update. Metadata stays out of the way behind **Details**.
4. Right-click a candidate → **Set as approved** → confirm in the approval
   summary. The badge moves, the browser status and top-bar progress update,
   and the approved export is written.
5. Generate a new candidate from the right inspector's pinned action bar; the
   new attempt is selected and previewed immediately. Compare with the
   approved candidate when useful; selecting any candidate leaves comparison.
