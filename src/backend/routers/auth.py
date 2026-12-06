"""
Authentication routes for the Trinity backend.
"""
import asyncio
import contextlib
import json
import logging
from datetime import timedelta
from typing import Optional
from fastapi import APIRouter, Depends, Form, HTTPException, status, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
import jwt
from jwt import PyJWTError
import redis
from pydantic import ValidationError

from models import Token
from services.platform_audit_service import platform_audit_service, AuditEventType
from services import channel_login_limit, login_policy_gate
from services import trusted_header_auth
from services import live_connections
from config import (
    SECRET_KEY,
    ALGORITHM,
    ACCESS_TOKEN_EXPIRE_MINUTES,
    EMAIL_AUTH_ENABLED,
    PUBLIC_ACCESS_REQUESTS_ENABLED,
    REDIS_URL,
)
from database import db
from dependencies import (
    authenticate_user,
    create_access_token,
    get_current_user,
    workspace_route,
    terms_route,
    is_token_revoked,
    session_predates_user_revoke,
    oauth2_scheme,
    revoke_token_jti,
)
from models import User

logger = logging.getLogger(__name__)

# Strong refs for fire-and-forget email dispatch tasks (#186) so an in-flight
# send isn't garbage-collected before it completes (the asyncio GC footgun).
_email_dispatch_tasks: set = set()

# Login rate limiting — split per-account (tight) + per-IP (loose).
#
# Issue #591 (AISEC-H2): the previous design used a single per-IP bucket
# at 5 fails / 10 min, which doubled as a platform-wide DoS primitive —
# any user behind the same NAT/VPN/CDN got locked out for 10 minutes by
# someone else's bad attempts, and an attacker with a rotating proxy
# could keep an organisation locked out indefinitely. The split buckets
# limit credential-stuffing on a single account without affecting other
# users sharing an egress IP.
LOGIN_ACCOUNT_LIMIT = 5     # fails per account before lockout
LOGIN_ACCOUNT_WINDOW = 900  # 15 minutes
LOGIN_IP_LIMIT = 30         # fails per source IP before lockout (high enough for shared NAT)
LOGIN_IP_WINDOW = 300       # 5 minutes

# Backwards-compat aliases — referenced by tests and other modules.
LOGIN_RATE_LIMIT = LOGIN_IP_LIMIT
LOGIN_RATE_WINDOW = LOGIN_IP_WINDOW

# OTP verification rate limiting (pentest finding 3.1.5)
OTP_MAX_ATTEMPTS = 5   # Max failed OTP attempts before lockout
OTP_RATE_WINDOW = 600  # 10 minutes in seconds

# Redis client for rate limiting
_redis_client = None

def get_redis_client():
    """Get or create Redis client for rate limiting."""
    global _redis_client
    if _redis_client is None:
        try:
            _redis_client = redis.from_url(REDIS_URL, decode_responses=True)
            _redis_client.ping()
        except Exception as e:
            logger.warning(f"Redis unavailable for rate limiting: {e}")
            return None
    return _redis_client


def _account_key(account: Optional[str]) -> Optional[str]:
    """Normalised per-account Redis key; returns None when no account given."""
    if not account:
        return None
    return f"login_attempts_acct:{account.strip().lower()}"


def _ip_key(client_ip: str) -> str:
    return f"login_attempts_ip:{client_ip}"


def check_login_rate_limit(client_ip: str, account: Optional[str] = None) -> bool:
    """Check IP- and account-scoped login rate limits.

    Returns True if allowed; raises 429 if either bucket is exhausted.

    Two independent buckets (issue #591):
      * per-account (tight) — 5 fails / 15 min: limits credential stuffing
        against one account without affecting other accounts.
      * per-IP (loose)      — 30 fails / 5 min: catches single-source abuse
        but stays well above the legitimate-traffic threshold for users
        sharing a NAT/VPN/CDN egress.

    ``account`` may be omitted for endpoints where no account context exists
    yet (e.g. public access-request); only the per-IP bucket is checked.
    """
    r = get_redis_client()
    if r is None:
        logger.warning("Rate limiting unavailable - Redis not connected")
        return True

    try:
        ip_key = _ip_key(client_ip)
        ip_attempts = r.get(ip_key)
        if ip_attempts is not None and int(ip_attempts) >= LOGIN_IP_LIMIT:
            ttl = r.ttl(ip_key)
            logger.warning(
                "[Auth] Per-IP login lockout triggered: ip=%s attempts=%s ttl=%ss",
                client_ip, ip_attempts, ttl,
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many login attempts from this network. Try again in {ttl} seconds.",
            )

        acct_key = _account_key(account)
        if acct_key is not None:
            acct_attempts = r.get(acct_key)
            if acct_attempts is not None and int(acct_attempts) >= LOGIN_ACCOUNT_LIMIT:
                ttl = r.ttl(acct_key)
                logger.warning(
                    "[Auth] Per-account login lockout triggered: account=%s ip=%s attempts=%s ttl=%ss",
                    account, client_ip, acct_attempts, ttl,
                )
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Too many failed attempts for this account. Try again in {ttl} seconds.",
                )
        return True
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"Rate limit check failed: {e}")
        return True


