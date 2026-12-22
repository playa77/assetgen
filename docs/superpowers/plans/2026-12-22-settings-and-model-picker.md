# AssetGen Settings and Model Picker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the silently failing Production "Choose model…" action and add an application-level Settings dialog that edits provider/endpoint, default model, API key, theme, and external viewer settings with live, persisted effect.

**Architecture:** Core validation and provider construction move into Qt-free modules (`domain/provider_config.py`, `generation/provider_factory.py`). `AppSettings` gains `provider` and `base_url` with backward-compatible defaults. `SettingsController` performs atomic validated updates; a new non-modal `SettingsDialog` owns the UI and MainWindow wires it into the persistent header, applying changes live and invalidating the production controller's provider/catalog cache. The model picker action surfaces all errors and fetches the live catalog in a dedicated background job owned by `ProductionController`, with stale-result guards.

**Tech Stack:** Python 3.11+ (developed on 3.14), PySide6, Pillow, platformdirs, keyring, pytest/pytest-qt (offscreen).

**Spec:** `docs/superpowers/specs/2026-12-22-settings-and-model-picker-design.md`

## Global Constraints

- Core modules outside `assetgen.ui` must never import Qt.
- No new runtime or dev dependencies; keep Python >= 3.11 compatibility.
- `settings.json` remains strict JSON, atomic-write, owner-only permissions, unknown-field merge, and secret-field stripping; older files without `provider`/`base_url` load with defaults and saving writes the new fields.
- API key precedence stays environment `OPENROUTER_API_KEY` > OS keyring > hidden per-session value; the key is never written to settings/project files, never shown in labels, and never included in error messages.
- Keep the four navigation destinations and four Project workspace tabs (acceptance asserts `tabs.count() == 4`).
- Tests never make real network/keyring/paid calls; use `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest`.
- Update obsolete tests to the new UI rather than restoring removed widgets; do not delete tests.
- All nine acceptance scenarios and the full suite must keep passing.

## Review Focus

1. **Choose model with no API key / provider failure:** clicking the menu action or toolbar button must show an error in the Production error label and status, keep the action usable afterwards, and never print an unhandled exception from a Qt slot.
2. **Catalog fetch lifecycle:** a catalog load in flight when the project is closed/switched (`dispose`) or provider settings change (`invalidate_provider`) must not open a modal picker or touch a disposed controller; a second click while loading must not start a duplicate fetch; a cached catalog must not re-fetch.
3. **Invalid Settings input:** an invalid endpoint/base URL (or invalid model ID/provider/theme) must show an inline error and leave `settings.json` byte-for-byte unchanged.
4. **Non-modal Settings edits racing external changes:** while the dialog is open, a model chosen via the picker or a viewer saved from the Project tab must be reflected in non-dirty dialog fields and must not be silently reverted by Save; dirty user-edited fields keep the user's text.
5. **API key lifecycle:** hidden password echo, remember-in-keyring vs session-only, clear, environment precedence, keyring-unavailable fallback, status source text without the secret, and zero secret leakage to `settings.json` or any file under the temp tree.

---

### Task 1: Shared provider configuration and new AppSettings fields

**Files:**
- Create: `src/assetgen/domain/provider_config.py`
- Modify: `src/assetgen/generation/openrouter.py` (replace `DEFAULT_BASE_URL` literal and `_normalize_base_url` with shared helper; keep `DEFAULT_BASE_URL` exported)
- Modify: `src/assetgen/project/settings.py`
- Test: `tests/domain/test_provider_config.py` (create)
- Test: `tests/project/test_settings.py` (modify)

**Interfaces:**
- Consumes: `assetgen.domain.errors.ValidationFailed`
- Produces:
  - `DEFAULT_PROVIDER = "openrouter"`
  - `SUPPORTED_PROVIDERS = ("openrouter",)`
  - `DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"`
  - `validate_provider(value: object) -> str`
  - `normalize_base_url(value: object, *, field_name: str = "base_url") -> str`
  - `AppSettings.provider: str` (default `"openrouter"`)
  - `AppSettings.base_url: str | None` (default `None`; blank normalizes to `None`)

- [ ] **Step 1: Write the failing tests**

Create `tests/domain/test_provider_config.py`:

```python
"""Tests for shared provider/endpoint configuration validation."""

from __future__ import annotations

import pytest

from assetgen.domain.errors import ValidationFailed
from assetgen.domain.provider_config import (
    DEFAULT_OPENROUTER_BASE_URL,
    DEFAULT_PROVIDER,
    SUPPORTED_PROVIDERS,
    normalize_base_url,
    validate_provider,
)


def test_constants_and_provider_validation():
    assert DEFAULT_PROVIDER == "openrouter"
    assert SUPPORTED_PROVIDERS == ("openrouter",)
    assert DEFAULT_OPENROUTER_BASE_URL == "https://openrouter.ai/api/v1"
    assert validate_provider("openrouter") == "openrouter"
    for bad in ("", "   ", "other", "open\nrouter", 42, None):
        with pytest.raises(ValidationFailed):
            validate_provider(bad)


def test_normalize_base_url_normalizes_and_rejects_malformed_urls():
    assert (
        normalize_base_url("https://gateway.example.invalid/api/v1/")
        == "https://gateway.example.invalid/api/v1"
    )
    for bad in (
        "",
        "not-a-url",
        "ftp://example.invalid/api/v1",
        "http://example.invalid/api/v1?x=1",
        "http://example.invalid/api/v1#frag",
        "https://user:pw@example.invalid/api/v1",
        "https://example.invalid/api v1",
        42,
        None,
    ):
        with pytest.raises(ValidationFailed):
            normalize_base_url(bad)
```

