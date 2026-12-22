"""Tests for the three-pane production workspace wiring and persistence."""

from __future__ import annotations

import time

from assetgen.domain.models import ImageFormat
from assetgen.generation import ProviderImage
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository
from assetgen.sets import SetService
from assetgen.ui.controllers import MutationGate
from assetgen.ui.main_window import MainWindow
from assetgen.ui.production import ProductionWorkspace
from assetgen.ui.production.workspace import WORKSPACE_STATE_KEY
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeySequence, QTextCursor
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import (
    QListView,
    QMenu,
    QPushButton,
    QSplitter,
    QToolBar,
    QToolButton,
)

from .conftest import png_bytes


def _asset_with_attempt(store, add_attempt, asset_id, number=1, **kwargs):
    return add_attempt(store, asset_id, number=number, **kwargs)


def test_three_pane_layout_signals_actions_and_buttons(
    qapp, make_store, add_attempt, approve_asset, asset_factory
):
    assets = (
        asset_factory("A", order=10, generate=False, title="Retired asset"),
        asset_factory("B", order=20, title="Attempt asset"),
        asset_factory("C", order=30, title="Approved asset"),
    )
    store = make_store(assets)
    add_attempt(store, "B", number=1)
    add_attempt(store, "C", number=1)
    add_attempt(store, "C", number=2)
    approve_asset(store, "C", 2)

    workspace = ProductionWorkspace(store=store)
    workspace.resize(1200, 760)
    workspace.show()
    qapp.processEvents()

    assert isinstance(workspace.splitter, QSplitter)
    assert workspace.splitter.count() == 3
    assert workspace.splitter.widget(0) is workspace.browser
    assert workspace.splitter.widget(1) is workspace.center_pane
    assert workspace.splitter.widget(2) is workspace.details
    assert workspace.asset_browser is workspace.browser
    assert workspace.details_pane is workspace.details
    assert isinstance(workspace.toolbar, QToolBar)
    assert isinstance(workspace.production_menu, QMenu)
    assert workspace.viewer_host is not None
    assert workspace.candidate_strip is not None
    assert isinstance(workspace.actions_button, QToolButton)
    assert workspace.actions_button.text() == "Actions"
    assert workspace.actions_button.menu() is workspace.production_menu
    assert workspace.actions_button.popupMode() == QToolButton.ToolButtonPopupMode.InstantPopup

    # Required signals exist with the exact names.
    for name in (
        "asset_selected",
        "attempt_selected",
        "next_requested",
        "generate_requested",
        "approve_requested",
        "prompt_save_requested",
        "compare_requested",
        "reference_navigate_requested",
        "group_copy_requested",
    ):
        assert hasattr(workspace, name), name

    shortcut_actions = (
        workspace.next_action,
        workspace.search_action,
        workspace.previous_asset_action,
        workspace.next_asset_action,
        workspace.compare_action,
        workspace.generate_action,
        workspace.approve_action,
    )
    menu_actions = (
        *shortcut_actions,
        workspace.revoke_action,
        workspace.cancel_queued_action,
    )
    for action in menu_actions:
        assert action in workspace.production_menu.actions()
    for action in shortcut_actions:
        assert action.shortcut().toString() != ""
    for action in (
        workspace.next_action,
        workspace.compare_action,
        workspace.generate_action,
        workspace.approve_action,
        workspace.revoke_action,
        workspace.cancel_queued_action,
    ):
        assert action in workspace.toolbar.actions()
    assert workspace.next_action.shortcut() == QKeySequence("N")
    assert workspace.compare_action.shortcut() == QKeySequence("C")
    assert workspace.approve_action.shortcut() == QKeySequence("A")

    # Equivalent visible buttons/field exist for every shortcut.
    assert workspace.browser.next_suggested_button.text() == "Next suggested"
    assert workspace.browser.search_button.text() == "Search"
    assert workspace.browser.previous_asset_button.text() != ""
    assert workspace.browser.next_asset_button.text() != ""
    assert workspace.details.generate_button.text() == "Generate"
    assert workspace.details.compare_button.text() == "Compare"
    assert workspace.details.approve_button.text() == "Approve"

    selected = QSignalSpy(workspace.asset_selected)
    workspace.select_asset("B")
    assert selected.count() == 1
    assert selected.at(0)[0] == "B"
    assert workspace.selected_asset_id == "B"
    assert workspace.details.asset_id_label.text() == "B"

    # Generate / Approve / Compare are wired across actions and buttons.
    generated = QSignalSpy(workspace.generate_requested)
    approved = QSignalSpy(workspace.approve_requested)
    compared = QSignalSpy(workspace.compare_requested)

    assert workspace.generate_action.isEnabled()
    assert workspace.generate_button.isEnabled()
    assert workspace.approve_action.isEnabled()
    assert workspace.approve_button.isEnabled()
    assert workspace.compare_action.isEnabled()
    assert workspace.compare_button.isEnabled()

    workspace.details.generate_button.click()
    workspace.generate_action.trigger()
    assert generated.count() == 2
    workspace.approve_action.trigger()
    workspace.details.approve_button.click()
    assert approved.count() == 2
    assert approved.at(0)[0] == 1
    assert approved.at(1)[0] == 1
    workspace.compare_action.trigger()
    workspace.details.compare_button.click()
    assert compared.count() == 2
    assert compared.at(0)[0] == "B"
    assert compared.at(0)[1] == 1

    # The approved attempt is selected by default, so approval is already
    # satisfied until an unapproved attempt is explicitly selected.
    workspace.select_asset("C")
    assert workspace.candidate_strip.approved_attempt_number() == 2
    assert workspace.candidate_strip.selected_attempt_number() == 2
    assert workspace.selected_attempt_number == 2
    assert workspace.approve_action.isEnabled() is False
    assert workspace.details.approve_button.isEnabled() is False
    workspace.select_attempt(1)
    assert workspace.selected_attempt_number == 1
    assert workspace.approve_action.isEnabled()
    assert workspace.details.approve_button.isEnabled()
    count_before = approved.count()
    workspace.approve_action.trigger()
    assert approved.count() == count_before + 1
    assert approved.at(approved.count() - 1)[0] == 1
    workspace.select_attempt(None)
    assert workspace.candidate_strip.selected_attempt_number() is None
    assert workspace.selected_attempt_number is None
    assert workspace.approve_action.isEnabled() is False
    assert workspace.details.approve_button.isEnabled() is False
    count_before = approved.count()
    workspace.approve_action.trigger()
    assert approved.count() == count_before

    # Assets with Generate: no or no attempts disable invalid actions.
    workspace.select_asset("A")
    assert workspace.selected_asset_id == "A"
    assert not workspace.generate_action.isEnabled()
    assert not workspace.generate_button.isEnabled()
    assert not workspace.approve_action.isEnabled()
    assert not workspace.approve_button.isEnabled()
    assert not workspace.compare_action.isEnabled()
    assert not workspace.compare_button.isEnabled()

    # Search action focuses the search field and emits search_requested.
    search_spy = QSignalSpy(workspace.search_requested)
    workspace.search_action.trigger()
    qapp.processEvents()
    assert search_spy.count() == 1
    assert workspace.browser.search_edit.hasFocus() or workspace.focusWidget() is workspace.browser.search_edit

    # Navigation moves through visible inventory order.
    workspace.select_asset("B")
    workspace.previous_asset_action.trigger()
    assert workspace.selected_asset_id == "A"
    workspace.next_asset_action.trigger()
    assert workspace.selected_asset_id == "B"
    workspace.browser.next_asset_button.click()
    assert workspace.selected_asset_id == "C"
    workspace.browser.previous_asset_button.click()
    assert workspace.selected_asset_id == "B"
    workspace.close()


