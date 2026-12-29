"""Helpers for the per-agent MCP connector (ent#46; OSS-core since #118).

(a) build copy-paste-ready connector configuration per AI client with the scoped
key pre-embedded, (b) resolve an agent's exposed playbooks against its
allow-list + the ``user_invocable`` exclusion, and (c) fetch an agent's live
playbook list from its container.

(a) and (b) are pure. (c) — ``fetch_live_playbooks`` — talks to the agent
container; it lives here rather than in a router because BOTH the owner-facing
connector route and the #848 inline-auth route need it, and a second copy would
be a place for the two surfaces to drift. No DB access either way: the caller
owns persistence and the MCP-URL lookup. Relocated from the private
``enterprise/backend/mcp_connector/service.py`` (#118).

(d) — ``claim_receipt`` (trinity-enterprise#1412) — reads which run a connector
call's idempotency claim names, for the same two routes and the same reason. It
is the one function here that reads the database, through
``idempotency_service.peek``.

(e) — ``chat_answer`` / ``chat_error_detail`` / ``refused_chat_fields``
(trinity-enterprise#1681) — what the chat route answers a connector key and
what it takes from one. All three are allow-lists over named fields.
``chat_answer`` reads the run's two times from its row.
"""
from __future__ import annotations

import json
import re
from typing import List, Optional

from fastapi import HTTPException

from database import db
from models import (
    ConnectorChatAnswer,
    ConnectorClientSnippet,
    ConnectorPlaybook,
    ConnectorRunReceipt,
)
from services import chat_isolation, idempotency_service
from services.mcp_sign_in_gate import is_sign_in_principal
from services.skill_packaging import clean_description


def connector_name(agent_name: str) -> str:
    """A safe MCP-server name for ``claude mcp add <name>`` / config keys."""
    slug = re.sub(r"[^a-z0-9]+", "-", agent_name.lower()).strip("-")
    return f"trinity-{slug or 'agent'}"


def _client_snippets(
    name: str, mcp_url: str, api_key: Optional[str]
) -> List[ConnectorClientSnippet]:
    """The four per-client config blocks. ``api_key=None`` builds the KEYLESS
    variant (#848): no Authorization header, so the client connects as an
    anonymous MCP session that then signs in with ``request_login`` /
    ``verify_login``. Keeping both variants in one shape stops the keyed and
    keyless setups from drifting apart.
    """
    keyless = api_key is None
    server: dict = {"type": "http", "url": mcp_url}
    desktop: dict = {"url": mcp_url}
    if not keyless:
        auth = f"Bearer {api_key}"
        server["headers"] = {"Authorization": auth}
        desktop["headers"] = {"Authorization": auth}

    if keyless:
        cli = f"claude mcp add --transport http {name} {mcp_url}"
    else:
        cli = (
            f'claude mcp add --transport http {name} {mcp_url} '
            f'--header "Authorization: Bearer {api_key}"'
        )

    mcp_json_block = json.dumps({"mcpServers": {name: server}}, indent=2)
    desktop_block = json.dumps(desktop, indent=2)

    login_hint = " Then call request_login with your email, and verify_login with the code."
    return [
        ConnectorClientSnippet(
            client="claude-code", label="Claude Code", format="shell",
            content=cli,
            note="Run in your terminal, then restart Claude Code (or run /mcp)."
            + (login_hint if keyless else ""),
        ),
        ConnectorClientSnippet(
            client="claude-code-json", label="Claude Code (.mcp.json)", format="json",
            content=mcp_json_block,
            note="Add to .mcp.json under mcpServers if you prefer a config file."
            + (login_hint if keyless else ""),
        ),
        ConnectorClientSnippet(
            client="cursor", label="Cursor", format="json",
            content=mcp_json_block,
            note="Add to .cursor/mcp.json (project) or ~/.cursor/mcp.json (global)."
            + (login_hint if keyless else ""),
        ),
        ConnectorClientSnippet(
            client="claude-desktop", label="Claude Desktop / claude.ai", format="json",
            content=desktop_block,
            note=(
                "Add as a Connector: paste the URL, then sign in with request_login / verify_login."
                if keyless
                else "Add as a Connector: paste the URL and Authorization header."
            ),
        ),
    ]


