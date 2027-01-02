"""
FastAPI dependencies for the Trinity backend.
"""
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, NamedTuple, Optional, Annotated, Tuple
from fastapi import Depends, HTTPException, status, Request, Path
from fastapi.security import OAuth2PasswordBearer
import jwt
from jwt import PyJWTError
from passlib.context import CryptContext
from models import User
from config import SECRET_KEY, ALGORITHM
from database import db
from redis_breaker_util import get_breaker_redis
from utils import read_narrowing
from utils.sign_in_token import SIGN_IN_SCOPE, is_sign_in_grant, looks_like_sign_in_token

logger = logging.getLogger(__name__)

# JWT revocation (#187): a logged-out token's `jti` is stored in Redis until it
# would have expired anyway, so the 7-day token can be killed early. Fail-open
# — if Redis is unreachable the check is skipped (a revoked token would then
# pass until natural expiry), matching the platform-wide fail-open posture; the
# threat (UnderDefense 3.3.4) is Low/CVSS 2.0 and backend restarts already
# rotate SECRET_KEY (invalidating every token).
_JWT_REVOKED_PREFIX = "jwt:revoked:"

# Per-user platform-session cutoff (#3825): "sign this account out everywhere
# else", written when its password is changed. Same shape as the portal cutoff
# below (a per-`jti` blacklist cannot name every token a user holds): one key per
# username holding `{"at": <epoch>, "at_ms": <epoch ms>, "keep": <jti>}`; a
# session token issued at or before the cutoff is refused, except the one `keep`
# names — the fresh token the change handed back to the person who made it.
# Tokens are dated to the millisecond (`iat_ms`) so a sign-in later in the same
# second as the change is not refused; a token dated only by `iat` is refused for
# the whole cutoff second. Event-loopback tokens are not sessions and are exempt.
# Reads fail open like the `jti` check; the TTL outlives the longest token.
_USER_SESSIONS_REVOKED_PREFIX = "trinity:user_sessions_revoked:"

# Bulk portal-session revocation (trinity-enterprise#281): "log this client out
# everywhere, now". A per-`jti` blacklist cannot express it — `jti` is random per
# token and nothing indexes email → issued jtis, so answering "which tokens does
# this email hold?" would need a write-side index maintained at every mint.
#
# Instead store ONE cutoff timestamp per email and reject any portal token issued
# at or before it. O(1) to write, O(1) to check, nothing to enumerate, and it
# covers every mint path by construction — interactive email-OTP sign-in and the
# ent#163 delegated exchange both go through `create_portal_session_token`, so
# neither can be forgotten here (the failure mode a hand-maintained index has).
#
# The TTL is the max session lifetime: a token older than that is expired anyway,
# so the key self-expires exactly when it stops mattering — same bounded-growth
# property as the `jti` blacklist above, no sweep.
#
# Fail-open on Redis, matching #187 and the platform posture. This is deliberate
# and is why revocation is NOT the whole feature: a *blocked* client is refused
# from a durable DB row on the enterprise side, which keeps working with Redis
# down. Revocation is the fast path; the block is the load-bearing one.
_PORTAL_REVOKED_PREFIX = "portal:revoked_before:"


def _portal_revoked_key(email: str) -> str:
    return f"{_PORTAL_REVOKED_PREFIX}{email.strip().lower()}"


def _portal_session_policy() -> tuple:
    """`(idle_seconds, absolute_seconds)` — the sliding-session policy (ent#375).

    Imported lazily: `settings_service` imports `db`, and `dependencies` is
    imported by nearly everything, so a module-level import here would make an
    import cycle out of what is one settings read.
    """
    try:
        from services.settings_service import settings_service
        return settings_service.get_portal_session_policy()
    except Exception:  # pragma: no cover — settings unavailable
        # Auth path: degrade to the shipped policy rather than 500 the request.
        from config import (
            PORTAL_SESSION_ABSOLUTE_DAYS_DEFAULT,
            PORTAL_SESSION_IDLE_DAYS_DEFAULT,
        )
        return (
            int(PORTAL_SESSION_IDLE_DAYS_DEFAULT * 86400),
            int(PORTAL_SESSION_ABSOLUTE_DAYS_DEFAULT * 86400),
        )


def revoke_portal_sessions_for_email(email: str) -> bool:
    """Invalidate every portal session token already issued to ``email``.

    Edition-agnostic primitive: OSS owns the mint, the decode, and this bulk
    revoke; the entitled module decides *when* to call it (same split as the
    ent#163 mint). Returns True when the cutoff was durably written — the caller
    reports an honest outcome rather than claiming success on a Redis outage.
    """
    if not email:
        return False
    r = get_breaker_redis()
    if r is None:
        logger.warning("[auth] portal session revoke skipped — Redis unavailable")
        return False
    # Cutoff is `now`, and the check below rejects `iat <= cutoff`, so a token
    # minted in the same second as the revoke is killed too. For a kill switch,
    # rounding toward revoking is the only safe direction.
    now = int(datetime.now(timezone.utc).timestamp())
    # TTL must outlive the LONGEST-LIVED token this cutoff has to kill, which is
    # the absolute cap — not the idle window and (ent#375) no longer the old flat
    # 12 hours. Getting this wrong resurrects revoked sessions: with sliding
    # sessions capped at 30 days, a 12-hour cutoff evaporates while tokens minted
    # before the revoke are still valid, and the next request sails through
    # because there is no cutoff left to compare against. Read the policy so the
    # TTL tracks the cap automatically instead of restating it.
    _, absolute_s = _portal_session_policy()
    ttl = absolute_s + 60  # + slack for clock skew
    try:
        r.setex(_portal_revoked_key(email), ttl, str(now))
        return True
    except Exception as exc:  # pragma: no cover — fail-open
        logger.warning(f"[auth] revoke_portal_sessions_for_email failed: {exc}")
        return False