def test_next_suggested_workspace_selection_and_disabled_when_none(
    qapp, make_store, add_attempt, approve_asset, asset_factory
):
    assets = (
        asset_factory("A", order=10, generate=False),
        asset_factory("B", order=20),
        asset_factory("C", order=30),
        asset_factory("D", order=40),
    )
    store = make_store(assets)
    add_attempt(store, "B", number=1)
    approve_asset(store, "B", 1)
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("D")

    assert workspace.next_suggested_asset_id() == "C"
    assert workspace.next_action.isEnabled()
    assert workspace.browser.next_suggested_button.isEnabled()
    next_spy = QSignalSpy(workspace.next_requested)
    selected_spy = QSignalSpy(workspace.asset_selected)

    workspace.next_action.trigger()
    assert workspace.selected_asset_id == "C"
    assert selected_spy.at(selected_spy.count() - 1)[0] == "C"
    assert next_spy.count() == 1

    workspace.select_asset("D")
    workspace.browser.next_suggested_button.click()
    assert workspace.selected_asset_id == "C"
    assert next_spy.count() == 2

    # Approving all eligible pending assets leaves no suggestion.
    add_attempt(store, "C", number=1)
    approve_asset(store, "C", 1)
    add_attempt(store, "D", number=1)
    approve_asset(store, "D", 1)
    workspace.refresh()
    assert workspace.next_suggested_asset_id() is None
    assert not workspace.next_action.isEnabled()
    assert not workspace.browser.next_suggested_button.isEnabled()
    workspace.next_action.trigger()
    assert next_spy.count() == 2

    # Generate: no remains inspectable.
    workspace.select_asset("A")
    assert workspace.selected_asset_id == "A"
    assert workspace.details.asset_id_label.text() == "A"


def test_single_letter_shortcuts_do_not_hijack_text_editing_and_keyboard_triggers(
    qapp, make_store, add_attempt, asset_factory
):
    store = make_store(
        (
            asset_factory("A", order=10, prompt="Initial prompt"),
            asset_factory("B", order=20, prompt="Second prompt"),
        )
    )
    add_attempt(store, "A", number=1)
    workspace = ProductionWorkspace(store=store)
    workspace.resize(1100, 720)
    workspace.show()
    workspace.activateWindow()
    qapp.processEvents()
    workspace.select_asset("A")
    workspace.details.set_autosave_delay(5000)

    generated = QSignalSpy(workspace.generate_requested)
    approved = QSignalSpy(workspace.approve_requested)
    compared = QSignalSpy(workspace.compare_requested)
    next_requested = QSignalSpy(workspace.next_requested)

    details = workspace.details
    details.prompt_editor.moveCursor(QTextCursor.MoveOperation.End)
    details.prompt_editor.setFocus()
    qapp.processEvents()
    QTest.keyClicks(details.prompt_editor, "acng")
    qapp.processEvents()
    assert details.prompt_editor.toPlainText() == "Initial promptacng"
    assert generated.count() == 0
    assert approved.count() == 0
    assert compared.count() == 0
    assert next_requested.count() == 0

    workspace.browser.search_edit.setFocus()
    qapp.processEvents()
    QTest.keyClicks(workspace.browser.search_edit, "can")
    qapp.processEvents()
    assert workspace.browser.search_edit.text() == "can"
    assert generated.count() == 0
    assert approved.count() == 0
    assert compared.count() == 0
    assert next_requested.count() == 0

    # With focus on the asset browser, single-letter shortcuts trigger.
    workspace.browser.search_edit.setText("")
    workspace.browser.list_view.setFocus()
    qapp.processEvents()
    QTest.keyClick(workspace.browser.list_view, Qt.Key.Key_C)
    qapp.processEvents()
    assert compared.count() >= 1
    QTest.keyClick(workspace.browser.list_view, Qt.Key.Key_N)
    qapp.processEvents()
    # B is now the first eligible pending asset after A has an attempt? A is pending still.
    assert next_requested.count() >= 1
    workspace.close()


