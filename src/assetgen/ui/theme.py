"""Approved AssetGen palette tokens and Qt theme application.

Tokens are concrete six-digit hex values split into two complete themes:

* ``light`` — warm-neutral white and stone surfaces with charcoal text.
* ``dark`` — neutral charcoal surfaces (not blue-black) with off-white text.

Both themes use a muted sage accent for selection and primary actions, amber
for warnings, and red for destructive/error states.  Later workspace modules
must look tokens up through :data:`PALETTES` or :meth:`ThemeManager.tokens`
rather than hard-coding colors, so both themes stay consistent.

Token contract (all themes define every key):

``surface``        application/window background
``surface_alt``    secondary surfaces, buttons, inactive/disabled fills
``surface_raised`` inputs, lists, cards and content panes
``border``         control borders and separators
``text``           primary body text
``text_muted``     secondary text and disabled labels
``accent``         muted sage primary action / selection accent fill
``accent_hover``   hover fill for primary actions
``on_accent``      text/icon color on accent fills
``selection``      selection-row background
``on_selection``   text on selection rows
``focus``          keyboard focus indicator
``warning``        warning/notice fill or text
``on_warning``     text on warning fill
``danger``         destructive/error fill or text
``on_danger``      text on danger fill
``success``        success status text/indicator
"""

from __future__ import annotations

from collections.abc import Mapping
from string import Template

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

LIGHT_THEME: dict[str, str] = {
    "surface": "#F6F3EE",
    "surface_alt": "#EAE5DC",
    "surface_raised": "#FFFDF9",
    "border": "#8A8175",
    "text": "#24211D",
    "text_muted": "#5E584F",
    "accent": "#4F6B54",
    "accent_hover": "#435B47",
    "on_accent": "#FFFFFF",
    "selection": "#D7E2D3",
    "on_selection": "#24211D",
    "focus": "#6E8B72",
    "warning": "#8A5A00",
    "on_warning": "#FFFFFF",
    "danger": "#B3261E",
    "on_danger": "#FFFFFF",
    "success": "#4F6B54",
}

DARK_THEME: dict[str, str] = {
    "surface": "#1F1F1D",
    "surface_alt": "#2A2926",
    "surface_raised": "#31302C",
    "border": "#77736A",
    "text": "#F1EDE6",
    "text_muted": "#BEB7AA",
    "accent": "#9DB49D",
    "accent_hover": "#B0C5B0",
    "on_accent": "#162018",
    "selection": "#3A4A3C",
    "on_selection": "#F1EDE6",
    "focus": "#B0C5B0",
    "warning": "#E0A45C",
    "on_warning": "#1F1F1D",
    "danger": "#F08A80",
    "on_danger": "#1F1F1D",
    "success": "#9DB49D",
}

PALETTES: dict[str, dict[str, str]] = {
    "light": LIGHT_THEME,
    "dark": DARK_THEME,
}
# Convenient alias for consumers that treat the two approved themes as a map.
THEMES = PALETTES

