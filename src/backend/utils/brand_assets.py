"""Validation for uploaded / declared branding assets (BRANDING-001).

One function, `validate_asset(slot, data)`, answers the served content type or
raises `ValueError` naming the rule. It is applied on upload AND again on every
read, so a file changed on disk behind the API is never served unchecked.

* **Raster** — decoded with Pillow; the format must be one the slot accepts
  (PNG / WebP / JPEG for logos, plus ICO for the favicon), at most
  `MAX_DIMENSION` px a side (checked from the header, before pixels load), and
  `verify()` must pass. The type served is the decoded format, never a
  client-declared one.
* **SVG** — refused, never rewritten. A sanitiser that rewrites has to be right
  about every construct it keeps; an allowlist that refuses only has to be
  right about what it lets through, and an operator can re-export a logo as
  plain SVG. Refused: a DOCTYPE or entity (also closes entity expansion), any
  processing instruction but the XML declaration, a root that is not an SVG
  `<svg>`, an element outside `_SVG_ELEMENTS`, an event-handler attribute,
  `xml:base`, an `href` that is not a same-document `#fragment`, a
  `url(...)` that is not `url(#...)`, `javascript:`/`data:` anywhere in an
  attribute, and an SVG/XHTML element hidden inside `<metadata>`. The asset
  route additionally serves every SVG under a sandboxing CSP and `nosniff`.
"""
from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
from typing import FrozenSet

MAX_ASSET_BYTES = 512 * 1024
MAX_DIMENSION = 4096

ASSET_SLOTS: FrozenSet[str] = frozenset({"logo_light", "logo_dark", "favicon"})

_RASTER_TYPES = {"PNG": "image/png", "WEBP": "image/webp", "JPEG": "image/jpeg", "ICO": "image/x-icon"}
_SLOT_FORMATS = {
    "logo_light": frozenset({"PNG", "WEBP", "JPEG", "SVG"}),
    "logo_dark": frozenset({"PNG", "WEBP", "JPEG", "SVG"}),
    "favicon": frozenset({"PNG", "WEBP", "JPEG", "ICO", "SVG"}),
}

_SVG_NS = "http://www.w3.org/2000/svg"
_XHTML_NS = "http://www.w3.org/1999/xhtml"
_XML_NS = "http://www.w3.org/XML/1998/namespace"

# Static drawing only: shapes, text, paint servers, clipping/masking, reuse and
# the common filter primitives. No script, foreignObject, image, a, style,
# animation (animate/set can rewrite href or add handlers), or iframe.
_SVG_ELEMENTS: FrozenSet[str] = frozenset({
    "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "text", "tspan", "defs", "symbol", "use", "title", "desc", "metadata",
    "linearGradient", "radialGradient", "stop", "pattern", "clipPath", "mask",
    "filter", "feGaussianBlur", "feOffset", "feBlend", "feColorMatrix", "feFlood",
    "feComposite", "feMerge", "feMergeNode", "feDropShadow",
})

_DOCTYPE = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)
_PI = re.compile(rb"<\?(?!xml[\s?])", re.IGNORECASE)
_XML_DECL_ONLY_AT_START = re.compile(rb"<\?xml[\s?]", re.IGNORECASE)
_URL_REF = re.compile(r"url\(\s*['\"]?\s*([^)'\"\s]*)", re.IGNORECASE)
_BAD_SCHEME = re.compile(r"(javascript|vbscript|data)\s*:", re.IGNORECASE)


def _split(tag: str):
    if tag.startswith("{"):
        ns, _, local = tag[1:].partition("}")
        return ns, local
    return "", tag


def _check_attributes(el: ET.Element) -> None:
    for name, value in el.attrib.items():
        ns, local = _split(name)
        low = local.lower()
        if low.startswith("on"):
            raise ValueError(f"SVG logos may not carry event handlers (found the {local} attribute).")
        if ns == _XML_NS and low == "base":
            raise ValueError("SVG logos may not set xml:base.")
        if "\\" in value:
            # A CSS escape spells url( or data: without the literal text the
            # checks below look for (u\72l(...)); no plain drawing needs one.
            raise ValueError("SVG logos may not contain backslash escapes in attribute values.")
        if low == "href" and not value.strip().startswith("#"):
            raise ValueError(
                "SVG logos may only reference their own elements (href=\"#id\"); "
                "external links and embedded files are refused.")
        for ref in _URL_REF.findall(value):
            if not ref.startswith("#"):
                raise ValueError("SVG logos may only use url(#id) references; external url(...) is refused.")
        if _BAD_SCHEME.search(value):
            raise ValueError("SVG logos may not contain javascript:, vbscript: or data: values.")


def _check_metadata(el: ET.Element) -> None:
    for child in el.iter():
        if child is el:
            continue
        ns, local = _split(child.tag) if isinstance(child.tag, str) else ("", "")
        if ns in (_SVG_NS, _XHTML_NS, ""):
            raise ValueError(f"SVG <metadata> may hold only non-SVG data (found <{local}>).")


def _check_tree(el: ET.Element) -> None:
    ns, local = _split(el.tag)
    if ns != _SVG_NS or local not in _SVG_ELEMENTS:
        raise ValueError(
            f"SVG logos may contain only static drawing elements (found <{local}>). "
            "Re-export the logo as plain SVG without scripts, links, embedded images or styles.")
    _check_attributes(el)
    if local == "metadata":
        _check_metadata(el)
        return
    for child in el:
        _check_tree(child)


def _validate_svg(data: bytes) -> None:
    if _DOCTYPE.search(data):
        raise ValueError("SVG logos may not contain a DOCTYPE or entity declarations.")
    if _PI.search(data):
        raise ValueError("SVG logos may not contain processing instructions (e.g. xml-stylesheet).")
    stripped = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    decl = _XML_DECL_ONLY_AT_START.search(stripped)
    if decl and decl.start() != 0:
        raise ValueError("The XML declaration may only appear at the start of the file.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"The SVG could not be parsed ({e}).") from None
    ns, local = _split(root.tag)
    if ns != _SVG_NS or local != "svg":
        raise ValueError('The file is not an SVG image (the root must be <svg xmlns="http://www.w3.org/2000/svg">).')
    _check_tree(root)


def _looks_like_svg(data: bytes) -> bool:
    head = data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1]
    return head == b"<"


def validate_asset(slot: str, data: bytes) -> str:
    """Return the content type to serve `data` as, or raise `ValueError`."""
    if slot not in ASSET_SLOTS:
        raise ValueError(f"Unknown branding asset {slot!r}; expected one of {sorted(ASSET_SLOTS)}.")
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("The file is empty.")
    if len(data) > MAX_ASSET_BYTES:
        raise ValueError(f"Branding images are limited to 512 KiB (got {len(data) // 1024} KiB).")
    allowed = _SLOT_FORMATS[slot]

    if _looks_like_svg(data):
        _validate_svg(bytes(data))
        return "image/svg+xml"

    from PIL import Image, UnidentifiedImageError
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format
            width, height = img.size
            if fmt not in _RASTER_TYPES or fmt not in allowed:
                kinds = ", ".join(sorted(allowed))
                raise ValueError(f"{slot} must be one of: {kinds} (got {fmt or 'an unknown format'}).")
            if width > MAX_DIMENSION or height > MAX_DIMENSION:
                raise ValueError(f"Branding images are limited to 4096 px a side (got {width}x{height}).")
            img.verify()
    except ValueError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as e:
        raise ValueError(f"The file is not a readable PNG, WebP, JPEG, ICO or SVG image ({type(e).__name__}).") from None
    return _RASTER_TYPES[fmt]
