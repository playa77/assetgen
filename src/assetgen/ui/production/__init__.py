"""Production workspace UI package."""

from __future__ import annotations

from assetgen.ui.production.asset_browser import AssetBrowser
from assetgen.ui.production.candidates import (
    CandidateCardDelegate,
    CandidateListModel,
    CandidateStrip,
)
from assetgen.ui.production.details import AssetDetailsPane
from assetgen.ui.production.viewmodels import (
    AssetFilterModel,
    AssetItemData,
    AssetListModel,
    AttemptDisplay,
    CandidateItemData,
    GroupCopyOption,
    ReferenceEntry,
    attempt_display,
    build_asset_items,
    build_candidate_items,
    build_reference_entries,
    next_suggested_asset_id,
    requirement_rows,
)
from assetgen.ui.production.workspace import ProductionWorkspace

__all__ = [
    "AssetBrowser",
    "AssetDetailsPane",
    "AssetFilterModel",
    "AssetItemData",
    "AssetListModel",
    "AttemptDisplay",
    "CandidateCardDelegate",
    "CandidateItemData",
    "CandidateListModel",
    "CandidateStrip",
    "GroupCopyOption",
    "ProductionWorkspace",
    "ReferenceEntry",
    "attempt_display",
    "build_asset_items",
    "build_candidate_items",
    "build_reference_entries",
    "next_suggested_asset_id",
    "requirement_rows",
]
