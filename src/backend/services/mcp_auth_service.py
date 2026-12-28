"""MCP inline email auth (#848) — all logic behind ``/api/internal/mcp-auth/*``.

Lets an external user sign in to Trinity from inside their MCP client with the
existing 6-digit email-code flow: no pre-minted API key, no web-UI visit. The
MCP server relays four calls here on behalf of a keyless session, authenticating
itself with ``X-Internal-Secret``.

Spec: ``docs/memory/requirements/mcp.md`` §7.6.

Two properties this module exists to hold:

1. **``request_login`` is not an open email relay.** The endpoint is reachable
   by an unauthenticated MCP client, so a code is only ever generated for an
   address Trinity already knows (a ``users`` row, or an ``agent_sharing``
   allow-list entry). Everything else silently does nothing.

2. **The unknown-address branch is indistinguishable from the known one.** Same
   status, same bytes, and — deliberately — no audit row. Latency too, but only
   because NOTHING branch-dependent runs on the request path: the known-check,
   the cap read and the code INSERT all run in a background task, after the 202
   has been flushed (see ``schedule_login_code``). Any
   per-branch signal is an oracle for "is this address registered here". This is
   the #186 property, mirrored from ``routers/auth.py::request_email_login_code``.

The internal secret authenticates the CALLER, never the action: ``playbooks``
and ``chat`` re-gate on ``db.email_has_agent_access(agent, email)`` per call, so
a compromised MCP server still cannot reach an agent the asserted email cannot.
Nothing here ever returns a credential — the session binding lives only in the
MCP server's memory and dies with the connection.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Callable, List, Optional, Tuple

from fastapi import BackgroundTasks, HTTPException

import config
from database import db
from db.write_params import TaskExecutionFields
from models import (
    ConnectorRunReceipt, McpInlineAgent, McpInlineChatResponse, McpInlineVerifyResponse,
    TaskExecutionStatus,
)
from services import channel_login_limit, login_policy_gate, rate_limiter
from services import execution_attribution, idempotency_service
from services import turn_tier_service
from services.agent_model_service import resolve_default_model
from services.connector_service import (
    claim_receipt, fetch_live_playbooks, resolve_exposed_playbooks,
)
from services.execution_envelope import failure_words
from services.settings_service import settings_service

logger = logging.getLogger(__name__)

# Codes requested per email per window before we stop sending. Mirrors the web
# path (``routers/auth.py``: 3 per 10 minutes) — over-limit is a silent skip,
# never a distinct status, or the limiter itself becomes the oracle.
CODE_REQUESTS_PER_WINDOW = 3
CODE_REQUEST_WINDOW_MINUTES = 10

# Coarse global ceiling on /request across the whole surface. The per-address
# cap above only applies AFTER the known-check, so it never bounds lookups for
# unknown addresses; this does. Sized well above any plausible legitimate rate
# (inline sign-in is a rare, human-paced act) so it only ever trips on abuse.
INLINE_REQUEST_GLOBAL_LIMIT = 60
INLINE_REQUEST_GLOBAL_WINDOW = 60

# Login codes live 10 minutes, same as the web email flow.
CODE_EXPIRY_MINUTES = 10

# Chat dispatched on behalf of an inline-authenticated user. Matches the ceiling
# the public path uses, and lands in the "MCP" analytics bucket.
CHAT_TIMEOUT_SECONDS = 900
CHAT_TRIGGERED_BY = "mcp"

def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def _email_login_on() -> bool:
    """The administrator's email-login switch, read as the web login reads it
    (`routers/auth.py::_require_email_login_open`): the `email_auth_enabled`
    setting, else `EMAIL_AUTH_ENABLED`. A setting that cannot be read counts
    as off: no code is sent and none is accepted."""
    try:
        setting = db.get_setting_value("email_auth_enabled", str(config.EMAIL_AUTH_ENABLED).lower())
        return str(setting).lower() == "true"
    except Exception:
        logger.exception("[#848] email-login switch unreadable; email login counts as off")
        return False


# ---------------------------------------------------------------------------
# request — send a code, but only to an address Trinity already knows
# ---------------------------------------------------------------------------

def _email_is_known(email: str) -> bool:
    """True iff Trinity already knows this address.

    Two sources, both cheap: an existing account, or membership in any agent's
    sharing allow-list (the address an owner invited but who has never logged
    in — precisely the user inline auth exists to onboard).

    Deliberately NOT the email whitelist: §7.6 bypasses it, because the
    whitelist-gated ``/api/auth/email/request`` silently no-ops for exactly the
    external addresses this feature serves. Authorization is the per-agent
    access gate at ``playbooks``/``chat`` instead, never this membership test —
    this only decides whether an email is worth sending.

    Fail-CLOSED on a DB error: an inability to answer "do we know this address"
    must not degrade into "email anyone who asks".
    """
    try:
        if db.get_user_by_email(email):
            return True
        return bool(db.get_agents_shared_with_email(email))
    except Exception:
        logger.exception("[#848] known-email lookup failed; suppressing code send")
        return False


async def _dispatch_code_email(email: str, code: str) -> None:
    from services.email_service import EmailService

    try:
        await EmailService().send_verification_code(
            email, code, context_label="Trinity MCP login"
        )
    except Exception:
        logger.exception("[#848] failed to send inline login code")


def _resolve_and_create_code(email: str, session_id: Optional[str]) -> Optional[str]:
    """The blocking half: known-check, per-address cap, code row.

    Returns the code to send, or None if nothing should be sent. Never raises —
    every failure is a silent suppression, because the caller has already
    answered 202 and there is no channel left to signal on.
    """
    # ent#849: SSO-only policy. Silent like every other suppression here.
    if not login_policy_gate.email_code_allowed():
        logger.info("[ent#849] inline login code suppressed: email-code sign-in disabled")
        return None

    # The administrator's email-login switch closes this door as it closes the
    # web login. Silent too: the caller already has its 202.
    if not _email_login_on():
        logger.info("[#848] inline login code suppressed: email login is switched off")
        return None

    # ent#1253: the per-address budget shared with the web login and the
    # channels, charged before the known-address check like the web's.
    if not channel_login_limit.address_allowed(email):
        logger.warning("[ent#1253] inline login code suppressed: shared rate limit for %r", email)
        return None

    if not _email_is_known(email):
        logger.info("[#848] inline login code suppressed: unknown address (session=%s)", session_id)
        return None

    try:
        recent = db.count_recent_code_requests(email, minutes=CODE_REQUEST_WINDOW_MINUTES)
    except Exception:
        logger.exception("[#848] rate-limit read failed; suppressing code send")
        return None

    if recent >= CODE_REQUESTS_PER_WINDOW:
        logger.warning("[#848] inline login code suppressed: rate limit for %s", email)
        return None

    try:
        return db.create_login_code(email, expiry_minutes=CODE_EXPIRY_MINUTES)["code"]
    except Exception:
        logger.exception("[#848] failed to create inline login code")
        return None


async def _process_login_request(email: str, session_id: Optional[str]) -> None:
    """Everything branch-dependent, run after the response has been sent.

    The DB work stays on the request thread on purpose. An earlier revision
    pushed it to ``asyncio.to_thread`` and every send silently stopped: SQLite
    connections are thread-affine, so ``_email_is_known`` raised in the worker,
    hit its own fail-closed handler and suppressed the code — a total outage of
    the feature that presented as "the email just never arrives". Starlette runs
    background tasks after the response is flushed, which is all the
    constant-time property needs; it does not need another thread.
    """
    code = _resolve_and_create_code(email, session_id)
    if code:
        await _dispatch_code_email(email, code)


def schedule_login_code(
    background_tasks: "BackgroundTasks",
    email: str,
    session_id: Optional[str] = None,
) -> None:
    """Queue a login-code send to run after the response. Constant time.

    The caller returns one constant body no matter what happens — that is the
    whole enumeration-safety contract, so this must never signal its branch
    through a return value, an exception, an audit row, **or latency**.

    Latency is why *nothing* branch-dependent happens inline. An earlier version
    did the known-check, the per-address cap read and the code INSERT
    synchronously, and only the email send was deferred. That still leaked: the
    known branch performed a committing write the unknown branch did not, which
    measured ~1.9x (~1ms) even on in-process SQLite, and the gap widens with a
    real database because a durable commit is the dominant term. Identical bytes
    do not help if the response arrives at a measurably different time (#186 is
    about the oracle, not the body).

    So the request path now does exactly two things regardless of input:
    normalize, and enqueue. Starlette runs the queued task only after the
    response has been flushed, so no branch-dependent work can contribute to
    measured latency.

    Rate limiting is keyed on the EMAIL, not the caller IP: every request here
    arrives from the MCP server, so one IP bucket would be shared by the whole
    fleet of clients — meaningless as a limit and a trivial fleet-wide DoS.
    ``session_id`` is logged as a secondary signal only (the MCP server applies
    its own per-session cap); it is never a limiter key here, because a client
    controls its own session ids and could rotate past any cap keyed on one.
    """
    email = normalize_email(email)
    if not email:
        return

    # Coarse global bound (#848 H3). The per-address caps count one address
    # at a time, so a caller rotating addresses could pump unlimited lookups.
    # This bounds the
    # whole surface regardless of which branch a request takes, and is
    # deliberately checked BEFORE the branch so it cannot itself become a
    # differential. Over-limit is a silent skip: the caller still gets the same
    # 202, because a 429 here would be its own oracle.
    if not rate_limiter.check(
        "mcp_inline_auth:request", INLINE_REQUEST_GLOBAL_LIMIT, INLINE_REQUEST_GLOBAL_WINDOW
    ).allowed:
        logger.warning("[#848] inline login request suppressed: global rate limit")
        return

    background_tasks.add_task(_process_login_request, email, session_id)


# ---------------------------------------------------------------------------
# verify — check the code, resolve what the address may reach
# ---------------------------------------------------------------------------

def verify_login_code(email: str, code: str) -> Optional[dict]:
    """Consume the code. Returns the user dict on success, None on failure.

    Rate limiting is the ROUTER's job (it owns the client IP and the
    ``record_*`` bookkeeping); this is the verification proper.
    """
    email = normalize_email(email)
    if not email or not code:
        return None

    # ent#849: checked before redeeming, so the code is not consumed and the
    # refusal is the router's uniform 401.
    if not login_policy_gate.email_code_allowed():
        return None

    # Email login switched off: refused before redeeming, so the code is not
    # spent, no account is made, and the refusal is the router's uniform 401.
    if not _email_login_on():
        return None

    if not db.verify_login_code(email, code):
        return None

    # #314: role comes from the whitelist row's default_role, falling back to
    # "user". Never force a role here — passing "creator" is the exact silent
    # promotion #314 closed.
    user = db.get_or_create_email_user(email)
    if not user:
        logger.error("[#848] verified code but failed to resolve user for %s", email)
        return None
    # ent#720: the same account-state rule as `/verify` + `get_current_user` —
    # a suspended account is refused here, not handed an MCP key.
    if user.get("suspended_at"):
        logger.info("[ent#720] inline redeem refused: account suspended")
        return None

    try:
        db.update_last_login(user["username"])
    except Exception:
        logger.warning("[#848] update_last_login failed for %s", user["username"])

    return user


def resolve_accessible_agents(email: str) -> List[McpInlineAgent]:
    """Connector-enabled agents this email may reach.

    Both conditions are required and both are re-checked per call at the
    ``playbooks``/``chat`` gates — this listing is a convenience for the client,
    never the authorization itself:

      * the agent's connector is ENABLED (otherwise it is not an MCP surface at
        all, and listing it would advertise an agent the user cannot use), and
      * ``email_has_agent_access`` — owner, admin, or on the sharing allow-list.

    Iterating connector-enabled agents (a small set) rather than the fleet keeps
    this bounded. An empty list is a normal, expected result: the address
    verified but no owner has granted it anything yet.
    """
    from services.agent_service.mcp_tool_names import build_tool_description

    email = normalize_email(email)
    if not email:
        return []

    try:
        candidates = db.list_connector_enabled_agents()
    except Exception:
        logger.exception("[#848] failed to list connector-enabled agents")
        return []

    out: List[McpInlineAgent] = []
    for agent_name in candidates:
        try:
            if not db.email_has_agent_access(agent_name, email):
                continue
        except Exception:
            # Fail closed per agent — an unreadable access check is not access.
            logger.exception("[#848] access check failed for %s", agent_name)
            continue
        out.append(
            McpInlineAgent(name=agent_name, description=build_tool_description(agent_name))
        )
    return out


def accessible_agent_names(email: str) -> List[str]:
    """The names ``resolve_accessible_agents`` would list, or an exception. That one
    leaves out what it cannot read, which is right for a listing and wrong for a
    choice: a person's only listed agent is used without asking."""
    email = normalize_email(email)
    if not email:
        return []
    return [agent for agent in db.list_connector_enabled_agents() if db.email_has_agent_access(agent, email)]


