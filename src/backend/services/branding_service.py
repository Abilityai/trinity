"""Instance branding — the admin-set navbar subtitle (NAV-SUBTITLE-001).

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
