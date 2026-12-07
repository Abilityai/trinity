"""Accent scale derivation for instance branding (BRANDING-001).

An operator picks one colour. The UI needs eleven (`action-primary-50 … 950`),
and the design system's contrast rules are written against the stock palette:
white ink on 600, link text at 700 on white and at 400 on the dark ground, and
so on (`docs/memory/design-system-contract.md`).

WCAG contrast is a function of relative luminance only. So each step here is
the colour with the operator's hue and saturation whose luminance matches the
stock step's luminance. Every pairing the design system already checks keeps
its stock ratio, up to 8-bit rounding, whatever colour is picked. The price is
that the picked swatch itself is not used verbatim: `closest_step` reports
where it would sit.

Pure stdlib, no I/O.
"""
from __future__ import annotations

import colorsys
from typing import Dict, Tuple

RGB = Tuple[int, int, int]

#: Tailwind's `indigo`, the stock `action-primary` family (tailwind.config.js).
STOCK_SCALE: Dict[str, str] = {
    "50": "#eef2ff", "100": "#e0e7ff", "200": "#c7d2fe", "300": "#a5b4fc",
    "400": "#818cf8", "500": "#6366f1", "600": "#4f46e5", "700": "#4338ca",
    "800": "#3730a3", "900": "#312e81", "950": "#1e1b4b",
}


def hex_to_rgb(value: str) -> RGB:
    v = value.lstrip("#")
    return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)


def _linear(channel: float) -> float:
    c = channel / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def relative_luminance(rgb: Tuple[float, float, float]) -> float:
    r, g, b = (_linear(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    la, lb = relative_luminance(a), relative_luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _hls_rgb(h: float, l: float, s: float) -> Tuple[float, float, float]:
    r, g, b = colorsys.hls_to_rgb(h, l, s)
    return r * 255.0, g * 255.0, b * 255.0


def _at_luminance(h: float, s: float, target: float) -> RGB:
    """The colour of hue `h` and HSL saturation `s` at luminance `target`.

    For fixed hue and saturation every RGB channel is non-decreasing in HSL
    lightness, so luminance is monotonic in it and a bisection converges.
    The final rounding step picks whichever neighbour lands closest.
    """
    lo, hi = 0.0, 1.0
    for _ in range(40):
        mid = (lo + hi) / 2
        if relative_luminance(_hls_rgb(h, mid, s)) < target:
            lo = mid
        else:
            hi = mid
    r, g, b = _hls_rgb(h, (lo + hi) / 2, s)
    return int(round(r)), int(round(g)), int(round(b))


def derive_scale(color: str) -> Dict[str, str]:
    """`{"50": "r g b", …, "950": "r g b"}` — space-separated channels, the
    form a CSS `rgb(var(--x) / <alpha>)` token consumes."""
    r, g, b = hex_to_rgb(color)
    h, _l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    out: Dict[str, str] = {}
    for step, stock in STOCK_SCALE.items():
        rr, gg, bb = _at_luminance(h, s, relative_luminance(hex_to_rgb(stock)))
        out[step] = f"{rr} {gg} {bb}"
    return out


def closest_step(color: str) -> str:
    """The stock step whose luminance is nearest the picked colour's."""
    target = relative_luminance(hex_to_rgb(color))
    return min(STOCK_SCALE, key=lambda k: abs(relative_luminance(hex_to_rgb(STOCK_SCALE[k])) - target))