def build_verify_response(user: dict, email: str) -> McpInlineVerifyResponse:
    """The success payload. Carries no credential — by design and by test."""
    return McpInlineVerifyResponse(
        verified=True,
        username=user.get("username"),
        agents=resolve_accessible_agents(email),
    )


# ---------------------------------------------------------------------------
# the per-call authorization gate
# ---------------------------------------------------------------------------

def assert_email_may_reach_agent(email: str, agent: str) -> Optional[dict]:
    """403 unless the email may reach this agent through the connector surface.

    Applied on EVERY inline-auth data call, before anything else. The internal
    secret proved who is asking; it proves nothing about what they may reach,
    and the MCP server's claim that a session is verified is not authorization
    either — only the email's own standing in Trinity is.

    Both failures return the same 403 body: an "agent exists but you lack
    access" vs "no such connector" split is an enumeration oracle over the
    fleet (Invariant #8, self-uniform handlers).
    """
    email = normalize_email(email)
    denied = HTTPException(
        status_code=403,
        detail="This address cannot access that agent.",
    )
    if not email or not agent:
        raise denied

    try:
        cfg = db.get_connector_config(agent)
        has_access = db.email_has_agent_access(agent, email)
    except Exception:
        logger.exception("[#848] gate lookup failed for agent=%s", agent)
        raise denied

    if not cfg or not cfg.get("enabled"):
        raise denied
    if not has_access:
        raise denied

    # Returned so callers can reuse it instead of re-reading (see
    # list_exposed_playbooks) — the gate is the single read point.
    return cfg


