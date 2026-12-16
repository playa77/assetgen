"""Shared fixtures for Project workspace UI tests."""

from __future__ import annotations

import time
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from pathlib import PurePosixPath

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
from assetgen.project.settings import AppSettings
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
    title: str | None = None,
    order: int = 10,
    groups: tuple[str, ...] = (),
    references: tuple[str, ...] = (),
    destination: str | None = None,
    image_format: ImageFormat = ImageFormat.PNG,
) -> AssetDefinition:
    if destination is None:
        destination = f"assets/{asset_id}.{image_format.value}"
    return AssetDefinition(
        id=asset_id,
        title=title or f"{asset_id} title",
        kind="sprite",
        order=order,
        generate=True,
        output=OutputSpec(
            size=(8, 8),
            aspect=(1, 1),
            alpha=Alpha.OPAQUE,
            format=image_format,
            destination=PurePosixPath(destination),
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


class ManualJobController:
    """Deterministic stand-in for Task 15 JobController used by UI tests."""

    def __init__(self) -> None:
        self.jobs: list[dict] = []
        self._counter = 0

    @property
    def submitted_count(self) -> int:
        return len(self.jobs)

    @property
    def busy(self) -> bool:
        return any(job["status"] in ("queued", "running") for job in self.jobs)

    @property
    def active_count(self) -> int:
        return sum(
            1 for job in self.jobs if job["status"] in ("queued", "running")
        )

    def active_job_ids(self) -> list[str]:
        return [
            job["id"]
            for job in self.jobs
            if job["status"] in ("queued", "running")
        ]

    def queued_job_ids(self) -> list[str]:
        return [job["id"] for job in self.jobs if job["status"] == "queued"]

    def status(self, job_id: str) -> str | None:
        for job in self.jobs:
            if job["id"] == job_id:
                return job["status"]
        return None

    def is_running(self, job_id: str) -> bool:
        status = self.status(job_id)
        return status in ("queued", "running")

    def submit(self, work, on_success, on_failure):
        self._counter += 1
        job_id = f"manual-{self._counter}"
        self.jobs.append(
            {
                "id": job_id,
                "work": work,
                "on_success": on_success,
                "on_failure": on_failure,
                "status": "queued",
            }
        )
        return job_id

    def cancel_queued(self, job_id: str) -> bool:
        for job in self.jobs:
            if job["id"] == job_id and job["status"] == "queued":
                job["status"] = "cancelled"
                return True
        return False

    def run_next(self, index: int = 0):
        queued = [job for job in self.jobs if job["status"] == "queued"]
        assert queued, "no queued manual job"
        job = queued[index]
        job["status"] = "running"
        try:
            result = job["work"]()
        except BaseException as exc:  # noqa: BLE001 - worker failure path
            job["status"] = "failed"
            job["error"] = exc
            callback = job["on_failure"]
            if callback is not None:
                callback(exc)
            return None
        job["status"] = "done"
        job["result"] = result
        callback = job["on_success"]
        if callback is not None:
            callback(result)
        return result


@pytest.fixture
def asset_factory():
    return make_asset


@pytest.fixture
def make_store(tmp_path):
    stores: list[ProjectStore] = []

    def _make(
        assets=None,
        *,
        name: str = "Demo",
        root=None,
    ) -> ProjectStore:
        project_root = (
            root if root is not None else tmp_path / f"{name}-{len(stores)}.assetgen"
        )
        store = ProjectStore.create(project_root, name)
        stores.append(store)
        store.save_config(replace(store.load_config(), groups=GROUPS))
        store.paths.inventory.write_text(
            write_inventory(default_assets() if assets is None else tuple(assets)),
            encoding="utf-8",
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
        cost: Decimal | None = Decimal("0.0125"),
        prompt: str = "Generation prompt",
        model: str = "test/model",
        provider: str = "openrouter",
    ):
        recorder = AttemptRecorder(store)
        handle = recorder.begin(
            set_id,
            asset_id,
            prompt=prompt,
            attempt_number=number,
        )
        image = ProviderImage(
            png_bytes(((number * 37) % 256, 40, 60, 255)), "image/png"
        )
        return recorder.complete(
            handle,
            provider=provider,
            model=model,
            elapsed_s=1.0,
            cost_usd=cost if cost is None or isinstance(cost, Decimal) else Decimal(str(cost)),
            images=(image,),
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
def manual_jobs():
    return ManualJobController()


@pytest.fixture
def make_settings(tmp_path):
    def _make(slot: str = "config") -> AppSettings:
        return AppSettings.load(tmp_path / slot / "settings.json")

    return _make


@pytest.fixture
def make_target(tmp_path):
    def _make(name: str = "target"):
        path = tmp_path / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    return _make


@pytest.fixture
def wait_until(qapp):
    def _wait(predicate, *, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            qapp.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        qapp.processEvents()
        assert predicate()

    return _wait


def tree_snapshot(root):
    """Capture a directory tree including directories, symlinks, and bytes."""
    import os
    from pathlib import Path

    root = Path(root)
    snapshot: dict[str, bytes | None] = {}
    if not root.exists():
        return snapshot
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            snapshot[relative] = ("symlink:" + os.readlink(path)).encode("utf-8")
        elif path.is_dir():
            snapshot[relative] = None
        else:
            snapshot[relative] = path.read_bytes()
    return snapshot
