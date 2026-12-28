"""
Public endpoints for unauthenticated access (Phase 12.2: Public Agent Links).

These endpoints do NOT require authentication and are used by public users
to access agents via shareable links.
"""
import asyncio
import json
import secrets
import httpx
import logging
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from database import (
    db,
    PublicLinkInfo,
    VerificationRequest,
    VerificationConfirm,
    VerificationResponse,
    PublicChatRequest,
    PublicChatResponse,
    PublicChatMessage
)
from dependencies import conversation_user_id, get_current_user, get_optional_user, workspace_route
from models import ClearSessionResponse, PublicChatHistoryResponse, User
from routers.auth import check_login_rate_limit, record_login_attempt, get_redis_client
from services import agent_skills_listing, canvas_share_service, login_policy_gate, rate_limiter
from services import chat_persistence_service
from services.agent_auth import agent_httpx_client
from services.chat_execution_service import terminate_execution as _terminate_execution
from services.chat_signals import ChatDispatchError
from services.docker_service import get_agent_container
from services import sync_waiter
from services.pull_pilot import pull_queue_allowance
from services.email_service import email_service
from services.settings_service import PUBLIC_URL_REACHED_KEY, settings_service
from services.task_execution_service import get_task_execution_service
from services.platform_prompt_service import (
    build_public_channel_caller_prompt,
    format_user_memory_block,
    summarize_user_memory_background,
)
from services import public_chat_service
from services.public_chat_service import PublicChatError
from services.upload_service import process_file_uploads, decode_web_file, WEB_MAX_FILES, WEB_MAX_FILE_SIZE, WEB_MAX_IMAGE_SIZE, WEB_MAX_TOTAL_IMAGE_SIZE


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/public", tags=["public"])


@router.get("/tls-allowed")
async def tls_allowed(request: Request, domain: str = ""):
    """Caddy's on-demand-TLS gate: may a certificate be issued for `domain`? (#2380)

    Caddy calls this with `?domain=<hostname>` before obtaining a certificate for
    a name it has never seen. A 2xx authorises issuance; anything else refuses.

    This is what makes "add a domain" a Settings field instead of a root shell on
    the host. Trinity runs in a container and cannot rewrite a Caddyfile or reload
    a web server, so the previous shape was: the operator sets Public URL, that
    reconfigures nothing, and the domain serves a certificate error while the UI
    reports success. Inverting the direction fixes it without moving any
    privilege — Caddy asks, Trinity answers, and nothing in the container gains
    access to the host.

    STRICTLY ONE NAME, and that is the whole security model. An `ask` endpoint
    that answers yes broadly turns the instance into an open certificate
    requester: anyone who points a DNS record at this address makes it ask Let's
    Encrypt on their behalf, until the account hits a rate limit and the
    operator's OWN renewals start failing. So the allowlist is exactly the host
    of the URL an admin saved, and an unset Public URL allows nothing.

    Unauthenticated by necessity — Caddy holds no Trinity credential and calls
    this during a TLS handshake. It discloses only whether a guessed hostname
    matches this instance's configured one, which a DNS lookup answers anyway.

    Fails CLOSED: any error refuses issuance rather than authorising a name it
    could not verify. A 404 body is what Caddy documents as "not authorised", and
    the response must be fast — it runs inside a handshake — so this is one
    settings read and a string compare, never a network call.

    Both sides go through `canonical_host` (#2691). SNI is ASCII, so Caddy always
    asks about the A-label (`xn--…`), while an operator saves the name as they
    read it. Lower-casing alone left those two forms unequal, so a domain with
    any non-ASCII character was refused here forever — silently, on every
    visitor's page load, with the UI reporting the domain as set.
    """
    from urllib.parse import urlparse
    from utils.url_validation import canonical_host

    requested = canonical_host(domain or "")
    if not requested:
        raise HTTPException(status_code=404, detail="No domain supplied")

    try:
        configured = (settings_service.get_public_chat_url() or "").strip()
    except Exception:
        # A settings read that fails must not authorise anything.
        raise HTTPException(status_code=404, detail="Not authorised")

    if not configured:
        raise HTTPException(status_code=404, detail="No public URL configured")

    # Parse rather than substring-match: `evil-example.com` contains
    # `example.com`, and a naive check would issue for the attacker's name.
    allowed = canonical_host(urlparse(configured).hostname or "")
    if not allowed or requested != allowed:
        raise HTTPException(status_code=404, detail="Not authorised")

    if _is_caddy_ask(request):
        # Off the event loop: the write below is synchronous SQLAlchemy against
        # an engine that can block for its lock timeout, and this handler runs
        # inside a TLS handshake on the one uvicorn worker.
        await asyncio.to_thread(_latch_public_url_reached, allowed)
    return {"authorized": True, "domain": allowed}


# Hosts Caddy's `ask` can address the backend as. The provisioned Caddyfile
# hard-codes `http://127.0.0.1:8000/api/public/tls-allowed`, pinned by
# tests/unit/test_2380_provision_single_source.py.
_ASK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}

# Hosts already recorded in this process. The stamp is written once per host per
# instance, but Caddy re-asks on every certificate renewal and the handler is on
# an unauthenticated path — so after the first hit the fast path touches no
# database at all.
_reached_memo: set[str] = set()