# ---------------------------------------------------------------------------
# playbooks + chat
# ---------------------------------------------------------------------------

async def list_exposed_playbooks(email: str, agent: str) -> List:
    """Exposed playbooks (allow-list ∩ ``user_invocable``) for a verified email.

    Uses the config the gate already read rather than re-reading it. A second
    read would open a TOCTOU window spanning a DB round-trip plus the container
    call in ``fetch_live_playbooks`` (10s timeout), during which a revoke could
    land and still yield playbooks from a now-disabled connector — and, being
    unwrapped, would surface a DB error as a 500 where the gate fails closed.
    """
    cfg = assert_email_may_reach_agent(email, agent)

    live = await fetch_live_playbooks(agent)
    allow = cfg.get("exposed_playbooks") if cfg else None
    return resolve_exposed_playbooks(live, allow)


# Liveness verdicts after which a retry may start the run again.
_RUN_IS_OVER = frozenset({idempotency_service.LIVENESS_ENDED, idempotency_service.LIVENESS_GONE})


class ChatStillRunning(Exception):
    """The wait for an inline chat ended while its run is still alive
    (trinity-enterprise#1412). Not a failure of the run: the router keeps the
    idempotency claim, as a receipt that names ``execution_id``."""

    def __init__(self, agent: str, execution_id: str) -> None:
        super().__init__(f"chat on {agent} still running as {execution_id}")
        self.agent = agent
        self.execution_id = execution_id


