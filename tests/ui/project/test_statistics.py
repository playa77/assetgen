"""Tests for dollar cost statistics, known/unknown distinction, and progress."""

from __future__ import annotations

from decimal import Decimal

from assetgen.ui.project import StatisticsView
from assetgen.ui.project.statistics import format_usd


def _row_for(view: StatisticsView, set_id: str) -> list[str]:
    table = view.sets_table
    for row in range(table.rowCount()):
        item = table.item(row, 0)
        if item is not None and item.data(0x0100) == set_id:  # UserRole
            return [
                table.item(row, column).text()
                if table.item(row, column) is not None
                else ""
                for column in range(table.columnCount())
            ]
    raise AssertionError(f"statistics row for {set_id!r} not found")


def _headers(view: StatisticsView) -> list[str]:
    return [
        view.sets_table.horizontalHeaderItem(column).text()
        for column in range(view.sets_table.columnCount())
    ]


def test_format_usd_formats_actual_decimal_amounts():
    assert format_usd(Decimal("0.84")) == "$0.84"
    assert format_usd(Decimal("0")) == "$0.00"
    assert format_usd(Decimal("0.0123")) == "$0.0123"
    assert format_usd(Decimal("1.5")) == "$1.50"
    assert format_usd(Decimal("12")) == "$12.00"
    assert format_usd(Decimal("0.005")) == "$0.005"


def test_known_only_costs_show_progress_and_plain_total(
    qapp, make_store, add_attempt, approve_asset
):
    store = make_store()
    add_attempt(store, "BG01", 1, cost=Decimal("0.50"))
    add_attempt(store, "BG02", 1, cost=Decimal("0.34"))
    approve_asset(store, "BG01", 1)

    view = StatisticsView(store)
    stats = view.statistics
    assert stats is not None
    assert stats.known_cost_usd == Decimal("0.84")
    assert stats.unknown_cost_count == 0
    assert stats.has_unknown_cost is False
    assert view.project_label.text() == "Project cost: $0.84"
    active = view.active_set_label.text()
    assert "original" in active
    assert "1/6" in active
    assert "2 attempts" in active
    assert "$0.84" in active
    assert "known cost" not in active.lower()
    assert "unknown" not in active.lower()
    assert "known cost" not in view.project_label.text().lower()

    row = _row_for(view, "original")
    assert row[1] == "Yes"
    assert row[2] == "1/6"
    assert row[3] == "2"
    assert row[4] == "$0.84"
    assert row[5] == "0"
    assert row[6].startswith("2026-")
    assert "Cost" in _headers(view)
    assert "Known cost" not in _headers(view)


def test_unknown_cost_is_distinguishable_from_known_zero(
    qapp, make_store, add_attempt, approve_asset
):
    store = make_store()
    add_attempt(store, "BG01", 1, cost=None)
    add_attempt(store, "BG02", 1, cost=Decimal("0.84"))
    approve_asset(store, "BG02", 1)

    view = StatisticsView(store)
    stats = view.statistics
    assert stats is not None
    assert stats.known_cost_usd == Decimal("0.84")
    assert stats.unknown_cost_count == 1
    assert stats.has_unknown_cost is True
    project = view.project_label.text()
    assert project.startswith("Project known cost: $0.84")
    assert "1 attempt with unknown cost" in project
    active = view.active_set_label.text()
    assert "known cost $0.84" in active
    assert "1 attempt with unknown cost" in active
    row = _row_for(view, "original")
    assert row[4] == "known cost $0.84"
    assert row[5] == "1"
    assert "Known cost" in _headers(view)


def test_all_unknown_costs_do_not_pretend_completeness(
    qapp, make_store, add_attempt
):
    store = make_store()
    add_attempt(store, "BG01", 1, cost=None)
    add_attempt(store, "BG02", 1, cost=None)

    view = StatisticsView(store)
    assert view.project_label.text().startswith("Project known cost: $0.00")
    assert "2 attempts with unknown cost" in view.project_label.text()
    assert not view.project_label.text().startswith("Project cost:")
    active = view.active_set_label.text()
    assert "known cost $0.00" in active
    assert "2 attempts with unknown cost" in active
    row = _row_for(view, "original")
    assert row[4] == "known cost $0.00"
    assert row[5] == "2"
    assert "Known cost" in _headers(view)


def test_known_zero_cost_is_not_unknown(qapp, make_store, add_attempt):
    store = make_store()
    add_attempt(store, "BG01", 1, cost=Decimal("0"))
    add_attempt(store, "BG02", 1, cost=Decimal("0.00"))

    view = StatisticsView(store)
    stats = view.statistics
    assert stats is not None
    assert stats.known_cost_usd == Decimal("0")
    assert stats.unknown_cost_count == 0
    assert stats.has_unknown_cost is False
    assert view.project_label.text() == "Project cost: $0.00"
    assert "unknown" not in view.project_label.text().lower()
    active = view.active_set_label.text()
    assert "cost $0.00" in active
    assert "unknown" not in active.lower()
    row = _row_for(view, "original")
    assert row[4] == "$0.00"
    assert row[5] == "0"
    headers = _headers(view)
    assert "Cost" in headers
    assert "Known cost" not in headers


def test_project_cumulative_known_cost_and_active_set_across_sets(
    qapp, make_store, add_attempt, approve_asset
):
    store = make_store()
    add_attempt(store, "BG01", 1, cost=Decimal("0.84"))
    approve_asset(store, "BG01", 1)

    from assetgen.sets import SetService

    service = SetService(store)
    alternate = service.create_empty("Alternate")
    service.switch(alternate.set_id)
    add_attempt(store, "CH-NI", 1, set_id="alternate", cost=Decimal("0.10"))
    add_attempt(store, "CH-PR", 1, set_id="alternate", cost=None)
    approve_asset(store, "CH-NI", 1, set_id="alternate")

    view = StatisticsView(store)
    stats = view.statistics
    assert stats is not None
    assert stats.known_cost_usd == Decimal("0.94")
    assert stats.unknown_cost_count == 1
    assert stats.active_set_id == "alternate"
    assert stats.has_unknown_cost is True
    project = view.project_label.text()
    assert project.startswith("Project known cost: $0.94")
    assert "1 attempt with unknown cost" in project
    active = view.active_set_label.text()
    assert "alternate" in active
    assert "1/6" in active
    assert "2 attempts" in active
    assert "known cost $0.10" in active
    assert "1 attempt with unknown cost" in active

    original_row = _row_for(view, "original")
    alternate_row = _row_for(view, "alternate")
    assert original_row[1] == "No"
    assert original_row[2] == "1/6"
    assert original_row[3] == "1"
    assert original_row[4] == "$0.84"
    assert original_row[5] == "0"
    assert alternate_row[1] == "Yes"
    assert alternate_row[2] == "1/6"
    assert alternate_row[3] == "2"
    assert alternate_row[4] == "known cost $0.10"
    assert alternate_row[5] == "1"
    assert "Known cost" in _headers(view)

    # Refresh picks up newly committed attempts without caching stale totals.
    add_attempt(store, "BG02", 1, set_id="alternate", cost=Decimal("0.06"))
    view.refresh()
    assert view.statistics.known_cost_usd == Decimal("1.00")
    assert "known cost $0.16" in view.active_set_label.text()


def test_statistics_view_without_project_is_readable(qapp):
    view = StatisticsView()
    assert view.store is None
    assert view.statistics is None
    assert view.sets_table.rowCount() == 0
    assert view.project_label.text() == "Project cost: $0.00"
    assert view.active_set_label.text() == "Active set: none"
    view.refresh()
    assert view.sets_table.rowCount() == 0