def test_mutation_gate_read_only_disables_mutators_but_keeps_inspection(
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
    )
    store = make_store(assets, groups_=groups)
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    add_attempt(store, "TARGET", number=1)
    sets = SetService(store)
    sets.create_empty("Backup")
    add_attempt(store, "BG02", number=1, set_id="backup")
    approve_asset(store, "BG02", 1, set_id="backup")
    WorkingRepository(store).save_prompt_override(
        "original", "TARGET", "Working TARGET prompt"
    )

    gate = MutationGate()
    workspace = ProductionWorkspace(
        store=store,
        mutation_gate=gate,
        confirm_group_copy=lambda _message: False,
    )
    workspace.show()
    qapp.processEvents()
    workspace.select_asset("TARGET")
    details = workspace.details

    assert details.prompt_badge_label.text() == "Edited"
    assert details.use_inventory_prompt_button.isEnabled()
    assert details.prompt_save_button.isEnabled()
    assert details.generate_button.isEnabled()
    assert details.approve_button.isEnabled()
    assert workspace.generate_action.isEnabled()
    assert workspace.approve_action.isEnabled()
    copy_buttons = details.reference_widgets["BG02"]["group_copy_buttons"]
    assert len(copy_buttons) == 1
    copy_button = copy_buttons[0]
    assert copy_button.isEnabled()
    assert not details.prompt_editor.isReadOnly()

    # Missing-reference actions wire through workspace signals and selection.
    copy_spy = QSignalSpy(workspace.group_copy_requested)
    copy_button.click()
    assert copy_spy.count() == 1
    assert copy_spy.at(0)[0] == "props"
    assert copy_spy.at(0)[1] == "backup"
    nav_spy = QSignalSpy(workspace.reference_navigate_requested)
    navigate_button = details.reference_widgets["BG02"]["navigate_button"]
    navigate_button.click()
    assert nav_spy.count() == 1
    assert nav_spy.at(0)[0] == "BG02"
    assert workspace.selected_asset_id == "BG02"
    workspace.select_asset("TARGET")
    copy_button = details.reference_widgets["BG02"]["group_copy_buttons"][0]

    gate.set_read_only(True, "Project is open read-only in another window")
    qapp.processEvents()
    assert workspace.read_only
    assert details.prompt_editor.isReadOnly()
    assert not details.prompt_save_button.isEnabled()
    assert not details.use_inventory_prompt_button.isEnabled()
    assert not details.generate_button.isEnabled()
    assert not details.approve_button.isEnabled()
    assert not workspace.generate_action.isEnabled()
    assert not workspace.approve_action.isEnabled()
    assert not copy_button.isEnabled()
    assert details.reference_widgets["BG02"]["navigate_button"].isEnabled()

    # Attempted mutation triggers are ignored while read-only.
    generated = QSignalSpy(workspace.generate_requested)
    approved = QSignalSpy(workspace.approve_requested)
    copied = QSignalSpy(workspace.group_copy_requested)
    details.generate_button.click()
    workspace.generate_action.trigger()
    workspace.approve_action.trigger()
    details.approve_button.click()
    copy_button.click()
    assert generated.count() == 0
    assert approved.count() == 0
    assert copied.count() == 0
    assert workspace.group_copy_dialog is None

    # Inspection and selection remain available.
    workspace.browser.select_asset("BG01")
    assert workspace.selected_asset_id == "BG01"
    workspace.select_asset("TARGET")
    assert workspace.browser.search_edit.isEnabled()
    assert workspace.search_action.isEnabled()
    assert workspace.browser.list_view.isEnabled()
    compared = QSignalSpy(workspace.compare_requested)
    workspace.compare_action.trigger()
    assert compared.count() == 1
    assert workspace.next_action.isEnabled()

    gate.set_read_only(False)
    qapp.processEvents()
    assert not workspace.read_only
    assert not details.prompt_editor.isReadOnly()
    assert details.prompt_save_button.isEnabled()
    assert details.use_inventory_prompt_button.isEnabled()
    assert details.generate_button.isEnabled()
    assert details.approve_button.isEnabled()
    assert workspace.generate_action.isEnabled()
    assert workspace.approve_action.isEnabled()
    assert details.reference_widgets["BG02"]["group_copy_buttons"][0].isEnabled()

    # A store opened read-only also disables mutators even without a gate flag.
    readonly_store = ProjectStore.open(store.root, writable=False)
    try:
        readonly_workspace = ProductionWorkspace(store=readonly_store)
        readonly_workspace.select_asset("TARGET")
        assert readonly_workspace.read_only
        assert not readonly_workspace.generate_action.isEnabled()
        assert not readonly_workspace.approve_action.isEnabled()
        assert readonly_workspace.details.prompt_editor.isReadOnly()
        assert not readonly_workspace.details.prompt_save_button.isEnabled()
        assert readonly_workspace.browser.list_view.isEnabled()
        readonly_workspace.close()
    finally:
        readonly_store.close()
    workspace.close()



def _group_copy_fixture(
    make_store, add_attempt, approve_asset, groups, asset_factory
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
    )
    store = make_store(assets, groups_=groups)
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    add_attempt(store, "TARGET", number=1)
    sets = SetService(store)
    sets.create_empty("Backup")
    add_attempt(store, "BG02", number=1, set_id="backup")
    approve_asset(store, "BG02", 1, set_id="backup")
    return store