def _is_caddy_ask(request: Request) -> bool:
    """Is this the web server's gate call, or a request off the public internet?

    It matters because the stamp this guards is the product's evidence that a
    name really works. The gate is reachable two ways on a provisioned host:
    Caddy calls `http://127.0.0.1:8000/...` directly, and the SAME route is also
    exposed through the public front door, because Caddy proxies everything to
    the frontend and nginx forwards `/api/` to the backend. The domain is not a
    secret — it is published in every webhook URL and public link — so without
    this check anyone could `curl https://<ip>/api/public/tls-allowed?domain=…`
    and flip the instance to "domain reached" with no DNS record in existence.

    The two paths are distinguishable at the headers: nginx always sets
    `X-Forwarded-For` and `X-Forwarded-Proto` (`src/frontend/nginx.conf`), and
    Caddy's ask sets neither and carries the loopback authority it dialled.
    That makes the stamp unforgeable FROM THE PUBLIC FRONT DOOR — not from inside
    the Docker network: any container that can reach `backend:8000` (an agent)
    can send `Host: 127.0.0.1` with no forwarding headers and latch the tick.
    The source address cannot close that gap, because Caddy reaches the backend
    through the published port and arrives from a bridge gateway, not loopback.
    Accepted because the stamp is advisory: it grants no certificate, access or
    data, and the gate's own answer is decided before this is consulted.
    """
    headers = request.headers
    if headers.get("x-forwarded-for") or headers.get("x-forwarded-proto"):
        return False
    host = (headers.get("host") or "").strip().lower()
    return host.rsplit(":", 1)[0] in _ASK_HOSTS if host else False


def _latch_public_url_reached(host: str) -> None:
    """Record that the saved public URL has actually been reached (#2691).

    Reaching here means Caddy is mid-handshake for the exact name an admin saved
    and is about to obtain a certificate for it. That is proof of the whole chain
    the operator cannot otherwise confirm from inside Trinity: DNS resolves,
    traffic reaches this box, SNI matches, a certificate follows. It stays true
    behind Cloudflare's proxy, a load balancer or a reserved IP, where comparing
    the name's DNS answer against this instance's own address says the opposite.

    The HOST is stored beside the stamp, and the reader compares it to the host
    currently configured (`settings_service.is_public_url_reached`). Recording
    which name was reached, rather than clearing the row when the setting
    changes, is what keeps this honest without coupling it to the settings
    write: a restored backup, a direct row edit or a second writer can leave a
    stale row, but a stale row describes a host that no longer matches and reads
    as not-reached. It also removes the interleaving where a handshake landing
    mid-save was wiped by the save that provoked it.

    Never raises: a settings write that fails must not cost a certificate.
    """
    if host in _reached_memo:
        return
    try:
        from utils.helpers import utc_now_iso

        db.set_setting(PUBLIC_URL_REACHED_KEY, f"{utc_now_iso()}|{host}")
        _reached_memo.add(host)
        logger.info(f"[#2691] Public URL reached for the first time: {host}")
    except Exception as e:  # noqa: BLE001 — advisory stamp, never fatal
        # Warning, not debug: Caddy asks once per obtain, so a failure here is
        # the difference between an earned tick and an operator staring at
        # "waiting for the first visit" over a domain that works.
        logger.warning(f"[#2691] Could not record public-URL reachability: {e}")


# Rate limiting constants
MAX_VERIFICATION_REQUESTS_PER_EMAIL = 3  # per 10 minutes
# Re-exported, NOT redeclared: the per-IP / per-token chat caps moved to
# `public_chat_service` with the accounting that reads them (#1028). Two equal
# literals would leave `tests/unit/test_181_ip_rate_limit_spoofing.py` asserting a constant
# nothing enforces — the values agree today, so only the guard would break, and
# silently.
MAX_CHAT_MESSAGES_PER_IP = public_chat_service.MAX_CHAT_MESSAGES_PER_IP
MAX_CHAT_MESSAGES_PER_TOKEN = public_chat_service.MAX_CHAT_MESSAGES_PER_TOKEN
PUBLIC_LINK_LOOKUP_RATE_LIMIT = 60  # max lookups per minute per IP (pentest 3.3.2)
PUBLIC_LINK_LOOKUP_RATE_WINDOW = 60  # 1 minute in seconds

# Generic error message for invalid tokens — prevents oracle-based enumeration (pentest 3.3.2)
INVALID_LINK_MESSAGE = "Invalid or expired link"

def _get_client_ip(request: Request) -> str:
    """Client address for per-IP rate limiting.

    The address is resolved once per request, before any route runs, by
    `utils/client_ip.ClientAddressMiddleware` (trinity-enterprise#873): forwarding
    headers count only from an explicitly trusted proxy, and only their
    authenticated right-hand suffix is read, so a direct caller or an agent
    cannot choose the key (pentest finding 3.2.4 / #181). This wrapper keeps the
    name every per-IP consumer already imports and the fixed `unknown` for a
    request with no socket address.
    """
    return request.client.host if request.client else "unknown"