def portal_sessions_revoked_at(email: str) -> Optional[int]:
    """The active revocation cutoff for ``email``, or None. Fail-open → None."""
    if not email:
        return None
    r = get_breaker_redis()
    if r is None:
        return None
    try:
        raw = r.get(_portal_revoked_key(email))
    except Exception as exc:  # pragma: no cover — fail-open
        logger.warning(f"[auth] portal_sessions_revoked_at failed: {exc}")
        return None
    if raw is None:
        return None
    try:
        return int(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
    except (ValueError, AttributeError):
        return None


def revoke_token_jti(jti: str, exp_ts: Optional[int]) -> None:
    """Blacklist a token's `jti` until its own expiry (best-effort, fail-open).

    TTL is the token's remaining lifetime, so the key self-expires exactly when
    the token would — no unbounded growth, no separate sweep.
    """
    if not jti:
        return
    r = get_breaker_redis()
    if r is None:
        return
    now = int(datetime.now(timezone.utc).timestamp())
    ttl = (int(exp_ts) - now) if exp_ts else 0
    if ttl <= 0:
        return  # already expired — nothing to revoke
    try:
        r.setex(f"{_JWT_REVOKED_PREFIX}{jti}", ttl, "1")
    except Exception as exc:  # pragma: no cover — fail-open
        logger.warning(f"[auth] revoke_token_jti failed (fail-open): {exc}")


def is_token_revoked(jti: Optional[str]) -> bool:
    """True if this `jti` was revoked via logout. Fail-open → False on no jti
    (legacy token minted before #187) or Redis error."""
    if not jti:
        return False
    r = get_breaker_redis()
    if r is None:
        return False
    try:
        return r.exists(f"{_JWT_REVOKED_PREFIX}{jti}") > 0
    except Exception as exc:  # pragma: no cover — fail-open
        logger.warning(f"[auth] is_token_revoked failed (fail-open): {exc}")
        return False


def _epoch_ms() -> int:
    """Wall-clock epoch milliseconds — the one clock that dates platform tokens
    and the #3825 cutoff, so the two can be compared below one second."""
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def revoke_user_sessions(username: str, keep_jti: Optional[str] = None) -> bool:
    """Refuse every platform session token `username` was issued up to now,
    except `keep_jti` (#3825). True when the cutoff was durably written, so the
    caller can report honestly on a Redis outage."""
    if not username:
        return False
    r = get_breaker_redis()
    if r is None:
        logger.warning("[auth] user session revoke skipped — Redis unavailable")
        return False
    from config import ACCESS_TOKEN_EXPIRE_MINUTES

    now_ms = _epoch_ms()
    try:
        r.setex(
            f"{_USER_SESSIONS_REVOKED_PREFIX}{username}",
            ACCESS_TOKEN_EXPIRE_MINUTES * 60 + 60,  # + slack for clock skew
            json.dumps({"at": now_ms // 1000, "at_ms": now_ms, "keep": keep_jti}),
        )
        return True
    except Exception as exc:  # pragma: no cover — fail-open
        logger.warning(f"[auth] revoke_user_sessions failed: {exc}")
        return False


def session_predates_user_revoke(payload: dict) -> bool:
    """True when this platform token was issued before its user's #3825 cutoff.

    A token with no `iat` (minted before #3825) cannot be shown to post-date the
    cutoff, so it is refused — but only for a user who HAS a cutoff, i.e. who
    changed their password, which is the kill switch it is meant to be.

    Dating: a token with `iat_ms` is refused when issued at or before the
    cutoff's millisecond, so a sign-in later in the same second survives while a
    token minted earlier in that second does not. A token with only `iat`
    (whole seconds — e.g. a caller-supplied `iat`) cannot be placed inside the
    cutoff second, so that whole second is refused: rounding toward revoking.

    An event-loopback token (EVT-001) is not a session: the backend mints one per
    dispatch with `sub` = the provisioned admin, no `iat` and a 5-minute life,
    fenced to one route. Without the exemption an admin password change would
    refuse every event dispatch for the cutoff's whole TTL."""
    if payload.get("scope") == EVENT_LOOPBACK_SCOPE:
        return False
    username = payload.get("sub")
    r = get_breaker_redis() if username else None
    if r is None:
        return False
    try:
        raw = r.get(f"{_USER_SESSIONS_REVOKED_PREFIX}{username}")
        if raw is None:
            return False
        cutoff = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
        at = int(cutoff["at"])
        at_ms = int(cutoff.get("at_ms", at * 1000 + 999))
        keep = cutoff.get("keep")
    except Exception as exc:  # pragma: no cover — fail-open
        logger.warning(f"[auth] session_predates_user_revoke failed (fail-open): {exc}")
        return False
    if keep and payload.get("jti") == keep:
        return False
    iat_ms = payload.get("iat_ms")
    iat = payload.get("iat")
    try:
        if iat_ms is not None:
            return int(iat_ms) <= at_ms
        return iat is None or int(iat) <= at_ms // 1000
    except (TypeError, ValueError):
        return True


pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")
# ent#554 — the same scheme with `auto_error=False`, so a route can accept an
# ANONYMOUS caller and decide for itself. Used by the canvas share view, where
# a `public` link must render with no credential at all while an `authorized`
# link needs to know who is asking.
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl="token", auto_error=False)


def hash_password(password: str) -> str:
    """Hash a password using bcrypt."""
    return pwd_context.hash(password)


def verify_password(plain_password: str, stored_password: str) -> bool:
    """Verify password against stored bcrypt hash.

    Security: Plaintext fallback removed (M-003, 2026-02-23).
    All passwords must be bcrypt hashed.
    """
    try:
        return pwd_context.verify(plain_password, stored_password)
    except Exception:
        # Invalid hash format - reject
        return False


def authenticate_user(username: str, password: str):
    """Authenticate a user by username — or, for the admin, registered email.

    #82 Phase 1: the admin may sign in with the email they registered at
    first-run setup (or via Settings) instead of the fixed 'admin' username.
    When the identifier looks like an email and no username matches, we fall
    back to an email lookup. This is safe for password auth because only an
    account that actually has a password hash can pass `verify_password` below —
    email-code-only users have none, so they can never authenticate this way
    even if matched by email.
    """
    user = db.get_user_by_username(username)
    if not user and username and "@" in username:
        user = db.get_user_by_email(username.strip().lower())
    if not user:
        return False
    if not user.get("password"):
        # No password hash (email-code-only account) — never password-authenticate.
        return False
    if not verify_password(password, user["password"]):
        return False
    return user


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None, mode: str = "prod") -> str:
    """Create a JWT access token.

    Args:
        data: Claims to encode in the token
        expires_delta: Token expiration time
        mode: Authentication mode - "dev" for local login, "prod" for Auth0
    """
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({
        "exp": expire,
        "mode": mode,  # Track auth mode to prevent dev/prod token mixing
        "jti": secrets.token_urlsafe(16),  # #187: per-token id for revocation
    })
    # #3825: dates the token for the per-user session cutoff. A caller that
    # supplies its own `iat` (the portal session, ent#375) keeps it.
    # `iat_ms` dates it below the second, so a sign-in in the same second as a
    # password change is not caught by that change's cutoff. Only when we set
    # `iat` ourselves: a caller-supplied `iat` keeps second precision.
    if "iat" not in to_encode:
        now_ms = _epoch_ms()
        to_encode["iat"] = now_ms // 1000
        to_encode["iat_ms"] = now_ms
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


# Scope marker for the short-lived token issued between password/email
# verification and second-factor completion (enterprise 2FA, #5). A token
# carrying this scope is NOT a valid access token — it only authorizes the
# /api/enterprise/2fa/login/* endpoints.
MFA_CHALLENGE_SCOPE = "mfa_challenge"
MFA_CHALLENGE_EXPIRE_MINUTES = 5


def create_mfa_challenge_token(username: str, mode: str = "prod") -> str:
    """Mint a short-lived challenge token binding a half-authenticated session
    to its eventual login ``mode``. Generic (OSS) — the enterprise module
    decides *whether* to require it; this only encodes it. The carried ``mode``
    is replayed into the final access token so admin/email tokens keep their
    original mode after the second factor."""
    return create_access_token(
        data={"sub": username, "scope": MFA_CHALLENGE_SCOPE},
        expires_delta=timedelta(minutes=MFA_CHALLENGE_EXPIRE_MINUTES),
        mode=mode,
    )


def decode_mfa_challenge(token: str) -> Optional[dict]:
    """Validate a challenge token. Returns ``{"username", "mode"}`` if the
    token is a non-expired challenge token for an existing, non-suspended
    user; ``None`` otherwise. Used by the enterprise 2FA login endpoints to
    resolve the half-authenticated identity before minting the real token."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except (PyJWTError, UnicodeError):
        return None
    if payload.get("scope") != MFA_CHALLENGE_SCOPE:
        return None
    username = payload.get("sub")
    if not username:
        return None
    user = db.get_user_by_username(username)
    if not user or user.get("suspended_at"):
        return None
    return {"username": username, "mode": payload.get("mode", "prod")}


# Scope marker for the Client Portal session token (enterprise `client_portal`,
# epic #78). A portal client is a *verified email*, NOT a `users` row — this
# token carries only the email and is fenced OUT of every platform endpoint
# (get_current_user / decode_token reject it, mirroring MFA_CHALLENGE_SCOPE). It
# only authorizes the entitled portal endpoints, which resolve identity via
# `decode_portal_session`. Edition-agnostic: OSS owns the mint/decode primitive
# + the fence; the enterprise module decides *when* to mint one (after email-code
# verification of a client whose email has a share). No new secret — same
# SECRET_KEY/ALGORITHM, so a backend restart invalidates portal sessions too.
PORTAL_SESSION_SCOPE = "portal_session"

# ent#614 — scope claim on the JWT `event_dispatch_service._get_internal_token`
# mints for the EVT-001 loopback (`POST /api/agents/{subscriber}/task`). Signed
# with the backend-only SECRET_KEY, so — unlike `INTERNAL_API_SECRET`, which the
# scheduler and the MCP server also hold — only the backend can produce one. The
# token may carry a `source_agent` claim the backend derived from an
# agent-originated event; `get_current_user` surfaces it as
# `User.vouched_source_agent` (the identity `resolve_source_agent` checks the
# loopback's `X-Source-Agent` header against) and fences the token to the one
# route it exists for — before #614 it was an unrestricted five-minute admin
# bearer.
EVENT_LOOPBACK_SCOPE = "event_loopback"
EVENT_LOOPBACK_ROUTE = re.compile(r"^/api/agents/[^/]+/task$")


def _loopback_chain_depth(payload: dict) -> Optional[int]:
    """The loopback's signed ``chain_depth`` claim (#2973), or None.

    A non-int or non-positive value reads as absent rather than failing the
    dispatch; only the backend mints this token, so that is a bug, not an attack.
    """
    value = payload.get("chain_depth")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


# RETIRED as a lifetime (ent#375). The session now slides: `_portal_session_policy()`
# supplies an idle window and an absolute cap, and every consumer reads those.
#
# Deleted rather than left at 12: a stale constant beside a live policy is the
# hazard this feature already tripped over once. `revoke_portal_sessions_for_email`
# derived its Redis TTL from it, so extending sessions to 30 days while it still
# said 12 hours would have expired the revoke cutoff 29.5 days before the tokens
# it exists to kill — silently resurrecting revoked sessions. Anything still
# reading a fixed portal lifetime should read the policy instead, and a NameError
# is the right way to find that out.

# --- Delegated portal identity (ent#163) ---------------------------------
#
# A `portal_delegate` MCP key lets a TRUSTED backend assert which of *its* end
# users a request is for, and exchange that assertion for a portal session
# token. It is how a licensee runs their own customer portal against Trinity
# while keeping their own IdP: they already authenticated bob@example.com and
# want Trinity to act as bob, not as the key owner.
#
# Why a dedicated scope rather than reusing `scope='user'`: this capability
# reads another person's chat history. Riding it on an ordinary user key would
# silently turn EVERY user key into a fleet-wide impersonation key. It is
# admin-issued, and revoking the key stops delegation immediately.
#
# Why a mint rather than a per-request `X-On-Behalf-Of` header: a header puts
# impersonation in the auth path of every current *and future* portal endpoint —
# an ambient capability each new route silently inherits. A mint is one
# auditable event, and everything downstream keeps using the portal session
# token it already understands.
#
# Edition-agnostic, exactly like PORTAL_SESSION_SCOPE above: OSS owns the scope,
# the containment fence, and the mint primitive; the entitled module owns the
# endpoint that decides *whether* this email may be delegated. In an OSS-only
# build the fenced path is not registered, so such a key can reach nothing.
PORTAL_DELEGATE_SCOPE = "portal_delegate"

# The ONLY (method, path) a portal_delegate key may reach. Deliberately a single
# exchange route, not a prefix: the minted portal session — not this key — is
# what drives the portal surface afterwards, so this key never needs breadth.
PORTAL_DELEGATE_ALLOWED_ROUTES = {
    ("POST", "/api/enterprise/client-portal/auth/exchange"),
}


# #3404 — HOW a Workspace session was minted, carried as the `minted_by` claim.
# The emailed-code sign-in and the ent#163 delegated exchange mint the same
# token, so without it a session a `portal_delegate` key asserted was read as
# the person's own proof. One decision reads it: whether the session may
# self-approve a gated skill (`PortalPrincipal.self_approves`), which only
# `PORTAL_MINT_OTP` may — an allowlist, so a token with no claim (minted before
# this shipped, or by a caller that did not say) is unproven too.
PORTAL_MINT_OTP = "otp"
PORTAL_MINT_DELEGATE = "delegate"


def create_portal_session_token(
    email: str, mode: str = "prod", session_start: Optional[int] = None,
    minted_by: Optional[str] = None, interactive: bool = False,
) -> str:
    """Mint a Workspace session token for a verified email. Carries no ``sub``
    (no platform identity) — only the email + the portal scope.

    ``interactive`` (trinity-enterprise#1107 ruling A, the portal half): the
    Workspace SPA declares itself on the emailed-code verify (``"client":
    "web"``), and only such a session carries ``interactive: true`` — the
    session the terms gate asks (`services/terms_gate.enforce_portal_session`).
    A token minted without it — a harness, a delegate-minted embedding — is
    never asked, exactly as a platform JWT without the claim is not.

    Carries an explicit ``iat`` so bulk revocation (ent#281) can date the token
    against the per-email cutoff. Set here rather than in ``create_access_token``
    to keep the claim set of every other token type unchanged.

    ent#375 — the session SLIDES, so two clocks are needed and ``iat`` can only
    be one of them. ``iat`` moves on every rotation (it is what the revoke cutoff
    dates against, so it MUST move, otherwise a rotated token would look older
    than the revoke that should have killed it). ``sst`` — session start — is
    carried through rotations unchanged and is what the absolute cap measures
    from. With only ``iat``, rotation would reset the cap on every request and
    the session would live forever, which is the one thing an absolute cap
    exists to prevent.

    ``exp`` is the idle deadline, additionally clamped to the absolute cap so a
    token can never advertise a validity its own session no longer has.
    """
    now = int(datetime.now(timezone.utc).timestamp())
    start = int(session_start) if session_start else now
    idle_s, absolute_s = _portal_session_policy()

    idle_deadline = now + idle_s
    absolute_deadline = start + absolute_s
    expires_in = max(1, min(idle_deadline, absolute_deadline) - now)

    data = {
        "scope": PORTAL_SESSION_SCOPE,
        "email": email.lower(),
        "iat": now,
        "sst": start,
    }
    if minted_by:
        data["minted_by"] = minted_by  # #3404
    if interactive:
        data["interactive"] = True  # ent#1107 ruling A
    return create_access_token(
        data=data,
        expires_delta=timedelta(seconds=expires_in),
        mode=mode,
    )


def portal_session_minted_by(token: str) -> Optional[str]:
    """The `minted_by` claim of a portal session token, or None (#3404).

    Says nothing about validity — `decode_portal_session` decides that; call
    this only on a token it accepted. None for a token that carries no claim.
    """
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except (PyJWTError, UnicodeError):
        return None
    if payload.get("scope") != PORTAL_SESSION_SCOPE:
        return None
    minted_by = payload.get("minted_by")
    return minted_by if isinstance(minted_by, str) and minted_by else None


def portal_session_is_interactive(token: str) -> bool:
    """Does this portal session carry the SPA's ``interactive`` claim
    (ent#1107 ruling A)? Says nothing about validity — call it only on a
    token `decode_portal_session` accepted. False for a token without it."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except (PyJWTError, UnicodeError):
        return False
    return payload.get("scope") == PORTAL_SESSION_SCOPE and payload.get("interactive") is True


def decode_portal_session(token: str) -> Optional[str]:
    """Validate a portal session token. Returns the verified email if the token
    is a non-expired, non-revoked portal-scoped token; ``None`` otherwise. Used
    by the entitled portal endpoints to resolve the client identity."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except (PyJWTError, UnicodeError):
        return None
    if payload.get("scope") != PORTAL_SESSION_SCOPE:
        return None
    if is_token_revoked(payload.get("jti")):
        return None
    email = payload.get("email")
    if not email:
        return None
    email = email.lower()

    # ent#281 bulk revoke: reject anything issued at or before the cutoff.
    cutoff = portal_sessions_revoked_at(email)
    if cutoff is not None:
        iat = payload.get("iat")
        # A token with no `iat` cannot be dated, so it cannot be shown to
        # post-date the revoke — treat it as revoked. Fail CLOSED here, unlike
        # the Redis read above: the only tokens this affects are ones minted
        # before ent#281 shipped (all expired within
        # PORTAL_SESSION_EXPIRE_HOURS of the upgrade), and only for an email an
        # operator has actively revoked. Letting an undatable token survive an
        # explicit kill switch is the worse failure.
        if iat is None:
            return None
        try:
            if int(iat) <= cutoff:
                return None
        except (TypeError, ValueError):
            return None  # malformed `iat` — same reasoning as missing

    # ent#375 absolute cap. `exp` is clamped to it at mint, so this is redundant
    # for a token minted under the CURRENT policy — and load-bearing for one
    # minted under a wider policy that an operator has since narrowed. Enforcing
    # it on read is what makes shortening the cap take effect immediately
    # instead of only for sessions started afterwards.
    #
    # A token with no `sst` predates ent#375. Fall back to `iat`: those tokens
    # were minted under the flat 12-hour lifetime and have already expired, so
    # the fallback is unreachable in practice and cannot widen anything.
    _, absolute_s = _portal_session_policy()
    started = payload.get("sst", payload.get("iat"))
    if started is not None:
        try:
            if int(started) + absolute_s <= int(datetime.now(timezone.utc).timestamp()):
                return None
        except (TypeError, ValueError):
            return None
    return email


def portal_session_needs_rotation(token: str) -> bool:
    """True when `token` is far enough into its idle window to be worth
    re-minting (ent#375).

    Pure and side-effect-free — a caller can ask without committing to rotate.
    Rotating on every request would revoke a token that concurrent in-flight
    requests are still carrying; rotating only past the threshold keeps that
    window rare.
    """
    from config import PORTAL_SESSION_ROTATE_AFTER_FRACTION

    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except (PyJWTError, UnicodeError):
        return False
    if payload.get("scope") != PORTAL_SESSION_SCOPE:
        return False
    iat = payload.get("iat")
    if iat is None:
        return False
    idle_s, _ = _portal_session_policy()
    try:
        age = int(datetime.now(timezone.utc).timestamp()) - int(iat)
    except (TypeError, ValueError):
        return False
    return age >= idle_s * PORTAL_SESSION_ROTATE_AFTER_FRACTION


def renew_portal_session(token: str) -> Optional[str]:
    """Rotate a live Workspace session token, or None if it may not be renewed.

    Renewal is a NEW grant, so it is held to a stricter standard than reading an
    existing one:

    * **Fails CLOSED on the revocation store.** `is_token_revoked` and
      `portal_sessions_revoked_at` both fail OPEN — correct for a read (a Redis
      blip must not sign every client out), indefensible for a mint. Failing open
      here would hand a *fresh* token to a session an operator just killed, and
      the new token post-dates the cutoff, so the kill would not re-apply when
      Redis came back: one blip at the wrong moment permanently resurrects a
      revoked session. The issue calls this out and it is the sharpest edge in
      the feature.
    * **Never extends past the absolute cap.** `sst` is carried through
      unchanged, so the cap measures from the original sign-in however many
      rotations have happened.
    * **Revokes the token it replaces**, after a short grace, so a superseded
      token is not left independently valid for its full remaining lifetime.

    Returns the new token; None means "do not renew" and the caller keeps
    serving the request with the existing one (renewal is opportunistic — a
    failed renewal must never break a request that was otherwise authorised).
    """
    from config import PORTAL_SESSION_ROTATION_GRACE_SECONDS

    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except (PyJWTError, UnicodeError):
        return None
    if payload.get("scope") != PORTAL_SESSION_SCOPE:
        return None
    email = payload.get("email")
    if not email:
        return None
    email = email.lower()

    # --- fail-CLOSED revocation checks -------------------------------------
    r = get_breaker_redis()
    if r is None:
        return None  # cannot verify -> do not mint
    jti = payload.get("jti")
    try:
        if jti and r.exists(f"{_JWT_REVOKED_PREFIX}{jti}") > 0:
            return None
        raw_cutoff = r.get(_portal_revoked_key(email))
    except Exception as exc:
        logger.warning(f"[auth] renew_portal_session: revocation read failed, refusing: {exc}")
        return None

    iat = payload.get("iat")
    if raw_cutoff is not None:
        try:
            cutoff = int(raw_cutoff.decode() if isinstance(raw_cutoff, (bytes, bytearray)) else raw_cutoff)
        except (ValueError, AttributeError):
            return None  # unreadable cutoff -> assume revoked
        if iat is None:
            return None
        try:
            if int(iat) <= cutoff:
                return None
        except (TypeError, ValueError):
            return None

    # --- absolute cap -------------------------------------------------------
    now = int(datetime.now(timezone.utc).timestamp())
    _, absolute_s = _portal_session_policy()
    started = payload.get("sst", iat)
    if started is None:
        return None
    try:
        started = int(started)
    except (TypeError, ValueError):
        return None
    if started + absolute_s <= now:
        return None  # capped out — a fresh sign-in is required

    # #3404: `minted_by` is carried through like `sst` — using a session must
    # not turn a delegate-minted one into the person's own (or back).
    minted_by = payload.get("minted_by")
    new_token = create_portal_session_token(
        email, session_start=started,
        minted_by=minted_by if isinstance(minted_by, str) else None,
        # ent#1107: a visit stays a visit across rotation, and a bare token
        # stays bare — the claim is the client's declaration at sign-in.
        interactive=payload.get("interactive") is True)

    # Retire the old jti, but only after a grace: requests already in flight are
    # still carrying it, and a hard revoke here would 401 them mid-rotation.
    if jti:
        try:
            r.setex(
                f"{_JWT_REVOKED_PREFIX}{jti}",
                PORTAL_SESSION_ROTATION_GRACE_SECONDS,
                "1",
            )
        except Exception as exc:  # pragma: no cover
            # Best-effort: the superseded token still expires on its own `exp`.
            logger.warning(f"[auth] renew_portal_session: could not retire old jti: {exc}")

    return new_token


def decode_token(token: str) -> Optional[dict]:
    """
    Decode a JWT token without FastAPI dependency.

    Returns the token payload with user info if valid, None if invalid.
    Useful for WebSocket authentication where Depends() doesn't work.

    It is the shared socket-door decoder, so it applies the same account-state
    checks as `get_current_user`: a deactivated account is refused here too
    (abilityai/trinity-enterprise#863).

    Returns:
        dict with keys: sub, email, role, exp, mode (if valid)
        None if token is invalid or expired, or the account is missing or
        deactivated
    """
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username = payload.get("sub")
        if not username:
            return None

        # #5 — a half-authenticated 2FA challenge token is not a session token.
        if payload.get("scope") == MFA_CHALLENGE_SCOPE:
            return None

        # #78 — a Client Portal session token is not a platform session. It only
        # authorizes the entitled portal endpoints (via decode_portal_session).
        if payload.get("scope") == PORTAL_SESSION_SCOPE:
            return None

        # #187 — a token revoked via logout is no longer valid (also for WS).
        if is_token_revoked(payload.get("jti")):
            return None
        # #3825 — nor one issued before the user changed their password.
        if session_predates_user_revoke(payload):
            return None

        # Get full user record from database
        user = db.get_user_by_username(username)
        if not user:
            return None

        # #995 — a deactivated account is refused at the socket doors as at
        # get_current_user (abilityai/trinity-enterprise#863).
        if user.get("suspended_at"):
            return None

        return {
            "sub": username,
            "email": user.get("email"),
            "role": user.get("role"),
            "exp": payload.get("exp"),
            "mode": payload.get("mode")
        }
    except (PyJWTError, UnicodeError):
        return None


async def get_current_user(request: Request, token: str = Depends(oauth2_scheme)) -> User:
    """
    FastAPI dependency to get the current authenticated user.

    Validates JWT token OR MCP API key and returns User object.

    trinity-enterprise#837 — this is the OPERATOR door, so it also enforces the
    operator floor (`enforce_operator_floor`): a Workspace-only principal is
    refused here, on every route that authenticates through it, unless the route
    is marked `@workspace_route` or is an agent's own runtime surface. The
    Workspace doors resolve the credential through
    `resolve_platform_user_unfloored` instead.
    """
    user = await resolve_platform_user_unfloored(request, token)
    enforce_operator_floor(request, user)
    await admit_act_as(request, user)
    return user


# trinity-enterprise#1024 — an admin's user MCP key acting on behalf of an agent.
#
# Operator ruling (2026-10-30): "admin user key should be able to do whatever it
# wants." The agent-identity routes take their identity from the KEY so nothing
# can be spoofed; this keeps that rule for every principal but one, and makes
# the exception explicit rather than inferred from a path: the MCP sends this
# header only when the caller names `agent_name`, and it is admitted only for a
# `user`-scoped MCP key whose user is an admin. Everyone else who sends it gets a
# named 403 saying why — never a silent fall-through to their own identity.
ACT_AS_HEADER = "X-Trinity-Act-As-Agent"
_ACT_AS_MAX_LEN = 128

_ACT_AS_REFUSALS = {
    "agent": "An agent key acts only as its own agent.",
    "system": "The system key acts only as trinity-system.",
    "connector": "A connector key is an end user's key and cannot act as an agent.",
    "portal_delegate": "A portal_delegate key cannot act as an agent.",
    "ops": "An ops key cannot act as an agent.",
    "anonymous": "An anonymous session cannot act as an agent.",
}


def act_as_agent_of(current_user) -> Optional[str]:
    """The agent this request acts on behalf of (ent#1024), or None."""
    agent = getattr(current_user, "_act_as_agent", None)
    return agent if isinstance(agent, str) and agent else None


def _act_as_refusal(user) -> Optional[str]:
    """None when `user` may act on behalf of an agent; else why not."""
    scope = getattr(user, "mcp_scope", _SCOPE_ABSENT)
    if scope is _SCOPE_ABSENT or scope is None:
        return ("A browser session acts as its person. Use an admin's user-scoped "
                "MCP key to act on behalf of an agent.")
    if scope != "user":
        return _ACT_AS_REFUSALS.get(scope, f"A '{scope}' key cannot act on behalf of an agent.")
    if (getattr(user, "agent_name", None) or getattr(user, "connector_agent", None)
            or getattr(user, "portal_delegate", False)):
        return "This key is bound to an agent and cannot act on behalf of another."
    if getattr(user, "role", None) != "admin":
        return ("Only an admin's user key can act on behalf of an agent; "
                "this key's user is not an admin.")
    return None


async def admit_act_as(request: Request, user: User) -> None:
    """Admit `X-Trinity-Act-As-Agent` for an admin's user-scoped MCP key, or
    refuse it with a named 403 (ent#1024). No header: nothing happens.

    An admitted request writes ONE audit row naming both the acting user and the
    agent, so an admin acting as an agent is never indistinguishable from the
    agent itself. Best-effort, like every audit write: the request stands if the
    row cannot be written. Whether the agent exists is the route's question —
    its own access dependency answers the uniform 404 (Invariant #8)."""
    headers = getattr(request, "headers", None)
    raw = headers.get(ACT_AS_HEADER) if headers is not None else None
    if raw is None:
        return
    name = raw.strip()
    if not name or len(name) > _ACT_AS_MAX_LEN:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "act_as_invalid",
                    "message": f"{ACT_AS_HEADER} must name one agent (1-{_ACT_AS_MAX_LEN} characters)."},
        )
    why = _act_as_refusal(user)
    if why is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "act_as_not_permitted", "message": why},
        )
    user._act_as_agent = name
    try:
        from services.platform_audit_service import AuditEventType, platform_audit_service
        await platform_audit_service.log(
            event_type=AuditEventType.AUTHORIZATION,
            event_action="acted_as_agent",
            source="mcp",
            actor_user=user,
            actor_agent_name=name,
            mcp_key_id=getattr(user, "mcp_key_id", None),
            mcp_key_name=getattr(user, "mcp_key_name", None),
            target_type="agent",
            target_id=name,
            details={"agent_name": name, "acted_by": f"user:{user.id}",
                     "method": request.method.upper(), "path": request.scope.get("path")},
        )
    except Exception:  # noqa: BLE001 — an audit write never fails the request
        logger.warning("[ent#1024] acted_as_agent audit row skipped", exc_info=True)


async def resolve_platform_user_unfloored(request: Request, token: str) -> User:
    """Resolve a platform credential (JWT or MCP API key) to its `User`.

    Every scope fence below applies; the operator floor does NOT (ent#837). Only
    the Workspace doors call this directly — `get_portal_principal`, the rooms
    principal and the Workspace voice start — because the Workspace is exactly
    where a Workspace-only member belongs. Every other caller goes through
    `get_current_user`. `test_837_workspace_only_floor.py` pins the caller set,
    so a new door is a reviewed edit rather than a quiet way around the floor.

    trinity-enterprise#1054 — the terms-acceptance gate (`services/terms_gate.py`)
    is consulted HERE, once, after the credential is fully resolved: this is the
    one function every door shares, so a Workspace-only person who has not
    accepted the current terms is refused on all of them (403 `terms_required`),
    and a route the person must reach before accepting is marked `@terms_route`.
    Since ent#1107 every role is gated — on a session the SPA declared
    interactive (`User.interactive_session`); a key, a bare token and an
    agent's credential are untouched.
    """
    user = await _resolve_platform_credential(request, token)
    from services import terms_gate  # late: the seam imports this module's marker
    terms_gate.enforce(request, user)
    return user


async def _resolve_platform_credential(request: Request, token: str) -> User:
    """The credential resolution itself — every scope fence, the revocation and
    suspension checks — with no gate on top. Only `resolve_platform_user_unfloored`
    calls this; the gate it adds is the reason the body is split out."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    # trinity-enterprise#1752: a sign-in token is neither a JWT nor a key. It is
    # decided here, whole, and opens only the routes of its permissions.
    if looks_like_sign_in_token(token):
        from services import mcp_sign_in_gate
        user, permissions = mcp_sign_in_gate.resolve_principal(request, token)
        mcp_sign_in_gate.enforce_routes(request, user.username, permissions)
        return user

    # Try JWT token first
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception

        # #5 — reject a 2FA challenge token used as a session token. It only
        # authorizes /api/enterprise/2fa/login/*; the second factor must be
        # completed there to obtain a real access token.
        if payload.get("scope") == MFA_CHALLENGE_SCOPE:
            raise credentials_exception

        # #78 — a Client Portal session token is fenced OUT of every platform
        # endpoint. It carries no `sub` (so the check below would reject it
        # anyway), but reject explicitly so a portal token can never resolve to
        # a platform principal even if the claim shape changes.
        if payload.get("scope") == PORTAL_SESSION_SCOPE:
            raise credentials_exception

        # ent#614 — the EVT-001 loopback token is single-purpose: it may reach
        # ONLY `POST /api/agents/{subscriber}/task`. Fenced here at the auth
        # entry point (the connector / portal_delegate pattern below) so a
        # leaked loopback bearer is not a five-minute admin session.
        # #3102 — every fence here reads scope["path"], the path the router
        # dispatched. request.url is rebuilt from the Host header, so a Host
        # carrying "/" or "?" makes request.url.path name a different route.
        loopback = payload.get("scope") == EVENT_LOOPBACK_SCOPE
        if loopback and (
            request.method.upper() != "POST"
            or not EVENT_LOOPBACK_ROUTE.match(request.scope["path"])
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Event-loopback tokens may only dispatch a subscriber task",
            )

        # #187 — reject a token revoked via logout.
        if is_token_revoked(payload.get("jti")):
            raise credentials_exception
        # #3825 — reject a session issued before the user changed their password.
        if session_predates_user_revoke(payload):
            raise credentials_exception

        user = db.get_user_by_username(username)
        if user is None:
            raise credentials_exception

        # #995 — deactivation primitive: reject suspended users here, so
        # setting users.suspended_at invalidates live tokens on the next
        # request (not only new logins). Edition-agnostic; only the
        # enterprise user-management knob sets/clears the column.
        if user.get("suspended_at"):
            raise credentials_exception

        return User(
            id=user["id"],
            username=user["username"],
            email=user.get("email"),
            role=user["role"],
            # ent#614: only a loopback token carries this, and only when the
            # backend derived the source from an agent-originated event.
            vouched_source_agent=(payload.get("source_agent") or None) if loopback else None,
            # #2973: SECRET_KEY-signed, so only the backend could have set it.
            loopback_chain_depth=_loopback_chain_depth(payload) if loopback else None,
            # trinity-enterprise#751: never a person, whatever the token resolves to.
            is_event_loopback=bool(loopback),
            # trinity-enterprise#1107: the session the SPA declared at sign-in.
            interactive_session=bool(payload.get("interactive")) and not loopback,
        )
    except (PyJWTError, UnicodeError):
        # JWT failed, try MCP API key
        pass

    # Try MCP API key authentication
    mcp_key_info = db.validate_mcp_api_key(token)
    if mcp_key_info:  # validate_mcp_api_key returns dict if valid, None if invalid
        user_email = mcp_key_info.get("user_email")
        user_id = mcp_key_info.get("user_id")  # This is actually username, not DB id

        # Get full user record - try email first, then username
        # Note: user_id from MCP key is the username string, not the database id
        user = db.get_user_by_email(user_email) if user_email else db.get_user_by_username(user_id)
        if user and not user.get("suspended_at"):  # #995 — suspended users blocked here too
            # For agent-scoped keys, include the agent_name
            scope = mcp_key_info.get("scope")
            if scope == SIGN_IN_SCOPE:  # trinity-enterprise#1752: a sign-in's, never a key's
                raise credentials_exception
            agent_name = mcp_key_info.get("agent_name") if scope == "agent" else None
            # Connector-scoped keys: consumption-only principal fenced to one
            # agent (see _enforce_connector_scope). The key is minted by an
            # entitled module; core only recognizes + enforces the scope.
            connector_agent = mcp_key_info.get("agent_name") if scope == "connector" else None
            # #5227: the fence below is built from the key's agent, so a connector
            # key with none would not be fenced at all. No mint writes one.
            if scope == "connector" and not connector_agent:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="This connector key is not bound to an agent",
                )
            # ent#163: a delegated-portal key is fenced to the single exchange
            # route. Enforced HERE at the one auth entry point — not only in the
            # portal router — for the same reason as the connector fence above:
            # this principal resolves to the key OWNER, so any endpoint doing an
            # inline access check would otherwise treat it as that human. The
            # key's whole job is to mint a portal session; it never needs to
            # reach anything else, including the portal endpoints themselves.
            portal_delegate = scope == PORTAL_DELEGATE_SCOPE
            if portal_delegate and (
                (request.method.upper(), request.scope["path"]) not in PORTAL_DELEGATE_ALLOWED_ROUTES
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        "Portal delegate keys may only exchange an end-user email "
                        "for a portal session"
                    ),
                )
            if connector_agent:
                # Central containment (ent#46): a connector key may reach ONLY
                # its bound agent's chat + connector playbook list. Enforced here
                # at the single auth entry point — NOT only in the agent path-
                # deps — so the many endpoints that do inline access checks (and
                # resolve this principal to the owner) can't be reached by a
                # leaked connector snippet. The allowlist is the exact set of
                # backend routes the connector MCP tools call.
                # trinity-enterprise#1412: a run that outlasts the tool call is
                # named by a receipt and read later, so the key also reaches the
                # read of its own claim (`/connector/receipt`) and the read of a
                # run it started (`/connector/result`, served by an edition;
                # absent, the path answers 404). Both take their id as a query
                # value: the set stays exact paths, never a prefix.
                allowed = {
                    ("POST", f"/api/agents/{connector_agent}/chat"),
                    ("GET", f"/api/agents/{connector_agent}/connector/playbooks"),
                    ("GET", f"/api/agents/{connector_agent}/connector/receipt"),
                    ("GET", f"/api/agents/{connector_agent}/connector/result"),
                }
                if (request.method.upper(), request.scope["path"]) not in allowed:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Connector keys may only chat their bound agent and list its playbooks",
                    )
            # trinity-enterprise#69: ephemeral ("ghost") agent containment.
            # An agent-scoped key resolves to the OWNER user on REST — for a
            # ghost running an arbitrary/untrusted workspace that breadth is a
            # fleet skeleton key (prompt-injected ghost reads sibling files,
            # drives schedules, spawns agents). Fence it here at the single
            # auth entry point, keyed off the agent row's is_ephemeral flag
            # (the flag dies with the ghost — no key-schema change, and
            # heartbeat/report/callback auth keeps working since scope stays
            # "agent").
            if agent_name:
                _enforce_ephemeral_key_fence(request, agent_name)
            # #2323 — bounded ops credential. Enforced here for the same reason
            # as the connector and portal_delegate fences above: this principal
            # resolves to the key OWNER, so any endpoint doing an inline access
            # check would otherwise treat it as that human.
            if scope == OPS_SCOPE:
                _enforce_ops_key_owner(user)
                _enforce_ops_key_fence(request)
            # #3180 — the bounded write tier: listed route, marked handler, and an
            # owner who is still an admin (it dies with its owner on every route).
            if scope == OPS_WRITE_SCOPE:
                _enforce_ops_write_key_fence(request, user)
            principal = User(
                id=user["id"],
                username=user["username"],
                email=user.get("email"),
                role=user["role"],
                agent_name=agent_name,
                connector_agent=connector_agent,
                portal_delegate=portal_delegate,
                # #1854: carry the RAW scope, unconditionally. Every field above
                # is set only for its own scope, so a principal outside those
                # three (today: `user`, `system`; tomorrow: whatever a future PR
                # adds to this free-text column) is indistinguishable from a
                # browser session downstream. `reject_non_interactive_principal`
                # allowlists on this being None, so a NULL scope column must
                # NOT read as "interactive" — coerce it the same way
                # `validate_mcp_api_key` does.
                mcp_scope=scope or "user",
                # #2323 — the key identity `validate_mcp_api_key` already
                # returned and this constructor already discarded. Derived from
                # the PRESENTED bearer, so it is the one trustworthy answer to
                # "which credential did this"; the `X-MCP-Key-Id` header that
                # previously fed the audit log is client-supplied and validated
                # nowhere.
                mcp_key_id=mcp_key_info.get("key_id"),
                mcp_key_name=mcp_key_info.get("key_name"),
            )
            record_acting_turn(request, principal)
            # PR #3778 review: for EVERY agent key, header or not — the fence
            # judges a header-less request by the ledger (`restricted_agent_turn`),
            # so a curl with the agent's key cannot skip it by omitting the header.
            _enforce_standing_work_fence(request, principal)
            return principal

    # Both JWT and MCP key failed
    raise credentials_exception


# trinity-enterprise#69: the exact backend surface an EPHEMERAL agent's own
# key may reach — liveness, terminal delivery, structured output, and
# self-identity. Everything else (sibling files/chat/schedules/credentials,
# agent creation → chain-spawn) is 403. `{name}` groups must equal the key's
# own agent. Kept deliberately tiny; widen only with a recorded decision.
_EPHEMERAL_ALLOWED_ROUTES = (
    ("POST", re.compile(r"^/api/agents/(?P<name>[^/]+)/heartbeat$")),
    ("POST", re.compile(r"^/api/agents/(?P<name>[^/]+)/executions/[^/]+/result$")),
    ("POST", re.compile(r"^/api/agents/(?P<name>[^/]+)/reports$")),
    ("POST", re.compile(r"^/api/notifications$")),
    ("GET", re.compile(r"^/api/agents/(?P<name>[^/]+)$")),
    ("GET", re.compile(r"^/api/agents/(?P<name>[^/]+)/info$")),
    # trinity-enterprise#1278: the in-container credential helper's fetch of
    # a short-lived token for the agent's own repo. A broker-mode container
    # holds no baked token, so without this route it has no git credential.
    ("GET", re.compile(r"^/api/agents/(?P<name>[^/]+)/git/token$")),
)



async def get_optional_user(
    request: Request, token: str = Depends(oauth2_scheme_optional)
) -> Optional[User]:
    """The current user, or None when the caller presented no usable credential.

    ent#554. Delegates to `get_current_user` rather than re-implementing any of
    it: there is exactly one place that decides what a credential means, and a
    second one that merely agreed today is how an auth bypass gets written.

    A PRESENT-but-invalid credential also reads as None rather than 401. That is
    right for the one caller — a `public` share link must render for a stranger,
    including one whose session merely expired — and it is safe because every
    route using this makes its own authorization decision afterwards. Do not
    reach for it on a route that would otherwise have required auth.

    The operator floor (ent#837) refuses a Workspace-only principal here too, so
    on an unmarked route a `user` reads as None, an anonymous visitor. The shared
    canvas route is marked `@workspace_route` for exactly that reason: an
    `authorized` link must still recognise the member it was shared with.
    """
    if not token:
        return None
    try:
        return await get_current_user(request, token)
    except HTTPException:
        return None


async def get_user_or_anonymous(
    request: Request, token: str = Depends(oauth2_scheme_optional)
) -> Optional[User]:
    """The current user, or None when no Trinity credential was recognised.

    abilityai/trinity-enterprise#679. The sibling of :func:`get_optional_user`
    for a route that must serve a caller holding a credential of a DIFFERENT
    kind — the A2A inbound door, where an x402 payment token arrives in
    `Authorization: Bearer` and is not a Trinity credential at all. Same
    delegate-never-reimplement rule: `get_current_user` stays the only place
    that decides what a Trinity credential means.

    The difference from `get_optional_user` is the one that matters: **only a
    401 degrades to None.** A 403 is RE-RAISED, so a credential that WAS
    recognised and then fenced — a connector key outside its scope, an
    ephemeral agent key off its allow-list — keeps its refusal instead of
    silently becoming an anonymous caller who may pay its way in. Collapsing
    403 into None here would turn every containment fence in `get_current_user`
    into a downgrade to the payment path.

    Like `get_optional_user`, this is only safe on a route that makes its own
    authorization decision for the `None` case. `routers/a2a.py::a2a_jsonrpc`
    answers today's 401 bytes unless the agent is both A2A-exposed and priced.
    """
    if not token:
        return None
    try:
        return await get_current_user(request, token)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            return None
        raise


def _enforce_ephemeral_key_fence(request: Request, agent_name: str) -> None:
    """Containment fence for ephemeral agents' own keys (trinity-enterprise#69).

    Mirrors the connector fence above: enforced at the single auth entry
    point so inline-access endpoints (which resolve agent keys to the owner)
    can't be reached by a hostile ghost workspace. Fail-open on a DB read
    error — the fence is a hardening layer, and a transient DB failure must
    not take down heartbeats fleet-wide.
    """
    try:
        info = db.get_agent_ephemeral_info(agent_name)
    except Exception:
        return
    if not isinstance(info, dict) or not info.get("is_ephemeral"):
        return
    if _is_own_runtime_route(request, agent_name, _EPHEMERAL_ALLOWED_ROUTES):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Ephemeral agent keys are restricted to heartbeat, result delivery, reports, notifications, and self-info",
    )


def _is_own_runtime_route(request: Request, agent_name: str, routes) -> bool:
    """True when the routed path matches one of `routes` and any `{name}` it
    names is `agent_name` itself, carried as a parameter of the route that
    matched. A static route registered ahead of `/{agent_name}` spells a name
    in its path without carrying one (`GET /api/agents/slots` for an agent
    named `slots`), so it is never the agent's own. Reads the routed path,
    never the Host-built URL (#3102)."""
    method = request.method.upper()
    path = request.scope["path"]
    for allowed_method, pattern in routes:
        if method != allowed_method:
            continue
        match = pattern.fullmatch(path)
        if match:
            bound_name = match.groupdict().get("name")
            if bound_name is None:
                return True
            if bound_name == agent_name and agent_name in request.path_params.values():
                return True
    return False


# --------------------------------------------------------------------------- #
# trinity-enterprise#837 — the operator floor: the `user` rung is Workspace-only.
# --------------------------------------------------------------------------- #
# Ruled 2026-10-07: platform role `user` means a member who works with agents
# through the Workspace; the operator UI starts at `operator`. No new role —
# ROLE_HIERARCHY is unchanged, and a role outside it ranks below `user`.
#
# The floor lives in `get_current_user`, the door every operator route
# authenticates through, for the reason the fences above live there: a rule on
# the routes someone remembered is open on every route they did not (#1890
# moved the agent refusal into the admin gates after five incidents). It covers
# OSS and enterprise routes alike and fails CLOSED on a route added tomorrow — a
# Workspace feature that calls an unmarked operator route 403s for a `user`,
# which is the safe direction for a boundary.
#
# Two exceptions, both explicit:
#   * an interactive session (the SPA's JWT) on a route marked
#     `@workspace_route("<reason>")` — an operator-side route the Workspace
#     itself calls. The mark sits on the handler and is read from
#     `scope["route"].endpoint`, so the decision is next to the route, survives
#     a path rename, and an enterprise route opts in the same way without OSS
#     naming it. A key — even the person's own `user`-scoped one, minted before
#     the upgrade and no longer listable or revocable by them — does not pass:
#     the Workspace's own doors are where a key scripts the Workspace;
#   * an agent whose owner is Workspace-only, on its own runtime surface — an
#     agent never exceeds its owner (Decision 2). Everything else it did is
#     refused until an admin raises the owner's role (there is no ownership
#     transfer).
#
# The refusal depends only on the principal and the matched route, never on
# whether an addressed agent exists, so it discloses nothing (Invariant #8).
WORKSPACE_ONLY_DETAIL = {
    "code": "workspace_only",
    "message": "This account works in the Workspace. Open /workspace.",
}

WORKSPACE_ROUTE_ATTR = "__trinity_workspace_route__"

# The ephemeral set (liveness, result delivery, reports, notifications,
# self-info) plus the agent's own asks and the skill-gate check. The in-container
# hook reads a refused check as "no verdict" and falls back to the marker, which
# fails CLOSED for a gated skill, so the check stays reachable.
_AGENT_SELF_ROUTES = _EPHEMERAL_ALLOWED_ROUTES + (
    ("POST", re.compile(r"^/api/agents/(?P<name>[^/]+)/operator-queue$")),
    ("GET", re.compile(r"^/api/agents/(?P<name>[^/]+)/operator-queue/[^/]+$")),
    ("POST", re.compile(r"^/api/skill-gate/check$")),
)


def workspace_route(reason: str):
    """Mark an operator-side route the Workspace calls (ent#837).

    Sets an attribute on the function and returns the function itself, so
    FastAPI sees the same signature. Keep it BELOW the route decorator (the
    route census checks this), so a future version that wraps the function
    cannot leave the registered one unmarked::

        @router.get("/me/preferences")
        @workspace_route("the Workspace conversation reads the viewer's preferences")
        async def get_my_preferences(current_user: User = Depends(get_current_user)):
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("workspace_route needs a reason")

    def mark(endpoint):
        setattr(endpoint, WORKSPACE_ROUTE_ATTR, reason)
        return endpoint

    return mark


TERMS_ROUTE_ATTR = "__trinity_terms_route__"


def terms_route(reason: str):
    """Mark a route a person must reach BEFORE accepting the terms (trinity-enterprise#1054).

    The terms gate (`services/terms_gate.py`) skips a marked route. The set is
    deliberately tiny: signing out, the identity read the SPA lands on, and the
    acceptance routes themselves. Same shape and same placement rule as
    `workspace_route` — keep it BELOW the route decorator::

        @router.post("/terms/accept")
        @workspace_route("the terms screen is a Workspace page")
        @terms_route("accepting is what ends the refusal")
        async def accept_terms(current_user: User = Depends(require_interactive)):
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("terms_route needs a reason")

    def mark(endpoint):
        setattr(endpoint, TERMS_ROUTE_ATTR, reason)
        return endpoint

    return mark


def enforce_operator_floor(request: Request, user: User) -> None:
    """Refuse a Workspace-only principal off its allowed routes (403 `workspace_only`)."""
    if not is_workspace_only_role(user.role):
        return
    if user.connector_agent:
        # A connector key serves the external consumers of one agent, as a
        # public link does, and the ent#46 fence (already applied by the
        # resolver) confines it to that agent's chat and playbook list.
        return
    from services import mcp_sign_in_gate
    if mcp_sign_in_gate.is_sign_in_principal(user):
        # trinity-enterprise#1752: likewise, the sign-in fence has already run.
        return
    if user.agent_name:
        if _is_own_runtime_route(request, user.agent_name, _AGENT_SELF_ROUTES):
            return
    elif is_interactive_principal(user):
        route = request.scope.get("route")
        if getattr(getattr(route, "endpoint", None), WORKSPACE_ROUTE_ATTR, None):
            return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=dict(WORKSPACE_ONLY_DETAIL),
    )


# --------------------------------------------------------------------------- #
# #2323 — the `ops` scope: a machine credential NARROWER than its owner.
# --------------------------------------------------------------------------- #
# Trinity already had a machine identity for admin/ops surfaces: a `user`-scoped
# MCP key owned by an admin reaches every admin gate, is exempt from interactive
# 2FA (the MFA gate lives on the two login routes; key validation never passes
# through it), is revocable, and rotates by minting a second key. What it is NOT
# is bounded: it carries the owner's full role, so the only way to keep a
# monitoring dashboard alive under enforced 2FA was to hand it a permanent,
# unattributable, unlimited admin credential.
#
# `ops` is the bounded alternative. Two independent layers, both load-bearing:
#
#   1. This route allowlist, enforced HERE at the single auth entry point rather
#      than per-endpoint — the ent#293/#297 lesson (five occurrences meant the
#      GATE was wrong, not the endpoints), and the same placement as the
#      connector, ephemeral and portal_delegate fences.
#   2. `ADMIN_GATE_SCOPES` above, which keeps `ops` OUT of the admin gates by
#      default; an admin-gated ops route opts in explicitly with
#      `assert_admin(..., allow_scopes={"ops"})`.
#
# Layer 2 is what makes the grant per-route: it flips the failure direction, so a
# new ops route is INACCESSIBLE until someone opts it in — noticed at once by the
# integration owner — instead of silently reachable and noticed by whoever finds
# it first.
#
# WHAT LAYER 2 IS NOT (#2389): it is an ADDITIONAL gate, never a substitute one.
# An ops key is a NARROWING of its owner, not a decoupling from them: the opt-in
# admits the scope, and `role == "admin"` is still enforced afterwards. An
# earlier revision of this comment claimed the key "survives that admin being
# offboarded". It does not, and could not:
#
#   * demoting the owner below `admin` 403s the key at every admin-gated ops
#     read, and
#   * `get_current_user` rejects a principal whose owner carries `suspended_at`
#     (#995), so suspension — the usual offboarding action — kills the key at the
#     auth entry point, before any of this runs.
#
# Dropping the role check for an opted-in scope was considered and REFUSED. It
# would have made this bounded tier HARDER to revoke than the unbounded
# `user`-scoped key it exists to displace (that one loses admin the moment its
# owner is demoted), and it still could not deliver the advertised property,
# because suspension kills the key one layer up regardless. #2323 asked for a
# credential that survives enforced 2FA — which it does, key validation never
# passing through the MFA gate — not one that survives its owner.
#
# OPERATOR CONSEQUENCE, stated because someone will act on it during an
# offboarding: an ops key is bound to the account that minted it. Mint it under a
# dedicated service admin account that is not offboarded with people, and treat
# revoke-and-re-mint as part of the offboarding runbook for any ops key held by a
# departing admin. `test_2323_machine_identities.py` pins this behaviour so the
# claim cannot drift back.
#
# EVERY ENTRY IS A `GET`, and a test asserts it. The method belt is not
# decorative: without it a future `POST /api/ops/<anything>` under an allowlisted
# prefix would be admitted, and `/api/ops` is where `emergency-stop` and
# `fleet/stop` live.
#
# The set is deliberately fail-CLOSED on a route that moves or is added: legit
# traffic 403s and an operator notices. Do NOT "fix" that with a prefix match.
OPS_SCOPE = "ops"

_OPS_ALLOWED_ROUTES = (
    # Platform identity + fleet posture
    ("GET", re.compile(r"^/api/version$")),
    ("GET", re.compile(r"^/api/ops/fleet/status$")),
    ("GET", re.compile(r"^/api/ops/fleet/health$")),
    ("GET", re.compile(r"^/api/ops/schedules$")),
    ("GET", re.compile(r"^/api/ops/alerts$")),
    ("GET", re.compile(r"^/api/ops/costs$")),
    ("GET", re.compile(r"^/api/ops/auth-report$")),
    ("GET", re.compile(r"^/api/monitoring/status$")),
    # Host + container telemetry
    ("GET", re.compile(r"^/api/telemetry/host$")),
    ("GET", re.compile(r"^/api/telemetry/containers$")),
    # Fleet roster + capacity
    ("GET", re.compile(r"^/api/agents$")),
    ("GET", re.compile(r"^/api/agents/execution-stats$")),
    ("GET", re.compile(r"^/api/agents/slots$")),
    # Execution history + live log relay
    ("GET", re.compile(r"^/api/executions$")),
    ("GET", re.compile(r"^/api/executions/stats$")),
    ("GET", re.compile(r"^/api/agents/[^/]+/executions$")),
    ("GET", re.compile(r"^/api/agents/[^/]+/executions/[^/]+/stream$")),
    # Subscription pressure
    ("GET", re.compile(r"^/api/subscriptions$")),
    ("GET", re.compile(r"^/api/subscriptions/[^/]+/usage$")),
)


# Scopes that may open the fleet-wide event stream (`/ws/events`). ALLOWlist.
#
# That handler validates the key itself and never runs `get_current_user`, so it
# reaches NONE of the fences above — the ops fence's own "enforced at the single
# auth entry point" claim was false for it. The stream carries fleet-wide
# activity and execution events scoped by the OWNER's accessible agents, which
# for an admin owner is everything, so it is exactly the kind of broad read the
# bounded scopes exist to exclude.
#
# `ops` is absent because the stream is not in its read allowlist. `connector`
# and `portal_delegate` are absent for the same reason their route fences deny
# them everything else — this closes a hole that predates #2323 rather than
# preserving it out of politeness; both are fenced to one or two routes, so
# nothing legitimate reaches this one.
#
# `agent` is present, but NOT wholesale (#2389): an EPHEMERAL agent's own key is
# refused. `_enforce_ephemeral_key_fence` exists precisely because a ghost runs an
# untrusted workspace and its key must not be a fleet skeleton key — and that
# fence lives in `get_current_user`, which this handler never calls, so a ghost's
# `TRINITY_MCP_API_KEY` opened the fleet-wide stream scoped by its OWNER's
# accessible agents (everything, on a default admin-owned install). Pre-existing,
# but this is the change that enumerated the permitted scopes on this surface, so
# it finishes the job rather than leaving the one bounded principal inside.
WS_EVENT_STREAM_SCOPES = frozenset({None, "user", "agent", "system"})


def scope_may_open_event_stream(
    scope: Optional[str], agent_name: Optional[str] = None
) -> bool:
    """#2323/#2389 — allowlist gate for `/ws/events`.

    `None`/unset coerces to `user`, matching `validate_mcp_api_key` and
    `get_current_user`.

    The `agent` scope is additionally gated on the row NOT being ephemeral, using
    the same `is_ephemeral` predicate as `_enforce_ephemeral_key_fence`.

    That sub-check fails **CLOSED**, deliberately diverging from the ephemeral
    fence's fail-open: that fence guards heartbeats and result callbacks, where a
    transient DB error must not take the fleet down, whereas losing this stream
    costs an observability client a reconnect. An unprovable claim of
    non-ephemerality is not a claim, and a missing `agent_name` on an
    `agent`-scoped key is itself the unprovable case.
    """
    resolved = scope or "user"
    if resolved not in WS_EVENT_STREAM_SCOPES:
        return False
    if resolved != "agent":
        return True
    if not agent_name:
        return False
    try:
        info = db.get_agent_ephemeral_info(agent_name)
    except Exception:
        return False
    if not isinstance(info, dict) or "is_ephemeral" not in info:
        # The key's PRESENCE is what makes the answer real. `get_agent_ephemeral_info`
        # coalesces the column and always returns it for a live row, so a dict
        # without it is either no row at all or a stand-in that does not match the
        # real principal — and `.get()` alone would map both onto the same falsy
        # value a genuine non-ephemeral row gives.
        return False
    return not info["is_ephemeral"]


OPS_OWNER_DETAIL = {
    "code": "ops_owner_not_admin",
    "message": "Ops keys work only while the account that minted them is an admin",
}


def _enforce_ops_key_owner(owner: dict) -> None:
    """An `ops` key dies with its owner's admin role on EVERY route (#3180).

    The fence below reads the method and path only, so the routes it admits
    with no admin gate of their own (version, monitoring, telemetry, the agent
    roster, the execution reads, subscriptions) kept answering a demoted
    owner's key, though the docs said demotion stops it. Same rule and the same
    place as `_enforce_ops_write_key_fence`: the owner row is already loaded,
    so the check costs no query and cannot fail open.
    """
    if (owner or {}).get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(OPS_OWNER_DETAIL))


def _enforce_ops_key_fence(request: Request) -> None:
    """Route containment for `ops`-scoped keys (#2323).

    Reads only the method and path — no DB, no Redis — so unlike the ephemeral
    fence there is nothing here that can fail open. Keep it that way: never make
    membership a settings lookup.
    """
    method = request.method.upper()
    path = request.scope["path"]
    for allowed_method, pattern in _OPS_ALLOWED_ROUTES:
        if method == allowed_method and pattern.fullmatch(path):
            return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Ops keys are read-only and limited to fleet health, telemetry, execution and subscription reads",
    )


# --------------------------------------------------------------------------- #
# #3180 — the `ops_write` scope: the bounded WRITE tier beside `ops`.
# --------------------------------------------------------------------------- #
# `ops` (above) is read-only. `ops_write` is its write sibling for the
# operational writes a machine actually makes: the four routes below, measured
# from the ops toolkit's deploy records and nothing else. It does NOT include
# the `ops` reads — a writer holds both keys — so the read tier and its seven
# opt-ins are untouched.
#
# A request from this scope is admitted only when ALL THREE hold, checked here
# at the single auth entry point (the ent#293/#297 placement, beside the other
# fences):
#
#   1. (method, routed path) full-matches an entry in `_OPS_WRITE_ALLOWED_ROUTES`;
#   2. the routed handler carries the `@ops_write_route("<why>")` mark, read from
#      `scope["route"].endpoint`;
#   3. the key's OWNER is still an admin.
#
# (1) and (2) are two independently maintained declarations with ONE
# enforcement point. An overbroad or holed regex is refused by every unmarked
# handler (every grant route among them), a stray mark is refused by the path
# list, and the mark is what lets a test catch an overbroad regex at all — a
# sweep that uses the regex itself cannot. They are not independent
# ENFORCEMENT: removing the call below bypasses all three. Route-local
# enforcement exists only where a route has its own scope-aware gate — reset
# (`require_admin_allowing("ops_write")`) and start/stop (the target policy in
# `enforce_agent_spawn_scope`). Terminate has only this fence.
#
# (3) is what makes the key die with its owner on routes with no admin gate:
# the owner row is already loaded by the resolver, so the comparison costs no
# query and cannot fail open. Suspension is refused one line before this runs
# (#995); demotion is refused here; a password change with "revoke keys"
# revokes it (`services/password_service.PERSON_KEY_SCOPES`). It applies to the
# next request, not to an operation already running.
#
# Same rules as the `ops` fence: method and path only, no DB, no Redis, no
# settings lookup; `scope["path"]`, never `request.url` (#3102); every entry
# anchored; fail CLOSED on a route that moves. The mark is also read from the
# scope, never from the Host-built URL.
OPS_WRITE_SCOPE = "ops_write"

OPS_WRITE_ROUTE_ATTR = "__trinity_ops_write_route__"

_OPS_WRITE_ALLOWED_ROUTES = (
    # Re-close both breakers on an agent the operator knows is healthy (#526).
    ("POST", re.compile(r"^/api/agents/[^/]+/circuit-breaker/reset$")),
    # Start / stop one agent. The system agent and ephemeral agents are refused
    # in `enforce_agent_spawn_scope`, the lifecycle gate both handlers call first.
    ("POST", re.compile(r"^/api/agents/[^/]+/start$")),
    ("POST", re.compile(r"^/api/agents/[^/]+/stop$")),
    # Cancel one execution.
    ("POST", re.compile(r"^/api/agents/[^/]+/executions/[^/]+/terminate$")),
)

OPS_WRITE_ROUTE_MESSAGE = (
    "Ops-write keys may only reset an agent's circuit breaker, start or stop an "
    "agent, or terminate an execution"
)
OPS_WRITE_NOT_LISTED_DETAIL = {"code": "ops_write_route_not_listed", "message": OPS_WRITE_ROUTE_MESSAGE}
OPS_WRITE_NOT_MARKED_DETAIL = {"code": "ops_write_route_not_marked", "message": OPS_WRITE_ROUTE_MESSAGE}
OPS_WRITE_OWNER_DETAIL = {
    "code": "ops_write_owner_not_admin",
    "message": "Ops-write keys work only while the account that minted them is an admin",
}
OPS_WRITE_PROTECTED_TARGET_DETAIL = {
    "code": "ops_write_protected_target",
    "message": "Ops-write keys cannot start or stop the system agent or an ephemeral agent",
}


def ops_write_route(reason: str):
    """Mark a handler an `ops_write` key may reach (#3180).

    The second admission predicate of the `ops_write` fence: a request is
    admitted only when its routed handler carries this mark AND its method and
    path are listed in `_OPS_WRITE_ALLOWED_ROUTES`. Sets an attribute on the
    function and returns the function itself, so FastAPI sees the same
    signature. Keep it BELOW the route decorator (the census test checks this),
    so the registered function is the marked one. The reason says why the route
    is a USE, never a grant (Invariant #8)::

        @router.post("/{agent_name}/start")
        @ops_write_route("starts one agent; no credential reaches the caller")
        async def start_agent_endpoint(...):
    """
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("ops_write_route needs a reason")

    def mark(endpoint):
        setattr(endpoint, OPS_WRITE_ROUTE_ATTR, reason)
        return endpoint

    return mark


def _enforce_ops_write_key_fence(request: Request, owner: dict) -> None:
    """Route containment for `ops_write`-scoped keys (#3180).

    `owner` is the key owner's row the resolver already loaded. Each refusal
    depends only on the principal and the matched route, never on whether an
    addressed agent exists, so it discloses nothing (Invariant #8, #186).
    """
    if (owner or {}).get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(OPS_WRITE_OWNER_DETAIL))
    method = request.method.upper()
    path = request.scope["path"]
    if not any(method == m and pattern.fullmatch(path) for m, pattern in _OPS_WRITE_ALLOWED_ROUTES):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(OPS_WRITE_NOT_LISTED_DETAIL))
    endpoint = getattr(request.scope.get("route"), "endpoint", None)
    if not getattr(endpoint, OPS_WRITE_ROUTE_ATTR, None):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(OPS_WRITE_NOT_MARKED_DETAIL))


def reject_agent_principal(current_user: User) -> None:
    """Human-only operation guard (trinity-enterprise#69 Part 2).

    Agent-scoped keys resolve to the owner user on REST, which incidentally
    made sharing, permission grants, rename, and credential ops reachable by
    an agent. These are human decisions — a parent agent is a *controller* of
    the agents it spawns, never an owner. No-op for JWT / user-scoped /
    system-scoped principals (``User.agent_name`` is set only for
    scope="agent").
    """
    if current_user.agent_name:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This operation is human-only; agent-scoped keys cannot perform it",
        )