def build_snippets(agent_name: str, mcp_url: str, api_key: str) -> List[ConnectorClientSnippet]:
    """Per-client connector config blocks with the key pre-embedded."""
    return _client_snippets(connector_name(agent_name), mcp_url, api_key)


def build_keyless_snippets(agent_name: str, mcp_url: str) -> List[ConnectorClientSnippet]:
    """Per-client connector config with NO key (#848 inline email auth).

    The collaborator adds this, connects as an anonymous session, and signs in
    with ``request_login`` / ``verify_login`` — no pre-minted key changes hands.
    Only meaningful when ``MCP_INLINE_AUTH_ENABLED`` is on (an anonymous MCP
    session is rejected otherwise); the caller gates on the flag.
    """
    return _client_snippets(connector_name(agent_name), mcp_url, None)


async def fetch_live_playbooks(agent_name: str) -> List[dict]:
    """The agent's live playbook list, read from its running container.

    Shared by the owner-facing connector route and the #848 inline-auth route so
    the two surfaces can never disagree about what an agent advertises. Raises
    the same HTTP mapping both callers already relied on: 404 no container, 503
    not running / unreachable, 504 starting up. An agent that is not up has a name
    on ``X-Trinity-Error-Code`` (trinity-enterprise#1753).
    """
    # trinity-enterprise#754: the one proxy (it also refreshes the agent's
    # last-known listing); the HTTP mapping above is unchanged.
    from services import agent_run_state, agent_skills_listing
    from services.chat_execution_service import ERROR_CODE_HEADER

    try:
        body = await agent_skills_listing.fetch_live(agent_name)
    except agent_skills_listing.SkillsListUnavailable as e:
        detail = {"not_running": "Agent is not running.",
                  "agent_error": f"Agent error: {e.agent_text}"}.get(e.reason, e.detail)
        code = None
        if e.reason in ("not_running", "not_found"):
            # Between remove and create an agent has no container either.
            code = (agent_run_state.STARTING_CODE if agent_run_state.is_starting(agent_name)
                    else agent_run_state.NOT_RUNNING_CODE)
        elif e.reason == "agent_error":
            # Named, so the agent's own 401 is not read as the caller's.
            code = "agent_error"
        elif e.reason == "unreachable" and e.status_code == 504:
            code = agent_run_state.STARTING_CODE
        raise HTTPException(status_code=e.status_code, detail=detail,
                            headers={ERROR_CODE_HEADER: code} if code else None)
    if not isinstance(body, dict):
        # A body that is not a listing is the agent's failure, never "no skills".
        raise HTTPException(status_code=500, detail="Agent returned an unreadable skills listing")
    return body.get("skills", [])


def resolve_exposed_playbooks(
    live_playbooks: List[dict],
    exposed_allow_list: Optional[List[str]],
) -> List[ConnectorPlaybook]:
    """Filter the agent's live playbooks to what the connector exposes.

    1. ``user_invocable == False`` playbooks are NEVER exposed.
    2. ``exposed_allow_list is None`` ⇒ expose all remaining; else only listed.

    The description is cleaned here (trinity-enterprise#584): this is where the
    connector and the Workspace briefing both take it in, so a blank reads as
    ``None`` on both, and a non-text value from an older agent image can no
    longer fail ``ConnectorPlaybook`` and take every playbook down with it.
    """
    allow = set(exposed_allow_list) if exposed_allow_list is not None else None
    out: List[ConnectorPlaybook] = []
    for pb in live_playbooks:
        if not pb.get("user_invocable", True):
            continue
        name = pb.get("name")
        if not name:
            continue
        if allow is not None and name not in allow:
            continue
        out.append(
            ConnectorPlaybook(
                name=name,
                description=clean_description(pb.get("description")),
                argument_hint=pb.get("argument_hint"),
                automation=pb.get("automation"),
                script=isinstance(pb.get("script"), str) and bool(pb.get("script").strip()),
            )
        )
    return out