def check_public_link_rate_limit(client_ip: str) -> None:
    """
    Rate limit public link lookups per IP.
    Shared counter across all public token endpoints.

    Security fix for pentest finding 3.3.2: prevents automated scanning
    of public link tokens. Defense-in-depth alongside 192-bit token entropy.

    Fails open if Redis is unavailable (logs warning).
    """
    r = get_redis_client()
    if r is None:
        logger.warning("Public link rate limiting unavailable - Redis not connected")
        return

    key = f"public_link_lookups:{client_ip}"
    try:
        attempts = r.get(key)
        if attempts and int(attempts) >= PUBLIC_LINK_LOOKUP_RATE_LIMIT:
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please try again later."
            )
        pipe = r.pipeline()
        pipe.incr(key)
        pipe.expire(key, PUBLIC_LINK_LOOKUP_RATE_WINDOW)
        pipe.execute()
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"Public link rate limit check failed: {e}")


def _validate_public_link(token: str) -> dict:
    """
    Validate a public link token and return link data.
    Raises a generic 404 for all failure modes to prevent oracle-based enumeration.

    Security fix for pentest finding 3.3.2: normalizes error responses so
    valid/invalid/disabled/expired tokens all return the same error.
    """
    is_valid, reason, link = db.is_public_link_valid(token)
    if not is_valid:
        raise HTTPException(status_code=404, detail=INVALID_LINK_MESSAGE)
    return link


def _validated_session(link_id: str, session_token: str):
    """`(valid, email)` for a visitor's session, through the one check every
    route that takes a session shares (`public_chat_service.validate_public_session`,
    which also refuses a suspended account's session, trinity#5226)."""
    try:
        return public_chat_service.validate_public_session(link_id, session_token)
    except PublicChatError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail, headers=e.headers)






