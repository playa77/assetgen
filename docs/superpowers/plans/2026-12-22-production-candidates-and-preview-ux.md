# Production Candidate Workflow and Preview UX Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Production workspace candidate-first: every candidate for the selected asset is visible in a strip with the approved candidate clearly marked, any candidate can be previewed large in the center canvas, and any candidate can be approved from its right-click menu.

**Architecture:** A new model/view `CandidateStrip` (card delegate + async thumbnails) sits under a canvas-dominant `AttemptViewer` inside a restructured `ProductionWorkspace` center column; `AttemptViewer` metadata collapses behind a Details toggle and moves to a restructured `AssetDetailsPane` with a pinned action footer; `ProductionController` connects candidate selection to the viewer and keeps approval/generation/set-switch in sync from committed store state; `MainWindow` chrome is compressed from four rows to two and `theme.py` styles the new states.

**Tech Stack:** Python 3.14, PySide6, pytest + pytest-qt offscreen, existing `ImageLoader`/`ProjectStore`/`ApprovalService`/`AttemptRecorder`.

**Spec:** `docs/superpowers/specs/2026-12-22-production-candidates-and-preview-ux-design.md`

## Global Constraints

- Core modules outside `assetgen.ui` must not import Qt.
- Project metadata stays UTF-8 plain text; no schema changes; no API keys in project files.
- Approval mutations go through `ApprovalService` via `ProductionController.request_approval()`; no optimistic UI state before the service commits; only attempt primary image (index 0) is approved.
- Read-only mode (`MutationGate` or non-writable store) disables approval/generation/prompt-save mutations, including candidate context menu approval; inspection (search, filters, selection, preview, compare, navigation) stays enabled.
- Palette tokens in `theme.py` keep the approved warm stone/sage light and dark values, no blue-dominant tokens; new styling uses tokens only.
- All tests run with `QT_QPA_PLATFORM=offscreen`, no network/keyring/provider calls, and no blocking modal dialogs (use the existing `ModalDriver` pattern in `tests/ui/production/test_approval_flow.py`/`test_generation_flow.py`); wrap flaky/hanging exploratory pytest runs in `timeout 60s`.
- Thumbnails decode off the GUI thread via `ImageLoader` with caching by path + mtime + size; large lists use Qt model/view, never a widget per row.
- Preserve existing public attributes/object names used by tests: `ProductionWorkspace.splitter/center_pane/browser/details/toolbar/production_menu`, `AttemptViewer.canvas/metadata_labels/metadata()/filmstrip/filmstrip_container`, `AssetDetailsPane` widgets (`asset_id_label`, `title_label`, `status_label`, `requirement_labels`, `requirement_rows()`, `attempt_section`, `attempt_summary_label`, `attempt_value_labels`, `attempt_rows()`, `attempt_prompt_view`, `prompt_editor`, `prompt_*`, `references_layout`, `reference_widgets`, buttons), `MainWindow.*`.
- Existing action button texts `"Generate"`, `"Compare"`, `"Approve"` stay exact; existing keyboard shortcuts `N`, `C`, `G`, `A`, `Ctrl+F`, `Alt+Up`, `Alt+Down` stay on the same QActions and must not trigger while typing in a text editor/search field.
- Existing tests are updated only where the redesign deliberately changes the expected workflow (default candidate selection, approve disabled for an already-approved target, toolbar/menu contents, metadata panel collapsed by default, attempt section visible by default when candidates exist); never delete a test to get green.
- Python: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest ...` from `/home/daniel/projects/assetgen`.

## Review Focus

1. Right-clicking an already-approved candidate or any candidate in read-only mode must never emit an approval request; selection and preview still work.
2. Selecting a candidate while comparison is open must exit comparison back to the single viewer with the newly selected attempt (no stale comparison image or stack page).
3. Assets with zero attempts, a missing/unreadable primary image file, or many candidates must not crash, block the GUI thread, or overflow horizontally; empty state, placeholder thumbnails, elision, and horizontal scroll must all be covered.
4. Restoring a set/project or switching sets must make the viewer show the restored asset's selected candidate (or its approved/latest fallback), never the previous set's image; the persisted `selected_attempt_number` must match what is previewed and marked selected.
5. Typing in the prompt editor or search field must not trigger any single-letter action shortcut after the toolbar/menu/layout changes.

---

### Task 1: Candidate data builder and CandidateStrip widget

**Files:**
- Modify: `src/assetgen/ui/production/viewmodels.py`
- Create: `src/assetgen/ui/production/candidates.py`
- Modify: `src/assetgen/ui/production/__init__.py` (export `CandidateStrip` if the package exports production widgets; check current list)
- Test: `tests/ui/production/test_candidates.py`

**Interfaces:**
- Consumes: `AttemptRecord` (`attempt_number`, `model`, `completed_at`, `images`, `primary_image`, `cost_usd`, `warnings`), `ProjectStore.paths.attempt_dir`, `safe_join`, `ImageLoader` (`cached_pixmap(path, max_size=...)`, `request(path, max_size=..., on_loaded=...)`), `get_image_loader()`, `ThemeManager.tokens()`.
- Produces:
  - `viewmodels.CandidateItemData` frozen dataclass: fields `attempt_number: int`, `asset_id: str`, `image_path: Path | None`, `model: str`, `timestamp: str`, `width: int`, `height: int`, `cost_text: str`, `is_approved: bool`, `is_latest: bool`, `warnings: tuple[str, ...] = ()`; properties `label -> str` (`"Attempt N"`), `dimensions -> str` (`"WxH"`).
  - `viewmodels.build_candidate_items(store, set_id, asset_id, attempts, *, approved_attempt_number=None) -> tuple[CandidateItemData, ...]`.
  - `candidates.CandidateListModel` with roles `AttemptNumberRole`, `ApprovedRole`, `LatestRole`, `ModelRole`, `DimensionsRole`, `CostRole`, `TimestampRole`, `ImagePathRole`, `WarningRole` (`int(Qt.ItemDataRole.UserRole) + 1..9`), plus `DisplayRole`, `ToolTipRole`, `AccessibleTextRole`, `DecorationRole`; methods `set_items(items)`, `set_thumbnail(attempt_number, pixmap)`, `items()`, `item_at(row)`, `row_for_attempt(attempt_number)`.
  - `candidates.CandidateCardDelegate` with `CARD_SIZE = QSize(164, 118)`.
  - `candidates.CandidateStrip(QWidget)` with signals `candidate_selected = Signal(int)`, `approve_requested = Signal(int)`, `compare_requested = Signal(int)`; constructor `(parent=None, *, loader: ImageLoader | None = None)`; attributes `heading_label`, `count_label`, `hint_label`, `list_view` (alias `view`), `model`, `empty_label`; methods `set_candidates(items, *, selected_attempt=None)`, `candidates()`, `approved_attempt_number() -> int | None`, `selected_attempt_number() -> int | None`, `select_attempt(attempt_number: int | None, *, emit: bool = True) -> bool`, `set_read_only(bool)`, `context_menu_for(attempt_number: int) -> QMenu | None`, `_exec_menu(menu: QMenu, global_pos: QPoint) -> None`.

- [ ] **Step 1: Write the failing tests in `tests/ui/production/test_candidates.py`**

  Tests (names/assertions):
  - `test_build_candidate_items_lists_all_attempts_and_marks_approved_and_latest(qapp, make_store, asset_factory, add_attempt)`: store with `asset_factory("A")`; add attempts 1,2,3; call `build_candidate_items(store, "original", "A", attempts, approved_attempt_number=2)`. Assert length 3, attempt numbers `(1,2,3)`, labels `"Attempt 1"..`, only item 2 `is_approved is True`, only item 3 `is_latest is True`, each `image_path` is a file under the attempt dir, `dimensions == "8x8"`, `model == "test/model"`, `cost_text` starts with `"$"` (or equals `"unknown"` when cost None), `warnings` is a tuple. Delete attempt 3's primary image file and rebuild: item 3 `image_path is None` and no exception.
  - `test_candidate_strip_lists_cards_marks_approved_and_emits_selection(qapp, make_store, asset_factory, add_attempt, wait_until)`: build 3 attempts, one approved; `strip = CandidateStrip(loader=ImageLoader(max_threads=1))`, `strip.resize(700, 190)`, `strip.show()`, `strip.set_candidates(items, selected_attempt=2)`. Assert model `rowCount() == 3`; `strip.approved_attempt_number() == 2`; `strip.selected_attempt_number() == 2`; `strip.count_label.text() == "3 candidates"`; model data `ApprovedRole` true only row 2, `LatestRole` true only row 3; `AccessibleTextRole` of row 2 contains `"Attempt 2"` and `"Approved"`; `ToolTipRole` contains `"Right-click"`; delegate `sizeHint` equals `QSize(164, 118)`. Wait until `model.data(index(0,0), DecorationRole)` is not `None` (thumbnail loaded). Spy on `candidate_selected`; `strip.select_attempt(1)` → spy emits `1`, `selected_attempt_number() == 1`; `strip.select_attempt(1, emit=False)` emits nothing.
  - `test_candidate_strip_empty_state_and_count_text(qapp)`: `CandidateStrip()` with no items → `empty_label.isVisible()` after `show()`, `list_view.isHidden()`, `count_label.text() == "0 candidates"`; `set_candidates(items)` shows list, hides empty label; `select_attempt(999) is False`.
  - `test_candidate_strip_context_menu_set_as_approved_and_compare(qapp, make_store, asset_factory, add_attempt)`: 3 attempts with attempt 2 approved; `strip.set_candidates(items, selected_attempt=2)`. `menu = strip.context_menu_for(1)`; find action by objectName `"candidateSetApprovedAction"`; assert text `"Set as approved"`, `isEnabled() is True`; `approve_spy`, `compare_spy`; `action.trigger()` → approve spy `[1]`, compare action `"candidateCompareAction"` text `"Compare with approved"` trigger → compare spy `[1]`. `menu_for_2 = strip.context_menu_for(2)`: approve action `isEnabled() is False` (already approved), no visible/enabled compare action. `strip.set_read_only(True)`: `context_menu_for(1)` approve action disabled, compare action still enabled (inspection); triggering approve does not emit.
  - `test_candidate_strip_right_click_selects_then_approves_without_blocking(qapp, make_store, asset_factory, add_attempt)`: `strip.set_candidates(items, selected_attempt=2)`; override `strip._exec_menu` with a lambda that finds the action with `objectName() == "candidateSetApprovedAction"` and triggers it (`lambda menu, pos: next(a for a in menu.actions() if a.objectName() == "candidateSetApprovedAction").trigger()`). Show strip, get `rect = strip.list_view.visualRect(strip.model.index(0, 0))`, `QTest.mouseClick(strip.list_view.viewport(), Qt.MouseButton.RightButton, Qt.KeyboardModifier.NoModifier, rect.center())`, process events. Assert `candidate_selected` spy got `1` (clicked candidate becomes selected) and `approve_requested` spy got `1`. Also assert Shift+F10 / Menu key path: focus `list_view`, set current row 0, `QTest.keyClick(list_view, Qt.Key.Key_Menu)` triggers the same overridden `_exec_menu`.

- [ ] **Step 2: Run tests to verify they fail**

  Run: `timeout 60s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production/test_candidates.py -q`
  Expected: collection/import error for missing `CandidateStrip` / `build_candidate_items`.

- [ ] **Step 3: Implement `CandidateItemData` and `build_candidate_items` in `viewmodels.py`**

  Resolve `image_path` with `store.paths.attempt_dir(set_id, asset_id, attempt.attempt_number)` + `safe_join(attempt_dir, attempt.primary_image.filename)` inside `try/except (IntegrityError, ValidationFailed, OSError)`; require `path.is_file()` else `None`. `cost_text = "unknown" if attempt.cost_usd is None else f"${format(attempt.cost_usd, 'f')}"`. `is_latest = index == len(attempts) - 1`. `is_approved = attempt.attempt_number == approved_attempt_number`. `warnings = tuple(str(w) for w in getattr(attempt, "warnings", ()) or ())`. Add both names to `__all__`.

- [ ] **Step 4: Implement `candidates.py`**

  Model/view, delegate painting per spec (use `ThemeManager.tokens()`: `surface_raised`, `surface_alt`, `border`, `text`, `text_muted`, `accent`, `on_accent`, `selection`, `on_selection`, `focus`, `warning`; antialiasing on; rounded rect radius 4; approved pill drawn with `"✓ Approved"`; latest marker `"Latest"`; warning line in `warning` color, elided). Thumbnail loading: in `set_candidates`, for each item with `image_path`, check `loader.cached_pixmap(path, max_size=(328, 236))`; if cached set immediately, else `loader.request(path, max_size=(328, 236), on_loaded=...)`; apply via model `set_thumbnail` guarded by `RuntimeError`. `select_attempt`: block signals while moving current index, emit only when `emit=True` and value changed by user API (if called directly with `emit=True`, set current index with signals unblocked so `currentChanged` emits once; implement with `_syncing` guard). Context menu per Interfaces; `_on_context_menu_requested(pos)`: `index = view.indexAt(pos)`; if invalid return; if `index != view.currentIndex()`: `view.setCurrentIndex(index)` (emits candidate_selected); then `menu = self.context_menu_for(attempt)`; `self._exec_menu(menu, view.viewport().mapToGlobal(pos))`. Event filter on `list_view` for `Key_Menu` and `Shift+F10` shows menu for current index through the same path; arrows use QListView default (confirm Left/Right change current row; if not, implement key handling for Left/Right in the event filter). `set_read_only` only blocks approve; `select_attempt` and selection still work. Fixed height: `list_view.setFixedHeight(CandidateCardDelegate.CARD_SIZE.height() + 22)` and vertical scrollbar off, horizontal scrollbar as needed; `setObjectName("candidateStrip")`, list `setObjectName("candidateListView")`, empty label `setObjectName("candidateEmptyLabel")`, heading `setStyleSheet`-free (theme QSS handles bold via font), count/hint labels object names `candidateCountLabel`, `candidateHintLabel`.

- [ ] **Step 5: Run tests and fix until green**

  Run: `timeout 90s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production/test_candidates.py -q`
  Expected: all pass.

- [ ] **Step 6: Commit**

  ```bash
  git add src/assetgen/ui/production/viewmodels.py src/assetgen/ui/production/candidates.py src/assetgen/ui/production/__init__.py tests/ui/production/test_candidates.py
  git commit -m "feat: add candidate overview strip with approved markers and approve menu"
  ```

---

### Task 2: Production workspace center layout, candidate selection, and toolbar cleanup

**Files:**
- Modify: `src/assetgen/ui/production/workspace.py`
- Test: `tests/ui/production/test_workspace.py` (update existing expectations, add new tests)
- Test: `tests/ui/production/test_details.py` (only update `test_historical_attempt_prompt_and_details_are_read_only`: after `select_asset` with 3 attempts, the latest attempt is now selected by default so `details.attempt_section` is visible with attempt 3; Task 3 adds the new status-badge tests)

**Interfaces:**
- Consumes: Task 1 `CandidateItemData`, `build_candidate_items`, `CandidateStrip` signals/methods; existing `attempt_display`, `AttemptRecorder`, `ProjectStore.load_state`, `MutationGate`, `AssetDetailsPane.set_attempt(display)` (no extra kwargs in this task).
- Produces on `ProductionWorkspace`:
  - signal `attempt_selected = Signal(int)`
  - attrs `viewer_heading_label` (`QLabel`), `viewer_status_badge` (`QLabel`, hidden until asset selected, property `"badge"` ∈ `"approved"`/`"pending"`), `viewer_host` (`QWidget` with `QVBoxLayout`), `viewer_empty_label` (`QLabel`), `candidate_strip` (`CandidateStrip`), `actions_button` (`QToolButton`, InstantPopup, text `"Actions"`, menu `production_menu`); `production_menu` becomes a `QMenu` (`QMenuBar` removed from layout); `toolbar` keeps `QToolBar` object `productionToolbar` with actions `next_action`, `compare_action`, `generate_action`, `approve_action`, `revoke_action`, `cancel_queued_action` + `actions_button`; `production_menu` contains all actions (`search_action`, `previous_asset_action`, `next_asset_action`, `next_action`, `compare_action`, `generate_action`, `approve_action`, `revoke_action`, `cancel_queued_action`).
  - `DEFAULT_SPLITTER_SIZES = (280, 620, 400)`.
  - `_approved_attempt_number(asset_id: str) -> int | None`, `_approve_target_attempt_number() -> int | None`, `_display_attempt_number(attempt_number: int, *, emit: bool = True) -> bool`.

- [ ] **Step 1: Update and add failing tests in `tests/ui/production/test_workspace.py`**

  Existing test changes:
  - `test_three_pane_layout_signals_actions_and_buttons`: assert splitter/widget contract unchanged; assert `workspace.viewer_host` exists and `workspace.candidate_strip` exists; `workspace.toolbar.actions()` contains next/compare/generate/approve/revoke/cancel_queued actions (not necessarily search/prev/next); `workspace.production_menu.actions()` contains all actions including search/previous/next suggested/next; update approval expectations: after `workspace.select_asset("C")` (attempts 1,2; attempt 2 approved) default selected candidate is 2, `approve_action.isEnabled() is False`, `details.approve_button.isEnabled() is False`; `workspace.select_attempt(1)` → approve enabled → trigger emits `1`; `workspace.select_attempt(None)` clears candidate selection and approve disabled because fallback latest attempt 2 is approved. Keep the "A has no attempts" disabled checks.
  - `test_per_set_switching_preserves_and_persists_ui_state`: adjust only where default selection changes assertions; keep persisted `selected_attempt_number == 1` after explicit `select_attempt(1)`.

  New tests:
  - `test_workspace_candidate_strip_lists_all_attempts_and_defaults_to_approved(qapp, make_store, asset_factory, add_attempt, approve_asset)`:
    store with A (attempts 1,2,3; approve 2), B (attempts 1,2; none approved), C (no attempts).
    `workspace = ProductionWorkspace(store=store)`, show 1200×760, `select_asset("A")`:
    `workspace.candidate_strip.candidates()` attempt numbers `(1,2,3)`; `approved_attempt_number() == 2`; `selected_attempt_number() == 2`; `workspace.selected_attempt_number == 2`; `workspace.details.attempt_rows()` row `"Attempt" == "2"`; `workspace.viewer_heading_label.text()` contains `"A"` and title; `workspace.viewer_status_badge.text() == "Approved"` and property `"badge" == "approved"`.
    `select_asset("B")` → default selected latest `2`, `selected_attempt_number == 2`, badge text `"Pending"`; `select_asset("C")` → strip is empty (`candidates() == ()`), `selected_attempt_number is None`, `details.attempt_section.isHidden()`, `viewer_status_badge.text() == "Pending"`.
    `clear_project()` → heading text `"Select an asset"`, badge hidden, `viewer_empty_label.isVisible()`, strip empty.
  - `test_workspace_clicking_candidate_updates_details_selection_and_emits_attempt_selected(qapp, make_store, asset_factory, add_attempt)`: A has attempts 1,2,3 none approved. Spy `attempt_selected`. `select_asset("A")` → selected 3 (latest), spy count 0 (silent default). `workspace.candidate_strip.select_attempt(1)` → spy `[(1,)]`, `selected_attempt_number == 1`, `details.attempt_rows()` `"Attempt" == "1"`, strip selected 1. `workspace.select_attempt(2)` → spy count 2 arg 2, strip selected 2, details row 2. `workspace.select_attempt(None)` → details attempt hidden, strip `selected_attempt_number() is None`, `selected_attempt_number is None`.
  - `test_workspace_candidate_context_menu_emits_approve_and_compare_requests(qapp, make_store, asset_factory, add_attempt, approve_asset)`: A attempts 1,2, attempt 1 approved; select A (selected 1). Spy `approve_requested` and `compare_requested` on workspace. `menu = strip.context_menu_for(2)`; trigger `"candidateSetApprovedAction"` → `approve_requested` emitted `2`, workspace selected attempt becomes `2` (the right-click selection behavior: if the menu is triggered without prior click, the action still targets 2; workspace selects 2 before emitting). Trigger `"candidateCompareAction"` → `compare_requested` emitted `("A", 2)`. Menu for approved candidate 1: approve action disabled, trigger emits nothing. Read-only gate: `gate.set_read_only(True)`, menu for 2 approve action disabled and trigger emits nothing. `strip.set_read_only` gets set by workshop `_apply_read_only_state`.
  - `test_workspace_candidate_right_click_selects_clicked_card_before_approval(qapp, make_store, asset_factory, add_attempt)`: A attempts 1,2; select A (selected 2 latest). Override `strip._exec_menu` to trigger the approve action. Right-click card 1 via `QTest.mouseClick(strip.list_view.viewport(), RightButton, pos=rect.center())` → `approve_requested` emitted 1 and workspace selected attempt 1 (the right click selected card 1 first).
  - `test_workspace_canvas_is_dominant_and_metadata_collapsed_without_controller(qapp, make_store, asset_factory, add_attempt)`: This task checks only workspace layout geometry: workspace resize(1200,760) show; splitter sizes sum ≈ width; `viewer_host.height() >= 250` when asset selected; `candidate_strip.height() <= 220`; the viewer pane layout has only header/host/strip (no visible placeholder label consuming stretch; `viewer_empty_label.isVisible()` false once asset selected). (Full canvas height with viewer is Task 4.)

- [ ] **Step 2: Run tests to verify they fail**

  Run: `timeout 90s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production/test_workspace.py -q`
  Expected: failures for missing attributes/behavior.

- [ ] **Step 3: Implement workspace changes in `workspace.py`**

  - `_build_ui`: remove menu bar from layout; keep `self.production_menu = QMenu("Production", self)` with all actions; create `self.toolbar` with primary actions and an expanding spacer widget before `self.actions_button = QToolButton()`; `actions_button.setMenu(self.production_menu); setPopupMode(InstantPopup); setText("Actions"); setObjectName("productionActionsButton"); setToolButtonStyle ToolButtonTextOnly`.
  - Build center pane:
    ```python
    self.viewer_pane = QWidget(); object productionViewerPane
    viewer_layout = QVBoxLayout(self.viewer_pane); margins 12; spacing 8
    header_row = QHBoxLayout(); viewer_heading_label (bold, object viewerAssetLabel, text "Select an asset"); viewer_status_badge (object viewerStatusBadge, hidden, property badge pending); header_row.addWidget(...); header_row.addStretch(1)
    self.viewer_host = QWidget(); object productionViewerHost; host_layout = QVBoxLayout(self.viewer_host); margins 0; spacing 0
    self.viewer_empty_label = QLabel("Select an asset to preview its candidates."); object productionViewerEmptyLabel; centered/wordwrap; host_layout.addStretch(1); host_layout.addWidget(label); host_layout.addStretch(1)
    viewer_layout.addLayout(header_row); viewer_layout.addWidget(self.viewer_host, 1); self.candidate_strip = CandidateStrip(self); viewer_layout.addWidget(self.candidate_strip, 0)
    self.center_pane = self.viewer_pane
    ```
    Set min widths: browser min 240, viewer_pane min 400, details min 340; splitter sizes `DEFAULT_SPLITTER_SIZES`; stretch factors browser 0, viewer 1, details 0.
  - `_load_asset_details`: read `asset_state` from `store.load_state(active_set)`; `approved_number = asset_state.approval.attempt_number if asset_state.is_approved and asset_state.approval is not None else None`; build items via `build_candidate_items(self._store, self._active_set, asset.id, attempts, approved_attempt_number=approved_number)`; update heading (`f"{asset.id} — {asset.title}"`), badge (`"Approved"`/`"Pending"`, property `"badge"` = `"approved"`/`"pending"`, visible, repolish via `style().unpolish/polish`), hide `viewer_empty_label`; target = valid `attempt_number` if in attempts else approved_number if present else last attempt number else None; `candidate_strip.set_candidates(items, selected_attempt=target)`; set `self._selected_attempts`, clear `_selected_attempt`, `_selected_attempt_number=None`, then call `_display_attempt_number(target, emit=False)` if target else `self.details.set_attempt(None)`; `select_asset`/`_load_set`/`refresh` continue to control signal emission as before.
  - `_display_attempt_number(attempt_number, *, emit=True)`: find record; display = attempt_display; set `_selected_attempt`, `_selected_attempt_number`; `details.set_attempt(display)`; `candidate_strip.select_attempt(attempt_number, emit=False)`; `self._update_actions()` when not loading set; if `emit and not loading and not restoring`: `self.attempt_selected.emit(int(attempt_number))`.
  - `select_attempt`: None branch clears details, strip selection (`candidate_strip.select_attempt(None, emit=False)`), state, actions, persist; non-None branch calls `_display_attempt_number(n, emit=True)` then records state/updates actions (guard `_loading_set`).
  - `_connect_signals`: `candidate_strip.candidate_selected` → `_on_candidate_selected`: if loading/restoring return; `select_attempt(n)`; `candidate_strip.approve_requested` → `_on_candidate_approve_requested`: if read_only or store None return; `select_attempt(n)` (silently ensure selection; `_display_attempt_number` emits attempt_selected if changed — acceptable; controller will show it) then `approve_requested.emit(int(n))`; `candidate_strip.compare_requested` → emit `compare_requested(self._selected_asset_id, int(n))` when asset selected.
  - `_request_approve`: target = `_approve_target_attempt_number()`; return if target None or target == approved attempt number; emit `approve_requested.emit(target)`.
  - `_update_actions`: compute `approved_number = self._approved_attempt_number(asset.id)`; `approve_target = self._approve_target_attempt_number()`; `approve_valid = has_asset and approve_target is not None and approve_target != approved_number`; use for action + details button. Keep generate/compare/revoke/next logic.
  - `_apply_read_only_state`: `self.candidate_strip.set_read_only(effective)`; call before `_update_actions`.
  - `clear_project`: clear strip/header/badge/host empty state; `viewer_empty_label.setVisible(True)`.
  - `assign` `asset_selected`/state unchanged; keep `viewer_preferences` behavior.

- [ ] **Step 4: Run tests**

  Run: `timeout 120s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production/test_workspace.py tests/ui/production/test_candidates.py -q`
  Expected: all pass.

- [ ] **Step 5: Commit**

  ```bash
  git add src/assetgen/ui/production/workspace.py tests/ui/production/test_workspace.py
  git commit -m "feat: show candidates in production workspace and wire selection"
  ```

---

### Task 3: Preview-first AttemptViewer, restructured details pane, and theme states

**Files:**
- Modify: `src/assetgen/ui/production/viewer.py`
- Modify: `src/assetgen/ui/production/details.py`
- Modify: `src/assetgen/ui/production/workspace.py` (pass approved flag in `_display_attempt_number`)
- Modify: `src/assetgen/ui/theme.py`
- Test: `tests/ui/production/test_viewer.py`, `tests/ui/production/test_details.py`, `tests/ui/test_theme.py`

**Interfaces:**
- Consumes: Task 2 `ProductionWorkspace._display_attempt_number`/`_approved_attempt_number`.
- Produces:
  - `AttemptViewer.summary_label` (`QLabel`, object `viewerSummaryLabel`), `AttemptViewer.details_button` (checkable `QPushButton` `"Details"`, object `viewerDetailsButton`), `AttemptViewer.metadata_panel` (`QWidget`, object `viewerMetadataPanel`, hidden by default). Existing `metadata_labels`, `canvas`, `filmstrip`, `filmstrip_container` unchanged in name/behavior.
  - `AssetDetailsPane.scroll_area` (`QScrollArea`), `actions_bar` (`QWidget`, object `detailsActionBar`), `attempt_status_label` (`QLabel`, object `attemptStatusLabel`, badge property), `attempt_key_labels` / `requirement_key_labels` dicts; `set_attempt(display, prompt_text=None, *, approved: bool | None = None)`.

- [ ] **Step 1: Update/add failing tests**

  In `tests/ui/production/test_viewer.py`:
  - `test_attempt_viewer_shows_all_metadata_and_selects_additional_images`: keep metadata label text assertions; add after show: `viewer.details_button.text() == "Details"`, `viewer.details_button.isChecked() is False`, `viewer.metadata_panel.isHidden()`, `viewer.summary_label.text()` contains `"Attempt 1"`, `"test/model"`, `"64x48"`; `viewer.details_button.click()` → `not viewer.metadata_panel.isHidden()`; click again → hidden. Canvas height assertion: show `viewer` at `resize(640, 520)` and after image load assert `viewer.canvas.height() >= 360`.
  - `test_attempt_viewer_single_attempt_filmstrip_navigates_all_images`: assert `viewer.canvas.height() >= 220` with 2-image filmstrip visible (viewer resized 500×420 → adjust resize to 640×520 if needed so numbers hold); keep all existing filmstrip assertions.
  - New `test_attempt_viewer_summary_and_collapsed_metadata_keep_canvas_large(qapp, make_store, asset_factory, add_attempt, wait_until)`: 1 attempt, resize(700, 560), show; assert `viewer.metadata_panel.isHidden()`, `viewer.canvas.height() >= 400`, `viewer.summary_label.text()` contains `"known ($0.0125)"` if cost set else `"unknown"`.

  In `tests/ui/production/test_details.py`:
  - `test_details_pane_displays_requirements_and_acceptance`: keep value assertions; add `details.scroll_area.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff`; requirements rendered as two-column rows: `details.requirement_key_labels["Target size"].text() == "Target size"`, `details.requirement_labels["Target size"].text() == "1200x1600"` (existing joined check still works because all values live in `requirement_labels`).
  - New `test_details_pinned_actions_and_selected_candidate_status(qapp, make_store, asset_factory, add_attempt)`: store A; `details = AssetDetailsPane(); details.resize(380, 620); details.show(); details.set_asset(store, "original", "A")`. Assert `details.actions_bar.isVisible()`, `details.generate_button.parentWidget() is details.actions_bar` (or `details.actions_bar.isAncestorOf(button)` for all four buttons), and action bar remains visible after scrolling `details.scroll_area.verticalScrollBar().setValue(...)`. `display = attempt_display(store, attempt2)`; `details.set_attempt(display, approved=True)` → `details.attempt_status_label.text() == "Approved candidate"`, property `"badge" == "approved"`, visible. `details.set_attempt(display, approved=False)` → `"Not approved"` and property `"badge" == "pending"`. `details.set_attempt(None)` → status label hidden.
  - Update `test_historical_attempt_prompt_and_details_are_read_only`: after `workspace.select_asset("BG01")` default candidate is latest attempt 3 → `not details.attempt_section.isHidden()`, `details.attempt_value_labels["Attempt"].text() == "3"`; keep subsequent `select_attempt(1/2/3)` and prompt assertions; adjust first hidden assertion accordingly. Also assert approval badge via workspace: in `test_workspace` or here create approved attempt and check `workspace.details.attempt_status_label.text() == "Approved candidate"` for the approved candidate and `"Not approved"` for another.

  In `tests/ui/test_theme.py`:
  - New `test_stylesheet_defines_badges_toolbar_and_action_footer_states(qapp)`: apply light then dark; assert `"QLabel[badge=\"approved\"]"` (or selector without spaces per implementation) is in stylesheet, `"detailsActionBar"` in stylesheet, `"QToolBar"` in stylesheet, and dark stylesheet differs; token checks unchanged.

- [ ] **Step 2: Run tests to verify failure**

  Run: `timeout 90s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production/test_viewer.py tests/ui/production/test_details.py tests/ui/test_theme.py -q`
  Expected: failures for missing attributes/metadata behavior/layout.

- [ ] **Step 3: Implement `viewer.py` changes**

  - Rebuild `AttemptViewer._build_ui` order: toolbar + stretch + `details_button` (checkable, object `viewerDetailsButton`, tooltip/accessible name, min height 28); `summary_label` (object `viewerSummaryLabel`, muted color via QSS/theme tokens; set text `"No image"` initially); `canvas` added with stretch 1 and `setMinimumHeight(200)`; `filmstrip_container` as before with `filmstrip.setMaximumHeight(84)` and icon `QSize(56, 56)` (keep container hidden until >1 images); `metadata_panel` wrapping the existing `QGridLayout` of 11 key/value rows, added to layout with stretch 0, `setVisible(False)`.
  - `details_button.toggled.connect(self.metadata_panel.setVisible)`.
  - Keep metadata labels creation identical (keys/object names unchanged).
  - `_update_metadata_labels`: in addition to label text, set `summary_label` to `f"Attempt {metadata.attempt_number} · {metadata.model} · {metadata.width}x{metadata.height} · {metadata.cost_text}"`.
  - `clear()`: `summary_label.setText("No image")`; keep metadata labels "—"; leave details toggle/hidden state unchanged.
  - Buttons keep text; add tooltips/accessible names and `setMinimumHeight(28)`; toolbar spacing 4 with margins 0.

- [ ] **Step 4: Implement `details.py` changes**

  - Outer layout: `QVBoxLayout(self)` margins 0 spacing 0; `self.scroll_area = QScrollArea(self)` widgetResizable, horizontal scrollbar policy `ScrollBarAlwaysOff`, frame NoFrame; content VBox margins 12 spacing 12; `outer.addWidget(self.scroll_area, 1)`; after it `self.actions_bar = QWidget(self)` object `detailsActionBar` with `QGridLayout` margins (8,8,8,8) spacing 6 containing Generate/Approve row 0 and Compare/Revoke approval row 1 (each column stretch 1; buttons size policy Expanding, min height 30); `outer.addWidget(self.actions_bar, 0)`. Remove the old action row from the scroll content and the trailing stretch.
  - Reorder scroll content: header → attempt_section → prompt_group → requirements_group → references_group.
  - Header: keep labels; `status_label` property `badge` updated in `set_asset` (`"approved"`/`"pending"`), repolish. Keep text `f"Status: {status_text}"`.
  - Requirement group: use `QGridLayout` (horizontal spacing 10, vertical spacing 3, column 0 stretch 0, column 1 stretch 1). For each key: key QLabel `f"{key}"` (muted style via objectName/theme QSS or setProperty `"muted"`), value label in `self.requirement_labels[key]` with text `"—"`, word wrap, selectable. Store key labels in `self.requirement_key_labels`. `_update_requirements` sets value labels to value only (keep `_requirement_values` dict). `clear_asset` sets value labels `"—"`.
  - Attempt section: title `"Selected candidate"`; `attempt_summary_label` bold; add `self.attempt_status_label` (object `attemptStatusLabel`, hidden by default); grid with muted key labels (`attempt_key_labels`) and value labels (`attempt_value_labels`) showing value only; keep `_ATTEMPT_KEYS` order; recorded prompt label + view (min height 90). `set_attempt(display, prompt_text=None, *, approved: bool | None = None)`: on None hide section/status label reset labels "—" as before; on display populate `_attempt_values`, summary `f"Attempt {n} — {model}"`, keys/values; if `approved is True`: status label text `"Approved candidate"`, property `"badge"="approved"`, visible; if `approved is False`: `"Not approved"`, badge `"pending"`, visible; if None: hidden. Repolish status label.
  - `set_asset`: keep all existing behavior (status, revoke tooltip, requirements, references, prompt, `set_attempt(None)`).
  - `clear_asset`: reset value labels; status label hidden; prompt etc. as before.

- [ ] **Step 5: Pass approved flag from workspace**

  In `ProductionWorkspace._display_attempt_number`: compute `approved = (self._approved_attempt_number(self._selected_asset_id) == attempt_number)` (guard None asset); call `self.details.set_attempt(display, approved=approved)`.

- [ ] **Step 6: Extend theme stylesheet in `theme.py`**

  Add (using existing `$tokens` placeholders, keep all tokens unchanged):
  - `QToolBar`, `QToolBar::separator`, `QToolButton` hover/pressed/disabled/focus, `QToolButton::menu-indicator` minimal.
  - `QPushButton:focus`, `QPushButton[danger="true"]` base/hover/disabled; `QPushButton` min-height 24px.
  - `QLabel[badge="approved"]` (background `$accent`, color `$on_accent`, border-radius 9px, padding 2px 8px, font-weight 600), `QLabel[badge="pending"]` (background `$surface_alt`, color `$text`, border 1px `$border`, same radius/padding).
  - `QLabel[muted="true"]`, `QLabel#viewerSummaryLabel`, `QLabel#candidateHintLabel`, `QLabel#candidateCountLabel` color `$text_muted`.
  - `QWidget#detailsActionBar { background-color: $surface; border-top: 1px solid $border; }`
  - `QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus { border: 2px solid $focus; }`; `QMenu` background `$surface_raised`, border `$border`, selected item `$selection`/`$on_selection`.

