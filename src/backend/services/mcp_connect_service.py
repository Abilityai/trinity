"""One-time connect codes for "Connect my computer" (ent#1912).

A signed-in person asks for a one-time connect code; their coding agent later
trades it, once and within ten minutes, for a ``user``-scope MCP key. This
module owns the code itself: its shape, the instance tag, hashing, issue and
the atomic consume, and the exchange's last two steps (``complete_exchange``:
re-check the person, then mint one key and audit it), which the exchange route
calls and any other caller that has just consumed a code may reuse (#1930).
Routes and the gates in front of the consume live in ``routers/mcp_connect.py``.

Shape: ``TTTT-XXXXX-XXXXX-XXXXX-XXXXX`` in upper-case Crockford base32. ``TTTT``
is the instance tag (the first 20 bits of ``sha256(installation_id)``), not
secret, so a code from another instance can be refused by name. The 20
characters after it are 100 random bits.

Storage is Redis only, hashed: the plaintext code is returned once to the
issuing browser and never stored. Every key is derived from
``sha256(normalised code)``:

====================================  ====================================  ======
``mcpconnect:live:<h>``               JSON payload of the issuing session    600 s
``mcpconnect:seen:<h>``               ``1`` so that an expiry can be named   1 day
``mcpconnect:spent:<h>``              ``used`` | ``replaced``                1 day
``mcpconnect:user:<user_id>``         ``<h>`` of the person's live code      600 s
====================================  ====================================  ======

Single use under concurrent exchanges is decided inside Redis by one Lua
script, so exactly one caller receives the payload. Redis unreachable fails
closed (``ConnectUnavailable``): the in-process rate-limiter fallback is never
a code store.

Nothing here logs, stores or raises with the code, its full hash or the
payload. Log lines carry fixed words only.
"""

from __future__ import annotations

import enum
import hashlib
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

CODE_TTL_SECONDS = 600
TOMBSTONE_TTL_SECONDS = 86400
KEY_PREFIX = "mcpconnect:"

# Crockford base32: no I, L, O, U.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_TAG_LEN = 4
_GROUPS = 4
_GROUP_LEN = 5
_SECRET_BITS = _GROUPS * _GROUP_LEN * 5  # 100

_CODE_RE = re.compile(
    r"^[%s]{%d}(?:-[%s]{%d}){%d}$" % (ALPHABET, _TAG_LEN, ALPHABET, _GROUP_LEN, _GROUPS)
)
_MAX_RAW_LEN = 40
# Typed look-alikes: Crockford's decoding rule.
_LOOKALIKES = str.maketrans({"I": "1", "L": "1", "O": "0"})


class ConnectUnavailable(RuntimeError):
    """The code store could not be read or written. Fixed message only."""

    def __init__(self) -> None:
        super().__init__("connect code store unavailable")


class CodeMalformed(ValueError):
    """The presented text is not a connect code. Never echoes the input."""

    def __init__(self) -> None:
        super().__init__("connect code malformed")


class CodeOtherInstance(ValueError):
    """A well-formed code whose tag names a different instance."""

    def __init__(self) -> None:
        super().__init__("connect code issued by another instance")


class ConsumeOutcome(str, enum.Enum):
    OK = "ok"
    UNKNOWN = "unknown"
    EXPIRED = "expired"
    USED = "used"
    REPLACED = "replaced"


@dataclass(frozen=True)
class IssuedCode:
    code: str
    expires_at: str
    expires_in_seconds: int
    code_ref: str
    replaced_ref: Optional[str]


@dataclass(frozen=True)
class ConsumeResult:
    outcome: ConsumeOutcome
    code_ref: str
    payload: Optional[dict] = None


# ---------------------------------------------------------------------------
# Lua: issue (replacing the person's previous live code) and consume.
# ---------------------------------------------------------------------------

# KEYS: live_new, seen_new, user_ptr
# ARGV: payload, h_new, ttl, tombstone_ttl, prefix, replace ('1' | '0')
# With replace '0' the person's pointer and live code are left alone (#1930).
# The previous code's keys are built from ARGV (prefix .. 'live:' .. old), so the
# script touches keys it does not declare: fine on the single-node Redis Trinity
# ships, not Redis Cluster safe.
_ISSUE_LUA = """
local replace = ARGV[6] == '1'
local old = false
if replace then
  old = redis.call('GET', KEYS[3])
end
local replaced = false
if old and old ~= ARGV[2] then
  if redis.call('DEL', ARGV[5] .. 'live:' .. old) == 1 then
    redis.call('SET', ARGV[5] .. 'spent:' .. old, 'replaced', 'EX', tonumber(ARGV[4]))
    replaced = old
  end
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[3]))
redis.call('SET', KEYS[2], '1', 'EX', tonumber(ARGV[4]))
if replace then
  redis.call('SET', KEYS[3], ARGV[2], 'EX', tonumber(ARGV[3]))
end
return replaced
"""