@router.get("/link/{token}", response_model=PublicLinkInfo)
async def get_public_link_info(token: str, request: Request):
    """
    Get information about a public link.

    Returns whether the link is valid and if email verification is required.
    Also includes agent metadata (name, description, status flags).
    Does NOT expose sensitive data like the link ID.

    Security (pentest 3.3.2): rate limited per IP, normalized error responses.
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)

    is_valid, reason, link = db.is_public_link_valid(token)

    if not is_valid:
        # Normalized response — same shape for all failure modes (pentest 3.3.2)
        return PublicLinkInfo(
            valid=False,
            require_email=False,
            agent_available=False,
            reason="invalid_or_expired"
        )

    agent_name = link["agent_name"]

    # Check if agent is available
    container = get_agent_container(agent_name)
    agent_available = container is not None and container.status == "running"

    # Get agent metadata from database
    is_autonomous = db.get_autonomy_enabled(agent_name)
    read_only_data = db.get_read_only_mode(agent_name)
    is_read_only = read_only_data.get("enabled", False)

    # Get display name and description from template.yaml (if agent running).
    # #2104: fallback is the owner-set display label, then the slug — never the
    # retired agent-type container label (which titled links after the old
    # default taxonomy value).
    agent_display_name = db.get_display_label(agent_name) or agent_name
    agent_description = None

    if agent_available:
        try:
            async with agent_httpx_client(agent_name, timeout=5.0) as client:
                response = await client.get(f"http://agent-{agent_name}:8000/api/template/info")
                if response.status_code == 200:
                    info = response.json()
                    agent_display_name = (
                        info.get("name") or info.get("display_name") or agent_display_name
                    )
                    agent_description = info.get("description")
        except Exception as e:
            logger.warning(f"Failed to fetch template info for {agent_name}: {e}")
            # #2104: keep the display-label/slug fallback set above — never the
            # container's retired agent-type label.

    return PublicLinkInfo(
        valid=True,
        require_email=public_chat_service.agent_requires_email(agent_name),
        agent_available=agent_available,
        reason=None,
        agent_display_name=agent_display_name,
        agent_description=agent_description,
        is_autonomous=is_autonomous,
        is_read_only=is_read_only
    )


# trinity-enterprise#754: what an anonymous visitor reads when the agent could
# not list its skills — one fixed sentence, whatever the agent answered.
PUBLIC_SKILLS_UNREADABLE = "The agent could not list its skills"


@router.get("/playbooks/{token}")
async def get_public_playbooks(token: str, request: Request):
    """
    Get available skills (playbooks) for a public link's agent.

    Proxies the request to the agent's internal skills endpoint.
    No authentication required — the link token is validated instead.
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(token)

    agent_name = link["agent_name"]

    # trinity-enterprise#754: the one proxy (it also refreshes the agent's
    # last-known listing). A visitor only ever gets the live list, and only the
    # per-skill fields this link has always carried — `public_view` keeps to a
    # fixed list, so `source` / `dir` / `approval` never reach an anonymous one.
    # An anonymous caller only ever reads fixed sentences: never an exception's
    # own text, and never the agent's error body (a traceback, a path). The
    # cause is in the log.
    try:
        body = await agent_skills_listing.fetch_live(agent_name)
    except agent_skills_listing.SkillsListUnavailable as e:
        if e.reason in ("not_found", "not_running"):
            raise HTTPException(status_code=503, detail="Agent is not running")
        if e.reason == "agent_error":
            logger.warning("[public] playbooks for %s: the agent answered %s: %s",
                           agent_name, e.status_code, e.agent_text[:500])
            raise HTTPException(status_code=e.status_code, detail=PUBLIC_SKILLS_UNREADABLE)
        raise HTTPException(status_code=e.status_code, detail=e.detail)   # the platform's own sentences
    except Exception:
        logger.warning("[public] playbooks for %s failed", agent_name, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch playbooks")
    view = agent_skills_listing.public_view(body)
    if view is None:
        logger.warning("[public] playbooks for %s: the agent's answer is not a skills list", agent_name)
        raise HTTPException(status_code=502, detail=PUBLIC_SKILLS_UNREADABLE)
    return view


# ent#849: strong refs so a detached code send is not garbage-collected mid-flight.
_verification_tasks: set = set()


async def _send_verification_if_allowed(link_id, email: str, agent_name: str) -> None:
    """Mint and send a public-link code off the response path (policy-refused mode)."""
    try:
        if not login_policy_gate.email_code_allowed_for(email):
            return
        data = db.create_verification(link_id=link_id, email=email, expiry_minutes=10)
        await email_service.send_verification_code(email, data["code"], agent_name=agent_name)
    except Exception:
        logger.exception("Failed to issue public-link verification code")


@router.post("/verify/request")
async def request_verification_code(
    verification: VerificationRequest,
    request: Request
):
    """
    Request an email verification code.

    Sends a 6-digit code to the provided email address.
    Rate limited to 3 requests per email per 10 minutes.
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(verification.token)

    if not public_chat_service.agent_requires_email(link["agent_name"]):
        raise HTTPException(
            status_code=400,
            detail="This link does not require email verification"
        )

    # Rate limiting
    recent_requests = db.count_recent_verification_requests(verification.email, minutes=10)
    if recent_requests >= MAX_VERIFICATION_REQUESTS_PER_EMAIL:
        raise HTTPException(
            status_code=429,
            detail="Too many verification requests. Please wait 10 minutes."
        )

    # ent#849: while the login policy refuses email codes, every address takes
    # the same background path: members of the organisation get no code, and
    # neither the response nor its timing tells a member from an outsider.
    if not login_policy_gate.email_code_allowed():
        # The row count above sees only addresses that were sent a code, so
        # count every request here too, or the 429 would tell them apart.
        if not rate_limiter.check(
            f"public_verify_req_email:{verification.email.lower()}",
            MAX_VERIFICATION_REQUESTS_PER_EMAIL, 10 * 60,
        ).allowed:
            raise HTTPException(
                status_code=429,
                detail="Too many verification requests. Please wait 10 minutes."
            )
        task = asyncio.create_task(_send_verification_if_allowed(
            link["id"], verification.email, link["agent_name"]))
        _verification_tasks.add(task)
        task.add_done_callback(_verification_tasks.discard)
        return {"message": "Verification code sent", "expires_in_seconds": 10 * 60}

    # Create verification code
    verification_data = db.create_verification(
        link_id=link["id"],
        email=verification.email,
        expiry_minutes=10
    )

    # Send email
    email_sent = await email_service.send_verification_code(
        verification.email,
        verification_data["code"],
        agent_name=link["agent_name"],
    )

    if not email_sent:
        logger.error(f"Failed to send verification email to {verification.email}")
        # Don't expose email failure details to client
        raise HTTPException(
            status_code=500,
            detail="Failed to send verification code. Please try again."
        )

    return {
        "message": "Verification code sent",
        "expires_in_seconds": verification_data["expires_in_seconds"]
    }


@router.post("/verify/confirm", response_model=VerificationResponse)
async def confirm_verification_code(
    confirmation: VerificationConfirm,
    request: Request
):
    """
    Confirm an email verification code.

    Returns a session token if the code is valid.
    Rate limited per IP (pentest 3.1.5) and per address: every attempt is
    charged to the address's sign-in budget, the one the web sign-in charges
    (abilityai/trinity-enterprise#1625: a confirmed session can match the
    owner's or an admin's account, and a caller can change its IP).
    """
    client_ip = _get_client_ip(request)
    account = confirmation.email
    check_login_rate_limit(client_ip, account=account)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(confirmation.token)

    # ent#849: refused before redeeming, with the wrong-code answer.
    if not login_policy_gate.email_code_allowed_for(confirmation.email):
        record_login_attempt(client_ip, success=False, account=account)
        return VerificationResponse(verified=False, error="invalid_code")

    # trinity#5226: a suspended account gets no session. Refused before
    # redeeming, with the answer and the failed attempt a wrong code gets, so
    # nothing tells the account's state. A lookup that fails is an outage: 503,
    # and no attempt is counted against the address.
    try:
        suspended = public_chat_service.email_account_suspended(confirmation.email)
    except PublicChatError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    if suspended:
        record_login_attempt(client_ip, success=False, account=account)
        return VerificationResponse(verified=False, error="invalid_code")

    # Verify the code
    success, error, session_data = db.verify_code(
        link_id=link["id"],
        email=confirmation.email,
        code=confirmation.code,
        session_hours=24
    )

    if not success:
        record_login_attempt(client_ip, success=False, account=account)
        return VerificationResponse(
            verified=False,
            error=error
        )

    record_login_attempt(client_ip, success=True, account=account)
    return VerificationResponse(
        verified=True,
        session_token=session_data["session_token"],
        expires_at=session_data["expires_at"]
    )


@router.post("/chat/{token}")
async def public_chat(
    token: str,
    chat_request: PublicChatRequest,
    request: Request
):
    """Send a chat message via a public link with conversation persistence.

    Thin since #1028: HTTP concerns here — client IP, the per-IP link rate
    limit, token resolution, and the error map — with the 289-line
    orchestration in ``services/public_chat_service.py`` (the #1483 shape).
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(token)
    try:
        return await public_chat_service.run_public_chat(link, chat_request, client_ip)
    except PublicChatError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail, headers=e.headers)


# Introduction prompt - asks agent to introduce itself
INTRO_PROMPT = """Provide a brief 2-paragraph introduction of yourself.

First paragraph: Who you are and what you do.
Second paragraph: Your purpose and how you can help the user.

Be concise, welcoming, and conversational. Do not use headers, bullet points, or markdown formatting."""


@router.get("/intro/{token}")
async def get_agent_intro(
    token: str,
    request: Request,
    session_token: str = None
):
    """
    Get an introduction message from the agent.

    Sends a prompt asking the agent to introduce itself.
    Used to provide context to users before they start chatting.
    For links requiring email verification, a valid session_token query param must be provided.
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(token)

    # Verify session if email required
    if public_chat_service.agent_requires_email(link["agent_name"]):
        if not session_token:
            raise HTTPException(
                status_code=401,
                detail="Session token required for this link"
            )

        session_valid, email = _validated_session(link["id"], session_token)
        if not session_valid:
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired session. Please verify your email again."
            )

    # Check agent is available
    container = get_agent_container(link["agent_name"])
    if not container or container.status != "running":
        raise HTTPException(
            status_code=503,
            detail="Agent is not available. Please try again later."
        )

    agent_name = link["agent_name"]

    # Execute intro prompt via parallel task endpoint
    try:
        async with agent_httpx_client(agent_name, timeout=120.0) as client:
            response = await client.post(
                f"http://agent-{agent_name}:8000/api/task",
                json={
                    "message": INTRO_PROMPT,
                    "timeout_seconds": 60,
                    # #4156: a visitor-facing turn never runs with the agent's
                    # shared auto-memory, which holds other people's notes.
                    "disable_auto_memory": True,
                }
            )

            if response.status_code != 200:
                logger.error(f"Agent intro failed: {response.status_code} - {response.text}")
                raise HTTPException(
                    status_code=502,
                    detail="Failed to get introduction. Please try again."
                )

            result = response.json()

            return {
                "intro": result.get("response", result.get("result", ""))
            }

    except httpx.TimeoutException:
        logger.error(f"Agent intro request timed out for {link['agent_name']}")
        raise HTTPException(
            status_code=504,
            detail="Request timed out. Please try again."
        )
    except httpx.RequestError as e:
        logger.error(f"Agent intro request failed: {e}")
        raise HTTPException(
            status_code=502,
            detail="Failed to reach the agent. Please try again."
        )


@router.get("/history/{token}", response_model=PublicChatHistoryResponse)
async def get_public_chat_history(
    token: str,
    request: Request,
    session_token: str = None,
    session_id: str = None
):
    """
    Get chat history for a public link session.

    For email-required links, provide session_token query param.
    For anonymous links, provide session_id query param.
    Returns messages array for current session, or empty if no history.
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(token)

    require_email = public_chat_service.agent_requires_email(link["agent_name"])

    # Determine session identifier
    session_identifier = None

    if require_email:
        if not session_token:
            raise HTTPException(
                status_code=401,
                detail="Session token required for this link"
            )

        session_valid, email = _validated_session(link["id"], session_token)
        if not session_valid:
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired session. Please verify your email again."
            )
        session_identifier = email.lower()
    else:
        if not session_id:
            # No session_id means no history yet
            return PublicChatHistoryResponse(
                messages=[],
                session_id="",
                message_count=0
            )
        session_identifier = session_id

    # Look up session, by identifier and kind. An anonymous id of another
    # shape names no session and is not looked up.
    chat_session = None
    if require_email or public_chat_service.anonymous_session_identifier(session_identifier):
        chat_session = db.get_public_chat_session_by_identifier(
            link["id"], session_identifier, "email" if require_email else "anonymous"
        )

    if not chat_session:
        return PublicChatHistoryResponse(
            messages=[],
            session_id=session_identifier if not require_email else "",
            message_count=0
        )

    # Get messages (oldest first for display). trinity#3402: the visitor's own
    # history shows a held message and its notice; only prompts leave them out.
    messages = db.get_recent_public_chat_messages(chat_session.id, limit=100, include_held=True)

    return PublicChatHistoryResponse(
        messages=[
            {
                "role": msg.role,
                "content": msg.content,
                "timestamp": msg.timestamp.isoformat()
            }
            for msg in messages
        ],
        session_id=session_identifier if not require_email else "",
        message_count=chat_session.message_count
    )