def check_login_rate_limit_account_only(account: str) -> bool:
    """Per-ACCOUNT login limit only — never touches the per-IP bucket.

    For callers whose client IP is structurally meaningless: the MCP inline-auth
    surface (#848) is reached only by the MCP server container, so every end
    user collapses into one IP bucket. Sharing that bucket would turn a single
    anonymous client's 30 bad codes into a fleet-wide lockout (and, since
    ``_ip_key`` is one namespace, would spill into real web logins from the same
    egress). That is the platform-wide DoS the #591 split-bucket redesign
    removed — see the note at the top of this module.

    Returns True if allowed; raises 429 if the account bucket is exhausted.
    """
    r = get_redis_client()
    if r is None:
        logger.warning("Rate limiting unavailable - Redis not connected")
        return True

    try:
        acct_key = _account_key(account)
        if acct_key is None:
            return True
        acct_attempts = r.get(acct_key)
        if acct_attempts is not None and int(acct_attempts) >= LOGIN_ACCOUNT_LIMIT:
            ttl = r.ttl(acct_key)
            logger.warning(
                "[Auth] Per-account login lockout triggered (account-only): account=%s attempts=%s ttl=%ss",
                account, acct_attempts, ttl,
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many failed attempts for this account. Try again in {ttl} seconds.",
            )
        return True
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"Rate limit check failed: {e}")
        return True


def record_login_attempt_account_only(account: str, success: bool):
    """Update ONLY the per-account counter. Companion to
    ``check_login_rate_limit_account_only`` — see its docstring for why the
    per-IP bucket must not be written from the inline-auth path."""
    r = get_redis_client()
    if r is None:
        return
    try:
        acct_key = _account_key(account)
        if acct_key is None:
            return
        if success:
            r.delete(acct_key)
        else:
            pipe = r.pipeline()
            pipe.incr(acct_key)
            pipe.expire(acct_key, LOGIN_ACCOUNT_WINDOW)
            pipe.execute()
    except Exception as e:
        logger.warning(f"Failed to record login attempt: {e}")


def record_login_attempt(client_ip: str, success: bool, account: Optional[str] = None):
    """Update per-IP and (optionally) per-account login attempt counters.

    Failed attempts increment both buckets; successful login clears both.
    """
    r = get_redis_client()
    if r is None:
        return

    ip_key = _ip_key(client_ip)
    acct_key = _account_key(account)

    try:
        if success:
            r.delete(ip_key)
            if acct_key:
                r.delete(acct_key)
            return

        pipe = r.pipeline()
        pipe.incr(ip_key)
        pipe.expire(ip_key, LOGIN_IP_WINDOW)
        if acct_key:
            pipe.incr(acct_key)
            pipe.expire(acct_key, LOGIN_ACCOUNT_WINDOW)
        pipe.execute()
    except Exception as e:
        logger.warning(f"Failed to record login attempt: {e}")


# Password verification runs in a thread (#4674), so the handler now awaits
# between the limit check and the failure record. Without the two guards below
# every concurrent request for one account passes the check before any failure
# is counted, and the 5-per-15-min lockout stops bounding guesses.
#
# * `_account_verify_lock` — check → verify → record is one critical section per
#   account, so attempts on an account are counted one at a time, as they were
#   when bcrypt held the event loop. Other accounts are not delayed.
# * `_verify_slots` — at most LOGIN_VERIFY_CONCURRENCY bcrypt runs at once per
#   worker, so a login flood spread over many accounts cannot occupy the shared
#   default thread pool that every other `asyncio.to_thread` caller uses.
#
# Both are per worker process, the same scope the lockout had before #4674.
LOGIN_VERIFY_CONCURRENCY = 4

_verify_locks: dict = {}   # account -> [asyncio.Lock, holders + waiters]
_verify_slots_state: Optional[tuple] = None   # (loop, asyncio.Semaphore)


@contextlib.asynccontextmanager
async def _account_verify_lock(account: str):
    """Serialise check → verify → record for one account.

    Entries are reference-counted and dropped when the last holder leaves, so
    the table cannot grow with attacker-chosen usernames.
    """
    entry = _verify_locks.get(account)
    if entry is None:
        entry = _verify_locks[account] = [asyncio.Lock(), 0]
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0 and _verify_locks.get(account) is entry:
            del _verify_locks[account]


# The account lock above says nothing about the per-IP bucket: requests from one
# address for DIFFERENT accounts each hold their own lock, so all of them would
# pass the IP check before any failure was recorded. A lock per address would
# fix that by queueing everyone behind a shared NAT, which is what #591 took
# out. Instead a verify is COUNTED against its address from the moment it is
# admitted until its outcome is recorded: the check below reads recorded
# failures plus verifies still in flight. Between the read and the increment
# there is no await, so two requests cannot both take the last place.
_ip_verifies_pending: dict = {}   # client ip -> verifies admitted, outcome not yet recorded


def _admit_ip_verify(client_ip: str) -> None:
    """Take a place in this address's budget, or raise 429.

    `check_login_rate_limit` has already refused an address whose RECORDED
    failures reached the limit. This adds the ones on their way. A verify that
    succeeds gives its place back without ever counting as a failure.
    """
    pending = _ip_verifies_pending.get(client_ip, 0)
    if pending:
        r = get_redis_client()
        recorded = 0
        if r is not None:
            try:
                recorded = int(r.get(_ip_key(client_ip)) or 0)
            except Exception as e:  # the limiter fails open, as everywhere here
                logger.warning(f"Rate limit check failed: {e}")
                recorded = None
        if recorded is not None and r is not None and recorded + pending >= LOGIN_IP_LIMIT:
            logger.warning(
                "[Auth] Per-IP login lockout triggered: ip=%s attempts=%s in_flight=%s",
                client_ip, recorded, pending,
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many login attempts from this network. Try again shortly.",
            )
    _ip_verifies_pending[client_ip] = pending + 1


