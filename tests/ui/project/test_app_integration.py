"""Launcher and MainWindow integration tests for the shipped application shell."""

from __future__ import annotations

import shutil
import sys
import time
from pathlib import Path

import pytest

from assetgen.acceptance import LLM_INVENTORY_TEXT, RecordingImageProvider
from assetgen.approval import ApprovalService
from assetgen.formats.inventory import write_inventory
from assetgen.project.inventory import InventoryService
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.project.templates import TemplateService
from assetgen.project.working import WorkingRepository
from assetgen.sets import SetService
from assetgen.ui.launcher import ProjectLauncher
from assetgen.ui.theme import ThemeManager

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "exitwound"
if str(FIXTURES) not in sys.path:
    sys.path.insert(0, str(FIXTURES))

from synthetic_current import build_current_checkout  # noqa: E402


def _credentials():
    return CredentialService(env={}, keyring_backend=None)


def _no_modal_confirm(_message: str) -> bool:
    return True


class _AutoPicker:
    def __init__(self, catalog, **kwargs):
        self.catalog = catalog
        self.kwargs = kwargs
        self.initial_model_id = kwargs.get("initial_model_id")

    def present_model(self):
        model_id = self.initial_model_id
        models = self.catalog.models()
        if model_id is not None:
            for model in models:
                if model.id == model_id:
                    return model
        return models[0]


class _AutoGenerationDialog:
    def __init__(self, confirm_callback=None):
        self.confirm_callback = confirm_callback
        self.error_text = ""
        self.prepared = None
        self.confirmation = None

    def present(self, prepared):
        self.prepared = prepared
        self.confirmation = self.confirm_callback(prepared)
        return self.confirmation


def _launcher(tmp_path: Path, *, settings_name: str = "settings.json", **kwargs):
    settings = AppSettings.load(tmp_path / settings_name)
    launcher = ProjectLauncher(settings, credentials=_credentials(), **kwargs)
    return launcher, launcher.window, settings


