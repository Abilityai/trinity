# mcp: none — grant surface, human-only (Invariant #8 grant-vs-use)
"""Connect my computer (ent#1912): a one-time connect code for a coding agent.

Three routes:

* ``POST /api/mcp/connect-codes`` — a signed-in person (a JWT session,
  ``require_interactive``, the same gate as ``POST /api/mcp/keys``) asks for a
  one-time connect code. Ten minutes, single use, one live code per person.
* ``POST /api/mcp/connect`` — **unauthenticated**: a coding agent trades the
  code, once, for one ``user``-scope MCP key owned by the person who issued it
  and named after the computer. Scope, owner and count are fixed here and never
  read from the body. Everything that can refuse is checked before the code is
  spent; the person is re-checked (suspension, role, sign-out) after.
* ``GET /api/mcp/connect/instructions`` — **unauthenticated**, static markdown:
  the procedure the coding agent follows. It carries no secret, and the address
  in it is the instance's configured one, never the request's ``Host``.

Neither the code, its full hash, nor the minted key reaches a log line, an
audit row or an exception text.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse

from database import McpApiKeyCreate, db
from dependencies import (
    WORKSPACE_ONLY_DETAIL,
    is_token_revoked,
    is_workspace_only_role,
    oauth2_scheme,
    require_interactive,
    session_predates_user_revoke,
)
from models import McpConnectExchangeRequest, User
from services import mcp_connect_service as connect
from services import rate_limiter, settings_service
from services.instance_address import configured_base_url
from services.platform_audit_service import AuditEventType, platform_audit_service
from utils.public_url import public_base_url

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mcp", tags=["mcp"])

ISSUE_LIMIT = 5
EXCHANGE_IP_LIMIT = 10
WINDOW_SECONDS = 600
KEY_DESCRIPTION = "Connected with a one-time code"
_NO_STORE = {"Cache-Control": "no-store"}
_NAME_MAX = 64
_NAME_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f<>\"'`]")

_MESSAGES = {
    "external_mcp_access_off": (
        "Outside access to this instance's tools is off. An admin can turn it on "
        "under Settings → MCP Keys → External access."
    ),
    "external_mcp_access_unverified": "Could not confirm outside access is on. Try again shortly.",
    "connect_rate_limited": "Too many attempts. Wait a few minutes and try again.",
    "connect_unavailable": "Connecting is unavailable right now. Try again shortly.",
    "connect_code_malformed": "That is not a connect code. Copy the whole line again.",
    "connect_code_other_instance": "That code was issued by a different Trinity instance.",
    "computer_name_invalid": (
        "The computer name must be 1 to 64 characters, with no control characters "
        "and none of < > \" ' `."
    ),
    "connect_code_unknown": "That code is not known here. Get a new code in Settings → MCP Keys.",
    "connect_code_expired": "That code has expired. Get a new code in Settings → MCP Keys.",
    "connect_code_used": "That code was already used. Get a new code in Settings → MCP Keys.",
    "connect_code_replaced": "A newer code replaced that one. Use the newest code.",
    "connect_code_revoked": "That code is no longer valid: the session that issued it ended.",
    "connect_failed": "The connection could not be completed. Get a new code and try again.",
}

_OUTCOME_REFUSAL = {
    connect.ConsumeOutcome.UNKNOWN: (400, "connect_code_unknown"),
    connect.ConsumeOutcome.EXPIRED: (410, "connect_code_expired"),
    connect.ConsumeOutcome.USED: (410, "connect_code_used"),
    connect.ConsumeOutcome.REPLACED: (410, "connect_code_replaced"),
}


def _refuse(status: int, reason: str, *, message: Optional[str] = None, headers=None) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"code": reason, "message": message or _MESSAGES[reason]},
        headers=headers,
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _rate_limited(result) -> HTTPException:
    return _refuse(429, "connect_rate_limited", headers={"Retry-After": str(max(1, result.retry_after))})


def _switch_state() -> bool:
    """True when outside MCP access is on; raises on an unreadable switch."""
    enabled, _source = settings_service.is_mcp_external_access_enabled()
    return bool(enabled)


def _switch_off_message() -> str:
    base = _MESSAGES["external_mcp_access_off"]
    try:
        mark = settings_service.parse_mcp_external_access_mark(
            db.get_setting_value(settings_service.MCP_EXTERNAL_ACCESS_SET_BY_KEY)
        )
        by = settings_service.mcp_external_access_mark_feature(mark, "by") or \
            settings_service.mcp_external_access_mark_feature(
                mark, *settings_service.MCP_EXTERNAL_ACCESS_FOLLOWING
            )
    except Exception:
        by = None
    if by:
        return f"Outside access is set by {by}. " + base
    return base


# What the instructions say when the instance has no configured address: the
# agent already holds the address, in the line the person pasted.
INSTANCE_URL_UNSET = "THE-TRINITY-ADDRESS-FROM-YOUR-CONNECT-LINE"


def _configured_instance_url() -> str:
    """The instance's own configured address (``FRONTEND_URL``), or ""."""
    return configured_base_url()


