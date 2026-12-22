"""Tests for the Qt desktop shell, settings, launcher, and CLI smoke mode."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton

from assetgen.cli import main
from assetgen.domain.errors import ConflictError
from assetgen.formats.jsonio import dumps_json, loads_json
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.ui.application import create_application
from assetgen.ui.launcher import ProjectLauncher
from assetgen.ui.main_window import READ_ONLY_EXPLANATION, MainWindow
from assetgen.ui.theme import DARK_THEME, LIGHT_THEME, ThemeManager

_SECRET_KEYRING = ("AssetGen", "openrouter_api_key")


class FakeKeyring:
    def __init__(self, *, available: bool = True, initial: dict | None = None):
        self.available = available
        self.passwords: dict[tuple[str, str], str] = dict(initial or {})
        self.get_calls = 0
        self.set_calls = 0
        self.delete_calls = 0

    def get_password(self, service: str, username: str):
        self.get_calls += 1
        if not self.available:
            raise RuntimeError("keyring is unavailable")
        return self.passwords.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.set_calls += 1
        if not self.available:
            raise RuntimeError("keyring is unavailable")
        self.passwords[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.delete_calls += 1
        if not self.available:
            raise RuntimeError("keyring is unavailable")
        if (service, username) not in self.passwords:
            raise KeyError((service, username))
        del self.passwords[(service, username)]


def _credentials(fake: FakeKeyring | None = None, *, env: dict | None = None):
    return CredentialService(
        env=env if env is not None else {},
        keyring_backend=fake if fake is not None else FakeKeyring(),
    )


def _wait_until(qapp, predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    qapp.processEvents()
    assert predicate()


def test_create_application_returns_qapplication_singleton(qapp):
    app = create_application(["assetgen"])
    assert isinstance(app, QApplication)
    assert app is qapp
    assert app.applicationName() == "AssetGen"


def test_four_navigation_destinations_host_real_workspaces(qapp, tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    launcher = ProjectLauncher(settings, credentials=_credentials())
    window = launcher.window
    try:
        expected = ["Production", "Review", "Inventory", "Project"]
        assert list(window.navigation_buttons.keys()) == expected
        assert list(window.workspace_pages.keys()) == expected
        launcher.create_project(tmp_path / "Demo.assetgen", "Demo")
        from assetgen.ui.inventory.workspace import InventoryWorkspace
        from assetgen.ui.production.workspace import ProductionWorkspace
        from assetgen.ui.project.workspace import ProjectWorkspace
        from assetgen.ui.review.workspace import ReviewWorkspace

        expected_types = {
            "Production": ProductionWorkspace,
            "Review": ReviewWorkspace,
            "Inventory": InventoryWorkspace,
            "Project": ProjectWorkspace,
        }
        assert set(window.workspaces) == set(expected)
        for name in expected:
            window.navigation_buttons[name].click()
            qapp.processEvents()
            assert window.current_destination == name
            assert window.content_stack.currentWidget() is window.workspace_pages[name]
            workspace = window.workspaces[name]
            assert isinstance(workspace, expected_types[name])
            assert window.workspace_pages[name].isAncestorOf(workspace)
            assert workspace.store is launcher.store
            page_labels = [
                label.text() for label in window.workspace_pages[name].findChildren(QLabel)
            ]
            assert not any("placeholder" in text.lower() for text in page_labels)
        window.navigate_to("Review")
        assert window.current_destination == "Review"
        assert window.content_stack.currentWidget() is window.workspace_pages["Review"]
    finally:
        launcher.close_project()
        window.close()


def test_mutation_gate_disables_every_mutating_action_in_read_only_mode(qapp, tmp_path):
    from io import BytesIO

    from PIL import Image

    from pathlib import PurePosixPath

    from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
    from assetgen.formats.inventory import write_inventory
    from assetgen.generation import ProviderImage
    from assetgen.generation.service import AttemptRecorder
    from assetgen.project.inventory import InventoryService

    settings = AppSettings.load(tmp_path / "settings.json")
    launcher = ProjectLauncher(settings, credentials=_credentials())
    window = launcher.window
    try:
        store = launcher.create_project(tmp_path / "Gated.assetgen", "Gated")
        asset = AssetDefinition(
            id="A",
            title="Alpha",
            kind="sprite",
            order=10,
            generate=True,
            output=OutputSpec(
                size=(8, 8),
                aspect=(1, 1),
                alpha=Alpha.OPAQUE,
                format=ImageFormat.PNG,
                destination=PurePosixPath("assets/A.png"),
            ),
            prompt="Inventory prompt",
        )
        InventoryService(store).replace_inventory(
            write_inventory((asset,)),
            expected_hash=store.inventory_hash(),
            actor="Test",
        )
        production = window.production_workspace
        assert production is not None
        production.refresh()
        production.select_asset("A")
        buffer = BytesIO()
        Image.new("RGBA", (8, 8), (200, 10, 10, 255)).save(buffer, format="PNG")
        recorder = AttemptRecorder(store)
        handle = recorder.begin("original", "A", prompt="prompt", attempt_number=1)
        recorder.complete(
            handle,
            provider="openrouter",
            model="test/model",
            elapsed_s=0.5,
            cost_usd=None,
            images=(ProviderImage(buffer.getvalue(), "image/png"),),
        )
        production.refresh()
        production.select_asset("A")
        qapp.processEvents()
        assert production.generate_action.isEnabled()

        extra = QPushButton("Import")
        window.register_mutating_action(extra)
        actions = window.mutating_actions()
        assert len(actions) >= 7
        assert extra in actions
        assert extra.isEnabled()
        assert production.generate_action.isEnabled()

        window.set_read_only(True, "Project is read-only for this test")
        assert window.read_only
        assert window.is_read_only
        assert not window.writable
        assert not window.can_mutate
        assert not window.mutation_gate.can_mutate
        assert all(not action.isEnabled() for action in window.mutating_actions())
        assert not window.read_only_banner.isHidden()
        assert "read-only" in window.read_only_banner.text().lower()
        assert "Project is read-only for this test" in window.read_only_banner.text()
        assert production.read_only
        assert production.details.prompt_editor.isReadOnly()

        late = QPushButton("Late action")
        window.register_mutating_action(late)
        assert not late.isEnabled()

        window.set_read_only(False)
        assert not window.read_only
        assert window.writable
        assert window.can_mutate
        assert extra.isEnabled()
        assert late.isEnabled()
        assert production.generate_action.isEnabled()
        assert not production.details.prompt_editor.isReadOnly()
        assert window.read_only_banner.isHidden()
    finally:
        launcher.close_project()
        window.close()


def test_window_settings_save_on_change_and_merge_unknown_fields(qapp, tmp_path):
    path = tmp_path / "config" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        dumps_json(
            {
                "future_feature": {"enabled": True},
                "future_label": "keep me",
                "theme": "light",
                "api_key": "settings-secret-marker",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    settings = AppSettings.load(path)
    window = MainWindow(settings=settings, credentials=_credentials())
    try:
        window.resize(1080, 720)
        window.move(23, 34)
        # Geometry persistence is debounced; a single timer flush writes it.
        _wait_until(
            qapp,
            lambda: loads_json(path.read_text(encoding="utf-8"))
            .get("window_state", {})
            .get("width")
            == window.width(),
            timeout=3.0,
        )

        raw_text = path.read_text(encoding="utf-8")
        data = loads_json(raw_text)
        assert data["future_feature"] == {"enabled": True}
        assert data["future_label"] == "keep me"
        assert "api_key" not in data
        assert "settings-secret-marker" not in raw_text
        assert data["window_state"]["width"] == window.width()
        assert data["window_state"]["height"] == window.height()
        assert data["window_state"]["x"] == window.x()
        assert data["window_state"]["y"] == window.y()

        window.set_theme("dark")
        after_theme = loads_json(path.read_text(encoding="utf-8"))
        assert after_theme["theme"] == "dark"
        assert after_theme["future_feature"] == {"enabled": True}
        assert ThemeManager.current_mode() == "dark"
        assert qapp.palette().color(QPalette.ColorRole.Window).name().lower() == (
            DARK_THEME["surface"].lower()
        )
    finally:
        window.close()

    restored = MainWindow(
        settings=AppSettings.load(path), credentials=_credentials()
    )
    try:
        assert restored.width() == window.width()
        assert restored.height() == window.height()
        assert restored.theme_selector.currentData() == "dark"
        assert qapp.palette().color(QPalette.ColorRole.Window).name().lower() == (
            DARK_THEME["surface"].lower()
        )
    finally:
        restored.close()
        ThemeManager.apply("system")


def test_theme_selector_switches_and_persists_theme(qapp, tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    window = MainWindow(settings=settings, credentials=_credentials())
    try:
        assert window.theme_selector.findData("light") >= 0
        assert window.theme_selector.findData("dark") >= 0
        assert window.theme_selector.findData("system") >= 0
        index = window.theme_selector.findData("light")
        window.theme_selector.setCurrentIndex(index)
        qapp.processEvents()
        assert ThemeManager.current_mode() == "light"
        assert qapp.palette().color(QPalette.ColorRole.Window).name().lower() == (
            LIGHT_THEME["surface"].lower()
        )
        assert AppSettings.load(settings.path).theme == "light"
        theme_changed = window.theme_selector.findData("dark")
        window.theme_selector.setCurrentIndex(theme_changed)
        qapp.processEvents()
        assert ThemeManager.current_mode() == "dark"
        assert AppSettings.load(settings.path).theme == "dark"
    finally:
        window.close()
        ThemeManager.apply("system")


def test_api_key_field_is_hidden_and_never_written_to_settings_or_files(
    qapp, tmp_path
):
    path = tmp_path / "settings.json"
    path.write_text(
        dumps_json({"future_keep": "yes", "theme": "light"}) + "\n",
        encoding="utf-8",
    )
    settings = AppSettings.load(path)
    fake = FakeKeyring()
    service = _credentials(fake)
    window = MainWindow(settings=settings, credentials=service)
    try:
        dialog = window.settings_dialog
        assert dialog is not None
        assert dialog.api_key_edit.echoMode() == QLineEdit.EchoMode.Password
        assert dialog.api_key_edit.text() == ""
        secret = "sk-or-session-secret-marker-123"
        dialog.api_key_edit.setText(secret)
        dialog.api_key_remember.setChecked(False)
        dialog.api_key_save_button.click()
        assert service.get_openrouter_key() == secret
        assert fake.set_calls == 0
        assert fake.passwords == {}
        assert dialog.api_key_edit.text() == ""
        assert secret not in dialog.api_key_status_label.text()

        # A fresh hidden session does not recover a non-remembered key.
        fresh = CredentialService(env={}, keyring_backend=FakeKeyring())
        assert fresh.get_openrouter_key() is None

        # Trigger a settings save through normal window state persistence.
        window.resize(1000, 700)
        qapp.processEvents()
        raw = path.read_text(encoding="utf-8")
        data = loads_json(raw)
        assert data["future_keep"] == "yes"
        assert secret not in raw
        for file_path in tmp_path.rglob("*"):
            if file_path.is_file():
                assert secret not in file_path.read_text(
                    encoding="utf-8", errors="ignore"
                ), file_path
    finally:
        window.close()


def test_api_key_entry_uses_keyring_and_environment_precedence(
    qapp, tmp_path
):
    fake = FakeKeyring()
    service = _credentials(fake)
    window = MainWindow(
        settings=AppSettings.load(tmp_path / "settings1.json"),
        credentials=service,
    )
    try:
        dialog = window.settings_dialog
        assert dialog is not None
        remembered = "sk-or-keyring-secret-456"
        dialog.api_key_edit.setText(remembered)
        dialog.api_key_remember.setChecked(True)
        dialog.api_key_save_button.click()
        assert fake.passwords[_SECRET_KEYRING] == remembered
        assert service.get_openrouter_key() == remembered
        assert dialog.api_key_edit.text() == ""
        assert remembered not in dialog.api_key_status_label.text()

        # A new service instance resolves the remembered key from the keyring.
        reader = CredentialService(env={}, keyring_backend=fake)
        assert reader.get_openrouter_key() == remembered

        dialog.api_key_clear_button.click()
        assert service.get_openrouter_key() is None
        assert reader.get_openrouter_key() is None
        assert _SECRET_KEYRING not in fake.passwords
    finally:
        window.close()

    env_fake = FakeKeyring(initial={_SECRET_KEYRING: "keyring-below-env"})
    env_service = CredentialService(
        env={"OPENROUTER_API_KEY": "env-secret-789"},
        keyring_backend=env_fake,
    )
    env_window = MainWindow(
        settings=AppSettings.load(tmp_path / "settings2.json"),
        credentials=env_service,
    )
    try:
        env_dialog = env_window.settings_dialog
        assert env_dialog is not None
        assert env_service.get_openrouter_key() == "env-secret-789"
        env_dialog.api_key_edit.setText("session-below-env")
        env_dialog.api_key_remember.setChecked(False)
        env_dialog.api_key_save_button.click()
        assert env_service.get_openrouter_key() == "env-secret-789"
        assert _SECRET_KEYRING not in env_fake.passwords
        env_dialog.api_key_clear_button.click()
        assert env_service.get_openrouter_key() == "env-secret-789"
        env_window.resize(1000, 700)
        _wait_until(
            qapp,
            lambda: (tmp_path / "settings2.json").is_file(),
            timeout=3.0,
        )
        settings_text = (tmp_path / "settings2.json").read_text(
            encoding="utf-8"
        )
        for secret in ("env-secret-789", "session-below-env", "keyring-below-env"):
            assert secret not in settings_text
    finally:
        env_window.close()


def test_settings_dialog_opens_from_header_with_or_without_project(qapp, tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    launcher = ProjectLauncher(settings, credentials=_credentials())
    window = launcher.window
    try:
        window.show()
        qapp.processEvents()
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
        assert (
            window.project_workspace.viewer_status_label.text()
            == "External viewer: feh --fullscreen"
        )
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


def test_project_launcher_landing_recent_projects_create_and_reopen(
    qapp, tmp_path
):
    settings_path = tmp_path / "config" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        dumps_json({"future_keep": "kept", "api_key": "secret-marker"}) + "\n",
        encoding="utf-8",
    )
    settings = AppSettings.load(settings_path)
    launcher = ProjectLauncher(settings, credentials=_credentials())
    window = launcher.window
    try:
        assert window.content_stack.currentWidget() is launcher.landing_page
        assert launcher.recent_list.count() == 0
        assert launcher.new_project_button.text() == "New"
        assert launcher.open_project_button.text() == "Open"
        assert launcher.import_project_button.text() == "Import"

        project_dir = tmp_path / "Demo.assetgen"
        store = launcher.create_project(project_dir, "Demo")
        assert store.writable
        assert launcher.store is store
        assert window.current_destination == "Production"
        assert "Demo" in window.project_label.text()
        assert not window.read_only
        resolved = str(project_dir.resolve())
        assert settings.recent_projects == [resolved]
        assert launcher.recent_list.count() == 1
        assert resolved in launcher.recent_list.item(0).text()

        data = loads_json(settings_path.read_text(encoding="utf-8"))
        assert data["recent_projects"] == [resolved]
        assert data["future_keep"] == "kept"
        assert "api_key" not in data
        assert "secret-marker" not in settings_path.read_text(encoding="utf-8")

        launcher.close_project()
        assert launcher.store is None
        assert window.content_stack.currentWidget() is launcher.landing_page
    finally:
        window.close()

    relaunched_settings = AppSettings.load(settings_path)
    launcher2 = ProjectLauncher(relaunched_settings, credentials=_credentials())
    window2 = launcher2.window
    try:
        assert launcher2.recent_list.count() == 1
        reopened = launcher2.open_recent(project_dir)
        assert reopened.writable
        assert launcher2.store is reopened
        assert window2.current_destination == "Production"
        assert window2.content_stack.currentWidget() is window2.workspace_pages[
            "Production"
        ]
        assert relaunched_settings.recent_projects == [resolved]
    finally:
        launcher2.close_project()
        window2.close()


def test_read_only_second_open_disables_every_mutating_action_and_never_writes(
    qapp, tmp_path
):
    project_dir = tmp_path / "Shared.assetgen"
    launcher1 = ProjectLauncher(
        AppSettings.load(tmp_path / "settings1.json"), credentials=_credentials()
    )
    window1 = launcher1.window
    launcher2 = None
    window2 = None
    try:
        store1 = launcher1.create_project(project_dir, "Shared")
        assert store1.writable
        project_json_before = (project_dir / "project.json").read_bytes()
        inventory_before = (project_dir / "inventory.txt").read_bytes()
        events_before = (project_dir / "events.jsonl").read_bytes()

        settings2_path = tmp_path / "settings2.json"
        settings2 = AppSettings.load(settings2_path)
        launcher2 = ProjectLauncher(settings2, credentials=_credentials())
        window2 = launcher2.window
        store2 = launcher2.open_project(project_dir)
        assert store2.writable is False
        assert store2 is launcher2.store
        assert window2.read_only
        assert window2.is_read_only
        assert not window2.writable
        assert not window2.can_mutate
        assert not window2.mutation_gate.can_mutate
        assert not window2.read_only_banner.isHidden()
        notice = window2.read_only_banner.text()
        assert READ_ONLY_EXPLANATION in notice
        assert "read-only" in notice.lower()
        assert "generate, edit, approve, or synchronize" in notice.lower()

        actions = window2.mutating_actions()
        assert len(actions) >= 7
        assert all(not action.isEnabled() for action in actions)
        assert window2.production_workspace is not None
        assert window2.review_workspace is not None
        assert window2.inventory_workspace is not None
        assert window2.project_workspace is not None
        assert set(window2.workspaces) == {
            "Production",
            "Review",
            "Inventory",
            "Project",
        }
        placeholder_buttons = [
            button
            for button in window2.findChildren(QPushButton)
            if button.property("mutating")
        ]
        assert placeholder_buttons
        assert all(not button.isEnabled() for button in placeholder_buttons)

        with pytest.raises(ConflictError):
            store2.save_config(store2.load_config())
        assert (project_dir / "project.json").read_bytes() == project_json_before
        assert (project_dir / "inventory.txt").read_bytes() == inventory_before
        assert (project_dir / "events.jsonl").read_bytes() == events_before
        assert settings2.recent_projects == [str(project_dir.resolve())]

        # Closing the first writable instance lets the second acquire the lock.
        extra = QPushButton("Extra")
        window2.register_mutating_action(extra)
        assert not extra.isEnabled()
        launcher1.close_project()
        launcher2.close_project()
        upgraded = launcher2.open_project(project_dir)
        assert upgraded.writable
        assert not window2.read_only
        assert window2.writable
        assert window2.can_mutate
        assert window2.read_only_banner.isHidden()
        assert extra.isEnabled()
        assert window2.set_selector.isEnabled()
    finally:
        if launcher2 is not None:
            launcher2.close_project()
        if window2 is not None:
            window2.close()
        launcher1.close_project()
        window1.close()


def test_close_during_running_job_is_non_blocking_and_choices_work(
    qapp, tmp_path
):
    window = MainWindow(
        settings=AppSettings.load(tmp_path / "settings.json"),
        credentials=_credentials(),
    )
    gate = threading.Event()
    started = threading.Event()
    second_gate = threading.Event()
    second_started = threading.Event()
    try:
        window.show()
        qapp.processEvents()

        def work() -> str:
            started.set()
            gate.wait(5)
            return "saved"

        completed: list[object] = []
        window.job_controller.submit(
            work,
            lambda value: completed.append(value),
            completed.append,
        )
        _wait_until(qapp, started.is_set)

        window.close()
        assert window.isVisible()
        dialog = window.close_confirmation_dialog
        assert dialog is not None
        assert dialog.isVisible()
        assert dialog.wait_button.text() == "Wait for the response to be saved"
        assert dialog.close_after_button.text() == "Close after the current call"
        dialog_text = dialog.message_label.text().lower()
        assert "wait" in dialog_text
        assert "close" in dialog_text

        dialog.wait_button.click()
        qapp.processEvents()
        assert not dialog.isVisible()
        assert window.isVisible()
        assert completed == []

        gate.set()
        _wait_until(qapp, lambda: completed == ["saved"])
        assert window.isVisible()

        def second_work() -> str:
            second_started.set()
            second_gate.wait(5)
            return "saved second"

        second_completed: list[object] = []
        second_job = window.job_controller.submit(
            second_work,
            lambda value: second_completed.append(value),
            second_completed.append,
        )
        _wait_until(qapp, second_started.is_set)

        window.close()
        assert window.isVisible()
        dialog2 = window.close_confirmation_dialog
        assert dialog2 is not None
        assert dialog2.isVisible()
        dialog2.close_after_button.click()
        qapp.processEvents()
        assert window.isVisible()
        assert second_completed == []

        second_gate.set()
        _wait_until(qapp, lambda: not window.isVisible())
        assert second_completed == ["saved second"]
        assert not window.job_controller.is_running(second_job)
    finally:
        gate.set()
        second_gate.set()
        if window.isVisible():
            window.close()


def test_main_window_compacts_header_navigation_and_status_rows(qapp, tmp_path):
    settings = AppSettings.load(tmp_path / "settings.json")
    window = MainWindow(settings=settings, credentials=_credentials())
    try:
        window.show()
        qapp.processEvents()
        assert window.minimumWidth() == 1000
        assert window.minimumHeight() == 700
        assert list(window.navigation_buttons) == [
            "Production",
            "Review",
            "Inventory",
            "Project",
        ]
        widgets = [
            window.title_label,
            window.project_label,
            window.theme_selector,
            window.open_settings_button,
            *window.navigation_buttons.values(),
            window.set_selector,
            window.progress_label,
            window.model_label,
            window.activity_label,
            window.session_cost_label,
            window.project_cost_label,
        ]
        for widget in widgets:
            assert widget is not None
            assert window.isAncestorOf(widget)
            assert widget.isVisible()

        title_top = window.title_label.mapTo(window, QPoint(0, 0)).y()
        status_bottom = (
            window.project_cost_label.mapTo(window, QPoint(0, 0)).y()
            + window.project_cost_label.height()
        )
        assert status_bottom - title_top < 160

        row_center = (
            window.set_selector.mapTo(window, QPoint(0, 0)).y()
            + window.set_selector.height() / 2
        )
        for name, button in window.navigation_buttons.items():
            center = button.mapTo(window, QPoint(0, 0)).y() + button.height() / 2
            assert abs(center - row_center) <= 2, (name, center, row_center)
    finally:
        window.close()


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


def test_cli_smoke_test_uses_isolated_settings_and_avoids_network_or_keyring(
    qapp, tmp_path, monkeypatch
):
    config_dir = tmp_path / "config-home"
    data_dir = tmp_path / "data-home"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_dir))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    import keyring

    def forbidden(*args, **kwargs):
        raise AssertionError("smoke test must not touch the OS keyring")

    monkeypatch.setattr(keyring, "get_password", forbidden)
    monkeypatch.setattr(keyring, "set_password", forbidden)
    monkeypatch.setattr(keyring, "delete_password", forbidden)

    def forbidden_default_path():
        raise AssertionError("smoke test must not touch persistent settings")

    monkeypatch.setattr(
        AppSettings, "default_path", staticmethod(forbidden_default_path)
    )

    import socket

    def forbidden_network(*args, **kwargs):
        raise AssertionError("smoke test must not open a network connection")

    monkeypatch.setattr(socket, "create_connection", forbidden_network)
    monkeypatch.setattr(socket.socket, "connect", forbidden_network)

    assert main(["--smoke-test"]) == 0
    assert not config_dir.exists()
    assert not data_dir.exists()


def test_cli_smoke_test_subprocess_exits_zero_with_isolated_directories(
    tmp_path,
):
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["XDG_CONFIG_HOME"] = str(tmp_path / "config")
    env["XDG_DATA_HOME"] = str(tmp_path / "data")
    env.pop("OPENROUTER_API_KEY", None)
    repo_root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-m", "assetgen", "--smoke-test"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert not (tmp_path / "config").exists()
    assert not (tmp_path / "data").exists()