def chat_receipt(agent: str, execution_id: str) -> dict:
    """What the claim stores when the wait ends on a run that may still answer,
    and what a repeat of the call is answered with. ``async_mode`` and the
    status make it a dispatch receipt (#3245): it is replayed only while its
    run can still succeed. Once the run has ended without an answer the door
    takes the receipt back (``dispatch_admission_service.reclaim_dead_claim``)
    and the repeat runs; once it has finished with success the repeat is
    answered with the run's reply (``replay_answer``)."""
    return {
        "status": "queued_timeout",
        "agent": agent,
        "execution_id": execution_id,
        "async_mode": True,
        "message": "The run did not finish within the wait and is still going.",
    }


def replay_answer(agent: str, execution_id: Optional[str], snapshot: dict) -> dict:
    """What a repeat of a chat is answered with, given what its claim stored.

    A stored reply is replayed as it was stored. A stored RECEIPT is read
    again: this door's wait ends long before a long run does and the run never
    writes to the claim, so the receipt would otherwise come back for the whole
    life of the claim, and where no result read is served the reply could not
    be read at all. Once the run the receipt names has finished with success,
    the repeat is answered with that run's reply, the body a call that waited
    to the end would have got.

    The run is the one the claim names: the claim is scoped to (agent, verified
    email) and this door recorded the id on it, so nothing here is a value the
    caller typed, and the router has run the access gate. The claim is left as
    it is (a read). Any doubt answers the receipt: a run still going, one whose
    row and liveness disagree, a row that cannot be read.
    """
    if not execution_id or snapshot != chat_receipt(agent, execution_id):
        return snapshot
    verdict = idempotency_service.execution_liveness(execution_id, agent).verdict
    if verdict != idempotency_service.LIVENESS_SUCCEEDED:
        return snapshot
    from services import task_execution_service

    try:
        done = task_execution_service.result_from_execution_row(execution_id)
    except Exception:  # noqa: BLE001 — a replay never becomes a 500
        logger.warning("[#848] reply read failed for %s on %s", execution_id, agent, exc_info=True)
        return snapshot
    status = getattr(done, "status", None)
    if getattr(status, "value", status) != TaskExecutionStatus.SUCCESS.value:
        return snapshot
    return McpInlineChatResponse(
        agent=agent, response=done.response or "", execution_id=execution_id,
    ).model_dump()


