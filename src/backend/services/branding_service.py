"""Instance branding — the navbar subtitle (NAV-SUBTITLE-001) and the
product name, logos, favicon and accent colour (BRANDING-001, below).

NAV-SUBTITLE-001 — the admin-set navbar subtitle.

One short line of plain text shown under the "Trinity" name in the top bar
(e.g. "with Acme"). It replaces a reverse-proxy CSS injection with a supported
setting, so the rules live in one place:

* **Plain text.** Trimmed, at most `NAV_SUBTITLE_MAX_CHARS`, and no character
  that could break the one-line layout or hide what is shown: control
  characters (Cc), invisible format characters such as bidi overrides and
  zero-width spaces (Cf), and line/paragraph separators (Zl/Zp). The UI renders
  it by text interpolation, never as HTML, so markup is just characters.
* **Resolution ladder.** The `nav_subtitle` setting, else the
  `TRINITY_NAV_SUBTITLE` env default, else `""`. Each tier is re-validated on
  read (a row written straight into the DB, or a bad env value, is skipped with
  a warning) and nothing here raises: the value rides on the unauthenticated
  `GET /api/auth/mode`, which the login page depends on.
* **One write path.** `PUT /api/settings/nav-subtitle` (admin, audited); the
  generic `PUT /api/settings/{key}` catch-all refuses the key.
"""
from __future__ import annotations

import logging
import os
import unicodedata
from typing import Optional, Tuple

from database import db

logger = logging.getLogger(__name__)

NAV_SUBTITLE_KEY = "nav_subtitle"
NAV_SUBTITLE_ENV = "TRINITY_NAV_SUBTITLE"
NAV_SUBTITLE_MAX_CHARS = 40

# Cc control, Cf invisible format (bidi overrides, zero-width), Zl/Zp separators.
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def validate_nav_subtitle(raw: Optional[str]) -> str:
    """Return the cleaned subtitle (`""` = unset) or raise `ValueError` naming the rule."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("The navbar subtitle must be text.")
    value = raw.strip()
    if len(value) > NAV_SUBTITLE_MAX_CHARS:
        raise ValueError(
            f"The navbar subtitle is limited to {NAV_SUBTITLE_MAX_CHARS} characters "
            f"(got {len(value)}). Shorten it, for example \"with Acme\"."
        )
    for ch in value:
        if unicodedata.category(ch) in _REFUSED_CATEGORIES:
            raise ValueError(
                "The navbar subtitle must be a single line of plain text: line breaks, "
                f"tabs and invisible characters are not allowed (found U+{ord(ch):04X})."
            )
    return value


def _env_default() -> str:
    raw = os.getenv(NAV_SUBTITLE_ENV, "")
    try:
        return validate_nav_subtitle(raw)
    except ValueError as e:
        logger.warning("[nav-subtitle] ignoring %s: %s", NAV_SUBTITLE_ENV, e)
        return ""


def resolve_nav_subtitle() -> Tuple[str, str]:
    """`(value, source)` where source is `setting`, `env` or `none`."""
    try:
        stored = db.get_setting_value(NAV_SUBTITLE_KEY, None)
    except Exception:
        logger.exception("[nav-subtitle] could not read the setting; using the env default")
        stored = None
    if stored:
        try:
            value = validate_nav_subtitle(stored)
            if value:
                return value, "setting"
        except ValueError as e:
            logger.warning("[nav-subtitle] ignoring the stored value: %s", e)
    env = _env_default()
    return (env, "env") if env else ("", "none")


def get_nav_subtitle() -> str:
    """The subtitle in force — what the top bar shows (`""` = nothing)."""
    return resolve_nav_subtitle()[0]


def set_nav_subtitle(raw: Optional[str]) -> str:
    """Validate and store; an empty value clears the setting (the env default
    then applies). Raises `ValueError` before touching the store."""
    value = validate_nav_subtitle(raw)
    if value:
        db.set_setting(NAV_SUBTITLE_KEY, value)
    else:
        db.delete_setting(NAV_SUBTITLE_KEY)
    return value


# =========================================================================== #
# BRANDING-001 — product name, logos, favicon, accent and anchor colours
# =========================================================================== #
#
# Per field, first usable wins: the admin setting (one `system_settings` row,
# `branding`, a JSON object), else the declarative branding directory named
# by `TRINITY_BRANDING_DIR` (`branding.json` + the asset files it names), else
# the stock value. Every tier is re-validated on read and a bad value is
# skipped with a warning: the public read gates the sign-in page, so nothing on
# the read path raises. Uploaded assets are files under `BRANDING_ASSET_DIR`
# named by their slot (a fixed allowlist, so no path is user-controlled); their
# presence is the setting.

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlsplit

from utils import brand_assets, brand_color

BRANDING_KEY = "branding"
BRANDING_DIR_ENV = "TRINITY_BRANDING_DIR"
BRANDING_FILE = "branding.json"
BRANDING_ASSET_DIR = Path("/data/branding")

STOCK_PRODUCT_NAME = "Trinity"

TEXT_FIELD_LIMITS: Dict[str, int] = {
    "product_name": 40,
    "short_name": 16,
    "tagline": 120,
    "footer_text": 120,
}
SUPPORT_URL_MAX_CHARS = 512
BRANDING_FIELDS = tuple(TEXT_FIELD_LIMITS) + ("support_url", "accent_color", "anchor_color")
ASSET_SLOTS = ("logo_light", "logo_dark", "favicon")

_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def validate_text_field(field: str, raw: Optional[str]) -> str:
    """Single-line plain text with the field's cap; `""` = unset."""
    cap = TEXT_FIELD_LIMITS[field]
    label = field.replace("_", " ")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"The {label} must be text.")
    value = raw.strip()
    if len(value) > cap:
        raise ValueError(f"The {label} is limited to {cap} characters (got {len(value)}).")
    for ch in value:
        if unicodedata.category(ch) in _REFUSED_CATEGORIES:
            raise ValueError(
                f"The {label} must be a single line of plain text: line breaks, tabs and "
                f"invisible characters are not allowed (found U+{ord(ch):04X}).")
    return value