def human_only(current_user: User = Depends(get_current_user)) -> User:
    """Route-level form of `reject_agent_principal`.

    Attach as `dependencies=[Depends(human_only)]` so it runs BEFORE the route's
    ownership dependency. Since trinity-enterprise#629 that dependency narrows
    an agent key to itself and the agents it spawned, and answers anything else
    with the uniform 404 — so an inline guard in the handler body never ran for
    a sibling target, and the agent was told "not found" instead of the rule it
    hit. Refusing on the principal alone, before any lookup, discloses nothing
    about the target (#186)."""
    reject_agent_principal(current_user)
    return current_user


class HumanOnlyRefused(HTTPException):
    """The 403 every human-only primitive below raises (trinity-enterprise#719).

    To a caller it is the plain `HTTPException` it always was: the same status
    and detail, answered by the handler the app registers for `HTTPException`
    (`error_handlers.human_only_refused` delegates to it), so the response is
    unchanged byte for byte and every `except HTTPException` still catches it.
    The type exists so one app handler can record the refused attempt: a
    `Depends` gate refuses before the handler body runs, and the imperative call
    sites hold no `Request`.

    `rule` names the allowlist that refused (`person` or `interactive`);
    `principal` is the refused caller, for the audit row only. A site that
    writes its own row for the refusal sets `audited` before re-raising, so the
    app handler writes no second one.
    """

    def __init__(self, detail: Any, *, rule: str, principal: Any) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
        self.rule = rule
        self.principal = principal
        self.audited = False