@router.delete("/session/{token}", response_model=ClearSessionResponse)
async def clear_public_session(
    token: str,
    request: Request,
    session_token: str = None,
    session_id: str = None
):
    """
    Clear a public chat session (start new conversation).

    For email-required links, provide session_token query param.
    For anonymous links, provide session_id query param.
    Returns new_session_id for anonymous links to update localStorage.
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(token)

    require_email = public_chat_service.agent_requires_email(link["agent_name"])

    # Determine session identifier
    session_identifier = None

    if require_email:
        if not session_token:
            raise HTTPException(
                status_code=401,
                detail="Session token required for this link"
            )

        session_valid, email = _validated_session(link["id"], session_token)
        if not session_valid:
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired session. Please verify your email again."
            )
        session_identifier = email.lower()
    else:
        if not session_id:
            raise HTTPException(
                status_code=400,
                detail="session_id required for anonymous links"
            )
        session_identifier = session_id

    # Look up and delete session, by identifier and kind. An anonymous id of
    # another shape names no session and is not looked up.
    chat_session = None
    if require_email or public_chat_service.anonymous_session_identifier(session_identifier):
        chat_session = db.get_public_chat_session_by_identifier(
            link["id"], session_identifier, "email" if require_email else "anonymous"
        )

    if chat_session:
        db.clear_public_chat_session(chat_session.id)

    # For anonymous sessions, generate new session_id
    new_session_id = None
    if not require_email:
        new_session_id = secrets.token_urlsafe(16)

    return ClearSessionResponse(
        cleared=True,
        new_session_id=new_session_id
    )


# ============================================================================
# Async Public Chat Support (THINK-001 for Public Links)
# ============================================================================


def _visitor_execution(link: dict, execution_id: str, session_token: str = None):
    """The execution a public link's visitor may read or stop, or the refusal.

    `status`, `stream` and `terminate` answer for a turn this agent's public
    link started, and for no other execution on the agent. Such a turn is
    recorded with `triggered_by == "public"` and no `source_channel`: the
    Workspace records its turns with the same origin and stamps its channel,
    so a row that carries one is not a public link's. On a link whose agent
    requires an email the routes also take the visitor's session and answer
    only for that visitor's own turn.

    The order is part of the contract (Invariant #8):

    1. The session, where the agent requires an email: 401 when it is missing
       or not valid. Decided before the execution is read, so the answer is the
       same for every execution id.
    2. The execution: one 404 for an id that does not exist, an execution on
       another agent, one that a public link did not start, and one that is
       another visitor's.

    An open link has no visitor identity, so there the scope is the link: the
    link token plus the id of a public turn on its agent.
    """
    agent_name = link["agent_name"]
    requires_email = public_chat_service.agent_requires_email(agent_name)
    email = None
    if requires_email:
        if not session_token:
            raise HTTPException(
                status_code=401, detail="Session token required for this link"
            )
        session_valid, email = _validated_session(link["id"], session_token)
        if not session_valid:
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired session. Please verify your email again.",
            )

    execution = db.get_execution(execution_id)
    if (
        not execution
        or execution.agent_name != agent_name
        or getattr(execution, "triggered_by", None) != "public"
        # Read directly, not with a default: a row that cannot say which
        # surface it belongs to is an error, never a public link's turn.
        or execution.source_channel
    ):
        raise HTTPException(status_code=404, detail="Execution not found")

    if requires_email:
        owner = (getattr(execution, "source_user_email", None) or "").strip().lower()
        if not owner or owner != (email or "").strip().lower():
            raise HTTPException(status_code=404, detail="Execution not found")

    return execution


@router.get("/executions/{token}/{execution_id}/stream")
async def public_stream_execution(
    token: str,
    execution_id: str,
    request: Request,
    session_token: str = None,
):
    """
    Stream execution log entries via SSE for a public chat execution.

    Validates the public link token instead of JWT authentication, and the
    visitor's session where the agent requires an email (`session_token` query
    parameter); see `_visitor_execution` for which executions it answers for.
    Proxies the SSE stream from the agent container to the frontend.
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(token)

    # Before the container is looked up: a refused request reads nothing else.
    _visitor_execution(link, execution_id, session_token)

    agent_name = link["agent_name"]
    container = get_agent_container(agent_name)
    if not container or container.status != "running":
        raise HTTPException(status_code=503, detail="Agent is not running")

    async def proxy_stream():
        """Proxy SSE stream from agent container."""
        agent_url = f"http://agent-{agent_name}:8000/api/executions/{execution_id}/stream"
        # #3114: hold while a pull pilot's turn is queued, then retry a 404
        # briefly while the claimed row is running (see routers/chat.py).
        allowance = pull_queue_allowance(agent_name)
        attach_retries = sync_waiter.STREAM_ATTACH_RETRIES if allowance else 0
        try:
            async for tick in sync_waiter.wait_while_queued(execution_id, allowance):
                yield tick
            async with agent_httpx_client(agent_name, timeout=None) as client:
                while True:
                    async with client.stream("GET", agent_url) as response:
                        if response.status_code == 200:
                            async for chunk in response.aiter_text():
                                yield chunk
                            return
                        if not (
                            response.status_code == 404
                            and attach_retries > 0
                            and sync_waiter.execution_is_running(execution_id)
                        ):
                            yield f"data: {json.dumps({'type': 'error', 'message': f'Agent returned {response.status_code}'})}\n\n"
                            yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
                            return
                        attach_retries -= 1
                    await asyncio.sleep(sync_waiter.STREAM_ATTACH_RETRY_INTERVAL)
        except httpx.ConnectError:
            yield f"data: {json.dumps({'type': 'error', 'message': 'Failed to connect to agent'})}\n\n"
            yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
        except Exception as e:
            logger.error(
                f"[PublicStream] Error streaming from agent {agent_name}: {e}",
                exc_info=True,
            )
            # py/stack-trace-exposure (ent#1117): an anonymous visitor gets
            # the fixed #3461 sentence; the exception stays in the log.
            yield f"data: {json.dumps({'type': 'error', 'message': _PUBLIC_FAILURE_MESSAGE})}\n\n"
            yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"

    return StreamingResponse(
        proxy_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


# #3461 — what a visitor is told about a failed turn. Same words as the
# synchronous path's 502 in `services/public_chat_service.py`.
_PUBLIC_FAILURE_MESSAGE = "Failed to process your request. Please try again."


def _public_failure_text(error):
    """#3461's fixed line, except an agent's refusal of the turn (ent#926),
    which a visitor must not be told to retry."""
    from services import public_chat_service
    from services.task_execution_service import _split_error_code
    code, text = _split_error_code(error)
    if public_chat_service.is_turn_refused(code, text or error):
        return public_chat_service.PUBLIC_TURN_REFUSED_MESSAGE
    return _PUBLIC_FAILURE_MESSAGE


@router.get("/executions/{token}/{execution_id}/status")
async def public_execution_status(
    token: str,
    execution_id: str,
    request: Request,
    session_token: str = None,
):
    """
    Get the status of a public chat execution.

    Used by the frontend to poll for completion after async submission.
    Validates the public link token instead of JWT authentication, and the
    visitor's session where the agent requires an email (`session_token` query
    parameter); see `_visitor_execution` for which executions it answers for.
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(token)

    execution = _visitor_execution(link, execution_id, session_token)

    gate = _gate_state(execution)
    return {
        "execution_id": execution.id,
        "status": execution.status,
        # #679 (F2): a CANCELLED execution carries a real status + a
        # "cancelled by user" error; surface both like failed/success so the
        # public poller gets a reason instead of a silent null body.
        "response": execution.response if execution.status in ("success", "failed", "cancelled") else None,
        # #3461: a FAILED row's error is the operator's diagnosis (exit code,
        # where to fix the credential) and this route is unauthenticated — the
        # visitor gets the fixed line the synchronous path already answers
        # (`run_public_chat`); the detail stays on the row for the operator. A
        # cancel reason and a gate's notice are written for the visitor.
        "error": (
            _public_failure_text(execution.error) if execution.status == "failed"
            else execution.error if execution.status == "cancelled" or gate
            else None
        ),
        "gate": gate,
    }


def _gate_state(execution):
    """trinity#3274: the skill gate closes a public turn `skipped`, with its text
    as the error — "held" when the turn waits for an approval (a gate record
    names it), "refused" otherwise — so the page stops polling and shows a
    wait as a notice and a refusal as an error. None for any other row, and for
    a row this link's own chat did not start (`public`)."""
    if execution.status != "skipped" or getattr(execution, "triggered_by", None) != "public":
        return None
    try:
        record = db.get_gate_requests_by_origin_executions([execution.id]).get(execution.id)
    except Exception:  # noqa: BLE001 — unreadable: show it as an error, never as a wait
        record = None
    return "held" if record and record.get("state") != "refused" else "refused"


@router.post("/executions/{token}/{execution_id}/terminate")
async def public_terminate_execution(
    token: str,
    execution_id: str,
    request: Request,
    session_token: str = None,
):
    """Cancel a public-chat turn the visitor started (ent#155).

    The same requirements as the turn's `status` and `stream`, through the
    same function (`_visitor_execution`): rate limit, token validation, and
    the execution must be a turn a public link started on the agent behind
    THIS link. There is no JWT and no `users` row — the token is the
    credential, and it is the same one that was required to start the turn.

    Scoping is per-link on an OPEN link, where there genuinely is no
    per-visitor identity to check. On a `require_email` link there IS one —
    `source_user_email` is populated for a verified visitor, and `POST /chat`
    already demands a `session_token` there — so this route demands the same
    and requires the turn to be the CALLER'S OWN.

    Cancellation semantics are the platform's existing ones — CANCELLED, not
    FAILED (#679/#1332), and CAS-guarded, so a cancel that arrives after the
    turn finished loses and the reply stands.
    """
    client_ip = _get_client_ip(request)
    check_public_link_rate_limit(client_ip)
    link = _validate_public_link(token)

    agent_name = link["agent_name"]

    # Every execution on the agent shares the agent name: the owner's own Agent
    # Detail turn, a scheduled run, a loop iteration. A public link acts only
    # on a turn a public link started, and on an email link only on the
    # visitor's own: the same checks, in the same order, as `status` and
    # `stream`.
    execution = _visitor_execution(link, execution_id, session_token)

    # Already finished: a no-op success, never a 4xx. The client races its own
    # poll, and a cancel that lost that race is not an error the visitor did
    # anything about — the reply is on screen.
    if execution.status not in ("running", "queued"):
        return {"status": "already_terminal", "execution_id": execution_id}

    try:
        return await _terminate_execution(
            name=agent_name,
            execution_id=execution_id,
            task_execution_id=execution_id,
            current_user=None,
            actor_kind="public_link",
        )
    except ChatDispatchError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail, headers=e.headers)


