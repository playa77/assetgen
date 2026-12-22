"""Tests for candidate data building and the candidate strip widget."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QRect, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QStyle, QStyleOptionViewItem

from assetgen.ui.production import CandidateStrip
from assetgen.ui.production.candidates import (
    CandidateCardDelegate,
    CandidateListModel,
)
from assetgen.ui.production.viewer import ImageLoader
from assetgen.ui.production.viewmodels import (
    CandidateItemData,
    build_candidate_items,
)
from assetgen.ui.theme import ThemeManager


def _menu_action(menu, object_name: str):
    return next(
        (action for action in menu.actions() if action.objectName() == object_name),
        None,
    )


def test_build_candidate_items_lists_all_attempts_and_marks_approved_and_latest(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("A"),))
    attempts = [add_attempt(store, "A", number=n) for n in (1, 2, 3)]
    items = build_candidate_items(
        store, "original", "A", attempts, approved_attempt_number=2
    )

    assert len(items) == 3
    assert tuple(item.attempt_number for item in items) == (1, 2, 3)
    assert tuple(item.label for item in items) == (
        "Attempt 1",
        "Attempt 2",
        "Attempt 3",
    )
    assert [item.is_approved for item in items] == [False, True, False]
    assert [item.is_latest for item in items] == [False, False, True]
    for item, attempt in zip(items, attempts):
        assert item.asset_id == "A"
        assert item.image_path is not None
        assert item.image_path.is_file()
        assert item.image_path.is_relative_to(
            store.paths.attempt_dir("original", "A", attempt.attempt_number)
        )
        assert item.dimensions == "8x8"
        assert item.model == "test/model"
        assert item.cost_text.startswith("$")
        assert isinstance(item.warnings, tuple)

    unknown_cost_attempt = add_attempt(store, "A", number=4, cost=None)
    unknown_cost_items = build_candidate_items(
        store, "original", "A", (unknown_cost_attempt,)
    )
    assert unknown_cost_items[0].cost_text == "unknown"

    primary_path = items[2].image_path
    assert primary_path is not None
    primary_path.unlink()
    rebuilt = build_candidate_items(
        store, "original", "A", attempts, approved_attempt_number=2
    )
    assert rebuilt[2].image_path is None


def test_candidate_strip_lists_cards_marks_approved_and_emits_selection(
    qapp, make_store, asset_factory, add_attempt, wait_until
):
    store = make_store((asset_factory("A"),))
    attempts = [add_attempt(store, "A", number=n) for n in (1, 2, 3)]
    items = build_candidate_items(
        store, "original", "A", attempts, approved_attempt_number=2
    )
    strip = CandidateStrip(loader=ImageLoader(max_threads=1))
    strip.resize(700, 190)
    strip.show()
    strip.set_candidates(items, selected_attempt=2)

    assert strip.model.rowCount() == 3
    assert strip.approved_attempt_number() == 2
    assert strip.selected_attempt_number() == 2
    assert strip.count_label.text() == "3 candidates"

    approved = [
        bool(strip.model.data(strip.model.index(row, 0), CandidateListModel.ApprovedRole))
        for row in range(3)
    ]
    latest = [
        bool(strip.model.data(strip.model.index(row, 0), CandidateListModel.LatestRole))
        for row in range(3)
    ]
    assert approved == [False, True, False]
    assert latest == [False, False, True]

    accessible = str(
        strip.model.data(
            strip.model.index(1, 0), Qt.ItemDataRole.AccessibleTextRole
        )
    )
    assert "Attempt 2" in accessible
    assert "Approved" in accessible
    tooltip = str(
        strip.model.data(strip.model.index(0, 0), Qt.ItemDataRole.ToolTipRole)
    )
    assert "Right-click" in tooltip

    delegate = strip.list_view.itemDelegate()
    assert delegate.sizeHint(
        QStyleOptionViewItem(), strip.model.index(0, 0)
    ) == QSize(164, 118)

    wait_until(
        lambda: strip.model.data(
            strip.model.index(0, 0), Qt.ItemDataRole.DecorationRole
        )
        is not None
    )

    selected = QSignalSpy(strip.candidate_selected)
    assert strip.select_attempt(1) is True
    assert selected.count() == 1
    assert selected.at(0)[0] == 1
    assert strip.selected_attempt_number() == 1

    strip.select_attempt(1, emit=False)
    assert selected.count() == 1
    assert strip.select_attempt(3, emit=False) is True
    assert selected.count() == 1
    assert strip.selected_attempt_number() == 3


def test_candidate_strip_empty_state_and_count_text(qapp):
    strip = CandidateStrip()
    strip.resize(700, 190)
    strip.show()
    qapp.processEvents()

    assert strip.empty_label.isVisible()
    assert strip.list_view.isHidden()
    assert strip.count_label.text() == "0 candidates"

    item = CandidateItemData(
        attempt_number=1,
        asset_id="A",
        image_path=None,
        model="test/model",
        timestamp="2026-01-01T00:00:00+00:00",
        width=8,
        height=8,
        cost_text="$0.0125",
        is_approved=False,
        is_latest=True,
    )
    strip.set_candidates((item,))
    qapp.processEvents()

    assert strip.list_view.isVisible()
    assert strip.empty_label.isHidden()
    assert strip.model.rowCount() == 1
    assert strip.select_attempt(999) is False


def test_candidate_strip_context_menu_set_as_approved_and_compare(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("A"),))
    attempts = [add_attempt(store, "A", number=n) for n in (1, 2, 3)]
    items = build_candidate_items(
        store, "original", "A", attempts, approved_attempt_number=2
    )
    strip = CandidateStrip(loader=ImageLoader(max_threads=1))
    strip.set_candidates(items, selected_attempt=2)

    approve_spy = QSignalSpy(strip.approve_requested)
    compare_spy = QSignalSpy(strip.compare_requested)

    menu = strip.context_menu_for(1)
    approve_action = _menu_action(menu, "candidateSetApprovedAction")
    assert approve_action is not None
    assert approve_action.text() == "Set as approved"
    assert approve_action.isEnabled() is True
    approve_action.trigger()
    assert approve_spy.count() == 1
    assert approve_spy.at(0)[0] == 1

    compare_action = _menu_action(menu, "candidateCompareAction")
    assert compare_action is not None
    assert compare_action.text() == "Compare with approved"
    compare_action.trigger()
    assert compare_spy.count() == 1
    assert compare_spy.at(0)[0] == 1

    menu_for_2 = strip.context_menu_for(2)
    approve_action_2 = _menu_action(menu_for_2, "candidateSetApprovedAction")
    assert approve_action_2 is not None
    assert approve_action_2.isEnabled() is False
    compare_action_2 = _menu_action(menu_for_2, "candidateCompareAction")
    assert compare_action_2 is None or not (
        compare_action_2.isVisible() and compare_action_2.isEnabled()
    )

    strip.set_read_only(True)
    read_only_menu = strip.context_menu_for(1)
    read_only_approve = _menu_action(read_only_menu, "candidateSetApprovedAction")
    read_only_compare = _menu_action(read_only_menu, "candidateCompareAction")
    assert read_only_approve is not None
    assert read_only_approve.isEnabled() is False
    assert read_only_compare is not None
    assert read_only_compare.isEnabled() is True
    count_before = approve_spy.count()
    read_only_approve.trigger()
    assert approve_spy.count() == count_before


def test_candidate_strip_right_click_selects_then_approves_without_blocking(
    qapp, make_store, asset_factory, add_attempt
):
    store = make_store((asset_factory("A"),))
    attempts = [add_attempt(store, "A", number=n) for n in (1, 2, 3)]
    items = build_candidate_items(
        store, "original", "A", attempts, approved_attempt_number=2
    )
    strip = CandidateStrip(loader=ImageLoader(max_threads=1))
    strip.resize(700, 190)
    strip.set_candidates(items, selected_attempt=2)

    exec_calls: list[tuple[int, int]] = []

    def fake_exec(menu, global_pos):
        exec_calls.append((global_pos.x(), global_pos.y()))
        next(
            action
            for action in menu.actions()
            if action.objectName() == "candidateSetApprovedAction"
        ).trigger()

    strip._exec_menu = fake_exec

    selected = QSignalSpy(strip.candidate_selected)
    approved = QSignalSpy(strip.approve_requested)

    strip.show()
    qapp.processEvents()
    rect = strip.list_view.visualRect(strip.model.index(0, 0))
    QTest.mouseClick(
        strip.list_view.viewport(),
        Qt.MouseButton.RightButton,
        Qt.KeyboardModifier.NoModifier,
        rect.center(),
    )
    qapp.processEvents()

    assert selected.count() == 1
    assert selected.at(0)[0] == 1
    assert approved.count() == 1
    assert approved.at(0)[0] == 1
    assert len(exec_calls) == 1

    strip.list_view.setFocus()
    strip.list_view.setCurrentIndex(strip.model.index(0, 0))
    qapp.processEvents()
    calls_before = len(exec_calls)
    QTest.keyClick(strip.list_view, Qt.Key.Key_Menu)
    qapp.processEvents()
    assert len(exec_calls) == calls_before + 1
    # Deliver deferred menu deletions while the strip still owns the menus.
    qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_candidate_delegate_paints_accent_border_on_approved_unselected_card(qapp):
    ThemeManager.apply("light")
    try:
        approved = CandidateItemData(
            attempt_number=1,
            asset_id="A",
            image_path=None,
            model="test/model",
            timestamp="2026-01-01T00:00:00+00:00",
            width=8,
            height=8,
            cost_text="$0.0125",
            is_approved=True,
            is_latest=False,
        )
        plain = CandidateItemData(
            attempt_number=2,
            asset_id="A",
            image_path=None,
            model="test/model",
            timestamp="2026-01-01T00:00:00+00:00",
            width=8,
            height=8,
            cost_text="$0.0125",
            is_approved=False,
            is_latest=True,
        )
        model = CandidateListModel((approved, plain))
        delegate = CandidateCardDelegate()

        def paint(row: int) -> QImage:
            image = QImage(164, 118, QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            option = QStyleOptionViewItem()
            option.rect = QRect(0, 0, 164, 118)
            option.state = QStyle.StateFlag.State_Enabled
            try:
                delegate.paint(painter, option, model.index(row, 0))
            finally:
                painter.end()
            return image

        approved_image = paint(0)
        plain_image = paint(1)
        accent = QColor(ThemeManager.tokens()["accent"])
        assert not approved_image.isNull()
        assert not plain_image.isNull()
        assert approved_image.pixelColor(1, 60) == accent
        assert plain_image.pixelColor(1, 60) != accent
    finally:
        ThemeManager.apply("system")