def test_group_copy_callback_cancel_confirm_preview_hash_and_refresh(
    qapp, make_store, add_attempt, approve_asset, groups, asset_factory
):
    store = _group_copy_fixture(
        make_store, add_attempt, approve_asset, groups, asset_factory
    )
    responses: list[bool] = []
    prompts: list[str] = []
    workspace = ProductionWorkspace(
        store=store,
        confirm_group_copy=lambda message: (prompts.append(message), responses.pop(0))[1],
    )
    workspace.show()
    qapp.processEvents()
    workspace.select_asset("TARGET")
    details = workspace.details
    copy_button = details.reference_widgets["BG02"]["group_copy_buttons"][0]
    assert copy_button.isEnabled()

    # Cancel: preview is built and hashed, but nothing is committed.
    spy = QSignalSpy(workspace.group_copy_requested)
    responses.append(False)
    copy_button.click()
    qapp.processEvents()
    assert spy.count() == 1
    assert spy.at(0)[0] == "props"
    assert spy.at(0)[1] == "backup"
    assert workspace.last_group_copy_cancelled is True
    assert workspace.last_group_copy_error is None
    assert workspace.last_group_copy_preview is None
    assert "Plan hash:" in prompts[-1]
    assert not store.load_state("original").asset_state("BG02").is_approved
    assert "BG02" in details.reference_widgets

    # Confirm: the exact previewed plan hash is committed into the active set.
    responses.append(True)
    copy_button = details.reference_widgets["BG02"]["group_copy_buttons"][0]
    copy_button.click()
    qapp.processEvents()
    assert spy.count() == 2
    assert workspace.last_group_copy_cancelled is False
    assert workspace.last_group_copy_error is None
    preview = workspace.last_group_copy_preview
    assert preview is not None
    assert preview.plan_hash in prompts[-1]
    assert preview.plan_hash in workspace.last_group_copy_message
    assert preview.source_set == "backup"
    assert preview.destination_set == "original"
    assert "BG02" in preview.approved_members
    state = store.load_state("original")
    assert state.asset_state("BG02").is_approved
    assert state.asset_state("BG02").approval is not None
    assert store.paths.export_file("original", "BG02", ".png").is_file()
    assert store.paths.export_file("backup", "BG02", ".png").is_file()
    # Refreshed references no longer offer a missing-reference copy action.
    assert details.reference_widgets["BG02"]["group_copy_buttons"] == []
    assert workspace.selected_asset_id == "TARGET"
    workspace.close()


def test_group_copy_default_confirmation_dialog_is_non_modal_and_cancel_safe(
    qapp, make_store, add_attempt, approve_asset, groups, asset_factory
):
    store = _group_copy_fixture(
        make_store, add_attempt, approve_asset, groups, asset_factory
    )
    workspace = ProductionWorkspace(store=store)
    workspace.show()
    qapp.processEvents()
    workspace.select_asset("TARGET")
    copy_button = workspace.details.reference_widgets["BG02"][
        "group_copy_buttons"
    ][0]
    copy_button.click()
    qapp.processEvents()
    dialog = workspace.group_copy_dialog
    assert dialog is not None
    assert dialog.isVisible()
    assert dialog.isModal() is False
    assert "Plan hash:" in dialog.message_label.text()
    assert workspace.pending_group_copy_preview is not None
    assert workspace.last_group_copy_preview is None

    dialog.cancel_button.click()
    qapp.processEvents()
    assert workspace.last_group_copy_cancelled is True
    assert workspace.pending_group_copy_preview is None
    assert workspace.last_group_copy_error is None
    assert not store.load_state("original").asset_state("BG02").is_approved
    assert workspace.group_copy_dialog is None

    # Confirm through the non-modal dialog commits the previewed copy.
    copy_button = workspace.details.reference_widgets["BG02"][
        "group_copy_buttons"
    ][0]
    copy_button.click()
    qapp.processEvents()
    dialog = workspace.group_copy_dialog
    assert dialog is not None
    dialog.confirm_button.click()
    qapp.processEvents()
    assert workspace.last_group_copy_error is None
    assert workspace.last_group_copy_preview is not None
    assert store.load_state("original").asset_state("BG02").is_approved
    assert workspace.group_copy_dialog is None
    assert workspace.details.reference_widgets["BG02"]["group_copy_buttons"] == []
    workspace.close()


def test_repeated_read_only_gate_calls_keep_inspection_actions_available(
    qapp, make_store, add_attempt, asset_factory
):
    store = make_store(
        (
            asset_factory("A", order=10),
            asset_factory("B", order=20),
            asset_factory("C", order=30),
        )
    )
    add_attempt(store, "B", number=1)
    WorkingRepository(store).save_prompt_override("original", "B", "Working B")
    gate = MutationGate()
    workspace = ProductionWorkspace(store=store, mutation_gate=gate)
    workspace.show()
    qapp.processEvents()
    workspace.select_asset("B")
    details = workspace.details

    assert workspace.generate_action.isEnabled()
    assert details.generate_button.isEnabled()
    assert workspace.approve_action.isEnabled()
    assert details.approve_button.isEnabled()
    assert details.prompt_save_button.isEnabled()
    assert details.use_inventory_prompt_button.isEnabled()
    assert workspace.search_action.isEnabled()
    assert workspace.compare_action.isEnabled()
    assert details.compare_button.isEnabled()
    assert workspace.next_action.isEnabled()
    assert workspace.browser.next_suggested_button.isEnabled()
    assert workspace.previous_asset_action.isEnabled()
    assert workspace.next_asset_action.isEnabled()

    # Repeating the same read-only state must not re-disable inspection actions.
    gate.set_read_only(True, "Project is open read-only in another window")
    gate.set_read_only(True, "Project is open read-only in another window")
    gate.set_read_only(True, "Project is open read-only in another window")
    qapp.processEvents()

    assert workspace.read_only
    assert not workspace.generate_action.isEnabled()
    assert not details.generate_button.isEnabled()
    assert not workspace.approve_action.isEnabled()
    assert not details.approve_button.isEnabled()
    assert details.prompt_editor.isReadOnly()
    assert not details.prompt_save_button.isEnabled()
    assert not details.use_inventory_prompt_button.isEnabled()

    assert workspace.search_action.isEnabled()
    assert workspace.browser.search_edit.isEnabled()
    assert workspace.browser.list_view.isEnabled()
    assert workspace.compare_action.isEnabled()
    assert details.compare_button.isEnabled()
    assert workspace.next_action.isEnabled()
    assert workspace.browser.next_suggested_button.isEnabled()
    assert workspace.previous_asset_action.isEnabled()
    assert workspace.browser.previous_asset_button.isEnabled()
    assert workspace.next_asset_action.isEnabled()
    assert workspace.browser.next_asset_button.isEnabled()
    workspace.close()