- [ ] **Step 7: Run tests**

  Run: `timeout 150s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production/test_viewer.py tests/ui/production/test_details.py tests/ui/test_theme.py tests/ui/production/test_workspace.py -q`
  Expected: all pass (update stale assertions only where this task deliberately changed behavior).

- [ ] **Step 8: Commit**

  ```bash
  git add src/assetgen/ui/production/viewer.py src/assetgen/ui/production/details.py src/assetgen/ui/production/workspace.py src/assetgen/ui/theme.py tests/ui/production/test_viewer.py tests/ui/production/test_details.py tests/ui/test_theme.py
  git commit -m "feat: make preview canvas dominant and restructure details pane"
  ```

---

### Task 4: Controller selection sync, end-to-end right-click approval, and geometry gate

**Files:**
- Modify: `src/assetgen/ui/production/controller.py`
- Test: `tests/ui/production/test_approval_flow.py`, `tests/ui/production/test_generation_flow.py`, `tests/ui/production/test_workspace.py` (geometry/integration tests), possibly `tests/ui/project/test_app_integration.py` (set switch viewer sync)

**Interfaces:**
- Consumes: Task 2 `workspace.attempt_selected`, `workspace.viewer_host`, `workspace.candidate_strip`, `workspace.viewer_empty_label`, `workspace.selected_attempt_number`; Task 3 `AttemptViewer` summary/metadata panel.
- Produces: `ProductionController._on_attempt_selected(attempt_number: int)`, updated `_attach_workspace`, `_on_asset_selected`, `_on_workspace_set_loaded`, approval success viewer sync.