def test_launcher_new_project_modes_and_import_without_open_project(
    qapp, tmp_path, make_store, asset_factory
):
    source = make_store(
        (asset_factory("A", order=10, groups=("character/nika",)),),
    )
    templates_dir = tmp_path / "templates"
    template_root = TemplateService.save_template(
        source.root,
        templates_dir / "Portable.assetgen-template",
        name="Portable",
    )
    assert template_root.is_dir()
    source.close()

    launcher, window, settings = _launcher(
        tmp_path,
        templates_dir=templates_dir,
        new_project_path_chooser=lambda selected=[None]: selected[0],
    )
    try:
        window.show()
        qapp.processEvents()

        # Blank project via the New-project chooser.
        dialog = launcher.open_new_project_dialog()
        assert dialog.isVisible()
        assert dialog.mode_combo.findData("blank") >= 0
        assert dialog.mode_combo.findData("template") >= 0
        assert dialog.mode_combo.findData("llm") >= 0
        blank_dir = tmp_path / "Blank.assetgen"
        dialog.blank_name_edit.setText("Blank")
        dialog.blank_path_edit.setText(str(blank_dir))
        qapp.processEvents()
        assert dialog.create_button.isEnabled()
        dialog.create_button.click()
        qapp.processEvents()
        assert launcher.store is not None
        assert launcher.store.root == blank_dir.resolve(strict=False)
        assert window.current_destination == "Production"
        assert window.production_workspace is not None

        # LLM-authored text must be previewed before creation and rejects errors.
        dialog = launcher.open_new_project_dialog()
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("llm"))
        dialog.llm_name_edit.setText("LLM")
        llm_dir = tmp_path / "LLM.assetgen"
        dialog.llm_path_edit.setText(str(llm_dir))
        dialog.inventory_text_edit.setPlainText("# AssetGen Inventory 9\nbroken")
        dialog.validate_inventory_button.click()
        qapp.processEvents()
        assert dialog.create_button.isEnabled() is False
        assert "error" in dialog.validation_summary_label.text().lower()
        assert dialog.preview_text.toPlainText().startswith("Validation errors")
        inventory_file = tmp_path / "llm-inventory.txt"
        inventory_file.write_text(LLM_INVENTORY_TEXT, encoding="utf-8")
        assert dialog.load_inventory_file(inventory_file) == inventory_file
        qapp.processEvents()
        assert "Valid" in dialog.validation_summary_label.text()
        assert dialog.create_button.isEnabled()
        dialog.create_button.click()
        qapp.processEvents()
        assert dialog.last_error is None
        assert launcher.store.root == llm_dir.resolve(strict=False)
        assert {group.id for group in launcher.store.load_config().groups} == {
            "environment",
            "character/nika",
        }
        assert [asset.id for asset in InventoryService(launcher.store).assets()] == [
            "BG01",
            "CH-NI",
        ]

        # Template mode instantiates through the picker into a new attached project.
        dialog = launcher.open_new_project_dialog()
        dialog.mode_combo.setCurrentIndex(dialog.mode_combo.findData("template"))
        picker = dialog.template_picker
        assert picker.templates_dir == templates_dir
        picker.refresh()
        assert picker.select_template("Portable") is not None
        template_dir = tmp_path / "FromTemplate.assetgen"
        picker.project_name_input.setText("From Template")
        picker.project_directory_input.setText(str(template_dir))
        qapp.processEvents()
        assert picker.instantiate_button.isEnabled()
        picker.instantiate_button.click()
        qapp.processEvents()
        assert launcher.store is not None
        assert launcher.store.root == template_dir.resolve(strict=False)
        assert launcher.store.load_config().name == "From Template"
        assert [asset.id for asset in InventoryService(launcher.store).assets()] == ["A"]
        assert dialog.isVisible() is False

        # Import works from the landing page with no project open.
        launcher.close_project()
        qapp.processEvents()
        assert launcher.store is None
        assert window.content_stack.currentWidget() is launcher.landing_page
        source_checkout = tmp_path / "checkout"
        info = build_current_checkout(source_checkout)
        destination = tmp_path / "Imported.assetgen"
        launcher._import_source_chooser = lambda: source_checkout
        launcher._import_document_chooser = lambda: info["document_path"]
        launcher._import_destination_chooser = lambda: destination
        launcher.import_project_button.click()
        qapp.processEvents()
        wizard = launcher.import_wizard
        assert wizard is not None
        assert wizard.isVisible()
        wizard.browse_source_button.click()
        wizard.browse_document_button.click()
        wizard.browse_destination_button.click()
        qapp.processEvents()
        assert wizard.source_edit.text() == str(source_checkout)
        assert wizard.document_edit.text() == str(info["document_path"])
        assert wizard.destination_edit.text() == str(destination)
        wizard.analyze_button.click()

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and wizard.current_plan is None:
            qapp.processEvents()
            if wizard.last_error is not None:
                break
            time.sleep(0.01)
        assert wizard.current_plan is not None, wizard.error_label.text()
        assert launcher.store is None
        wizard.confirm_checkbox.setChecked(True)
        wizard.execute_button.click()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            qapp.processEvents()
            if wizard.last_report is not None and launcher.store is not None and not wizard.busy:
                break
            if wizard.last_error is not None:
                break
            time.sleep(0.01)
        assert wizard.last_error is None, wizard.error_label.text()
        assert launcher.store is not None
        assert launcher.store.root == destination.resolve(strict=False)
        assert wizard.source_unchanged is True
        assert window.current_destination == "Production"
        assert window.project_workspace.detect_sync_adapter_id() == "exitwound"
    finally:
        try:
            if launcher.import_wizard is not None:
                launcher.import_wizard.close()
        except Exception:
            pass
        launcher.close_project()
        window.close()