def reject_non_interactive_principal(current_user: User) -> None:
    """Interactive-human-only guard — an ALLOWlist, not a denylist (#1854).

    `reject_agent_principal` + `_reject_connector_principal` together cover only
    two of the five live `mcp_api_keys.scope` values. For a `scope='system'` key
    BOTH are no-ops (`agent_name` is set only for scope='agent',
    `connector_agent` only for scope='connector'), and the principal still
    resolves to the key OWNER carrying the owner's role — on a default
    admin-owned install `can_user_share_agent` is then True for every agent in
    the fleet. `scope` is a free-text column with no CHECK constraint, so any
    denylist is open at the top.

    This inverts it: pass ONLY when the caller authenticated interactively (JWT
    ⇒ `mcp_scope is None`). Fail-closed against `user`, `agent`, `system`,
    `connector`, `portal_delegate` and whatever scope ships next.

    Use for credential-lifecycle operations whose whole point is that a human
    decided — never for read/chat surfaces an MCP key legitimately drives.
    """
    if not is_interactive_principal(current_user):
        raise HumanOnlyRefused(
            (
                "This operation requires an interactive session; "
                "MCP API keys cannot perform it"
            ),
            rule="interactive",
            principal=current_user,
        )


def assert_interactive_admin(current_user: User) -> None:
    """The GRANT gate (trinity-enterprise#1030 CP2): an admin in a signed-in
    session — `assert_admin` AND `reject_non_interactive_principal`, spelled
    here and nowhere else.

    The two capability-grant routes call it after their `Depends(require_admin)`;
    the manifest apply snapshot and create-mode deploy ask `is_interactive_admin`
    before planning a `grants:` write and otherwise REPORT the grant as held
    back. One spelling, so a manifest can never grant what the route would
    refuse: an agent key resolving to its admin owner, or an admin's own MCP
    key, fails here exactly as it fails at `PUT /capability-grants/{cap}`.
    Raises 403; returns None on success.
    """
    assert_admin(current_user)
    reject_non_interactive_principal(current_user)


def is_interactive_admin(current_user: User) -> bool:
    """`assert_interactive_admin` as a predicate, for the surfaces that hold a
    write back instead of refusing the request (the `is_interactive_principal`
    precedent)."""
    try:
        assert_interactive_admin(current_user)
    except HTTPException:
        return False
    return True


def is_interactive_principal(current_user: User) -> bool:
    """Did this caller authenticate INTERACTIVELY (a JWT human)?

    The predicate behind ``reject_non_interactive_principal``, extracted
    (ent#365 review) because not every use of it is a refusal. Some surfaces
    need to REDACT a field for a machine caller rather than reject the whole
    request: ``routers/reports.py`` returns a report's audience to the UI and
    must withhold it from anything key-authenticated.

    Same allowlist, same reason: ``mcp_api_keys.scope`` is a free-text column
    with no CHECK constraint, so a denylist naming ``agent`` and ``connector``
    is open at the top and silently admits the next scope that ships. Only
    ``mcp_scope is None`` (the JWT branch) passes.

    A principal object with no ``mcp_scope`` at all fails CLOSED via the
    sentinel rather than through ``getattr(..., None)``, which would make an
    absent attribute the privileged value (the #2323 getattr-discriminator
    trap).
    """
    return getattr(current_user, "mcp_scope", "__missing__") is None


# trinity-enterprise#611: the principals that may END an ask (answer, cancel,
# bulk-cancel). The interactive human (JWT ⇒ `mcp_scope is None`) and the
# human's own user-scoped MCP key. Everything else — agent, system, connector,
# portal_delegate, ops, and whatever scope ships next — is refused.
PERSON_SCOPES = frozenset({None, "user"})


def is_person_principal(current_user: User) -> bool:
    """Is this caller a PERSON — the only author an ask's ending may record?

    The endings ledger records `disposed_by` as `person`, `timeout`, — for a
    platform alert the platform itself ended (#3130/#3246) — `platform`, or
    `agent` (#3247: an agent replacing its OWN pending ask, the one ending an
    agent may author); only `person` is a principal (trinity-enterprise#611).
    This gate decides who may record `person`. An agent-scoped key resolves to its OWNER
    carrying the owner's role, so before this an agent could answer or cancel any
    ask its owner could reach — its own approval included — and the row recorded
    the owner. Recording that as `person` would make the ledger lie.

    An ALLOWlist over `mcp_scope` for the same reason as
    `is_interactive_principal`: the scope column is free text with no CHECK
    constraint, so a denylist naming `agent` is open to the next scope that
    ships. The identity fields are checked as well (belt-and-braces: a
    user-scoped principal carrying an agent identity is not a person), and an
    object with no `mcp_scope` at all fails CLOSED through the sentinel — never
    `getattr(..., None)`, which would read an absent attribute as the JWT value
    (the #2323 getattr-discriminator trap).
    """
    if getattr(current_user, "mcp_scope", "__missing__") not in PERSON_SCOPES:
        return False
    return not (
        getattr(current_user, "agent_name", None)
        or getattr(current_user, "connector_agent", None)
        or getattr(current_user, "portal_delegate", False)
        # trinity-enterprise#751: the EVT-001 loopback resolves to the admin
        # with no scope — a backend-minted machine token, never a person.
        or getattr(current_user, "is_event_loopback", False) is True
    )


# The refusal every door that ends an ask gives a caller that is not a person —
# the operator routes below and the Workspace answer (client_portal/asks).
PERSON_REQUIRED_DETAIL = {
    "code": "person_required",
    "message": (
        "Only a person can answer or cancel an ask; agent- and "
        "system-scoped keys cannot end one"
    ),
}


def reject_non_person_principal(current_user: User) -> None:
    """Refuse — with a named 403 — any caller that is not a person
    (trinity-enterprise#611). Guards the three ways an ask ends by hand:
    respond, cancel and bulk-cancel."""
    if not is_person_principal(current_user):
        raise HumanOnlyRefused(
            dict(PERSON_REQUIRED_DETAIL), rule="person", principal=current_user
        )


# Human-only grant surfaces (#2996, trinity-enterprise#711). Two rules, both
# ALLOWlists over `mcp_scope` that fail closed on a principal without one:
#
#   PERSON       `is_person_principal` above — a JWT session or the person's own
#                `user`-scoped key. For routes that grant or change what an agent
#                may do (autonomy, the agent-config toggles).
#   INTERACTIVE  `is_interactive_principal` — a JWT session only. For routes that
#                mint, bind or rotate a credential or sign-in identity: a minter
#                must be stricter than the principal class it produces, or the
#                PERSON rule is circular.
#
# These are credential-class rules, not proof of human origin: a `user` key is
# the person's delegated credential, and a JWT counts as interactive only because
# non-human JWTs are fenced at `get_current_user`. Both primitives additionally
# refuse a principal carrying `vouched_source_agent` (the event-loopback JWT has
# `mcp_scope=None`; its entry-point fence is the first layer, this the second).
#
# Enumeration-safe (Invariant #8, #186): the refusal depends only on the
# principal, never on whether the addressed agent exists, so a 403 answered
# before a path's 404 discloses nothing.
HUMAN_ONLY_DETAIL = {
    "code": "person_required",
    "message": (
        "This operation is human-only; agent- and system-scoped keys "
        "cannot perform it"
    ),
}


def assert_person(current_user: User) -> None:
    """Refuse (403, `HUMAN_ONLY_DETAIL`) any caller that is not a PERSON.

    The imperative form of `require_person`, for a handler that must run the
    check itself. Same predicate as ent#611's `reject_non_person_principal` plus
    the loopback refusal; the detail is neutral rather than ask-specific.
    """
    if not is_person_principal(current_user) or getattr(
        current_user, "vouched_source_agent", None
    ):
        raise HumanOnlyRefused(
            dict(HUMAN_ONLY_DETAIL), rule="person", principal=current_user
        )


def require_person(current_user: User = Depends(get_current_user)) -> User:
    """`Depends` form of `assert_person` — the PERSON rule on a route."""
    assert_person(current_user)
    return current_user


def can_seat_member(current_user: User) -> bool:
    """May this caller seat the instance's recorded hub member through apply
    (trinity-enterprise#1174, operator ruling T2)?

    A PERSON (`assert_person`: a JWT session or the person's own `user` key —
    never an agent, system, connector, delegate, ops or loopback principal)
    who passes `assert_admin`. The only write it opens is the ONE person an
    interactive admin recorded, as `primary`; every other seat, share and
    grant keeps `is_interactive_admin`. A principal without `mcp_scope` fails
    closed through both predicates' sentinels.
    """
    try:
        assert_person(current_user)
        assert_admin(current_user)
    except HTTPException:
        return False
    return True


def require_interactive(current_user: User = Depends(get_current_user)) -> User:
    """`Depends` form of the INTERACTIVE rule: a JWT session only.

    A key-authenticated caller gets `reject_non_interactive_principal`'s
    existing refusal, unchanged; a loopback JWT gets `HUMAN_ONLY_DETAIL`.
    """
    reject_non_interactive_principal(current_user)
    if getattr(current_user, "vouched_source_agent", None):
        raise HumanOnlyRefused(
            dict(HUMAN_ONLY_DETAIL), rule="interactive", principal=current_user
        )
    return current_user


def _spawned_by_caller(agent_name: str, target_agent: str, *, strict: bool = False) -> bool:
    """Whether ``agent_name`` spawned ``target_agent`` with the key it holds NOW.

    A name-only match is forgeable via name reuse; the key id is stable and
    cascade-deletes with the parent (trinity-enterprise#69 Part 2). Fails
    closed: any lookup error is "not spawned by the caller". ``strict`` raises
    the lookup error instead, for a caller whose own failure direction is the
    opposite (the in-container peer check fails OPEN, trinity-enterprise#925 —
    a closed answer there would refuse a parent's turn during a blip).
    """
    try:
        info = db.get_agent_ephemeral_info(target_agent)
    except Exception:
        if strict:
            raise
        return False
    if not isinstance(info, dict) or info.get("spawned_by_agent") != agent_name:
        return False
    expected_key_id = info.get("spawned_by_key_id")
    if not expected_key_id:
        return False
    try:
        parent_key = db.get_agent_mcp_api_key(agent_name)
    except Exception:
        if strict:
            raise
        return False
    return bool(parent_key) and parent_key.id == expected_key_id


def _refuse_ops_write_protected_target(target_agent: str) -> None:
    """#3180 — the agents an `ops_write` key may not start or stop.

    * The system agent: stopping and then starting it replaces its container,
      which is the operation #1816 made human-only (`POST /api/system-agent/
      restart`); admitting both halves would admit that restart by another
      spelling. Refused by name and by the `is_system` flag.
    * An ephemeral ("ghost") agent: a start with config drift recreates it, and
      a ghost is volume-less, so that destroys its workspace; ghost lifecycle
      belongs to its spawner (trinity-enterprise#69).

    Fails CLOSED: a lookup that raises, or an answer that does not carry the
    flag, is refused — an unprovable claim of "durable" is not a claim.
    """
    from db.agents import SYSTEM_AGENT_NAME

    try:
        system = target_agent == SYSTEM_AGENT_NAME or db.is_system_agent(target_agent)
        info = None if system else db.get_agent_ephemeral_info(target_agent)
    except Exception as exc:
        # An unreadable answer is not a durable agent: refuse, and say why here,
        # because the caller only sees the protected-target refusal.
        logger.warning("ops_write target lookup failed for %s; refusing: %s", target_agent, exc)
        info = None
    if not (isinstance(info, dict) and "is_ephemeral" in info and not info["is_ephemeral"]):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(OPS_WRITE_PROTECTED_TARGET_DETAIL))


def enforce_agent_spawn_scope(current_user: User, target_agent: str) -> None:
    """Lifecycle-mutation gate for agent-scoped callers
    (trinity-enterprise#69 Part 2) — INTERIM until #948 capability tokens.

    An agent may start/stop/delete ONLY agents it spawned: the target's
    ``spawned_by_agent`` must equal the caller AND ``spawned_by_key_id`` must
    match the caller's current agent key (a name-only match is forgeable via
    name reuse; the key id is stable and cascade-deletes with the parent).
    No-op for human/system principals. #948 workflow-scoped capability tokens
    will subsume this parenthood check; ``spawned_by_*`` stays as provenance.

    #3180 — the TARGET policy for an `ops_write` key: it may not start or stop
    the system agent or an ephemeral agent (`_refuse_ops_write_protected_target`).
    """
    # `getattr(..., None)` is safe here, unlike at an allowlist gate: the default
    # can only ever mean "not an ops_write key", and an ops_write principal is
    # built by the resolver, which always sets `mcp_scope`.
    if getattr(current_user, "mcp_scope", None) == OPS_WRITE_SCOPE:
        _refuse_ops_write_protected_target(target_agent)
    if not current_user.agent_name:
        return
    if not _spawned_by_caller(current_user.agent_name, target_agent):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent-scoped keys may only manage agents they spawned",
        )


# ============================================================================
# Agent reach (trinity-enterprise#629)
# ============================================================================
# An agent-scoped key resolves to its OWNER carrying the owner's role
# (Invariant #8), so every owner/access predicate answered "yes" for any
# sibling the owner holds: the `agent_permissions` edge the MCP layer checks
# (P-02) did not exist one hop down, on the raw backend routes an agent reaches
# with its injected `TRINITY_MCP_API_KEY` and `TRINITY_BACKEND_URL`. Patched per
# endpoint, that class would recur on the next route — so the narrowing lives
# HERE, under every access/owner helper, and the inline sites call it too
# (`tests/unit/test_ent629_agent_reach.py` keeps them honest).
#
#   * USE (read, call — the access tier): itself, an agent it holds an
#     `agent_permissions` edge to, an agent it spawned.
#   * MANAGE (config, grants — the owner tier): itself, an agent it spawned.
#     An edge means "may call", never "may manage".
#
# Every other principal is unchanged: humans, `user`/`system` keys, connector
# keys (fenced separately) — `agent_name` is set only for scope `agent`.
#
# A capability (ent#596, ent#164) is the explicit grant to act on the owner's
# OTHER agents, but only on the routes that check it. So the reach a grant
# earns is per request: a capability fence that admits a holder records the
# target (`_admit_capability_reach`), and only that request's reach checks see
# it. Holding `schedules.manage` therefore reaches a sibling's schedule routes
# and nothing else; the gate never has to know which capability a route checked.
def agent_principal_name(current_user) -> Optional[str]:
    """The agent an agent-scoped principal acts as, else None.

    `isinstance`, not truthiness: a bare MagicMock principal (older suites)
    carries a truthy mock attribute and is not an agent. The one predicate the
    per-agent gate and the fleet narrowing share (trinity-enterprise#872)."""
    agent = getattr(current_user, "agent_name", None)
    return agent if isinstance(agent, str) and agent else None


def agent_may_reach(current_user, target_agent: str, *, manage: bool = False) -> bool:
    """False only when an agent-scoped principal is outside its reach."""
    agent = agent_principal_name(current_user)
    if agent is None:
        return True
    if target_agent == agent:
        return True
    if not manage and _has_edge(agent, target_agent):
        return True
    if _spawned_by_caller(agent, target_agent):
        return True
    return _capability_admitted(current_user, target_agent)


def _capability_admitted(current_user, target_agent: str) -> bool:
    """Whether a capability fence admitted this principal to `target_agent` on
    the current request. Anything but the private set fails closed."""
    reach = getattr(current_user, "_capability_reach", None)
    return isinstance(reach, set) and target_agent in reach


def _is_agent_principal(current_user) -> bool:
    """An agent-scoped key (the principal a capability bound applies to)."""
    agent = getattr(current_user, "agent_name", None)
    return getattr(current_user, "mcp_scope", None) == "agent" and isinstance(agent, str) and bool(agent)


def _admit_capability_reach(current_user, target_agent: str) -> None:
    """Record that a capability fence admitted an agent key to `target_agent`.

    Call only after the grant check AND the owner bound
    (`enforce_agent_capability`'s `owner_bound`) have passed, so the reach it
    earns stays inside the agents the key's owner owns."""
    reach = getattr(current_user, "_capability_reach", None)
    if isinstance(reach, set):
        reach.add(target_agent)


def _has_edge(agent_name: str, target_agent: str) -> bool:
    """The `agent_permissions` edge, read fail-CLOSED like the MCP layer reads it."""
    try:
        return bool(db.is_agent_permitted(agent_name, target_agent))
    except Exception:
        logger.warning("[ent#629] edge lookup %s -> %s failed; treating as no edge",
                       agent_name, target_agent)
        return False


# ----------------------------------------------------------------------------
# Fleet reach (trinity-enterprise#872)
# ----------------------------------------------------------------------------
# The set form of `agent_may_reach`'s USE tier, for routes that take no single
# agent in the path (lists, counts, timelines, the event stream). Every roster
# accessor intersects with it, so an agent key's fleet view is its reach and
# never its owner's. Per-request capability reach is deliberately NOT included:
# it is earned per route, and a fleet list is no such route.

def agent_reach_names(agent_name: str, owner_names: Optional[set] = None) -> set:
    """{self} ∪ its `agent_permissions` edges ∪ the agents it spawned with the
    key it holds now. `owner_names` is the owner's accessible set, or None for
    an admin owner (every agent). Pure DB; every read fails closed, keeping self."""
    try:
        edges = set(db.get_permitted_agents(agent_name) or [])
    except Exception:
        logger.warning("[ent#872] edge list for %s failed; treating as no edges", agent_name)
        edges = set()
    try:  # one query, same key-id rule as `_spawned_by_caller`
        key = db.get_agent_mcp_api_key(agent_name)
        spawned = set(db.list_agents_spawned_by_key(agent_name, key.id)) if key else set()
    except Exception:
        logger.warning("[ent#872] spawned list for %s failed; treating as none", agent_name)
        spawned = set()
    reach = edges | spawned
    if owner_names is not None:
        reach &= set(owner_names)
    return reach | {agent_name}


def owner_agent_names(role: Optional[str], email: Optional[str]) -> Optional[set]:
    """The owner bound for `agent_reach_names`: None for an admin owner, else the
    agents the owner may access. No email or a failed read is the empty set."""
    if role == "admin":
        return None
    if not email:
        return set()
    try:
        return set(db.get_accessible_agent_names(email, is_admin=False) or [])
    except Exception:
        logger.warning("[ent#872] owner roster read failed; bounding reach to self")
        return set()


def principal_reach(current_user) -> Optional[set]:
    """An agent principal's fleet reach, or None for every other principal.

    Memoized on the principal (one object per request, like `_capability_reach`),
    so a route that consults it through several accessors reads the DB once."""
    agent = agent_principal_name(current_user)
    if agent is None:
        return None
    cached = getattr(current_user, "_fleet_reach", None)
    if isinstance(cached, set):
        return set(cached)
    reach = agent_reach_names(agent, owner_agent_names(
        getattr(current_user, "role", None), getattr(current_user, "email", None)))
    try:
        current_user._fleet_reach = set(reach)
    except Exception:  # a stand-in principal without the private slot
        pass
    return reach


def is_fleet_admin(current_user) -> bool:
    """An admin that sees every agent: the admin role on anything but an agent
    key, which carries its owner's role (trinity-enterprise#872)."""
    return getattr(current_user, "role", None) == "admin" and agent_principal_name(current_user) is None


def _reject_connector_principal(current_user: User) -> None:
    """Connector-scoped keys are consumption-only — never role-bearing.

    Blocks a leaked connector key from reaching any role-gated endpoint
    (create-agent, admin settings, …) even though it resolves to the owner.
    Edition-agnostic enforcement primitive (the key is minted by an entitled
    module).
    """
    if current_user.connector_agent:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Connector keys are consumption-only and cannot perform this operation",
        )


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    """
    Dependency that requires the current user to be an admin.

    Raises:
        HTTPException(403): If user is not an admin, or is an agent/connector
            principal.

    ent#293 — an ADMIN gate is never agent-callable.

    An agent-scoped key resolves to its owner CARRYING THE OWNER'S ROLE, so on a
    default admin-owned install every agent's injected `TRINITY_MCP_API_KEY`
    satisfied this gate. ent#297 traced FIVE occurrences of one class —
    trinity-ops-agent#232, #1644 (retention acknowledge), #1816 (system-agent
    restart), ent#236 and ent#293 (skills-library repointing) — each previously
    closed by bolting `reject_agent_principal` onto one more endpoint, 18 of
    them, against 114 admin-gated call sites. Five occurrences means the GATE
    was wrong, not the endpoints, so the rejection moves here.

    Note this closes the class for THIS gate and `assert_admin`. It does not
    reach `require_role("admin")`, a third spelling that must not exist — see
    `require_role`'s docstring for why it stays permissive and the guard that
    keeps the spelling from coming back.

    Safe by construction, verified rather than assumed: the agent-key flows that
    must keep working — heartbeat, structured reports, the #1083 result callback
    — authorize on `current_user.agent_name` self-checks and never touch an admin
    gate. System-scoped keys are unaffected because `User.agent_name` is set only
    for `scope == "agent"`, so `trinity-system` still passes.

    This is the grant-vs-use line from `learnings.md`: the endpoint that USES a
    capability may be agent-callable; the endpoint that GRANTS one is human-only.
    """
    _reject_connector_principal(current_user)
    reject_agent_principal(current_user)
    _reject_scope_at_admin_gate(current_user)
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required"
        )
    return current_user


def require_admin_allowing(*allow_scopes: str):
    """`Depends` form of `assert_admin(..., allow_scopes=...)` (#2389).

    `require_admin` is the dominant admin-gate spelling platform-wide, and it
    took no `allow_scopes`. So an ops-allowlisted route gated that way was
    permanently dead to ops keys **with no opt-in available** — the route fence
    admits, the gate refuses, and there is no third thing to write. That is the
    same two-gate false-assurance shape as the `GET /api/subscriptions/{id}/usage`
    bug, one level up: the earlier fix closed the instance and left the shape open.

    Usage mirrors `require_role`:

        @router.get("/fleet/status")
        async def fleet_status(user: User = Depends(require_admin_allowing("ops"))):

    Deliberately delegates the whole ladder to `assert_admin` rather than
    restating it — two admin gates that must stay identical is exactly how the
    `require_role("admin")` third spelling happened. Resolved at request time, so
    the forward reference to `assert_admin` is fine.

    `tests/unit/test_2323_machine_identities.py` reds if an allowlisted handler
    mentions bare `require_admin` without this form.
    """
    permitted = frozenset(allow_scopes)

    def _require_admin_allowing(current_user: User = Depends(get_current_user)) -> User:
        assert_admin(current_user, allow_scopes=permitted)
        return current_user

    return _require_admin_allowing


# ent#293/#297 closed the admin gate against `agent` and `connector` principals by
# NAMING them. That is a denylist over a free-text column: `mcp_api_keys.scope`
# carries no CHECK constraint, and any scope that sets neither `agent_name` nor
# `connector_agent` walks both rejections and inherits the OWNER'S ROLE in full —
# on a default admin-owned install, that is every admin gate in the tree.
# `models.User.mcp_scope`'s own docstring predicted this: "fail-closed against a
# sixth scope a future PR invents."
#
# This is that allowlist. A scope not named here cannot satisfy an admin gate on
# the strength of its owner's role, whether or not anyone remembered it existed.
#
#   None     - the JWT branch: an interactive human. The only principal the role
#              check was ever written for.
#   "user"   - a human's own user-scoped MCP key. It legitimately drives admin
#              endpoints today (ops dashboards, trinity-ops-agent), so removing it
#              would be a behaviour change. Deliberately IN the set; #2323 adds a
#              bounded alternative rather than narrowing this one.
#   "system" - trinity-system. `require_admin`'s docstring already documents that
#              it passes; removing it breaks the orchestrator.
#
# `agent` and `connector` are absent but already rejected one line earlier by the
# named guards, so their 403 is unchanged. `portal_delegate` is absent and IS a
# real narrowing: it passes both named guards today and is contained only by its
# route fence in `get_current_user`. It has no business at an admin gate, its
# fence already forbids every route that has one, so this clause is unreachable in
# normal operation — it fires only if that fence is ever holed. Which is the point.
#
# NULL/empty scope columns are double-coerced to "user" (`db/mcp_keys.py` and
# `get_current_user` below), so no legacy row is stranded outside the set.
#
# Deliberately NOT consulted by `require_role` — see its docstring: agent-spawned
# agent creation through `require_role("creator")` is supported ent#69 behaviour.
ADMIN_GATE_SCOPES = frozenset({None, "user", "system"})

