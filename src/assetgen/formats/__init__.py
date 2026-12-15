"""Strict text codecs for AssetGen project metadata."""

from .inventory import (
    InventoryParseResult,
    parse_inventory,
    validate_inventory,
    write_inventory,
)

__all__ = [
    "InventoryParseResult",
    "parse_inventory",
    "validate_inventory",
    "write_inventory",
]
