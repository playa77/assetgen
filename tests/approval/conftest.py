"""Fixtures for approval, revocation, review, and specification-drift tests."""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO
from pathlib import PurePosixPath
from typing import Iterable, Sequence

import pytest
from PIL import Image

from assetgen.approval import ApprovalService
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from assetgen.formats.inventory import write_inventory
from assetgen.generation import ProviderImage
from assetgen.generation.service import AttemptRecorder
from assetgen.project.store import ProjectStore


def encode_image(image: Image.Image, format_name: str = "PNG", **options) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format=format_name, **options)
    return buffer.getvalue()


def make_asset(
    asset_id: str = "BG01",
    *,
    order: int = 10,
    references: tuple[str, ...] = (),
    alpha: Alpha = Alpha.OPAQUE,
    size: tuple[int, int] = (8, 8),
    image_format: ImageFormat = ImageFormat.PNG,
    destination: str | None = None,
    prompt: str | None = None,
    generate: bool = True,
) -> AssetDefinition:
    if destination is None:
        destination = f"assets/{asset_id}.{image_format.value}"
    aspect = (1, 1) if size[0] == size[1] else size
    return AssetDefinition(
        id=asset_id,
        title=f"{asset_id} title",
        kind="background",
        order=order,
        generate=generate,
        output=OutputSpec(
            size=size,
            aspect=aspect,
            alpha=alpha,
            format=image_format,
            destination=PurePosixPath(destination),
        ),
        prompt=prompt or f"Inventory prompt for {asset_id}",
        references=references,
    )


def default_assets() -> tuple[AssetDefinition, ...]:
    return (
        make_asset("BG01", order=10),
        make_asset("BG02", order=20),
        make_asset("CH-NI", order=30, references=("BG01",)),
    )


@pytest.fixture
def store(tmp_path):
    project = ProjectStore.create(tmp_path / "Demo.assetgen", "Demo")
    project.paths.inventory.write_text(write_inventory(default_assets()), encoding="utf-8")
    try:
        yield project
    finally:
        project.close()


@pytest.fixture
def approval_service(store):
    return ApprovalService(store)


@pytest.fixture
def png_data():
    def _png(
        size: tuple[int, int] = (8, 8),
        color: tuple[int, ...] = (255, 0, 0, 255),
        *,
        mode: str = "RGBA",
        image_format: str = "PNG",
        **options,
    ) -> bytes:
        return encode_image(Image.new(mode, size, color), image_format, **options)

    return _png


@pytest.fixture
def record_attempt(store):
    def _record(
        asset_id: str = "BG01",
        *,
        images: Sequence[ProviderImage] | None = None,
        number: int = 1,
        model: str = "test/model",
        prompt: str = "Try this prompt",
        specification: dict | None = None,
        inventory_sha256: str | None = None,
        set_id: str = "original",
    ):
        if images is None:
            images = (ProviderImage(png_data_default(), "image/png"),)
        inventory = (
            store.inventory_hash() if inventory_sha256 is None else inventory_sha256
        )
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
            model=model,
            elapsed_s=0.5,
            cost_usd=Decimal("0.0123"),
            images=tuple(images),
            specification=specification,
            inventory_sha256=inventory,
        )

    return _record


def png_data_default() -> bytes:
    return encode_image(Image.new("RGBA", (8, 8), (255, 0, 0, 255)), "PNG")


@pytest.fixture
def approved_attempt(store, approval_service):
    """One approved attempt plus a later unapproved attempt for BG01."""

    first_image = encode_image(Image.new("RGBA", (8, 8), (255, 0, 0, 255)), "PNG")
    second_image = encode_image(Image.new("RGBA", (8, 8), (0, 255, 0, 255)), "PNG")
    recorder = AttemptRecorder(store)
    inventory = store.inventory_hash()
    specification = {"asset": {"id": "BG01"}, "inventory_sha256": inventory}

    handle = recorder.begin("original", "BG01", prompt="first", attempt_number=1)
    recorder.complete(
        handle,
        provider="openrouter",
        model="test/model",
        elapsed_s=0.5,
        cost_usd=Decimal("0.0123"),
        images=(ProviderImage(first_image, "image/png"),),
        specification=specification,
        inventory_sha256=inventory,
    )
    approval = approval_service.approve(
        "original", "BG01", 1, actor="operator"
    )

    handle = recorder.begin("original", "BG01", prompt="second", attempt_number=2)
    recorder.complete(
        handle,
        provider="openrouter",
        model="test/model",
        elapsed_s=0.5,
        cost_usd=Decimal("0.0123"),
        images=(ProviderImage(second_image, "image/png"),),
        specification=specification,
        inventory_sha256=inventory,
    )
    return approval


@pytest.fixture
def set_inventory(store):
    def _set(assets: Iterable[AssetDefinition]) -> None:
        store.paths.inventory.write_text(write_inventory(tuple(assets)), encoding="utf-8")

    return _set