# Sentinel for "this object has no `mcp_scope` at all" — deliberately not `None`,
# which is the JWT-human value and would make an absent attribute the privileged
# one.
_SCOPE_ABSENT = object()


def _reject_scope_at_admin_gate(
    current_user: User, allow_scopes: Optional[frozenset] = None
) -> None:
    """Allowlist half of the admin gate (#2323).

    `allow_scopes` lets an individual endpoint opt a bounded scope in — the
    per-route grant. It admits the SCOPE only; the caller's role check still runs
    afterwards in `assert_admin` / `require_admin`, so an opted-in ops key whose
    owner is no longer an admin is still refused (#2389 — see the ops block above
    for why that is deliberate and not a gap). Absent, only `ADMIN_GATE_SCOPES`
    passes.
    """
    permitted = ADMIN_GATE_SCOPES if not allow_scopes else (ADMIN_GATE_SCOPES | frozenset(allow_scopes))
    # A principal that does not carry `mcp_scope` at all fails CLOSED. The
    # tempting `getattr(..., None)` would default to the JWT value — the most
    # privileged member of the set — which is the documented trap: when a
    # getattr default reads an authorization discriminator across principal
    # types, the default must be the UNPRIVILEGED answer. `models.User` always
    # declares the field, so the only objects this can reject are stand-ins that
    # do not match the real principal, and a stand-in that does not match the
    # real principal is exactly how #2323 found two live bugs.
    scope = getattr(current_user, "mcp_scope", _SCOPE_ABSENT)
    if scope is _SCOPE_ABSENT:
        # Names the cause, because the alternative is a puzzling 403 on a
        # principal that "looks like" an admin. In production this is
        # unreachable (`models.User` declares the field); in a test it means the
        # stand-in does not match the real principal — which is the defect this
        # allowlist exists to make visible, not an inconvenience to route around.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Principal carries no mcp_scope; cannot satisfy an admin gate",
        )
    if scope not in permitted:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This key scope cannot satisfy an admin gate",
        )


# Role hierarchy: admin > creator > operator > user
ROLE_HIERARCHY = ["user", "operator", "creator", "admin"]


def role_level(role: Optional[str]) -> int:
    """A role's rank on ROLE_HIERARCHY; -1 for a role outside it (below `user`)."""
    return ROLE_HIERARCHY.index(role) if role in ROLE_HIERARCHY else -1


def is_workspace_only_role(role: Optional[str]) -> bool:
    """Below `operator`: the `user` rung and any role outside the ladder (ent#837)."""
    return role_level(role) < ROLE_HIERARCHY.index("operator")


def owner_is_workspace_only(owner_row: Optional[dict]) -> bool:
    """The floor for a door that resolves a key's owner ROW itself (`/ws/events`).

    An owner that could not be resolved counts as Workspace-only — refused,
    the way `get_current_user` refuses a key with no owner.
    """
    return is_workspace_only_role((owner_row or {}).get("role"))


def owner_is_suspended(owner_row: Optional[dict]) -> bool:
    """A door that resolves a key's owner ROW itself (`/ws/events`) applies the
    #995 deactivation check `get_current_user` and `/ws` apply: a suspended
    owner's still-active key is refused. An unresolvable owner is refused by
    `owner_is_workspace_only`, so None reads as "not suspended" here."""
    return bool((owner_row or {}).get("suspended_at"))


def require_role(min_role: str):
    """
    Dependency factory that requires the current user to have at least `min_role`.

    Usage:
        @router.post("/agents")
        async def create(current_user: User = Depends(require_role("creator"))):
            ...

    Raises:
        HTTPException(403): If user's role is below the minimum required

    **Deliberately does NOT call `reject_agent_principal`** — read this before
    "fixing" it to match `require_admin`/`assert_admin` (ent#293/ent#297).

    Those two gates reject agent principals because an admin gate is never
    agent-callable. This one is different: its main consumer is
    `require_role("creator")` on `POST /api/agents`, and agent-spawned agent
    creation is a SUPPORTED feature (ent#69 Part 2 — the spawn persists
    `spawned_by_agent`, auto-grants the parent→child permission edge, and is
    bounded by `enforce_agent_spawn_scope` + the per-parent spawn rate limit).
    Adding a blanket rejection here would break ghost spawning outright.

    The corollary, and the trap ent#297 walked into: `require_role("admin")` was
    a THIRD spelling of an admin gate that this permissiveness left open after
    the other two were closed. Do not write `require_role("admin")` — use
    `require_admin`, which is equivalent (`admin` is last in ROLE_HIERARCHY) and
    carries the agent rejection. `tests/unit/test_293_admin_gate_rejects_agent_keys.py`
    fails the build if a `require_role("admin")` reappears.
    """
    def _require_role(current_user: User = Depends(get_current_user)) -> User:
        _reject_connector_principal(current_user)
        user_level = role_level(current_user.role)
        min_level = ROLE_HIERARCHY.index(min_role) if min_role in ROLE_HIERARCHY else len(ROLE_HIERARCHY)
        if user_level < min_level:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{min_role}' or above required"
            )
        return current_user
    return _require_role


def requires_entitlement(feature_id: str):
    """Dependency factory: require an entitlement for the named enterprise feature.

    Issue #847 — Phase 0 seam. Consults the ``EntitlementService`` (stub
    today, license-checked in a later phase) to decide whether the
    request is allowed to use a paid feature.

    Usage:
        from dependencies import requires_entitlement

        @router.get("/some-enterprise-endpoint")
        async def handler(_: None = Depends(requires_entitlement("sso"))):
            ...

    The dependency returns nothing on success. On failure raises HTTP
    403 with detail naming the missing entitlement so the UI can surface
    a "license required" message and the operator can correlate with
    `system_settings`.

    The stub implementation in ``services.entitlement_service`` returns
    True for every feature_id in the OSS build — the seam exists so that
    enterprise routers can be wired today without conditionally adding
    a guard later. When a license check lands, all gated endpoints get
    real enforcement with zero diff at the call site.
    """
    def _requires_entitlement():
        # Lazy import: keeps `dependencies.py` importable even when the
        # entitlement module isn't loaded yet (e.g. during partial
        # module init in tests).
        from services.entitlement_service import entitlement_service
        if not entitlement_service.is_entitled(feature_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Enterprise feature '{feature_id}' is not licensed for "
                    "this instance. Contact your administrator."
                ),
            )
        return None
    return _requires_entitlement


# ============================================================================
# Agent Access Control Dependencies
# ============================================================================
# These dependencies validate user access to agents via path parameters.
# Two sets exist to support different path parameter naming conventions:
#   - {name}: Used by schedules, credentials, chat routers
#   - {agent_name}: Used by agents, git, sharing, public_links routers
# ============================================================================


def _enforce_connector_scope(current_user: User, agent_name: str, *, owner_op: bool) -> None:
    """Fence connector-scoped MCP keys (consumption-only, bound to one agent).

    A connector key resolves to the owner user but must NOT be owner-equivalent:
      - owner operations (OwnedAgent* dependencies) are refused outright, and
      - read/chat is allowed ONLY against the key's bound agent.
    No-op for ordinary (non-connector) principals. Edition-agnostic — the key
    is minted by an entitled module; core recognizes + enforces the scope.
    """
    if not current_user.connector_agent:
        return
    if owner_op:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Connector keys are consumption-only and cannot perform owner operations",
        )
    if agent_name != current_user.connector_agent:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Connector key is scoped to a different agent",
        )


def get_authorized_agent(
    name: str = Path(..., description="Agent name from path"),
    current_user: User = Depends(get_current_user)
) -> str:
    """
    Dependency that validates user has access to an agent.
    For routes using {name} path parameter.

    Used for endpoints that require read access to an agent.
    Returns the agent name if authorized.

    Raises:
        HTTPException(403): If a connector key is scoped to a different agent
        HTTPException(404): If the agent does not exist OR the user cannot access
            it — a uniform 404 so a non-existent and an inaccessible agent are
            indistinguishable (enumeration-safe, #186).
    """
    # Connector scope first: fires before any existence lookup so a connector key
    # gets a uniform 403 across all non-bound names, existent or not (#186).
    _enforce_connector_scope(current_user, name, owner_op=False)
    # Evaluate existence AND access before branching so the query count (hence
    # timing) is identical for the non-existent and inaccessible cases (#186).
    exists = db.get_agent_owner(name) is not None
    allowed = db.can_user_access_agent(current_user.username, name)
    # ent#629: an agent key reaches only itself, its edges, its spawned agents.
    # Same uniform 404 — outside its reach reads exactly like "no such agent".
    reach = agent_may_reach(current_user, name)
    if not (exists and allowed and reach):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )
    return name


def get_self_acting_agent(
    name: str = Path(..., description="Agent name from path"),
    current_user: User = Depends(get_current_user),
) -> str:
    """The agent in the path, acting as ITSELF (trinity-enterprise#611).

    For the routes whose record claims "an agent did this" or that return what an
    agent may read only about itself — an agent reading back its own ask. The
    identity comes from the KEY, never from a body or the path alone: an
    agent-scoped key may act only as the agent it belongs to, the system key only
    as `trinity-system`, an admin's user key only as the agent it was admitted to
    act for (ent#1024), and every other principal (a person, any other user-scoped
    key, a connector) is refused — a person reads the queue through the operator
    routes.

    Identity FIRST, as one uniform 403 for every name that is not the caller's,
    existent or not, so the refusal discloses nothing (Invariant #8's
    self-uniform rule). Only then the ordinary access check, with its uniform 404.
    """
    from db.agents import SYSTEM_AGENT_NAME

    scope = getattr(current_user, "mcp_scope", "__missing__")
    agent = getattr(current_user, "agent_name", None)
    is_self = (
        (scope == "agent" and bool(agent) and agent == name)
        or (scope == "system" and not agent and name == SYSTEM_AGENT_NAME)
        # ent#1024: an admin's user key, admitted to act for exactly this agent.
        or act_as_agent_of(current_user) == name
    )
    if not is_self:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "agent_identity_required",
                "message": (
                    "Only the agent itself can do this, with its own key; "
                    "use the operator queue routes to read another agent's asks. "
                    "An admin's user key can act on behalf of an agent: pass agent_name."
                ),
            },
        )
    return get_authorized_agent(name, current_user)


def get_self_agent(current_user: User = Depends(get_current_user)) -> str:
    """The calling agent, derived from its KEY alone (trinity-enterprise#752).

    For a route an agent calls about itself that names no agent: an
    agent-scoped key is its own agent, the system key is `trinity-system`.
    Nothing in the request can name another one — and nothing has to, which
    matters because a renamed agent's container keeps its old `AGENT_NAME`
    until its next recreate (#3813), while its key follows the rename. Every
    other principal gets `get_self_acting_agent`'s uniform 403, then the access
    check its 404.
    """
    return get_self_acting_agent(acting_agent_name(current_user) or "", current_user)


def get_owned_agent(
    name: str = Path(..., description="Agent name from path"),
    current_user: User = Depends(get_current_user)
) -> str:
    """
    Dependency that validates user owns or can share an agent.
    For routes using {name} path parameter.

    Used for endpoints that require owner-level access (delete, share, configure).
    Returns the agent name if authorized.

    Raises:
        HTTPException(403): If a connector key attempts an owner operation
        HTTPException(404): If the agent does not exist OR the user is not
            owner/admin — a uniform 404 so a non-existent and an unowned agent
            are indistinguishable (enumeration-safe, #186).
    """
    # Connector keys can never perform owner ops; fires before existence lookup.
    _enforce_connector_scope(current_user, name, owner_op=True)
    # Evaluate existence AND owner-access before branching (equal timing, #186).
    exists = db.get_agent_owner(name) is not None
    allowed = db.can_user_share_agent(current_user.username, name)
    reach = agent_may_reach(current_user, name, manage=True)  # ent#629
    if not (exists and allowed and reach):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )
    return name


def get_authorized_agent_by_name(
    agent_name: str = Path(..., description="Agent name from path"),
    current_user: User = Depends(get_current_user)
) -> str:
    """
    Dependency that validates user has access to an agent.
    For routes using {agent_name} path parameter.

    Used for endpoints that require read access to an agent.
    Returns the agent name if authorized.

    Raises:
        HTTPException(403): If a connector key is scoped to a different agent
        HTTPException(404): If the agent does not exist OR the user cannot access
            it — a uniform 404 so a non-existent and an inaccessible agent are
            indistinguishable (enumeration-safe, #186).
    """
    _enforce_connector_scope(current_user, agent_name, owner_op=False)
    exists = db.get_agent_owner(agent_name) is not None
    allowed = db.can_user_access_agent(current_user.username, agent_name)
    reach = agent_may_reach(current_user, agent_name)  # ent#629
    if not (exists and allowed and reach):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )
    return agent_name


def get_owned_agent_by_name(
    agent_name: str = Path(..., description="Agent name from path"),
    current_user: User = Depends(get_current_user)
) -> str:
    """
    Dependency that validates user owns or can share an agent.
    For routes using {agent_name} path parameter.

    Used for endpoints that require owner-level access (delete, share, configure).
    Returns the agent name if authorized.

    Raises:
        HTTPException(403): If a connector key attempts an owner operation
        HTTPException(404): If the agent does not exist OR the user is not
            owner/admin — a uniform 404 so a non-existent and an unowned agent
            are indistinguishable (enumeration-safe, #186).
    """
    _enforce_connector_scope(current_user, agent_name, owner_op=True)
    exists = db.get_agent_owner(agent_name) is not None
    allowed = db.can_user_share_agent(current_user.username, agent_name)
    reach = agent_may_reach(current_user, agent_name, manage=True)
    if not (exists and allowed and reach):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Agent not found"
        )
    return agent_name


# ============================================================================
# Agent capability gate (trinity-enterprise#596)
# ============================================================================
# An agent-scoped key resolves to its OWNER carrying the owner's role (Invariant
# #8), so an owner fence alone lets any agent act on every sibling the owner
# holds. A capability is the thing an instance admin grants to a NAMED agent to
# close that: without the grant, the agent key is refused — on a sibling AND on
# itself. `skills.manage` is the first (only designated agents may change an
# agent's skills; since #2703 an assignment also writes the skill's executable
# files into the target in the same call).
#
# ALLOWLIST, not a denylist (#2323): `mcp_scope` is free text, so the shape is
# "these scopes pass, this one passes with a grant, everything else is
# refused" — a future scope is refused until someone decides otherwise.
#   * ADMIN_GATE_SCOPES ({None, user, system}) — humans (JWT / user key) and
#     `trinity-system`: unchanged by the ruling.
#   * `agent` — passes only while its agent holds the capability (a LIVE row).
#   * everything else — connector, ops, portal_delegate, a scope invented
#     tomorrow — refused. Ephemeral ("ghost") agents are scope `agent` and are
#     fenced earlier, at auth, by `_enforce_ephemeral_key_fence`; the grant
#     route also refuses to grant one.
# The gate never reads `agent_permissions` and granting never writes it:
# permission to CALL an agent and permission to change its skills are
# independent in both directions (ruling 2026-09-17).
# ============================================================================

# The named refusal per capability: the machine-readable code an agent can branch
# on, and a sentence that says what is missing and where it is granted.
# trinity-enterprise#164: every refusal also tells the agent how to ASK for the
# permission. Approving that ask is a notification only — the grant itself is
# made by an admin in a signed-in session, never by answering a queue item.
def _ask_for_it(capability: str) -> str:
    """How to ASK for `capability` (ent#164) — one sentence per refusal.

    #3236 review: the ask surface has no `ask_class` field (that exists only on
    seat decisions) and MCP `ask_operator` drops unknown fields, so the
    instruction uses the fields that exist. The permission id goes in the title
    VERBATIM: that is what the agent's Settings (ent#756) matches to list its
    open permission requests. There is no grant through the queue — an admin
    grants it from a signed-in session.
    """
    return (
        f" To request it, raise an ask to your operator (type 'question') whose "
        f"title includes '{capability}'; approving the ask does not grant it. An "
        f"instance admin grants it in the agent's Settings \u2192 Permissions to "
        f"change itself (or PUT /api/agents/{{agent}}/capability-grants/{capability})."
    )


_CAPABILITY_REFUSALS = {
    "skills.manage": (
        "skill_management_not_permitted",
        "This agent does not hold the skill-management permission, which changing "
        "any agent's skills requires \u2014 its own included. An instance admin can "
        "grant it in Settings \u2192 Agents \u2192 Skill managers." + _ask_for_it("skills.manage"),
    ),
    "schedules.manage": (
        "schedule_management_not_permitted",
        "This agent does not hold the schedule-management permission, which "
        "creating, changing, enabling, disabling or deleting ANOTHER agent's "
        "schedules requires, as does creating, reading, signing or revoking "
        "any schedule's webhook \u2014 its own included. An agent's own schedules "
        "otherwise need no grant." + _ask_for_it("schedules.manage"),
    ),
    "instructions.manage": (
        "instruction_management_not_permitted",
        "This agent does not hold the instruction-management permission, which "
        "writing an agent's CLAUDE.md, AGENTS.md or .claude/ files (other than "
        "skills), or resetting it to main (reset-to-main-preserve-state), "
        "requires \u2014 its own included." + _ask_for_it("instructions.manage"),
    ),
    "agents.manage": (
        "agent_management_not_permitted",
        "This agent does not hold the agent-management permission, which creating, "
        "deleting, deploying or reconfiguring agents requires (spawning an "
        "ephemeral helper does not). Even with it, an agent reaches only agents "
        "its owner owns, deletes only agents it spawned, and cannot change its "
        "own read-only mode or guardrails." + _ask_for_it("agents.manage"),
    ),
    "projects.manage": (
        "project_management_not_permitted",
        "This agent does not hold the project-management permission, which creating "
        "a Workspace project on its owner's behalf, or importing one of its own "
        "folder projects, requires. Working on a project it is already on needs no "
        "grant; adding people or changing who can see a project is never granted."
        + _ask_for_it("projects.manage"),
    ),
}


def acting_agent_name(current_user) -> Optional[str]:
    """The AGENT behind a request, for attribution (ent#596, Tandem R29).

    `current_user.agent_name` is populated only for `scope == "agent"`, so the
    system agent's writes would otherwise be indistinguishable from a human's —
    the one distinction the attribution exists to keep. None for a human.
    """
    scope = getattr(current_user, "mcp_scope", None)
    if scope == "agent":
        return getattr(current_user, "agent_name", None) or None
    if scope == "system":
        from db.agents import SYSTEM_AGENT_NAME
        return SYSTEM_AGENT_NAME
    return None


def capability_refusal(current_user, capability: str) -> Optional[tuple]:
    """`None` when this principal may use `capability`; else `(code, message)`.

    Pure apart from one DB read, so the whole scope matrix is testable without
    a request. A principal with no `mcp_scope` at all fails CLOSED — the
    `_SCOPE_ABSENT` sentinel, never `getattr(..., None)`, which would make an
    absent attribute the privileged JWT value (the #2323 trap).
    """
    code, message = _CAPABILITY_REFUSALS.get(
        capability, ("capability_not_permitted", f"This key may not use '{capability}'.")
    )
    scope = getattr(current_user, "mcp_scope", _SCOPE_ABSENT)
    if scope is _SCOPE_ABSENT:
        return code, "Principal carries no mcp_scope; cannot satisfy a capability gate."
    if scope in ADMIN_GATE_SCOPES:
        return None
    if scope == "agent":
        agent = getattr(current_user, "agent_name", None)
        if agent and db.agent_has_capability(agent, capability):
            return None
        return code, message
    return code, f"A '{scope}' key cannot do this: {message}"


async def _audit_capability(
    request: Request, current_user: User, action: str, capability: str,
    target: Optional[str], **details,
) -> None:
    """One AUTHORIZATION row about a capability. Best-effort: an audit failure
    never changes what the caller gets. Safe with `request=None`, for a fence
    applied off the request path (agent creation from a system deploy, #4387)."""
    try:
        from services.platform_audit_service import (
            platform_audit_service, AuditEventType, principal_actor,
        )
        # The ACTOR is the agent, not its owner (Tandem R29): `principal_actor`
        # files a prompt-injected agent's attempt as the agent's, never as the
        # owner's own act. Shared with the template-source bound (ent#591).
        actor = principal_actor(current_user)
        await platform_audit_service.log(
            event_type=AuditEventType.AUTHORIZATION,
            event_action=action,
            source="api",
            **actor,
            actor_ip=getattr(getattr(request, "client", None), "host", None),
            target_type="agent",
            target_id=target,
            endpoint=(getattr(request, "scope", None) or {}).get("path"),
            request_id=getattr(getattr(request, "state", None), "request_id", None),
            details={"capability": capability, "method": getattr(request, "method", None), **details},
        )
    except Exception:  # noqa: BLE001
        logger.warning("capability audit failed for %s (%s)", capability, action)


async def _audit_capability_use(
    request: Request, current_user: User, capability: str, target: Optional[str],
) -> None:
    """`capability_used`, once per capability and target per request. A metric
    declaration write passes the route fence and then the Files write it
    delegates to, both on `instructions.manage`: one call, one row."""
    state = getattr(request, "state", None)
    used = getattr(state, "capability_used", None)
    if not isinstance(used, set):
        used = set()
        if state is not None:
            state.capability_used = used
    if (capability, target) in used:
        return
    used.add((capability, target))
    await _audit_capability(request, current_user, "capability_used", capability, target)


async def enforce_agent_capability(
    request: Request, current_user: User, capability: str, *,
    target: Optional[str] = None, owner_bound: bool = False,
) -> None:
    """Refuse with a named 403 — and an audit row — unless the principal may use
    `capability`. The refused attempt of a prompt-injected agent is exactly the
    event worth keeping, so a refusal is recorded, not only returned.

    An agent key the grant admits leaves one `capability_used` row
    (trinity-enterprise#871). It means the grant cleared this call, not that
    the change landed: a handler can still refuse afterwards. No other principal
    writes one, because no grant decided their call.

    `owner_bound` is for a route that names its target: a holder then reaches
    only agents its owner OWNS (#3236 review + validation). Every fenced handler
    authorises through `can_user_access_agent` / `can_user_share_agent`, which
    admit any `role == "admin"` — and an agent key carries its owner's role — so
    without this one grant on a default admin-owned install reached every agent
    on the instance, other users' included. `owner_username` equality, never the
    admin short-circuit; not-owned and nonexistent answer the same 404, so a
    holder learns nothing about agents outside its owner's. Only then does the
    request's reach admit the target (ent#629): a fence that refused records no
    reach and no use.
    """
    refusal = capability_refusal(current_user, capability)
    if refusal is not None:
        code, message = refusal
        await _audit_capability(request, current_user, "capability_refused", capability, target, code=code)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": code, "capability": capability, "message": message},
        )
    if not _is_agent_principal(current_user):
        return
    if owner_bound and target:
        if not owner_owns_agent(current_user, target):
            await _audit_capability(request, current_user, "capability_refused", capability, target,
                                    code="capability_target_not_owned")
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
        _admit_capability_reach(current_user, target)
    await _audit_capability_use(request, current_user, capability, target)


async def record_capability_use(
    request: Request, current_user: User, capability: str, *, target: Optional[str] = None,
) -> None:
    """`capability_used` for a write that judges by `capability_refusal` itself,
    with no fence to write the row: a manifest deploy's skill phases, an honoured
    skill-set probe. Never raises: it runs mid-way through work already done."""
    try:
        if not _is_agent_principal(current_user) or capability_refusal(current_user, capability) is not None:
            return
    except Exception:  # noqa: BLE001
        logger.warning("capability use check failed for %s", capability)
        return
    await _audit_capability_use(request, current_user, capability, target)