@router.get("/sessions/{token}")
@workspace_route("the public chat page lists the signed-in person's own past chats on this link")
async def get_public_link_sessions(
    token: str,
    limit: int = 20,
    current_user: User = Depends(get_current_user)
):
    """
    List the authenticated user's chat sessions for the agent behind this public link.

    Requires JWT. Returns the caller's own sessions ordered most-recent first,
    capped at `limit` (default 20). Does not require agent sharing — the public
    link token acts as the access credential for this read-only history view.
    """
    link = _validate_public_link(token)
    agent_name = link["agent_name"]

    sessions = db.get_agent_chat_sessions(
        agent_name=agent_name,
        user_id=await asyncio.to_thread(conversation_user_id, current_user),
    )
    page = sessions[:limit]

    result = []
    for s in page:
        entry = s.model_dump()
        # Attach a preview from the most recent message in the session
        recent = db.get_chat_messages(s.id, limit=1)
        entry["preview"] = recent[0].content[:120] if recent else None
        result.append(entry)

    return {
        "session_count": len(result),
        "sessions": result,
    }


@router.get("/sessions/{token}/{session_id}")
@workspace_route("the public chat page reopens one of the signed-in person's own past chats on this link")
async def get_public_link_session_detail(
    token: str,
    session_id: str,
    limit: int = 100,
    current_user: User = Depends(get_current_user)
):
    """
    Get messages for a specific chat session via a public link token.

    Requires JWT. The session must belong to the authenticated user and to
    the agent referenced by the public link token.
    """
    link = _validate_public_link(token)
    agent_name = link["agent_name"]

    # One answer for a session that does not exist, a session on another agent
    # and a session that is another person's (Invariant #8). Strict-self: the
    # admin role opens nobody else's session here.
    whose = await asyncio.to_thread(conversation_user_id, current_user)
    session = db.get_chat_session(session_id)
    if (
        not session
        or session.agent_name != agent_name
        or session.user_id != whose
    ):
        raise HTTPException(status_code=404, detail="Session not found")

    messages = db.get_chat_messages(session_id, limit=limit)

    return {
        "session": session.model_dump(),
        "message_count": len(messages),
        "messages": chat_persistence_service.session_messages_view(agent_name, messages),
    }