def test_workspace_embeds_in_main_window_and_shares_mutation_gate(
    qapp, tmp_path, make_store, add_attempt, asset_factory
):
    store = make_store(
        (
            asset_factory("BG01", order=10, title="Backdrop"),
            asset_factory("CH-NI", order=20, title="Nika"),
        )
    )
    add_attempt(store, "CH-NI", number=1)
    settings = AppSettings.load(tmp_path / "settings.json")
    window = MainWindow(
        settings=settings,
        credentials=CredentialService(env={}, keyring_backend=None),
    )
    try:
        page = window.workspace_pages["Production"]
        workspace = ProductionWorkspace(
            store=store,
            settings=settings,
            mutation_gate=window.mutation_gate,
            parent=page,
        )
        page_layout = page.layout()
        assert page_layout is not None
        page_layout.addWidget(workspace)
        workspace.show()
        qapp.processEvents()
        workspace.select_asset("CH-NI")
        assert workspace.mutation_gate is window.mutation_gate
        assert workspace.generate_action.isEnabled()
        assert workspace.approve_action.isEnabled()

        window.set_read_only(True, "Project is read-only for this test")
        assert workspace.read_only
        assert not workspace.generate_action.isEnabled()
        assert not workspace.approve_action.isEnabled()
        assert workspace.details.prompt_editor.isReadOnly()
        assert not workspace.details.prompt_save_button.isEnabled()
        assert workspace.browser.list_view.isEnabled()
        assert workspace.search_action.isEnabled()
        assert workspace.compare_action.isEnabled()

        window.set_read_only(False)
        assert not workspace.read_only
        assert workspace.generate_action.isEnabled()
        assert workspace.approve_action.isEnabled()
        assert not workspace.details.prompt_editor.isReadOnly()
        workspace.close()
    finally:
        window.close()


def test_per_set_switching_preserves_and_persists_ui_state(
    qapp, tmp_path, make_store, add_attempt, approve_asset, asset_factory
):
    assets = (
        asset_factory("A", order=10, title="Alpha", prompt="Inventory prompt A"),
        asset_factory("B", order=20, title="Beta", prompt="Inventory prompt B"),
        asset_factory("C", order=30, title="Gamma", prompt="Inventory prompt C"),
    )
    store = make_store(assets)
    # Original set: A approved attempt 1; B attempt 1; B has working override.
    add_attempt(store, "A", 1, prompt="Original A attempt")
    approve_asset(store, "A", 1)
    add_attempt(store, "B", 1, prompt="Original B attempt")
    WorkingRepository(store).save_prompt_override(
        "original", "B", "Original working B"
    )
    # Backup set: C approved attempt 1; B attempt 1 with its own prompt.
    sets = SetService(store)
    backup = sets.create_empty("Backup")
    assert backup.set_id == "backup"
    add_attempt(store, "C", 1, set_id="backup", prompt="Backup C attempt")
    approve_asset(store, "C", 1, set_id="backup")
    add_attempt(store, "B", 1, set_id="backup", prompt="Backup B attempt")
    WorkingRepository(store).save_prompt_override("backup", "B", "Backup working B")

    settings_path = tmp_path / "settings.json"
    settings = AppSettings.load(settings_path)
    workspace = ProductionWorkspace(store=store, settings=settings)
    workspace.resize(1200, 760)
    workspace.show()
    qapp.processEvents()

    # Configure original set UI state.
    workspace.select_asset("B")
    workspace.select_attempt(1)
    assert workspace.details.prompt_editor.toPlainText() == "Original working B"
    assert workspace.details.prompt_badge_label.text() == "Edited"
    workspace.browser.search_edit.setText("beta")
    workspace.browser.status_combo.setCurrentIndex(
        workspace.browser.status_combo.findData("pending")
    )
    workspace.browser.type_combo.setCurrentIndex(
        workspace.browser.type_combo.findData("sprite")
    )
    workspace.browser.sort_combo.setCurrentIndex(
        workspace.browser.sort_combo.findData("generation_desc")
    )
    workspace.browser.grid_button.click()
    qapp.processEvents()
    width = workspace.splitter.width()
    original_requested = [
        width // 4,
        width // 2,
        width - width // 4 - width // 2,
    ]
    workspace.set_pane_sizes(original_requested)
    qapp.processEvents()
    original_sizes = workspace.pane_sizes()
    assert len(original_sizes) == 3
    assert all(size > 0 for size in original_sizes)
    assert workspace.browser.presentation == "grid"
    assert workspace.selected_asset_id == "B"
    assert workspace.selected_attempt_number == 1

    # Pending prompt edit is flushed to the old set before switching.
    workspace.details.set_autosave_delay(5000)
    workspace.details.prompt_editor.moveCursor(QTextCursor.MoveOperation.End)
    workspace.details.prompt_editor.insertPlainText(" edited")
    workspace.switch_set("backup")
    qapp.processEvents()
    assert store.load_config().active_set == "backup"
    original_prompt = (
        store.paths.prompt_file("original", "B").read_text(encoding="utf-8")
    )
    assert original_prompt == "Original working B edited"

    # New set starts without the previous set's selection/filter state.
    assert workspace.active_set_id == "backup"
    assert workspace.selected_asset_id is None
    assert workspace.browser.search_edit.text() == ""
    assert workspace.browser.presentation == "list"

    # Backups load their own approvals/attempts/prompts.
    workspace.select_asset("C")
    assert workspace.details.status_label.text().endswith("Approved")
    assert workspace.details.requirement_labels  # visible inspection
    workspace.select_asset("A")
    assert workspace.details.status_label.text().endswith("Pending")
    workspace.select_asset("B")
    assert workspace.details.prompt_editor.toPlainText() == "Backup working B"
    assert workspace.details.prompt_badge_label.text() == "Edited"
    workspace.select_attempt(1)
    assert workspace.details.attempt_prompt_view.toPlainText() == "Backup B attempt"

    # Configure a different UI state in backup.
    workspace.browser.search_edit.setText("backup")
    workspace.browser.status_combo.setCurrentIndex(
        workspace.browser.status_combo.findData("approved")
    )
    workspace.browser.type_combo.setCurrentIndex(
        workspace.browser.type_combo.findData("sprite")
    )
    workspace.browser.sort_combo.setCurrentIndex(
        workspace.browser.sort_combo.findData("generation")
    )
    workspace.browser.list_button.click()
    qapp.processEvents()
    width = workspace.splitter.width()
    backup_requested = [
        width // 4,
        width // 3,
        width - width // 4 - width // 3,
    ]
    workspace.set_pane_sizes(backup_requested)
    qapp.processEvents()
    backup_sizes = workspace.pane_sizes()
    assert all(size > 0 for size in backup_sizes)
    assert backup_sizes != original_sizes

    # External set switch + refresh flushes and restores original state.
    workspace.select_asset("B")
    workspace.details.set_autosave_delay(5000)
    workspace.details.prompt_editor.moveCursor(QTextCursor.MoveOperation.End)
    workspace.details.prompt_editor.insertPlainText(" pending-edit")
    SetService(store).switch("original")
    workspace.refresh()
    qapp.processEvents()
    assert workspace.active_set_id == "original"
    assert workspace.selected_asset_id == "B"
    assert workspace.selected_attempt_number == 1
    assert workspace.details.prompt_editor.toPlainText() == "Original working B edited"
    assert workspace.details.prompt_badge_label.text() == "Edited"
    assert workspace.browser.search_edit.text() == "beta"
    assert workspace.browser.status_combo.currentData() == "pending"
    assert workspace.browser.type_combo.currentData() == "sprite"
    assert workspace.browser.sort_combo.currentData() == "generation_desc"
    assert workspace.browser.presentation == "grid"
    assert workspace.details.attempt_prompt_view.toPlainText() == "Original B attempt"
    assert workspace.pane_sizes() == original_sizes
    assert store.paths.prompt_file("original", "B").read_text(
        encoding="utf-8"
    ) == "Original working B edited"
    assert store.paths.prompt_file("backup", "B").read_text(
        encoding="utf-8"
    ) == "Backup working B pending-edit"

    # Close and reopen from persisted AppSettings; active set stays original.
    saved = AppSettings.load(settings_path)
    assert WORKSPACE_STATE_KEY in saved.window_state
    workspace.close()
    reopened = ProductionWorkspace(store=store, settings=saved)
    reopened.resize(1200, 760)
    reopened.show()
    qapp.processEvents()
    assert reopened.active_set_id == "original"
    assert reopened.selected_asset_id == "B"
    assert reopened.selected_attempt_number == 1
    assert reopened.browser.search_edit.text() == "beta"
    assert reopened.browser.status_combo.currentData() == "pending"
    assert reopened.browser.presentation == "grid"
    assert reopened.details.prompt_editor.toPlainText() == "Original working B edited"
    assert reopened.pane_sizes() == original_sizes

    # Switching to backup restores backup's own persisted state.
    reopened.switch_set("backup")
    qapp.processEvents()
    assert reopened.selected_asset_id == "B"
    assert reopened.selected_attempt_number == 1
    assert reopened.details.prompt_editor.toPlainText() == "Backup working B pending-edit"
    assert reopened.browser.search_edit.text() == "backup"
    assert reopened.browser.status_combo.currentData() == "approved"
    assert reopened.browser.presentation == "list"
    assert reopened.pane_sizes() == backup_sizes
    assert reopened.details.attempt_prompt_view.toPlainText() == "Backup B attempt"
    reopened.close()