def can_manage_agent_skills(current_user: User, agent_name: str) -> bool:
    """The non-raising form of `get_skill_managed_agent_by_name` (#3052).

    For a READ that has one privileged option — `GET .../skill-sets?probe=true`
    runs an in-container exec — the read stays open to anyone who can see the
    agent, and the option is honoured only for a principal who would pass the
    writes' fence: the skills-manage capability, then the owner fence (a
    connector key never passes it). Everyone else gets the unprivileged read.

    Never raises and never writes an audit row: a downgraded read is not a
    refused write. Fails closed on the shapes the fence refuses (no
    `mcp_scope`, an unknown scope, a connector key).
    """
    from db.capability_grants import CAPABILITY_SKILLS_MANAGE
    if getattr(current_user, "connector_agent", None):
        return False
    if capability_refusal(current_user, CAPABILITY_SKILLS_MANAGE) is not None:
        return False
    if _is_agent_principal(current_user) and not owner_owns_agent(current_user, agent_name):
        # The same bound as the write fence: a holder reaches only agents its
        # owner OWNS — `can_user_share_agent` is True for any agent when the
        # owner is admin (#3346 review).
        return False
    return bool(db.can_user_share_agent(current_user.username, agent_name))


def _path_agent(request: Request) -> Optional[str]:
    params = getattr(request, "path_params", None) or {}
    return params.get("agent_name") or params.get("name")


def owner_owns_agent(current_user, target: str) -> bool:
    """`owner_username` equality: the bound every capability holder meets. Never
    the admin short-circuit an agent key's owner role carries, and never the
    system agent: an admin owns it, and what lands there runs under a key that
    bypasses every permission check, so one narrow grant would be all of them."""
    owner = db.get_agent_owner(target) or {}
    return (bool(owner) and not owner.get("is_system")
            and owner.get("owner_username") == current_user.username)


def agent_key_is_share_viewer(current_user, agent_name) -> bool:
    """Whether an AGENT's key reads `agent_name` as a person the agent is
    shared with would (trinity-enterprise#1844).

    The viewer tier asked what kind of key it had, never whose: any agent's key
    was key tier on every agent it could reach, so a person an agent is only
    shared with read all of it through an agent they own and one call
    permission. An agent's key now keeps the full view of ANOTHER agent only
    when the key's owner is that agent's recorded owner (`owner_owns_agent`:
    never the admin role an agent key carries, never the system agent) and the
    key may reach it (`agent_may_reach`: a call permission, an agent it spawned, or a
    capability the request was admitted by).

    False, before any lookup, for a key that is not an agent's (system, ops,
    connector: they name no agent) and for the agent's own key on its own
    agent. True whenever the answer cannot be had: no target name, an owner
    with no username (`None == None` is not ownership), a target with no owner
    record, a lookup that raises. Asked AFTER the shared-turn rule (ent#926),
    which it never overrides."""
    agent = agent_principal_name(current_user)
    if agent is None or agent == agent_name:
        return False
    username = getattr(current_user, "username", None)
    if not (isinstance(agent_name, str) and agent_name and isinstance(username, str) and username):
        return True
    try:
        return not (owner_owns_agent(current_user, agent_name) and agent_may_reach(current_user, agent_name))
    except Exception:  # noqa: BLE001 — fail closed: an unreadable owner or permission is share tier
        logger.warning("[ent#1844] owner or reach lookup failed; an agent key reads at the share tier",
                       exc_info=True)
        return True


def capability_fence(capability: str, *, own_agent_exempt: bool = False,
                     ephemeral_target_exempt: bool = False):
    """A route-level dependency: refuse an agent principal that does not hold
    `capability` (trinity-enterprise#164), with the same named 403 and audit
    row as `skills.manage`. Humans, `user`- and `system`-scoped keys pass —
    the route's own owner/access check still applies to them.

    Attach as `dependencies=[Depends(capability_fence(X))]` so it runs before
    the route's parameters — a non-holder gets one uniform 403 whether or not
    the target exists (#186). The returned function's name carries the
    capability, so the guard tests can read it off FastAPI's dependant graph.

    `own_agent_exempt`: an agent acting on ITSELF passes without the grant. Used
    for `schedules.manage` (decided 2026-10-05): an agent's own schedules are its
    own use (#2996 — `create_schedule` / `enable_schedule` via MCP), already
    bounded by autonomy, which stays person-only; the grant is what it needs to
    change ANOTHER agent's schedules.

    `ephemeral_target_exempt`: discarding an ephemeral ("ghost") agent needs no
    grant — ent#69 governs ghosts (spawn and discard), decided 2026-10-05.

    A holder that passes is then bounded to its owner's agents
    (`enforce_agent_capability`'s `owner_bound`) whenever the route names a
    target — the capability check runs first, so a non-holder's 403 never
    depends on whether the target exists (#186).
    """
    async def fence(request: Request, current_user: User = Depends(get_current_user)) -> None:
        target = _path_agent(request)
        is_agent = (getattr(current_user, "mcp_scope", None) == "agent"
                    and bool(getattr(current_user, "agent_name", None)))
        if (own_agent_exempt and target and is_agent
                and current_user.agent_name == target):
            return
        if ephemeral_target_exempt and target:
            from database import db as _db
            info = _db.get_agent_ephemeral_info(target)
            if isinstance(info, dict) and info.get("is_ephemeral"):
                return
        await enforce_agent_capability(request, current_user, capability, target=target, owner_bound=True)
    fence.__name__ = f"capability_fence_{capability.replace('.', '_')}"
    return fence


def _is_capability_agent_key(current_user) -> bool:
    """The caller `require_person_or_capability` judges by its grant: an agent
    key that is not a vouched loopback. Every other caller meets `assert_person`."""
    return bool(getattr(current_user, "mcp_scope", None) == "agent"
                and getattr(current_user, "agent_name", None)
                and not getattr(current_user, "vouched_source_agent", None))


def person_or_capability_admits(current_user, capability: str, target: str) -> bool:
    """Would `require_person_or_capability(capability)` admit this caller on
    `target`? The same predicate, answered without raising or writing the
    refusal's audit row, for a response field that says what the caller may do
    (`ScheduleResponse.can_manage_webhook`, trinity-enterprise#719). Not for a
    route with `self_person_only`."""
    if _is_capability_agent_key(current_user):
        return capability_refusal(current_user, capability) is None and owner_owns_agent(current_user, target)
    return is_person_principal(current_user) and not getattr(current_user, "vouched_source_agent", None)


def require_person_or_capability(capability: str, *, self_person_only: bool = False):
    """`require_person`, except that an AGENT holding `capability` passes
    (trinity-enterprise#164 — the reconfigure routes were person-only, so no
    agent could hold the power the grant exists to give an orchestrator).

    Only the agent case changes: an agent key without the grant gets the named
    capability refusal; every other principal meets `assert_person` exactly as
    before, so a user-scoped or connector key gains nothing.

    Two bounds on a holder (#3236 review), because these routes authorise
    through `assert_agent_owner` → `can_user_share_agent`, which is True for any
    `role == "admin"` — and an agent key carries its owner's role:

    * **Reach** — the target must be an agent its owner actually OWNS
      (`owner_username` equality, never the admin short-circuit). Without this,
      one grant on a default admin-owned install reached every agent on the
      instance, other users' included. Not-owned and nonexistent answer the
      same 404, so a holder learns nothing about agents outside its owner's.
    * **Self** — with `self_person_only`, a holder cannot target ITSELF. Used
      for read-only mode and guardrails: the agent the setting constrains must
      not be the one that lifts it (the grant-vs-use line, Invariant #8).
    """
    async def dep(request: Request, current_user: User = Depends(get_current_user)) -> User:
        if _is_capability_agent_key(current_user):
            target = _path_agent(request)
            if self_person_only and target == current_user.agent_name:
                assert_person(current_user)
            await enforce_agent_capability(request, current_user, capability, target=target, owner_bound=True)
            return current_user
        assert_person(current_user)
        return current_user
    dep.__name__ = f"require_person_or_{capability.replace('.', '_')}"
    return dep


async def get_skill_gate_readable_agent_by_name(
    agent_name: str = Path(..., description="Agent name from path"),
    current_user: User = Depends(get_current_user),
) -> str:
    """The route's dependency over `assert_skill_gates_readable`."""
    return assert_skill_gates_readable(agent_name, current_user)


def assert_skill_gates_readable(agent_name: str, current_user: User) -> str:
    """Who may read an agent's skill gate map (trinity-enterprise#753).

    An ALLOWlist decided on the principal first, so a refused scope learns
    nothing about the target (403 before any lookup):

    * a person (signed-in session or the person's own user-scoped key) and the
      system key — anything they may access (`get_authorized_agent_by_name`,
      uniform 404);
    * an agent key — its OWN gates (the in-container hook pulls; nothing is
      pushed into the workspace), or, holding `skills.manage`, an agent its
      owner OWNS (the orchestrator reports drift), never the system agent
      (`owner_owns_agent`). Never the admin short-circuit an agent key's owner
      role would otherwise carry. Any other target is the same 404 as an agent
      that does not exist;
    * connector, portal delegate, any other scope and a principal with no scope
      at all — refused.
    """
    scope = getattr(current_user, "mcp_scope", _SCOPE_ABSENT)
    if ((scope in PERSON_SCOPES or scope == "system")
            and not getattr(current_user, "connector_agent", None)
            and not getattr(current_user, "portal_delegate", False)):
        return get_authorized_agent_by_name(agent_name=agent_name, current_user=current_user)
    own = getattr(current_user, "agent_name", None)
    if scope == "agent" and own and not getattr(current_user, "vouched_source_agent", None):
        from db.capability_grants import CAPABILITY_SKILLS_MANAGE
        holder = capability_refusal(current_user, CAPABILITY_SKILLS_MANAGE) is None
        # One owner read for every caller that reaches it (#186). A holder meets
        # the bound every capability fence applies, which refuses the system agent.
        if agent_name == own:
            if db.get_agent_owner(agent_name):
                return agent_name
        elif holder and owner_owns_agent(current_user, agent_name):
            return agent_name
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"code": "skill_gates_not_readable",
                "message": "This key cannot read an agent's skill gates."},
    )


async def get_skill_managed_agent_by_name(
    request: Request,
    agent_name: str = Path(..., description="Agent name from path"),
    current_user: User = Depends(get_current_user),
) -> str:
    """The fence for every route that changes an agent's skills (ent#596).

    The capability check runs FIRST, then the owner fence. The order is the
    point: a non-holder gets one uniform 403 whether or not the target exists,
    so the refusal is never an existence oracle (#186), and it always names the
    missing permission. A holder then meets the unchanged owner fence — the grant
    never widens reach beyond the owner's own agents.

    A composed dependency rather than a first-line call in each handler: a
    convention has no guard, and the next route added to `routers/skills.py`
    would forget it. `tests/unit/test_ent596_skill_manager.py` asserts every
    skill-changing route there depends on this.
    """
    from db.capability_grants import CAPABILITY_SKILLS_MANAGE
    # The bound every capability fence applies (trinity-enterprise#629 × #596):
    # the owner must OWN the target, then the request's reach admits it. One
    # mechanism — the owner fence below is the narrowed one.
    await enforce_agent_capability(
        request, current_user, CAPABILITY_SKILLS_MANAGE, target=agent_name, owner_bound=True
    )
    return get_owned_agent_by_name(agent_name=agent_name, current_user=current_user)


# ============================================================================
# Imperative auth-guard family (INV-8, #1310)
# ============================================================================
# Callable from any router BODY (not a Depends), for the sites where the agent
# name is DERIVED from a resolved resource (a session / notification /
# subscription / execution row) or the gate is COMPOSITE — where a
# path-dependency can't reach. Each raises 403 and is access-first (no existence
# lookup → self-uniform per #186); the agent-name helpers run
# _enforce_connector_scope first, matching the path-dependencies' second fence.
#
# Rule of thumb: agent name IN the path → prefer the path-dependency
# (AuthorizedAgent[ByName] / OwnedAgent[ByName], uniform-404). Agent name
# DERIVED / composite → use an imperative helper here (403, self-uniform).
# ============================================================================


def assert_admin(
    current_user: User,
    *,
    detail: str = "Admin access required",
    allow_scopes: Optional[frozenset] = None,
) -> None:
    """Imperative admin gate — parity with the ``require_admin`` Depends form.

    Rejects connector AND agent principals (neither is a human admin), then
    requires ``role == "admin"``. Raises 403 on failure; returns None on success.
    Use in a router body where the admin check is inline rather than a ``Depends``.

    ent#293 — an ADMIN gate is never agent-callable.

    An agent-scoped key resolves to its owner CARRYING THE OWNER'S ROLE, so on a
    default admin-owned install every agent's injected `TRINITY_MCP_API_KEY`
    satisfied this gate. ent#297 traced FIVE occurrences of one class —
    trinity-ops-agent#232, #1644 (retention acknowledge), #1816 (system-agent
    restart), ent#236 and ent#293 (skills-library repointing) — each previously
    closed by bolting `reject_agent_principal` onto one more endpoint, 18 of
    them, against 114 admin-gated call sites. Five occurrences means the GATE
    was wrong, not the endpoints, so the rejection moves here.

    Note this closes the class for THIS gate and `assert_admin`. It does not
    reach `require_role("admin")`, a third spelling that must not exist — see
    `require_role`'s docstring for why it stays permissive and the guard that
    keeps the spelling from coming back.

    Safe by construction, verified rather than assumed: the agent-key flows that
    must keep working — heartbeat, structured reports, the #1083 result callback
    — authorize on `current_user.agent_name` self-checks and never touch an admin
    gate. System-scoped keys are unaffected because `User.agent_name` is set only
    for `scope == "agent"`, so `trinity-system` still passes.

    This is the grant-vs-use line from `learnings.md`: the endpoint that USES a
    capability may be agent-callable; the endpoint that GRANTS one is human-only.
    """
    _reject_connector_principal(current_user)
    reject_agent_principal(current_user)
    _reject_scope_at_admin_gate(current_user, allow_scopes)
    if current_user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def assert_agent_access(current_user: User, agent_name: str, *, detail: str = "Access denied") -> None:
    """Imperative agent read-access gate — 403 unless the caller can access
    ``agent_name`` (``db.can_user_access_agent``; admin short-circuits True).

    Access-first → self-uniform (403 before any existence lookup; no
    404-then-403 enumeration oracle, #186). Runs ``_enforce_connector_scope``
    first so the connector boundary is enforced identically to the path-deps.
    """
    _enforce_connector_scope(current_user, agent_name, owner_op=False)
    if not (db.can_user_access_agent(current_user.username, agent_name)
            and agent_may_reach(current_user, agent_name)):  # ent#629
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


OWN_AGENT_DETAIL = "Agent-scoped key may only act as its own agent"


def assert_own_agent(
    current_user: User,
    agent_name: str,
    *,
    detail: Any = OWN_AGENT_DETAIL,
    refusal: Optional[Callable[[], HTTPException]] = None,
) -> None:
    """The agent-key self-gate (trinity-enterprise#840) — 403 when a key that
    acts as one agent names a different one.

    An agent key resolves to its owner carrying the owner's role, so
    ``AuthorizedAgent`` / ``assert_agent_access`` answer "may this key reach that
    agent" (since ent#629: itself, its permission-edge targets, the agents it
    spawned), never "is it acting on its own agent". A route an agent key may
    call that reads or changes one agent's state calls this as its FIRST
    statement, after the docstring, on its ``get_current_user`` principal and
    the path agent. That shape is what the route census
    (``tests/unit/_route_census.py``) recognises for ``AGENT_CALLABLE_SELF``.
    On a route with an access dependency it runs after that dependency, so a
    nonexistent or out-of-reach agent gets its uniform 404 and only an agent the
    key already reaches gets this 403; on a route without one it runs before
    any lookup. Either way the refusal discloses nothing new (#186).

    Two keys act as an agent: an agent-scoped key (``agent_principal_name``, the
    predicate ``agent_may_reach`` uses) and the system key, which carries no
    agent name on REST and acts as ``trinity-system`` (trinity-enterprise#719) —
    the rule ``get_self_acting_agent`` already applies. An admin's user key
    admitted to act for an agent is held to that agent too (ent#1024). Its scope is read with
    the ``_SCOPE_ABSENT`` sentinel and compared to the string, so a test double
    whose ``mcp_scope`` is absent or a mock is not the system key. A no-op for
    every other principal — a person, an unadmitted ``user`` key, a connector
    key, the event loopback: whether those may reach the agent is the access check's question,
    not this one's.

    ``detail`` is the route's own message. ``refusal`` builds the exception
    instead, for a router whose access dependency answers a uniform 404 and
    whose self refusal must stay byte-identical to it.
    """
    # ent#1024: an admin acting on behalf of an agent is held to that agent the
    # way the agent's own key is.
    caller = agent_principal_name(current_user) or act_as_agent_of(current_user)
    if caller is None and getattr(current_user, "mcp_scope", _SCOPE_ABSENT) == "system":
        from db.agents import SYSTEM_AGENT_NAME
        caller = SYSTEM_AGENT_NAME
    if caller is None or caller == agent_name:
        return
    if refusal is not None:
        raise refusal()
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def assert_agent_owner(current_user: User, agent_name: str, *, detail: str = "Not authorized",
                       asks_the_list: bool = False) -> None:
    """Imperative agent owner gate — 403 unless the caller owns ``agent_name``
    (``db.can_user_share_agent``; owner-or-admin).

    **NOT delete-authorization.** ``can_user_share_agent`` does NOT carry the
    ``is_system`` guard that ``can_user_delete_agent`` (``db/agents.py``) does —
    a delete path must keep using the delete predicate, never this helper. Runs
    the connector owner-op fence first (connectors can never own).
    ``asks_the_list``: see ``restricted_agent_turn``.
    """
    _enforce_connector_scope(current_user, agent_name, owner_op=True)
    if not (db.can_user_share_agent(current_user.username, agent_name)
            and agent_may_reach(current_user, agent_name, manage=True)):  # ent#629
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    # ent#926: an agent's key resolves to its owner, so an owner check inside a
    # handler (a force-reset pull) would pass it in a shared person's turn.
    if restricted_agent_turn(current_user, asks_the_list=asks_the_list):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=_turn_refusal_detail(current_user, "owner_tier"))


# ---------------------------------------------------------------------------
# Viewer tier on an agent's executions (trinity-enterprise#875)
#
# `can_user_access_agent` (admin | owner | shared) means "may chat with this
# agent". The execution and control routes read it as "may read and steer
# everyone's turns". These helpers name the three callers those routes have to
# tell apart, so each route asks one question instead of re-spelling it:
#
#   owner  a PERSON who owns the agent, or an admin: sees every row.
#   share  any other PERSON with access (a JWT, or their own user-scope key):
#          sees only the executions they started.
#   key    an agent, system, ops, ops_write or connector key: unchanged
#          (ent#875 ruling — an agent reading its own executions stays full;
#          that residual and the fleet-wide default are ent#926). `ops_write`
#          (#3180) is listed because its one execution route, terminate, is for
#          ending any stuck turn on an agent its admin owner reaches.
#          An AGENT's key is key tier on its own agent, and on another agent
#          only when its owner is that agent's recorded owner and it may reach
#          it; anywhere else it is share tier (`agent_key_is_share_viewer`,
#          trinity-enterprise#1844: "an agent reading its own executions" had
#          been given to every agent's key on every agent).
#
# An ALLOWlist both ways, for the reason `is_person_principal` is one:
# `mcp_api_keys.scope` is free text, so every scope this module has not heard
# of (portal_delegate, a sixth one a future PR invents) resolves to SHARE and is
# filtered — it never inherits the unfiltered `key` view by default.
# ---------------------------------------------------------------------------

VIEWER_OWNER = "owner"
VIEWER_SHARE = "share"
VIEWER_KEY = "key"

_VIEWER_KEY_SCOPES = frozenset({"agent", "system"})


def viewer_principal_kind(current_user: User) -> str:
    """"person" | "key" | "other" — which kind of caller this is, before any
    agent is named. "other" is every non-person principal this module does not
    list as a key (fail closed: it is filtered like a share holder)."""
    if is_person_principal(current_user) and not getattr(
        current_user, "vouched_source_agent", None
    ):
        return "person"
    scope = getattr(current_user, "mcp_scope", "__missing__")
    agent = getattr(current_user, "agent_name", None)
    connector = getattr(current_user, "connector_agent", None)
    if (
        (isinstance(agent, str) and agent)
        or (isinstance(connector, str) and connector)
        or scope in _VIEWER_KEY_SCOPES
        or scope in (OPS_SCOPE, OPS_WRITE_SCOPE)
    ):
        return "key"
    return "other"


EXECUTION_ID_HEADER = "X-Trinity-Execution-Id"
_MANUAL_EXECUTION_ID = "manual"
_MAX_EXECUTION_ID_LEN = 128


def record_acting_turn(request, principal: User) -> None:
    """Note which turn an AGENT-scoped key is acting in (trinity-enterprise#926).

    The MCP server forwards the spawning process's `TRINITY_EXECUTION_ID` as
    `X-Trinity-Execution-Id` (#2392). Only an agent key's request is read: no
    other principal acts for anyone else's turn."""
    if getattr(principal, "mcp_scope", None) != "agent" or not principal.agent_name:
        return
    raw = request.headers.get(EXECUTION_ID_HEADER) if request is not None else None
    if isinstance(raw, str) and raw and len(raw) <= _MAX_EXECUTION_ID_LEN:
        principal._acting_execution_id = raw


def acting_turn_user_id(current_user: User) -> Optional[int]:
    """The person an agent key's reads are narrowed to, or None for the full view.

    trinity-enterprise#875 left an agent's key at the full view; an agent acts
    for whoever chats with it, so while it runs a turn for a person the agent is
    merely shared with, its own reads are that person's (ent#926).

    The `X-Trinity-Execution-Id` header is NOT proof of which turn a request
    comes from: nothing on this side stops a running turn from calling the API
    with the agent's key and omitting the header, sending `manual`, or naming
    another turn. So the decision starts from the LEDGER — the people of the
    agent's running turns whose reads are a person's
    (`turn_tier_service.running_reads_people`) — and the header can only narrow
    further, never widen:

      * not an agent key                                   -> None;
      * an id that is not one of the key's agent's executions -> `NO_ROWS_USER_ID`;
      * the header names a turn whose reads are a person's
        (`turn_tier_service.reads_as_person`: a `share` turn, a seated person's,
        a member's or a delegated one) -> that turn's person, provided no other
        person's such turn is running (otherwise `NO_ROWS_USER_ID`);
      * otherwise (no header, `manual`, the owner's own turn): no such turn
        running -> None (the full view); exactly one person's -> that person;
        several, or one with no platform user (a public link, a channel)
        -> `NO_ROWS_USER_ID`;
      * before all of these but the first: a turn is running whose reply people
        other than its own person may read (`turn_tier_service.reply_is_shared`:
        a room, a group thread, a call, work handed on from one of them, or one
        nobody can be told for) -> `NO_ROWS_USER_ID`, whichever turn the header
        names. What the person ran elsewhere would be read out to everybody
        there. `acting_turn_person_id` is the answer without this line, for what
        is not a read of runs.

    Fails closed: a ledger that cannot be read returns `NO_ROWS_USER_ID`. The
    turn is the KEY's agent's, whatever agent the route names.

    This function only narrows. The one read the header opens is by id and sits
    beside it: `acting_turn_reach` (#4173).

    A narrowed answer is noted for the response (`X-Trinity-Read-Narrowed`,
    trinity-enterprise#978): here, where the view is decided and before any row
    is read, so every reader that narrows through this function is marked and
    the marker never depends on a row."""
    person, code = _acting_turn_narrowing(current_user)
    if person is not None:
        read_narrowing.note(code)
    return person


def acting_turn_person_id(current_user: User) -> Optional[int]:
    """The person an agent's key acts for, or None for the key's owner:
    `acting_turn_user_id` without the question who reads the turn's reply.

    For what shows nobody a run: ending one, who switched a schedule, whose
    webhook it is, whose reminders. In a room that is still the person who
    wrote. Never ask it for a read of runs."""
    person, code = _acting_turn_narrowing(current_user, reads_runs=False)
    if person is not None:
        read_narrowing.note(code)
    return person


