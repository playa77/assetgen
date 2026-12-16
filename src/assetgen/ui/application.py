"""Qt application bootstrap, GUI launch, and isolated smoke test."""

from __future__ import annotations

import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

from assetgen.domain.errors import IntegrityError
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.ui.launcher import ProjectLauncher
from assetgen.ui.theme import ThemeManager


def create_application(argv: Sequence[str] | None = None) -> QApplication:
    """Return the single QApplication, creating it when necessary."""

    existing = QApplication.instance()
    if existing is not None:
        app = existing
    else:
        arguments = list(argv) if argv is not None else list(sys.argv)
        if not arguments:
            arguments = ["assetgen"]
        app = QApplication(arguments)
        try:
            app.setStyle("Fusion")
        except Exception:
            # A platform style may be fixed by the environment; the theme
            # palette and stylesheet still apply.
            pass
    app.setApplicationName("AssetGen")
    app.setApplicationDisplayName("AssetGen")
    app.setOrganizationName("AssetGen")
    app.setProperty("assetgen_application", True)
    return app


def run_smoke_test(argv: Sequence[str] | None = None) -> int:
    """Create the shell with isolated temporary settings and exit without a project.

    No persistent user settings, OS keyring, project directory, network
    connection, or real provider is touched or created.
    """

    existing = QApplication.instance()
    previous_quit = existing.quitOnLastWindowClosed() if existing is not None else None
    previous_palette = QPalette(existing.palette()) if existing is not None else None
    previous_stylesheet = existing.styleSheet() if existing is not None else None
    previous_mode = (
        existing.property("assetgen_theme_mode") if existing is not None else None
    )
    previous_resolved = (
        existing.property("assetgen_theme_resolved") if existing is not None else None
    )
    app = create_application(
        list(argv) if argv is not None else ["assetgen", "--smoke-test"]
    )
    app.setQuitOnLastWindowClosed(False)
    window = None
    try:
        with tempfile.TemporaryDirectory(prefix="assetgen-smoke-") as directory:
            settings = AppSettings(Path(directory) / "settings.json")
            credentials = CredentialService(env={}, keyring_backend=None)
            app.processEvents()
            launcher = ProjectLauncher(settings, credentials=credentials)
            window = launcher.window
            launcher.show()
            app.processEvents()
            app.processEvents()
            if launcher.store is not None:
                raise RuntimeError("smoke test must not open a project")
            window.close()
            app.processEvents()
            window.deleteLater()
            app.processEvents()
            window = None
        return 0
    finally:
        if window is not None:
            try:
                window.close()
            except Exception:
                pass
        if existing is not None:
            app.setQuitOnLastWindowClosed(bool(previous_quit))
            if previous_palette is not None:
                app.setPalette(previous_palette)
            if previous_stylesheet is not None:
                app.setStyleSheet(previous_stylesheet)
            app.setProperty("assetgen_theme_mode", previous_mode)
            app.setProperty("assetgen_theme_resolved", previous_resolved)
            ThemeManager._mode = (
                previous_mode
                if isinstance(previous_mode, str)
                else "system"
            )
            ThemeManager._resolved = (
                previous_resolved
                if isinstance(previous_resolved, str)
                else "light"
            )


def launch_gui(
    argv: Sequence[str] | None = None,
    *,
    settings_path: Path | str | None = None,
) -> int:
    """Launch the interactive AssetGen desktop shell."""

    app = create_application(argv)
    path = (
        Path(settings_path)
        if settings_path is not None
        else AppSettings.default_path()
    )
    try:
        settings = AppSettings.load(path)
    except IntegrityError as exc:
        print(f"error: cannot load application settings: {exc}", file=sys.stderr)
        return 2
    credentials = CredentialService()
    launcher = ProjectLauncher(settings, credentials=credentials)
    launcher.show()
    return int(app.exec())