def test_workspace_candidate_strip_lists_all_attempts_and_defaults_to_approved(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store(
        (
            asset_factory("A", order=10, title="Alpha"),
            asset_factory("B", order=20, title="Beta"),
            asset_factory("C", order=30, title="Gamma"),
        )
    )
    for number in (1, 2, 3):
        add_attempt(store, "A", number=number)
    approve_asset(store, "A", 2)
    add_attempt(store, "B", number=1)
    add_attempt(store, "B", number=2)

    workspace = ProductionWorkspace(store=store)
    workspace.resize(1200, 760)
    workspace.show()
    qapp.processEvents()

    workspace.select_asset("A")
    assert tuple(
        item.attempt_number for item in workspace.candidate_strip.candidates()
    ) == (1, 2, 3)
    assert workspace.candidate_strip.approved_attempt_number() == 2
    assert workspace.candidate_strip.selected_attempt_number() == 2
    assert workspace.selected_attempt_number == 2
    assert dict(workspace.details.attempt_rows())["Attempt"] == "2"
    heading = workspace.viewer_heading_label.text()
    assert "A" in heading
    assert "Alpha" in heading
    assert workspace.viewer_status_badge.text() == "Approved"
    assert workspace.viewer_status_badge.property("badge") == "approved"

    workspace.select_asset("B")
    assert workspace.candidate_strip.selected_attempt_number() == 2
    assert workspace.selected_attempt_number == 2
    assert workspace.viewer_status_badge.text() == "Pending"
    assert workspace.viewer_status_badge.property("badge") == "pending"

    workspace.select_asset("C")
    assert workspace.candidate_strip.candidates() == ()
    assert workspace.selected_attempt_number is None
    assert workspace.details.attempt_section.isHidden()
    assert workspace.viewer_status_badge.text() == "Pending"

    workspace.clear_project()
    assert workspace.viewer_heading_label.text() == "Select an asset"
    assert workspace.viewer_status_badge.isHidden()
    assert workspace.viewer_empty_label.isVisible()
    assert workspace.candidate_strip.candidates() == ()
    workspace.close()


def test_workspace_clicking_candidate_updates_details_selection_and_emits_attempt_selected(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("A", title="Alpha"),))
    for number in (1, 2, 3):
        add_attempt(store, "A", number=number)
    workspace = ProductionWorkspace(store=store)
    workspace.resize(1200, 760)
    workspace.show()
    qapp.processEvents()
    selected_attempts = QSignalSpy(workspace.attempt_selected)

    workspace.select_asset("A")
    assert workspace.selected_attempt_number == 3
    assert workspace.candidate_strip.selected_attempt_number() == 3
    assert selected_attempts.count() == 0

    workspace.candidate_strip.select_attempt(1)
    qapp.processEvents()
    assert selected_attempts.count() == 1
    assert tuple(selected_attempts.at(0)) == (1,)
    assert workspace.selected_attempt_number == 1
    assert workspace.candidate_strip.selected_attempt_number() == 1
    assert dict(workspace.details.attempt_rows())["Attempt"] == "1"

    workspace.select_attempt(2)
    qapp.processEvents()
    assert selected_attempts.count() == 2
    assert tuple(selected_attempts.at(1)) == (2,)
    assert workspace.candidate_strip.selected_attempt_number() == 2
    assert dict(workspace.details.attempt_rows())["Attempt"] == "2"

    workspace.select_attempt(None)
    qapp.processEvents()
    assert workspace.details.attempt_section.isHidden()
    assert workspace.candidate_strip.selected_attempt_number() is None
    assert workspace.selected_attempt_number is None
    workspace.close()