def test_shell_recording_provider_preflight_generation_inventory_edit_and_sets(
    qapp, tmp_path, asset_factory, wait_until
):
    from PySide6.QtWidgets import QPushButton

    from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
    from assetgen.formats.inventory import write_inventory
    from assetgen.project.inventory import InventoryService

    provider = RecordingImageProvider()
    models = provider.list_models()
    model_id = next(model.id for model in models if "multi" not in model.id)
    settings_path = tmp_path / "settings.json"
    settings = AppSettings.load(settings_path)
    settings.model_id = model_id
    settings.save()
    launcher = ProjectLauncher(
        settings,
        credentials=_credentials(),
        provider_factory=lambda: provider,
    )
    window = launcher.window
    try:
        window.show()
        qapp.processEvents()
        store = launcher.create_project(tmp_path / "Shell.assetgen", "Shell")
        asset_a = AssetDefinition(
            id="A",
            title="Alpha",
            kind="sprite",
            order=10,
            generate=True,
            output=OutputSpec(
                size=(64, 64),
                aspect=(1, 1),
                alpha=Alpha.OPAQUE,
                format=ImageFormat.PNG,
                destination="assets/A.png",
            ),
            prompt="Generate Alpha",
        )
        InventoryService(store).replace_inventory(
            write_inventory((asset_a,)),
            expected_hash=store.inventory_hash(),
            actor="Test",
        )
        window._on_inventory_changed(store.inventory_hash())
        window.inventory_workspace.refresh()
        window.production_workspace.refresh()
        window.production_workspace.select_asset("A")
        qapp.processEvents()
        controller = window.production_controller
        assert controller is not None
        assert controller.chosen_model_id == model_id
        assert window.model_label.text() == f"Model: {model_id}"
        assert "Approved: 0/1" in window.progress_label.text()
        assert window.set_selector.count() == 1

        # Recording provider + real catalog/preflight/confirmation through the shell.
        controller._model_picker_factory = lambda catalog, **kwargs: _AutoPicker(
            catalog, **kwargs
        )
        controller._generation_dialog_factory = _AutoGenerationDialog
        assert controller.request_generate("A") is True
        wait_until(
            lambda: controller.last_record is not None
            and not controller.is_generating,
            timeout=5.0,
        )
        record = controller.last_record
        assert record is not None and record.asset_id == "A"
        assert record.model == model_id
        assert len(provider.calls) == 1
        assert provider.calls[0].n == 1
        assert provider.calls[0].model == model_id
        assert "Attempt 1 saved" in (controller.status_text or "")
        assert "Session cost:" in window.session_cost_label.text()
        assert "$0.0000" not in window.session_cost_label.text()
        assert "Project cost:" in window.project_cost_label.text()
        assert "—" not in window.project_cost_label.text()
        assert window.activity_label.text() == "Generation: idle"
        assert window.production_workspace.details.status_label.text().endswith(
            "Pending"
        )

        # Inventory edit through the real Inventory workspace refreshes the shell.
        asset_b = AssetDefinition(
            id="B",
            title="Beta",
            kind="sprite",
            order=20,
            generate=True,
            output=OutputSpec(
                size=(64, 64),
                aspect=(1, 1),
                alpha=Alpha.OPAQUE,
                format=ImageFormat.PNG,
                destination="assets/B.png",
            ),
            prompt="Generate Beta",
        )
        raw = window.inventory_workspace.raw_editor
        raw.text_edit.setPlainText(write_inventory((asset_a, asset_b)))
        assert raw.validate_text().diagnostics == ()
        assert raw.save() is True
        qapp.processEvents()
        assert [asset.id for asset in InventoryService(store).assets()] == ["A", "B"]
        assert [
            item.asset_id
            for item in window.production_workspace.browser.model.items()
        ] == ["A", "B"]
        assert "Approved: 0/2" in window.progress_label.text()

        # Set switching via the persistent top-bar selector updates the shell.
        created = window.project_workspace.set_manager.create_empty_set("Backup")
        assert created is not None and created.set_id == "backup"
        qapp.processEvents()
        assert window.set_selector.count() == 2
        window.set_selector.setCurrentIndex(window.set_selector.findData("backup"))
        qapp.processEvents()
        assert store.load_config().active_set == "backup"
        assert window.production_workspace.active_set_id == "backup"
        window.set_selector.setCurrentIndex(window.set_selector.findData("original"))
        qapp.processEvents()
        assert store.load_config().active_set == "original"
        assert window.production_workspace.active_set_id == "original"
        assert "Approved: 0/2" in window.progress_label.text()
    finally:
        launcher.close_project()
        window.close()