def _acting_turn_narrowing(current_user: User, held=None, *,
                           reads_runs: bool = True) -> Tuple[Optional[int], Optional[str]]:
    """`acting_turn_user_id`'s answer and why it is narrowed: one of
    `turn_tier_service.READ_NARROWED_CODES`, None for the full view.

    `held` is another rule for which turns narrow, over `turn_actor`'s answer
    (`conversation_user_id`, `reminder_row_scope`); without it, `reads_as_person`.
    `reads_runs`: the answer is for a read of runs, so a turn whose reply others
    may read narrows it to nothing. Only with the default `held`.

    What the code can tell a caller about a turn id it chooses to send ("share
    turn" here is any turn `held` picks, "owner turn" any other):

      * while a turn runs whose reply others may read, every id reads
        `shared_reply` (a read of runs only);
      * else, while a share turn runs, every id that is not itself a RUNNING share
        turn of the agent (unknown, an owner turn's, a finished share turn's,
        none at all) reads `running_turn`, so the code does not say whether
        such an id exists or whose it was;
      * `turn_person` is said only of a share turn that is itself running (a
        turn whose process can make a request always is). That confirms one
        thing to a caller that already holds the id: it is a share turn running
        on the caller's own agent;
      * with no share turn running, an owner turn's id (or none) reads the full
        view and an unknown or finished-share id reads narrowed (`unverified`).
        That difference is the view's, and predates the marker."""
    agent = getattr(current_user, "agent_name", None)
    if getattr(current_user, "mcp_scope", None) != "agent" or not (isinstance(agent, str) and agent):
        return None, None
    # Imported here, like `turn_tier_service`: this module's import surface
    # stays `models.User`, which is all a test that stubs `models` provides.
    from models import TaskExecutionStatus
    from services import turn_tier_service
    asks_who_reads = reads_runs and held is None
    try:
        people = (turn_tier_service.running_reads_people(db, agent) if held is None
                  else turn_tier_service.running_people(db, agent, held))
        if asks_who_reads and turn_tier_service.a_shared_reply_runs(db, agent):
            return NO_ROWS_USER_ID, turn_tier_service.READ_NARROWED_SHARED_REPLY
        run = getattr(current_user, "_acting_execution_id", None)
        if run and run != _MANUAL_EXECUTION_ID:
            execution = db.get_execution(run)
            actor = turn_tier_service.turn_actor(db, agent, execution=execution)
            tier, kind, _ = actor
            not_this_turn = (turn_tier_service.READ_NARROWED_RUNNING_TURN if people
                             else turn_tier_service.READ_NARROWED_UNVERIFIED)
            if tier == turn_tier_service.UNKNOWN:
                return NO_ROWS_USER_ID, not_this_turn
            if turn_tier_service.reads_as_person(tier, kind) if held is None else held(actor):
                person = turn_tier_service.turn_person(db, agent, execution)
                code = (turn_tier_service.READ_NARROWED_TURN_PERSON
                        if getattr(execution, "status", None) == TaskExecutionStatus.RUNNING
                        else not_this_turn)
                if person is None or people - {person}:
                    return NO_ROWS_USER_ID, code
                # A turn that has ended: the running ones were asked above.
                if asks_who_reads and turn_tier_service.reply_is_shared(db, agent, execution):
                    return NO_ROWS_USER_ID, code
                return person, code
            # An owner-tier header widens nothing: fall through to the ledger.
    except Exception:  # noqa: BLE001 — fail closed: an unreadable ledger narrows to nothing
        logger.warning("[ent#926] acting-turn read failed", exc_info=True)
        return NO_ROWS_USER_ID, turn_tier_service.READ_NARROWED_UNVERIFIED
    if not people:
        return None, None
    if len(people) == 1:
        (person,) = people
        if isinstance(person, int) and person > 0:
            return person, turn_tier_service.READ_NARROWED_RUNNING_TURN
    return NO_ROWS_USER_ID, turn_tier_service.READ_NARROWED_RUNNING_TURN


# An agent key acting in a turn the platform restricts (a shared person's, or a
# visitor's once the owner turned `visitor_shell` off) is refused, at the one
# auth entry point like the ephemeral and ops fences, on every route the route
# census rates owner tier and on an agent-naming route the census has never
# seen (ent#926 ruling 2026-10-19; PR #3778 review: a fixed list of regexes left
# every other owner-tier route open, because the agent's key resolves to its
# owner). Standing work (schedules and their webhooks and triggers, loops,
# reminders, events, event subscriptions: work that later runs as the owner) is
# refused to every turn that is not the owner's, a visitor's included whatever
# `visitor_shell` says (abilityai/trinity-enterprise#1624), with a coded detail.
# Known limit: with the switch on, a visitor's turn can run commands, and a
# run it starts on the agent with the key (rated as the owner's) or a process
# it leaves behind is not refused once the visitor's turn has ended.
# The table is `services/agent_route_tiers.json`, held to the code by the census test.

# The two codes a standing-work refusal carries (`detail={"code", "message"}`):
# the request's own turn is not the owner's, or a turn that is not the owner's
# is running on the agent and the request does not name it (retry after it ends).
STANDING_WORK_REFUSED_CODE = "standing_work_refused"
STANDING_WORK_TURN_RUNNING_CODE = "standing_work_turn_running"

STANDING_WORK_REFUSED = (
    "Work that runs later as the agent's owner (schedules, loops, reminders, events and "
    "event subscriptions) can only be set up in the owner's own turn. This turn is for a "
    "visitor or a person the agent is shared with. Ask the agent's owner to set it up."
)
OWNER_TIER_TURN_REFUSED = (
    "This turn is for a person the agent is shared with (or a visitor the owner has "
    "limited), and this is something only the agent's owner may do. Ask the agent's "
    "owner to do it."
)
# trinity-enterprise#978: the same two refusals when the caller's own turn is
# not known to be the restricted one. While a shared person's or a limited
# visitor's turn runs, every run on the agent is fenced (the ledger cannot tell
# which process sent a request), and "this turn is for a person" would misname
# the cause to the owner's own concurrent run. The text says "a turn", never
# "another turn": a request that sends no turn id may come from the restricted
# turn itself, and the sentence has to be true for it too.
_SHARE_TURN_RUNNING = (
    "A turn is running on this agent for a person it is shared with (or a visitor "
    "the owner has limited). Until that turn ends, no run on the agent can "
)
STANDING_WORK_REFUSED_RUNNING_TURN = (
    "A turn is running on this agent for a visitor or a person it is shared with. Until "
    "that turn ends, no run on the agent can set up work that runs later as the agent's "
    "owner: schedules, loops, reminders, events and event subscriptions. Try again after "
    "that turn ends."
)
OWNER_TIER_TURN_REFUSED_RUNNING_TURN = (
    _SHARE_TURN_RUNNING + "do what only the agent's owner may do. Try again after that "
    "turn ends."
)
# trinity-enterprise#1636: only the owner's list is why. True whichever turn asks.
OWNER_TIER_TURN_REFUSED_LIST = (
    "This agent's owner keeps some of its files or tools for themselves, and a turn that "
    "is not the owner's is running on it. Until that turn ends, no run on the agent can do "
    "what only the agent's owner may do. Ask the agent's owner to do it."
)


def _restricts(standing_work: bool, asks_the_list: bool = False):
    from services import turn_tier_service
    if standing_work:
        return turn_tier_service.may_not_leave_standing_work
    return (turn_tier_service.restricts_owner_tier if asks_the_list
            else turn_tier_service.may_not_act_as_owner)


def restricted_agent_turn(principal, *, standing_work: bool = False,
                          asks_the_list: bool = False) -> bool:
    """Whether `principal` is an agent key acting in a turn the platform rates
    below the owner (the shell's line: a shared person always, a visitor when
    the owner turned `visitor_shell` off, an unknown or foreign turn always),
    or in a seated person's turn, which has the shell and is held to the person
    all the same (`turn_tier_service.restricts_owner_tier`,
    trinity-enterprise#1318). With `standing_work`, the line for work that later
    runs as the owner: any turn that is not the owner's, a visitor's whatever
    the switch says (abilityai/trinity-enterprise#1624), and a seated person's
    (`turn_tier_service.may_not_leave_standing_work`, which adds every turn held
    to the owner's list of files and tools, trinity-enterprise#1636).

    While the owner keeps such a list, every turn held to it is restricted here
    too (`turn_tier_service.may_not_act_as_owner`): a member's, a delegated one,
    and a visitor's with the shell. Not with `asks_the_list`, for the door that
    asks the list about the very file it hands out (`share_file`).

    The turn header can only narrow: a call that omits it (a shell `curl` with
    the agent's key) or names an owner turn is still restricted while any
    running turn on the agent is (`running_turn_restricts`, the ledger — the
    rule the key's reads follow, ent#875). The price is the same as there: while
    a shared person's turn runs, the owner's concurrent runs are fenced too, and
    for standing work while a visitor's turn runs."""
    agent = getattr(principal, "agent_name", None)
    if getattr(principal, "mcp_scope", None) != "agent" or not (isinstance(agent, str) and agent):
        return False
    from services import turn_tier_service
    acting = turn_tier_service.acting_turn(db, principal)
    if acting is not None and _restricts(standing_work, asks_the_list)(db, agent, acting[0], acting[1]):
        return True
    if standing_work:
        return turn_tier_service.running_turn_restricts_standing_work(db, agent)
    return turn_tier_service.running_turn_restricts(db, agent, asks_the_list=asks_the_list)


def _refused_by_another_turn(principal, *, standing_work: bool = False) -> bool:
    """For a principal `restricted_agent_turn` already refused: is the cause a
    share-tier turn RUNNING on the agent, rather than a turn the request itself
    names as restricted (trinity-enterprise#978)?

    Chooses the refusal's words, never whether to refuse. True only when the
    turn the request names does not restrict (or it names none) and the ledger
    was read and shows a share-tier turn running; anything that cannot be
    confirmed (an unreadable ledger) keeps the original text. A request with no
    turn id from the restricted turn itself lands here too, which is why the
    text it selects does not say "another"."""
    agent = getattr(principal, "agent_name", None)
    from services import turn_tier_service
    try:
        acting = turn_tier_service.acting_turn(db, principal)
        if acting is not None and _restricts(standing_work)(db, agent, acting[0], acting[1]):
            return False
        return bool(turn_tier_service.running_share_people(db, agent))
    except Exception:  # noqa: BLE001 — only the wording depends on it
        return False


def _turn_refusal_detail(principal, refused: str):
    """The 403 detail of a route refused in a restricted turn: a plain string
    for an owner-tier route, `{"code", "message"}` for standing work
    (abilityai/trinity-enterprise#1624)."""
    if refused == "standing_work":
        if _refused_by_another_turn(principal, standing_work=True):
            return {"code": STANDING_WORK_TURN_RUNNING_CODE, "message": STANDING_WORK_REFUSED_RUNNING_TURN}
        return {"code": STANDING_WORK_REFUSED_CODE, "message": STANDING_WORK_REFUSED}
    # The list is read too: a turn that ended since the refusal leaves nothing
    # that restricts, and an agent without a list is not told it has one.
    from services import denied_access_service
    if (denied_access_service.agent_list(db, principal.agent_name).active
            and not restricted_agent_turn(principal, asks_the_list=True)):
        return OWNER_TIER_TURN_REFUSED_LIST
    another = _refused_by_another_turn(principal)
    return OWNER_TIER_TURN_REFUSED_RUNNING_TURN if another else OWNER_TIER_TURN_REFUSED


def _enforce_standing_work_fence(request, principal: User) -> None:
    from services import route_tier_service
    method = (getattr(request, "method", "") or "").upper()
    refused = route_tier_service.refused_in_restricted_turn(method, request)
    if refused is None:
        return
    # trinity-enterprise#1623: a schedule set up in a seated person's turn is
    # recorded as that person, never as the key's owner, and only while their
    # seated turn is the one restricted turn running (`seat_turn_schedule_person`).
    # On the agent's own schedules only: a sibling the key may reach keeps the 403.
    if (refused == "standing_work"
            and _path_agent(request) == getattr(principal, "agent_name", None)
            and route_tier_service.records_seat_turn_person(method, request)):
        from services import turn_tier_service
        person = turn_tier_service.seat_turn_schedule_person(db, principal)
        if person is not None:
            principal._seat_turn_person = person
            return
    if not restricted_agent_turn(principal, standing_work=refused == "standing_work",
                                 asks_the_list=route_tier_service.asks_the_list(method, request)):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                        detail=_turn_refusal_detail(principal, refused))


def seat_turn_schedule_person(current_user) -> Optional[int]:
    """The seated person the auth entry point let this agent key create a
    schedule as (trinity-enterprise#1623), or None: the route records that
    person, never the key's owner. Decided once, at the fence, so the route
    cannot reach a different answer after a turn ends."""
    return getattr(current_user, "_seat_turn_person", None)


def agent_viewer_tier(current_user: User, agent_name: str) -> str:
    """The caller's tier on `agent_name`'s executions: owner, share or key.

    OWNER is the `assert_agent_owner` predicate (the owner or an admin, with
    the ent#629 reach bound), evaluated here without raising. KEY is a key
    outside a shared person's turn; an agent's key on another agent keeps it
    only on an agent its owner owns (`agent_key_is_share_viewer`)."""
    kind = viewer_principal_kind(current_user)
    if kind == "key":
        # ent#926: an agent's key in a shared person's turn reads as that person.
        if acting_turn_user_id(current_user) is not None:
            return VIEWER_SHARE
        # trinity-enterprise#1844: on another agent, by whose key it is.
        return VIEWER_SHARE if agent_key_is_share_viewer(current_user, agent_name) else VIEWER_KEY
    if kind == "person" and db.can_user_share_agent(
        current_user.username, agent_name
    ) and agent_may_reach(current_user, agent_name, manage=True):
        return VIEWER_OWNER
    return VIEWER_SHARE


# What a share holder is told when a route returns the container's SINGLE shared
# state (its in-memory conversation, live tool activity, raw log): it holds every
# user's turns together, so it cannot be narrowed to one person's. Fixed text, no
# names or ids, so the refusal discloses nothing (Invariant #8).
SHARED_STATE_OWNER_TIER_DETAIL = {
    "code": "owner_tier_path",
    "message": (
        "This shows every user's activity on the agent, so only the agent's "
        "owner or an admin can open it. Your own conversations are under "
        "chat history."
    ),
}
# The same refusal when the owner's own turn would pass and only a turn running
# beside the call is why. "A turn", never "another": see `_SHARE_TURN_RUNNING`.
SHARED_STATE_TURN_RUNNING_DETAIL = {
    "code": "owner_tier_path",
    "message": (
        "A turn that is not the owner's is running on this agent, so its shared "
        "activity is closed to the agent's key for now. Try again when that turn "
        "has ended."
    ),
}


def _shared_state_detail(current_user: User, agent_name: str) -> dict:
    """The words of a refusal already decided; they never decide it."""
    from services import turn_tier_service
    # Only on the key's own agent: that is where the turn runs.
    if agent_principal_name(current_user) == agent_name:
        _, code = _acting_turn_narrowing(current_user, turn_tier_service.is_not_the_owners_own)
        if code == turn_tier_service.READ_NARROWED_RUNNING_TURN:
            return dict(SHARED_STATE_TURN_RUNNING_DETAIL)
    return dict(SHARED_STATE_OWNER_TIER_DETAIL)


def assert_not_share_viewer(current_user: User, agent_name: str) -> None:
    """403 a SHARE-tier caller on a route that returns or clears the container's
    shared state; owner, admin and key tiers pass (trinity-enterprise#875). An
    agent's key that names an agent its owner does not own is share tier
    (trinity-enterprise#1844), and an agent's key that has nobody's
    conversations (`conversation_user_id`) has not this mix of everybody's
    either. Every route on that state asks here."""
    if (agent_viewer_tier(current_user, agent_name) == VIEWER_SHARE
            or conversation_user_id(current_user) == NO_ROWS_USER_ID):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_shared_state_detail(current_user, agent_name),
        )


# Matches no row: every real `users.id` is positive. Returned for a share-tier
# caller whose principal carries no usable id, so a missing id fails CLOSED
# instead of reading as "no filter".
NO_ROWS_USER_ID = -1


def _acting_person_may_open(user_id: int, agent_name: str) -> bool:
    """May the person an agent key is acting for open `agent_name` at all
    (`db.can_user_access_agent`: admin, owner, shared)? Fails closed."""
    try:
        user = db.get_user_by_id(user_id)
        username = (user or {}).get("username")
        if not username:
            return False
        return db.can_user_access_agent(username, agent_name) is True
    except Exception:  # noqa: BLE001 — fail closed: an unreadable answer shows no rows
        logger.warning("[ent#1148] acting-person access lookup failed", exc_info=True)
        return False


def conversation_user_id(current_user: User) -> int:
    """Whose Session conversations and saved chat this caller has: their own id,
    or `NO_ROWS_USER_ID` for nobody's.

    An agent's key resolves to its owner. It has the owner's conversations only
    while no turn but the owner's own runs on its agent (an admin's counts as
    the owner's); while any other turn runs it has nobody's, not that turn's
    person's either: the turn a call names is not proof of who makes it. The
    rule looks at the turns that run when the call arrives. An unreadable
    ledger gives nobody's.

    Ask before a conversation is looked up, so one that exists and one that
    does not answer alike (`utils/read_narrowing.py`), and once per request:
    the turns can change between two reads."""
    from services import turn_tier_service
    person, code = _acting_turn_narrowing(current_user, turn_tier_service.is_not_the_owners_own)
    if person is None:
        return current_user.id
    read_narrowing.note(code)
    return NO_ROWS_USER_ID


def viewer_row_scope(current_user: User, agent_name: str, *, reads_runs: bool = True) -> Optional[int]:
    """The user id whose executions the caller may see on `agent_name`, or None
    when they may see every row (owner, admin, key tier).

    An agent key acting for a shared person reads as that person on EVERY
    agent the route names, and that person's rows exist on an agent they cannot
    open: a callee the key's agent delegated to records the person
    (trinity-enterprise#1148). So the person must be able to open the route's
    agent, or the key sees no rows there — what the person's own key would see.

    `reads_runs=False` for a caller that shows nobody a run
    (`acting_turn_person_id`)."""
    acting = (acting_turn_user_id if reads_runs else acting_turn_person_id)(current_user)
    if acting is not None:
        if acting != NO_ROWS_USER_ID and not _acting_person_may_open(acting, agent_name):
            return NO_ROWS_USER_ID
        return acting
    if agent_viewer_tier(current_user, agent_name) != VIEWER_SHARE:
        return None
    uid = getattr(current_user, "id", None)
    return uid if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0 else NO_ROWS_USER_ID


def reminder_row_scope(current_user: User, agent_name: str) -> Optional[int]:
    """The user id whose reminders the caller works with on `agent_name`, or None
    for every one. `viewer_row_scope`'s answer, except for an agent's key on its
    own agent: it works with every reminder in a turn that may set one (the
    owner's, a member's, a delegated one), since what it sets there records the
    key's owner, and with the turn's person's in any other
    (`turn_tier_service.held_beyond_its_reads`). Its reads of runs are the
    person's in those turns too (`reads_as_person`)."""
    if getattr(current_user, "mcp_scope", None) != "agent" or getattr(current_user, "agent_name", None) != agent_name:
        return viewer_row_scope(current_user, agent_name, reads_runs=False)
    from services import turn_tier_service
    person, code = _acting_turn_narrowing(
        current_user, lambda actor: turn_tier_service.held_beyond_its_reads(db, agent_name, actor))
    if person is None:
        return None
    read_narrowing.note(code)
    if person != NO_ROWS_USER_ID and not _acting_person_may_open(person, agent_name):
        return NO_ROWS_USER_ID
    return person


def row_is_viewers(scope_user_id: Optional[int], source_user_id) -> bool:
    """Whether a row whose `source_user_id` is given is visible under
    `viewer_row_scope`. The column is INTEGER but the in-memory queue carries
    the id as a string, so both sides are compared as integers; a NULL or
    unparseable owner never matches (fail closed)."""
    if scope_user_id is None:
        return True
    try:
        return source_user_id is not None and int(source_user_id) == scope_user_id
    except (TypeError, ValueError):
        return False


class ActingPersonView(NamedTuple):
    """What a turn's person sees of `agent_name` beside the runs that record
    their user id (`acting_person_view`)."""
    workspace_email: Optional[str] = None
    scheduled_runs_for: Optional[str] = None


def acting_person_view(current_user: User, agent_name: str, scope: Optional[int]) -> ActingPersonView:
    """For an agent key whose reads are narrowed to a person (`scope`,
    `viewer_row_scope`'s answer): the email their own Workspace turns carry,
    since those rows record no user id, while only their own conversation with
    the agent runs (never in a room's turn, whose reply others read); and the
    email whose scheduled runs are listed by status and times, as the Workspace
    shows them (in a member's turn, on the agent created for them). Nothing for anybody else, for a
    person the scope could not name, and whenever it cannot be read.

    Asked BEFORE a row is read, like the scope (trinity-enterprise#978)."""
    agent = getattr(current_user, "agent_name", None)
    if getattr(current_user, "mcp_scope", None) != "agent" or not agent or not _is_a_person(scope):
        return ActingPersonView()
    from services import turn_tier_service
    try:
        # The tier rule narrows too, to the key's owner: that is no turn's person.
        if acting_turn_user_id(current_user) != scope:
            return ActingPersonView()
        email = ((db.get_user_by_id(scope) or {}).get("email") or "").strip().lower()
        if "@" not in email:
            return ActingPersonView()
        return ActingPersonView(
            email if turn_tier_service.only_their_own_conversation_runs(db, agent) else None,
            email if agent_name == agent and turn_tier_service.is_members_agent(db, agent, scope) else None)
    except Exception:  # noqa: BLE001 — fail closed: an unreadable answer shows nothing more
        logger.warning("acting-person view lookup failed", exc_info=True)
        return ActingPersonView()


def row_is_persons_workspace_turn(view: ActingPersonView, row) -> bool:
    """Whether `row` is a Workspace turn of the person `acting_person_view`
    names: the Workspace's channel, their email, and no user id. Another
    surface's email is not proof of a person. No lookup. The SQL twin is
    `db.query_helpers.persons_workspace_turn`."""
    from config import PORTAL_SOURCE_CHANNEL
    email = getattr(row, "source_user_email", None)
    return bool(
        view.workspace_email
        and getattr(row, "source_channel", None) == PORTAL_SOURCE_CHANNEL
        and getattr(row, "source_user_id", None) is None
        and isinstance(email, str) and email.strip().lower() == view.workspace_email)


class ActingRoom(NamedTuple):
    """The room a turn is a message in, and who wrote it (`ActingTurnReach.room`)."""
    room_id: str
    person: int
    email: Optional[str] = None


class ActingTurnReach(NamedTuple):
    """What an agent key's acting turn may read by id (`acting_turn_reach`).

    `agent`, `turn` and `link` are #4173's: the key's agent, the acting turn's
    id and the link its dispatches record. `person` is #4818's: the user id of
    the person whose own conversation the turn is, or None; it opens the
    result of a run the agent dispatched for that person in an earlier turn
    (`row_is_persons_earlier_run`). `room`: the turn is a message in a room; it
    opens the result of a run the same person started from that room
    (`run_is_from_this_room`). Positional like the tuple it replaced, so
    `reach[0]`/`reach[2]` keep their meaning."""
    agent: str
    turn: str
    link: str
    person: Optional[int] = None
    room: Optional[ActingRoom] = None