def _release_ip_verify(client_ip: str) -> None:
    left = _ip_verifies_pending.get(client_ip, 0) - 1
    if left > 0:
        _ip_verifies_pending[client_ip] = left
    else:
        _ip_verifies_pending.pop(client_ip, None)


def _verify_slots() -> asyncio.Semaphore:
    """The bcrypt concurrency cap for the running loop (one loop per worker)."""
    global _verify_slots_state
    loop = asyncio.get_running_loop()
    if _verify_slots_state is None or _verify_slots_state[0] is not loop:
        _verify_slots_state = (loop, asyncio.Semaphore(LOGIN_VERIFY_CONCURRENCY))
    return _verify_slots_state[1]


async def _verify_password_off_loop(username: str, password: str):
    async with _verify_slots():
        return await asyncio.to_thread(authenticate_user, username, password)


def check_otp_rate_limit(email: str) -> bool:
    """
    Check if OTP verification attempts for this email are within rate limit.
    Returns True if allowed, raises HTTPException if rate limited.

    Security fix (pentest 3.1.5): Prevents brute-force of 6-digit OTP codes.
    After OTP_MAX_ATTEMPTS failures the current code is effectively invalidated.
    """
    r = get_redis_client()
    if r is None:
        logger.warning("Rate limiting unavailable - Redis not connected")
        return True

    key = f"otp_attempts:{email}"
    try:
        attempts = r.get(key)
        if attempts and int(attempts) >= OTP_MAX_ATTEMPTS:
            ttl = r.ttl(key)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many verification attempts. Request a new code or try again in {ttl} seconds."
            )
        return True
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"OTP rate limit check failed: {e}")
        return True


def record_otp_attempt(email: str, success: bool):
    """
    Record an OTP verification attempt for an email.
    Failed attempts increment counter; success clears it.
    """
    r = get_redis_client()
    if r is None:
        return

    key = f"otp_attempts:{email}"
    try:
        if success:
            r.delete(key)
        else:
            pipe = r.pipeline()
            pipe.incr(key)
            pipe.expire(key, OTP_RATE_WINDOW)
            pipe.execute()
    except Exception as e:
        logger.warning(f"Failed to record OTP attempt: {e}")


async def _parse_body(request: Request, model):
    """Build ``model`` from a JSON-object body; a malformed body is a 422 (#3676).

    A ``ValidationError`` becomes ``RequestValidationError`` so the app-level
    handler shapes it and drops the rejected value, as for a typed body param.
    """
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Request body must be a JSON object",
        )
    try:
        return model(**body)
    except ValidationError as e:
        raise RequestValidationError(e.errors())


def is_setup_completed() -> bool:
    """Check if initial setup is completed."""
    return db.get_setting_value('setup_completed', 'false') == 'true'

router = APIRouter()


@router.get("/api/auth/mode")
async def get_auth_mode():
    """
    Get authentication mode configuration.

    This endpoint requires NO authentication - it's called before login
    to determine which login options to show.

    Returns:
        - email_auth_enabled: Whether email-based login is enabled
        - email_code_login_enabled: Whether the email-code form may be used (ent#849)
        - email_delivery_available: Whether this install can deliver email (#3655).
          Install-level, like the flag above: with no provider configured no
          code is sent, and the Login page says so instead of "we sent a
          code". Never on the per-request response (#186).
        - email_code_in_log: Whether an undelivered code can be read from the
          backend log. True only on a development install (`console` provider
          with `EMAIL_CONSOLE_LOG_BODY`); the Login page names the log only then.
        - setup_completed: Whether first-time setup is complete
    """
    from services.email_service import email_service

    # Check if email auth is enabled (can be overridden via settings)
    email_auth_setting = db.get_setting_value("email_auth_enabled", str(EMAIL_AUTH_ENABLED).lower())
    email_auth_enabled = email_auth_setting.lower() == "true"

    return {
        "email_auth_enabled": email_auth_enabled,
        # ent#849: false when the login policy turned email-code sign-in off.
        "email_code_login_enabled": email_auth_enabled and login_policy_gate.email_code_allowed(),
        "email_delivery_available": email_service.can_deliver(),
        "email_code_in_log": email_service.code_is_logged(),
        # Trusted-header SSO: true only when the operator turned it on AND its
        # configuration is valid, so the login page never offers a button that
        # can only fail. Says nothing about whether THIS request would pass.
        "trusted_header_sso_enabled": trusted_header_auth.get_config().usable,
        "setup_completed": is_setup_completed()
    }


#: The value the SPA sends to declare its session interactive
#: (`client=web` / `"client": "web"`), trinity-enterprise#1107 ruling A.
SPA_CLIENT = "web"


def _session_claims(username: str, *, interactive: bool) -> dict:
    """The platform session's claims: `sub`, plus `interactive: true` when the
    client declared itself the SPA. The claim is a UX/record contract the
    terms gate reads (`services/terms_gate.py`) — never an authorization input
    — so a client's own word for it is enough. Absent on every other token."""
    claims = {"sub": username}
    if interactive:
        claims["interactive"] = True
    return claims


@router.post("/token", response_model=Token, response_model_exclude_none=True,
             responses={403: {"description": "Second factor required — no session issued (#2322)"}})
