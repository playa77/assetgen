# AssetGen Settings and Model Picker Fix — Design

**Date:** 2026-12-22
**Status:** Approved for implementation (autonomous plan-and-implement request)

## Intent

Two related operator-facing gaps in the AssetGen desktop app:

1. The **Production → Choose model…** menu item and toolbar button appear to do
   nothing when clicked. The operator cannot tell whether the click failed, is
   loading, or needs configuration.
2. Application settings (provider, endpoint, default model, API key, theme,
   external viewer) are either scattered across the Project workspace, hardcoded,
   or absent. There is no single Settings window where the operator can inspect
   and change them.

Both must be fixed in one build so every Settings field has a live consumer.

## Goals

- Clicking **Choose model…** always produces a visible outcome: the model picker
  opens, or an error/loading status is shown in the UI. It must never fail
  silently or freeze the window while fetching the live catalog.
- A single application-level **Settings** window, reachable from the persistent
  header with or without a project open, edits all operator-configurable
  application settings:
  - provider selection (OpenRouter is the only version-one provider),
  - API endpoint / base URL (blank uses the OpenRouter default),
  - default model ID (the persisted `model_id`),
  - OpenRouter API key (hidden field, optional OS keyring remember, clear,
    source status; never written to settings JSON),
  - theme (system/light/dark),
  - external viewer command.
- Saving Settings validates every field, persists atomically, preserves unknown
  settings fields, never writes secrets to JSON, and applies changes live:
  theme updates, default model updates the top bar/controller, viewer updates
  the Project tab, and provider/endpoint/key changes invalidate the cached
  provider, catalog, and generation service.
- Existing behavior and the nine acceptance scenarios keep passing.

## Non-goals

- Adding providers other than OpenRouter. The provider setting is persisted and
  consumed by the provider factory, but the UI offers only OpenRouter; unknown
  provider IDs fail with a clear error.
- Arbitrary OpenAI-compatible endpoints that do not implement the OpenRouter
  Images API. The endpoint field is a base-URL override for the OpenRouter
  provider (for example a proxy or mirror).
- Editing window geometry, recent projects, per-project external target roots,
  workspace selection/filters, or other internal persisted state in Settings.
- Changing the four top-level workspaces or the project metadata format.

## Constraints

- Core modules outside `assetgen.ui` must not import Qt.
- Project metadata never contains an API key or machine-specific settings.
- `settings.json` remains strict JSON with owner-only permissions, atomic writes,
  unknown-field merge, secret-field stripping, and a schema that accepts older
  files missing new fields (defaults applied; saving writes the new fields).
- API key precedence remains environment `OPENROUTER_API_KEY` > OS keyring >
  hidden per-session value. The Settings UI must never display the key.
- Every Settings field must have a consumer wired in this same build.
- PySide6/offscreen tests: no real network, keyring, or paid calls; modal
  dialogs handled by the existing `ModalDriver` pattern; no blocking dialogs in
  test paths.
- Keep URL validation in one shared core helper used by both settings validation
  and the OpenRouter provider.

## Approaches considered

### Settings surface

- **A. Fifth top-level destination.** Consistent with the four workspaces, but
  the landing screen has no project and the shell's navigation is specified and
  tested as four destinations; adding a fifth breaks that contract and hides
  Settings when no project is open.
- **B. Application-level Settings dialog opened from the persistent header.**
  Works on the landing screen and inside a project, keeps the four workspaces,
  is a focused window, and avoids mixing app settings with project metadata.
  **Chosen.**
- **C. Extend only the Project workspace Settings tab.** Unavailable before a
  project is opened, mixes project rename with machine/application settings, and
  does not solve API-key/provider setup on first launch. Rejected.

### Provider/endpoint persistence

- **A. Add `provider` and `base_url` to `AppSettings`**, validated by a shared
  domain helper and consumed by a provider factory used by the shell.
  Future-proof without touching project data. **Chosen.**
