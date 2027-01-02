"""The secret sink — where a credential a person typed into the Workspace
secret field goes (trinity-enterprise#1066).

ONE leaf handles the value. It arrives here from exactly one caller
(`client_portal.asks.service.provide_credential`, behind the person-only
Workspace route), is written to exactly one place — one line of the agent's
`.env`, through the agent's own `GET /api/credentials/read` and
`POST /api/credentials/inject`, the same curated-path write
`routers/credentials.py` and the Nevermined bind use — and reaches nothing a
reader sees: no log line, no audit field, no refusal message, no exception
text. Every name in this module's log and audit output is the agent, the
variable NAME and the ask id. `tests/unit/test_ent1066_credential_sink.py`
holds an AST guard over this file: the name `value` may be measured, staged,
patched into the file or passed on, never formatted, logged, concatenated or
raised.

Order, each step a named refusal (`CredentialSinkError`) that leaves the
agent untouched:

1. the NAME re-checked against the ask policy (a file-channel row validated
   nothing; `set_env_value(..., ask_rule=True)`, which every credential ask's
   answer passes) or, for the edition's assistant panel (no `ask_rule`: the
   platform's assistant proposes the name and a person who manages the agent
   types the value), against the owner's own fill rule, which refuses only what the platform writes or the
   agent does not read (`credential_ask_policy.credential_name_problem`); and
   the value checked (`invalid_value`: empty, below the scrub's
   identity floor, over `VALUE_MAX_BYTES`, or carrying a line break — the
   agent's reader is line-oriented and a second line would define a second
   key — or NUL);
2. STAGE into the runtime identity scrub FIRST, and fail CLOSED
   (`scrub_unavailable`, 503): the "never in a persisted transcript" guarantee
   is the scrub's, and delivering a value the scrub cannot see is a silent
   downgrade — the same asymmetry the vault chose (ent#279). A refusal in
   steps 3-5 that left the agent's file untouched UNSTAGES what this call
   staged, so its "nothing was stored" holds for the scrub too; a failed
   inject keeps it staged (the agent may have written) and says so;
3. the agent must be running (`agent_not_running`, 409, naming the state):
   inject requires it, and a retry after Start is cheap; then, for an ask, a
   name some runtime reserves is checked again against the agent's runtime
   as read from its container (`read_runtime_off_loop`: the Docker executor,
   never the event loop, within `RUNTIME_READ_TIMEOUT_SECONDS`), which
   refuses what that runtime reserves — a runtime that cannot be read in time
   stores no such name (`runtime_unreadable`, 409 like `agent_not_running`:
   nothing was written and sending again is the fix; the inject route's
   `mode: "merge"` answers a 5xx only when the write may have happened, and
   the sending Trinity reads that status as "may or may not"). The raise
   route made the same check when it could read the runtime; this one stands
   because the runtime can change in between;
4. one writer per agent at a time: a short Redis lease (`env_busy`, 409 while
   another sink write holds it; a lease the store cannot grant is the same
   503 as step 2 — this is the store step 2 already needed). The write below
   is read-modify-write of the whole file, so two sink writes racing would
   drop each other's key; the lease serialises THIS writer's calls across
   workers. The owner's Credentials-tab inject (`routers/credentials.py`) is a
   whole-file overwrite that does not take the lease and keeps its existing
   last-writer-wins contract — a documented residual, not closed here;
5. read `.env` — only a file the agent proves absent counts as empty; one
   it could not hand back as text is `env_unreadable` (409) and left as it
   is — set ONE line through `agent_env_patch.set_keys` (the #2023
   quoting the agent's reader reverses, in place, duplicates collapsed, every
   other byte kept), refuse a result over `ENV_MAX_BYTES` (`env_too_large`,
   422 — the agent's reader ignores a file over its own 1 MiB cap, so a file
   this sink grew past that would silently drop EVERY credential), inject it
   back (`agent_unreachable`, 503, on either leg);
6. audit `credentials` / `chat_provide` — the NAME, the ask id, the file —
   and drop the requirements report cache (ent#127, so the checklist shows
   the variable set on its next read).

The caller answers the ask afterwards, by name, through the ask sink.

**A destination (trinity-enterprise#1109).** A credential ask may say the
value is for an agent on ANOTHER Trinity (`context.credential_destination`,
`services/credential_destination.py`). Then steps 3-5 are replaced by
`_deliver_remote`: the outbound A2A kill switch and the admin's outbound
endpoint registry are re-checked first (`destination_outbound_disabled` /
`destination_not_approved`, 422 — nothing read, nothing sent), the asking
agent must be running (its `.env` is read, by NAME, for the key it holds to
that instance — `destination_key_missing` when it holds none,
`destination_key_invalid` when it cannot travel as a header value), the URL
is resolved AGAIN at delivery time OFF the loop (`a2a_client.validate_endpoint`)
and the connection pinned to the address it resolved to, the attempt is
audited BEFORE the request leaves (`credential_delivery_attempt`), and one
`POST {instance}/api/agents/{agent}/credentials/inject` with
`{mode: "merge", env: {NAME: value}}` is sent under that key through the A2A
client's capped reader under its total wall-clock deadline (redirects
refused, the error body never read). Nothing is written on this instance;
after a 2xx the staged value is removed — nothing rests here after delivery.
Each failure is a named plain retry (`destination_unreachable`,
`destination_unconfirmed`, `destination_key_refused`,
`destination_agent_missing`, `destination_refused`); a connect failure
unstages, a timeout after the request left or a 5xx keeps the value staged
and says "may or may not". The audit rows carry the destination's host and
agent — never the value, never the key.

**An `instance` destination (trinity-enterprise#1158)** names a registry entry
instead of a `key_env`. The asking agent is not read: after the switch, the
key is resolved at `_resolve_instance_key` — the entry, by its stored id, for
the asking agent, every delivery — and a moved, removed or emptied entry is a
named refusal before anything is sent. Its delivery writes exactly ONE audit
row (`credential_instance_delivery`, the outcome named, in a `finally` over
the whole path) in place of the two above, and a names-only log line before
the request leaves.

**The receiving side.** `merge_env_values` is the same read-patch-inject leaf
(steps 3-5) exposed to the owner inject route's `mode: "merge"`, so a remote
delivery lands as one line set in place, not a whole-file rewrite.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, Optional, Tuple

import httpx

from redis_breaker_util import SingleFlightLock, get_breaker_redis
from services import agent_env_patch, agent_env_read, credential_ask_policy, credential_requirements_service
from services import a2a_client, a2a_outbound, credential_destination, runtime_secret_scrub
from services.agent_auth import agent_httpx_client
from services.docker_service import get_agent_container, get_agent_status_from_container
from services.docker_utils import run_blocking
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

#: The longest value the field accepts. A certificate or a service-account
#: JSON blob fits; anything larger is not a credential a person pastes.
VALUE_MAX_BYTES = 32 * 1024
#: The largest `.env` this sink will write back. Under the agent reader's own
#: 1 MiB cap (`execution_env._ENV_FILE_MAX_BYTES`) by a wide margin.
ENV_MAX_BYTES = 256 * 1024
#: How long one write may hold the agent's lease. The two agent calls are
#: bounded by `AGENT_HTTP_TIMEOUT_SECONDS` each.
LOCK_TTL_SECONDS = 90
AGENT_HTTP_TIMEOUT_SECONDS = 30.0
#: One pinned request to another Trinity (trinity-enterprise#1109).
DESTINATION_HTTP_TIMEOUT_SECONDS = 30.0
#: The raise-time `key_env` check (trinity-enterprise#1158 §2): the whole
#: read — the Docker lookup and the agent's read endpoint — inside one budget.
#: Past it the check cannot tell, and the raise proceeds (delivery re-checks).
KEY_ENV_STATE_TIMEOUT_SECONDS = 5
#: The raise-time read of the asking agent's runtime: the Docker lookup
#: inside one budget. Past it the raise cannot tell and files the ask.
RUNTIME_READ_TIMEOUT_SECONDS = 5
AUDIT_ACTION = "chat_provide"
AUDIT_ACTION_DELIVERED = "credential_delivered"
#: Written BEFORE the request to another Trinity leaves (trinity-enterprise#1109).
AUDIT_ACTION_ATTEMPT = "credential_delivery_attempt"
#: The ONE row an `instance` destination's delivery writes, whatever its
#: outcome (trinity-enterprise#1158). The two rows above are `key_env` only.
AUDIT_ACTION_INSTANCE = "credential_instance_delivery"


class CredentialSinkError(Exception):
    """A named refusal. `status_code` / `code` / `message` are what the route
    answers with; `data` is what a client can act on (the agent's state). The
    message never carries the value — see the AST guard."""

    def __init__(self, status_code: int, code: str, message: str,
                 data: Optional[Dict[str, Any]] = None, *, may_have_written: bool = False):
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.data = data or {}
        # True only on the inject leg: the agent may have written the file
        # before failing, so the value stays staged in the scrub.
        self.may_have_written = may_have_written


def _agent_client(agent_name: str, timeout: float = AGENT_HTTP_TIMEOUT_SECONDS) -> httpx.AsyncClient:
    """Pre-authenticated client for `agent-{name}:8000`; a seam tests replace."""
    return agent_httpx_client(agent_name, timeout=timeout)


def _destination_client() -> httpx.AsyncClient:
    """The outbound client for another Trinity (trinity-enterprise#1109): the
    A2A transport — no redirects, no proxy env, explicit TLS — reached through
    the module object so one seam serves both; a seam tests replace."""
    return a2a_client._http_client(httpx.Timeout(DESTINATION_HTTP_TIMEOUT_SECONDS))


def _check_name(name: object, runtime: Optional[str] = None, *, ask_rule: bool = True) -> str:
    """``name`` held to the credential ask's rule, or with ``ask_rule=False``
    to the owner's own fill rule (`credential_name_problem`)."""
    if ask_rule:
        problem = credential_ask_policy.ask_name_problem(name, runtime=runtime)
        words = ("This ask names no environment variable the platform can set. "
                 + credential_ask_policy.refusal_message(problem))
    else:
        problem = credential_ask_policy.credential_name_problem(name)
        words = ("The platform cannot set this variable in the agent. "
                 + credential_ask_policy.fill_refusal_message(problem))
    if problem is not None:
        raise CredentialSinkError(422, "invalid_credential_name", words, {"reason": problem})
    assert isinstance(name, str)
    return name


def _check_value(value: object, *, scrub_floor: bool = True) -> None:
    """Refuse a value the file or the scrub cannot carry. Only the SHAPE is
    named back; the value itself is never part of the refusal. The scrub's
    identity floor applies to a value this sink stages; the owner route's
    merge (`merge_env_values`) stages nothing and sets any one-line value."""
    if not isinstance(value, str) or not value.strip():
        raise CredentialSinkError(422, "invalid_value", "Type the credential's value.")
    if scrub_floor and len(value) < runtime_secret_scrub._MIN_VALUE_LEN:
        raise CredentialSinkError(
            422, "invalid_value",
            f"A credential is at least {runtime_secret_scrub._MIN_VALUE_LEN} characters.")
    if len(value.encode("utf-8")) > VALUE_MAX_BYTES:
        raise CredentialSinkError(
            422, "invalid_value",
            f"A credential is at most {VALUE_MAX_BYTES // 1024} KiB.")
    if "\x00" in value or value.splitlines() != [value]:
        raise CredentialSinkError(
            422, "invalid_value",
            "A credential is one line: no line breaks and no NUL characters.")


def read_runtime(agent_name: str) -> Optional[str]:
    """The agent's runtime as the agent itself reads it: the container's
    `AGENT_RUNTIME`, else its `trinity.agent-runtime` label, else Claude.
    `ANY_RUNTIME` when what the container says is ambiguous (the two disagree,
    or either is not the shape Docker gives), and None when there is no
    container or it cannot be read. A blocking Docker call."""
    try:
        container = get_agent_container(agent_name)
        if container is None:
            return None
        labels = container.labels
        env = ((getattr(container, "attrs", None) or {}).get("Config") or {}).get("Env") or []
    except Exception:  # noqa: BLE001 — an unreadable container is "cannot tell", never a 500
        return None
    if not isinstance(labels, dict) or not isinstance(env, list):
        return credential_ask_policy.ANY_RUNTIME
    from_env = next((str(e).partition("=")[2] for e in env
                     if str(e).startswith("AGENT_RUNTIME=")), None)
    from_label = labels.get("trinity.agent-runtime")
    if from_env and from_label and (credential_ask_policy.runtime_family(from_env)
                                    != credential_ask_policy.runtime_family(from_label)):
        return credential_ask_policy.ANY_RUNTIME
    return from_env or from_label or "claude-code"


async def read_runtime_off_loop(agent_name: str) -> Optional[str]:
    """`read_runtime` for every async caller (the raise route, the queue-file
    poller, the answer): on the Docker executor, never on the event loop
    (#4674), within `RUNTIME_READ_TIMEOUT_SECONDS`; None when it cannot tell
    in time or the read fails. What None means is the caller's: the raise
    files the ask, the answer stores no name some runtime reserves."""
    try:
        return await asyncio.wait_for(run_blocking(read_runtime, agent_name),
                                      RUNTIME_READ_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 — "cannot tell", never a 500
        return None


def _running_state(agent_name: str) -> Optional[str]:
    """None when the agent is running, else the state to name (`missing` for
    no container at all)."""
    container = get_agent_container(agent_name)
    if container is None:
        return "missing"
    state = get_agent_status_from_container(container).status
    return None if state == "running" else (state or "unknown")


def _store_unavailable(what: str) -> CredentialSinkError:
    return CredentialSinkError(
        503, "scrub_unavailable",
        "The credential could not be protected right now; nothing was stored. Try again "
        "in a moment.",
        {"step": what})


def _agent_unreachable(what: str) -> CredentialSinkError:
    if what == "inject":
        return CredentialSinkError(
            503, "agent_unreachable",
            "The agent did not confirm it stored the credential, so it may or may not be in "
            "its file. Check the agent is running and send the value again.",
            {"step": what}, may_have_written=True)
    return CredentialSinkError(
        503, "agent_unreachable",
        "The agent's credential file could not be read, so nothing was stored. Check the "
        "agent is running and try again.",
        {"step": what})


def _env_unreadable(reason: str, *, old_image: bool = False) -> CredentialSinkError:
    if old_image:
        # #4483: the agent kept an image from before the upgrade, which cannot
        # say whether it has a credential file. The remedy is a restart.
        return CredentialSinkError(
            409, "env_unreadable",
            "This agent is running an older agent image that cannot confirm what is in its "
            "credential file, so nothing was stored. Ask the agent's owner or an admin to "
            "stop and start it in Trinity, then send the value again.",
            {"reason": reason})
    return CredentialSinkError(
        409, "env_unreadable",
        "The agent's credential file could not be read as text, so it was left exactly as "
        "it is and nothing was stored. Ask whoever runs the agent to check its .env file.",
        {"reason": reason})


async def _read_env(client: httpx.AsyncClient, agent_name: str) -> str:
    """The agent's `.env` as text, or "" ONLY when the agent proved there is no
    file. The write that follows replaces the whole file, so a file the agent
    did not hand back as text — non-UTF-8 bytes (`files_b64`), a read error,
    or an agent image too old to say "absent" (all three omit the path from
    `files`) — is refused, never treated as empty: an empty read here would
    delete every other credential on the agent."""
    try:
        response = await client.get(
            f"http://agent-{agent_name}:8000/api/credentials/read", params={"paths": ".env"},
        )
    except httpx.RequestError:
        raise _agent_unreachable("read") from None
    if response.status_code != 200:
        raise _agent_unreachable("read")
    try:
        body = response.json()
        state, content = agent_env_read.classify_env_read(body)
    except ValueError:
        raise _agent_unreachable("read") from None
    if state in (agent_env_read.TEXT, agent_env_read.ABSENT):
        return content
    # "not_utf8" / "unconfirmed", as before
    raise _env_unreadable(state, old_image=(
        state == agent_env_read.UNCONFIRMED and agent_env_read.image_predates_missing(body)))


async def _inject_env(client: httpx.AsyncClient, agent_name: str, env_text: str) -> None:
    try:
        response = await client.post(
            f"http://agent-{agent_name}:8000/api/credentials/inject",
            json={"files": {".env": env_text}},
        )
    except httpx.RequestError:
        raise _agent_unreachable("inject") from None
    if response.status_code != 200:
        raise _agent_unreachable("inject")


async def set_env_value(
    agent_name: str,
    name: str,
    value: str,
    *,
    actor_email: str,
    ask_id: str,
    actor_ip: Optional[str] = None,
    endpoint: Optional[str] = None,
    request_id: Optional[str] = None,
    destination: Optional[Dict[str, str]] = None,
    ask_rule: bool = False,
) -> None:
    """Set ``name`` to ``value`` in ``agent_name``'s `.env`, as the person
    ``actor_email`` answering ask ``ask_id``. Raises `CredentialSinkError`;
    returns nothing — the caller answers the ask by name.

    ``ask_rule=True`` for the answer to an agent's credential ask: the name is
    held to the ask rule (`credential_ask_policy.ask_name_problem`), with the
    agent's runtime read before the write. Without it, the call is the
    edition's assistant panel's credential card (the platform's assistant
    proposes the name; a person who manages the agent, whom the panel checks
    first, types the value), held to the rule that card has always had
    (`credential_name_problem`), and the runtime is not read. Every
    call in this tree passes ``ask_rule=True`` (pinned by test).

    With a ``destination`` (trinity-enterprise#1109, #1158) the value is
    delivered to that agent on that instance instead — under the key stored on
    the registered entry for an ``instance`` destination, or the key
    ``agent_name`` holds under ``key_env`` for the older shape; this instance
    keeps nothing."""
    name = _check_name(name, ask_rule=ask_rule)
    _check_value(value)

    # 2. the scrub, first and fail-closed
    try:
        staged_here = runtime_secret_scrub.stage_secret(agent_name, value)
    except runtime_secret_scrub.StagingUnavailable:
        logger.warning("[CredentialSink] %s for agent %s not stored: scrub store unavailable "
                       "(ask %s)", name, agent_name, ask_id)
        raise _store_unavailable("stage") from None

    async def _audit(action: str, extra: Dict[str, Any]) -> None:
        """One `credentials` audit row — names only — best-effort like every
        other audit write: the delivery stands whether or not the row does."""
        try:
            await platform_audit_service.log(
                event_type=AuditEventType.CREDENTIALS,
                event_action=action,
                source="api",
                actor_email=actor_email,
                actor_ip=actor_ip,
                target_type="agent",
                target_id=agent_name,
                endpoint=endpoint,
                request_id=request_id,
                details={"name": name, "ask_id": ask_id, **extra},
            )
        except Exception:  # noqa: BLE001
            logger.warning("[CredentialSink] audit row %s skipped for %s through ask %s",
                           action, name, ask_id, exc_info=True)

    try:
        if destination is not None:
            await _deliver_remote(agent_name, destination, name, value, audit=_audit,
                                  ask_id=ask_id)
        else:
            await _deliver(agent_name, {name: value}, ask_rule=ask_rule)
    except CredentialSinkError as e:
        # A refusal that left the agent's file untouched takes back what this
        # call staged, so "nothing was stored" is true of the scrub as well. The
        # inject leg keeps it: the agent may have written before failing.
        if staged_here and not e.may_have_written:
            if not runtime_secret_scrub.unstage_secret(value):
                logger.warning("[CredentialSink] %s for agent %s refused (%s); the staged value "
                               "could not be removed and expires with the scrub TTL (ask %s)",
                               name, agent_name, e.code, ask_id)
        raise

    if destination is not None:
        # Delivered elsewhere: nothing of the value rests on this instance, so
        # the staging that protected the hand-over is taken back too. (A
        # staging someone else holds stays theirs.)
        if staged_here and not runtime_secret_scrub.unstage_secret(value):
            logger.warning("[CredentialSink] %s delivered for ask %s; the staged value could not "
                           "be removed and expires with the scrub TTL", name, ask_id)
        if "instance" in destination:
            return  # its one audit row is already written (`_deliver_remote`)
        view = credential_destination.public_view(destination) or {}
        logger.info("[CredentialSink] %s delivered to agent %s on %s through ask %s (asked by %s)",
                    name, view.get("agent_name"), view.get("host"), ask_id, agent_name)
        await _audit(AUDIT_ACTION_DELIVERED,
                     {"destination": {"host": view.get("host"),
                                      "agent_name": view.get("agent_name")}})
        return

    # 6. the record — names only — and the checklist cache
    logger.info("[CredentialSink] %s set on agent %s through ask %s", name, agent_name, ask_id)
    try:
        await platform_audit_service.log(
            event_type=AuditEventType.CREDENTIALS,
            event_action=AUDIT_ACTION,
            source="api",
            actor_email=actor_email,
            actor_ip=actor_ip,
            target_type="agent",
            target_id=agent_name,
            endpoint=endpoint,
            request_id=request_id,
            details={"name": name, "ask_id": ask_id, "files": [".env"]},
        )
    except Exception:  # noqa: BLE001 — the write stands; audit is best-effort like every other
        logger.warning("[CredentialSink] audit row skipped for %s on agent %s", name, agent_name,
                       exc_info=True)
    try:
        credential_requirements_service.invalidate_report_cache(agent_name)
    except Exception:  # noqa: BLE001
        logger.warning("[CredentialSink] report cache not invalidated for agent %s", agent_name,
                       exc_info=True)


async def merge_env_values(agent_name: str, values: Dict[str, str]) -> None:
    """Set every ``values`` line in ``agent_name``'s `.env` in place
    (trinity-enterprise#1109): the owner inject route's `mode: "merge"`. The
    same leaf as the sink's local write — the agent running, the lease, read,
    `set_keys`, inject — so a remote delivery never rewrites the whole file.
    Names and values are checked first; the caller audits."""
    checked: Dict[str, str] = {}
    for key, item in values.items():
        checked[_check_name(key)] = item
        _check_value(item, scrub_floor=False)
    if not checked:
        raise CredentialSinkError(422, "invalid_value", "Name at least one variable to set.")
    try:
        await _deliver(agent_name, checked, ask_rule=True)
    except CredentialSinkError as e:
        if e.code != "env_too_large":
            raise
        # On this route a 422 is a name this Trinity will not set, and the
        # sending Trinity reads only the status. A file with no room is not
        # that: nothing was written and room can be made, so it is a 409, which
        # the sending side shows as nothing stored, send again.
        raise CredentialSinkError(409, e.code, e.message, dict(e.data)) from None


async def _deliver(agent_name: str, values: Dict[str, str], *, ask_rule: bool) -> None:
    """Steps 3-5: the agent running, the lease, read-patch-inject. Every
    `CredentialSinkError` before the inject leaves the agent's file untouched.
    ``ask_rule``: the names answer a credential ask (the runtime check below
    runs); else they are the owner's own fill."""
    # 3. the agent must be running
    state = _running_state(agent_name)
    if state is not None:
        raise CredentialSinkError(
            409, "agent_not_running",
            f"The agent is not running (it is {state}), so nothing was stored; start it and "
            "send the credential again.",
            {"status": state})
    # 3b. a name some runtime reads as its own model credential: read this
    # agent's runtime (off the loop, within its limit) and refuse it when it
    # is this one's. A runtime that cannot be read in time stores no such
    # name, and says so as a retry: the next read may succeed. A name no
    # runtime reserves never waits on the read.
    runtime_scoped = [
        key for key in values
        if credential_ask_policy.ask_name_problem(key) is None
        and credential_ask_policy.ask_name_problem(
            key, runtime=credential_ask_policy.ANY_RUNTIME) is not None] if ask_rule else []
    if runtime_scoped:
        runtime = await read_runtime_off_loop(agent_name)
        if runtime is None:
            # 409, not 503: nothing was written. The inject route's merge
            # answers 5xx only for "may or may not", and that is how the
            # sending Trinity, which reads only the status, reads it.
            raise CredentialSinkError(
                409, "runtime_unreadable",
                "The platform could not read which runtime the agent runs, so nothing was "
                "stored; send the credential again in a minute.")
        for key in runtime_scoped:
            _check_name(key, runtime)

    # 4. one writer per agent
    lock = SingleFlightLock(f"credential_sink:lock:{agent_name}", LOCK_TTL_SECONDS,
                            client=get_breaker_redis())
    if not lock.acquire():
        raise CredentialSinkError(
            409, "env_busy",
            "Another credential is being stored on this agent right now, so nothing was "
            "stored. Send it again in a moment.")
    if not lock.held:
        # fail-open is the lock's default; this writer fails CLOSED — the same
        # store the scrub needed a moment ago, so it is the same outage.
        raise _store_unavailable("lock")
    try:
        async with _agent_client(agent_name) as client:
            env_text = await _read_env(client, agent_name)
            try:
                patched = agent_env_patch.set_keys(env_text, values)
            except ValueError:
                # belt: `_check_value` already refused every shape the writer refuses
                raise CredentialSinkError(422, "invalid_value",
                                          "A credential is one line; nothing was stored.") from None
            if len(patched.encode("utf-8")) > ENV_MAX_BYTES:
                raise CredentialSinkError(
                    422, "env_too_large",
                    f"The agent's credential file would exceed {ENV_MAX_BYTES // 1024} KiB; "
                    "nothing was stored.")
            await _inject_env(client, agent_name, patched)
    finally:
        lock.release_if_owned()


def _destination_failure(code: str, message: str, data: Optional[Dict[str, Any]] = None, *,
                         status_code: int = 409, may_have_written: bool = False) -> CredentialSinkError:
    return CredentialSinkError(status_code, code, message, data, may_have_written=may_have_written)


def classify_key(env_text: str, key_env: str) -> Tuple[str, Optional[str]]:
    """What ``env_text`` holds under ``key_env`` as a key to another Trinity —
    the ONE decision delivery (`_read_key_by_name`) and the raise-time check
    (`key_env_state`) share, so the two cannot drift (trinity-enterprise#1158
    §2). The last occurrence wins, as the agent's own reader sees it. Nothing
    (absent or empty) → ``("missing", None)``; a value that cannot travel as a
    header — whitespace-only, whitespace, control or non-ASCII characters —
    → ``("invalid", None)``; else ``("ok", key)``."""
    found = agent_env_patch.values_of(env_text, key_env)
    key = found[-1] if found else ""
    if not key:
        return "missing", None
    if not key.strip() or not a2a_outbound._HEADER_SAFE_CREDENTIAL.match(key):
        return "invalid", None
    return "ok", key


async def key_env_state(agent_name: str, key_env: str) -> Optional[str]:
    """``"ok"`` / ``"missing"`` / ``"invalid"`` for the key ``agent_name``
    holds under ``key_env`` (`classify_key`), or None when this cannot tell —
    the agent is not running, its file is unreadable, its server failed, or
    the read ran past `KEY_ENV_STATE_TIMEOUT_SECONDS`. The raise-time check
    (trinity-enterprise#1158 §2): None lets the ask through and delivery stays
    the authoritative check (T2). Only the label leaves this function, never
    the key or the file's text. The Docker lookup is a blocking SDK call, so
    it runs off the event loop."""
    async def _read() -> Optional[str]:
        if await asyncio.to_thread(_running_state, agent_name) is not None:
            return None
        async with _agent_client(agent_name, timeout=KEY_ENV_STATE_TIMEOUT_SECONDS) as client:
            env_text = await _read_env(client, agent_name)
        return classify_key(env_text, key_env)[0]

    try:
        return await asyncio.wait_for(_read(), KEY_ENV_STATE_TIMEOUT_SECONDS)
    except (asyncio.TimeoutError, CredentialSinkError, httpx.HTTPError):
        return None
    except Exception:
        logger.warning("credential key check: could not read agent=%s; delivery will check",
                       agent_name)
        return None


async def _check_key_env(agent_name: str, key_env: str) -> None:
    """The older destination form's `key_env`, held at Send to the credential
    ask's rule with the asking agent's runtime: a variable the platform sets,
    or that the agent's runtime or a program the platform runs reads for its
    own account, never carries the agent's key to another Trinity. The
    runtime is read (off the loop, within its limit) only for a name some
    runtime reserves; one that cannot be read sends no such name. Before the
    agent's file is read, so nothing is read, sent or kept. Like
    `_read_key_by_name`, the refusal never names the variable."""
    problem = credential_ask_policy.ask_name_problem(key_env)
    if problem is None and credential_ask_policy.ask_name_problem(
            key_env, runtime=credential_ask_policy.ANY_RUNTIME) is not None:
        runtime = await read_runtime_off_loop(agent_name)
        if runtime is None:
            raise CredentialSinkError(
                409, "runtime_unreadable",
                "The platform could not read which runtime the agent that asked runs, so "
                "nothing was sent or stored; send the credential again in a minute.")
        problem = credential_ask_policy.ask_name_problem(key_env, runtime=runtime)
    if problem is not None:
        raise _destination_failure(
            "destination_key_env_invalid",
            "The variable the agent that asked named for its key to that Trinity cannot carry "
            "one (the platform sets it, or the platform or a program it runs reads it for its "
            "own account), so nothing was sent or stored. Sending again won't change that; "
            "dismiss this ask, and the agent can ask again with a key of its own.",
            {"reason": problem}, status_code=422)


async def _read_key_by_name(agent_name: str, key_env: str) -> str:
    """The key ``agent_name`` holds under ``key_env`` in its own `.env`, read
    through its own read endpoint. Absent → `destination_key_missing`; one
    that cannot travel as a header value (whitespace, control or non-ASCII
    characters — h11 would refuse it by ECHOING it, the ent#109 class) →
    `destination_key_invalid`. The key's variable NAME is never in the
    refusal: it describes the asking agent's environment, and the person is
    told what to do, not what it is called."""
    state = _running_state(agent_name)
    if state is not None:
        raise CredentialSinkError(
            409, "agent_not_running",
            f"The agent that asked is not running (it is {state}), so nothing was stored; "
            "start it and send the credential again.",
            {"status": state})
    async with _agent_client(agent_name) as client:
        env_text = await _read_env(client, agent_name)
    label, key = classify_key(env_text, key_env)
    if label == "missing":
        raise _destination_failure(
            "destination_key_missing",
            "The agent that asked does not hold a key to that Trinity yet, so nothing was "
            "stored. Once it has one, send the credential again.")
    if label == "invalid":
        raise _destination_failure(
            "destination_key_invalid",
            "The key the agent that asked holds for that Trinity cannot be sent as it is "
            "(it contains whitespace, control or non-ASCII characters), so nothing was stored. "
            "Once the key is fixed, send the credential again.")
    return key


def _not_deliverable(exc: credential_destination.DestinationProblem) -> CredentialSinkError:
    """The switch or the registry refused at delivery time: a 422 by the same
    name the raise would have used, nothing stored."""
    return CredentialSinkError(
        422, exc.code,
        ("Outbound A2A is switched off on this Trinity, so the credential was not sent and "
         "nothing was stored. An admin can allow it under "
         f"{credential_destination.REGISTRY_LOCATION}; then send the value again.")
        if exc.code == "destination_outbound_disabled" else
        ("That Trinity is not one an admin has approved for the agent that asked, so the "
         "credential was not sent and nothing was stored. An admin registers it under "
         f"{credential_destination.REGISTRY_LOCATION}; then send the value again."),
        {"reason": exc.reason})


def _instance_refusal(problem: credential_destination.DestinationProblem) -> CredentialSinkError:
    """A refusal at the resolve point, in the person's words: nothing was sent."""
    if problem.code == "destination_not_approved" and problem.reason == "instance_moved":
        message = ("That Trinity's registered address has changed since the agent asked, so the "
                   "credential was not sent and nothing was stored. Ask the agent to request the "
                   "credential again, so you can see where it would go.")
    elif problem.code == "destination_not_approved":
        return _not_deliverable(problem)
    elif problem.code == "destination_instance_no_credential":
        message = ("This Trinity holds no key it can present to that Trinity, so the credential "
                   "was not sent and nothing was stored. An admin stores that Trinity's key on its "
                   f"entry under {credential_destination.REGISTRY_LOCATION}; then send the value "
                   "again.")
    else:  # destination_key_invalid
        message = ("The key registered for that Trinity cannot be sent as it is (it contains "
                   "whitespace, control or non-ASCII characters), so nothing was stored. An admin "
                   "fixes the key on its entry under "
                   f"{credential_destination.REGISTRY_LOCATION}; then send the value again.")
    return CredentialSinkError(422, problem.code, message, {"reason": problem.reason})


def _resolve_instance_key(agent_name: str, destination: Dict[str, str]):
    """THE resolve point of an `instance` destination (trinity-enterprise#1158):
    the key stored on the registry entry, as ``(key, endpoint_id, endpoint_name)``,
    read now — never cached, so a rotation applies to the next delivery and a
    removed or emptied entry refuses it. Through `a2a_outbound.resolve_endpoint`
    for the ASKING agent and the STORED id: the call an A2A call makes, so the
    reach is that of calling the endpoint. Refusals, in this order, by the
    names the raise uses (`credential_destination.entry_problem`): unknown or
    out of reach, moved to another origin since the ask, no bearer key,
    a payment token, a key that cannot travel as a header value."""
    # ent#1200 grant seam: a per-agent grant on the entry is checked here.
    ep = a2a_outbound.resolve_endpoint(agent_name, destination["endpoint_id"])
    if ep is None:
        raise _instance_refusal(credential_destination.entry_problem(None)) from None
    try:
        moved = credential_destination.origin_of(ep.url) != destination["instance_url"]
    except credential_destination.DestinationProblem:
        raise _instance_refusal(credential_destination.entry_problem(None)) from None
    if moved:
        raise _instance_refusal(credential_destination.DestinationProblem(
            "destination_not_approved", "instance_moved", "moved"))
    problem = credential_destination.entry_problem(credential_destination.entry_metadata(ep))
    if problem is not None:
        raise _instance_refusal(problem)
    if not a2a_outbound._HEADER_SAFE_CREDENTIAL.match(ep.credential):
        raise _instance_refusal(credential_destination.DestinationProblem(
            "destination_key_invalid", "not_header_safe", "not header-safe"))
    return ep.credential, ep.id, ep.name


async def _deliver_remote(agent_name: str, destination: Dict[str, str], name: str,
                          value: str, *, audit, ask_id: str = "") -> None:
    """One merge inject on the destination instance. Every
    `CredentialSinkError` raised before the request leaves says nothing was
    stored, and means it.

    `key_env` (trinity-enterprise#1109): under the key the asking agent holds
    by that name; the attempt is audited before the request leaves and the
    delivery after it (`set_env_value`).

    `instance` (trinity-enterprise#1158): under the key stored on the
    registry entry (`_resolve_instance_key`); the asking agent is not read.
    Exactly ONE `credential_instance_delivery` row is written, in a `finally`
    over the whole path, naming the outcome — delivered or the refusal's code
    — and never a value or a key. A names-only log line marks the send.
    """
    if "instance" not in destination:
        await _deliver_remote_once(agent_name, destination, name, value, audit=audit,
                                   ask_id=ask_id)
        return
    view = credential_destination.public_view(destination) or {}
    entry = {"instance": destination["instance"], "endpoint_id": destination["endpoint_id"]}
    outcome, may_have_written = "error", True
    try:
        await _deliver_remote_once(agent_name, destination, name, value, audit=None,
                                   ask_id=ask_id, entry=entry)
        outcome = "delivered"
    except CredentialSinkError as exc:
        outcome, may_have_written = exc.code, exc.may_have_written
        raise
    finally:
        await audit(AUDIT_ACTION_INSTANCE, {
            **entry,
            "destination": {"host": view.get("host"), "agent_name": view.get("agent_name")},
            "outcome": outcome,
            "may_have_written": may_have_written,
        })


async def _deliver_remote_once(agent_name: str, destination: Dict[str, str], name: str,
                               value: str, *, audit, ask_id: str,
                               entry: Optional[Dict[str, str]] = None) -> None:
    """Order: the outbound A2A switch and the admin's registry (both re-read
    now — an admin may have flipped or removed either since the ask was
    raised; for an `instance` destination the registry check IS the resolve
    point, by the stored id), the key, the URL resolved OFF the loop
    (`a2a_client.validate_endpoint`), then ONE pinned request through the A2A
    client's capped reader under its total wall-clock deadline — the error
    body is never read, a redirect is a failure, the body ceiling is the
    client's own."""
    instance_url = destination["instance_url"]
    if entry is not None:
        try:
            credential_destination.check_switch()
        except credential_destination.DestinationProblem as exc:
            raise _not_deliverable(exc) from None
        key, entry["endpoint_id"], entry["instance"] = _resolve_instance_key(agent_name, destination)
    else:
        try:
            credential_destination.check_deliverable(agent_name, instance_url)
        except credential_destination.DestinationProblem as exc:
            raise _not_deliverable(exc) from None
        await _check_key_env(agent_name, destination["key_env"])
        key = await _read_key_by_name(agent_name, destination["key_env"])
    try:
        validated = await a2a_client.validate_endpoint(instance_url)
    except a2a_client.A2ACallError as exc:
        raise CredentialSinkError(
            422, "destination_url_invalid",
            "That Trinity's address no longer passes the platform's checks, so nothing was "
            "stored. Ask the agent to request the credential again.",
            {"reason": exc.reason}) from None
    target_agent = destination["agent_name"]
    route = f"{validated.url.rstrip('/')}/api/agents/{target_agent}/credentials/inject"
    pinned = a2a_client._pinned_url(route, validated.addresses[0])
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    # Built outside the call, so the value sits in a dict and nowhere else
    # (the AST guard reads every call the name `value` is an argument of).
    body = {"mode": "merge", "env": {name: value}}
    content = json.dumps(body).encode("utf-8")
    view = credential_destination.public_view(destination) or {}
    host = view.get("host")
    if audit is not None:
        # The attempt is recorded BEFORE the request leaves: a destination that
        # stores the value and then answers 503 (its own "may or may not") must
        # leave a trace here either way.
        await audit(AUDIT_ACTION_ATTEMPT, {"destination": {"host": host,
                                                           "agent_name": view.get("agent_name")}})
    else:
        # The instance path's one row is written after the outcome is known;
        # a process killed mid-request leaves this line as the trace.
        logger.info("[CredentialSink] sending %s to agent %s on %s through ask %s (asked by %s)",
                    name, target_agent, host, ask_id, agent_name)
    try:
        async with _destination_client() as client:
            await a2a_client._with_deadline(a2a_client._read_capped(
                client, "POST", pinned,
                sni=validated.hostname,
                host_header=a2a_client._host_header(validated),
                max_bytes=a2a_client.A2A_ERROR_BODY_MAX_BYTES,
                headers=headers,
                content=content,
                error_prefix="inject",
                secret=key,
            ))
    except a2a_client.A2ACallError as exc:
        raise _remote_failure(exc, host, target_agent, registered_key=entry is not None) from None


def _remote_failure(exc: "a2a_client.A2ACallError", host: Optional[str],
                    target_agent: str, *, registered_key: bool = False) -> CredentialSinkError:
    """The A2A client's named transport outcome → the person's named retry.
    `exc.message` is never forwarded: it is built from a peer-controlled
    string, and the person needs the host and what to do, not the wire."""
    reason = exc.reason
    status = getattr(exc, "remote_status", None)
    if reason == "inject_unreachable":
        return _destination_failure(
            "destination_unreachable",
            f"The Trinity at {host} could not be reached, so nothing was stored. "
            "Check it is up and send the credential again.",
            {"reason": reason}, status_code=503)
    if reason == "timeout":
        return _destination_failure(
            "destination_unreachable",
            f"The Trinity at {host} did not answer in time, so the credential may "
            "or may not have been stored there. Check the agent there and send it again if "
            "it is missing.",
            {"may_have_written": True, "reason": reason}, status_code=503, may_have_written=True)
    if reason == "inject_http_error" and status in (401, 403):
        whose = ("the key registered for that Trinity" if registered_key
                 else "the key the agent that asked holds for it")
        return _destination_failure(
            "destination_key_refused",
            f"The Trinity at {host} refused {whose}, so nothing was stored. Once the key "
            "is fixed, send the credential again.",
            {"status": status})
    if reason == "inject_http_error" and status == 404:
        return _destination_failure(
            "destination_agent_missing",
            f"The Trinity at {host} reports no agent named {target_agent} that this "
            "key can reach, so nothing was stored. Once the agent exists there, send the "
            "credential again.",
            {"status": status})
    if reason == "inject_http_error" and status == 422:
        # The receiving inject route's 422 is a name it will not set (its own
        # agent's runtime reads it as the model key, for one): sending the
        # same name again cannot change that, so the person is not told to.
        return _destination_failure(
            "destination_name_refused",
            f"The Trinity at {host} will not set this variable for the agent {target_agent} "
            "there (HTTP 422), so nothing was stored. Sending it again won't change that. "
            "Dismiss this ask to tell the agent; the agent's owner there sets the variable "
            "in its Settings › Credentials.",
            {"status": status}, status_code=422)
    if reason == "inject_http_error" and status is not None and status >= 500:
        # The receiving inject route answers 503 for exactly "the agent did
        # not confirm it stored the credential, so it may or may not be in
        # its file" — a 5xx is that sentence, not a refusal.
        return _destination_failure(
            "destination_unconfirmed",
            f"The Trinity at {host} did not confirm it stored the credential (HTTP {status}), "
            "so it may or may not be in the agent's file there. Check the agent there and "
            "send it again if it is missing.",
            {"status": status, "may_have_written": True}, status_code=503, may_have_written=True)
    if reason in ("inject_encoding", "inject_too_large"):
        # An answer arrived that the capped reader would not take; what it said
        # is unknown, so the value is treated as possibly stored.
        return _destination_failure(
            "destination_unconfirmed",
            f"The Trinity at {host} answered in a form this platform does not read, so the "
            "credential may or may not have been stored there. Check the agent there and "
            "send it again if it is missing.",
            {"reason": reason, "may_have_written": True}, status_code=503, may_have_written=True)
    data: Dict[str, Any] = {"reason": reason}
    if status is not None:
        data["status"] = status
    said = f"HTTP {status}" if status is not None else reason.replace("inject_", "")
    return _destination_failure(
        "destination_refused",
        f"The Trinity at {host} did not accept the credential ({said}), so "
        "nothing was stored there. Check the agent there is running and send it again.",
        data)