- [ ] **Step 1: Write failing tests**

  In `tests/ui/production/test_approval_flow.py` (reuse `ModalDriver`, `approve_dialog`, `FakeProvider`):
  - `test_right_click_candidate_set_as_approved_switches_approval_and_marks_strip(qapp, make_store, asset_factory, add_attempt, approve_asset, wait_until)`:
    store asset A size (8,8); add attempts 1,2 (model test/model), approve attempt 2;
    `workspace = ProductionWorkspace(store=store)`; `workspace.select_asset("A")`;
    `controller = ProductionController(store, provider, workspace=workspace, actor="Operator")`; process events;
    assert `workspace.candidate_strip.approved_attempt_number() == 2`;
    `strip.select_attempt(1)`; wait until `controller.viewer.metadata().attempt_number == 1` and canvas image path ends with attempt 1's filename; assert `controller.viewer_stack.currentWidget() is controller.viewer`.
    `menu = strip.context_menu_for(1)`; `approve_action = next(a for a in menu.actions() if a.objectName() == "candidateSetApprovedAction")`; `assert approve_action.isEnabled()`;
    `captured = []`; `driver = ModalDriver(qapp)`; `driver.on(ApprovalDialog, approve_dialog(captured))`; `assert driver.run(approve_action.trigger) is True`; `assert len(captured) == 1 and "1" in captured[0].attempt_label.text()`;
    approval = ApprovalService(store).current_approval("original", "A"); assert `approval.attempt_number == 1`; export file bytes equal attempt 1 primary; events last `approval.granted` has previous_approval attempt 2;
    assert `strip.approved_attempt_number() == 1`; `strip.selected_attempt_number() == 1`; `workspace.selected_attempt_number == 1`; `workspace.details.attempt_status_label.text() == "Approved candidate"`; `workspace.viewer_status_badge.text() == "Approved"`; `workspace.details.status_label.text().endswith("Approved")`; `not workspace.approve_action.isEnabled()` (selected is approved); `controller.viewer.metadata().attempt_number == 1`; `build_asset_items(store, "original")` item for A has `approved_attempt_number == 1` and thumbnail source `"approved"` (after refresh).
  - `test_right_click_already_approved_and_read_only_never_call_service(qapp, make_store, asset_factory, add_attempt, approve_asset)`:
    asset A attempts 1,2; approve 2; workspace+controller; strip menu for 2: approve action disabled; trigger it; `controller.last_approval_dialog is None` and approval still 2. Then `workspace.mutation_gate.set_read_only(True, "read-only")`; menu for 1 approve disabled; trigger; no approval change, no dialog; selection of 1 still works and viewer updates.
  - `test_selection_and_set_switch_sync_viewer(qapp, make_store, asset_factory, add_attempt, approve_asset, wait_until)`:
    asset A attempts 1,2; approve 1; asset B attempts 1 (none approved); workspace+controller; select A → default viewer shows attempt 1 (approved); select B → viewer shows B attempt 1 (title/metadata asset B); switch back to A via `workspace.select_asset("A")` → viewer shows A attempt 1; open comparison A (target 2) then click candidate 1 → `controller.viewer_stack.currentWidget() is controller.viewer`, comparison cleared (`left_attempt is None`), viewer metadata attempt 1. Also `workspace.switch_set` to another set with an asset then `set_loaded` triggers `_on_asset_selected` for restored selection: create backup set with asset A attempt 1, switch, assert `controller.viewer.attempt.asset_id == "A"` and `controller.viewer.metadata().attempt_number == 1` after events. (Use separate store/sets; keep simple.)
  - Geometry gate: add `test_production_preview_canvas_is_large_in_main_window(qapp, tmp_path, make_store, asset_factory, add_attempt, approve_asset)` in `tests/ui/production/test_workspace.py`:
    store with A, 3 attempts (distinct images 64×64), approve 2; settings `AppSettings.load(tmp_path/"settings.json")`; `window = MainWindow(settings=settings, credentials=CredentialService(env={}, keyring_backend=None))`; `window.resize(1440, 900)`; `window.set_project(store)`; `window.show()`; `qapp.processEvents()`; `ws = window.production_workspace`; `ws.select_asset("A")`; wait until `window.production_controller.viewer.canvas.has_image`; process events; `ctrl = window.production_controller`; assert `ctrl.viewer.metadata_panel.isHidden()`; `ctrl.viewer.canvas.height() >= 300`; `ctrl.viewer.canvas.height() >= 0.55 * ctrl.viewer_stack.height()`; `ws.candidate_strip.isVisible()` and `ws.candidate_strip.height() <= 220`; `ctrl.viewer_stack.currentWidget() is ctrl.viewer`; `ws.splitter.widget(1) is ws.center_pane`; `ws.viewer_host.layout().count() == 1` (center panel only, no leftover placeholder/stretches). Clean up window.close()/store.

  Update existing tests only if genuinely broken by new default behavior (e.g. `test_controller_asset_switch_exits_and_clears_stale_comparison` still passes; `test_controller_confirmed_generation...` still passes because generation selects new attempt). If a test asserts `workspace.selected_attempt_number` after selecting an asset where approved attempt exists, ensure expectation matches default approved-first selection (check `test_generation_flow`, `test_app_integration`, `test_close_during_generation`).

