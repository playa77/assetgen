# -*- mode: python ; coding: utf-8 -*-
"""Standalone single-file PyInstaller executable for AssetGen (Linux x86_64).

Build with:

    .venv/bin/python -m PyInstaller --clean --noconfirm \
        --distpath dist/standalone --workpath build/standalone \
        packaging/assetgen-standalone.spec

Output: ``dist/standalone/assetgen`` — a single self-contained executable that
extracts its runtime to a temporary directory and runs the desktop shell/CLI
without Python installed.  Release policy requires building and publishing this
standalone executable on every release (see AGENTS.md).
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

_spec_location = Path(SPECPATH).resolve()
project_root = (
    _spec_location.parent
    if (_spec_location / "assetgen.spec").is_file()
    else _spec_location
)

# Public format specification copied into the runtime bundle for copyable
# format help (available in the PyInstaller extraction directory as _MEIPASS).
datas = [(str(project_root / "docs" / "project-format.md"), "docs")]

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
    a.binaries,
    a.datas,
    [],
    name="assetgen",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
