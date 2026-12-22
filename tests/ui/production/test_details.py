"""Tests for the asset details pane: requirements, references, prompt, attempts."""

from __future__ import annotations

import time

from assetgen.domain.models import Alpha, GroupDefinition, ImageFormat
from assetgen.project.working import WorkingRepository
from assetgen.sets import SetService
from assetgen.ui.controllers import MutationGate
from assetgen.ui.production import AssetDetailsPane, ProductionWorkspace
from assetgen.ui.production.viewmodels import attempt_display
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QFocusEvent, QPixmap, QTextCursor
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QLabel, QPushButton, QSizePolicy


def test_details_pane_displays_requirements_and_acceptance(
    qapp, make_store, asset_factory
):
    assets = (
        asset_factory(
            "REF-PC",
            title="Protagonist identity reference sheet",
            kind="reference",
            order=10,
            size=(1200, 1600),
            source_size=(2048, 2048),
            aspect=(3, 4),
            alpha=Alpha.TRANSPARENT,
            image_format=ImageFormat.WEBP,
            destination="assets/ref/REF-PC.webp",
            mood="Grounded and restrained.",
            acceptance="Three requested views are present.",
        ),
        asset_factory(
            "NO-ACC",
            title="Plain asset",
            kind="prop",
            order=20,
            generate=False,
            mood=None,
            acceptance=None,
        ),
    )
    store = make_store(assets)
    details = AssetDetailsPane()
    details.set_asset(store, "original", "REF-PC")

    assert details.asset_id_label.text() == "REF-PC"
    assert details.title_label.text() == "Protagonist identity reference sheet"
    assert "Pending" in details.status_label.text()
    assert (
        details.scroll_area.horizontalScrollBarPolicy()
        == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    )
    assert details.requirement_key_labels["Target size"].text() == "Target size"
    assert details.requirement_labels["Target size"].text() == "1200x1600"
    joined = "\n".join(label.text() for label in details.requirement_labels.values())
    assert "1200x1600" in joined
    assert "2048x2048" in joined
    assert "3:4" in joined
    assert "transparent" in joined
    assert "webp" in joined
    assert "assets/ref/REF-PC.webp" in joined
    assert "Grounded and restrained." in joined
    assert "Three requested views are present." in joined
    assert "reference" in joined

    # Effective requirement row data matches the spec fields.
    rows = dict(details.requirement_rows())
    assert "Target size" in rows
    assert "Preferred source size" in rows
    assert "Aspect" in rows
    assert "Alpha" in rows
    assert "Export format" in rows
    assert "Destination" in rows
    assert "Mood" in rows
    assert "Acceptance" in rows
    assert rows["Target size"] == "1200x1600"
    assert rows["Preferred source size"] == "2048x2048"
    assert rows["Aspect"] == "3:4"
    assert rows["Alpha"] == "transparent"
    assert rows["Export format"] == "webp"

    details.set_asset(store, "original", "NO-ACC")
    joined = "\n".join(label.text() for label in details.requirement_labels.values())
    assert "No acceptance text specified" in joined
    assert "Not set" in joined
    rows = dict(details.requirement_rows())
    assert rows["Acceptance"] == "No acceptance text specified."
    assert rows["Mood"] == "Not specified"
    assert rows["Preferred source size"] == "Not set"
    assert "Generate: no" in joined or "no" in rows.get("Generate", "").lower()


