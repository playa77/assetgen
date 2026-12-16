"""Approved-reference resolution, verification, and media sniffing tests."""

from __future__ import annotations

import base64
import hashlib

import pytest

from assetgen.domain.errors import ValidationFailed
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from assetgen.domain.project import AssetApproval, AssetState, AssetStatus, SetState
from assetgen.formats.inventory import write_inventory
from assetgen.generation import ReferenceLoader, ReferenceResolution
from assetgen.project.store import ProjectStore

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
PNG_OTHER = b"\x89PNG\r\n\x1a\n" + b"\x01" * 16
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 "


def make_asset(asset_id, *, order=1, references=(), fmt=ImageFormat.PNG):
    return AssetDefinition(
        id=asset_id,
        title=f"Asset {asset_id}",
        kind="sprite",
        order=order,
        generate=True,
        output=OutputSpec(
            size=(1024, 1024),
            aspect=(1, 1),
            alpha=Alpha.OPAQUE,
            format=fmt,
            destination=f"assets/{asset_id}.{fmt.value}",
        ),
        prompt="Inventory prompt",
        references=references,
    )


def configure_inventory(store, target_references):
    assets = (
        make_asset("REF-PC", order=10, fmt=ImageFormat.PNG),
        make_asset("REF-ES", order=20, fmt=ImageFormat.WEBP),
        make_asset("REF-VO", order=30, fmt=ImageFormat.WEBP),
        make_asset("CH-NI", order=40, references=target_references),
    )
    inventory_path = store.paths.inventory
    inventory_path.write_text(write_inventory(assets), encoding="utf-8")


def record_approval(
    store,
    asset_id,
    content=None,
    *,
    suffix=".png",
    export_path=None,
    export_sha256=None,
    write=True,
    set_id="original",
):
    relative = export_path or f"sets/{set_id}/exports/{asset_id}{suffix}"
    target = store.root / relative
    if write:
        target.parent.mkdir(parents=True, exist_ok=True)
        assert content is not None
        target.write_bytes(content)
    if export_sha256 is None:
        assert content is not None
        export_sha256 = hashlib.sha256(content).hexdigest()
    state = store.load_state(set_id)
    states = dict(state.assets)
    states[asset_id] = AssetState(
        status=AssetStatus.APPROVED,
        approval=AssetApproval(
            attempt_number=1,
            master_sha256=hashlib.sha256(b"master:" + export_sha256.encode("ascii")).hexdigest(),
            export_path=relative,
            export_sha256=export_sha256,
            model="test/model",
            specification_revision="rev-1",
            actor="tester",
            timestamp="2026-12-15T00:00:00Z",
        ),
    )
    store.save_state(set_id, SetState(set_id=set_id, assets=states))
    return target


@pytest.fixture
def store(tmp_path):
    project = ProjectStore.create(tmp_path / "Example.assetgen", "Example")
    configure_inventory(project, ("REF-PC", "REF-ES"))
    try:
        yield project
    finally:
        project.close()


def test_resolve_attaches_approved_exports_in_order_with_exact_data_urls(store):
    png_path = record_approval(store, "REF-PC", PNG, suffix=".png")
    webp_path = record_approval(store, "REF-ES", WEBP, suffix=".webp")
    inventory_before = store.paths.inventory.read_bytes()
    state_before = store.paths.state_file("original").read_bytes()

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")

    assert isinstance(resolution, ReferenceResolution)
    assert tuple(image.asset_id for image in resolution.attached) == ("REF-PC", "REF-ES")
    assert resolution.missing == ()
    assert resolution.issues == ()

    png_ref, webp_ref = resolution.attached
    assert png_ref.media_type == "image/png"
    assert png_ref.suffix_media_type == "image/png"
    assert png_ref.media_type_mismatch is False
    assert png_ref.sha256 == hashlib.sha256(PNG).hexdigest()
    assert png_ref.export_path == "sets/original/exports/REF-PC.png"
    assert png_ref.data_url == (
        "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")
    )
    assert base64.b64decode(png_ref.data_url.split(",", 1)[1]) == PNG
    assert png_path.read_bytes() == PNG

    assert webp_ref.media_type == "image/webp"
    assert webp_ref.suffix_media_type == "image/webp"
    assert webp_ref.media_type_mismatch is False
    assert webp_ref.sha256 == hashlib.sha256(WEBP).hexdigest()
    assert webp_ref.data_url == (
        "data:image/webp;base64," + base64.b64encode(WEBP).decode("ascii")
    )
    assert webp_path.read_bytes() == WEBP

    # Reference resolution is read-only.
    assert store.paths.inventory.read_bytes() == inventory_before
    assert store.paths.state_file("original").read_bytes() == state_before