async def login(request: Request, form_data: OAuth2PasswordRequestForm = Depends(),
                client: Optional[str] = Form(None)):
    """Login with username/password and get JWT token.

    Used for admin login (username 'admin' with password).
    Regular users should use email authentication.

    `client=web` is what the SPA sends (trinity-enterprise#1107, ruling A): the
    token then carries `interactive: true`, the claim the terms gate asks. The
    CLI and every script send nothing and are never asked.

    Rate limited (issue #591): per-account (5 fails / 15 min) plus
    per-IP (30 fails / 5 min). The two-bucket design prevents one user's
    bad attempts from locking out other users sharing the same egress IP.
    """
    # Get client IP for rate limiting
    client_ip = request.client.host if request.client else "unknown"
    account = (form_data.username or "").strip().lower()

    # The limit check, the password verify and the attempt record are one
    # critical section per account: the verify is awaited, so without the lock
    # concurrent requests would all pass the check before any failure counted.
    async with _account_verify_lock(account):
        # Check rate limit before processing (#591)
        check_login_rate_limit(client_ip, account=account)

        # Block login if setup is not completed
        if not is_setup_completed():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="setup_required"
            )

        # The per-IP bucket, counted across accounts (see `_admit_ip_verify`).
        _admit_ip_verify(client_ip)
        try:
            # #4674: bcrypt is ~200 ms of CPU by design. Verified on the event loop it
            # stalled the whole worker for every login — and for every failed attempt,
            # which anyone can send (measured: 176–200 ms per login on a live instance).
            user = await _verify_password_off_loop(form_data.username, form_data.password)
            # Record the outcome before the lock is released: a failure increments
            # the counters the next waiter checks, a success clears them.
            record_login_attempt(client_ip, success=bool(user), account=account)
        finally:
            # After the record, with no await between: the failure is in Redis
            # before this request stops being counted as in flight.
            _release_ip_verify(client_ip)

    if not user:
        # SEC-001: audit failed admin login
        await platform_audit_service.log(
            event_type=AuditEventType.AUTHENTICATION,
            event_action="login_failed",
            source="api",
            actor_ip=client_ip,
            endpoint=request.scope["path"],
            request_id=getattr(request.state, "request_id", None),
            details={"method": "admin", "username": form_data.username},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Update last login timestamp
    db.update_last_login(user["username"])

    # #5 — enterprise 2FA gate. Password is the first factor; if a second
    # factor is required (user enrolled OR policy mandates it for the role)
    # return a challenge instead of an access token. OSS-only builds have no
    # provider registered → returns None → unchanged behaviour.
    from services import mfa_gate
    challenge = mfa_gate.gate_login(user, mode="admin")
    if challenge:
        await platform_audit_service.log(
            event_type=AuditEventType.AUTHENTICATION,
            event_action="mfa_challenge_issued",
            source="api",
            actor_ip=client_ip,
            target_type="user",
            target_id=user["username"],
            endpoint=request.scope["path"],
            request_id=getattr(request.state, "request_id", None),
            details={"method": "admin"},
        )
        # #2322 — a password grant that issued no session is an ERROR for the
        # grant (RFC 6749 §5.2), not a 200. Returned as a JSONResponse rather
        # than raised as an HTTPException so the challenge fields sit at the
        # top level beside `detail`, which is the shape the issue specifies and
        # the shape clients can branch on without unwrapping.
        #
        # 403, not 401, for three reasons — the issue permits either:
        #  1. Our own CLI's `_handle_response` treats 401 as "your session
        #     expired, run `trinity login`" and hard-exits. During login that
        #     message is nonsense.
        #  2. The frontend registers a GLOBAL axios 401 interceptor that calls
        #     `authStore.logout()` and redirects to /login. It happens to be
        #     guarded by `currentPath !== '/login'` today, but wiring a
        #     mid-flight login refusal into "your session died" machinery is a
        #     trap for whoever next moves the login form.
        #  3. Semantically the credentials were CORRECT. Authentication is
        #     incomplete, not rejected — which is why OAuth providers answer
        #     `mfa_required` with 403.
        #
        # `mfa_required` and the two flags are kept alongside `detail` so a
        # client branches on a boolean, never on parsing a human string.
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": "mfa_required", **challenge},
        )

    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data=_session_claims(user["username"], interactive=client == SPA_CLIENT),
        expires_delta=access_token_expires,
        mode="admin"  # Mark as admin login token
    )

    # SEC-001: audit successful admin login
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHENTICATION,
        event_action="login_success",
        source="api",
        actor_ip=client_ip,
        target_type="user",
        target_id=user["username"],
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"method": "admin"},
    )

    return {"access_token": access_token, "token_type": "bearer"}


@router.post("/api/token", response_model=Token, response_model_exclude_none=True,
             responses={403: {"description": "Second factor required — no session issued (#2322)"}})
async def login_api(request: Request, form_data: OAuth2PasswordRequestForm = Depends(),
                    client: Optional[str] = Form(None)):
    """Alias for /token endpoint."""
    return await login(request, form_data, client)


@router.get("/api/auth/validate")
async def validate_token(request: Request):
    """
    Validate JWT token for nginx auth_request.
    Returns 200 if valid, 401 if invalid.

    Accepts token via:
    - Authorization header: Bearer <token>
    - Cookie: token=<token>
    - Query param: ?token=<token>
    """
    token = None

    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:]

    if not token:
        token = request.cookies.get("token")

    if not token:
        token = request.query_params.get("token")

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No token provided",
            headers={"WWW-Authenticate": "Bearer"}
        )

    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        user = db.get_user_by_username(username) if username else None
        if (username is None or user is None or is_token_revoked(payload.get("jti"))
                or session_predates_user_revoke(payload)):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
                headers={"WWW-Authenticate": "Bearer"}
            )
        return {"status": "valid", "user": username}
    except (PyJWTError, UnicodeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
            headers={"WWW-Authenticate": "Bearer"}
        )