- **B. Keep endpoint hardcoded and only expose the API key.** Does not satisfy
  the request to edit provider/endpoint.
- **C. Store provider/endpoint in project metadata.** Violates the existing
  machine-specific-settings boundary and would travel with projects. Rejected.

### Model picker fix

- **A. Only wrap the existing synchronous call in try/except.** Fixes the silent
  failure but still blocks the GUI thread on a 60 s catalog fetch with retries.
- **B. Surface all failures and fetch the catalog in a background job for the
  menu/toolbar action**, keeping the synchronous `open_model_picker` API for
  direct controller callers/tests (with error handling). Loading shows a status,
  success opens the picker on the GUI thread, failure shows the error label.
  **Chosen.**

## Design

### 1. Shared provider configuration (`src/assetgen/domain/provider_config.py`)

- Constants: `DEFAULT_PROVIDER = "openrouter"`, `SUPPORTED_PROVIDERS = ("openrouter",)`,
  `DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"`.
- `validate_provider(value: object) -> str`: must be a non-empty string without
  control characters and in `SUPPORTED_PROVIDERS`; raises `ValidationFailed`.
- `normalize_base_url(value: object, *, field_name: str = "base_url") -> str`:
  the existing OpenRouter URL rules (non-empty HTTP(S) URL, no query, fragment,
  credentials, or whitespace/control characters; trailing `/` stripped).
  Raises `ValidationFailed` with the same wording the provider already uses.
- `openrouter.py` imports `normalize_base_url` and aliases
  `DEFAULT_BASE_URL = DEFAULT_OPENROUTER_BASE_URL`, removing its duplicate
  private implementation.

### 2. Application settings (`src/assetgen/project/settings.py`)

- New fields with backward-compatible defaults:
  - `provider: str = "openrouter"`
  - `base_url: str | None = None` (None means the provider default endpoint)
- `_KNOWN_FIELDS` gains `"provider"` and `"base_url"`; `load()` validates them
  when present (missing → defaults) and raises `IntegrityError` on invalid
  values; `save()` validates and writes both fields along with existing fields.
- Blank/whitespace `base_url` normalizes to `None`; non-blank values are
  normalized with `normalize_base_url`.
- Existing unknown-field merge and secret stripping stay unchanged.

### 3. Provider factory and credentials

- New `src/assetgen/generation/provider_factory.py`:
  `build_provider(settings: AppSettings | None, credentials: CredentialService) -> ImageProvider`.
  - Rejects unsupported `provider` values with `AssetGenError`.
  - Requires a key from `credentials.get_openrouter_key()`; the error text points
    to environment, keyring, or **Settings** (not the old Project page).
  - Constructs `OpenRouterProvider(key, UrllibTransport(), base_url=...)` with
    `settings.base_url or DEFAULT_OPENROUTER_BASE_URL`.
- `MainWindow._default_provider_factory` delegates to `build_provider`.
- `CredentialService.openrouter_key_source() -> str | None` returns
  `"environment"`, `"keyring"`, `"session"`, or `None` using the same precedence
  without exposing the key. The Settings dialog uses it for status text.

### 4. Settings controller and dialog

- `SettingsController` gains
  `update_application_settings(*, provider, base_url, model_id, theme, viewer) -> dict[str, Any]`
  (or equivalent single atomic update): validates all values first, writes the
  merged settings once, rolls back in-memory fields if the save raises, and
  returns the normalized values. Existing `set_theme`, `set_viewer`,
  `update_window_state`, recent-project methods remain.