def test_workspace_candidate_context_menu_emits_approve_and_compare_requests(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("A", title="Alpha"),))
    add_attempt(store, "A", number=1)
    add_attempt(store, "A", number=2)
    approve_asset(store, "A", 1)
    gate = MutationGate()
    workspace = ProductionWorkspace(store=store, mutation_gate=gate)
    workspace.resize(1200, 760)
    workspace.show()
    qapp.processEvents()
    workspace.select_asset("A")
    assert workspace.selected_attempt_number == 1
    strip = workspace.candidate_strip
    approved = QSignalSpy(workspace.approve_requested)
    compared = QSignalSpy(workspace.compare_requested)

    menu = strip.context_menu_for(2)
    assert menu is not None
    approve_action = next(
        action
        for action in menu.actions()
        if action.objectName() == "candidateSetApprovedAction"
    )
    approve_action.trigger()
    qapp.processEvents()
    assert approved.count() == 1
    assert tuple(approved.at(0)) == (2,)
    assert workspace.selected_attempt_number == 2
    assert strip.selected_attempt_number() == 2

    compare_action = next(
        action
        for action in menu.actions()
        if action.objectName() == "candidateCompareAction"
    )
    compare_action.trigger()
    qapp.processEvents()
    assert compared.count() == 1
    assert tuple(compared.at(0)) == ("A", 2)

    approved_before = approved.count()
    menu_for_approved = strip.context_menu_for(1)
    approved_menu_action = next(
        action
        for action in menu_for_approved.actions()
        if action.objectName() == "candidateSetApprovedAction"
    )
    assert approved_menu_action.isEnabled() is False
    approved_menu_action.trigger()
    assert approved.count() == approved_before

    gate.set_read_only(True)
    qapp.processEvents()
    assert strip._read_only is True
    read_only_menu = strip.context_menu_for(2)
    read_only_approve = next(
        action
        for action in read_only_menu.actions()
        if action.objectName() == "candidateSetApprovedAction"
    )
    assert read_only_approve.isEnabled() is False
    read_only_approve.trigger()
    assert approved.count() == approved_before
    workspace.close()


def test_workspace_candidate_right_click_selects_clicked_card_before_approval(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("A", title="Alpha"),))
    add_attempt(store, "A", number=1)
    add_attempt(store, "A", number=2)
    workspace = ProductionWorkspace(store=store)
    workspace.resize(1200, 760)
    workspace.show()
    qapp.processEvents()
    workspace.select_asset("A")
    assert workspace.selected_attempt_number == 2
    strip = workspace.candidate_strip
    approved = QSignalSpy(workspace.approve_requested)

    def fake_exec(menu, global_pos):
        action = next(
            action
            for action in menu.actions()
            if action.objectName() == "candidateSetApprovedAction"
        )
        action.trigger()

    strip._exec_menu = fake_exec
    qapp.processEvents()
    rect = strip.list_view.visualRect(strip.model.index(0, 0))
    QTest.mouseClick(
        strip.list_view.viewport(),
        Qt.MouseButton.RightButton,
        Qt.KeyboardModifier.NoModifier,
        rect.center(),
    )
    qapp.processEvents()
    assert approved.count() == 1
    assert tuple(approved.at(0)) == (1,)
    assert workspace.selected_attempt_number == 1
    # Deliver deferred menu deletions before the workspace is destroyed.
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    workspace.close()


def test_workspace_canvas_is_dominant_and_metadata_collapsed_without_controller(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("A", title="Alpha"),))
    add_attempt(store, "A", number=1)
    workspace = ProductionWorkspace(store=store)
    workspace.resize(1200, 760)
    workspace.show()
    qapp.processEvents()
    workspace.select_asset("A")
    qapp.processEvents()

    sizes = workspace.splitter.sizes()
    assert len(sizes) == 3
    assert all(size > 0 for size in sizes)
    assert abs(sum(sizes) - workspace.splitter.width()) <= 20
    assert sizes[1] > sizes[0]
    assert sizes[1] > sizes[2]
    assert workspace.viewer_host.height() >= 250
    assert workspace.candidate_strip.height() <= 220
    assert workspace.viewer_empty_label.isVisible() is False
    layout = workspace.viewer_pane.layout()
    assert layout is not None
    assert layout.count() == 3
    assert layout.itemAt(0).layout() is not None
    assert layout.itemAt(1).widget() is workspace.viewer_host
    assert layout.itemAt(2).widget() is workspace.candidate_strip
    assert getattr(workspace, "viewer_placeholder_label", None) is None
    workspace.close()