def test_missing_approval_and_unapproved_export_are_not_attached(store):
    record_approval(store, "REF-PC", PNG, suffix=".png")
    unapproved_export = store.paths.export_file("original", "REF-ES", ".webp")
    unapproved_export.write_bytes(WEBP)
    state = store.load_state("original")
    states = dict(state.assets)
    states["REF-ES"] = AssetState(status=AssetStatus.PENDING)
    store.save_state("original", SetState(set_id="original", assets=states))

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")

    assert tuple(image.asset_id for image in resolution.attached) == ("REF-PC",)
    assert resolution.missing == ("REF-ES",)
    assert len(resolution.issues) == 1
    issue = resolution.issues[0]
    assert issue.asset_id == "REF-ES"
    assert issue.code == "missing_approval"
    assert "REF-ES" in issue.message


def test_mislabelled_suffix_uses_sniffed_media_type_and_flags_mismatch(store):
    configure_inventory(store, ("REF-ES",))
    record_approval(store, "REF-ES", PNG, suffix=".webp")

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")

    assert len(resolution.attached) == 1
    image = resolution.attached[0]
    assert image.asset_id == "REF-ES"
    assert image.media_type == "image/png"
    assert image.suffix_media_type == "image/webp"
    assert image.media_type_mismatch is True
    assert image.data_url.startswith("data:image/png;base64,")
    assert base64.b64decode(image.data_url.split(",", 1)[1]) == PNG
    assert resolution.missing == ()
    assert [(issue.asset_id, issue.code) for issue in resolution.issues] == [
        ("REF-ES", "media_type_mismatch")
    ]
    assert "image/png" in resolution.issues[0].message


def test_unknown_media_bytes_are_identified_and_not_attached(store):
    configure_inventory(store, ("REF-VO",))
    record_approval(store, "REF-VO", b"not an image", suffix=".webp")

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")

    assert resolution.attached == ()
    assert resolution.missing == ("REF-VO",)
    assert [(issue.asset_id, issue.code) for issue in resolution.issues] == [
        ("REF-VO", "unknown_media_type")
    ]
    assert "not a recognized" in resolution.issues[0].message


def test_tampered_approved_export_hash_is_refused(store):
    configure_inventory(store, ("REF-PC",))
    export = record_approval(store, "REF-PC", PNG, suffix=".png")
    export.write_bytes(PNG_OTHER)

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")

    assert resolution.attached == ()
    assert resolution.missing == ("REF-PC",)
    assert [(issue.asset_id, issue.code) for issue in resolution.issues] == [
        ("REF-PC", "export_hash_mismatch")
    ]
    assert export.read_bytes() == PNG_OTHER


def test_missing_export_file_is_identified(store):
    configure_inventory(store, ("REF-PC",))
    export = record_approval(store, "REF-PC", PNG, suffix=".png")
    export.unlink()

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")

    assert resolution.attached == ()
    assert resolution.missing == ("REF-PC",)
    assert [(issue.asset_id, issue.code) for issue in resolution.issues] == [
        ("REF-PC", "missing_export")
    ]


def test_export_outside_active_set_is_refused(store):
    configure_inventory(store, ("REF-PC",))
    record_approval(
        store,
        "REF-PC",
        PNG,
        export_path="sets/alt/exports/REF-PC.png",
    )

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")

    assert resolution.attached == ()
    assert resolution.missing == ("REF-PC",)
    assert [(issue.asset_id, issue.code) for issue in resolution.issues] == [
        ("REF-PC", "export_outside_active_set")
    ]


def test_symlinked_export_outside_project_is_refused(store, tmp_path):
    configure_inventory(store, ("REF-PC",))
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    link = store.paths.export_file("original", "REF-PC", ".png")
    link.symlink_to(outside)
    record_approval(
        store,
        "REF-PC",
        PNG,
        export_path="sets/original/exports/REF-PC.png",
        write=False,
    )

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")

    assert resolution.attached == ()
    assert resolution.missing == ("REF-PC",)
    assert [(issue.asset_id, issue.code) for issue in resolution.issues] == [
        ("REF-PC", "export_path_invalid")
    ]
    assert outside.read_bytes() == PNG


def test_asset_without_references_resolves_empty(store):
    configure_inventory(store, ())

    resolution = ReferenceLoader(store).resolve("original", "CH-NI")

    assert resolution.attached == ()
    assert resolution.missing == ()
    assert resolution.issues == ()


def test_unknown_set_and_unknown_asset_are_rejected(store):
    loader = ReferenceLoader(store)

    with pytest.raises(ValidationFailed):
        loader.resolve("missing-set", "CH-NI")
    with pytest.raises(ValidationFailed):
        loader.resolve("original", "UNKNOWN-ASSET")