@router.post("/api/auth/logout")
@workspace_route("signing out of the Workspace ends the platform session too (#2258)")
@terms_route("a person who has not accepted the terms must still be able to sign out")
async def logout(
    current_user: User = Depends(get_current_user),
    token: str = Depends(oauth2_scheme),
):
    """Revoke the caller's JWT so it can no longer be used (#187).

    `get_current_user` guarantees the bearer is a valid, non-revoked session
    token (an MCP API key authenticates too, but carries no `jti` — logging out
    a key is a no-op here; keys are revoked via key management). We then stamp
    its `jti` into the Redis blacklist until the token's own expiry, so an
    exfiltrated 7-day token stops working immediately on logout. Idempotent.
    """
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except (PyJWTError, UnicodeError):
        # Not a JWT (e.g. an MCP API key) — nothing to revoke by jti.
        return {"status": "logged_out"}
    revoke_token_jti(payload.get("jti"), payload.get("exp"))
    return {"status": "logged_out"}


# =========================================================================
# Email-Based Authentication Endpoints (Phase 12.4)
# =========================================================================

@router.post("/api/auth/email/request")
async def request_email_login_code(request: Request):
    """
    Request a login code via email.

    Unauthenticated endpoint. Sends a 6-digit code to the provided email
    if it's in the whitelist.

    Rate limit: 3 requests per 10 minutes per email.
    """
    from database import EmailLoginRequest
    from services.email_service import EmailService

    # Block if setup is not completed
    if not is_setup_completed():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="setup_required"
        )

    # Check if email auth is enabled
    email_auth_setting = db.get_setting_value("email_auth_enabled", str(EMAIL_AUTH_ENABLED).lower())
    if email_auth_setting.lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email authentication is disabled"
        )

    # ent#849: a registered login policy can turn email-code sign-in off.
    # Checked before the body is read, so the refusal is identical for every
    # address and spends no rate-limit budget. `/token` never asks this gate.
    if not login_policy_gate.email_code_allowed():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="email_code_disabled"
        )

    # Parse request
    login_request = await _parse_body(request, EmailLoginRequest)
    email = login_request.email.lower()

    # #186: every MEMBERSHIP-DEPENDENT branch below returns a byte-identical
    # body + status, and the email send is dispatched fire-and-forget, so a
    # caller cannot distinguish a whitelisted (registered) email from a
    # non-whitelisted one by body, status, or response latency. Do NOT
    # reintroduce a distinct message, extra fields (e.g. expires_in_seconds), a
    # 429, or a blocking send after the shared-budget check — each re-opens the
    # enumeration oracle (pentest 3.3.3).
    generic_response = {
        "success": True,
        "message": "If your email is registered, you'll receive a code shortly",
    }

    # ent#1253: the per-address budget shared with the channels and MCP login.
    # Charged before the whitelist check, so every address spends it alike.
    # #4603: its refusal depends only on how often the address was asked for,
    # never on membership, so it is stated — the same 429 and sentence the
    # channel doors send — instead of a body promising a code that never comes.
    if not channel_login_limit.address_allowed(email):
        logger.warning("email-code suppressed: shared rate limit for %r", email)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=channel_login_limit.OVER_LIMIT_REPLY,
        )

    # Non-whitelisted: return the generic body without revealing membership.
    if not db.is_email_whitelisted(email):
        return generic_response

    # Rate limit on minted code rows (which exist only for whitelisted
    # addresses): over-limit returns the SAME generic body (not a 429) so a
    # repeat-request status differential can't be used as a membership oracle.
    # WARN server-side (fail-loud) so ops can still distinguish a rate-limit
    # suppression from a mail outage.
    recent_requests = db.count_recent_code_requests(email, minutes=10)
    if recent_requests >= 3:
        logger.warning("email-code suppressed: rate limit for %s", email)
        return generic_response

    # Generate code
    code_data = db.create_login_code(email, expiry_minutes=10)

    # Dispatch the email fire-and-forget so the whitelisted path's latency matches
    # the immediate-return non-whitelisted / rate-limited paths (#186 timing oracle).
    async def _dispatch_code(target_email: str, code: str) -> None:
        try:
            email_service = EmailService()
            await email_service.send_verification_code(
                target_email, code, context_label="Trinity login"
            )
        except Exception:
            logger.exception("Failed to send email login code")

    task = asyncio.create_task(_dispatch_code(email, code_data["code"]))
    _email_dispatch_tasks.add(task)
    task.add_done_callback(_email_dispatch_tasks.discard)

    return generic_response


def _require_email_login_open() -> None:
    """The door gates every platform email-login redeemer applies before it
    reads the body: setup done, email login on. Each redeemer then asks the
    login policy itself, in its own body, so the ent#849 per-function guard
    (`test_every_login_code_caller_asks_the_gate`) sees the call."""
    # Block if setup is not completed
    if not is_setup_completed():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="setup_required"
        )

    # Check if email auth is enabled
    email_auth_setting = db.get_setting_value("email_auth_enabled", str(EMAIL_AUTH_ENABLED).lower())
    if email_auth_setting.lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email authentication is disabled"
        )


