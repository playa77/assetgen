"""Shared fixtures for Review workspace UI tests."""

from __future__ import annotations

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
    ImageFormat,
    OutputSpec,
)
from assetgen.formats.inventory import write_inventory
from assetgen.generation import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.project.store import ProjectStore


def make_asset(
    asset_id: str,
    *,
    title: str | None = None,
    order: int = 10,
    size: tuple[int, int] = (8, 8),
    alpha: Alpha = Alpha.OPAQUE,
    image_format: ImageFormat = ImageFormat.PNG,
    destination: str | None = None,
    references: tuple[str, ...] = (),
    generate: bool = True,
) -> AssetDefinition:
    if destination is None:
        destination = f"assets/{asset_id}.{image_format.value}"
    return AssetDefinition(
        id=asset_id,
        title=title or f"{asset_id} title",
        kind="sprite",
        order=order,
        generate=generate,
        output=OutputSpec(
            size=size,
            aspect=(1, 1) if size[0] == size[1] else size,
            alpha=alpha,
            format=image_format,
            destination=PurePosixPath(destination),
        ),
        prompt=f"Inventory prompt for {asset_id}",
        references=tuple(references),
    )


def png_bytes(
    *,
    size: tuple[int, int] = (8, 8),
    color: tuple[int, ...] = (210, 40, 40, 255),
    image_format: str = "PNG",
) -> bytes:
    mode = "RGBA" if len(color) == 4 else "RGB"
    buffer = BytesIO()
    Image.new(mode, size, color).save(buffer, format=image_format)
    return buffer.getvalue()


@pytest.fixture
def asset_factory():
    return make_asset


@pytest.fixture
def make_store(tmp_path):
    stores: list[ProjectStore] = []

    def _make(
        assets: Iterable[AssetDefinition],
        *,
        name: str = "Demo",
    ) -> ProjectStore:
        root = tmp_path / f"Demo-{len(stores)}.assetgen"
        store = ProjectStore.create(root, name)
        stores.append(store)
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
        images: Sequence[ProviderImage] | None = None,
        model: str = "test/model",
        provider: str = "openrouter",
        cost: Decimal | None = Decimal("0.0125"),
        elapsed_s: float = 1.5,
    ):
        recorder = AttemptRecorder(store)
        handle = recorder.begin(
            set_id,
            asset_id,
            prompt=prompt,
            attempt_number=number,
        )
        if images is None:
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