def test_details_pinned_actions_and_selected_candidate_status(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("A"),))
    attempt2 = add_attempt(store, "A", number=2)
    details = AssetDetailsPane()
    details.resize(380, 620)
    details.show()
    details.set_asset(store, "original", "A")
    qapp.processEvents()

    assert details.actions_bar.isVisible()
    assert details.revoke_button.property("danger") is True
    assert (
        details.status_label.sizePolicy().horizontalPolicy()
        == QSizePolicy.Policy.Maximum
    )
    assert (
        details.attempt_status_label.sizePolicy().horizontalPolicy()
        == QSizePolicy.Policy.Maximum
    )
    for button in (
        details.generate_button,
        details.approve_button,
        details.compare_button,
        details.revoke_button,
    ):
        assert details.actions_bar.isAncestorOf(button)
    assert details.generate_button.parentWidget() is details.actions_bar
    scrollbar = details.scroll_area.verticalScrollBar()
    scrollbar.setValue(scrollbar.maximum())
    qapp.processEvents()
    assert details.actions_bar.isVisible()

    display = attempt_display(store, attempt2)
    details.set_attempt(display, approved=True)
    qapp.processEvents()
    assert details.attempt_status_label.text() == "Approved candidate"
    assert details.attempt_status_label.property("badge") == "approved"
    assert details.attempt_status_label.isVisible()
    assert details.attempt_value_labels["Attempt"].text() == "2"

    details.set_attempt(display, approved=False)
    qapp.processEvents()
    assert details.attempt_status_label.text() == "Not approved"
    assert details.attempt_status_label.property("badge") == "pending"
    assert details.attempt_status_label.isVisible()

    details.set_attempt(None)
    qapp.processEvents()
    assert details.attempt_status_label.isHidden()
    details.close()


def test_details_content_fits_declared_minimum_width_without_horizontal_overflow(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("A", prompt="Inventory prompt for A"),))
    attempt = add_attempt(store, "A", number=1)
    details = AssetDetailsPane()
    details.resize(340, 620)
    details.show()
    details.set_asset(store, "original", "A")
    details.set_attempt(attempt_display(store, attempt), approved=True)
    qapp.processEvents()

    viewport_width = details.scroll_area.viewport().width()
    content = details.scroll_area.widget()
    assert content.minimumSizeHint().width() <= viewport_width
    assert content.width() <= viewport_width
    assert details.scroll_area.horizontalScrollBar().maximum() == 0
    details.close()


def test_missing_reference_group_copy_fits_narrow_details_width(
    qapp, make_store, add_attempt, approve_asset, groups, asset_factory
):
    long_group = "character/very-long-group-id-that-would-overflow-a-details-pane"
    long_set = "Backup With A Very Long Set Name For Overflow"
    group_defs = groups + (
        GroupDefinition(
            id=long_group,
            display_name="Long group",
            aliases=(),
            description="Long group used to test narrow details rows.",
        ),
    )
    assets = (
        asset_factory("BG01", order=10, kind="background", groups=(long_group,)),
        asset_factory("BG02", order=20, kind="background", groups=(long_group,)),
        asset_factory(
            "TARGET",
            order=30,
            kind="sprite",
            references=("BG01", "BG02"),
        ),
    )
    store = make_store(assets, groups_=group_defs)
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    backup = SetService(store).create_empty(long_set)
    assert len(backup.set_id) > 20
    add_attempt(store, "BG02", number=1, set_id=backup.set_id)
    approve_asset(store, "BG02", 1, set_id=backup.set_id)

    for width in (400, 340):
        details = AssetDetailsPane()
        details.resize(width, 700)
        details.show()
        details.set_asset(store, "original", "TARGET")
        qapp.processEvents()
        viewport_width = details.scroll_area.viewport().width()
        content = details.scroll_area.widget()
        assert content.minimumSizeHint().width() <= viewport_width
        assert content.width() <= viewport_width
        assert details.scroll_area.horizontalScrollBar().maximum() == 0
        copy_buttons = details.reference_widgets["BG02"]["group_copy_buttons"]
        assert len(copy_buttons) == 1
        assert "copy" in copy_buttons[0].text().lower()
        assert long_group in copy_buttons[0].text()
        assert backup.set_id in copy_buttons[0].text()
        assert copy_buttons[0].width() <= viewport_width
        details.close()


def test_workspace_details_attempt_status_badge_tracks_approved_candidate(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("A", title="Alpha"),))
    add_attempt(store, "A", number=1)
    add_attempt(store, "A", number=2)
    approve_asset(store, "A", 2)
    workspace = ProductionWorkspace(store=store)
    workspace.resize(1200, 760)
    workspace.show()
    qapp.processEvents()

    workspace.select_asset("A")
    qapp.processEvents()
    assert workspace.details.attempt_status_label.text() == "Approved candidate"
    assert workspace.details.attempt_status_label.property("badge") == "approved"
    assert workspace.details.attempt_status_label.isVisible()

    workspace.select_attempt(1)
    qapp.processEvents()
    assert workspace.details.attempt_status_label.text() == "Not approved"
    assert workspace.details.attempt_status_label.property("badge") == "pending"
    assert workspace.details.attempt_status_label.isVisible()

    workspace.select_attempt(2)
    qapp.processEvents()
    assert workspace.details.attempt_status_label.text() == "Approved candidate"
    workspace.close()