def validate_support_url(raw: Optional[str]) -> str:
    """An absolute https URL with a host and no credentials; `""` = unset."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("The support URL must be text.")
    value = raw.strip()
    if not value:
        return ""
    example = 'for example "https://help.example.com"'
    if len(value) > SUPPORT_URL_MAX_CHARS:
        raise ValueError(f"The support URL is limited to {SUPPORT_URL_MAX_CHARS} characters.")
    if any(ch.isspace() or unicodedata.category(ch) in _REFUSED_CATEGORIES for ch in value):
        raise ValueError(f"The support URL may not contain spaces or control characters ({example}).")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"The support URL must be an absolute https:// address ({example}).")
    if parts.username or parts.password:
        raise ValueError("The support URL may not contain a user name or password.")
    return value


def _validate_hex(raw: Any, label: str, example: str) -> str:
    if raw is None or not isinstance(raw, str):
        raise ValueError(f'The {label} must be a hex colour such as "{example}".')
    value = raw.strip()
    if not _HEX_COLOR.fullmatch(value):
        raise ValueError(f'The {label} must be six hex digits after "#", such as "{example}" (got {value!r}).')
    return value.lower()


def validate_accent_color(raw: Any) -> str:
    """`#rrggbb`, lower-cased; `""` = unset (stock accent)."""
    return _validate_hex(raw, "accent colour", "#e4002b")


def validate_anchor_color(raw: Any) -> str:
    """`#rrggbb`, lower-cased. The anchor is the brand's ground colour: the top
    bar, the sign-in background and the Dashboard's department headers. Text
    on it is picked for contrast (`brand_color.anchor_tokens`)."""
    return _validate_hex(raw, "anchor colour", "#002449")


def _validate_field(field: str, raw: Any) -> str:
    if field in TEXT_FIELD_LIMITS:
        return validate_text_field(field, raw)
    if field == "support_url":
        return validate_support_url(raw)
    if field in ("accent_color", "anchor_color"):
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return ""
        return validate_accent_color(raw) if field == "accent_color" else validate_anchor_color(raw)
    raise ValueError(f"Unknown branding field {field!r}; expected one of {list(BRANDING_FIELDS)}.")


def validate_branding(payload: Dict[str, Any]) -> Dict[str, str]:
    """Clean a whole payload; empty values are dropped (unset). Raises on the
    first bad field, naming it."""
    if not isinstance(payload, dict):
        raise ValueError("Branding must be an object of fields.")
    out: Dict[str, str] = {}
    for field, raw in payload.items():
        value = _validate_field(field, raw)
        if value:
            out[field] = value
    return out


# ------------------------------------------------------------------ sources --

def _stored_fields() -> Dict[str, str]:
    try:
        raw = db.get_setting_value(BRANDING_KEY, None)
    except Exception:
        logger.exception("[branding] could not read the setting; using the next source")
        return {}
    if not raw:
        return {}
    try:
        doc = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("[branding] the stored branding row is not JSON; ignoring it")
        return {}
    return _clean_each(doc, "setting")


def _clean_each(doc: Any, source: str) -> Dict[str, str]:
    if not isinstance(doc, dict):
        return {}
    out: Dict[str, str] = {}
    for field in BRANDING_FIELDS:
        if field not in doc:
            continue
        try:
            value = _validate_field(field, doc[field])
        except ValueError as e:
            logger.warning("[branding] ignoring %s from the %s: %s", field, source, e)
            continue
        if value:
            out[field] = value
    return out


def _branding_dir() -> Optional[Path]:
    raw = os.getenv(BRANDING_DIR_ENV, "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute() or not path.is_dir():
        logger.warning("[branding] %s=%s is not an absolute directory; ignoring it", BRANDING_DIR_ENV, raw)
        return None
    return path


def _dir_doc() -> Dict[str, Any]:
    d = _branding_dir()
    if d is None:
        return {}
    f = d / BRANDING_FILE
    try:
        if not f.is_file():
            return {}
        if f.stat().st_size > 64 * 1024:
            logger.warning("[branding] %s is larger than 64 KiB; ignoring it", f)
            return {}
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.warning("[branding] could not read %s: %s", f, e)
        return {}
    return doc if isinstance(doc, dict) else {}


def _dir_asset_path(slot: str) -> Optional[Path]:
    d = _branding_dir()
    if d is None:
        return None
    name = _dir_doc().get(slot)
    if not isinstance(name, str) or not name or name.startswith(".") or "/" in name or "\\" in name or "\x00" in name:
        if name:
            logger.warning("[branding] ignoring %s=%r in %s: must be a file name in that directory", slot, name, BRANDING_FILE)
        return None
    return d / name


# -------------------------------------------------------------------- assets --

_asset_cache: Dict[tuple, Tuple[str, str]] = {}


def _load_valid(slot: str, path: Optional[Path]) -> Optional[Tuple[bytes, str, str]]:
    """`(bytes, content_type, sha256)` for a valid file, else None (warned)."""
    if path is None:
        return None
    try:
        st = path.stat()
        if not path.is_file():
            return None
        if st.st_size > brand_assets.MAX_ASSET_BYTES:
            logger.warning("[branding] %s at %s exceeds the size cap; not serving it", slot, path)
            return None
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        logger.warning("[branding] could not read %s at %s: %s", slot, path, e)
        return None
    key = (slot, str(path), st.st_mtime_ns, st.st_size)
    cached = _asset_cache.get(key)
    sha = hashlib.sha256(data).hexdigest()
    if cached and cached[1] == sha:
        return data, cached[0], sha
    try:
        ctype = brand_assets.validate_asset(slot, data)
    except ValueError as e:
        logger.warning("[branding] not serving %s at %s: %s", slot, path, e)
        return None
    if len(_asset_cache) > 64:
        _asset_cache.clear()
    _asset_cache[key] = (ctype, sha)
    return data, ctype, sha


def _uploaded_path(slot: str) -> Path:
    return Path(BRANDING_ASSET_DIR) / slot


def _resolve_asset(slot: str) -> Tuple[Optional[Tuple[bytes, str, str]], str]:
    """Own slot only: `(asset, source)` with source `setting`, `file` or `none`."""
    if slot not in ASSET_SLOTS:
        return None, "none"
    got = _load_valid(slot, _uploaded_path(slot))
    if got:
        return got, "setting"
    got = _load_valid(slot, _dir_asset_path(slot))
    if got:
        return got, "file"
    return None, "none"


def read_asset(slot: str) -> Optional[Tuple[bytes, str, str]]:
    """What `GET /api/branding/assets/{slot}` serves. `logo_dark` falls back to
    `logo_light` (never to the stock mark, so two brands are never mixed)."""
    try:
        got, _src = _resolve_asset(slot)
        if got is None and slot == "logo_dark":
            got, _src = _resolve_asset("logo_light")
        return got
    except Exception:
        logger.exception("[branding] could not resolve asset %s", slot)
        return None


def set_asset(slot: str, data: bytes) -> Dict[str, Any]:
    """Validate, then write atomically. Raises `ValueError` before touching disk."""
    if slot not in ASSET_SLOTS:
        raise ValueError(f"Unknown branding asset {slot!r}; expected one of {list(ASSET_SLOTS)}.")
    ctype = brand_assets.validate_asset(slot, data)
    base = Path(BRANDING_ASSET_DIR)
    base.mkdir(parents=True, exist_ok=True)
    target = base / slot
    tmp = base / f".{slot}.upload"
    tmp.write_bytes(data)
    os.replace(tmp, target)
    return {"slot": slot, "content_type": ctype, "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}


def delete_asset(slot: str) -> bool:
    if slot not in ASSET_SLOTS:
        raise ValueError(f"Unknown branding asset {slot!r}; expected one of {list(ASSET_SLOTS)}.")
    try:
        _uploaded_path(slot).unlink()
        return True
    except FileNotFoundError:
        return False


def _asset_url(slot: str, sha: str) -> str:
    # No file extension: the frontend nginx serves `*.svg|png|ico` from its own
    # static root, which would swallow an /api/ path ending in one.
    return f"/api/branding/assets/{slot}?v={sha[:16]}"


# ----------------------------------------------------------------- resolution --

def resolve_branding() -> Dict[str, Any]:
    """`{"values": {...}, "sources": {...}, "assets": {...}}` — the merged view."""
    stored = _stored_fields()
    from_dir = _clean_each(_dir_doc(), BRANDING_FILE)
    values: Dict[str, str] = {}
    sources: Dict[str, str] = {}
    for field in BRANDING_FIELDS:
        if field in stored:
            values[field], sources[field] = stored[field], "setting"
        elif field in from_dir:
            values[field], sources[field] = from_dir[field], "file"
        else:
            values[field], sources[field] = "", "default"
    assets: Dict[str, Dict[str, Any]] = {}
    for slot in ASSET_SLOTS:
        got, src = _resolve_asset(slot)
        assets[slot] = (
            {"source": src, "content_type": got[1], "bytes": len(got[0]), "url": _asset_url(slot, got[2])}
            if got else {"source": "none", "content_type": None, "bytes": 0, "url": None}
        )
    return {"values": values, "sources": sources, "assets": assets}


def _stock_public() -> Dict[str, Any]:
    return {
        "product_name": STOCK_PRODUCT_NAME, "short_name": STOCK_PRODUCT_NAME, "tagline": "",
        "support_url": "", "footer_text": "", "accent_color": None, "accent_scale": None,
        "accent_closest_step": None, "anchor_color": None, "anchor": None,
        "logo_light_url": None, "logo_dark_url": None, "favicon_url": None, "customized": False,
    }


def stock_public_branding() -> Dict[str, Any]:
    return _stock_public()


def _to_public(resolved: Dict[str, Any]) -> Dict[str, Any]:
    v, assets = resolved["values"], resolved["assets"]
    name = v["product_name"] or STOCK_PRODUCT_NAME
    accent = v["accent_color"] or None
    anchor = v["anchor_color"] or None
    light = assets["logo_light"]["url"]
    dark = assets["logo_dark"]["url"] or (light.replace("logo_light", "logo_dark", 1) if light else None)
    out = {
        "product_name": name,
        "short_name": v["short_name"] or name,
        "tagline": v["tagline"],
        "support_url": v["support_url"],
        "footer_text": v["footer_text"],
        "accent_color": accent,
        "accent_scale": brand_color.derive_scale(accent) if accent else None,
        "accent_closest_step": brand_color.closest_step(accent) if accent else None,
        "anchor_color": anchor,
        "anchor": brand_color.anchor_tokens(anchor) if anchor else None,
        "logo_light_url": light,
        "logo_dark_url": dark,
        "favicon_url": assets["favicon"]["url"],
    }
    out["customized"] = any(src != "default" for src in resolved["sources"].values()) or any(
        a["url"] for a in assets.values())
    return out


def public_branding() -> Dict[str, Any]:
    """What `GET /api/branding` answers (unauthenticated)."""
    return _to_public(resolve_branding())


def admin_branding() -> Dict[str, Any]:
    """What `GET /api/settings/branding` answers: the stored values (what the
    form edits), the effective values, where each came from, and the limits."""
    resolved = resolve_branding()
    return {
        "values": _stored_fields(),
        "effective": _to_public(resolved),
        "sources": resolved["sources"],
        "assets": resolved["assets"],
        "limits": {**TEXT_FIELD_LIMITS, "support_url": SUPPORT_URL_MAX_CHARS,
                   "asset_bytes": brand_assets.MAX_ASSET_BYTES, "asset_dimension": brand_assets.MAX_DIMENSION},
        "branding_dir_configured": _branding_dir() is not None,
    }


def set_branding(payload: Dict[str, Any]) -> Dict[str, str]:
    """Replace every text field at once (absent or empty = unset). Raises
    `ValueError` before touching the store."""
    clean = validate_branding(payload)
    if clean:
        db.set_setting(BRANDING_KEY, json.dumps(clean, sort_keys=False))
    else:
        db.delete_setting(BRANDING_KEY)
    return clean


def get_product_name() -> str:
    """The name in force, for server-rendered text (emails). Never raises."""
    try:
        return resolve_branding()["values"]["product_name"] or STOCK_PRODUCT_NAME
    except Exception:
        logger.exception("[branding] could not resolve the product name")
        return STOCK_PRODUCT_NAME