_STYLESHEET = Template(
    """
QMainWindow, QDialog {
    background-color: $surface;
    color: $text;
}
QLabel {
    color: $text;
    background: transparent;
}
QPushButton {
    background-color: $surface_alt;
    color: $text;
    border: 1px solid $border;
    border-radius: 4px;
    padding: 6px 12px;
    min-height: 24px;
}
QPushButton:focus {
    border: 1px solid $focus;
}
QPushButton[danger="true"] {
    background-color: $surface_alt;
    color: $danger;
    border: 1px solid $danger;
}
QPushButton[danger="true"]:hover {
    background-color: $danger;
    color: $on_danger;
}
QPushButton[danger="true"]:disabled {
    background-color: $surface_alt;
    color: $text_muted;
    border-color: $border;
}
QPushButton:hover {
    background-color: $selection;
    color: $on_selection;
}
QPushButton:checked {
    background-color: $selection;
    color: $on_selection;
    border: 1px solid $accent;
}
QPushButton:disabled {
    color: $text_muted;
    background-color: $surface_alt;
    border-color: $border;
}
QPushButton[primary="true"] {
    background-color: $accent;
    color: $on_accent;
    border: 1px solid $accent;
    font-weight: 600;
}
QPushButton[primary="true"]:hover {
    background-color: $accent_hover;
    color: $on_accent;
}
QPushButton[primary="true"]:disabled {
    background-color: $surface_alt;
    color: $text_muted;
    border-color: $border;
}
QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QListWidget,
QListView, QTreeView, QTableView, QTableWidget {
    background-color: $surface_raised;
    color: $text;
    border: 1px solid $border;
    border-radius: 3px;
    padding: 4px;
    selection-background-color: $selection;
    selection-color: $on_selection;
}
QLineEdit:disabled, QComboBox:disabled {
    background-color: $surface_alt;
    color: $text_muted;
}
QListWidget::item:selected, QListView::item:selected,
QTreeView::item:selected, QTableView::item:selected {
    background-color: $selection;
    color: $on_selection;
}
QHeaderView::section {
    background-color: $surface_alt;
    color: $text;
    border: 1px solid $border;
    padding: 4px;
}
QGroupBox {
    border: 1px solid $border;
    border-radius: 4px;
    margin-top: 12px;
    padding-top: 10px;
    color: $text;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 8px;
    padding: 0 4px;
}
QCheckBox {
    color: $text;
    spacing: 6px;
}
QLabel#readOnlyBanner {
    background-color: $warning;
    color: $on_warning;
    border-radius: 4px;
    padding: 8px;
}
QStatusBar {
    background-color: $surface_alt;
    color: $text;
}
QToolBar {
    background-color: $surface_alt;
    color: $text;
    border: none;
    border-bottom: 1px solid $border;
    spacing: 4px;
    padding: 2px 4px;
}
QToolBar::separator {
    background-color: $border;
    width: 1px;
    margin: 4px 4px;
}
QToolButton {
    background-color: transparent;
    color: $text;
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 4px 8px;
}
QToolButton:hover {
    background-color: $selection;
    color: $on_selection;
}
QToolButton:pressed {
    background-color: $accent;
    color: $on_accent;
}
QToolButton:disabled {
    background-color: transparent;
    color: $text_muted;
}
QToolButton:focus {
    border: 1px solid $focus;
}
QLabel[badge="approved"] {
    background-color: $accent;
    color: $on_accent;
    border-radius: 9px;
    padding: 2px 8px;
    font-weight: 600;
}
QLabel[badge="pending"] {
    background-color: $surface_alt;
    color: $text;
    border: 1px solid $border;
    border-radius: 9px;
    padding: 2px 8px;
    font-weight: 600;
}
QLabel[muted="true"], QLabel#viewerSummaryLabel,
QLabel#candidateHintLabel, QLabel#candidateCountLabel {
    color: $text_muted;
}
QWidget#detailsActionBar {
    background-color: $surface;
    border-top: 1px solid $border;
}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus {
    border: 2px solid $focus;
}
QMenu {
    background-color: $surface_raised;
    color: $text;
    border: 1px solid $border;
}
QMenu::item {
    padding: 4px 16px;
}
QMenu::item:selected {
    background-color: $selection;
    color: $on_selection;
}
QMenu::item:disabled {
    color: $text_muted;
}
QPushButton#viewerFitButton, QPushButton#viewerActualSizeButton,
QPushButton#viewerZoomInButton, QPushButton#viewerZoomOutButton,
QPushButton#viewerFullscreenButton, QPushButton#viewerOpenExternallyButton,
QPushButton#viewerDetailsButton, QPushButton#viewerPreviousImageButton,
QPushButton#viewerNextImageButton {
    padding: 0px 8px;
    min-height: 26px;
}
QComboBox#viewerBackgroundSelector {
    padding: 0px 6px;
    min-height: 26px;
}
"""
)


