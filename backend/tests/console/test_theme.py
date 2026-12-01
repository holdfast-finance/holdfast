"""Holdfast Signal on the design-system neutrals stays readable."""

from __future__ import annotations

from tests.console._textual import require_textual

require_textual()

from app.console.theme import DARK, LIGHT, Palette  # noqa: E402


def _channel(value: int) -> float:
    scaled = value / 255
    if scaled <= 0.04045:
        return scaled / 12.92
    return ((scaled + 0.055) / 1.055) ** 2.4


def _contrast(left: str, right: str) -> float:
    def luminance(color: str) -> float:
        red = int(color[1:3], 16)
        green = int(color[3:5], 16)
        blue = int(color[5:7], 16)
        return 0.2126 * _channel(red) + 0.7152 * _channel(green) + 0.0722 * _channel(blue)

    hi = max(luminance(left), luminance(right))
    lo = min(luminance(left), luminance(right))
    return (hi + 0.05) / (lo + 0.05)


def test_accent_is_holdfast_signal() -> None:
    assert DARK.primary == "#3DF5C8"
    assert LIGHT.primary == "#09745D"
    assert DARK.name == "holdfast-dark"
    assert LIGHT.name == "holdfast-light"
    assert Palette.from_theme(DARK).accent == DARK.primary
    assert Palette.from_theme(LIGHT).dark is False


def test_text_and_marks_clear_the_contrast_bar() -> None:
    for theme in (DARK, LIGHT):
        background = theme.background
        assert isinstance(background, str)
        for color in (theme.foreground, theme.secondary, theme.primary):
            assert isinstance(color, str)
            assert _contrast(color, background) >= 4.5
        for color in (theme.success, theme.warning, theme.error):
            assert isinstance(color, str)
            assert _contrast(color, background) >= 3.0
