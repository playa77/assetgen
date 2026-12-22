"""Tests for the approved AssetGen light and dark themes."""

from __future__ import annotations

import re

import pytest
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QWidget

from assetgen.ui.theme import (
    DARK_THEME,
    LIGHT_THEME,
    ThemeManager,
)

_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_REQUIRED_TOKENS = frozenset(
    {
        "surface",
        "surface_alt",
        "surface_raised",
        "border",
        "text",
        "text_muted",
        "accent",
        "accent_hover",
        "on_accent",
        "selection",
        "on_selection",
        "focus",
        "warning",
        "on_warning",
        "danger",
        "on_danger",
        "success",
    }
)


def _relative_luminance(hex_color: str) -> float:
    value = hex_color.lstrip("#")
    channels = [int(value[index : index + 2], 16) / 255 for index in (0, 2, 4)]

    def linear(channel: float) -> float:
        if channel <= 0.04045:
            return channel / 12.92
        return ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(channel) for channel in channels)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(foreground: str, background: str) -> float:
    first = _relative_luminance(foreground)
    second = _relative_luminance(background)
    lighter = max(first, second)
    darker = min(first, second)
    return (lighter + 0.05) / (darker + 0.05)


def _rgb(hex_color: str) -> tuple[int, int, int]:
    value = hex_color.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


def test_light_and_dark_palettes_define_stone_charcoal_and_sage_tokens():
    for name, palette in (("light", LIGHT_THEME), ("dark", DARK_THEME)):
        assert _REQUIRED_TOKENS <= set(palette), name
        for token, value in palette.items():
            assert _HEX_RE.match(value), (name, token, value)
            red, green, blue = _rgb(value)
            # No approved theme token may be blue-dominant.
            assert blue <= max(red, green), (name, token, value)
        accent_red, accent_green, accent_blue = _rgb(palette["accent"])
        # Muted sage: green is the dominant channel and is not saturated neon.
        assert accent_green > accent_red and accent_green > accent_blue, name
        assert accent_green - max(accent_red, accent_blue) <= 60, name

    light_red, light_green, light_blue = _rgb(LIGHT_THEME["surface"])
    assert light_red >= light_green >= light_blue
    assert _relative_luminance(LIGHT_THEME["surface"]) > 0.8
    dark_red, dark_green, dark_blue = _rgb(DARK_THEME["surface"])
    assert dark_blue <= max(dark_red, dark_green)
    assert _relative_luminance(DARK_THEME["surface"]) < 0.08


def test_palette_contrast_meets_wcag_aa_for_text_and_primary_actions():
    for name, palette in (("light", LIGHT_THEME), ("dark", DARK_THEME)):
        for background in ("surface", "surface_alt", "surface_raised"):
            assert _contrast(palette["text"], palette[background]) >= 4.5, (
                name,
                "text",
                background,
            )
            assert _contrast(palette["text_muted"], palette[background]) >= 4.5, (
                name,
                "text_muted",
                background,
            )
        assert _contrast(palette["on_accent"], palette["accent"]) >= 4.5, name
        assert _contrast(palette["on_accent"], palette["accent_hover"]) >= 4.5, name
        assert _contrast(palette["accent"], palette["surface"]) >= 3.0, name
        assert _contrast(palette["accent"], palette["surface_raised"]) >= 3.0, name
        assert _contrast(palette["on_selection"], palette["selection"]) >= 4.5, name
        assert _contrast(palette["warning"], palette["surface"]) >= 4.5, name
        assert _contrast(palette["on_warning"], palette["warning"]) >= 4.5, name
        assert _contrast(palette["danger"], palette["surface"]) >= 4.5, name
        assert _contrast(palette["on_danger"], palette["danger"]) >= 4.5, name
        assert _contrast(palette["border"], palette["surface"]) >= 3.0, name
        assert _contrast(palette["focus"], palette["surface"]) >= 3.0, name