- [ ] **Step 2: Run tests to verify failure**

  Run: `timeout 120s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production/test_approval_flow.py -q`
  Expected: new tests fail because controller does not connect `attempt_selected`, geometry fails, right-click flow not synced.

- [ ] **Step 3: Implement controller changes**

  - `_attach_workspace`: connect `workspace.attempt_selected.connect(self._on_attempt_selected)`; insert `self.center_panel` into `workspace.viewer_host.layout()` with `addWidget(self.center_panel, 1)`; hide `workspace.viewer_empty_label` (`setVisible(False)`); keep choose model action menu/toolbar wiring; keep `_apply_workspace_viewer_preferences`/`_sync_queue_controls`; if `workspace.selected_asset_id`: call `self._on_asset_selected(...)`.
  - `dispose`: disconnect `attempt_selected` → `_on_attempt_selected` (guard missing attr/signal with try/except like existing).
  - `_on_asset_selected(asset_id)`: after clearing comparison and setting stack viewer, list attempts; if none clear viewer/offer/button and return; determine target: `number = getattr(self.workspace, "selected_attempt_number", None)`; pick matching attempt, else approved attempt from `self.approval_service.current_approval(set_id, asset_id)`, else `attempts[-1]`; set `_current_attempt`, `viewer.show_attempt(store, set_id, target, image_index=0)`, `_offer_comparison_for(asset_id, target, attempts)`.
  - `_on_attempt_selected(attempt_number)`: if `_updating_workspace` or `_disposed` return; asset_id = workspace selected asset or `_selected_asset_id`; if none return; set_id = active; attempts = AttemptRecorder(store).list(set_id, asset_id) (catch AssetGenError → return); target = next matching attempt_number; if none return; set `_selected_asset_id`, `_current_attempt`; `self.comparison.clear()`, `self.viewer_stack.setCurrentWidget(self.viewer)`, clear `_comparison_asset_id/_comparison_attempt_number`; `viewer.show_attempt(store, set_id, target, image_index=0)`; `_offer_comparison_for(asset_id, target, attempts)`.
  - `_on_workspace_set_loaded(_set_id)`: apply viewer preferences, then if `workspace.selected_asset_id`: `self._selected_asset_id = ...`; call `self._on_asset_selected(selected)` (if workspace had no selected asset, clear viewer/comparison/offer/button + stack viewer).
  - `request_approval` success path: after workspace refresh/select asset/select attempt, set `_current_attempt = attempt`; `self.viewer.show_attempt(self.store, set_id, attempt, image_index=0)`; keep `_offer_comparison_for(asset.id, attempt, attempts)`; emit `approval_completed` as before. Ensure `workspace.refresh()` rebuilds candidate strip and header badge (workspace does). In `request_revoke` success, after refresh call `_on_asset_selected(asset.id)` to resync viewer/strip? Workspace refresh reloads strip/details; viewer stays on approved attempt; comparison offer baseline may change (no longer approved); call `_offer_comparison_for` maybe; simplest call `_on_asset_selected(asset.id)` after refresh to resync; but careful: `_on_asset_selected` clears comparison and shows target = workspace selected attempt; fine. In `_on_generation_success` existing code already shows record; ensure workspace strip rebuilt after refresh; `select_attempt(record.attempt_number)` called while `_updating_workspace=True`, then viewer show; also call `_offer_comparison_for` (existing). Keep `_sync_queue_controls`.
  - `_on_approve_requested_signal(attempt_number)`: unchanged (`request_approval(self._workspace_selected_asset(), int(attempt_number))`).
  - Ensure `_current_attempt` and `_selected_asset_id` updated.

