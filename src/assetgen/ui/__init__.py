"""Qt user-interface package for AssetGen.

Only modules below ``assetgen.ui`` may import Qt.  Core modules stay
Qt-independent so their behavior can be tested and packaged separately.

Public UI entry points are available lazily from this package as well as
from their focused modules (``application``, ``main_window``, ``launcher``,
``theme``, ``workers``, and ``controllers``).
"""

from __future__ import annotations

from importlib import import_module

__all__ = [
    "MainWindow",
    "JobController",
    "JobId",
    "ProjectLauncher",
    "ThemeManager",
    "create_application",
]

_EXPORTS = {
    "MainWindow": ("assetgen.ui.main_window", "MainWindow"),
    "JobController": ("assetgen.ui.workers", "JobController"),
    "JobId": ("assetgen.ui.workers", "JobId"),
    "ProjectLauncher": ("assetgen.ui.launcher", "ProjectLauncher"),
    "ThemeManager": ("assetgen.ui.theme", "ThemeManager"),
    "create_application": ("assetgen.ui.application", "create_application"),
}


def __getattr__(name: str):
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    module = import_module(module_name)
    return getattr(module, attribute)