In `tests/project/test_settings.py`, update `test_load_missing_settings_returns_defaults_and_save_creates_file` to assert:

```python
    assert settings.provider == "openrouter"
    assert settings.base_url is None
```

set `settings.provider = "openrouter"` and
`settings.base_url = "https://gateway.example.invalid/api/v1/"` before `save()`,
include `"provider": "openrouter"` and
`"base_url": "https://gateway.example.invalid/api/v1"` in the exact data dict,
and assert the reloaded values.

Add a new test:

```python
def test_provider_and_base_url_defaults_migration_and_validation(tmp_path: Path):
    path = tmp_path / "old.json"
    path.write_text(dumps_json({"theme": "light"}), encoding="utf-8")
    settings = AppSettings.load(path)
    assert settings.provider == "openrouter"
    assert settings.base_url is None
    settings.save()
    data = loads_json(path.read_text(encoding="utf-8"))
    assert data["provider"] == "openrouter"
    assert data["base_url"] is None

    path.write_text(dumps_json({"provider": "other"}), encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    path.write_text(dumps_json({"base_url": "ftp://bad"}), encoding="utf-8")
    with pytest.raises(IntegrityError):
        AppSettings.load(path)

    blank_path = tmp_path / "blank.json"
    blank_path.write_text(dumps_json({"base_url": "   "}), encoding="utf-8")
    assert AppSettings.load(blank_path).base_url is None

    save_path = tmp_path / "save.json"
    settings = AppSettings.load(save_path)
    settings.base_url = "   "
    settings.save()
    assert AppSettings.load(save_path).base_url is None
    settings.base_url = "not-a-url"
    with pytest.raises(ValidationFailed):
        settings.save()
    settings.provider = "other"
    with pytest.raises(ValidationFailed):
        settings.save()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/domain/test_provider_config.py tests/project/test_settings.py -q`
Expected: FAIL because `provider_config` does not exist and `AppSettings` lacks the new fields.

- [ ] **Step 3: Implement the shared helper and settings fields**

Create `src/assetgen/domain/provider_config.py` with the constants and validators. `normalize_base_url` keeps the exact rules from `openrouter._normalize_base_url`: non-empty string, no whitespace, no control chars, `urlsplit` scheme `http`/`https`, non-empty netloc, no query/fragment/username/password; strips trailing `/`. Use `field_name` in `ValidationFailed` messages.

In `openrouter.py`, import `DEFAULT_OPENROUTER_BASE_URL` and `normalize_base_url` from `assetgen.domain.provider_config`; set `DEFAULT_BASE_URL = DEFAULT_OPENROUTER_BASE_URL`; delete the private `_normalize_base_url`; constructor calls `normalize_base_url(base_url)`.

In `settings.py`: add `"provider"`, `"base_url"` to `_KNOWN_FIELDS`; add validation helpers (`provider` via `validate_provider`, `base_url` None for `None`/blank string else `normalize_base_url`); add `provider: str = "openrouter"` and `base_url: str | None = None` constructor params/attributes; validate in `load()` and `save()`; write both keys in `save()`; update in-memory normalized values after save.

- [ ] **Step 4: Run tests to verify they pass**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/domain/test_provider_config.py tests/project/test_settings.py tests/generation/test_openrouter.py -q`
Expected: PASS (existing OpenRouter URL validation tests must still pass through the shared helper).

- [ ] **Step 5: Commit**

```bash
git add src/assetgen/domain/provider_config.py src/assetgen/generation/openrouter.py src/assetgen/project/settings.py tests/domain/test_provider_config.py tests/project/test_settings.py
git commit -m "feat: add provider and endpoint application settings"
```

---

### Task 2: Provider factory, credential key source, and MainWindow provider wiring

**Files:**
- Create: `src/assetgen/generation/provider_factory.py`
- Modify: `src/assetgen/project/secrets.py`
- Modify: `src/assetgen/ui/main_window.py` (`_default_provider_factory` only in this task)
- Test: `tests/generation/test_provider_factory.py` (create)
- Test: `tests/project/test_secrets.py` (modify)
- Test: `tests/ui/test_shell.py` (add one provider-factory test)

**Interfaces:**
- Consumes: `AppSettings.provider`, `AppSettings.base_url`, `CredentialService.get_openrouter_key()`, `OpenRouterProvider`, `UrllibTransport`
- Produces:
  - `build_provider(settings: AppSettings | None, credentials: CredentialService) -> ImageProvider`
  - `CredentialService.openrouter_key_source() -> str | None` returning `"environment"`, `"keyring"`, `"session"`, or `None`

- [ ] **Step 1: Write the failing tests**

Create `tests/generation/test_provider_factory.py`:

```python
"""Tests for building the image provider from application settings."""

from __future__ import annotations

import pytest

from assetgen.domain.errors import AssetGenError
from assetgen.domain.provider_config import DEFAULT_OPENROUTER_BASE_URL
from assetgen.generation.openrouter import OpenRouterProvider
from assetgen.generation.provider_factory import build_provider
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings


def _credentials(key: str | None = "test-key") -> CredentialService:
    service = CredentialService(env={}, keyring_backend=None)
    if key is not None:
        service.set_openrouter_key(key, remember=False)
    return service


def test_build_provider_uses_default_and_custom_endpoint(tmp_path):
    settings = AppSettings(tmp_path / "settings.json")
    provider = build_provider(settings, _credentials())
    assert isinstance(provider, OpenRouterProvider)
    assert provider.base_url == DEFAULT_OPENROUTER_BASE_URL

    settings.base_url = "https://gateway.example.invalid/api/v1"
    provider = build_provider(settings, _credentials())
    assert provider.base_url == "https://gateway.example.invalid/api/v1"