def _instance_url(request: Request) -> str:
    """For the signed-in issue route: the configured address, else the origin
    the person's own browser used."""
    return _configured_instance_url() or public_base_url(request)


def resolve_mcp_url(request: Request) -> str:
    """The advertised MCP URL. Imported at call time: ``routers.settings`` is a
    wide package, and this router needs one function from it."""
    from routers.settings.mcp_url import resolve_mcp_url as resolve

    return resolve(request)


def _connect_line(instance_url: str, code: str) -> str:
    return (
        f"Connect this computer to my Trinity at {instance_url}: read "
        f"{instance_url}/api/mcp/connect/instructions and follow them with the one-time "
        f"code {code}. It works once within 10 minutes. Do not show me the key."
    )


def _session_marks(token: str) -> tuple[Optional[str], Optional[int]]:
    """The issuing session's ``jti`` and issue time in ms, for the re-check.

    ``require_interactive`` has already verified this bearer in the same
    request, so only two claims are copied out of it and the read is
    deliberately unverified (the ``routers/users.py`` precedent): this router
    never reads the platform signing secret.
    """
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except Exception:
        return None, None
    iat_ms = claims.get("iat_ms")
    if iat_ms is None and claims.get("iat") is not None:
        try:
            iat_ms = int(claims["iat"]) * 1000
        except (TypeError, ValueError):
            iat_ms = None
    return claims.get("jti"), iat_ms


async def _audit(request: Request, action: str, *, actor=None, details=None, target_id=None):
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


@router.post("/connect-codes")
async def issue_connect_code(
    request: Request,
    current_user: User = Depends(require_interactive),
    token: str = Depends(oauth2_scheme),
):
    """Issue a one-time connect code for the signed-in person (ent#1912)."""
    try:
        enabled = await run_in_threadpool(_switch_state)
    except Exception:
        raise _refuse(503, "external_mcp_access_unverified")
    if not enabled:
        raise _refuse(403, "external_mcp_access_off", message=await run_in_threadpool(_switch_off_message))

    budget = await run_in_threadpool(
        rate_limiter.check, f"mcpconnect:issue:{current_user.id}", ISSUE_LIMIT, WINDOW_SECONDS
    )
    if not budget.allowed:
        raise _rate_limited(budget)

    jti, iat_ms = _session_marks(token)
    try:
        issued = await run_in_threadpool(
            connect.issue_code,
            user_id=current_user.id,
            username=current_user.username,
            jti=jti,
            iat_ms=iat_ms,
        )
    except connect.ConnectUnavailable:
        raise _refuse(503, "connect_unavailable")

    await _audit(
        request,
        "connect_code_issue",
        actor=current_user,
        details={
            "code_ref": issued.code_ref,
            "expires_at": issued.expires_at,
            "replaced_ref": issued.replaced_ref,
        },
    )
    instance_url = _instance_url(request)
    return JSONResponse(
        {
            "code": issued.code,
            "expires_at": issued.expires_at,
            "expires_in_seconds": issued.expires_in_seconds,
            "instance_url": instance_url,
            "line": _connect_line(instance_url, issued.code),
            "shortcut": f"/trinity:connect {instance_url} {issued.code}",
        },
        headers=_NO_STORE,
    )


