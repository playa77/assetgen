"""Tests for the production asset browser model, filters, and widget."""

from __future__ import annotations

from assetgen.approval import ApprovalService
from assetgen.domain.models import ImageFormat
from assetgen.ui.controllers import MutationGate
from assetgen.ui.production import (
    AssetBrowser,
    AssetFilterModel,
    AssetListModel,
)
from assetgen.ui.production.asset_browser import (
    AssetFilterModel as FilterModelAlias,
)
from assetgen.ui.production.asset_browser import (
    AssetListModel as ListModelAlias,
)
from assetgen.ui.production.viewmodels import build_asset_items
from PySide6.QtCore import QSortFilterProxyModel, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QAbstractItemView, QListView


def test_asset_list_model_presents_asset_data_and_roles(
    qapp, make_store, add_attempt, approve_asset, groups, asset_factory
):
    assets = (
        asset_factory(
            "REF-PC",
            title="Protagonist identity reference sheet",
            kind="reference",
            order=10,
            groups=("character/protagonist",),
            mood="Grounded and restrained.",
            acceptance="Three requested views are present.",
        ),
        asset_factory(
            "CH-NI",
            title="Nika neutral sprite",
            kind="sprite",
            order=20,
            groups=("character/nika",),
            references=("REF-PC",),
        ),
    )
    store = make_store(assets, groups_=groups)
    add_attempt(store, "CH-NI", number=1)
    add_attempt(store, "CH-NI", number=2)
    approve_asset(store, "CH-NI", 2)

    items = build_asset_items(store, "original")
    assert [item.asset_id for item in items] == ["REF-PC", "CH-NI"]

    model = AssetListModel(items)
    assert isinstance(model, AssetListModel)
    assert ListModelAlias is AssetListModel
    assert model.rowCount() == 2
    assert model.columnCount() == 1

    ref_index = model.index(0, 0)
    assert model.data(ref_index, AssetListModel.AssetIdRole) == "REF-PC"
    assert (
        model.data(ref_index, AssetListModel.TitleRole)
        == "Protagonist identity reference sheet"
    )
    assert model.data(ref_index, AssetListModel.KindRole) == "reference"
    assert model.data(ref_index, AssetListModel.OrderRole) == 10
    assert model.data(ref_index, AssetListModel.GenerateRole) is True
    assert model.data(ref_index, AssetListModel.StatusRole) == "pending"
    assert model.data(ref_index, AssetListModel.AttemptCountRole) == 0
    assert model.data(ref_index, AssetListModel.ReviewMarkerRole) == ""
    # REF-PC references nothing, while CH-NI has an approved reference.
    assert model.data(ref_index, AssetListModel.WarningRole) == ""
    assert model.data(ref_index, AssetListModel.ThumbnailSourceRole) == "placeholder"
    assert model.data(ref_index, AssetListModel.ThumbnailPathRole) in (None, "")

    approved_index = model.index(1, 0)
    assert model.data(approved_index, AssetListModel.AssetIdRole) == "CH-NI"
    assert model.data(approved_index, AssetListModel.StatusRole) == "approved"
    assert model.data(approved_index, AssetListModel.AttemptCountRole) == 2
    assert model.data(approved_index, AssetListModel.ThumbnailSourceRole) == "approved"

    decoration = model.data(ref_index, Qt.ItemDataRole.DecorationRole)
    assert isinstance(decoration, QPixmap)
    assert not decoration.isNull()

    # Roles are exposed by name for delegates/views.
    names = model.roleNames()
    assert names[AssetListModel.AssetIdRole] == b"assetId"
    assert names[AssetListModel.StatusRole] == b"status"


def test_asset_list_model_review_marker_and_dependency_warning(
    qapp, make_store, add_attempt, approve_asset, groups, asset_factory
):
    assets = (
        asset_factory("BG01", order=10, kind="background", groups=("props",)),
        asset_factory(
            "CH-NI",
            order=20,
            kind="sprite",
            groups=("character/nika",),
            references=("BG01",),
        ),
    )
    store = make_store(assets, groups_=groups)
    add_attempt(store, "CH-NI", number=1)
    approve_asset(store, "CH-NI", 1)
    ApprovalService(store).request_review("original", "CH-NI", "Riley", "Operator")

    model = AssetListModel(build_asset_items(store, "original"))
    ch_index = model.index_for_id("CH-NI")
    assert "Riley" in model.data(ch_index, AssetListModel.ReviewMarkerRole)
    warning = model.data(ch_index, AssetListModel.WarningRole)
    assert "Missing reference" in warning
    assert "BG01" in warning

    # Once the reference is approved, the dependency warning clears.
    add_attempt(store, "BG01", number=1)
    approve_asset(store, "BG01", 1)
    model.set_items(build_asset_items(store, "original"))
    ch_index = model.index_for_id("CH-NI")
    assert model.data(ch_index, AssetListModel.WarningRole) == ""


