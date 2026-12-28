"""Every text colour of the dashboard is readable on every surface it can stand
on: at least 4.5:1, the WCAG AA minimum for text of this size. The ratio is
computed from the colour values in static/index.html."""
import re
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parent.parent / "claude_unlimited" / "static" / "index.html"
SURFACES = ["bg", "bg-rail", "bg-panel", "bg-panel-alt", "bg-field"]
ACCENTS = ["accent", "warn", "good", "bad", "codex", "grok", "gemini"]


def _colour(value):
    """(red, green, blue, alpha) of "#RRGGBB" or "rgba(...)"."""
    if value.startswith("#"):
        return [int(value[i:i + 2], 16) for i in (1, 3, 5)] + [1]
    return [float(n) for n in re.findall(r"[\d.]+", value)]


def _over(top, base):
    return [t * top[3] + b * (1 - top[3]) for t, b in zip(top[:3], base)]


def _luminance(rgb):
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (v / 255 for v in rgb)]
    return sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def _ratio(ink, surface):
    low, high = sorted([_luminance(ink[:3]), _luminance(surface[:3])])
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("theme", [":root {", "html.light-theme, .app.light-theme {"], ids=["dark", "light"])
def test_text_colours_are_readable_on_every_surface(theme):
    block = PAGE.read_text(encoding="utf-8").split(theme, 1)[1].split("}", 1)[0]
    colours = {name: _colour(value) for name, value in re.findall(r"--([\w-]+): (#\w{6}|rgba\([^)]*\))", block)}

    ratios = {("accent-ink", "accent"): _ratio(colours["accent-ink"], colours["accent"])}
    for surface in SURFACES:
        for ink in ["text", "text-dim", "text-faint", *ACCENTS]:
            ratios[ink, surface] = _ratio(colours[ink], colours[surface])
        for ink in ACCENTS:   # a badge or a chosen item: the colour on its own tint
            ratios[ink, f"{ink}-soft on {surface}"] = _ratio(colours[ink], _over(colours[f"{ink}-soft"], colours[surface]))
    assert {pair: round(ratio, 2) for pair, ratio in ratios.items() if ratio < 4.5} == {}