- New `src/assetgen/ui/settings_dialog.py` — `SettingsDialog(QDialog)`,
  non-modal, parented to the main window, with object names for tests:
  - **Provider** group: `provider_combo` (OpenRouter, data `"openrouter"`),
    `base_url_edit` (blank = default endpoint, placeholder shows the default),
    hint label naming the default URL.
  - **API key** group: precedence info label, `api_key_edit` (password echo,
    cleared after save), `api_key_remember` checkbox, `api_key_save_button`,
    `api_key_clear_button`, `api_key_status_label` showing the source or "not
    configured" and never the key.
  - **Default model** group: `default_model_edit` (model ID or blank),
    `clear_default_model_button`.
  - **Appearance** group: `theme_combo` (System/Light/Dark data
    `system`/`light`/`dark`).
  - **External viewer** group: `viewer_edit` (blank uses system opener).
  - `error_label` (inline validation/error text, hidden when empty),
    `save_button` ("Save settings"), `close_button` ("Close").
  - Signals: `settings_applied = Signal()`, `provider_settings_changed = Signal()`,
    `credentials_changed = Signal()`.
  - `load_values()` reloads fields from `AppSettings`/`CredentialService` and
    refreshes status. `save_settings()` validates provider/base_url/model/theme/
    viewer, saves atomically; on failure shows the error and writes nothing. If
    the API-key field is non-empty it also saves the key with the remember flag
    and clears the field; empty field leaves the existing key untouched.
    Emits `settings_applied`; emits `provider_settings_changed` if
    provider/base_url changed; emits `credentials_changed` when key saved/cleared.
  - `save_api_key()` / `clear_api_key()` persist immediately, refresh status,
    emit `credentials_changed`; `api_key_status_text()` returns status text.

### 5. MainWindow integration (`src/assetgen/ui/main_window.py`)

- Persistent header gains a `Settings…` button (`openSettingsButton`,
  accessible name, Ctrl+, shortcut) next to the theme selector; it works on the
  landing screen and with a project open. `open_settings_dialog()` reloads
  values, shows/raises the dialog (non-modal), and returns it.
- The old Project-page API-key group is removed; Settings is the single editor.
  MainWindow keeps `set_credentials`, `_refresh_api_key_status`,
  `save_api_key`, `clear_api_key`, `api_key_status_text` delegating to the
  dialog/service for compatibility.
- On `settings_applied`: apply/persist the chosen theme to the header selector
  and `ThemeManager` (without re-saving), sync the Project workspace viewer
  field, call `production_controller.apply_default_model(settings.model_id)`,
  and refresh the top bar.
- On `provider_settings_changed` or `credentials_changed`: call
  `production_controller.invalidate_provider()` so the next catalog fetch or
  generation rebuilds the provider/catalog/generation service from the new
  settings.
- Header theme changes update the dialog's theme combo when present (blocked
  signals). Project workspace viewer saves also update the dialog on next open.

### 6. Model picker fix (`src/assetgen/ui/production/controller.py`)

- `ProductionController.invalidate_provider()` clears `_provider` (only when a
  factory is configured), `_catalog`, and `_generation_service`.
- `ProductionController.apply_default_model(model_id: str | None)` updates
  `_chosen_model_id`, clears `_chosen_model` when its ID differs, and emits
  `model_changed` when the ID changed.
- `open_model_picker(...)` (synchronous API used by tests/direct callers) wraps
  provider/catalog/picker creation and `present_model()` in error handling: on
  any `Exception`, sets `_set_error(f"Model selection unavailable: {exc}")`,
  status "Model catalog unavailable.", and returns `None` instead of letting the
  exception escape a Qt slot.
- New `request_model_picker(asset_id=None, *, initial_model_id=None) -> bool`
  used by the Choose model action/toolbar (and available for callers):
  - Refuses when read-only (same error as before).
  - Prepares asset/prompt/references with the existing helper (refactor shared
    with `open_model_picker`).
  - If the catalog is already loaded, presents the picker synchronously.
  - Otherwise builds the catalog (catching provider-factory errors such as a
    missing API key and showing them), then runs `catalog.models()` in a
    `JobController` background job with the Choose model action as the disabled
    control, status "Loading model catalog…". On success it presents the picker
    on the GUI thread; on failure it shows "Model catalog unavailable: …" in the
    error label and status. Re-entry while loading is refused with a status
    message. After picker completion/close, the action is restored.