def _email_code_disabled() -> HTTPException:
    """ent#849: the refusal when a registered login policy turns email-code
    sign-in off. Asked before the body is read, so the refusal is identical for
    every address and spends no rate-limit budget. `/token` never asks it."""
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="email_code_disabled"
    )


def _email_allow_listed(email: str) -> bool:
    """The #2381 allow-list re-check (see `verify_email_login_code`). A lookup
    error refuses."""
    try:
        return bool(db.is_email_whitelisted(email))
    except Exception as e:
        logger.error(
            "Allow-list check failed during email verify (%s) — refusing",
            type(e).__name__,
        )
        return False


async def _email_login_failed(request: Request, client_ip: str, email: str, method: str):
    """The one failure branch for every reason a platform email redeemer
    refuses: identical status, message, audit row and rate-limit accounting,
    so no reason is an oracle for another (#186, #2381). Always raises."""
    record_login_attempt(client_ip, success=False, account=email)
    record_otp_attempt(email, success=False)
    # SEC-001: audit failed email login
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHENTICATION,
        event_action="login_failed",
        source="api",
        actor_ip=client_ip,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"method": method, "email": email},
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired verification code"
    )


async def _complete_email_login(request: Request, client_ip: str, email: str, method: str,
                                *, interactive: bool = False, refuse_admin: bool = False):
    """Everything after the first factor is proven: clear the buckets, resolve
    the account, run the 2FA gate, mint the JWT, audit. `interactive` is the
    SPA's declaration (`"client": "web"`, ent#1107 ruling A) and becomes the
    token's `interactive` claim. `refuse_admin` (trusted-header SSO) refuses
    the resolved account when it is the platform's fixed admin account, before
    any session is minted."""
    from database import EmailLoginResponse

    # Clear rate limit counters on successful verification
    record_login_attempt(client_ip, success=True, account=email)
    record_otp_attempt(email, success=True)

    # Get or create user
    user = db.get_or_create_email_user(email)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create user account"
        )
    if refuse_admin and trusted_header_auth.is_fixed_admin_account(user):
        await _sso_login_refused(request, client_ip, trusted_header_auth.TrustedHeaderRefused(
            trusted_header_auth.REASON_ADMIN, email=email,
            peer=trusted_header_auth.socket_peer(request)))

    # Update last login
    db.update_last_login(user["username"])

    # #5 — enterprise 2FA gate. The verified email code is the first factor;
    # if a second factor is required, return a challenge instead of a token.
    # OSS-only builds have no provider → returns None → unchanged behaviour.
    from services import mfa_gate
    challenge = mfa_gate.gate_login(user, mode="email")
    if challenge:
        await platform_audit_service.log(
            event_type=AuditEventType.AUTHENTICATION,
            event_action="mfa_challenge_issued",
            source="api",
            actor_ip=client_ip,
            target_type="user",
            target_id=user["username"],
            endpoint=request.scope["path"],
            request_id=getattr(request.state, "request_id", None),
            details={"method": method, "email": email},
        )
        return challenge

    # Create JWT token
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data=_session_claims(user["username"], interactive=interactive),
        expires_delta=access_token_expires,
        mode="email"  # Mark as email auth token
    )

    # SEC-001: audit successful email login
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHENTICATION,
        event_action="login_success",
        source="api",
        actor_ip=client_ip,
        target_type="user",
        target_id=user["username"],
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"method": method, "email": email},
    )

    return EmailLoginResponse(
        access_token=access_token,
        token_type="bearer",
        user={
            "username": user["username"],
            "email": user["email"],
            "role": user["role"],
            "name": user.get("name"),
            "picture": user.get("picture")
        }
    )


@router.post("/api/auth/email/verify")  # deliberately no response_model — see #2322
async def verify_email_login_code(request: Request):
    """
    Verify email login code and get JWT token.

    Unauthenticated endpoint. Verifies the code and creates/returns user session.
    """
    from database import EmailLoginVerify

    _require_email_login_open()
    if not login_policy_gate.email_code_allowed():
        raise _email_code_disabled()

    # Get client IP for rate limiting
    client_ip = request.client.host if request.client else "unknown"

    # Parse request first so we can scope rate-limit checks per-account (#591)
    try:
        verify_request = await _parse_body(request, EmailLoginVerify)
    except (HTTPException, RequestValidationError):
        # A malformed body still spends per-IP budget, so the parse-error
        # path is not a free probe.
        record_login_attempt(client_ip, success=False)
        raise
    email = verify_request.email.lower()
    code = verify_request.code

    # Check per-account + per-IP login rate limit (#591)
    check_login_rate_limit(client_ip, account=email)

    # Check per-email OTP attempt rate limit (pentest 3.1.5)
    check_otp_rate_limit(email)

    # Re-check the allow-list here, not only at /email/request (#2381).
    #
    # Login codes live in ONE shared table keyed on (email, code), and nothing
    # binds a code to the channel that minted it. `/email/request` checks the
    # allow-list before minting, but three other producers do not:
    # `telegram_adapter` and `whatsapp_adapter` `/login <email>` mint for any
    # syntactically-valid address after a shape check, and `mcp_auth_service`
    # mints for any address the users table already knows. Their own redeemers
    # only grant channel- or connector-scope, but a code they minted was also
    # redeemable HERE — the one redeemer that issues a full platform JWT with
    # whatever role the matched account carries. Since `get_or_create_email_user`
    # resolves by email column alone, an attacker-controlled address bound to
    # the admin row turned any of those mints into an admin session.
    #
    # This narrows nothing legitimate: codes obtained through the web flow above
    # already passed this exact check at mint time, channel users redeem in
    # their own channel, and every account that can legitimately email-login is
    # allow-listed by construction (an admin adds it in the allow-list UI; rows
    # that sharing and access-request approval wrote before trinity-enterprise#837
    # remain, and neither writes one any more).
    #
    # Fails into the SAME branch as a bad code — identical status, message,
    # audit row and rate-limit accounting — so this is not an oracle for
    # "is this address allow-listed".
    allowed = _email_allow_listed(email)

    # Verify code
    verification = db.verify_login_code(email, code) if allowed else None
    if not verification:
        await _email_login_failed(request, client_ip, email, "email")

    return await _complete_email_login(request, client_ip, email, "email",
                                       interactive=verify_request.client == SPA_CLIENT)