- [ ] **Step 4: Run targeted tests**

  Run: `timeout 240s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production/test_approval_flow.py tests/ui/production/test_generation_flow.py tests/ui/production/test_workspace.py tests/ui/production/test_close_during_generation.py tests/ui/project/test_app_integration.py -q`
  Expected: all pass (update stale expectations only where behavior intentionally changed; document each in report).

- [ ] **Step 5: Commit**

  ```bash
  git add src/assetgen/ui/production/controller.py tests/ui/production/test_approval_flow.py tests/ui/production/test_generation_flow.py tests/ui/production/test_workspace.py tests/ui/project/test_app_integration.py
  git commit -m "feat: sync candidate selection and right-click approval through controller"
  ```

---

### Task 5: Compact shell chrome, documentation, and screenshot verification

**Files:**
- Modify: `src/assetgen/ui/main_window.py`
- Modify: `README.md`
- Test: `tests/ui/test_shell.py`, `tests/ui/project/test_app_integration.py` (only if affected)

**Interfaces:**
- Consumes: all prior task widgets; existing `MainWindow` attributes/signals.
- Produces: two-row header/toolbar layout in `MainWindow._build_ui`; minimum window size 1000×700; updated README.

- [ ] **Step 1: Add/adjust shell tests**

  - In `tests/ui/test_shell.py`, add `test_main_window_compacts_header_navigation_and_status_rows(qapp, tmp_path)`: create MainWindow with settings/credentials; `window.show(); qapp.processEvents()`. Assert `window.minimumWidth() == 1000 and window.minimumHeight() == 700`; assert key widgets exist, are visible, and belong to the window: `title_label`, `project_label`, `theme_selector`, `open_settings_button`, all four `navigation_buttons`, `set_selector`, `progress_label`, `model_label`, `activity_label`, `session_cost_label`, `project_cost_label`; assert the vertical span from top of `title_label` to bottom of `project_cost_label` is less than 160 px (two compact rows) and the four navigation buttons share the same y-center (±2 px) as the `set_selector` row (second row) — using `mapTo(window, QPoint(0,0))`.
  - Run existing shell tests; adjust only assertions broken by layout (none expected).