- The Choose model action connects to `request_model_picker`; existing
  `open_model_picker` behavior (including settings persistence and
  `model_changed`) is reused by the picker presentation path.

### 7. Tests and docs

- New/updated tests cover:
  - settings load/save defaults, new fields, validation, migration, unknown
    fields, secret stripping;
  - provider factory selection/endpoint/missing-key errors and key source;
  - Settings dialog open/load/save, validation failures, API key hidden/keyring/
    env precedence/clear, theme/model/viewer live updates, provider cache
    invalidation, landing-screen availability, persistence across relaunch;
  - Choose model action: missing-key error surfaced, provider error surfaced,
    async catalog load with visible loading status and non-blocking UI, picker
    opens and persists selection, cached catalog reused.
- Update existing tests that asserted the old exact settings dict, Project-page
  API key widgets, or synchronous menu-action modal behavior.
- Update README (Desktop usage / settings section) and development guide where
  behavior changed.

### 8. Catalog job lifecycle and concurrency (builder-check rulings)

- The model catalog fetch uses a **dedicated** `JobController` owned by
  `ProductionController` (parented to the window when one is available so a
  late running fetch cannot keep a disposed controller alive), never the shared
  generation/job queue. A catalog fetch therefore cannot block a queued
  generation behind a 60 s HTTP call, a running generation cannot strand the
  Choose model action, and an in-flight catalog fetch does not trigger the
  generation-worded `CloseDuringJobDialog` on window close.
- `ProductionController` tracks a monotonic request token, the pending picker
  context, and the active catalog job id. `dispose()` marks the controller
  disposed, cancels a queued catalog job, increments the token, and clears the
  pending context; `invalidate_provider()` does the same for a pending catalog
  load before clearing `_provider`/`_catalog`/`_generation_service`. Success or
  failure callbacks verify the controller is not disposed and the token/job id
  still matches before touching the UI, so a late result after project
  close/switch or a settings change is silently ignored (no modal picker for a
  defunct controller).
- Re-entry while a request is pending is refused with status "Model catalog is
  already loading."; the Choose model action is disabled via `run_with_control`
  for the duration and restored on terminal outcomes.

### 9. Non-modal Settings dialog synchronization (builder-check rulings)

- The Settings dialog stays non-modal, so the operator can change the model via
  Choose model… or save the viewer from the Project tab while it is open. The
  dialog tracks a dirty flag per editable field (provider, base URL, default
  model, theme, viewer), cleared by `load_values()` and after a successful save.
- MainWindow pushes external changes into the dialog through
  `sync_default_model(model_id)`, `sync_viewer(viewer)`, and
  `sync_theme(mode)`, which update only non-dirty fields (signals blocked) so a
  later Save cannot silently revert a change made elsewhere. `ProjectWorkspace`
  emits a new `viewer_preference_changed = Signal(str)` when it saves the
  viewer preference so MainWindow can forward it. User-edited (dirty) fields
  keep the operator's pending value until Save.
- MainWindow owns one persistent `SettingsDialog` created eagerly during
  `__init__` when `settings` is available (hidden until opened). `set_credentials`
  rebinds the dialog's credential service; `open_settings_dialog()` reloads
  values and shows/raises the dialog. Compatibility methods on MainWindow
  (`save_api_key`, `clear_api_key`, `api_key_status_text`,
  `_refresh_api_key_status`) delegate to the dialog/credential service; the old
  Project-page API-key widgets are removed and their tests move to the dialog.

## Decisions made autonomously

- Settings is a non-modal dialog from the header, not a fifth workspace or a
  Project tab (rationale in Approaches).
- Default model is an editable model-ID field plus Clear, not a catalog browser
  inside Settings; the live catalog browser remains the Choose model picker.
- Provider selection exposes OpenRouter only; endpoint is a base-URL override.
- The synchronous `open_model_picker` API is preserved for existing tests and
  direct callers, while the menu/toolbar action uses the background catalog
  load; all paths surface errors visibly.
