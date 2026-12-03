"""Read a timed-out turn's transcript back from the agent (#2887).

When the backend's own HTTP read timeout fires, the agent is usually still
tearing the turn down: it kills the process, drains the readers, and only then
has the body that carries the transcript, the cost and the session id. That body
goes to a socket the backend has already closed, so the FAILED row the backend
wrote said that the turn timed out and nothing about what it had been doing.

The agent keeps every terminal it produces for a while (#2944,
``GET /api/executions/{id}/result``). After its own timeout terminal the backend
asks for that record and fills the row's EMPTY evidence columns from it:
transcript, tool-call summary, session id, cost and context.

What this is not:

* **Not a terminal write.** The status, the error and the timestamps stay as the
  timeout wrote them (``db.backfill_failed_execution_evidence`` writes only NULL
  columns of a row that is still ``failed``). A retained record that says
  ``success`` or ``cancelled`` is read for its evidence only.
* **Not on the turn's clock.** It runs after the terminal is written and the
  caller has its answer, so no timeout, slot or wait budget moves.
* **Not guaranteed.** An agent image without the route, an agent that cannot be
  reached, or a backend restart inside the window leaves the row as it was.
* **Not an earlier attempt's record.** A retry (the #678 reader-race retry, a
  SUB-003 switch) reuses the execution id, and the agent still holds the record
  of the attempt before it. A record retained before the timed-out attempt
  started is that older attempt's: it is read as "not yet", and the poll goes on
  until the timed-out attempt's own record replaces it.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Optional, Set

logger = logging.getLogger(__name__)

#: How long the agent may take to finish tearing the turn down. Its own bound
#: is the outer net at its timeout + 60 s plus the kill grace; the backend
#: timed out 10 s after the same deadline, so 150 s covers it with room.
SALVAGE_WINDOW_S = 150.0
SALVAGE_POLL_S = 5.0

#: Strong references to the running salvages (asyncio holds weak ones).
_PENDING: Set[asyncio.Task] = set()


def schedule(agent_name: str, execution_id: Optional[str], *,
             attempt_started_at: Optional[datetime] = None) -> Optional[asyncio.Task]:
    """Start a salvage for ``execution_id`` in the background. Never raises;
    returns the task, or None when there is nothing to do or no running loop.

    ``attempt_started_at`` is when the attempt that timed out was dispatched
    (naive values are UTC, as ``_AttemptState.start_time`` is). A record the
    agent retained before it belongs to an earlier attempt and is not used."""
    if not agent_name or not execution_id:
        return None
    try:
        task = asyncio.get_running_loop().create_task(
            salvage(agent_name, execution_id, attempt_started_at=attempt_started_at),
            name=f"timeout-salvage-{execution_id}",
        )
    except Exception:  # noqa: BLE001 — a salvage never fails a terminal
        logger.debug("[#2887] could not schedule a salvage for %s", execution_id, exc_info=True)
        return None
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)
    return task


async def salvage(agent_name: str, execution_id: str, *,
                  attempt_started_at: Optional[datetime] = None) -> str:
    """Poll the agent for the retained terminal of ``execution_id`` and fill the
    FAILED row from it. Returns ``"filled" | "nothing" | "old_image" |
    "gave_up" | "error"``. Never raises."""
    try:
        return await _salvage(agent_name, execution_id, attempt_started_at)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — best-effort by contract
        logger.warning("[#2887] salvage for %s on %s failed", execution_id, agent_name,
                       exc_info=True)
        return "error"


def _is_an_earlier_attempts(record: dict, attempt_started_at: Optional[datetime]) -> bool:
    """Whether the agent retained ``record`` before the timed-out attempt was
    dispatched. A record with no readable time cannot be shown to be this
    attempt's, so it counts as earlier: a bare row is better than a wrong one."""
    if attempt_started_at is None:
        return False
    from services import cleanup_service

    retained_at = cleanup_service._retained_at(record)
    if retained_at is None:
        return True
    if retained_at.tzinfo is None:
        retained_at = retained_at.replace(tzinfo=timezone.utc)
    started = attempt_started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return retained_at < started


async def _salvage(agent_name: str, execution_id: str,
                   attempt_started_at: Optional[datetime] = None) -> str:
    from services import cleanup_service
    from services.agent_client import get_agent_client

    client = get_agent_client(agent_name)

    async def _get(path: str):
        return await client.get(path, timeout=cleanup_service._RETAINED_FETCH_TIMEOUT)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + SALVAGE_WINDOW_S
    while True:
        kind, record = await cleanup_service._fetch_retained_result(
            _get, agent_name, execution_id)
        if kind == "found" and _is_an_earlier_attempts(record, attempt_started_at):
            # The attempt before this one, still held under the same id.
            kind = "none"
        if kind == "found":
            filled = await asyncio.to_thread(_fill_row, execution_id, record)
            logger.info(
                "[#2887] timed-out execution %s on %s: %s",
                execution_id, agent_name,
                "evidence recovered from the agent's record" if filled
                else "the agent's record added nothing to the row",
            )
            return "filled" if filled else "nothing"
        if kind == "old_image":
            # No such route on this agent's image: asking again cannot help.
            return "old_image"
        # "none" (not retained yet, or only an earlier attempt's record) or
        # "error" (could not be asked): the agent may still be tearing the turn
        # down.
        if loop.time() + SALVAGE_POLL_S > deadline:
            return "gave_up"
        await asyncio.sleep(SALVAGE_POLL_S)


def _fill_row(execution_id: str, record: dict) -> bool:
    """Write the retained record's evidence onto the row's empty columns.
    Blocking; called in a thread."""
    from database import db
    from services.execution_classification import _compute_context_used
    from services.model_context import DEFAULT_CONTEXT_WINDOW
    from services.runtime_secret_scrub import get_staged_values, scrub_obj
    from services.tool_call_summary import extract_tool_calls
    from utils.credential_sanitizer import sanitize_dict, sanitize_execution_log

    metadata = record.get("metadata")
    metadata = sanitize_dict(metadata) if isinstance(metadata, dict) else {}

    log = record.get("execution_log")
    log_json = None
    tool_calls_json = None
    if isinstance(log, list) and log:
        # The same two passes the inline FAILED write applies (ent#279, #1853):
        # identity scrub of this request's staged secrets, then the pattern pass.
        staged = get_staged_values()
        if staged:
            log = scrub_obj(staged, log)
        log_json = sanitize_execution_log(json.dumps(log))
        calls = extract_tool_calls(log)
        tool_calls_json = sanitize_execution_log(json.dumps(calls)) if calls else None

    session_id = record.get("session_id") or metadata.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        session_id = None

    cost = metadata.get("cost_usd")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        cost = None
    context_used = _compute_context_used(metadata) if metadata else None
    context_max = (
        (metadata.get("context_window") or DEFAULT_CONTEXT_WINDOW)
        if context_used else None
    )

    return db.backfill_failed_execution_evidence(
        execution_id,
        execution_log=log_json,
        tool_calls=tool_calls_json,
        claude_session_id=session_id,
        cost=cost,
        context_used=context_used or None,
        context_max=context_max,
    )