def test_references_show_state_thumbnails_and_missing_reference_actions(
    qapp, make_store, add_attempt, approve_asset, groups, asset_factory
):
    assets = (
        asset_factory("BG01", order=10, kind="background", groups=("props",)),
        asset_factory("BG02", order=20, kind="background", groups=("props",)),
        asset_factory(
            "TARGET",
            order=30,
            kind="sprite",
            references=("BG01", "BG02"),
        ),
        asset_factory(
            "PLAIN",
            order=40,
            kind="sprite",
            references=("BG01",),
        ),
    )
    store = make_store(assets, groups_=groups)
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)

    # A second set has BG02 approved in the same group, enabling group copy.
    sets = SetService(store)
    backup = sets.create_empty("Backup")
    assert backup.set_id == "backup"
    add_attempt(store, "BG02", number=1, set_id="backup")
    approve_asset(store, "BG02", 1, set_id="backup")

    details = AssetDetailsPane()
    details.set_asset(store, "original", "TARGET")

    entries = {entry.asset_id: entry for entry in details.reference_entries}
    assert list(entries) == ["BG01", "BG02"]
    assert entries["BG01"].approved is True
    assert entries["BG01"].status_text == "Approved"
    assert entries["BG01"].thumbnail_path is not None
    assert entries["BG01"].thumbnail_path.name == "BG01.png"
    bg02 = entries["BG02"]
    assert bg02.approved is False
    assert "Missing" in bg02.status_text
    assert bg02.thumbnail_path is None
    assert bg02.issue_messages
    assert any(
        option.group_id == "props" and option.source_set == "backup"
        for option in bg02.group_copy_options
    )
    option = next(
        option
        for option in bg02.group_copy_options
        if option.group_id == "props" and option.source_set == "backup"
    )
    assert option.preview is not None
    assert "BG02" in option.preview.approved_members

    bg01_widgets = details.reference_widgets["BG01"]
    assert bg01_widgets["thumbnail"].pixmap() is not None
    assert not bg01_widgets["thumbnail"].pixmap().isNull()
    assert bg01_widgets["navigate_button"] is None
    assert bg01_widgets["group_copy_buttons"] == []

    bg02_widgets = details.reference_widgets["BG02"]
    navigate = bg02_widgets["navigate_button"]
    assert isinstance(navigate, QPushButton)
    copy_buttons = bg02_widgets["group_copy_buttons"]
    assert len(copy_buttons) == 1
    copy_button = copy_buttons[0]
    assert "copy" in copy_button.text().lower()
    assert "props" in copy_button.text()
    assert "backup" in copy_button.text()

    navigated = QSignalSpy(details.reference_navigate_requested)
    navigate.click()
    assert navigated.count() == 1
    assert navigated.at(0)[0] == "BG02"

    copied = QSignalSpy(details.group_copy_requested)
    copy_button.click()
    assert copied.count() == 1
    assert copied.at(0)[0] == "props"
    assert copied.at(0)[1] == "backup"

    # Approved reference offers no missing actions; no group copy without a
    # matching approved asset in another set.
    details.set_asset(store, "original", "PLAIN")
    plain_entries = {entry.asset_id: entry for entry in details.reference_entries}
    assert plain_entries["BG01"].approved is True
    assert plain_entries["BG01"].group_copy_options == ()
    assert details.reference_widgets["BG01"]["navigate_button"] is None
    assert details.reference_widgets["BG01"]["group_copy_buttons"] == []


