"""Shared fixtures for Inventory workspace UI tests."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import PurePosixPath
from typing import Iterable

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
        id="props",
        display_name="Props",
        aliases=("objects",),
        description="Environment props.",
    ),
)


def make_asset(
    asset_id: str,
    *,
    title: str | None = None,
    kind: str = "sprite",
    order: int = 10,
    generate: bool = True,
    references: tuple[str, ...] = (),
    groups: tuple[str, ...] = (),
    mood: str | None = "Quiet, restrained.",
    acceptance: str | None = "Readable at game scale.",
    size: tuple[int, int] = (8, 8),
    source_size: tuple[int, int] | None = None,
    aspect: tuple[int, int] | None = None,
    alpha: Alpha = Alpha.OPAQUE,
    image_format: ImageFormat = ImageFormat.PNG,
    destination: str | None = None,
    prompt: str | None = None,
    extensions: dict[str, str] | None = None,
) -> AssetDefinition:
    if aspect is None:
        from math import gcd

        divisor = gcd(size[0], size[1])
        aspect = (size[0] // divisor, size[1] // divisor)
    if destination is None:
        destination = f"assets/{asset_id}.{image_format.value}"
    return AssetDefinition(
        id=asset_id,
        title=title or f"{asset_id} title",
        kind=kind,
        order=order,
        generate=generate,
        output=OutputSpec(
            size=size,
            source_size=source_size,
            aspect=aspect,
            alpha=alpha,
            format=image_format,
            destination=PurePosixPath(destination),
        ),
        prompt=prompt if prompt is not None else f"Inventory prompt for {asset_id}",
        references=tuple(references),
        groups=tuple(groups),
        mood=mood,
        acceptance=acceptance,
        extensions=dict(extensions or {}),
    )


def png_bytes(
    *,
    size: tuple[int, int] = (8, 8),
    color: tuple[int, ...] = (210, 40, 40, 255),
) -> bytes:
    mode = "RGBA" if len(color) == 4 else "RGB"
    buffer = BytesIO()
    Image.new(mode, size, color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def asset_factory():
    return make_asset


@pytest.fixture
def groups():
    return GROUPS


@pytest.fixture
def make_store(tmp_path):
    stores: list[ProjectStore] = []

    def _make(
        assets: Iterable[AssetDefinition],
        groups_: tuple[GroupDefinition, ...] = GROUPS,
        *,
        name: str = "Demo",
    ) -> ProjectStore:
        store = ProjectStore.create(tmp_path / f"Demo-{len(stores)}.assetgen", name)
        stores.append(store)
        if groups_:
            store.save_config(replace(store.load_config(), groups=tuple(groups_)))
        store.paths.inventory.write_text(
            write_inventory(tuple(assets)), encoding="utf-8"
        )
        return store

    yield _make
    for store in stores:
        try:
            store.close()
        except Exception:
            pass


@pytest.fixture
def add_attempt():
    def _add(
        store: ProjectStore,
        asset_id: str,
        number: int = 1,
        *,
        set_id: str = "original",
        prompt: str | None = "Generation prompt",
        model: str = "test/model",
        provider: str = "openrouter",
        cost: Decimal | None = Decimal("0.0125"),
        elapsed_s: float = 1.5,
    ):
        recorder = AttemptRecorder(store)
        handle = recorder.begin(
            set_id, asset_id, prompt=prompt, attempt_number=number
        )
        images = (
            ProviderImage(
                png_bytes(color=(10 * number % 256, 20, 30, 255)),
                "image/png",
            ),
        )
        return recorder.complete(
            handle,
            provider=provider,
            model=model,
            elapsed_s=elapsed_s,
            cost_usd=cost,
            images=images,
        )

    return _add


@pytest.fixture
def approve_asset():
    def _approve(
        store: ProjectStore,
        asset_id: str,
        number: int = 1,
        *,
        set_id: str = "original",
        actor: str = "Operator",
    ):
        return ApprovalService(store).approve(set_id, asset_id, number, actor)

    return _approve