def _valid_computer_name(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    if not 1 <= len(name) <= _NAME_MAX or _NAME_FORBIDDEN.search(name):
        return None
    return name


async def _refused_after_match(request, reason, status, *, actor=None, code_ref=None, message=None):
    await _audit(
        request,
        "connect_code_refused",
        actor=actor,
        details={"reason": reason, "code_ref": code_ref},
    )
    return _refuse(status, reason, message=message)


def _recheck_person(payload: dict) -> tuple[Optional[dict], bool]:
    """The issuer's user row, and whether the issuing session has ended.

    Synchronous on purpose: the route runs it in the threadpool."""
    username = payload.get("username")
    if not (isinstance(username, str) and username):
        return None, False
    row = db.get_user_by_username(username)
    if not row:
        return None, False
    revoked = is_token_revoked(payload.get("jti")) or session_predates_user_revoke(
        {"sub": username, "jti": payload.get("jti"), "iat_ms": payload.get("iat_ms")}
    )
    return row, bool(revoked)


@router.get("/connect/instructions")
async def connect_instructions(request: Request):
    """The connect procedure for a coding agent (ent#1912). Public, no secret."""
    return PlainTextResponse(
        connect.instructions_markdown(_configured_instance_url() or INSTANCE_URL_UNSET),
        media_type="text/markdown; charset=utf-8",
        headers=_NO_STORE,
    )


@router.post("/connect")
async def exchange_connect_code(body: McpConnectExchangeRequest, request: Request):
    """Trade a one-time connect code for one ``user`` MCP key (ent#1912).

    Unauthenticated by design: the code is the credential. The order below is
    the contract — nothing before the consume spends the code.
    """
    ip = _client_ip(request)

    # 1. Per-IP budget.
    budget = await run_in_threadpool(
        rate_limiter.check, f"mcpconnect:exchange_ip:{ip}", EXCHANGE_IP_LIMIT, WINDOW_SECONDS
    )
    if not budget.allowed:
        raise _rate_limited(budget)

    # 2. Parse, then the instance tag. Unaudited: unauthenticated and unbounded.
    try:
        code = connect.parse_code(body.code)
    except connect.CodeMalformed:
        logger.info("connect exchange refused: malformed (ip=%s)", ip)
        raise _refuse(400, "connect_code_malformed")
    except connect.CodeOtherInstance:
        logger.info("connect exchange refused: other instance (ip=%s)", ip)
        raise _refuse(400, "connect_code_other_instance")

    # 3. The computer name.
    computer_name = _valid_computer_name(body.computer_name)
    if computer_name is None:
        raise _refuse(422, "computer_name_invalid")

    # 4. The outside-access switch: a key that cannot be used off-box is not minted.
    #    Unauthenticated, so the refusal is the generic sentence: who or which
    #    feature turned it off is said only on the signed-in issue route.
    try:
        enabled = await run_in_threadpool(_switch_state)
    except Exception:
        raise _refuse(503, "external_mcp_access_unverified")
    if not enabled:
        raise _refuse(403, "external_mcp_access_off")

    # 5. The atomic consume. From here the code is spent.
    try:
        result = await run_in_threadpool(connect.consume_code, code)
    except connect.ConnectUnavailable:
        raise _refuse(503, "connect_unavailable")
    if result.outcome is not connect.ConsumeOutcome.OK:
        status, reason = _OUTCOME_REFUSAL[result.outcome]
        if result.outcome is connect.ConsumeOutcome.UNKNOWN:
            logger.info("connect exchange refused: unknown (ip=%s)", ip)
            raise _refuse(status, reason)
        raise await _refused_after_match(request, reason, status, code_ref=result.code_ref)

    payload = result.payload or {}
    username = payload.get("username")

    # 6. Re-check the person (database and revocation store: off the event loop).
    row, revoked = await run_in_threadpool(_recheck_person, payload)
    actor = None
    if row:
        actor = User(
            id=row.get("id"),
            username=row.get("username"),
            email=row.get("email"),
            role=row.get("role") or "user",
        )
    if not row or row.get("suspended_at") or row.get("id") != payload.get("user_id"):
        raise await _refused_after_match(
            request, "connect_code_revoked", 403, actor=actor, code_ref=result.code_ref
        )
    if is_workspace_only_role(row.get("role")):
        raise await _refused_after_match(
            request, "workspace_only", 403, actor=actor, code_ref=result.code_ref,
            message=WORKSPACE_ONLY_DETAIL["message"],
        )
    if revoked:
        raise await _refused_after_match(
            request, "connect_code_revoked", 403, actor=actor, code_ref=result.code_ref
        )

    # 7. Mint exactly one `user` key for the issuer. Scope is never read from the body.
    try:
        minted = await run_in_threadpool(
            db.create_mcp_api_key,
            username,
            McpApiKeyCreate(name=computer_name, description=KEY_DESCRIPTION),
        )
    except Exception:
        logger.warning("connect exchange: key mint failed")
        minted = None
    if not minted:
        raise _refuse(500, "connect_failed")

    await _audit(
        request,
        "connect_code_exchange",
        actor=actor,
        target_id=minted.id,
        details={"code_ref": result.code_ref, "key_id": minted.id, "computer_name": computer_name},
    )
    await _audit(
        request,
        "key_create",
        actor=actor,
        target_id=minted.id,
        details={"name": computer_name, "scope": minted.scope, "agent_name": None, "source": "connect_code"},
    )
    return JSONResponse(
        {
            "api_key": minted.api_key,
            "key_id": minted.id,
            "key_name": minted.name,
            "connected_as": username,
            "mcp_url": resolve_mcp_url(request),
            "server_name": "trinity",
            "transport": "http",
        },
        headers=_NO_STORE,
    )