def claim_receipt(scope: str, key: str) -> ConnectorRunReceipt:
    """What the idempotency claim for ``(scope, key)`` says about its run
    (trinity-enterprise#1412).

    A connector call that outlasts the MCP server's wait is answered with a
    receipt naming its run. The MCP server learns that run HERE, from the claim
    its own key holds, never by sending the call again: a second send is a
    dispatch (it re-runs a run that failed in between, and ``begin`` fails open
    on a claim error). ``peek`` takes no claim and starts nothing.

    ``scope`` is the caller's own and is built by the route from what
    authentication established — ``make_caller_scope`` for a connector key,
    ``make_inline_auth_scope`` for a gated, verified email — never from the key
    or any other caller-typed value, so one caller's key reads ``none`` in
    another's name. A read error propagates (``peek`` does not fail open): the
    MCP server then says the run has no id yet, which is true of what it knows.
    """
    claim = idempotency_service.peek(scope, key)
    if claim is None:
        return ConnectorRunReceipt(state="none")
    return ConnectorRunReceipt(
        state="in_flight" if claim.in_flight else "completed",
        execution_id=claim.execution_id,
    )


# ---------------------------------------------------------------------------
# The chat route, for a connector key (trinity-enterprise#1681)
# ---------------------------------------------------------------------------

#: The fields of a chat request a connector key may set: the message, and the
#: wait the connector tools send with every call. An allow-list — a field the
#: request model gains later is refused for a connector key until it is named.
CHAT_REQUEST_FIELDS = frozenset({"message", "caller_wait_ms"})

#: The code of the refusal, for a client that reads codes.
FIELD_NOT_ALLOWED = "connector_field_not_allowed"

#: A run still going, in the words every receipt uses for its status.
RECEIPT_STATUS = "queued_timeout"

_FINISHED_MESSAGE = "Finished."
_RECEIPT_MESSAGE = "The run is still going. Read its result with the run id."
_ERROR_MESSAGE = "The run failed or did not finish in this call."
_ERROR_CODE = "run_failed"
# #5227: the turn was refused for who it is for (a connector key or a person
# signed in from an app, while the visitor switch is off on a runtime that
# cannot limit a turn; a connector key's turn on OpenCode whatever the switch
# says, trinity-enterprise#1382). A refusal, not a failure: no retry hint, no setting.
_TURN_REFUSED_CODE = "turn_refused"
_TURN_REFUSED_MESSAGE = (
    "This agent isn't taking conversations from connected apps right now. "
    "Please contact its owner."
)
#: The runtimes that refuse every conversation through a connector key: a key's
#: turn is a visitor's, and an OpenCode agent refuses every visitor's turn
#: whatever the visitor switch says (trinity-enterprise#1382). There "contact its
#: owner" is no use, least of all to the owner holding their own key, so a
#: refusal of a key there names the way in that works.
KEY_REFUSING_RUNTIMES = frozenset({"opencode"})
_KEY_NOT_TAKEN_MESSAGE = (
    "This agent doesn't take conversations through a connector key. "
    "If it is yours, or you are an admin, connect with your own account instead "
    "of the key: sign in from this app, or use your own MCP API key."
)


def is_connector_principal(current_user) -> bool:
    """A connector key's principal: ``connector_agent`` names its one agent. A
    person signed in from an app (trinity-enterprise#1752) uses the same tools,
    so it sends and is answered the same.

    ``models.User`` always declares the field, as a name or ``None``. Anything
    that is not a non-empty string is not a connector key."""
    bound = getattr(current_user, "connector_agent", None)
    return (isinstance(bound, str) and bool(bound)) or is_sign_in_principal(current_user)


def key_refused_on_runtime(current_user, runtime: Optional[str]) -> bool:
    """A connector key (not a person signed in from an app, whose turn is rated
    as that person) calling an agent whose runtime refuses every key's turn.
    Decided by who is calling and what the agent runs, never by a refusal's
    text."""
    bound = getattr(current_user, "connector_agent", None)
    return isinstance(bound, str) and bool(bound) and runtime in KEY_REFUSING_RUNTIMES


def refuse_key_while_off(current_user, agent_name: str) -> None:
    """403 for a connector key while its connector is off, as on the key's other
    routes. A sign-in is refused by its own fence before any route."""
    bound = getattr(current_user, "connector_agent", None)
    if not (isinstance(bound, str) and bound):
        return
    config = db.get_connector_config(agent_name)
    if config and not config["enabled"]:
        raise HTTPException(status_code=403, detail="Connector is disabled for this agent")