def test_theme_manager_applies_light_and_dark_palettes(qapp):
    ThemeManager.apply("light")
    light_palette = qapp.palette()
    assert ThemeManager.current_mode() == "light"
    assert ThemeManager.current_resolved_mode() == "light"
    assert ThemeManager.tokens("light") == LIGHT_THEME
    assert ThemeManager.tokens() == LIGHT_THEME
    assert light_palette.color(QPalette.ColorRole.Window).name().lower() == (
        LIGHT_THEME["surface"].lower()
    )
    assert light_palette.color(QPalette.ColorRole.WindowText).name().lower() == (
        LIGHT_THEME["text"].lower()
    )
    assert light_palette.color(QPalette.ColorRole.Base).name().lower() == (
        LIGHT_THEME["surface_raised"].lower()
    )
    assert light_palette.color(QPalette.ColorRole.Highlight).name().lower() == (
        LIGHT_THEME["accent"].lower()
    )
    light_stylesheet = qapp.styleSheet()
    assert LIGHT_THEME["accent"].lower() in light_stylesheet.lower()
    assert QWidget().palette().color(QPalette.ColorRole.Window).name().lower() == (
        LIGHT_THEME["surface"].lower()
    )

    ThemeManager.apply("dark")
    dark_palette = qapp.palette()
    assert ThemeManager.current_mode() == "dark"
    assert ThemeManager.current_resolved_mode() == "dark"
    assert ThemeManager.tokens() == DARK_THEME
    assert dark_palette.color(QPalette.ColorRole.Window).name().lower() == (
        DARK_THEME["surface"].lower()
    )
    assert dark_palette.color(QPalette.ColorRole.WindowText).name().lower() == (
        DARK_THEME["text"].lower()
    )
    assert dark_palette.color(QPalette.ColorRole.Highlight).name().lower() == (
        DARK_THEME["accent"].lower()
    )
    assert dark_palette.color(QPalette.ColorRole.HighlightedText).name().lower() == (
        DARK_THEME["on_accent"].lower()
    )
    assert dark_palette.color(QPalette.ColorRole.Window) != light_palette.color(
        QPalette.ColorRole.Window
    )
    assert qapp.styleSheet() != light_stylesheet
    assert DARK_THEME["accent"].lower() in qapp.styleSheet().lower()
    assert qapp.property("assetgen_theme_mode") == "dark"
    assert qapp.property("assetgen_theme_resolved") == "dark"
    dark_widget = QWidget()
    assert dark_widget.palette().color(QPalette.ColorRole.Window).name().lower() == (
        DARK_THEME["surface"].lower()
    )


def test_theme_manager_apply_system_and_rejects_unknown_modes(qapp):
    ThemeManager.apply("system")
    mode = ThemeManager.current_mode()
    resolved = ThemeManager.current_resolved_mode()
    assert mode == "system"
    assert resolved in {"light", "dark"}
    assert ThemeManager.tokens() == (
        LIGHT_THEME if resolved == "light" else DARK_THEME
    )
    assert qapp.property("assetgen_theme_mode") == "system"
    assert qapp.property("assetgen_theme_resolved") == resolved

    ThemeManager.apply("dark")
    before = qapp.palette().color(QPalette.ColorRole.Window)
    with pytest.raises(ValueError):
        ThemeManager.apply("blue")
    assert ThemeManager.current_mode() == "dark"
    assert qapp.palette().color(QPalette.ColorRole.Window) == before


def test_theme_manager_palette_uses_theme_tokens(qapp):
    palette = ThemeManager.palette("dark")
    assert palette.color(QPalette.ColorRole.Window).name().lower() == (
        DARK_THEME["surface"].lower()
    )
    assert palette.color(QPalette.ColorRole.Text).name().lower() == (
        DARK_THEME["text"].lower()
    )
    assert palette.color(QPalette.ColorRole.Button).name().lower() == (
        DARK_THEME["surface_alt"].lower()
    )
    assert palette.color(QPalette.ColorRole.Highlight).name().lower() == (
        DARK_THEME["accent"].lower()
    )
    assert QColor(DARK_THEME["surface"]).isValid()


def test_stylesheet_defines_badges_toolbar_and_action_footer_states(qapp):
    ThemeManager.apply("light")
    light_stylesheet = qapp.styleSheet()
    assert 'QLabel[badge="approved"]' in light_stylesheet
    assert 'QLabel[badge="pending"]' in light_stylesheet
    assert 'QPushButton[danger="true"]' in light_stylesheet
    assert "detailsActionBar" in light_stylesheet
    assert "QToolBar" in light_stylesheet
    assert LIGHT_THEME["accent"].lower() in light_stylesheet.lower()

    ThemeManager.apply("dark")
    dark_stylesheet = qapp.styleSheet()
    assert 'QLabel[badge="approved"]' in dark_stylesheet
    assert "detailsActionBar" in dark_stylesheet
    assert "QToolBar" in dark_stylesheet
    assert dark_stylesheet != light_stylesheet
    assert DARK_THEME["accent"].lower() in dark_stylesheet.lower()
    ThemeManager.apply("system")