def test_launcher_relaunch_restores_project_model_set_selection_filters_theme_and_layout(
    qapp, tmp_path, make_store, asset_factory, add_attempt, approve_asset
):
    from PySide6.QtGui import QPalette

    from assetgen.ui.theme import DARK_THEME

    store = make_store(
        (
            asset_factory("A", order=10, title="Alpha", references=()),
            asset_factory("B", order=20, title="Beta", references=()),
            asset_factory("C", order=30, title="Gamma", references=()),
        ),
        name="Restore",
        root=tmp_path / "Restore.assetgen",
    )
    project_root = store.root
    add_attempt(store, "A", number=1)
    approve_asset(store, "A", 1)
    add_attempt(store, "B", number=1)
    working_prompt = "Persisted working prompt B"
    WorkingRepository(store).save_prompt_override("original", "B", working_prompt)
    model_id = RecordingImageProvider().list_models()[0].id
    store.close()

    settings_path = tmp_path / "settings.json"
    initial_theme = ThemeManager.current_mode()
    launcher = None
    window = None
    relaunched = None
    restored_window = None
    try:
        settings = AppSettings.load(settings_path)
        settings.model_id = model_id
        settings.save()
        launcher = ProjectLauncher(
            settings,
            credentials=_credentials(),
            provider_factory=lambda: RecordingImageProvider(),
        )
        window = launcher.window
        window.resize(1110, 760)
        window.move(31, 42)
        window.set_theme("dark")
        window.show()
        qapp.processEvents()
        opened = launcher.open_project(project_root)
        window.set_selector.setCurrentIndex(window.set_selector.findData("original"))
        qapp.processEvents()
        workspace = window.production_workspace
        workspace.select_asset("B")
        workspace.select_attempt(1)
        workspace.browser.search_edit.setText("beta")
        workspace.browser.status_combo.setCurrentIndex(
            workspace.browser.status_combo.findData("pending")
        )
        workspace.browser.grid_button.click()
        qapp.processEvents()
        width = workspace.splitter.width()
        requested = [300, 594, max(120, width - 300 - 594)]
        workspace.set_pane_sizes(requested)
        qapp.processEvents()
        pane_sizes = list(workspace.pane_sizes())
        controller = window.production_controller
        controller.set_viewer_background("dark")
        controller.viewer.canvas.set_zoom(1.5)
        controller.comparison.set_mode("divider")
        qapp.processEvents()
        workspace.persist_state()
        qapp.processEvents()
        geometry = (window.width(), window.height(), window.x(), window.y())
        window.close()
        qapp.processEvents()
        assert launcher.store is None
        window = None
        launcher = None

        saved = AppSettings.load(settings_path)
        assert saved.window_state["last_open_project"] == str(
            project_root.resolve(strict=False)
        )
        assert saved.theme == "dark"

        relaunched = ProjectLauncher(
            saved,
            credentials=_credentials(),
            provider_factory=lambda: RecordingImageProvider(),
        )
        restored_window = relaunched.window
        restored_window.show()
        qapp.processEvents()
        qapp.processEvents()
        reopened = relaunched.store
        assert reopened is not None
        assert reopened.root == project_root.resolve(strict=False)
        assert restored_window.current_destination == "Production"
        assert restored_window.width() == geometry[0]
        assert restored_window.height() == geometry[1]
        assert restored_window.x() == geometry[2]
        assert restored_window.y() == geometry[3]
        assert ThemeManager.current_mode() == "dark"
        assert restored_window.theme_selector.currentData() == "dark"
        assert qapp.palette().color(QPalette.ColorRole.Window).name().lower() == (
            DARK_THEME["surface"].lower()
        )
        restored_workspace = restored_window.production_workspace
        assert restored_workspace.active_set_id == "original"
        assert restored_workspace.selected_asset_id == "B"
        assert restored_workspace.selected_attempt_number == 1
        assert (
            restored_workspace.details.prompt_editor.toPlainText() == working_prompt
        )
        assert restored_workspace.browser.search_edit.text() == "beta"
        assert restored_workspace.browser.status_combo.currentData() == "pending"
        assert restored_workspace.browser.presentation == "grid"
        assert list(restored_workspace.pane_sizes()) == pane_sizes
        restored_controller = restored_window.production_controller
        assert restored_controller.chosen_model_id == model_id
        assert restored_window.model_label.text() == f"Model: {model_id}"
        assert restored_controller.viewer.canvas.background_mode == "dark"
        assert abs(restored_controller.viewer.canvas.zoom_factor - 1.5) < 1e-6
        assert restored_controller.comparison.mode == "divider"
    finally:
        for widget in (restored_window, window):
            if widget is not None:
                try:
                    widget.close()
                except Exception:
                    pass
        for item in (relaunched, launcher):
            if item is not None:
                try:
                    item.close_project()
                except Exception:
                    pass
        qapp.processEvents()
        try:
            ThemeManager.apply(initial_theme)
            qapp.processEvents()
        except Exception:
            pass