# KEYS: live, spent, seen
# ARGV: tombstone_ttl
_CONSUME_LUA = """
local v = redis.call('GET', KEYS[1])
if v then
  redis.call('DEL', KEYS[1])
  redis.call('SET', KEYS[2], 'used', 'EX', tonumber(ARGV[1]))
  return {'ok', v}
end
local s = redis.call('GET', KEYS[2])
if s then
  return {'spent', s}
end
if redis.call('EXISTS', KEYS[3]) == 1 then
  return {'expired'}
end
return {'unknown'}
"""


def _redis():
    from routers.auth import get_redis_client

    return get_redis_client()


def _client():
    r = _redis()
    if r is None:
        logger.warning("connect code store unreachable")
        raise ConnectUnavailable()
    return r


# ---------------------------------------------------------------------------
# Code shape
# ---------------------------------------------------------------------------


def _encode_bits(value: int, chars: int) -> str:
    out = []
    for _ in range(chars):
        out.append(ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(out))


def _minted_installation_id() -> str:
    """The installation id, created if this instance has none yet.

    Only the signed-in issue path comes here: a code's tag must name an id that
    still exists when the code is traded, so issuing is where it must exist."""
    from services.operator_intake_service import get_or_create_installation_id

    return get_or_create_installation_id() or ""


def _installation_seed(*, mint: bool = False) -> str:
    """The tag seed. Only issuing may create the installation id; the
    unauthenticated exchange reads it and never creates it (#2669)."""
    try:
        if mint:
            seed = _minted_installation_id()
        else:
            from services.operator_intake_service import get_installation_id

            seed = get_installation_id() or ""
    except Exception:
        seed = ""
    if seed:
        return seed
    # Fallback (plan premise 5): the public URL, else the host name.
    import os
    import socket

    return os.getenv("FRONTEND_URL", "").strip() or socket.gethostname()


def instance_tag(seed: Optional[str] = None, *, mint: bool = False) -> str:
    """The first 20 bits of ``sha256(installation_id)``, Crockford-encoded.
    ``mint=True`` (issuing only) creates the installation id if it is missing."""
    digest = hashlib.sha256(
        (seed if seed is not None else _installation_seed(mint=mint)).encode()
    ).digest()
    bits20 = int.from_bytes(digest[:3], "big") >> 4
    return _encode_bits(bits20, _TAG_LEN)


def generate_code(tag: str) -> str:
    """A fresh code: the tag, then 100 random bits in four groups of five."""
    value = int.from_bytes(secrets.token_bytes(13), "big") >> (13 * 8 - _SECRET_BITS)
    body = _encode_bits(value, _GROUPS * _GROUP_LEN)
    groups = [body[i : i + _GROUP_LEN] for i in range(0, len(body), _GROUP_LEN)]
    return "-".join([tag, *groups])


def normalise_code(raw: Any) -> str:
    """Upper-case, drop spaces, map I/L→1 and O→0, require the hyphens."""
    if not isinstance(raw, str) or len(raw) > _MAX_RAW_LEN:
        raise CodeMalformed()
    text = re.sub(r"\s+", "", raw).upper().translate(_LOOKALIKES)
    if not _CODE_RE.match(text):
        raise CodeMalformed()
    return text


def parse_code(raw: Any, *, tag: Optional[str] = None) -> str:
    """Normalise and check the instance tag; raises ``CodeMalformed`` /
    ``CodeOtherInstance``."""
    code = normalise_code(raw)
    if code[:_TAG_LEN] != (tag if tag is not None else instance_tag()):
        raise CodeOtherInstance()
    return code


def code_hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def code_ref(h: str) -> str:
    """The audit reference: the first 8 hex of the hash, never the hash."""
    return h[:8]


def _k(kind: str, suffix: str) -> str:
    return f"{KEY_PREFIX}{kind}:{suffix}"