def test_build_provider_rejects_missing_key_and_unsupported_provider(tmp_path):
    with pytest.raises(AssetGenError, match="Settings"):
        build_provider(AppSettings(tmp_path / "a.json"), _credentials(None))

    settings = AppSettings(tmp_path / "b.json", provider="other")
    with pytest.raises(AssetGenError, match="Unsupported image provider"):
        build_provider(settings, _credentials())
```

Add to `tests/project/test_secrets.py`:

```python
def test_openrouter_key_source_reports_precedence():
    fake = FakeKeyring()
    service = CredentialService(env={}, keyring_backend=fake)
    assert service.openrouter_key_source() is None
    service.set_openrouter_key("session-value", remember=False)
    assert service.openrouter_key_source() == "session"
    service.set_openrouter_key("remembered-value", remember=True)
    assert service.openrouter_key_source() == "keyring"
    env_service = CredentialService(
        env={CredentialService.ENV_VAR: _ENV_SAMPLE},
        keyring_backend=fake,
    )
    assert env_service.openrouter_key_source() == "environment"
```

Add to `tests/ui/test_shell.py`:

```python
def test_main_window_default_provider_factory_uses_settings_endpoint(qapp, tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    settings.base_url = "https://gateway.example.invalid/api/v1"
    settings.save()
    service = _credentials()
    service.set_openrouter_key("test-key", remember=False)
    window = MainWindow(settings=settings, credentials=service)
    try:
        provider = window._default_provider_factory()
        assert provider.base_url == "https://gateway.example.invalid/api/v1"
    finally:
        window.close()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/generation/test_provider_factory.py tests/project/test_secrets.py tests/ui/test_shell.py::test_main_window_default_provider_factory_uses_settings_endpoint -q`
Expected: FAIL (missing module/method; endpoint ignored).

- [ ] **Step 3: Implement provider factory, key source, and MainWindow delegation**

Create `src/assetgen/generation/provider_factory.py`:

```python
def build_provider(
    settings: AppSettings | None, credentials: CredentialService
) -> ImageProvider:
    provider_id = settings.provider if settings is not None else DEFAULT_PROVIDER
    try:
        validate_provider(provider_id)
    except ValidationFailed as exc:
        raise AssetGenError(f"Unsupported image provider: {provider_id!r}") from exc
    key = credentials.get_openrouter_key()
    if not key:
        raise AssetGenError(
            "No OpenRouter API key configured. Set OPENROUTER_API_KEY, "
            "remember one in the OS keyring, or enter it in Settings."
        )
    base_url = settings.base_url if settings is not None else None
    return OpenRouterProvider(
        key, UrllibTransport(), base_url=base_url or DEFAULT_OPENROUTER_BASE_URL
    )
```

In `secrets.py`, factor keyring lookup into a private helper used by `get_openrouter_key` and implement `openrouter_key_source` with the same precedence (`_environment_value`, keyring backend value, `_session_key`). Never return the key from `openrouter_key_source`.

In `main_window.py`, `_default_provider_factory` returns `build_provider(self.settings, self.credentials)` (import inside method or module; keep Qt lazy imports for OpenRouter inside factory module is fine because core module can import non-Qt). Remove the now-unused `AssetGenError` import only if nothing else uses it.

- [ ] **Step 4: Run tests to verify they pass**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/generation/test_provider_factory.py tests/project/test_secrets.py tests/ui/test_shell.py::test_main_window_default_provider_factory_uses_settings_endpoint -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assetgen/generation/provider_factory.py src/assetgen/project/secrets.py src/assetgen/ui/main_window.py tests/generation/test_provider_factory.py tests/project/test_secrets.py tests/ui/test_shell.py
git commit -m "feat: build image provider from application settings"
```

---

### Task 3: Model picker error handling and background catalog fetch

**Files:**
- Modify: `src/assetgen/generation/models.py` (add `ModelCatalog.is_loaded`)
- Modify: `src/assetgen/ui/production/controller.py`
- Test: `tests/generation/test_preflight.py` (assert `is_loaded` in existing catalog test)
- Test: `tests/ui/production/test_generation_flow.py` (add tests; existing action test should still pass)

**Interfaces:**
- Consumes: `JobController`, `ModelCatalog`, `ModelPicker`, existing picker context code
- Produces:
  - `ModelCatalog.is_loaded: bool`
  - `ProductionController.invalidate_provider() -> None`
  - `ProductionController.apply_default_model(model_id: str | None) -> None`
  - `ProductionController.request_model_picker(asset_id: str | None = None, *, initial_model_id: str | None = None) -> bool`
  - `choose_model_action` triggers `request_model_picker()` (not `open_model_picker()`)

- [ ] **Step 1: Write the failing tests**

In `tests/generation/test_preflight.py::test_model_catalog_fetches_once_per_instance_unless_refreshed`, add `assert catalog.is_loaded is False` before first `models()`, `assert catalog.is_loaded is True` after, and still true after `refresh=True`.

Add to `tests/ui/production/test_generation_flow.py`:

```python
class FailingCatalogProvider(FakeProvider):
    def list_models(self):
        with self._lock:
            self.list_calls += 1
        raise ProviderTransportError("catalog boom")


class BlockingCatalogProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.list_entered = threading.Event()
        self.list_release = threading.Event()

    def list_models(self):
        self.list_entered.set()
        if not self.list_release.wait(5):
            raise AssertionError("test did not release catalog provider")
        return super().list_models()


def test_open_model_picker_surfaces_provider_error_instead_of_silent_failure(
    qapp, make_store, asset_factory
):
    store = make_store((asset_factory("A"),))
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, FailingCatalogProvider(), workspace=workspace)
    assert controller.open_model_picker("A") is None
    assert controller.last_error is not None
    assert "catalog boom" in controller.last_error
    assert not controller.error_label.isHidden()
    assert "unavailable" in controller.status_text.lower()


def test_choose_model_action_surfaces_missing_api_key_error(qapp, tmp_path):
    from assetgen.project.settings import AppSettings
    from assetgen.project.secrets import CredentialService
    from assetgen.ui.launcher import ProjectLauncher

    settings = AppSettings.load(tmp_path / "settings.json")
    credentials = CredentialService(env={}, keyring_backend=None)
    launcher = ProjectLauncher(settings, credentials=credentials)
    window = launcher.window
    try:
        launcher.create_project(tmp_path / "MissingKey.assetgen", "MissingKey")
        controller = window.production_controller
        assert controller is not None
        action = controller.choose_model_action
        action.trigger()
        qapp.processEvents()
        assert controller.last_error is not None
        assert "No OpenRouter API key configured" in controller.last_error
        assert "Settings" in controller.last_error
        assert not controller.error_label.isHidden()
        assert "unavailable" in controller.status_text.lower()
        assert action.isEnabled()
    finally:
        launcher.close_project()
        window.close()


def test_choose_model_action_loads_catalog_in_background_and_opens_picker(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("A"),))
    provider = BlockingCatalogProvider()
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    controller = make_controller(store, provider, workspace=workspace)
    seen: list[ModelPicker] = []

    def choose(picker: ModelPicker):
        seen.append(picker)
        assert picker.choose_model("test/good") is True

    action = next(
        candidate
        for candidate in workspace.production_menu.actions()
        if candidate.objectName() == "chooseModelAction"
    )
    driver = ModalDriver(qapp)
    driver.on(ModelPicker, choose)
    driver.timer.start()
    try:
        action.trigger()
        assert controller.status_text == "Loading model catalog…"
        assert not action.isEnabled()
        assert provider.list_entered.wait(2)
        provider.list_release.set()
        wait_until(lambda: controller.chosen_model_id == "test/good", timeout=5.0)
    finally:
        driver.timer.stop()
        qapp.processEvents()
    if driver.error is not None:
        raise driver.error
    assert len(seen) == 1
    assert provider.list_calls == 1
    assert action.isEnabled()


def test_stale_catalog_result_after_dispose_or_invalidate_is_ignored(
    qapp, make_store, asset_factory
):
    from PySide6.QtWidgets import QApplication

    for action_name in ("dispose", "invalidate"):
        store = make_store((asset_factory("A"),))
        provider = BlockingCatalogProvider()
        workspace = ProductionWorkspace(store=store)
        workspace.select_asset("A")
        controller = make_controller(store, provider, workspace=workspace)
        assert controller.request_model_picker("A") is True
        assert provider.list_entered.wait(2)
        if action_name == "dispose":
            controller.dispose()
        else:
            controller.invalidate_provider()
        provider.list_release.set()
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert QApplication.activeModalWidget() is None
        assert controller._model_picker_pending is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/generation/test_preflight.py::test_model_catalog_fetches_once_per_instance_unless_refreshed tests/ui/production/test_generation_flow.py -k "open_model_picker_surfaces or choose_model_action_surfaces or loads_catalog_in_background or stale_catalog" -q`
Expected: FAIL (`is_loaded`/`request_model_picker` missing; exception escapes; action not background).

- [ ] **Step 3: Implement**

`models.py`: add `@property def is_loaded(self) -> bool: return self._models is not None` to `ModelCatalog`.

`controller.py`:
- Add `_ModelPickerContext` dataclass with `asset`, `prompt`, `references`, `initial_model_id`.
- In `__init__`, after job controller setup, create `self._catalog_jobs = JobController(window if window is not None else self)`; initialize `_model_picker_pending: _ModelPickerContext | None = None`, `_catalog_job_id: JobId | None = None`, `_catalog_request_token = 0`, `_disposed = False`.
- Connect `choose_model_action.triggered` to `lambda _checked=False: self.request_model_picker()`.
- Extract `_prepare_model_picker_context(asset_id, initial_model_id) -> _ModelPickerContext | None` with the existing asset/prompt/reference resolution and error handling from `open_model_picker`.
- Extract `_present_model_picker(context, *, catalog=None) -> ModelInfo | None`: constructs picker (using `catalog or self.model_catalog`), calls `present_model()`, persists settings/model_changed/status on choice, returns None on cancel with status "Model selection cancelled."; catches any `Exception` during catalog/picker construction or presentation, calls `_set_error(f"Model selection unavailable: {exc}")` and `_set_status("Model catalog unavailable.")`, returns None.
- `open_model_picker(...)` keeps its signature and synchronous behavior: resolve `asset_id = asset_id or self._workspace_selected_asset()`, prepare context, catch `self.model_catalog` creation errors visibly, then call `_present_model_picker`.
- Implement `request_model_picker(...)` exactly as designed in spec section 6/8: writable check, refuse if `_model_picker_pending` is not None with status "Model catalog is already loading.", prepare context, present synchronously if `self._catalog is not None and self._catalog.is_loaded`, otherwise build catalog (catch errors visibly), bump token, set pending, `_set_status("Loading model catalog…")`, submit `catalog.models` through `self._catalog_jobs.run_with_control(self.choose_model_action, work, on_success, on_failure)`. Callbacks ignore results when `_disposed` or token/pending mismatch; on success clear pending and call `_present_model_picker(context, catalog=catalog)`; on failure clear pending, `_set_error(f"Model catalog unavailable: {exc}")`, `_set_status("Model catalog unavailable.")`. On submit exception clear pending and show error. Return True when picker presented or load started.
- Add `_cancel_pending_catalog_load()`: increment token, clear pending and job id, `cancel_queued(job_id)` when present.
- `dispose()`: set `_disposed = True`, call `_cancel_pending_catalog_load()` before existing cleanup.
- Add `invalidate_provider()`: `_cancel_pending_catalog_load()`; if `self._provider_factory is not None: self._provider = None`; `self._catalog = None`; `self._generation_service = None`.
- Add `apply_default_model(model_id: str | None)`: if equal to `_chosen_model_id` return; set id; clear `_chosen_model` when its id differs; emit `model_changed.emit(model_id or "")`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production/test_generation_flow.py tests/generation/test_preflight.py -q`
Expected: PASS, including existing `test_visible_workspace_choose_model_action_reopens_picker_after_choice` (cached catalog opens synchronously).

- [ ] **Step 5: Commit**

```bash
git add src/assetgen/generation/models.py src/assetgen/ui/production/controller.py tests/generation/test_preflight.py tests/ui/production/test_generation_flow.py
git commit -m "fix: surface model picker errors and load catalog in background"
```

---

### Task 4: Atomic settings update and SettingsDialog

**Files:**
- Modify: `src/assetgen/ui/controllers.py` (`SettingsController.update_application_settings`)
- Create: `src/assetgen/ui/settings_dialog.py`
- Test: `tests/ui/test_settings_dialog.py` (create)

**Interfaces:**
- Consumes: `AppSettings`, `CredentialService`, `SettingsController`, `ThemeManager`
- Produces:
  - `SettingsController.update_application_settings(*, provider, base_url, model_id, theme, viewer) -> dict[str, Any]`
  - `SettingsDialog(settings: AppSettings, credentials: CredentialService, settings_controller: SettingsController | None = None, parent: QWidget | None = None)`
  - Signals: `settings_applied = Signal()`, `provider_settings_changed = Signal()`, `credentials_changed = Signal()`
  - Widgets: `provider_combo`, `base_url_edit`, `api_key_edit`, `api_key_remember`, `api_key_save_button`, `api_key_clear_button`, `api_key_status_label`, `default_model_edit`, `clear_default_model_button`, `theme_combo`, `viewer_edit`, `error_label`, `save_button`, `close_button`
  - Methods: `load_values()`, `save_settings() -> bool`, `save_api_key() -> bool`, `clear_api_key() -> bool`, `refresh_api_key_status() -> None`, `api_key_status_text() -> str`, `set_credentials(credentials: CredentialService) -> None`, `sync_default_model(model_id: str | None) -> None`, `sync_viewer(viewer: str | None) -> None`, `sync_theme(mode: str) -> None`

- [ ] **Step 1: Write the failing tests**

Create `tests/ui/test_settings_dialog.py` covering:

```python
"""Tests for the application Settings dialog."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QLineEdit

from assetgen.formats.jsonio import dumps_json, loads_json
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.ui.controllers import SettingsController
from assetgen.ui.settings_dialog import SettingsDialog


class FakeKeyring:
    # same shape as tests/ui/test_shell.py FakeKeyring
    ...


def test_settings_dialog_loads_values_and_key_source_status(qapp, tmp_path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    settings.provider = "openrouter"
    settings.base_url = "https://gateway.example.invalid/api/v1"
    settings.model_id = "default/model"
    settings.theme = "dark"
    settings.viewer = "feh"
    settings.save()
    fake = FakeKeyring()
    fake.passwords[("AssetGen", "openrouter_api_key")] = "keyring-secret"
    credentials = CredentialService(env={}, keyring_backend=fake)
    dialog = SettingsDialog(settings, credentials)
    assert dialog.provider_combo.currentData() == "openrouter"
    assert dialog.base_url_edit.text() == "https://gateway.example.invalid/api/v1"
    assert dialog.default_model_edit.text() == "default/model"
    assert dialog.theme_combo.currentData() == "dark"
    assert dialog.viewer_edit.text() == "feh"
    assert dialog.api_key_edit.echoMode() == QLineEdit.EchoMode.Password
    assert dialog.api_key_edit.text() == ""
    assert "OS keyring" in dialog.api_key_status_text()
    assert "keyring-secret" not in dialog.api_key_status_text()
    env_dialog = SettingsDialog(
        settings,
        CredentialService(
            env={"OPENROUTER_API_KEY": "env-secret"}, keyring_backend=FakeKeyring()
        ),
    )
    assert "environment" in env_dialog.api_key_status_text().lower()
    empty_dialog = SettingsDialog(
        settings, CredentialService(env={}, keyring_backend=None)
    )
    assert "not configured" in empty_dialog.api_key_status_text().lower()


def test_settings_dialog_save_persists_normalizes_and_signals(qapp, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(dumps_json({"future_keep": "yes", "theme": "system"}), encoding="utf-8")
    settings = AppSettings.load(path)
    applied, provider_changed, credentials_changed = [], [], []
    dialog = SettingsDialog(settings, CredentialService(env={}, keyring_backend=None))
    dialog.settings_applied.connect(lambda: applied.append(True))
    dialog.provider_settings_changed.connect(lambda: provider_changed.append(True))
    dialog.credentials_changed.connect(lambda: credentials_changed.append(True))
    dialog.base_url_edit.setText("https://gateway.example.invalid/api/v1/")
    dialog.default_model_edit.setText("  new/model  ")
    dialog.theme_combo.setCurrentIndex(dialog.theme_combo.findData("light"))
    dialog.viewer_edit.setText("feh")
    dialog.save_button.click()
    assert dialog.error_label.isHidden()
    saved = AppSettings.load(path)
    assert saved.provider == "openrouter"
    assert saved.base_url == "https://gateway.example.invalid/api/v1"
    assert saved.model_id == "new/model"
    assert saved.theme == "light"
    assert saved.viewer == "feh"
    data = loads_json(path.read_text(encoding="utf-8"))
    assert data["future_keep"] == "yes"
    assert applied == [True] and provider_changed == [True]
    assert credentials_changed == []
    dialog.save_button.click()
    assert provider_changed == [True]
    assert len(applied) == 2


def test_settings_dialog_invalid_endpoint_writes_nothing(qapp, tmp_path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    settings.model_id = "old/model"
    settings.save()
    before = path.read_bytes()
    dialog = SettingsDialog(settings, CredentialService(env={}, keyring_backend=None))
    applied = []
    dialog.settings_applied.connect(lambda: applied.append(True))
    dialog.base_url_edit.setText("ftp://bad")
    dialog.save_button.click()
    assert not dialog.error_label.isHidden()
    assert "base_url" in dialog.error_label.text() or "HTTP(S)" in dialog.error_label.text()
    assert path.read_bytes() == before
    assert settings.base_url is None
    assert applied == []
    dialog.base_url_edit.setText("   ")
    dialog.save_button.click()
    assert dialog.error_label.isHidden()
    assert AppSettings.load(path).base_url is None


def test_settings_dialog_api_key_save_clear_and_precedence(qapp, tmp_path):
    path = tmp_path / "settings.json"
    settings = AppSettings.load(path)
    fake = FakeKeyring()
    credentials = CredentialService(env={}, keyring_backend=fake)
    dialog = SettingsDialog(settings, credentials)
    changed = []
    dialog.credentials_changed.connect(lambda: changed.append(True))
    dialog.api_key_edit.setText("remembered-secret")
    dialog.api_key_remember.setChecked(True)
    dialog.api_key_save_button.click()
    assert fake.passwords[("AssetGen", "openrouter_api_key")] == "remembered-secret"
    assert dialog.api_key_edit.text() == ""
    assert "remembered-secret" not in dialog.api_key_status_text()
    assert changed == [True]
    dialog.api_key_clear_button.click()
    assert credentials.get_openrouter_key() is None
    assert "not configured" in dialog.api_key_status_text().lower()
    assert changed == [True, True]

    dialog.api_key_edit.setText("session-secret")
    dialog.api_key_remember.setChecked(False)
    dialog.save_button.click()
    assert credentials.get_openrouter_key() == "session-secret"
    assert ("AssetGen", "openrouter_api_key") not in fake.passwords
    assert "session" in dialog.api_key_status_text().lower()
    assert "session-secret" not in path.read_text(encoding="utf-8")

    env_credentials = CredentialService(
        env={"OPENROUTER_API_KEY": "env-secret"}, keyring_backend=FakeKeyring()
    )
    env_dialog = SettingsDialog(settings, env_credentials)
    env_dialog.api_key_edit.setText("session-below-env")
    env_dialog.api_key_save_button.click()
    assert env_credentials.get_openrouter_key() == "env-secret"
    assert "environment" in env_dialog.api_key_status_text().lower()
    env_dialog.api_key_clear_button.click()
    assert env_credentials.get_openrouter_key() == "env-secret"


def test_settings_dialog_sync_respects_dirty_fields(qapp, tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    settings.model_id = "old/model"
    settings.viewer = "old-viewer"
    settings.theme = "light"
    dialog = SettingsDialog(settings, CredentialService(env={}, keyring_backend=None))
    dialog.sync_default_model("picked/model")
    dialog.sync_viewer("new-viewer")
    dialog.sync_theme("dark")
    assert dialog.default_model_edit.text() == "picked/model"
    assert dialog.viewer_edit.text() == "new-viewer"
    assert dialog.theme_combo.currentData() == "dark"

    dialog.default_model_edit.setText("typed/model")
    dialog.sync_default_model("picked/other")
    assert dialog.default_model_edit.text() == "typed/model"
    dialog.viewer_edit.setText("typed-viewer")
    dialog.sync_viewer("external-viewer")
    assert dialog.viewer_edit.text() == "typed-viewer"
    assert dialog.save_settings() is True
    assert AppSettings.load(tmp_path / "settings.json").model_id == "typed/model"
    assert AppSettings.load(tmp_path / "settings.json").viewer == "typed-viewer"
    dialog.sync_default_model("post-save/model")
    assert dialog.default_model_edit.text() == "post-save/model"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/test_settings_dialog.py -q`
Expected: FAIL (module missing).

- [ ] **Step 3: Implement**

`controllers.py`: add `update_application_settings` that snapshots the five fields, assigns the candidates, calls `self.save()`, restores the snapshot on any exception and re-raises, then returns the normalized values from `self.settings` (`provider`, `base_url`, `model_id`, `theme`, `viewer`). Empty/whitespace `viewer` and `model_id` normalize to `None` before assignment; blank `base_url` normalizes to `None`; trim strings. Validation still happens in `AppSettings.save()` (single source of truth).

`settings_dialog.py`: build the five `QGroupBox` sections and button row exactly as specified in the design. Use `objectName`s matching attribute names. Mark dirty flags on user edits (`textChanged`, `currentIndexChanged`) only when not loading (`_loading` guard) and reset on `load_values()`/successful save. `save_settings()` collects values, calls `settings_controller.update_application_settings(...)`; on exception shows `error_label` with `str(exc)` and returns False; on success hides error, updates `_loaded_provider`/`_loaded_base_url`, clears dirty, saves non-empty API key field via `save_api_key()`, emits `provider_settings_changed` if provider/base changed and `settings_applied`. `load_values()` sets all fields from `AppSettings` with signals blocked, sets api_key_edit empty, clears dirty, refreshes key status. `save_api_key()` returns False without changing anything when the edit is empty; otherwise calls `credentials.set_openrouter_key(text, remember)`, clears edit, refreshes status, emits `credentials_changed`, returns True. `clear_api_key()` clears the credential, clears edit, refreshes status, emits `credentials_changed`. `api_key_status_text()` maps `openrouter_key_source()` to the four messages in the spec and never includes the key. `sync_*` methods update the matching widget with signals blocked only when its dirty flag is False. `set_credentials` swaps the service and refreshes status. Error label styled with `ThemeManager.current_tokens()["danger"]`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/test_settings_dialog.py tests/ui/test_shell.py::test_window_settings_save_on_change_and_merge_unknown_fields -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assetgen/ui/controllers.py src/assetgen/ui/settings_dialog.py tests/ui/test_settings_dialog.py
git commit -m "feat: add application settings dialog and atomic settings update"
```

---

### Task 5: MainWindow and ProjectWorkspace integration

**Files:**
- Modify: `src/assetgen/ui/main_window.py`
- Modify: `src/assetgen/ui/project/workspace.py`
- Test: `tests/ui/test_shell.py` (migrate API-key tests; add integration tests)
- Test: `tests/ui/project/test_app_integration.py` (only if existing assertions need updating)

**Interfaces:**
- Consumes: `SettingsDialog`, `ProductionController.apply_default_model`, `ProductionController.invalidate_provider`, `ProjectWorkspace.save_viewer_preference`
- Produces:
  - `MainWindow.open_settings_button`, `MainWindow.settings_dialog`, `MainWindow.open_settings_dialog() -> SettingsDialog | None`
  - `ProjectWorkspace.viewer_preference_changed = Signal(str)`

- [ ] **Step 1: Write the failing tests**

Update `tests/ui/test_shell.py`:
- In `test_api_key_field_is_hidden_and_never_written_to_settings_or_files` and `test_api_key_entry_uses_keyring_and_environment_precedence`, use `dialog = window.settings_dialog` and `dialog.api_key_edit`, `dialog.api_key_remember`, `dialog.api_key_save_button`, `dialog.api_key_clear_button`, `dialog.api_key_status_label`; keep the same assertions (password echo, text cleared, keyring writes, env precedence, no secret in settings/files).

Add:

```python
def test_settings_dialog_opens_from_header_with_or_without_project(qapp, tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    launcher = ProjectLauncher(settings, credentials=_credentials())
    window = launcher.window
    try:
        assert window.open_settings_button.text().startswith("Settings")
        assert window.open_settings_button.isVisible() or not window.isHidden()
        dialog = window.open_settings_dialog()
        assert dialog is not None
        assert dialog is window.settings_dialog
        assert dialog.isVisible()
        assert not dialog.isModal()
        dialog.close()
        launcher.create_project(tmp_path / "Settings.assetgen", "Settings")
        reopened = window.open_settings_dialog()
        assert reopened is dialog
        assert dialog.isVisible()
    finally:
        launcher.close_project()
        window.close()


def test_settings_dialog_save_applies_theme_model_viewer_and_invalidates_provider(
    qapp, tmp_path
):
    from assetgen.acceptance import RecordingImageProvider
    from assetgen.ui.theme import ThemeManager

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(dumps_json({"future_keep": "kept"}), encoding="utf-8")
    settings = AppSettings.load(settings_path)
    provider = RecordingImageProvider()
    launcher = ProjectLauncher(
        settings,
        credentials=_credentials(),
        provider_factory=lambda: provider,
    )
    window = launcher.window
    try:
        launcher.create_project(tmp_path / "Live.assetgen", "Live")
        controller = window.production_controller
        assert controller is not None
        cached = controller._ensure_provider()
        assert cached is provider
        dialog = window.open_settings_dialog()
        assert dialog is not None
        dialog.base_url_edit.setText("https://gateway.example.invalid/api/v1/")
        dialog.default_model_edit.setText("new/default")
        dialog.theme_combo.setCurrentIndex(dialog.theme_combo.findData("dark"))
        dialog.viewer_edit.setText("feh --fullscreen")
        dialog.save_button.click()
        qapp.processEvents()
        saved = AppSettings.load(settings_path)
        assert saved.base_url == "https://gateway.example.invalid/api/v1"
        assert saved.model_id == "new/default"
        assert saved.theme == "dark"
        assert saved.viewer == "feh --fullscreen"
        assert loads_json(settings_path.read_text(encoding="utf-8"))["future_keep"] == "kept"
        assert ThemeManager.current_mode() == "dark"
        assert window.theme_selector.currentData() == "dark"
        assert window.model_label.text() == "Model: new/default"
        assert controller.chosen_model_id == "new/default"
        assert window.project_workspace.viewer_edit.text() == "feh --fullscreen"
        assert controller._provider is None
        assert controller._catalog is None
        assert controller._generation_service is None
    finally:
        launcher.close_project()
        window.close()
        ThemeManager.apply("system")


def test_settings_dialog_does_not_revert_external_model_or_viewer_changes(
    qapp, tmp_path
):
    settings = AppSettings.load(tmp_path / "settings.json")
    settings.model_id = "old/model"
    settings.viewer = "old-viewer"
    settings.save()
    launcher = ProjectLauncher(settings, credentials=_credentials())
    window = launcher.window
    try:
        launcher.create_project(tmp_path / "Sync.assetgen", "Sync")
        dialog = window.open_settings_dialog()
        assert dialog is not None
        controller = window.production_controller
        assert controller is not None
        controller.apply_default_model("picked/model")
        qapp.processEvents()
        assert dialog.default_model_edit.text() == "picked/model"
        window.project_workspace.viewer_edit.setText("project-viewer")
        assert window.project_workspace.save_viewer_preference() is True
        qapp.processEvents()
        assert dialog.viewer_edit.text() == "project-viewer"
        dialog.save_button.click()
        qapp.processEvents()
        saved = AppSettings.load(settings.path)
        assert saved.model_id == "picked/model"
        assert saved.viewer == "project-viewer"
    finally:
        launcher.close_project()
        window.close()


def test_settings_dialog_invalid_endpoint_shows_error_and_preserves_file(qapp, tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    settings.save()
    before = (tmp_path / "settings.json").read_bytes()
    launcher = ProjectLauncher(settings, credentials=_credentials())
    window = launcher.window
    try:
        dialog = window.open_settings_dialog()
        assert dialog is not None
        dialog.base_url_edit.setText("not-a-url")
        dialog.save_button.click()
        assert not dialog.error_label.isHidden()
        assert (tmp_path / "settings.json").read_bytes() == before
    finally:
        window.close()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/test_shell.py -q`
Expected: FAIL (no Settings button/dialog; old api-key attributes missing after removal).

- [ ] **Step 3: Implement**

`project/workspace.py`: add `viewer_preference_changed = Signal(str)` class signal; emit `self.viewer_preference_changed.emit(value or "")` after a successful `save_viewer_preference`.

`main_window.py`:
- Header: add `self.open_settings_button = QPushButton("Settings…")` (`openSettingsButton`, accessible name "Settings", tooltip, `Ctrl+,` shortcut via `QShortcut`/`QKeySequence`) next to theme selector; connect to `open_settings_dialog`.
- Create `self.settings_dialog: SettingsDialog | None = None`; after `_build_ui` in `__init__` (and before `_install_workspaces`), when `self.settings is not None` create `SettingsDialog(self.settings, self.credentials, self.settings_controller, parent=self)`, hide it, and connect `settings_applied -> _on_settings_applied`, `provider_settings_changed -> _on_provider_settings_changed`, `credentials_changed -> _on_provider_settings_changed`.
- Remove the Project-page API-key group (`_build_api_key_group` call and method). Keep `set_credentials` updating dialog; keep `_refresh_api_key_status`, `api_key_status_text`, `save_api_key`, `clear_api_key` delegating to dialog (or credential service for clear when no dialog).
- `open_settings_dialog()`: if `settings_dialog is None` return None; call `load_values()`, `show()`, `raise_()`, `activateWindow()`, return it.
- `_on_settings_applied`: apply `self.settings.theme` via `ThemeManager.apply` and sync header `theme_selector` blocked; emit `theme_changed` when changed; sync `project_workspace.viewer_edit.setText(self.settings.viewer or "")`; call `production_controller.apply_default_model(self.settings.model_id)` when controller exists; call `_update_top_bar()`.
- `_on_provider_settings_changed`: if controller exists call `invalidate_provider()`.
- `set_theme`: after applying validated mode, if dialog exists call `settings_dialog.sync_theme(validated)`.
- In `_install_workspaces`: connect `project.viewer_preference_changed` to `lambda value: self.settings_dialog.sync_viewer(value or None)` when dialog exists; connect controller `model_changed` to a slot that calls `settings_dialog.sync_default_model(model_id or None)` and `_update_top_bar()` (replace the old lambda connection).

- [ ] **Step 4: Run tests to verify they pass**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/test_shell.py tests/ui/test_settings_dialog.py tests/ui/project/test_app_integration.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assetgen/ui/main_window.py src/assetgen/ui/project/workspace.py tests/ui/test_shell.py tests/ui/project/test_app_integration.py
git commit -m "feat: wire settings dialog into the main window"
```

---

### Task 6: Documentation and final verification

**Files:**
- Modify: `README.md`
- Modify: `docs/development.md`
- Test: full suite and acceptance harness (no code changes expected; fix any stale assertions in the owning test files)

- [ ] **Step 1: Update documentation**

In `README.md`:
- Desktop usage: add a short Settings paragraph — the header **Settings…** button opens a non-modal window available with or without a project; fields: provider (OpenRouter), endpoint/base URL (blank = default `https://openrouter.ai/api/v1`), default model ID, API key (hidden, optional keyring, env precedence), theme, external viewer. Saving applies live, preserves unknown settings fields, and never writes the API key to settings JSON.
- Model picker paragraph: **Choose model…** loads the live catalog in the background with a visible loading/error status; missing API key or provider failures are shown in the Production error area instead of failing silently.
- Update the old sentence saying the API key field lives on the Project page to point at Settings.

In `docs/development.md`:
- Architecture table: mention `domain/provider_config.py` and `generation/provider_factory.py` under their packages; mention SettingsDialog under `assetgen.ui`.
- Note the new `provider`/`base_url` settings fields and their backward-compatible defaults.

- [ ] **Step 2: Run the full test suite**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q`
Expected: all tests pass (same baseline count plus new tests; skips allowed for `EXITWOUND_CHECKOUT`).

- [ ] **Step 3: Run the acceptance harness**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m assetgen --acceptance-report /tmp/assetgen-settings-acceptance`
Expected: exit 0, "All 9 acceptance scenarios passed."

- [ ] **Step 4: Commit**

```bash
git add README.md docs/development.md
git commit -m "docs: document settings dialog and model picker behavior"
```