def read_chat_receipt(email: str, agent: str, key: str) -> ConnectorRunReceipt:
    """The receipt read for a verified email. The caller has run the gate."""
    return claim_receipt(idempotency_service.make_inline_auth_scope(agent, email), key)


def create_chat_execution(agent: str, message: str, *, model: str, **attribution) -> str:
    """Create the execution row BEFORE dispatch and return its id
    (trinity-enterprise#1412).

    The caller holds the id while the turn runs, which is what lets the
    idempotency claim name its run at once: a duplicate of a call in flight is
    answered with that run (#3749 did the same for A2A). ``execute_task`` then
    skips its own row creation — the pre-created-row contract ``/chat`` has used
    since #96.

    ``attribution`` is every ``TaskExecutionFields`` column that says whose turn
    this is (today ``source_user_email`` and ``source_matched_user_id``). It is
    stamped HERE or nowhere: ``execute_task`` stamps none of those columns on a
    row it was handed, so a new attribution column for this door is one more
    keyword at the call site.
    ``model`` is required for the same reason (``execute_task`` records the
    model only on rows it creates, or when it had to resolve one itself).

    Not shared with ``routers/a2a.py::_mint_a2a_execution``: that site is
    untagged by design in the execution-attribution census (an external peer is
    never attributed to a project) and stamps A2A-only columns, while this
    door's turn was always offered to ``record_row``.

    Raises when the row was not created — the caller releases its claim and
    answers an error, never dispatching a turn nobody can name.
    """
    try:
        subscription_id = db.get_agent_subscription_id(agent)
    except Exception:  # noqa: BLE001 — best effort, as in execute_task
        subscription_id = None
    execution = db.create_task_execution(
        agent_name=agent,
        message=message,
        triggered_by=CHAT_TRIGGERED_BY,
        fields=TaskExecutionFields(
            model_used=model,
            subscription_id=subscription_id,
            **attribution,
        ),
    )
    if execution is None or not getattr(execution, "id", None):
        raise RuntimeError("execution row was not created")
    # The attribution seam `execute_task` offers its own rows to: an edition may
    # attribute this execution from the row alone. Inert in OSS; never raises.
    execution_attribution.record_row(execution)
    return execution.id