# ---------------------------------------------------------------------------
# Issue and consume
# ---------------------------------------------------------------------------


def issue_code(
    *,
    user_id: Any,
    username: str,
    jti: Optional[str] = None,
    iat_ms: Optional[int] = None,
    now: Optional[Callable[[], datetime]] = None,
    replace_live: bool = True,
) -> IssuedCode:
    """Issue a code for a person, replacing their previous one.

    ``jti`` / ``iat_ms`` name the issuing session for the exchange's re-check;
    a caller without a session passes the issuance time as ``iat_ms`` (#1930).
    ``replace_live=False`` leaves the person's own live code readable and
    their pointer untouched: the new code is independent of it."""
    r = _client()
    issued = (now or (lambda: datetime.now(timezone.utc)))()
    expires = issued + timedelta(seconds=CODE_TTL_SECONDS)
    code = generate_code(instance_tag(mint=True))
    h = code_hash(code)
    payload = json.dumps(
        {
            "user_id": user_id,
            "username": username,
            "jti": jti,
            "iat_ms": iat_ms,
            "issued_at": issued.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    try:
        old = r.register_script(_ISSUE_LUA)(
            keys=[_k("live", h), _k("seen", h), _k("user", str(user_id))],
            args=[
                payload, h, CODE_TTL_SECONDS, TOMBSTONE_TTL_SECONDS, KEY_PREFIX,
                "1" if replace_live else "0",
            ],
            client=r,
        )
    except Exception:
        logger.warning("connect code store write failed")
        raise ConnectUnavailable() from None
    if isinstance(old, bytes):
        old = old.decode()
    return IssuedCode(
        code=code,
        expires_at=expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_in_seconds=CODE_TTL_SECONDS,
        code_ref=code_ref(h),
        replaced_ref=code_ref(old) if old else None,
    )


def consume_code(code: str) -> ConsumeResult:
    """Atomically spend a parsed code. Exactly one caller ever gets ``OK``."""
    r = _client()
    h = code_hash(code)
    try:
        reply = r.register_script(_CONSUME_LUA)(
            keys=[_k("live", h), _k("spent", h), _k("seen", h)],
            args=[TOMBSTONE_TTL_SECONDS],
            client=r,
        )
    except Exception:
        logger.warning("connect code store read failed")
        raise ConnectUnavailable() from None
    reply = [x.decode() if isinstance(x, bytes) else x for x in (reply or [])]
    ref = code_ref(h)
    kind = reply[0] if reply else "unknown"
    if kind == "ok":
        try:
            payload = json.loads(reply[1])
        except (TypeError, ValueError, IndexError):
            logger.warning("connect code payload unreadable")
            return ConsumeResult(ConsumeOutcome.UNKNOWN, ref)
        if not isinstance(payload, dict):
            return ConsumeResult(ConsumeOutcome.UNKNOWN, ref)
        return ConsumeResult(ConsumeOutcome.OK, ref, payload)
    if kind == "spent":
        value = reply[1] if len(reply) > 1 else ""
        return ConsumeResult(
            ConsumeOutcome.REPLACED if value == "replaced" else ConsumeOutcome.USED, ref
        )
    if kind == "expired":
        return ConsumeResult(ConsumeOutcome.EXPIRED, ref)
    return ConsumeResult(ConsumeOutcome.UNKNOWN, ref)


# ---------------------------------------------------------------------------
# The exchange's last two steps: re-check the person, then mint (#1930)
# ---------------------------------------------------------------------------

KEY_DESCRIPTION = "Connected with a one-time code"


class ExchangeRefused(Exception):
    """The exchange refused after the code was spent. ``reason`` is the refusal
    code; ``message`` overrides the caller's wording when set. Already audited
    as ``connect_code_refused`` where the refusal names a person."""

    def __init__(self, status: int, reason: str, message: Optional[str] = None) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class CompletedExchange:
    api_key: str
    key_id: str
    key_name: str
    username: str


def _client_ip(request) -> str:
    return request.client.host if request.client else "unknown"


async def audit_event(request, action: str, *, actor=None, details=None, target_id=None) -> None:
    """One connect audit row. The audit service is resolved per call, so a
    re-imported module is the one written to."""
    from services.platform_audit_service import AuditEventType, platform_audit_service

    await platform_audit_service.log(
        event_type=AuditEventType.MCP_OPERATION,
        event_action=action,
        source="api",
        actor_user=actor,
        actor_ip=_client_ip(request),
        target_type="mcp_key" if target_id else None,
        target_id=target_id,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details=details or {},
    )


def _recheck_person(store, payload: dict) -> tuple[Optional[dict], bool]:
    """The issuer's user row, and whether the issuing session has ended.

    Synchronous on purpose: it runs in the threadpool."""
    import dependencies

    username = payload.get("username")
    if not (isinstance(username, str) and username):
        return None, False
    row = store.get_user_by_username(username)
    if not row:
        return None, False
    revoked = dependencies.is_token_revoked(payload.get("jti")) or dependencies.session_predates_user_revoke(
        {"sub": username, "jti": payload.get("jti"), "iat_ms": payload.get("iat_ms")}
    )
    return row, bool(revoked)


async def _refused(request, reason, status, *, actor=None, code_ref=None, message=None) -> ExchangeRefused:
    await audit_event(
        request,
        "connect_code_refused",
        actor=actor,
        details={"reason": reason, "code_ref": code_ref},
    )
    return ExchangeRefused(status, reason, message)


async def complete_exchange(
    request,
    payload: dict,
    code_ref: str,
    computer_name: str,
    *,
    source: str,
    store=None,
    description: Optional[str] = None,
) -> CompletedExchange:
    """Re-check the person a consumed code names, then mint exactly one
    ``user`` key for them, named after the computer, and audit it.

    ``payload`` is the consumed code's payload; ``source`` is written to the
    ``key_create`` audit row; ``description`` is the minted key's description
    (default: ``KEY_DESCRIPTION``). Scope and owner come from here and the payload,
    never from a request body. Raises ``ExchangeRefused``. ``store`` is the
    database facade (default: ``database.db``)."""
    from fastapi.concurrency import run_in_threadpool

    from dependencies import WORKSPACE_ONLY_DETAIL, is_workspace_only_role
    from db_models import McpApiKeyCreate
    from models import User

    if store is None:
        from database import db as store

    username = payload.get("username")

    # Re-check the person (database and revocation store: off the event loop).
    row, revoked = await run_in_threadpool(_recheck_person, store, payload)
    actor = None
    if row:
        actor = User(
            id=row.get("id"),
            username=row.get("username"),
            email=row.get("email"),
            role=row.get("role") or "user",
        )
    if not row or row.get("suspended_at") or row.get("id") != payload.get("user_id"):
        raise await _refused(request, "connect_code_revoked", 403, actor=actor, code_ref=code_ref)
    if is_workspace_only_role(row.get("role")):
        raise await _refused(
            request, "workspace_only", 403, actor=actor, code_ref=code_ref,
            message=WORKSPACE_ONLY_DETAIL["message"],
        )
    if revoked:
        raise await _refused(request, "connect_code_revoked", 403, actor=actor, code_ref=code_ref)

    # Mint exactly one `user` key for the issuer.
    try:
        minted = await run_in_threadpool(
            store.create_mcp_api_key,
            username,
            McpApiKeyCreate(
                name=computer_name,
                description=KEY_DESCRIPTION if description is None else description,
            ),
        )
    except Exception:
        logger.warning("connect exchange: key mint failed")
        minted = None
    if not minted:
        raise ExchangeRefused(500, "connect_failed")

    await audit_event(
        request,
        "connect_code_exchange",
        actor=actor,
        target_id=minted.id,
        details={"code_ref": code_ref, "key_id": minted.id, "computer_name": computer_name},
    )
    await audit_event(
        request,
        "key_create",
        actor=actor,
        target_id=minted.id,
        details={"name": computer_name, "scope": minted.scope, "agent_name": None, "source": source},
    )
    return CompletedExchange(
        api_key=minted.api_key, key_id=minted.id, key_name=minted.name, username=username
    )


# ---------------------------------------------------------------------------
# The instructions a coding agent reads (CP3)
# ---------------------------------------------------------------------------

_INSTRUCTIONS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_connect_instructions.md")
_INSTANCE_PLACEHOLDER = "{{INSTANCE_URL}}"


def instructions_markdown(instance_url: str) -> str:
    """The connect procedure, static apart from the instance URL. No secret."""
    with open(_INSTRUCTIONS_PATH, encoding="utf-8") as fh:
        template = fh.read()
    return template.replace(_INSTANCE_PLACEHOLDER, instance_url.rstrip("/"))