def test_thumbnail_uses_active_approval_then_latest_attempt_then_placeholder(
    qapp, make_store, add_attempt, approve_asset, asset_factory
):
    store = make_store(
        (
            asset_factory("APPROVED", order=10),
            asset_factory("ATTEMPT", order=20),
            asset_factory("EMPTY", order=30),
        )
    )
    add_attempt(store, "APPROVED", number=1)
    add_attempt(store, "APPROVED", number=2)
    approve_asset(store, "APPROVED", 1)
    add_attempt(store, "ATTEMPT", number=1, prompt="Latest prompt")

    browser = AssetBrowser(store, "original")
    model = browser.model

    approved_item = model.item_for_id("APPROVED")
    assert approved_item.thumbnail_source == "approved"
    assert approved_item.thumbnail_path is not None
    assert approved_item.thumbnail_path.name == "APPROVED.png"
    assert approved_item.thumbnail_path.parent.name == "exports"
    assert "001" not in approved_item.thumbnail_path.parts
    # Approved export, not the latest attempt 002 primary image.
    assert approved_item.latest_attempt_number == 2

    latest_item = model.item_for_id("ATTEMPT")
    assert latest_item.thumbnail_source == "attempt"
    assert latest_item.thumbnail_path is not None
    assert latest_item.thumbnail_path.parts[-3:] == ("ATTEMPT", "001", "01.png")

    empty_item = model.item_for_id("EMPTY")
    assert empty_item.thumbnail_source == "placeholder"
    assert empty_item.thumbnail_path is None

    # Revoking returns to the latest completed attempt's primary image.
    existing = browser.list_view
    widget_count = len(browser.findChildren(QListView))
    ApprovalService(store).revoke("original", "APPROVED", "Operator")
    browser.refresh()
    assert browser.list_view is existing
    assert len(browser.findChildren(QListView)) == widget_count
    revoked_item = browser.model.item_for_id("APPROVED")
    assert revoked_item.thumbnail_source == "attempt"
    assert revoked_item.thumbnail_path is not None
    assert revoked_item.thumbnail_path.parts[-3:] == ("APPROVED", "002", "01.png")
    assert revoked_item.status == "pending"


def test_asset_filter_model_status_type_group_search_and_sorting(
    qapp, make_store, add_attempt, approve_asset, groups, asset_factory
):
    assets = (
        asset_factory(
            "REF-PC",
            title="Protagonist identity reference sheet",
            kind="reference",
            order=10,
            mood="Grounded and restrained.",
            acceptance="Three requested views are present.",
            destination="assets/references/REF-PC.png",
        ),
        asset_factory(
            "SKIP",
            title="Retired sprite",
            kind="sprite",
            order=15,
            generate=False,
            groups=("character/nika",),
        ),
        asset_factory(
            "BG-FOREST",
            title="Forest backdrop",
            kind="background",
            order=20,
            mood="Dusk mist",
            groups=("props",),
            destination="assets/bg/forest.webp",
            image_format=ImageFormat.WEBP,
        ),
        asset_factory(
            "CH-NI",
            title="Nika neutral",
            kind="sprite",
            order=30,
            mood="Calm",
            groups=("character/nika", "character/protagonist"),
            destination="game/images/nika.png",
        ),
    )
    store = make_store(assets, groups_=groups)
    add_attempt(store, "CH-NI", number=1)
    approve_asset(store, "CH-NI", 1)

    model = AssetListModel(build_asset_items(store, "original"))
    proxy = AssetFilterModel()
    assert FilterModelAlias is AssetFilterModel
    assert isinstance(proxy, QSortFilterProxyModel)
    proxy.setSourceModel(model)

    def ids():
        return [
            proxy.data(proxy.index(row, 0), AssetListModel.AssetIdRole)
            for row in range(proxy.rowCount())
        ]

    assert ids() == ["REF-PC", "SKIP", "BG-FOREST", "CH-NI"]

    proxy.set_status_filter("pending")
    assert ids() == ["REF-PC", "SKIP", "BG-FOREST"]
    proxy.set_status_filter("approved")
    assert ids() == ["CH-NI"]
    proxy.set_status_filter("all")

    proxy.set_type_filter("sprite")
    assert ids() == ["SKIP", "CH-NI"]
    proxy.set_type_filter("background")
    assert ids() == ["BG-FOREST"]
    proxy.set_type_filter("all")

    proxy.set_group_filter("character/nika")
    assert ids() == ["SKIP", "CH-NI"]
    proxy.set_group_filter("props")
    assert ids() == ["BG-FOREST"]
    proxy.set_group_filter("all")

    proxy.set_search_text("REF-PC")
    assert ids() == ["REF-PC"]
    proxy.set_search_text("neutral")
    assert ids() == ["CH-NI"]
    proxy.set_search_text("reference sheet")
    assert ids() == ["REF-PC"]
    proxy.set_search_text("background")
    assert ids() == ["BG-FOREST"]
    proxy.set_search_text("restrained")
    assert ids() == ["REF-PC"]
    proxy.set_search_text("assets/bg")
    assert ids() == ["BG-FOREST"]
    proxy.set_search_text("NO-SUCH-THING")
    assert ids() == []
    proxy.set_search_text("")

    # Combined filters.
    proxy.set_type_filter("sprite")
    proxy.set_status_filter("pending")
    assert ids() == ["SKIP"]
    proxy.set_search_text("nika")
    # Combined filters: the only pending sprite is Retired sprite.
    assert ids() == ["SKIP"]
    proxy.set_search_text("neutral")
    # Search covers ID/title/kind/mood/fields, but not prompt text.
    assert ids() == []
    proxy.set_search_text("")
    proxy.set_type_filter("all")
    proxy.set_status_filter("all")

    proxy.set_sort_mode("generation_desc")
    assert ids() == ["CH-NI", "BG-FOREST", "SKIP", "REF-PC"]
    proxy.set_sort_mode("generation")
    assert ids() == ["REF-PC", "SKIP", "BG-FOREST", "CH-NI"]