- [ ] **Step 2: Run test to verify failure**

  Run: `timeout 60s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/test_shell.py -q -k compacts`
  Expected: fails on minimum size / span.

- [ ] **Step 3: Implement MainWindow two-row chrome**

  - `_build_ui`: change min size to `(1000, 700)`, `resize(1200, 800)` stays. Build:
    - row1 `QHBoxLayout`: `title_label`, `project_label`, `addStretch(1)`, `QLabel("Theme:")`, `theme_selector`, `open_settings_button`.
    - row2 `QHBoxLayout`: add navigation buttons (same loop/object names/order), `addSpacing(12)`, `self.top_bar = QWidget` with `QHBoxLayout` zero margins spacing 10 containing `QLabel("Set:")`, `set_selector`, `progress_label`, `model_label`, `activity_label`, `session_cost_label`, `project_cost_label` (stretch 1); add `top_bar` with stretch 1 to row2; `layout.addLayout(row2)`.
    - Keep `read_only_banner` below both rows; content stack after.
  - Ensure `_populate_set_selector`, `_update_top_bar`, read-only banner, settings dialog, theme selector all still work (widgets same attributes).
  - `README.md`: update "Desktop usage" Production bullet + "Review and workspace overview" Production bullet to describe: candidate strip under the preview listing every attempt with the approved candidate marked Approved; click to preview large; right-click → Set as approved (with approval summary); metadata collapsed behind Details; pinned action footer; persisted selected candidate. Keep accurate commands/behavior elsewhere.

