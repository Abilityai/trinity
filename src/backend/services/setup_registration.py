"""Registration terms at first-run setup — the OSS seam (abilityai/trinity-enterprise#1329).

The shape of ``terms_gate.register_provider``: an optional module may register
ONE provider of registration terms — the terms a person accepts when they
become the registered admin of an instance set up from an emailed link
(PROV-020). With none registered this module is inert: ``provider()`` is None,
``GET /api/setup/registration-terms`` is 404 and first-run setup behaves
exactly as before, so a self-installed instance sees no change.

Protocol (what a provider implements)::

    class RegistrationTermsProvider(Protocol):
        async def current_terms(self) -> dict:
            # {"version": str (non-empty, <= 100 chars),
            #  "title": str | None (<= 200), "text": str | None (<= 200 000),
            #  "url": str | None (<= 2 000),
            #  "usage_sharing_on_accept": bool (OPTIONAL)}
            # ``usage_sharing_on_accept`` is True only when the text of this
            # version says accepting it switches usage sharing on
            # (trinity-enterprise#1403); anything but ``True`` reads False.
            # Raise any exception when the terms cannot be read right now;
            # setup then refuses with the retryable
            # ``registration_terms_unavailable`` and never completes.

        def applies(self) -> bool:  # OPTIONAL
            # Whether the terms apply on this instance right now. Asked on
            # every request, in every worker, so it must be cheap and local
            # (no network). False reads as "no provider": the route is 404
            # and setup is unchanged. An exception reads as "couldn't tell":
            # the route is 404, and setup on the emailed link refuses with
            # the retryable ``registration_terms_unavailable``, recording
            # nothing. A provider without this method always applies.

        async def separate_consent(self, context: dict) -> dict | None:  # OPTIONAL
            # A provider may offer a separate consent, shown beside the
            # registration terms as its own unticked box. ``context`` is
            # exactly ``{"ip", "time_zone"}`` (each "" when unknown). Answer
            # ``{"version": str (<= 100), "sentence": str (<= 2 000),
            # "sha256": 64 lowercase hex (optional)}`` to show the box, or
            # None for no box. ``sha256`` names the text the provider holds
            # for that version; without it the seam hashes the sentence. A fault or a malformed answer
            # reads as no box: setup never waits on or fails because of it.

A module may register its provider unconditionally and let ``applies()``
decide, so eligibility that changes after the process started (another process
writing a setting) is seen by every worker without re-registering.
``SUPPORTS_APPLIES`` tells a module this platform asks ``applies()``; an older
platform does not, and a module must then register only when eligible.

``current_terms()`` is called with NOTHING from the caller: no claim code, no
email, no address. A malformed answer is treated as unavailable.
``separate_consent()`` is called with exactly ``{ip, time_zone}`` and nothing
else. ``SUPPORTS_SEPARATE_CONSENT`` tells a module this platform asks it.

The acceptance (``{"version", "accepted_at", "ip"}``, ip <= 64 chars — the
address this instance saw) is kept in the ``registration_terms_acceptance``
setting, and ``recorded_acceptance()`` is how the provider's module reads it to
report it onward. The decision on a separate consent
(``{"version", "sha256", "agreed", "decided_at", "ip", "time_zone"}``) is kept
in the ``registration_separate_consent`` setting and read with
``recorded_separate_consent()``. It is kept only when the version AND hash the
browser sent back (what it showed) are the pair the provider offers at submit,
asked fresh; any other pair records nothing, and setup completes either way.
The open offer read writes nothing to the database and its per-address
counters are bounded.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import weakref
from typing import Any, Optional, Protocol

from database import db
from services import reserved_settings
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)

REQUIRED = "registration_terms_required"
CHANGED = "registration_terms_changed"
UNAVAILABLE = "registration_terms_unavailable"
REFUSAL_CODES = frozenset({REQUIRED, CHANGED, UNAVAILABLE})

SETTING_ACCEPTANCE = "registration_terms_acceptance"
SETTING_SEPARATE_CONSENT = "registration_separate_consent"
SENTENCE_MAX_CHARS = 2_000
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
TIME_ZONE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-/]{0,63}$")
# The separate-consent offer depends on the caller (ip, time zone), so it is
# cached per (ip, time zone), briefly, and the provider is asked at most
# ``CONSENT_ASKS_PER_IP`` times per window per address.
CONSENT_TTL_S = 60.0
CONSENT_CACHE_MAX = 256
CONSENT_ASKS_PER_IP = 10
CACHE_TTL_S = 60.0
# The unavailable answer is cached this long, so a failing provider is asked
# at most once per window however many callers the open route sees.
NEGATIVE_TTL_S = 10.0
IP_MAX_CHARS = 64
VERSION_MAX_CHARS = 100
TITLE_MAX_CHARS = 200
TEXT_MAX_CHARS = 200_000
URL_MAX_CHARS = 2_000


class RegistrationTermsProvider(Protocol):
    async def current_terms(self) -> dict:
        ...


class RegistrationTermsError(Exception):
    """A refusal the setup router turns into ``{status, code, message, version, retryable}``."""

    def __init__(self, status_code: int, code: str, message: str, *,
                 version: Optional[str] = None, retryable: bool = False):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.version = version
        self.retryable = retryable
        super().__init__(message)

    def detail(self) -> dict:
        return {"code": self.code, "message": self.message,
                "version": self.version, "retryable": self.retryable}


SUPPORTS_APPLIES = True
SUPPORTS_SEPARATE_CONSENT = True

_provider: Optional[RegistrationTermsProvider] = None
_cache: Optional[tuple] = None  # (fetched_at, terms)
_failed_at: Optional[float] = None  # when the provider last could not answer
# One fetch at a time per event loop (single-flight): concurrent cold callers
# wait for the one in flight and read its answer. Keyed by loop because an
# asyncio.Lock is bound to the loop it is first contended on.
_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_consent_cache: dict = {}  # (ip, time_zone) -> (fetched_at, offer or None)
_consent_asks: dict = {}  # ip -> (window_start, count)


def _now() -> float:
    return time.monotonic()


_MANAGED_BY = "first-run setup (POST /api/setup/admin-password)"


def register_provider(p: RegistrationTermsProvider) -> None:
    global _provider, _cache, _failed_at
    _provider = p
    _cache = None
    _failed_at = None
    # Only the setup seam writes the acceptance the provider's module reports
    # onward; the generic settings routes may not rewrite or delete it.
    reserved_settings.register_reserved_setting(SETTING_ACCEPTANCE, _MANAGED_BY)
    reserved_settings.register_reserved_setting(SETTING_SEPARATE_CONSENT, _MANAGED_BY)
    _consent_cache.clear()
    _consent_asks.clear()


def clear_provider() -> None:
    global _provider, _cache, _failed_at
    _provider = None
    _cache = None
    _failed_at = None
    reserved_settings.unregister_reserved_setting(SETTING_ACCEPTANCE)
    reserved_settings.unregister_reserved_setting(SETTING_SEPARATE_CONSENT)
    _consent_cache.clear()
    _consent_asks.clear()


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


def provider() -> Optional[RegistrationTermsProvider]:
    return _provider


# What ``applies_state()`` answers. UNKNOWN is a raising ``applies()``: the
# provider could not say. The open route reads it as "no provider" (404, so a
# fault never opens it) but setup on the emailed link refuses with the
# retryable unavailable answer, so a fault never lets the admin past the terms.
APPLIES = "applies"
DOES_NOT_APPLY = "does_not_apply"
UNKNOWN = "unknown"


def applies_state() -> str:
    """Whether the registered provider applies right now: ``APPLIES``,
    ``DOES_NOT_APPLY`` (none registered, or ``applies()`` said no) or
    ``UNKNOWN`` (``applies()`` raised; logged)."""
    p = _provider
    if p is None:
        return DOES_NOT_APPLY
    applies = getattr(p, "applies", None)
    if applies is None:
        return APPLIES
    try:
        return APPLIES if applies() else DOES_NOT_APPLY
    except Exception as e:  # noqa: BLE001 — a fault is "couldn't tell"
        logger.warning("[setup] registration terms provider could not say whether it applies: %s",
                       type(e).__name__)
        return UNKNOWN


def active_provider() -> Optional[RegistrationTermsProvider]:
    """The registered provider when it applies right now, else None. A
    provider without ``applies()`` always applies; one whose ``applies()``
    raises does not here, so a fault never opens the route — setup asks
    ``check_accepted_if_applies`` instead, which refuses on that fault."""
    return _provider if applies_state() == APPLIES else None


def _unavailable() -> RegistrationTermsError:
    return RegistrationTermsError(
        503, UNAVAILABLE,
        "The registration terms cannot be read right now, so setup cannot finish. "
        "Nothing was changed; try again in a moment.",
        retryable=True,
    )


def _opt(value: Any, cap: int) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > cap:
        raise ValueError("field out of shape")
    return value


def _validate(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("not a mapping")
    version = raw.get("version")
    if not isinstance(version, str) or not version.strip() or len(version.strip()) > VERSION_MAX_CHARS:
        raise ValueError("version out of shape")
    return {
        "version": version.strip(),
        "title": _opt(raw.get("title"), TITLE_MAX_CHARS),
        "text": _opt(raw.get("text"), TEXT_MAX_CHARS),
        "url": _opt(raw.get("url"), URL_MAX_CHARS),
        # Only a literal True: a malformed flag never switches sharing on and
        # never makes the terms unavailable (trinity-enterprise#1403).
        "usage_sharing_on_accept": raw.get("usage_sharing_on_accept") is True,
    }


async def current_terms(*, fresh: bool = False) -> dict:
    """The provider's current terms. Cached ``CACHE_TTL_S``; an unavailable
    answer is cached ``NEGATIVE_TTL_S``; concurrent fetches are single-flight.
    ``fresh`` bypasses both caches (and refreshes them) — the submit re-check
    uses it, so it always asks the provider. Raises
    ``RegistrationTermsError`` (503) when no answer can be had."""
    global _cache, _failed_at
    p = _provider
    if p is None:
        raise RuntimeError("no registration terms provider is registered")

    def _cached() -> Optional[dict]:
        if fresh:
            return None
        if _cache is not None and _now() - _cache[0] < CACHE_TTL_S:
            return dict(_cache[1])
        if _failed_at is not None and _now() - _failed_at < NEGATIVE_TTL_S:
            raise _unavailable()
        return None

    hit = _cached()
    if hit is not None:
        return hit
    async with _lock():
        hit = _cached()  # the fetch we waited on may have answered
        if hit is not None:
            return hit
        try:
            terms = _validate(await p.current_terms())
        except Exception as e:  # noqa: BLE001 — any provider fault is "unavailable"
            logger.warning("[setup] registration terms unavailable: %s", type(e).__name__)
            _failed_at = _now()
            raise _unavailable() from None
        _cache = (_now(), terms)
        _failed_at = None
        return dict(terms)


async def check_accepted(given_version: Optional[str]) -> str:
    """Re-check ``given_version`` against the provider's CURRENT version.

    Returns the version on a match; raises ``RegistrationTermsError`` —
    503 ``registration_terms_unavailable`` (retryable), 400
    ``registration_terms_required`` or 409 ``registration_terms_changed``,
    each carrying the current version where known."""
    return (await accepted_terms(given_version))["version"]


async def accepted_terms(given_version: Optional[str]) -> dict:
    """``check_accepted``, answering the whole accepted document (version,
    text, and whether accepting it switches usage sharing on) so the caller
    acts on the terms actually accepted, read fresh at submit."""
    terms = await current_terms(fresh=True)
    current = terms["version"]
    given = (given_version or "").strip()
    if not given:
        raise RegistrationTermsError(
            400, REQUIRED, "Accept the registration terms to finish setup.", version=current)
    if given != current:
        raise RegistrationTermsError(
            409, CHANGED, "The registration terms have changed. Read the current version and accept it.",
            version=current)
    return terms


async def check_accepted_if_applies(given_version: Optional[str]) -> Optional[str]:
    """The setup gate. None when no provider applies (setup unchanged); the
    accepted version when one applies (``check_accepted``); and the retryable
    503 ``registration_terms_unavailable`` when ``applies()`` could not answer
    — nothing is taken or written on a refusal."""
    terms = await accepted_terms_if_applies(given_version)
    return None if terms is None else terms["version"]


async def accepted_terms_if_applies(given_version: Optional[str]) -> Optional[dict]:
    """``check_accepted_if_applies``, answering the accepted document
    (``accepted_terms``) instead of its version alone."""
    state = applies_state()
    if state == DOES_NOT_APPLY:
        return None
    if state == UNKNOWN:
        raise _unavailable()
    return await accepted_terms(given_version)


def record_acceptance(version: str, ip: Optional[str], *, now: Optional[str] = None) -> dict:
    """Keep the acceptance where the provider's module can read it. Raises on
    a write failure — the caller fails setup with nothing completed."""
    record = {
        "version": version,
        "accepted_at": now or utc_now_iso(),
        "ip": (ip or "")[:IP_MAX_CHARS] or None,
    }
    db.set_setting(SETTING_ACCEPTANCE, json.dumps(record))
    return record


def recorded_acceptance() -> Optional[dict]:
    """The acceptance recorded at setup, or None."""
    raw = db.get_setting_value(SETTING_ACCEPTANCE, None)
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


# --------------------------------------------------------------------------
# An optional separate consent (trinity-enterprise#1872)
# --------------------------------------------------------------------------

def clean_time_zone(value: Any) -> str:
    """An IANA-shaped time zone name, or "" (unknown)."""
    return value if isinstance(value, str) and TIME_ZONE_RE.match(value) else ""


def _clean_ip(ip: Optional[str]) -> str:
    return (ip or "")[:IP_MAX_CHARS]


def _validate_consent(raw: Any) -> Optional[dict]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("not a mapping")
    version, sentence = raw.get("version"), raw.get("sentence")
    if not isinstance(version, str) or not version.strip() or len(version.strip()) > VERSION_MAX_CHARS:
        raise ValueError("version out of shape")
    if not isinstance(sentence, str) or not sentence.strip() or len(sentence) > SENTENCE_MAX_CHARS:
        raise ValueError("sentence out of shape")
    sha = raw.get("sha256")
    if sha is None:
        sha = hashlib.sha256(sentence.encode("utf-8")).hexdigest()
    if not isinstance(sha, str) or not SHA256_RE.match(sha):
        raise ValueError("sha256 out of shape")
    return {"version": version.strip(), "sentence": sentence, "sha256": sha}


def consent_route_open() -> bool:
    """Whether the active provider offers a separate consent at all."""
    p = active_provider()
    return p is not None and callable(getattr(p, "separate_consent", None))


async def separate_consent(ip: Optional[str], time_zone: Any, *, fresh: bool = False) -> Optional[dict]:
    """The provider's separate consent for this caller, ``{version,
    sentence}``, or None (no provider applies, no method, no box, a fault, a
    malformed answer, or the per-address ask budget spent). Never raises."""
    p = active_provider()
    method = getattr(p, "separate_consent", None) if p is not None else None
    if not callable(method):
        return None
    context = {"ip": _clean_ip(ip), "time_zone": clean_time_zone(time_zone)}
    key = (context["ip"], context["time_zone"])
    now = _now()
    if not fresh:
        hit = _consent_cache.get(key)
        if hit is not None and now - hit[0] < CONSENT_TTL_S:
            return dict(hit[1]) if hit[1] else None
        start, count = _consent_asks.get(context["ip"], (now, 0))
        if now - start >= CONSENT_TTL_S:
            start, count = now, 0
        if count >= CONSENT_ASKS_PER_IP:
            return None
        if context["ip"] not in _consent_asks and len(_consent_asks) >= CONSENT_CACHE_MAX:
            # Bounded (finding 8): drop windows that have run out, then the oldest.
            for ip_key, (began, _n) in list(_consent_asks.items()):
                if now - began >= CONSENT_TTL_S:
                    del _consent_asks[ip_key]
            while len(_consent_asks) >= CONSENT_CACHE_MAX:
                del _consent_asks[next(iter(_consent_asks))]
        _consent_asks[context["ip"]] = (start, count + 1)
    try:
        offer = _validate_consent(await method(dict(context)))
    except Exception as e:  # noqa: BLE001 — any fault is "no box"
        logger.info("[setup] separate consent not offered: %s", type(e).__name__)
        offer = None
    if len(_consent_cache) >= CONSENT_CACHE_MAX:
        _consent_cache.clear()
    _consent_cache[key] = (now, offer)
    return dict(offer) if offer else None


async def decide_separate_consent(given: Optional[dict], ip: Optional[str]) -> Optional[dict]:
    """The decision to record for a submitted separate consent, or None: none
    submitted (no box was shown), or the version and hash the browser showed
    are not the pair the provider offers now (asked fresh) — a stale text, a
    missing hash, no offer or a fault. Nothing is then recorded. Never raises."""
    if not isinstance(given, dict) or not isinstance(given.get("version"), str) \
            or not isinstance(given.get("sha256"), str):
        return None
    time_zone = clean_time_zone(given.get("time_zone"))
    offer = await separate_consent(ip, time_zone, fresh=True)
    if offer is None or offer["version"] != given["version"].strip() or offer["sha256"] != given["sha256"]:
        return None
    return {"version": offer["version"], "sha256": offer["sha256"], "agreed": given.get("agreed") is True,
            "ip": _clean_ip(ip) or None, "time_zone": time_zone}


def record_separate_consent(decision: dict, *, now: Optional[str] = None) -> dict:
    """Keep the decision where the provider's module can read it."""
    record = {"version": decision["version"], "sha256": decision["sha256"], "agreed": decision["agreed"] is True,
              "decided_at": now or utc_now_iso(), "ip": decision.get("ip"),
              "time_zone": decision.get("time_zone") or ""}
    db.set_setting(SETTING_SEPARATE_CONSENT, json.dumps(record))
    return record


def recorded_separate_consent() -> Optional[dict]:
    """The decision recorded at setup on a separate consent, or None."""
    raw = db.get_setting_value(SETTING_SEPARATE_CONSENT, None)
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None