@router.post("/api/auth/email/handoff")  # no response_model, like verify (#2322)
async def redeem_email_login_handoff(request: Request):
    """#4157 — finish a platform sign-in that the Workspace's code page started.

    The Workspace door verified a correct emailed code for a platform account
    and, instead of a portal session, gave the browser a one-time token
    (`services/login_handoff_service`). This route redeems that token in place
    of a second code and is otherwise the platform email login: the same door
    gates, rate-limit buckets, #2381 allow-list re-check, failure branch, audit
    and 2FA step as `POST /api/auth/email/verify`. The token is single-use,
    email-bound and short-lived; every refusal is that route's uniform 401.
    """
    from database import EmailLoginHandoff
    from services import login_handoff_service

    _require_email_login_open()
    if not login_policy_gate.email_code_allowed():
        raise _email_code_disabled()

    client_ip = request.client.host if request.client else "unknown"
    try:
        handoff_request = await _parse_body(request, EmailLoginHandoff)
    except (HTTPException, RequestValidationError):
        record_login_attempt(client_ip, success=False)
        raise
    email = handoff_request.email.strip().lower()

    check_login_rate_limit(client_ip, account=email)
    check_otp_rate_limit(email)

    # Allow-list first, so a refusal here does not spend the token (verify
    # likewise does not spend a code it refuses).
    allowed = _email_allow_listed(email)
    if not (allowed and login_handoff_service.redeem(handoff_request.token, email)):
        await _email_login_failed(request, client_ip, email, "email_handoff")

    return await _complete_email_login(request, client_ip, email, "email_handoff",
                                       interactive=handoff_request.client == SPA_CLIENT)


# =========================================================================
# Trusted-header SSO (an authenticating reverse proxy in front of nginx)
# =========================================================================

async def _sso_login_refused(request: Request, client_ip: str,
                             refusal: "trusted_header_auth.TrustedHeaderRefused"):
    """The one failure branch of `POST /api/auth/sso`: always 403, and the
    reason goes to the audit row and the log. A person who is simply not on
    the allow-list gets `permission denied`, which the login page explains;
    every other reason (untrusted peer, bad header, the fixed admin account)
    gets the generic `sso_refused`. Always raises.

    It spends no login rate-limit budget. The identity was asserted by the
    proxy, not guessed, so there is nothing to brute-force here; and behind the
    proxy every person shares one client address, so charging the per-IP
    bucket would let one refused person lock everyone out of email and admin
    sign-in."""
    logger.warning(
        "[Auth] trusted-header SSO refused: reason=%s peer=%s email=%s",
        refusal.reason, refusal.peer, refusal.email,
    )
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHENTICATION,
        event_action="login_failed",
        source="api",
        actor_ip=client_ip,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"method": "sso", "reason": refusal.reason,
                 "email": refusal.email, "peer": refusal.peer},
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=("permission denied"
                if refusal.reason == trusted_header_auth.REASON_NOT_ALLOW_LISTED
                else "sso_refused"),
    )


async def _sso_client_is_web(request: Request) -> bool:
    """The SPA's `{"client": "web"}` declaration (ent#1107 ruling A). The body
    is optional; anything that is not a JSON object declaring it reads as a
    non-interactive client, never as an error."""
    try:
        raw = await request.body()
        if not raw:
            return False
        body = json.loads(raw)
    except Exception:
        return False
    return isinstance(body, dict) and body.get("client") == SPA_CLIENT