def test_prompt_badge_autosave_debounce_and_focus_loss_flush(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store(
        (
            asset_factory("BG01", order=10, prompt="Inventory prompt for BG01"),
            asset_factory("BG02", order=20, prompt="Inventory prompt for BG02"),
        )
    )
    workspace = ProductionWorkspace(store=store)
    workspace.show()
    workspace.resize(1100, 700)
    qapp.processEvents()
    details = workspace.details

    workspace.select_asset("BG01")
    assert details.prompt_editor.toPlainText() == "Inventory prompt for BG01"
    assert details.prompt_badge_label.text() == "Default"
    assert not details.use_inventory_prompt_button.isEnabled()
    assert details.prompt_save_button.isEnabled()

    repository = WorkingRepository(store)
    assert not repository.has_prompt_override("original", "BG01")

    details.set_autosave_delay(25)
    saves = QSignalSpy(workspace.prompt_save_requested)
    details.prompt_editor.moveCursor(QTextCursor.MoveOperation.End)
    details.prompt_editor.insertPlainText(" refined")
    assert details.prompt_badge_label.text() == "Default"
    assert "Unsaved" in details.prompt_status_label.text()

    wait_until(lambda: repository.has_prompt_override("original", "BG01"))
    prompt_file = store.paths.prompt_file("original", "BG01")
    assert prompt_file.read_text(encoding="utf-8") == "Inventory prompt for BG01 refined"
    wait_until(lambda: details.prompt_badge_label.text() == "Edited")
    assert details.prompt_status_label.text() == "Saved"
    assert details.use_inventory_prompt_button.isEnabled()
    assert saves.count() == 1
    assert saves.at(0)[0] == "Inventory prompt for BG01 refined"

    # Focus loss flushes a still-pending edit immediately, without waiting for
    # the long debounce interval.
    workspace.select_asset("BG02")
    details.set_autosave_delay(5000)
    details.prompt_editor.moveCursor(QTextCursor.MoveOperation.End)
    details.prompt_editor.insertPlainText(" focus flush")
    assert not repository.has_prompt_override("original", "BG02")
    qapp.sendEvent(
        details.prompt_editor, QFocusEvent(QEvent.Type.FocusOut)
    )
    wait_until(lambda: repository.has_prompt_override("original", "BG02"))
    assert (
        store.paths.prompt_file("original", "BG02").read_text(encoding="utf-8")
        == "Inventory prompt for BG02 focus flush"
    )
    wait_until(lambda: details.prompt_badge_label.text() == "Edited")
    workspace.close()


def test_use_inventory_prompt_requires_confirmation(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("BG01", prompt="Inventory prompt"),))
    workspace = ProductionWorkspace(store=store)
    repository = WorkingRepository(store)
    repository.save_prompt_override("original", "BG01", "Working override")
    workspace.select_asset("BG01")
    details = workspace.details
    assert details.prompt_editor.toPlainText() == "Working override"
    assert details.prompt_badge_label.text() == "Edited"

    assert details.use_inventory_prompt_button.text() == "Use inventory prompt"
    confirmations: list[bool] = []
    details.confirm_reset_prompt = lambda: confirmations.append(False) or False
    details.use_inventory_prompt_button.click()
    assert confirmations == [False]
    assert repository.has_prompt_override("original", "BG01")
    assert details.prompt_editor.toPlainText() == "Working override"
    assert details.prompt_badge_label.text() == "Edited"

    details.confirm_reset_prompt = lambda: confirmations.append(True) or True
    details.use_inventory_prompt_button.click()
    assert confirmations == [False, True]
    assert not repository.has_prompt_override("original", "BG01")
    assert details.prompt_editor.toPlainText() == "Inventory prompt"
    assert details.prompt_badge_label.text() == "Default"
    assert not details.use_inventory_prompt_button.isEnabled()
    workspace.close()


def test_prompt_save_conflict_displays_inline_and_preserves_editor_text(
    qapp, make_store, asset_factory, wait_until
):
    store = make_store((asset_factory("BG01", prompt="Inventory prompt"),))
    workspace = ProductionWorkspace(store=store)
    repository = WorkingRepository(store)
    workspace.select_asset("BG01")
    details = workspace.details
    details.set_autosave_delay(5000)

    # Establish an override first.
    details.prompt_editor.setPlainText("Saved override")
    details.flush_prompt()
    wait_until(lambda: repository.has_prompt_override("original", "BG01"))
    assert details.prompt_badge_label.text() == "Edited"

    # Another writer changes the working prompt while edits are pending.
    prompt_file = store.paths.prompt_file("original", "BG01")
    prompt_file.write_text("External revision", encoding="utf-8")
    details.prompt_editor.setPlainText("Local edit that must survive")
    details.flush_prompt()
    qapp.processEvents()

    assert details.prompt_editor.toPlainText() == "Local edit that must survive"
    assert prompt_file.read_text(encoding="utf-8") == "External revision"
    assert not details.prompt_error_label.isHidden()
    assert "conflict" in details.prompt_error_label.text().lower()
    assert "conflict" in details.prompt_status_label.text().lower()
    assert details.prompt_editor.toPlainText() != "External revision"
    workspace.close()


