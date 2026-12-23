"""Tests for headless project creation from authored inventory text."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest

from assetgen.domain.errors import ConflictError, ValidationFailed
from assetgen.project.factory import create_project_from_inventory_text
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore


VALID_INVENTORY = """# AssetGen Inventory 1

## Asset REF-A
Title: Reference A
Kind: reference
Groups: environment, character/nika
Order: 10
Generate: yes
References:
Size: 64x64
Aspect: 1:1
Alpha: opaque
Format: png
Destination: assets/reference-a.png
Prompt:
```text
Draw reference A.
```

## Asset SPRITE-B
Title: Sprite B
Kind: sprite
Groups: environment
Order: 20
Generate: yes
References: REF-A
Size: 32x64
Aspect: 1:2
Alpha: transparent
Format: png
Destination: assets/sprite-b.png
Prompt:
```text
Draw sprite B using reference A.
```
"""


def test_create_from_inventory_builds_canonical_project_with_derived_groups(tmp_path: Path):
    root = tmp_path / "Created.assetgen"

    store = create_project_from_inventory_text(root, "Created", VALID_INVENTORY)
    try:
        config = store.load_config()
        assert str(UUID(config.project_uuid)) == config.project_uuid
        assert config.active_set == "original"
        assert [group.id for group in config.groups] == ["environment", "character/nika"]
        assert [group.display_name for group in config.groups] == [
            "environment",
            "character/nika",
        ]
        assert store.paths.inventory.read_text(encoding="utf-8") == VALID_INVENTORY
        service = InventoryService(store)
        assert [asset.id for asset in service.assets()] == ["REF-A", "SPRITE-B"]
        assert store.load_state("original").assets == {}
        assert len(service.history()) == 1
        events = store.events.read()
        assert len(events) == 1
        assert events[0].type == "inventory.updated"
        assert events[0].payload["action"] == "raw_save"
    finally:
        store.close()

    reopened = ProjectStore.open(root, writable=False)
    try:
        assert reopened.load_config().name == "Created"
    finally:
        reopened.close()


def test_create_from_invalid_inventory_creates_no_destination(tmp_path: Path):
    root = tmp_path / "Invalid.assetgen"

    with pytest.raises(ValidationFailed, match="inventory text is invalid"):
        create_project_from_inventory_text(root, "Invalid", "not an inventory\n")

    assert not root.exists()


def test_create_from_inventory_refuses_to_modify_nonempty_destination(tmp_path: Path):
    root = tmp_path / "Occupied.assetgen"
    root.mkdir()
    keep = root / "keep.txt"
    keep.write_bytes(b"leave this unchanged")

    with pytest.raises(ConflictError):
        create_project_from_inventory_text(root, "Occupied", VALID_INVENTORY)

    assert keep.read_bytes() == b"leave this unchanged"
    assert sorted(path.name for path in root.iterdir()) == ["keep.txt"]