- [ ] **Step 4: Run shell + integration tests**

  Run: `timeout 240s env QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/test_shell.py tests/ui/project/test_app_integration.py -q`
  Expected: all pass.

- [ ] **Step 5: Offscreen screenshot verification (manual, by controller)**

  Render the demo project (scratch script at `~/.hermes/cache/scratch/screenshot_ui.py`) at 1440×900 and inspect with vision: preview canvas fills the center, candidate strip shows 3 attempts with Approved badge on attempt 2, right inspector actions pinned, no horizontal scrollbar; then capture after `select_attempt(1)` and light/dark theme. Record results in the task report/ledger.

- [ ] **Step 6: Commit**

  ```bash
  git add src/assetgen/ui/main_window.py README.md tests/ui/test_shell.py
  git commit -m "feat: compact shell chrome and document candidate workflow"
  ```

---

### Final verification (controller, after all tasks)

- [ ] Run the full offscreen suite: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q` (expected duration ~10–15 min; run in background with notification if needed). All tests pass, skips only for absent external checkout.
- [ ] Run acceptance harness: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m assetgen --acceptance-report <scratch dir>`; exit 0.
- [ ] Run packaged gate if dist is stale? Spec verification says packaged acceptance gate: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/e2e/test_packaged.py -v` (builds if stale).
- [ ] Generate before/after screenshots at 1440×900 (light and dark), inspect with vision, and report absolute paths to the user.
