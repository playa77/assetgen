# -*- mode: python ; coding: utf-8 -*-
"""One-folder PyInstaller bundle for the AssetGen desktop/CLI executable.

Used only by the local packaged test gate (`tests/e2e/test_packaged.py`), which
builds it under ``build/packaged-gate``. Release builds use
``packaging/assetgen-standalone.spec``; that standalone executable is the only
artifact in ``dist/``.
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

_spec_location = Path(SPECPATH).resolve()
project_root = (
    _spec_location.parent
    if (_spec_location / "assetgen.spec").is_file()
    else _spec_location
)

# `dist/` is reserved for the standalone release artifact. This one-folder
# bundle is only for the local packaged test gate and must build under build/.
_distpath = Path(DISTPATH).resolve()
_repo_dist = (project_root / "dist").resolve()
if _distpath == _repo_dist or _repo_dist in _distpath.parents:
    raise SystemExit(
        "packaging/assetgen.spec builds the local packaged-gate bundle and "
        "must not write into dist/; pass --distpath build/packaged-gate/dist"
    )

# Public format specification copied into the bundle for copyable format help.
datas = [(str(project_root / "docs" / "project-format.md"), "docs")]

# Keyring performs backend discovery through entry points; collect every
# backend module explicitly (the bundled PyInstaller hook also copies metadata)
# and keep Pillow's codecs and Qt bindings discoverable.
hiddenimports = [
    "keyring",
    "keyring.backends",
    "PIL.Image",
    "PIL.ImageFile",
    "PIL.PngImagePlugin",
    "PIL.JpegImagePlugin",
    "PIL.WebPImagePlugin",
    "platformdirs",
    "assetgen.acceptance",
    "assetgen.cli",
]
hiddenimports += collect_submodules("keyring.backends")

a = Analysis(
    [str(project_root / "src" / "assetgen" / "cli.py")],
    pathex=[str(project_root / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tests",
        "pytest",
        "pytestqt",
        "_pytest",
        "tkinter",
        "IPython",
        "matplotlib",
        "PyQt5",
        "PyQt6",
        "PySide2",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="assetgen",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="assetgen",
)

# The source-tree format-help lookup resolves four parents above
# assetgen/ui/inventory/raw_editor.py, which is the one-folder bundle root in
# a frozen run.  Keep the data in _internal/docs/ (declared above) and also
# expose the same file at the bundle root so copyable format help uses the
# full bundled specification rather than the concise fallback.
import shutil as _shutil

_bundle_docs = Path(DISTPATH) / "assetgen" / "docs"
_bundle_docs.mkdir(parents=True, exist_ok=True)
_shutil.copy2(
    project_root / "docs" / "project-format.md",
    _bundle_docs / "project-format.md",
)
