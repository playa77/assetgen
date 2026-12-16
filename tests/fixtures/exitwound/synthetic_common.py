"""Shared builders for synthetic Exit Wound checkout fixtures."""

from __future__ import annotations

import hashlib
import json
import shutil
from io import BytesIO
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
RULES_MODEL = HERE / "rules_checkout" / "game" / "python-packages" / "ew" / "model.py"

ASSET_IDS = ("REF-PC", "REF-NI", "BG01", "CH-NI-neutral")
DESTINATIONS = {
    "REF-PC": "assets/references/REF-PC.png",
    "REF-NI": "assets/references/REF-NI.png",
    "BG01": "game/images/backgrounds/BG01.webp",
    "CH-NI-neutral": "game/images/characters/CH-NI-neutral.png",
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_bytes(path: Path, data: bytes) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def write_json(path: Path, value: object) -> Path:
    return write_bytes(
        path,
        (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
    )


def png_bytes(size=(8, 8), color=(255, 0, 0, 255), mode="RGBA") -> bytes:
    buffer = BytesIO()
    Image.new(mode, size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def webp_bytes(size=(16, 9), color=(0, 0, 255, 255)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="WEBP", lossless=True)
    return buffer.getvalue()


def jpeg_bytes(size=(8, 8), color=(0, 255, 0)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return buffer.getvalue()


def document_text() -> str:
    specs = (
        (
            "REF-PC",
            "Protagonist identity reference sheet",
            DESTINATIONS["REF-PC"],
            "1024×1024 pixels (1:1); opaque.",
            "None.",
            "REF-PC synthetic prompt.",
        ),
        (
            "REF-NI",
            "Nika Voss identity reference sheet",
            DESTINATIONS["REF-NI"],
            "1024×1024 pixels (1:1); opaque.",
            "None.",
            "REF-NI synthetic prompt.",
        ),
        (
            "BG01",
            "Clinic corridor background",
            DESTINATIONS["BG01"],
            "1920×1080 pixels (16:9); opaque.",
            "REF-PC.",
            "BG01 synthetic prompt.",
        ),
        (
            "CH-NI-neutral",
            "Nika Voss — neutral sprite",
            DESTINATIONS["CH-NI-neutral"],
            "1024×1024 pixels (1:1); transparent alpha.",
            "REF-NI.",
            "CH-NI-neutral synthetic prompt.",
        ),
    )
    lines = [
        "# Exit Wound — Synthetic Document 4",
        "",
        "**Version:** synthetic 1",
        "The prompt register contains 4 unique IDs and 4 distinct complete Prompt blocks.",
        "",
        "## 2. Complete asset register",
        "",
        "| Asset ID | Kind / title | Exact destination |",
        "|---|---|---|",
    ]
    for asset_id, title, dest, _, _, _ in specs:
        lines.append(f"| {asset_id} | {title} | `{dest}` |")
    lines.extend(["", "## 3. Individual complete prompts", ""])
    for index, (asset_id, title, dest, output, refs, prompt) in enumerate(specs, 1):
        lines.extend(
            [
                f"### 3.{index:03d} {asset_id} — {title}",
                "",
                f"**Destination:** `{dest}`",
                f"**Output:** {output}",
                "**Scene/UI use:** Synthetic.",
                f"**Permitted approved references:** {refs}",
                "**Traceability:** Synthetic.",
                "",
                "**Prompt:**",
                "",
                "```text",
                prompt,
                "```",
                "",
                f"**Acceptance checks:** Synthetic acceptance for {asset_id}.",
                "",
            ]
        )
    return "\n".join(lines)


def write_base_checkout(root: Path) -> Path:
    model = root / "game" / "python-packages" / "ew" / "model.py"
    model.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(RULES_MODEL, model)
    doc_path = root / "docs" / "doc.md"
    write_bytes(doc_path, document_text().encode("utf-8"))
    return doc_path


def tree_manifest(root: Path, *, exclude_git: bool = True) -> dict[str, str]:
    root = Path(root)
    manifest: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root).as_posix()
        if exclude_git and (relative == ".git" or relative.startswith(".git/")):
            continue
        manifest[relative] = sha_file(path)
    return manifest