class ThemeManager:
    """Create and apply the approved light/dark Qt palettes.

    ``apply(mode)`` accepts ``"system"``, ``"light"``, or ``"dark"``.  It sets
    the QApplication palette, a token-derived style sheet, and application
    properties ``assetgen_theme_mode`` and ``assetgen_theme_resolved``.
    """

    MODES: tuple[str, ...] = ("system", "light", "dark")
    DEFAULT_MODE = "system"
    THEMES = PALETTES

    _mode: str = "system"
    _resolved: str = "light"

    @classmethod
    def validate_mode(cls, mode: str) -> str:
        if not isinstance(mode, str) or mode not in cls.MODES:
            raise ValueError(
                f"theme mode must be one of {', '.join(cls.MODES)}; got {mode!r}"
            )
        return mode

    @classmethod
    def resolve_mode(cls, mode: str) -> str:
        validated = cls.validate_mode(mode)
        if validated != "system":
            return validated
        app = QGuiApplication.instance()
        if app is not None:
            try:
                hints = app.styleHints()
                if hasattr(hints, "colorScheme"):
                    scheme = hints.colorScheme()
                    if scheme == Qt.ColorScheme.Dark:
                        return "dark"
            except Exception:
                pass
        return "light"

    @classmethod
    def tokens(cls, mode: str | None = None) -> dict[str, str]:
        """Return a copy of the palette tokens for ``mode``.

        With ``mode=None`` the currently resolved theme is returned.  Passing
        ``"system"`` resolves to the active light or dark theme.
        """

        if mode is None:
            resolved = cls.current_resolved_mode()
        else:
            resolved = cls.resolve_mode(mode)
        return dict(PALETTES[resolved])

    @classmethod
    def palette(cls, mode: str) -> QPalette:
        tokens = cls.tokens(mode)
        palette = QPalette()
        role_map = (
            (QPalette.ColorRole.Window, "surface"),
            (QPalette.ColorRole.WindowText, "text"),
            (QPalette.ColorRole.Base, "surface_raised"),
            (QPalette.ColorRole.AlternateBase, "surface_alt"),
            (QPalette.ColorRole.Text, "text"),
            (QPalette.ColorRole.Button, "surface_alt"),
            (QPalette.ColorRole.ButtonText, "text"),
            (QPalette.ColorRole.BrightText, "on_accent"),
            (QPalette.ColorRole.Highlight, "accent"),
            (QPalette.ColorRole.HighlightedText, "on_accent"),
            (QPalette.ColorRole.ToolTipBase, "surface_raised"),
            (QPalette.ColorRole.ToolTipText, "text"),
            (QPalette.ColorRole.PlaceholderText, "text_muted"),
            (QPalette.ColorRole.Link, "accent"),
            (QPalette.ColorRole.LinkVisited, "accent_hover"),
            (QPalette.ColorRole.Light, "surface_raised"),
            (QPalette.ColorRole.Midlight, "surface_alt"),
            (QPalette.ColorRole.Mid, "border"),
            (QPalette.ColorRole.Dark, "border"),
            (QPalette.ColorRole.Shadow, "border"),
        )
        for role, token in role_map:
            palette.setColor(role, QColor(tokens[token]))
        for role, token in (
            (QPalette.ColorRole.Window, "surface_alt"),
            (QPalette.ColorRole.WindowText, "text_muted"),
            (QPalette.ColorRole.Base, "surface_alt"),
            (QPalette.ColorRole.AlternateBase, "surface_alt"),
            (QPalette.ColorRole.Text, "text_muted"),
            (QPalette.ColorRole.Button, "surface_alt"),
            (QPalette.ColorRole.ButtonText, "text_muted"),
            (QPalette.ColorRole.Highlight, "selection"),
            (QPalette.ColorRole.HighlightedText, "on_selection"),
            (QPalette.ColorRole.ToolTipBase, "surface_alt"),
            (QPalette.ColorRole.ToolTipText, "text_muted"),
            (QPalette.ColorRole.PlaceholderText, "text_muted"),
            (QPalette.ColorRole.Link, "text_muted"),
        ):
            palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(tokens[token]))
        return palette

    @classmethod
    def stylesheet(cls, mode: str) -> str:
        tokens = cls.tokens(mode)
        return _STYLESHEET.substitute(tokens)

    @classmethod
    def apply(cls, mode: str) -> dict[str, str]:
        validated = cls.validate_mode(mode)
        app = QApplication.instance()
        if app is None:
            raise RuntimeError("ThemeManager.apply requires a QApplication")
        resolved = cls.resolve_mode(validated)
        tokens = dict(PALETTES[resolved])
        app.setPalette(cls.palette(resolved))
        stylesheet = _STYLESHEET.substitute(tokens)
        if isinstance(app, QApplication) and app.styleSheet() != stylesheet:
            app.setStyleSheet(stylesheet)
        app.setProperty("assetgen_theme_mode", validated)
        app.setProperty("assetgen_theme_resolved", resolved)
        cls._mode = validated
        cls._resolved = resolved
        return tokens

    @classmethod
    def current_mode(cls) -> str:
        app = QApplication.instance()
        if app is not None:
            value = app.property("assetgen_theme_mode")
            if isinstance(value, str) and value in cls.MODES:
                return value
        return cls._mode

    @classmethod
    def current_resolved_mode(cls) -> str:
        app = QApplication.instance()
        if app is not None:
            value = app.property("assetgen_theme_resolved")
            if value in ("light", "dark"):
                return value
        mode = cls.current_mode()
        return "light" if mode == "system" else mode

    @classmethod
    def current_tokens(cls) -> dict[str, str]:
        return cls.tokens()