async def dispatch_chat(
    email: str,
    agent: str,
    message: str,
    *,
    on_started: Optional[Callable[[str], None]] = None,
) -> "object":
    """Run one turn against the agent, attributed to the verified email.

    Goes through ``TaskExecutionService`` like every other trigger, so the turn
    gets an execution row, activity tracking, slot management, and credential
    sanitization — an inline-auth chat is not a side door around the execution
    path. The user account is resolved (and created on first sign-in) so the
    turn is attributed to a real identity rather than the MCP server.

    The row is created here, before dispatch, and ``on_started`` is told its id
    (trinity-enterprise#1412): the router records it on the idempotency claim.
    Raises ``ChatStillRunning`` when the wait ends on a run that is still alive.
    """
    assert_email_may_reach_agent(email, agent)
    email = normalize_email(email)

    # #894: the inline-auth caller is an external user reaching the agent over
    # a public-facing surface, so it takes the public-channel model override,
    # not the owner's default. Resolved before the row exists, strictly: a
    # settings read that fails must refuse the turn here, not a moment later
    # inside execute_task with a RUNNING row and no terminal writer (#3749).
    def _open_turn() -> Tuple[Optional[str], str, Optional[int]]:
        # abilityai/trinity-enterprise#1625: the address was proven by the
        # sign-in code, so the turn is rated as its account (the gate above
        # guarantees access). A lookup that fails refuses the turn rather than
        # guessing either way, and it does so before the row exists.
        try:
            matched_user_id = turn_tier_service.door_match(db, agent, email)
        except Exception:
            logger.exception("[abilityai/trinity-enterprise#1625] account match failed for agent=%s", agent)
            raise HTTPException(status_code=502, detail="Failed to process your request.")
        model = db.get_public_channel_model(agent)
        if model is None:
            model = resolve_default_model(
                agent, strict=True, db_ops=db, settings=settings_service,
            ).model
        # The match is stamped on the row here: `execute_task` stamps no
        # attribution on a row it was handed, and the turn is rated from the row.
        execution_id = create_chat_execution(
            agent, message, model=model, source_user_email=email,
            source_matched_user_id=matched_user_id,
        )
        if on_started is not None:
            on_started(execution_id)
        return model, execution_id, matched_user_id

    # One hop for the whole synchronous prelude (#4674): the account match, the
    # model read, the insert and the claim update would otherwise hold the
    # loop. If this request is cancelled while the thread runs, the row can
    # exist with no dispatcher; that is the state a crash at this point leaves,
    # and the stale-row sweep closes it.
    model, execution_id, matched_user_id = await asyncio.to_thread(_open_turn)

    from services.task_execution_service import dispatch_and_await_terminal

    # #3114: on a pull pilot the turn is queued and awaited here.
    result = await dispatch_and_await_terminal(
        agent_name=agent,
        message=message,
        triggered_by=CHAT_TRIGGERED_BY,
        source_user_email=email,
        timeout_seconds=CHAT_TIMEOUT_SECONDS,
        model=model,
        execution_id=execution_id,
        source_matched_user_id=matched_user_id,
    )

    if result.status in ("failed", "cancelled"):
        error = result.error or ""
        words = failure_words(result)  # #1512: never a script's own output
        if "at capacity" in words:
            raise HTTPException(status_code=429, detail="Agent is busy. Please try again later.")
        if "timed out" in words:
            # A queued turn can outlast this wait (#3114): "timed out" says the
            # WAIT ended, not the run. "Please try again" is said only for a
            # run known to be over without an answer. Every other verdict
            # (still live, may still report back, could not be read, succeeded
            # in the meantime) keeps the claim on that run, so a retry reads it
            # and never starts a second one.
            verdict = idempotency_service.execution_liveness(execution_id, agent).verdict
            if verdict not in _RUN_IS_OVER:
                raise ChatStillRunning(agent, execution_id)
            raise HTTPException(status_code=504, detail="Request timed out. Please try again.")
        logger.error("[#848] inline chat failed for %s: %s", agent, error)
        raise HTTPException(status_code=502, detail="Failed to process your request.")

    return result
