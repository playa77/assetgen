"""Shared fixtures for production workspace UI tests."""

from __future__ import annotations

import time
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
        aliases=("Nika Voss",),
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
    mood: str | None = "Quiet, clear silhouette.",
    acceptance: str | None = "Readable at game scale.",
    size: tuple[int, int] = (8, 8),
    source_size: tuple[int, int] | None = None,
    aspect: tuple[int, int] | None = None,
    alpha: Alpha = Alpha.OPAQUE,
    image_format: ImageFormat = ImageFormat.PNG,
    destination: str | None = None,
    prompt: str | None = None,
) -> AssetDefinition:
    if aspect is None:
        if size[0] == size[1]:
            aspect = (1, 1)
        else:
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
    )


def png_bytes(
    *,
    size: tuple[int, int] = (8, 8),
    color: tuple[int, ...] = (255, 0, 0, 255),
    image_format: str = "PNG",
) -> bytes:
    mode = "RGBA" if len(color) == 4 else "RGB"
    buffer = BytesIO()
    Image.new(mode, size, color).save(buffer, format=image_format)
    return buffer.getvalue()


def _make_asset(*args, **kwargs) -> AssetDefinition:
    return make_asset(*args, **kwargs)


@pytest.fixture
def asset_factory():
    return _make_asset


@pytest.fixture
def groups():
    return GROUPS


@pytest.fixture
def make_store(tmp_path):
    stores: list[ProjectStore] = []

    def _make(
        assets: Iterable[AssetDefinition],
        *,
        groups_: tuple[GroupDefinition, ...] = (),
        name: str = "Demo",
    ) -> ProjectStore:
        store = ProjectStore.create(tmp_path / f"Demo-{len(stores)}.assetgen", name)
        stores.append(store)
        if groups_:
            store.save_config(replace(store.load_config(), groups=tuple(groups_)))
        store.paths.inventory.write_text(write_inventory(tuple(assets)), encoding="utf-8")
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
        images: tuple[ProviderImage, ...] | None = None,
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
            images = (ProviderImage(png_bytes(color=(10 * number, 20, 30, 255)), "image/png"),)
        if prompt is None:
            return recorder.complete(
                handle,
                provider=provider,
                model=model,
                elapsed_s=elapsed_s,
                cost_usd=cost,
                images=images,
                prompt_unavailable_marker="prompt not recorded",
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


@pytest.fixture
def wait_until(qapp):
    def _wait(predicate, *, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            qapp.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        qapp.processEvents()
        assert predicate()

    return _wait