@router.post("/api/auth/sso")  # no response_model, like email verify (#2322)
async def trusted_header_sso_login(request: Request):
    """Sign in the person an authenticating reverse proxy already verified.

    Unauthenticated. 404 unless `TRUSTED_HEADER_AUTH_ENABLED=true` (default
    off). Trust comes from the direct TCP peer being inside
    `TRUSTED_HEADER_AUTH_PROXY_CIDRS` — see `services/trusted_header_auth.py`
    for why the header cannot be spoofed past it. The asserted email then
    must be on the allow-list (#2381), else 403 `permission denied` and no
    account. A first sign-in provisions the person's own account with the role
    on their allow-list entry — admin included, because an admin put it there;
    no role is ever taken from a header. An existing account is raised to the
    allow-list role when that is higher and never lowered. The platform's fixed
    admin account is never reachable; its password stays the break-glass path.
    The response is the email login's (token + user, or a 2FA challenge), and
    `{"client": "web"}` marks the session interactive.
    """
    config = trusted_header_auth.get_config()
    if not config.enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

    # Every db read and write below runs in a thread (#4674).
    if not await asyncio.to_thread(is_setup_completed):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="setup_required"
        )

    client_ip = request.client.host if request.client else "unknown"
    try:
        email = trusted_header_auth.asserted_email(request, config)
    except trusted_header_auth.TrustedHeaderRefused as refusal:
        await _sso_login_refused(request, client_ip, refusal)

    peer = trusted_header_auth.socket_peer(request)
    if not await asyncio.to_thread(_email_allow_listed, email):
        await _sso_login_refused(request, client_ip, trusted_header_auth.TrustedHeaderRefused(
            trusted_header_auth.REASON_NOT_ALLOW_LISTED, email=email, peer=peer))

    try:
        existing = await asyncio.to_thread(db.get_user_by_email, email)
        allow_listed_role = await asyncio.to_thread(db.get_whitelist_default_role, email) or "user"
    except Exception as e:
        logger.error("Account lookup failed during SSO sign-in (%s) — refusing", type(e).__name__)
        await _sso_login_refused(request, client_ip, trusted_header_auth.TrustedHeaderRefused(
            trusted_header_auth.REASON_LOOKUP_FAILED, email=email, peer=peer))

    # The fixed admin account, bound to this address, is never reachable.
    # `_complete_email_login` re-checks the row it resolves.
    if trusted_header_auth.is_fixed_admin_account(existing):
        await _sso_login_refused(request, client_ip, trusted_header_auth.TrustedHeaderRefused(
            trusted_header_auth.REASON_ADMIN, email=email, peer=peer))

    # An existing account follows its allow-list entry upward only. A new one
    # is created by `get_or_create_email_user` with the allow-list role.
    if existing:
        target = trusted_header_auth.role_upgrade(existing.get("role"), allow_listed_role)
        if target:
            updated = await asyncio.to_thread(db.update_user_role, existing["username"], target)
            if updated:
                live_connections.notify_account_changed(updated["username"])
                await platform_audit_service.log(
                    event_type=AuditEventType.AUTHORIZATION,
                    event_action="role_change",
                    source="api",
                    actor_ip=client_ip,
                    target_type="user",
                    target_id=updated["username"],
                    endpoint=request.scope["path"],
                    request_id=getattr(request.state, "request_id", None),
                    details={"from": existing.get("role"), "to": updated["role"],
                             "method": "sso", "basis": "allow_list_default_role"},
                )

    return await _complete_email_login(
        request, client_ip, email, "sso",
        interactive=await _sso_client_is_web(request), refuse_admin=True,
    )


# =========================================================================
# Public Access Request (CLI onboarding)
# =========================================================================

@router.post("/api/access/request")
async def request_access(request: Request):
    """
    Public self-signup for this Trinity instance (CLI onboarding).

    Unauthenticated. **Disabled by default** (trinity-enterprise#10): when the
    `public_access_requests_enabled` setting / `PUBLIC_ACCESS_REQUESTS_ENABLED`
    env is not explicitly enabled, this returns 403 and does NOT whitelist the
    email — the email whitelist stays authoritative against self-enrollment.
    When an operator opts in, the submitted email is auto-added to the login
    whitelist (role `user`) for frictionless onboarding. Idempotent.

    This does not affect login-code requests for already-whitelisted emails
    (POST /api/auth/email/request), which remain available regardless of the flag.

    Rate limit: 5 requests per 10 minutes per IP.
    """
    # Block if setup is not completed
    if not is_setup_completed():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="setup_required"
        )

    # Secure default (trinity-enterprise#10): public self-signup is OFF unless the
    # operator explicitly enables it. Env default via PUBLIC_ACCESS_REQUESTS_ENABLED;
    # overridable at runtime via the system_settings key. When off, do NOT
    # auto-whitelist — return 403 so the whitelist remains the real access gate.
    self_signup_setting = db.get_setting_value(
        "public_access_requests_enabled", str(PUBLIC_ACCESS_REQUESTS_ENABLED).lower()
    )
    if self_signup_setting.lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Public access requests are disabled on this instance. "
                   "Ask an administrator to add your email to the whitelist."
        )

    # Check if email auth is enabled (access request only makes sense with email auth)
    email_auth_setting = db.get_setting_value("email_auth_enabled", str(EMAIL_AUTH_ENABLED).lower())
    if email_auth_setting.lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email authentication is disabled"
        )

    # Rate limit by IP
    client_ip = request.client.host if request.client else "unknown"
    check_login_rate_limit(client_ip)

    # Parse request
    body = await _parse_body(request, dict)
    email = body.get("email")
    email = email.lower().strip() if isinstance(email, str) else ""
    if not email or "@" not in email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Valid email address required"
        )

    # Auto-approve: add to whitelist if not already present
    if db.is_email_whitelisted(email):
        record_login_attempt(client_ip, success=True)
        return {"success": True, "message": "Email already on the access whitelist", "already_registered": True}

    try:
        # Public self-signup — default to `user`. Owners who want a collaborator
        # to create agents can promote them via `PUT /api/users/{username}/role`.
        # Granting `creator` here would recreate the bug fixed in #314.
        db.add_to_whitelist(email, added_by="admin", source="cli", default_role="user")
    except Exception as e:
        logger.error(f"Failed to add {email} to whitelist: {e}")
        record_login_attempt(client_ip, success=False)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to grant access"
        )

    record_login_attempt(client_ip, success=True)
    logger.info(f"CLI self-signup (operator-enabled): {email} added to access whitelist")
    return {"success": True, "message": "Email added to the access whitelist", "already_registered": False}