def test_shell_revoke_and_group_copy_actions_cross_workspace_refresh(
    qapp, tmp_path, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store(
        (
            asset_factory("BG01", order=10, groups=("props",)),
            asset_factory("BG02", order=20, groups=("props",)),
            asset_factory(
                "TARGET",
                order=30,
                references=("BG01", "BG02"),
            ),
        ),
        root=tmp_path / "Revoke.assetgen",
    )
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    add_attempt(store, "TARGET", number=1)
    target_approval = approve_asset(store, "TARGET", 1)
    export_path = store.root / target_approval.export_path
    export_bytes = export_path.read_bytes()
    SetService(store).create_empty("Backup")
    add_attempt(store, "BG02", number=1, set_id="backup")
    approve_asset(store, "BG02", 1, set_id="backup")
    project_root = store.root
    store.close()

    settings = AppSettings.load(tmp_path / "settings.json")
    launcher = ProjectLauncher(
        settings,
        credentials=_credentials(),
        confirm=_no_modal_confirm,
    )
    window = launcher.window
    try:
        window.show()
        qapp.processEvents()
        opened = launcher.open_project(project_root)
        qapp.processEvents()
        production = window.production_workspace
        production.confirm_group_copy = lambda _message: True
        production.select_asset("TARGET")
        qapp.processEvents()
        details = production.details
        assert "Approved: 2/3" in window.progress_label.text()
        copy_button = details.reference_widgets["BG02"]["group_copy_buttons"][0]
        copy_button.click()
        qapp.processEvents()
        assert opened.load_state("original").asset_state("BG02").is_approved
        assert production.last_group_copy_preview is not None
        assert production.last_group_copy_error is None
        assert "Approved: 3/3" in window.progress_label.text()
        assert window.project_workspace.set_manager.sets_table.rowCount() == 2

        # Revoke the TARGET approval through the real shell controller/confirm.
        assert details.revoke_button.isEnabled()
        details.revoke_button.click()
        qapp.processEvents()
        assert ApprovalService(opened).current_approval("original", "TARGET") is None
        assert not opened.load_state("original").asset_state("TARGET").is_approved
        assert export_path.read_bytes() == export_bytes
        assert "Approved: 2/3" in window.progress_label.text()
        review = window.review_workspace
        assert review.select_asset("TARGET") is True
        qapp.processEvents()
        assert review.revoke_button.isEnabled() is False
        production.select_asset("TARGET")
        qapp.processEvents()
        assert "Pending" in details.status_label.text()

        # Re-approve and revoke from the Review workspace; Production refreshes.
        assert review.select_attempt(1) is True
        review.reviewer_name_input.setText("Alice")
        assert review.request_review() is not None, review.last_error
        approved = review.approve_selected()
        assert approved is not None, review.last_error
        qapp.processEvents()
        assert ApprovalService(opened).current_approval("original", "TARGET") is not None
        assert "Approved: 3/3" in window.progress_label.text()
        assert review.select_asset("TARGET") is True
        qapp.processEvents()
        assert review.revoke_button.isEnabled()
        review.revoke_button.click()
        qapp.processEvents()
        assert ApprovalService(opened).current_approval("original", "TARGET") is None
        assert "Approved: 2/3" in window.progress_label.text()
        assert (
            production.details.status_label.text().endswith("Pending")
            or "Pending" in production.details.status_label.text()
        )
    finally:
        launcher.close_project()
        window.close()


def test_shell_exitwound_import_opens_sync_dialog_with_adapter_preview_and_commit(
    qapp, tmp_path, wait_until
):
    from assetgen.integrations.exitwound.sync import ExitWoundSynchronizer

    source = tmp_path / "checkout"
    info = build_current_checkout(source)
    target = tmp_path / "target"
    shutil.copytree(source, target)
    destination = tmp_path / "Imported.assetgen"
    launcher = ProjectLauncher(
        AppSettings.load(tmp_path / "settings.json"),
        credentials=_credentials(),
        import_source_chooser=lambda: source,
        import_document_chooser=lambda: info["document_path"],
        import_destination_chooser=lambda: destination,
    )
    window = launcher.window
    try:
        window.show()
        qapp.processEvents()
        launcher.import_project_button.click()
        qapp.processEvents()
        wizard = launcher.import_wizard
        assert wizard is not None
        wizard.browse_source_button.click()
        wizard.browse_document_button.click()
        wizard.browse_destination_button.click()
        wizard.analyze_button.click()
        wait_until(lambda: wizard.current_plan is not None or wizard.last_error is not None, timeout=10.0)
        assert wizard.current_plan is not None, wizard.error_label.text()
        wizard.confirm_checkbox.setChecked(True)
        wizard.execute_button.click()
        wait_until(
            lambda: (
                wizard.last_report is not None
                and launcher.store is not None
                and not wizard.busy
            )
            or wizard.last_error is not None,
            timeout=15.0,
        )
        assert wizard.last_error is None, wizard.error_label.text()
        assert launcher.store is not None
        project_workspace = window.project_workspace
        assert project_workspace.detect_sync_adapter_id() == "exitwound"
        dialog = project_workspace.open_sync_dialog()
        assert dialog is not None
        assert dialog.adapter_id == "exitwound"
        assert isinstance(dialog.exporter, ExitWoundSynchronizer)
        assert dialog.adapter_selector.currentData() == "exitwound"
        assert dialog.connect_target(target) is not None
        plan = dialog.preview_sync()
        assert plan is not None, dialog.error_label.text()
        assert dialog.last_error is None
        preview_text = dialog.preview_text.toPlainText()
        assert f"Adapter: {plan.target.adapter_id}" in preview_text
        assert "Exit Wound synchronization plan details:" in preview_text
        assert "Registers:" in preview_text
        assert "Figure measurements:" in preview_text
        assert (
            dialog._exitwound_details is not None
            and dialog._exitwound_details.get("registers")
        )
        assert dialog.confirm_sync() is True
        wait_until(
            lambda: dialog.last_report is not None
            or dialog.last_error is not None,
            timeout=15.0,
        )
        assert dialog.last_error is None
        report = dialog.last_report
        assert report is not None
        assert report.set_id == plan.set_id
        assert report.plan_hash == plan.plan_hash
        assert report.target_validated is True
        assert report.conflicts == ()
        assert (target / "game/content/assets.json").is_file()
        dialog.close()
        wizard.close()
    finally:
        try:
            if launcher.import_wizard is not None:
                launcher.import_wizard.close()
        except Exception:
            pass
        try:
            if window.project_workspace.sync_dialog is not None:
                window.project_workspace.sync_dialog.close()
        except Exception:
            pass
        launcher.close_project()
        window.close()