def test_asset_browser_controls_filter_search_presentation_and_refresh(
    qapp, make_store, add_attempt, approve_asset, groups, asset_factory
):
    assets = (
        asset_factory(
            "BG01",
            title="Forest backdrop",
            kind="background",
            order=10,
            groups=("props",),
        ),
        asset_factory(
            "CH-NI",
            title="Nika neutral",
            kind="sprite",
            order=20,
            groups=("character/nika",),
        ),
    )
    store = make_store(assets, groups_=groups)
    add_attempt(store, "CH-NI", number=1)
    approve_asset(store, "CH-NI", 1)

    browser = AssetBrowser(store, "original")
    model = browser.model
    proxy = browser.proxy_model
    assert model.rowCount() == 2
    assert proxy.rowCount() == 2
    assert browser.list_view.model() is proxy
    assert (
        browser.list_view.selectionMode()
        == QAbstractItemView.SelectionMode.SingleSelection
    )

    # Filter combos populate with asset kinds and project groups.
    assert browser.status_combo.findData("pending") >= 0
    assert browser.status_combo.findData("approved") >= 0
    assert browser.type_combo.findData("sprite") >= 0
    assert browser.type_combo.findData("background") >= 0
    assert browser.group_combo.findData("character/nika") >= 0
    assert browser.group_combo.findData("props") >= 0
    assert browser.sort_combo.findData("generation") >= 0

    browser.status_combo.setCurrentIndex(browser.status_combo.findData("approved"))
    qapp.processEvents()
    assert proxy.rowCount() == 1
    assert proxy.data(proxy.index(0, 0), AssetListModel.AssetIdRole) == "CH-NI"

    browser.status_combo.setCurrentIndex(browser.status_combo.findData("all"))
    browser.type_combo.setCurrentIndex(browser.type_combo.findData("background"))
    qapp.processEvents()
    assert proxy.rowCount() == 1
    assert proxy.data(proxy.index(0, 0), AssetListModel.AssetIdRole) == "BG01"
    browser.type_combo.setCurrentIndex(browser.type_combo.findData("all"))

    browser.group_combo.setCurrentIndex(
        browser.group_combo.findData("character/nika")
    )
    qapp.processEvents()
    assert proxy.rowCount() == 1
    assert proxy.data(proxy.index(0, 0), AssetListModel.AssetIdRole) == "CH-NI"
    browser.group_combo.setCurrentIndex(browser.group_combo.findData("all"))

    browser.search_edit.setText("forest")
    qapp.processEvents()
    assert proxy.rowCount() == 1
    assert proxy.data(proxy.index(0, 0), AssetListModel.AssetIdRole) == "BG01"
    browser.search_edit.setText("")
    qapp.processEvents()
    assert proxy.rowCount() == 2

    browser.sort_combo.setCurrentIndex(browser.sort_combo.findData("generation_desc"))
    qapp.processEvents()
    assert proxy.data(proxy.index(0, 0), AssetListModel.AssetIdRole) == "CH-NI"
    browser.sort_combo.setCurrentIndex(browser.sort_combo.findData("generation"))

    # List/grid presentation toggle.
    assert browser.presentation == "list"
    assert browser.list_view.viewMode() == QListView.ViewMode.ListMode
    browser.grid_button.click()
    qapp.processEvents()
    assert browser.presentation == "grid"
    assert browser.list_view.viewMode() == QListView.ViewMode.IconMode
    browser.list_button.click()
    qapp.processEvents()
    assert browser.presentation == "list"
    assert browser.list_view.viewMode() == QListView.ViewMode.ListMode

    # Selecting through the view emits asset_selected and syncs details selection.
    selected: list[str] = []
    browser.asset_selected.connect(selected.append)
    assert browser.select_asset("BG01") is True
    assert browser.selected_asset_id() == "BG01"
    assert selected[-1] == "BG01"
    assert browser.select_asset("MISSING") is False

    # Refresh updates model data in place without rebuilding list widgets.
    widget_count = len(browser.findChildren(QListView))
    list_view = browser.list_view
    add_attempt(store, "BG01", number=1)
    browser.refresh()
    assert browser.list_view is list_view
    assert len(browser.findChildren(QListView)) == widget_count
    assert browser.model.item_for_id("BG01").attempt_count == 1
    # Selection survives a refresh when the asset still exists.
    assert browser.selected_asset_id() == "BG01"

    # Browser state round-trips through persisted plain dictionaries.
    browser.search_edit.setText("forest")
    browser.status_combo.setCurrentIndex(browser.status_combo.findData("approved"))
    browser.grid_button.click()
    saved = browser.state()
    assert saved["search"] == "forest"
    assert saved["status_filter"] == "approved"
    assert saved["presentation"] == "grid"
    other = AssetBrowser(store, "original")
    other.apply_state(saved)
    assert other.search_edit.text() == "forest"
    assert other.status_combo.currentData() == "approved"
    assert other.presentation == "grid"