def test_production_preview_canvas_is_large_in_main_window(
    qapp, tmp_path, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("A", size=(64, 64)),))
    colors = (
        (210, 40, 40, 255),
        (40, 210, 40, 255),
        (40, 40, 210, 255),
    )
    for number, color in enumerate(colors, start=1):
        add_attempt(
            store,
            "A",
            number=number,
            images=(
                ProviderImage(
                    png_bytes(size=(64, 64), color=color), "image/png"
                ),
            ),
        )
    approve_asset(store, "A", 2)

    settings = AppSettings.load(tmp_path / "settings.json")
    window = MainWindow(
        settings=settings,
        credentials=CredentialService(env={}, keyring_backend=None),
    )
    try:
        window.resize(1440, 900)
        window.set_project(store)
        window.show()
        qapp.processEvents()
        ws = window.production_workspace
        assert ws is not None
        ws.select_asset("A")
        ctrl = window.production_controller
        assert ctrl is not None
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not ctrl.viewer.canvas.has_image:
            qapp.processEvents()
            time.sleep(0.01)
        qapp.processEvents()
        assert ctrl.viewer.canvas.has_image

        assert ctrl.viewer.metadata_panel.isHidden()
        assert ctrl.viewer.canvas.height() >= 300
        assert ctrl.viewer.canvas.height() >= 0.55 * ctrl.viewer_stack.height()
        assert ws.candidate_strip.isVisible()
        assert ws.candidate_strip.height() <= 220
        assert ctrl.viewer_stack.currentWidget() is ctrl.viewer
        assert ws.splitter.widget(1) is ws.center_pane
        assert ws.viewer_host.layout().count() == 1
    finally:
        window.close()
        qapp.processEvents()


def test_default_viewer_fit_shows_whole_large_image_and_explicit_zoom_persists(
    qapp, tmp_path, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("A", size=(1024, 1024)),))
    add_attempt(
        store,
        "A",
        number=1,
        images=(
            ProviderImage(
                png_bytes(size=(1024, 1024), color=(80, 140, 100, 255)),
                "image/png",
            ),
        ),
    )
    settings_path = tmp_path / "settings.json"
    settings = AppSettings.load(settings_path)
    window = MainWindow(
        settings=settings,
        credentials=CredentialService(env={}, keyring_backend=None),
    )
    reopened = None
    try:
        window.resize(1440, 900)
        window.set_project(store)
        window.show()
        qapp.processEvents()
        workspace = window.production_workspace
        controller = window.production_controller
        assert workspace is not None and controller is not None
        workspace.select_asset("A")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not controller.viewer.canvas.has_image:
            qapp.processEvents()
            time.sleep(0.01)
        qapp.processEvents()
        canvas = controller.viewer.canvas
        assert canvas.has_image
        assert canvas.image_size.width() == 1024
        assert canvas.is_fit_mode is True
        assert canvas.horizontalScrollBar().maximum() == 0
        assert canvas.verticalScrollBar().maximum() == 0
        assert canvas.zoom_factor < 1.0

        canvas.set_zoom(1.5)
        qapp.processEvents()
        assert canvas.is_fit_mode is False
        workspace.persist_state()
        qapp.processEvents()
        project_uuid = store.load_config().project_uuid
        saved_state = AppSettings.load(settings_path).window_state[
            WORKSPACE_STATE_KEY
        ]["projects"][project_uuid]["sets"]["original"]
        assert saved_state["viewer_fit"] is False
        assert saved_state["viewer_zoom"] == 1.5
        window.close()
        qapp.processEvents()
        window = None

        saved = AppSettings.load(settings_path)
        reopened = MainWindow(
            settings=saved,
            credentials=CredentialService(env={}, keyring_backend=None),
        )
        reopened.resize(1440, 900)
        reopened.set_project(store)
        reopened.show()
        qapp.processEvents()
        reopened_controller = reopened.production_controller
        assert reopened_controller is not None
        reopened_canvas = reopened_controller.viewer.canvas
        assert reopened_canvas.is_fit_mode is False
        assert abs(reopened_canvas.zoom_factor - 1.5) < 1e-6
    finally:
        for widget in (reopened, window):
            if widget is not None:
                try:
                    widget.close()
                except Exception:
                    pass
        qapp.processEvents()


def test_legacy_workspace_state_without_viewer_fit_derives_fit_from_zoom(
    qapp, tmp_path, make_store, asset_factory
):
    store = make_store((asset_factory("A"),))
    project_uuid = store.load_config().project_uuid
    for index, (zoom, expected_fit) in enumerate(((1.0, True), (1.75, False))):
        settings = AppSettings.load(tmp_path / f"legacy-{index}.json")
        settings.window_state = {
            WORKSPACE_STATE_KEY: {
                "projects": {
                    project_uuid: {
                        "schema_version": 1,
                        "sets": {"original": {"viewer_zoom": zoom}},
                    }
                }
            }
        }
        settings.save()
        workspace = ProductionWorkspace(store=store, settings=settings)
        prefs = workspace.viewer_preferences()
        assert prefs["viewer_fit"] is expected_fit
        assert prefs["viewer_zoom"] == zoom
        workspace.close()


def test_candidate_approve_request_ignores_invalid_and_already_approved_targets(
    qapp, make_store, asset_factory, add_attempt, approve_asset
):
    store = make_store((asset_factory("A"),))
    add_attempt(store, "A", number=1)
    add_attempt(store, "A", number=2)
    approve_asset(store, "A", 1)
    workspace = ProductionWorkspace(store=store)
    workspace.select_asset("A")
    assert workspace.selected_attempt_number == 1
    approved = QSignalSpy(workspace.approve_requested)

    workspace._on_candidate_approve_requested(1)
    assert approved.count() == 0
    workspace._on_candidate_approve_requested(99)
    assert approved.count() == 0
    assert workspace.selected_attempt_number == 1

    workspace._on_candidate_approve_requested(2)
    assert approved.count() == 1
    assert tuple(approved.at(0)) == (2,)
    assert workspace.selected_attempt_number == 2
    workspace.close()
