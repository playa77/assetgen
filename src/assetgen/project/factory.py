"""Qt-independent creation of fresh projects from authored definitions."""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

from assetgen.domain.errors import ValidationFailed
from assetgen.domain.models import GroupDefinition
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore


def create_project_from_inventory_text(
    path: Path | str,
    name: str,
    text: str,
    *,
    actor: str = "Operator",
) -> ProjectStore:
    """Validate inventory text and create a fresh project with derived groups."""

    if not isinstance(text, str) or text.strip() == "":
        raise ValidationFailed("inventory text must not be empty")
    result = parse_inventory(text)
    if result.diagnostics:
        details = "; ".join(
            f"[{diagnostic.code}] {diagnostic.message}"
            for diagnostic in result.diagnostics
        )
        raise ValidationFailed(f"inventory text is invalid: {details}")
    canonical = write_inventory(result.assets)
    project_path = Path(path)
    existed_before = project_path.exists()
    store = ProjectStore.create(project_path, name)
    try:
        group_ids: list[str] = []
        for asset in result.assets:
            for group_id in asset.groups:
                if group_id not in group_ids:
                    group_ids.append(group_id)
        if group_ids:
            config = store.load_config()
            store.save_config(
                replace(
                    config,
                    groups=tuple(
                        GroupDefinition(id=group_id, display_name=group_id)
                        for group_id in group_ids
                    ),
                )
            )
        InventoryService(store).replace_inventory(
            canonical,
            expected_hash=store.inventory_hash(),
            actor=actor,
        )
    except BaseException:
        try:
            store.close()
        except Exception:
            pass
        if not existed_before:
            shutil.rmtree(project_path, ignore_errors=True)
        raise
    return store