def test_prompt_controls_disabled_in_read_only_mode(
    qapp, make_store, asset_factory
):
    store = make_store((asset_factory("BG01", prompt="Inventory prompt"),))
    gate = MutationGate()
    workspace = ProductionWorkspace(store=store, mutation_gate=gate)
    workspace.show()
    qapp.processEvents()
    details = workspace.details
    WorkingRepository(store).save_prompt_override("original", "BG01", "Override")
    workspace.select_asset("BG01")
    details.set_autosave_delay(10)
    saves = QSignalSpy(workspace.prompt_save_requested)

    gate.set_read_only(True, "Read-only in test")
    assert workspace.read_only
    assert details.prompt_editor.isReadOnly()
    assert not details.prompt_save_button.isEnabled()
    assert not details.use_inventory_prompt_button.isEnabled()
    assert not details.generate_button.isEnabled()
    assert not details.approve_button.isEnabled()

    # Editing attempts do not change the document or trigger a save.
    details.prompt_editor.setFocus()
    qapp.processEvents()
    QTest.keyClicks(details.prompt_editor, " blocked")
    details.prompt_editor.clearFocus()
    qapp.processEvents()
    assert saves.count() == 0
    assert details.prompt_editor.toPlainText() == "Override"
    assert (
        store.paths.prompt_file("original", "BG01").read_text(encoding="utf-8")
        == "Override"
    )

    gate.set_read_only(False)
    assert not details.prompt_editor.isReadOnly()
    assert details.prompt_save_button.isEnabled()
    assert details.use_inventory_prompt_button.isEnabled()
    workspace.close()


def test_historical_attempt_prompt_and_details_are_read_only(
    qapp, make_store, add_attempt, asset_factory
):
    store = make_store((asset_factory("BG01", prompt="Inventory prompt"),))
    attempts = (
        add_attempt(store, "BG01", number=1, prompt="First recorded prompt"),
        add_attempt(store, "BG01", number=2, prompt="Second recorded prompt"),
        add_attempt(store, "BG01", number=3, prompt=None),
    )
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("BG01")
    details = workspace.details
    # The latest attempt is selected by default, so its details are shown.
    assert not details.attempt_section.isHidden()
    assert details.attempt_value_labels["Attempt"].text() == "3"
    assert dict(details.attempt_rows()).get("Attempt") == "3"
    assert details.attempt_prompt_view.toPlainText() == "prompt not recorded"

    workspace.select_attempt(1)
    assert not details.attempt_section.isHidden()
    assert details.attempt_prompt_view.isReadOnly()
    assert details.attempt_prompt_view.toPlainText() == "First recorded prompt"
    rows = dict(details.attempt_rows())
    assert rows.get("Attempt") == "1" or "1" in rows.get("Attempt", "")
    assert "test/model" in rows.get("Model", "")
    assert "8x8" in rows.get("Dimensions", "")
    assert "known" in rows.get("Cost", "").lower()
    # Historical prompt is separate from the editable working prompt.
    assert details.prompt_editor.toPlainText() == "Inventory prompt"
    assert not details.prompt_editor.isReadOnly()

    workspace.select_attempt(2)
    assert details.attempt_prompt_view.toPlainText() == "Second recorded prompt"

    workspace.select_attempt(3)
    assert details.attempt_prompt_view.toPlainText() == "prompt not recorded"

    # Standalone details pane displays an attempt passed in directly.
    standalone = AssetDetailsPane()
    standalone.set_asset(store, "original", "BG01")
    display = attempt_display(store, attempts[0])
    standalone.set_attempt(display)
    assert standalone.attempt_prompt_view.toPlainText() == "First recorded prompt"
    assert standalone.attempt_prompt_view.isReadOnly()
    assert not standalone.attempt_section.isHidden()
    standalone.set_attempt(None)
    assert standalone.attempt_section.isHidden()
    workspace.close()