def test_asset_browser_controls_stay_enabled_under_repeated_read_only_gate(
    qapp, make_store, asset_factory
):
    store = make_store(
        (
            asset_factory("A", order=10),
            asset_factory("B", order=20),
        )
    )
    gate = MutationGate()
    browser = AssetBrowser(store, "original", mutation_gate=gate)
    gate.set_read_only(True, "Project is open read-only in another window")
    gate.set_read_only(True, "Project is open read-only in another window")
    qapp.processEvents()
    assert browser.search_edit.isEnabled()
    assert browser.search_button.isEnabled()
    assert browser.list_view.isEnabled()
    assert browser.status_combo.isEnabled()
    assert browser.type_combo.isEnabled()
    assert browser.group_combo.isEnabled()
    assert browser.sort_combo.isEnabled()
    assert browser.list_button.isEnabled()
    assert browser.grid_button.isEnabled()
    assert browser.previous_asset_button.isEnabled()
    assert browser.next_suggested_button.isEnabled()
    assert browser.next_asset_button.isEnabled()
    assert browser.request_next_suggested() == "A"


def test_next_suggested_selects_first_eligible_pending_and_skips_generate_no(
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

    browser = AssetBrowser(store, "original")
    assert [item.asset_id for item in browser.model.items()] == ["A", "B", "C", "D"]
    assert browser.next_suggested_asset_id() == "C"

    selection_spy = QSignalSpy(browser.asset_selected)
    next_spy = QSignalSpy(browser.next_requested)
    browser.next_suggested_button.click()
    assert next_spy.count() == 1
    assert browser.selected_asset_id() == "C"
    assert selection_spy.count() == 1
    assert selection_spy.at(0)[0] == "C"

    # Generate: no assets remain inspectable but are never suggested.
    assert browser.select_asset("A") is True
    assert browser.selected_asset_id() == "A"
    assert browser.model.item_for_id("A").generate is False

    # Even when a filter would hide the suggestion, Next suggested selects it.
    browser.search_edit.setText("D")
    qapp.processEvents()
    assert browser.request_next_suggested() == "C"
    assert browser.selected_asset_id() == "C"
    assert browser.selected_asset_id() != "A"
    assert next_spy.count() == 2

    # Once every pending eligible asset is approved, no next asset exists.
    add_attempt(store, "C", number=1)
    approve_asset(store, "C", 1)
    add_attempt(store, "D", number=1)
    approve_asset(store, "D", 1)
    browser.refresh()
    assert browser.next_suggested_asset_id() is None
    browser.next_suggested_button.click()
    assert next_spy.count() == 2
