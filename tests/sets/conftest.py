"""Fixtures for isolated set and group operation tests."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import PurePosixPath
from typing import Iterable, Sequence

import pytest
from PIL import Image

from assetgen.approval import ApprovalService
from assetgen.domain.models import (
    Alpha,
    AssetDefinition,
    GroupDefinition,
    ImageFormat,
    OutputSpec,
)
from assetgen.formats.inventory import write_inventory
from assetgen.generation import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.project.store import ProjectStore

GROUPS = (
    GroupDefinition(
        id="character/nika",
        display_name="Nika",
        aliases=("Nika Voss", "NIKA"),
        description="Nika character assets.",
    ),
    GroupDefinition(
        id="character/protagonist",
        display_name="Protagonist",
        aliases=("Hero",),
        description="Protagonist assets.",
    ),
    GroupDefinition(
        id="props",
        display_name="Props",
        aliases=("objects",),
        description="Prop assets.",
    ),
)


def make_asset(
    asset_id: str,
    *,
    order: int = 10,
    groups: tuple[str, ...] = (),
    references: tuple[str, ...] = (),
    size: tuple[int, int] = (8, 8),
) -> AssetDefinition:
    aspect = (1, 1) if size[0] == size[1] else size
    return AssetDefinition(
        id=asset_id,
        title=f"{asset_id} title",
        kind="sprite",
        order=order,
        generate=True,
        output=OutputSpec(
            size=size,
            aspect=aspect,
            alpha=Alpha.OPAQUE,
            format=ImageFormat.PNG,
            destination=PurePosixPath(f"assets/{asset_id}.png"),
        ),
        prompt=f"Inventory prompt for {asset_id}",
        references=tuple(references),
        groups=tuple(groups),
    )


def default_assets() -> tuple[AssetDefinition, ...]:
    return (
        make_asset("BG01", order=10, groups=("props",)),
        make_asset("BG02", order=20, groups=("props",)),
        make_asset(
            "CH-NI",
            order=30,
            groups=("character/nika", "character/protagonist"),
            references=("BG01",),
        ),
        make_asset("CH-NI-ALT", order=40, groups=("character/nika",)),
        make_asset("CH-NI-UN", order=50, groups=("character/nika",)),
        make_asset("CH-PR", order=60, groups=("character/protagonist",)),
    )


def png_bytes(
    color: tuple[int, ...] = (255, 0, 0, 255),
    *,
    size: tuple[int, int] = (8, 8),
) -> bytes:
    buffer = BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def store(tmp_path):
    project = ProjectStore.create(tmp_path / "Demo.assetgen", "Demo")
    project.save_config(replace(project.load_config(), groups=GROUPS))
    project.paths.inventory.write_text(
        write_inventory(default_assets()), encoding="utf-8"
    )
    try:
        yield project
    finally:
        project.close()


@pytest.fixture
def record_attempt(store):
    def _record(
        asset_id: str = "CH-NI",
        *,
        set_id: str = "original",
        number: int = 1,
        images: Sequence[ProviderImage] | None = None,
        prompt: str = "Try this prompt",
        attached_references: Sequence[object] = (),
        specification: dict | None = None,
        cost: Decimal | None = Decimal("0.0123"),
    ):
        if images is None:
            images = (ProviderImage(png_bytes(), "image/png"),)
        inventory = store.inventory_hash()
        if specification is None:
            specification = {
                "asset": {"id": asset_id},
                "inventory_sha256": inventory,
            }
        recorder = AttemptRecorder(store)
        handle = recorder.begin(
            set_id,
            asset_id,
            prompt=prompt,
            attempt_number=number,
        )
        return recorder.complete(
            handle,
            provider="openrouter",
            model="test/model",
            elapsed_s=0.5,
            cost_usd=cost,
            images=tuple(images),
            attached_references=tuple(attached_references),
            specification=specification,
            inventory_sha256=inventory,
        )

    return _record


@pytest.fixture
def approve(store):
    def _approve(set_id: str, asset_id: str, attempt_number: int):
        return ApprovalService(store).approve(
            set_id, asset_id, attempt_number, actor="operator"
        )

    return _approve