# ---------------------------------------------------------------------------
# Canvas share view (ent#554)
# ---------------------------------------------------------------------------

@router.get("/canvas/{token}")
@workspace_route("an `authorized` canvas link must recognise the member it was shared with, not read them as a stranger")
async def get_shared_canvas(
    token: str,
    request: Request,
    user=Depends(get_optional_user),
):
    """Render one shared canvas (ent#554).

    Optional auth, because the two scopes need different things: a `public`
    link must render for a stranger with no credential, while an `authorized`
    link is a DEEP link — it points at a canvas the viewer could already see,
    and the server re-checks that rather than trusting the URL.

    The status vocabulary is deliberate. `revoked` and `expired` are only ever
    returned for a token that MATCHED a row: whoever holds such a link was
    already told the canvas exists, so naming the state discloses nothing new
    and is what AC #2 asks for. Everything else — an unknown token, a canvas
    deleted out from under the link — collapses into the same `not_found`, so
    a stranger guessing tokens cannot tell a real one from a fabricated one.

    Rate-limited on the shared public-token counter: this route resolves an
    attacker-suppliable token, so it belongs to the same budget the other
    token endpoints share rather than getting its own generous one.
    """
    check_public_link_rate_limit(_get_client_ip(request))

    viewer = user
    if viewer is None:
        # trinity-enterprise#837: someone an agent was shared with signs in to
        # the Workspace, not at /login, so an `authorized` link recognises a
        # Workspace session too — narrowed to what the Workspace shows them.
        from client_portal.portal_auth import workspace_email_from_request

        email = workspace_email_from_request(request)
        if email:
            viewer = canvas_share_service.WorkspaceViewer(email)
    resolution = canvas_share_service.resolve(token, viewer)
    status_value = resolution["status"]

    if status_value == canvas_share_service.ShareResolution.OK:
        return canvas_share_service.public_view_payload(resolution)

    if status_value == canvas_share_service.ShareResolution.SIGN_IN_REQUIRED:
        # 401 with a NAMED reason, not the uniform 404: the page has to be able
        # to offer a sign-in rather than a dead end, and this state is only
        # reachable for a token that already matched a live row.
        raise HTTPException(
            status_code=401,
            detail={
                "status": status_value,
                "message": "Sign in to view this canvas — it was shared with the people who already have access.",
            },
        )

    if status_value == canvas_share_service.ShareResolution.NOT_AUTHORIZED:
        raise HTTPException(
            status_code=403,
            detail={
                "status": status_value,
                "message": "This canvas was shared with the people who already have access to its agent, and this account does not.",
            },
        )

    if status_value in (
        canvas_share_service.ShareResolution.REVOKED,
        canvas_share_service.ShareResolution.EXPIRED,
    ):
        raise HTTPException(
            status_code=410,
            detail={
                "status": status_value,
                "message": (
                    "This share link was turned off by its owner."
                    if status_value == canvas_share_service.ShareResolution.REVOKED
                    else "This share link has expired."
                ),
            },
        )

    raise HTTPException(status_code=404, detail=INVALID_LINK_MESSAGE)