def _conversation_person(acting, person, rated) -> Optional[int]:
    """The person whose own conversation the acting turn is, or None (#4818).

    All of: the platform rates the turn as a shared PERSON with a positive user
    id (never a visitor, and never the `(share, person, None)` a rating answers
    when it could not read whose turn it is), that id is the turn's person, and
    the row the turn is rated as (`rated`: the turn, or the root a wake stands
    as) is the person's agent chat, Session tab or Workspace
    (`turn_tier_service.persons_conversation_turn`). Columns
    already read; no lookup."""
    from services import turn_tier_service
    if acting is None or acting[1] not in (turn_tier_service.PERSON, turn_tier_service.SEAT,
                                           turn_tier_service.MEMBER):
        return None
    who = acting[2]
    if not (isinstance(who, int) and not isinstance(who, bool) and who > 0) or who != person:
        return None
    return person if turn_tier_service.persons_conversation_turn(rated) else None


def _acting_room(agent: str, person, rated) -> Optional[ActingRoom]:
    """The room the acting turn is a message in, or None: not a room's turn, a
    room without an id, or a writer with no account."""
    from services import turn_tier_service
    room = turn_tier_service.room_turn(db, agent, rated) if _is_a_person(person) else None
    if room is None:
        return None
    return ActingRoom(room["source_channel_chat_id"], person, (db.get_user_by_id(person) or {}).get("email"))


def _is_a_person(who) -> bool:
    """A platform user id, as `turn_tier_service.turn_person` answers it: a
    positive integer. Everything else (None for a visitor's turn, an email-only
    client's, or one nobody can be read for) is a turn with no platform person."""
    return isinstance(who, int) and not isinstance(who, bool) and who > 0


def acting_turn_reach(
    current_user: User, scope: Optional[int]
) -> Optional[ActingTurnReach]:
    """`ActingTurnReach(the key's agent, the acting turn's id, its link, its
    person)` for an agent key acting in a RUNNING share-tier turn of its own
    agent, or another turn whose reads are a person's
    (`turn_tier_service.reads_as_person`), else None (#4173, #4818,
    trinity-enterprise#1318, #1636).

    While an agent runs a turn for a shared person or a visitor its key reads as
    that person (`viewer_row_scope`), which left the turn unable to read its own
    row or a run it had just started: a visitor has no rows, a Workspace or room
    turn's row carries an email and no user id, and a callee the person cannot
    open shows none (trinity-enterprise#1148). So a by-id reader also lets
    through a row `row_is_acting_turns` matches against this answer: the turn's
    own row, and a run the key's agent dispatched from this turn. Operator
    ruling 2026-11-23: the agent's own reach, by id only; lists stay narrowed.
    A turn can therefore read the full transcript of a run it started on an
    agent its person cannot open. That is the ruling, not an oversight.

    This is the one place the turn header opens something. The VIEW
    (`acting_turn_user_id`) stays ledger-first and only ever narrows; here the
    id is accepted when, and only when, the platform's own rows say it is a
    share-tier turn RUNNING on the key's agent:

      * an owner-tier turn's id opens nothing: a share turn that learnt it
        would read the owner's work. So the owner's own concurrent run stays
        narrowed while a share turn runs;
      * a finished, unknown or foreign id, `manual` and no header open nothing
        (`continuation_origin`, the rule the dispatch link is written by);
      * the link is what `continuation_origin` records on a run this turn
        dispatches: the turn itself, or for a continuation (a wake) the root
        it continues, so a wake reads the runs of the turn it stands as. That
        root must be a row of this agent that itself rates `share`. A
        continuation whose root cannot be read (pruned, another agent's, or
        `NO_SINGLE_ORIGIN`, one string shared by unrelated turns) opens
        nothing: the platform rates it `share` as its fail-closed answer,
        which says nothing about whose work it continues;
      * the turn's person must be the one the ledger narrows the key to
        (merge-train Gate 1 ruling, 2026-11-30): every share-tier turn
        RUNNING on the agent is that person's (`running_reads_people`, read
        from the ledger, never from the request). Turns with no person (a
        visitor's) count as one group, but for a room's turn (below). So while
        two people's turns overlap, neither id opens anything, its own row
        included: the 404 comes back, which is the known cost. Between turns of one person, or
        between turns with no person, the bound is the id itself: a turn's
        MCP calls carry its own id, and naming another turn takes a raw
        request with the agent's key, which is what the shell gives;
      * a turn at the owner's tier that is a person's (seated, a member's,
        delegated) does not pay that cost for another PERSON's turn
        (trinity-enterprise#1622): while every other such turn running
        on the agent is a platform person's, shared or seated, its id still
        opens its own row and the runs it started. A running turn with no
        platform person (a visitor's, an email-only client's, one nobody can
        be read for) closes it as before. The test is on the ledger's people
        alone, never on a switch or on what the other turn is rated: "no
        shell now" is also what every rating answers when it fails closed, and
        a turn keeps a shell it was given before the owner switched it off on
        the runtimes that ask once. So one seated person's turn can read by
        id what another seated person's turn started while both run; both
        already read the agent's disk through the shell. The other direction
        is unchanged: a seated turn running still closes a share turn's reads,
        because the seated turn has the shell and could send that turn's id.
        Only this function is relaxed, and wholly: the reach is what the turn
        has when it runs alone, `person` below included (the result of a run
        the agent dispatched for that person earlier, on the detail read).
        The VIEW (`acting_turn_user_id`) is not relaxed, so during an overlap
        the lists, the person's own earlier turn on the agent and an earlier
        fan-out batch stay closed. A person that cannot be read opens
        nothing: the seated arm fails closed;
      * while a person's turn runs whose reply others may read
        (`turn_tier_service.reply_is_shared`), or a room's turn whoever wrote
        there, only a turn that answers in the
        same place opens anything: another message of the same room, or work it
        handed on. The private chat beside it waits until the room's turn ends,
        because which of the two asks cannot be told.

    `person` (#4818): a person's next
    message is a new turn, so the link above does not reach a run an earlier
    turn of theirs started, and on an agent the person cannot open
    (trinity-enterprise#1148) "is it done?" could not be answered. When the
    acting turn is the person's own conversation (`_conversation_person`: their
    agent chat, Session tab or Workspace, a wake counting as the turn it
    continues), `person` is their user id, and the detail read alone answers
    the RESULT of a run the key's agent dispatched for them
    (`row_is_persons_earlier_run`). Computed here, after every check above, from
    rows this function already read: the Gate 1 bound holds for it too, and no
    lookup is added after the target row.

    `room`: in a room's turn there is no `person`, and "is it done?" is a later
    message there as well. It opens the result of a run that person started from
    that room, which everybody there may read (`run_is_from_this_room`).

    Decided BEFORE the row is read, like the scope (trinity-enterprise#978):
    every lookup here keys on the header, so a row that exists and one that
    does not cost the same. `scope is None` is the full view, where
    `row_is_viewers` already passes every row, so nothing is looked up. Fails
    closed. Only the by-id readers call it, and the agent's run list when it is
    asked for the runs this turn started
    (`tests/unit/test_4173_turn_reads_own_runs.py` fails another caller)."""
    if scope is None:
        return None
    agent = getattr(current_user, "agent_name", None)
    if getattr(current_user, "mcp_scope", None) != "agent" or not (isinstance(agent, str) and agent):
        return None
    run = getattr(current_user, "_acting_execution_id", None)
    if not run or run == _MANUAL_EXECUTION_ID:
        return None
    from services import turn_tier_service
    try:
        link = turn_tier_service.continuation_origin(db, agent, run)
        if not link:
            return None
        acting = turn_tier_service.acting_turn(db, current_user)
        # A turn whose reads are a person's. The owner's own opens nothing.
        if acting is None or not turn_tier_service.reads_as_person(acting[0], acting[1]):
            return None
        rated = None
        if link != run:
            # A continuation. `share` is also what one rates when its turn
            # could not be read, so the turn it names is read and rated here:
            # a missing row or another agent's rates `unknown`.
            root = db.get_turn_attribution(link)
            root_tier, root_kind, _ = turn_tier_service.turn_actor(db, agent, execution=root)
            if not turn_tier_service.reads_as_person(root_tier, root_kind):
                return None
            rated = root
        # Gate 1 ruling: the person must match. `running_reads_people` holds
        # this turn's own person too (it is running), so the difference is
        # empty only when no other person's such turn runs on the agent.
        turn_row = db.get_turn_attribution(run)
        person = turn_tier_service.turn_person(db, agent, turn_row)
        others = turn_tier_service.running_reads_people(db, agent) - {person}
        # The owner-tier arm also needs this turn's own person to be the one it is
        # rated for (such a rating always names its person, so this also says
        # the person was read): `turn_person` answers None when its lookup
        # fails, and `others - {None}` would then drop the turns with no person.
        if others and not (acting[0] == turn_tier_service.OWNER and person == acting[2]
                           and all(map(_is_a_person, others))):
            return None
        if turn_tier_service.a_shared_reply_runs_elsewhere(db, agent, turn_row):
            return None
        if rated is None:
            rated = turn_row
        own = _conversation_person(acting, person, rated)
        room = _acting_room(agent, person, rated)
    except Exception:  # noqa: BLE001 — fail closed: an unreadable answer opens nothing
        logger.warning("[#4173] acting-turn reach lookup failed", exc_info=True)
        return None
    return ActingTurnReach(agent, run, link, own, room)


def row_is_acting_turns(
    reach: Optional[Tuple[str, ...]], row, *, live: bool = False
) -> bool:
    """Whether `row` is the acting turn's own row, or a run the key's agent
    dispatched from it, by `acting_turn_reach`'s answer (#4173). No lookup: the
    reach was decided before the row was read. Both halves of the second rule
    are needed: wake and answered-ask rows copy the link and name no agent. A
    link that is not a non-empty string matches nothing, so a row with no link
    is never "started by" a turn with none.

    A read this grants is logged. One whose answer carries the run's
    transcript is recorded at INFO, one record each, since it may be the
    transcript of a run on an agent the turn's person cannot open: the row
    holds its log (the detail and log reads both answer with it), or the
    reader carries the log as it is written (`live`, the stream). A read of a
    row with no log yet is written at DEBUG: a caller that waits on a run
    repeats it for minutes."""
    if reach is None or row is None:
        return False
    agent, turn, link = reach[0], reach[1], reach[2]
    row_id = getattr(row, "id", None)
    own = row_id == turn
    started = bool(
        isinstance(link, str) and link
        and getattr(row, "continues_execution_id", None) == link
        and getattr(row, "source_agent_name", None) == agent
    )
    if not (own or started):
        return False
    transcript = live or bool(getattr(row, "execution_log", None))
    logger.log(
        logging.INFO if transcript else logging.DEBUG,
        "[#4173] by-id read for the acting turn: agent=%s turn=%s row=%s on=%s (%s)",
        agent, turn, row_id, getattr(row, "agent_name", None),
        "its own row" if own else "a run it started",
    )
    return True


def row_is_persons_earlier_run(reach: Optional[ActingTurnReach], row) -> bool:
    """Whether `row` is a run the key's agent dispatched for the person whose
    own conversation the acting turn is (`acting_turn_reach(...).person`,
    #4818). No lookup: the reach was decided before the row was read.

    True only when the reach names a person, the row's `source_agent_name` is
    the key's agent and its `source_user_id` is that person (compared as
    integers, as `row_is_viewers` does; NULL, a boolean or anything
    unparseable never matches). A grant from this
    rule answers the RESULT only, on the detail read only
    (`routers/schedules.py::get_execution` and nothing else; an AST guard in
    `tests/unit/test_4818_later_turn_reads_result.py` fails a second caller):
    `/log`, `/stream` and the fan-out batch read do not ask it.

    What it matches is every run with that provenance, not only a child of an
    earlier turn: a run written before the link existed, a loop iteration or a
    fan-out leg the agent started for the person, a run from when the person
    owned the agent. Each is the person's own work run by the agent, and none
    is answered with its transcript. The read is logged at DEBUG, with ids
    only: the answer carries no transcript, and a caller polls it."""
    if reach is None or row is None:
        return False
    person = getattr(reach, "person", None)
    if not (isinstance(person, int) and not isinstance(person, bool) and person > 0):
        return False
    agent = reach.agent
    if not (isinstance(agent, str) and agent) or getattr(row, "source_agent_name", None) != agent:
        return False
    value = getattr(row, "source_user_id", None)
    if value is None or isinstance(value, bool):
        return False
    try:
        same = int(value) == person
    except (TypeError, ValueError):
        return False
    if not same:
        return False
    logger.debug(
        "[#4818] by-id result read for a later turn: agent=%s turn=%s row=%s on=%s",
        agent, reach.turn, getattr(row, "id", None), getattr(row, "agent_name", None),
    )
    return True


def run_is_from_this_room(reach: Optional[ActingTurnReach], execution_id: str) -> bool:
    """Whether the acting turn is a message in a room and `execution_id` a run
    the key's agent started for the same person from that same room
    (`db.was_started_from_room`), in a message before this one.

    Like `row_is_persons_earlier_run` it grants the RESULT only, on the detail
    read only. Asked BEFORE the row is read: one query by id, the same for a run
    that does not exist. Fails closed."""
    if reach is None or reach.room is None:
        return False
    try:
        return db.was_started_from_room(
            execution_id, agent_name=reach.agent, room_id=reach.room.room_id,
            person_id=reach.room.person, person_email=reach.room.email)
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer opens nothing
        logger.warning("same-room run lookup failed", exc_info=True)
        return False


def names_its_own_running_turn(current_user: User, execution_id: str, scope: Optional[int]) -> bool:
    """Whether an agent's key, its reads narrowed, asks for the very run its call
    is part of, RUNNING on its agent, while no turn held to its person runs
    there (`running_share_people`). In practice the owner's own run beside a
    member's or a delegated turn: those two open their own row by
    `acting_turn_reach`.

    It opens the run's status and the run it retries, no text
    (`routers/schedules.py::OWN_RUN_STATUS_FIELDS`), on the detail read only:
    the MCP server reads there whether the calling run is a retry, so that a
    retry repeats no delegation. The header is what the caller chose to send, so
    the full row stays closed: another turn that learnt the id would read the
    owner's work. Beside a shared person's, a seated one's or a visitor's turn
    nothing opens, as before. Decided before the row is read. Fails closed."""
    agent = getattr(current_user, "agent_name", None)
    if (scope is None or getattr(current_user, "mcp_scope", None) != "agent" or not agent
            or getattr(current_user, "_acting_execution_id", None) != execution_id):
        return False
    from services import turn_tier_service
    try:
        return bool(turn_tier_service.continuation_origin(db, agent, execution_id)
                    and not turn_tier_service.running_share_people(db, agent))
    except Exception:  # noqa: BLE001 — fail closed: an unreadable answer opens nothing
        logger.warning("the calling run's own row could not be decided", exc_info=True)
        return False


class OwnDispatchReach(NamedTuple):
    """What an agent's key may also open by id on an agent of another owner
    (`own_dispatch_reach`): a run its own agent dispatched there with this very
    key."""
    agent: str
    key_id: str


def own_dispatch_reach(
    current_user: User, agent_name: str, scope: Optional[int]
) -> Optional[OwnDispatchReach]:
    """`OwnDispatchReach(the key's agent, the key's id)` when a by-id reader
    may also open a run the key's own agent dispatched on `agent_name` with
    this key, else None (trinity-enterprise#1844).

    The tier rule narrows an agent's key on an agent its owner does not own to
    the runs its owner started. A run the agent dispatches in a member's or a
    delegated turn records the turn's person (`turn_origin_user_id`), so the
    agent could not read back what it had just started. All of these must hold,
    and every one is decided here, BEFORE the row is read
    (trinity-enterprise#978):

      * an agent-scoped key that names its agent and carries its key id;
      * no narrowed turn (`acting_turn_user_id` is None): a shared or seated
        person's turn keeps #4173's rule and gains nothing here;
      * the narrowing came from the tier rule (`agent_key_is_share_viewer`).
        With the two above and a scope that is not None this always holds; it
        is asked so the rule does not depend on how the scope was reached.

    The row then needs both of its columns to match
    (`row_is_own_agents_dispatch`): `source_agent_name` is the key's agent and
    `source_mcp_key_id` is the key's id. Both are written from the
    authenticated key (`resolve_source_agent`, the principal's `mcp_key_id`).
    The name alone is not enough: a deleted agent's name can pass to another
    agent, `source_agent_name` is never re-keyed, and a writer may record an
    agent's name for work its key did not send. No header takes part.
    Lists do not call this, but for the agent's run list when it is asked for
    the runs the turn started. Known limits: a run the agent dispatched before its
    key was replaced (a recreate, a recovery, a regenerate) or before it was
    renamed (the key moves with the agent, the row keeps the old name) is not
    read back.
    Fails closed. No other reader calls it
    (`tests/unit/test_ent1844_own_dispatch_read_back.py` fails another caller)."""
    if scope is None:
        return None
    agent = getattr(current_user, "agent_name", None)
    key_id = getattr(current_user, "mcp_key_id", None)
    if getattr(current_user, "mcp_scope", None) != "agent" or not (isinstance(agent, str) and agent):
        return None
    # A sign-in grant is no key's id (trinity-enterprise#1752): never a reach.
    if not (isinstance(key_id, str) and key_id) or is_sign_in_grant(key_id):
        return None
    try:
        if acting_turn_user_id(current_user) is not None:
            return None
        if not agent_key_is_share_viewer(current_user, agent_name):
            return None
    except Exception:  # noqa: BLE001 — fail closed: an unreadable answer opens nothing
        logger.warning("[ent#1844] own-dispatch reach lookup failed", exc_info=True)
        return None
    return OwnDispatchReach(agent, key_id)


def row_is_own_agents_dispatch(
    reach: Optional[OwnDispatchReach], row, *, live: bool = False
) -> bool:
    """Whether `row` is a run the key's agent dispatched with this key, by
    `own_dispatch_reach`'s answer (trinity-enterprise#1844). Two column
    compares, no lookup: the reach was decided before the row was read. A row
    with no source agent or no key id never matches.

    A read this grants is logged as `row_is_acting_turns` logs its own: at
    INFO when the answer carries the run's transcript (the row holds its log,
    or the reader streams it, `live`), else at DEBUG, since a caller that waits
    on a run reads it again and again."""
    if reach is None or row is None:
        return False
    agent, key_id = reach[0], reach[1]
    if not (isinstance(agent, str) and agent and isinstance(key_id, str) and key_id):
        return False
    if is_sign_in_grant(key_id):  # a grant is no key's id (trinity-enterprise#1752)
        return False
    if getattr(row, "source_agent_name", None) != agent:
        return False
    if getattr(row, "source_mcp_key_id", None) != key_id:
        return False
    transcript = live or bool(getattr(row, "execution_log", None))
    logger.log(
        logging.INFO if transcript else logging.DEBUG,
        "[ent#1844] by-id read of a run the key's own agent dispatched: agent=%s row=%s on=%s",
        agent, getattr(row, "id", None), getattr(row, "agent_name", None),
    )
    return True


def assert_owns_or_admin(current_user: User, owner_id: int, *, detail: str = "Not authorized") -> None:
    """Imperative strict-self-OR-admin gate for a resource keyed by a user id
    (a session/preview ``user_id``). 403 unless the caller IS the owner OR an
    admin. The ``and`` is load-bearing — an ``or`` would admit everyone.

    "An admin" is `is_fleet_admin`: the role on anything but an agent's key. An
    agent's key carries its owner's role, so the bare role check let any agent
    an admin owns read another person's chat or voice session by its id
    (trinity-enterprise#1844; an admin gate is never agent-callable).
    """
    if current_user.id != owner_id and not is_fleet_admin(current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def assert_owns(
    current_user: User, owner_id: int, *, detail: str = "You don't have access to this session"
) -> None:
    """Imperative strict-self gate — id-only, **NO admin bypass**. 403 unless the
    caller IS the owner.

    Distinct from ``assert_owns_or_admin``: use where an admin must NOT be able
    to read another user's resource (e.g. a public-link chat session — "owners
    cannot see other users' sessions"). Mapping such a site to
    ``assert_owns_or_admin`` would WIDEN access (the #1310 regression guard).
    """
    if current_user.id != owner_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def resolve_source_agent(
    current_user: User, x_source_agent: Optional[str], *, endpoint: str
) -> Optional[str]:
    """ent#614 — the effective ``X-Source-Agent`` for this request, or ``None``.

    The header is a raw client value. It is honoured ONLY when the principal
    can prove it names itself:

    * an **agent-scoped** key naming its own agent (``current_user.agent_name``
      — the SELF-EXEC-001 rule that ``derive_source_and_trigger`` applied to
      ``/task`` alone, while ``/chat`` and ``/fan-out`` applied nothing); or
    * the **EVT-001 loopback** token, whose ``vouched_source_agent`` the
      backend itself derived from an agent-originated event.

    A mismatch under either is a 403 (the pre-existing SELF-EXEC-001 wording).
    Every other principal — a JWT human, a user / system / ops / connector /
    portal-delegate key, any scope a later PR invents — is refused with a
    NAMED 403 rather than silently trusted or silently ignored. Trusted was the
    defect: three audit sites recorded the header as the actor
    (``actor_type='agent'``, the human dropped), the execution row read
    ``triggered_by='agent'``, and an ``AGENT_COLLABORATION`` activity plus a
    WebSocket edge were forged onto the named agent, which the caller may not
    even be able to access. Ignored would be the next defect: a warning nobody
    reads is how the next producer ships with attribution silently dropped; a
    403 that names the rule is how it gets fixed.

    Order is load-bearing: the falsy check runs BEFORE any ``getattr`` (bare
    ``MagicMock`` / ``SimpleNamespace`` principals in older suites call handlers
    with ``x_source_agent=None``), and the ``getattr`` default is ``None`` — the
    UNPRIVILEGED direction (#2323): a principal carrying neither attribute is
    "not an agent", never "trusted". The header stays an opt-in INTENT flag: an
    agent key calling ``/task`` raw without it keeps today's ``mcp`` /
    ``manual`` semantics rather than silently flipping to ``self_task``.

    Every router that declares the header must route it through here —
    ``tests/unit/test_ent614_source_agent_attribution.py`` walks the OSS tree
    and fails a reader that forwards the raw value.
    """
    if not x_source_agent:
        return None
    identity = getattr(current_user, "agent_name", None) or getattr(
        current_user, "vouched_source_agent", None
    )
    if identity:
        if x_source_agent == identity:
            return x_source_agent
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Source agent header '{x_source_agent}' doesn't match API key "
                f"scope '{identity}'"
            ),
        )
    logger.warning(
        "[ent#614] %s: X-Source-Agent=%r refused — principal %s (mcp_scope=%r) "
        "is not agent-scoped and cannot name a source agent",
        endpoint,
        x_source_agent[:64],
        getattr(current_user, "id", None),
        getattr(current_user, "mcp_scope", None),
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            "X-Source-Agent is honoured only for an agent-scoped API key naming "
            "its own agent (SELF-EXEC-001); drop the header to act as yourself"
        ),
    )


# Type aliases for cleaner signatures
# For routes using {name} path parameter (schedules, credentials, chat)
AuthorizedAgent = Annotated[str, Depends(get_authorized_agent)]
OwnedAgent = Annotated[str, Depends(get_owned_agent)]

# For routes using {agent_name} path parameter (agents, git, sharing, public_links)
AuthorizedAgentByName = Annotated[str, Depends(get_authorized_agent_by_name)]
OwnedAgentByName = Annotated[str, Depends(get_owned_agent_by_name)]
SkillManagedAgentByName = Annotated[str, Depends(get_skill_managed_agent_by_name)]  # ent#596

# Current user type alias
CurrentUser = Annotated[User, Depends(get_current_user)]


def check_requested_project(request: Any, current_user: Any, agent_name: str) -> None:
    """Refuse a dispatch whose body names a ``project_id`` the platform will not
    attribute (ent#1105). Call it BEFORE any admission, claim, slot or row.

    The decision is the execution-attribution seam's; this only maps its
    refusal onto the HTTP response — 422 ``project_attribution_unavailable``
    when no edition attributes executions to projects.
    """
    from services import execution_attribution
    try:
        execution_attribution.check(
            getattr(request, "project_id", None),
            principal=current_user, agent_name=agent_name)
    except execution_attribution.AttributionRefused as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail())
