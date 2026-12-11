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

The anchor colour (headers, the top bar, the sign-in background) is used
verbatim instead: it is a ground, not a family of shades. What has to hold
there is the text on it, so `anchor_tokens` picks the ink — white or the stock
dark ink, else pure black or white — that reaches WCAG AA (4.5:1) on it, plus
a softer secondary ink that still does.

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



# --------------------------------------------------------------------------- #
# Anchor colour
# --------------------------------------------------------------------------- #

#: WCAG 2.x AA for normal-size text.
AA_TEXT = 4.5
_WHITE: RGB = (255, 255, 255)
_BLACK: RGB = (0, 0, 0)
#: The stock dark ink (gray-900): the ink the UI already uses on light grounds.
_STOCK_DARK_INK: RGB = (17, 24, 39)
#: How far the secondary ink is blended toward the ground, at most.
_MUTED_MAX_BLEND = 0.3


def _channels(rgb: RGB) -> str:
    return f"{rgb[0]} {rgb[1]} {rgb[2]}"


def _ink_for(bg: RGB) -> RGB:
    """White or the stock dark ink, whichever contrasts more with `bg`. A
    mid-luminance ground can leave both under AA; pure black or white, the
    stronger of the two, always reaches at least ~4.58:1, so it is the
    fallback."""
    best = max((_WHITE, _STOCK_DARK_INK), key=lambda ink: contrast(ink, bg))
    if contrast(best, bg) >= AA_TEXT:
        return best
    return max((_WHITE, _BLACK), key=lambda ink: contrast(ink, bg))


def _blend(a: RGB, b: RGB, t: float) -> RGB:
    return tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))  # type: ignore[return-value]


def _muted_ink(ink: RGB, bg: RGB) -> RGB:
    """The ink blended toward the ground as far as AA still holds, capped at
    `_MUTED_MAX_BLEND`; equal to the ink when there is no headroom."""
    best = ink
    for i in range(1, int(_MUTED_MAX_BLEND * 100) + 1):
        candidate = _blend(ink, bg, i / 100)
        if contrast(candidate, bg) < AA_TEXT:
            break
        best = candidate
    return best


def anchor_tokens(color: str) -> Dict[str, object]:
    """`{"bg", "ink", "ink_muted"}` as space-separated channels (the CSS
    `rgb(var(--x) / <alpha>)` form), the two contrast ratios, and whether the
    ink is light (the UI then shows the logo made for dark backgrounds)."""
    bg = hex_to_rgb(color)
    ink = _ink_for(bg)
    muted = _muted_ink(ink, bg)
    return {
        "bg": _channels(bg),
        "ink": _channels(ink),
        "ink_muted": _channels(muted),
        "contrast": round(contrast(ink, bg), 2),
        "muted_contrast": round(contrast(muted, bg), 2),
        "ink_is_light": relative_luminance(ink) > relative_luminance(bg),
    }