def refused_chat_fields(request) -> List[str]:
    """The fields of a chat request that a connector key set and may not.

    A connector key sends what the connector tools send, nothing else. A field
    counts as set when its value is not ``None``, so ``wake: false`` is refused
    like ``wake: true``: the tools send neither."""
    return sorted(
        name for name in type(request).model_fields
        if name not in CHAT_REQUEST_FIELDS and getattr(request, name, None) is not None
    )


def refused_fields_detail(fields: List[str]) -> dict:
    """The body of the refusal ``refused_chat_fields`` leads to."""
    return {
        "error": FIELD_NOT_ALLOWED,
        "fields": list(fields),
        "message": (
            "A connector key sends a message and nothing else. Not allowed here: "
            + ", ".join(fields) + "."
        ),
    }


def _text(value) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _run_id(body: dict, fallback: Optional[str]) -> Optional[str]:
    execution = body.get("execution")
    execution = execution if isinstance(execution, dict) else {}
    for value in (execution.get("task_execution_id"), execution.get("id"),
                  body.get("task_execution_id"), body.get("execution_id"), fallback):
        if isinstance(value, str) and value:
            return value
    return None


def _run_times(run_id: Optional[str]) -> tuple:
    """(started_at, completed_at) of a run, or (None, None). The reply is the
    answer; a row that cannot be read costs the two times, never the reply."""
    if not run_id:
        return None, None
    try:
        row = db.get_execution(run_id)
    except Exception:  # noqa: BLE001 — fail open on the two times only
        return None, None
    if row is None:
        return None, None
    return _text(getattr(row, "started_at", None)), _text(getattr(row, "completed_at", None))


def chat_answer(agent_name: str, body, *, run_id: Optional[str] = None) -> dict:
    """What the chat route answers a connector key, from a turn's answer.

    The reply and the run's identity (``ConnectorChatAnswer``), built from named
    fields: nothing is copied from ``body`` by default, so whatever else a
    turn's answer carries, now or later, stays with the turn. The same function
    shapes a fresh answer and a replayed one, so a snapshot stored earlier is
    answered the same way.

    A body with no reply is a run still going (a stored receipt, or a claim
    that names its run and nothing else): it answers the run id under the
    receipt status, for the caller to read the result with."""
    data = body if isinstance(body, dict) else {}
    rid = _run_id(data, run_id)
    reply = data.get("response")
    if data.get("status") == RECEIPT_STATUS or not isinstance(reply, str):
        return {
            "status": RECEIPT_STATUS,
            "run_id": rid,
            "execution_id": rid,
            "agent": agent_name,
            "message": _RECEIPT_MESSAGE,
        }
    started_at, completed_at = _run_times(rid)
    return ConnectorChatAnswer(
        run_id=rid,
        agent=agent_name,
        status="finished",
        response=reply,
        started_at=started_at,
        completed_at=completed_at,
        message=_FINISHED_MESSAGE,
    ).model_dump()


def chat_error_detail(detail, code: Optional[str] = None, *, key_refused: bool = False) -> dict:
    """What a failed turn answers a connector key: its code and one sentence,
    which says so when the agent refused the turn (#5227).

    The status and the headers of the answer are the route's own and are not
    touched. ``detail`` is read for the retry hint alone; its text is the
    agent's, and is not passed on. Two more codes have a sentence of the
    platform's own (``chat_isolation``, trinity-enterprise#1849): the caller must
    read what to do, or they retry a turn that cannot run.

    ``key_refused`` (``key_refused_on_runtime``): a connector key on a runtime
    that refuses every key's turn; its refusal names the way in that works."""
    if code == _TURN_REFUSED_CODE:
        message = _KEY_NOT_TAKEN_MESSAGE if key_refused else _TURN_REFUSED_MESSAGE
    else:
        message = chat_isolation.REFUSAL_MESSAGES.get(code, _ERROR_MESSAGE)
    out = {"error": code or _ERROR_CODE, "message": message}
    if isinstance(detail, dict):
        for key in ("retry_after", "retry_after_seconds"):
            value = detail.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                out[key] = value
    return out
