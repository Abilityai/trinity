"""Can this agent run a chat turn outside its own conversation?
(trinity-enterprise#1849)

``chat_conversation`` decides whose conversation a chat turn continues, and a
turn that is not the agent's own is sent with ``isolated_session``. An agent on
an older base image can accept that field and ignore it: the turn then runs in
the one conversation everyone shares. The agent does not say so, so the backend
asks what the agent's server accepts before such a turn, from the request
schema it publishes. The image's version label cannot tell the two apart.

==============================  ====================  =======================
``ChatRequest`` has             runtime               the turn
==============================  ====================  =======================
both fields                     any                   ``CHAT``
``isolated_session`` only       Claude Code,          ``CHAT`` (fresh there)
                                OpenCode
``isolated_session`` only       Gemini CLI, Codex,    ``TASK``: always fresh,
                                or cannot tell        nothing kept
no ``isolated_session``         any                   refused
could not be read               any                   refused
==============================  ====================  =======================

``TASK`` is no answer for an image without ``isolated_session`` (0.9.x): its
next chat turn continues the newest conversation on disk, a task's included.

Fail closed: no arm sends a turn to ``/api/chat`` unless the agent is known to
keep it apart. No answer is cached: an agent can be recreated on another image
between two turns, and a stale "yes" is the cross-person read.

This module serves older images only. It can go once no supported upgrade starts
from an image without ``resume_session_id`` on ``ChatRequest``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

import httpx

from services.agent_auth import agent_httpx_client
from services.credential_ask_policy import runtime_family
from services.execution_envelope import TaskExecutionErrorCode

logger = logging.getLogger(__name__)

CHAT = "chat"
TASK = "task"

# The whole read, connect retries included. Nothing is dispatched yet, and the
# sweep for a run with no session acts after 60 s.
SCHEMA_READ_TIMEOUT_SECONDS = 10.0
_CONNECT_ATTEMPTS = 3

# The runtimes that start fresh on ``isolated_session`` in every image that
# accepts the field.
_FRESH_WITH_THE_FIELD = frozenset({"claude", "opencode"})

IMAGE_OUTDATED_MESSAGE = (
    "This turn did not run. This agent is on an old base image that keeps one "
    "conversation for everyone who uses it. The agent's owner can fix this: update "
    "the base image, then stop and start the agent."
)
CHECK_FAILED_MESSAGE = (
    "This turn did not run. Trinity could not check whether this agent keeps each "
    "person's conversation apart. Try again in a moment."
)

# The two refusals by code. Fixed sentences that name no person and no agent,
# so a connector key is answered them too (``connector_service``).
REFUSAL_MESSAGES = {
    TaskExecutionErrorCode.AGENT_IMAGE_OUTDATED.value: IMAGE_OUTDATED_MESSAGE,
    TaskExecutionErrorCode.ISOLATION_CHECK_FAILED.value: CHECK_FAILED_MESSAGE,
}


class IsolationRefused(Exception):
    """The turn must not be sent: it could join another person's conversation."""

    def __init__(self, status_code: int, code: TaskExecutionErrorCode):
        self.status_code = status_code
        self.code = code
        self.message = REFUSAL_MESSAGES[code.value]
        super().__init__(self.message)


async def form_for(agent_name: str) -> str:
    """``CHAT`` or ``TASK`` for a turn outside the agent's own conversation.
    Raises ``IsolationRefused`` when neither keeps it apart."""
    fields = await _chat_request_fields(agent_name)
    if fields is None:
        raise IsolationRefused(502, TaskExecutionErrorCode.ISOLATION_CHECK_FAILED)
    if "isolated_session" not in fields:
        logger.warning(f"[chat] {agent_name} runs an image that cannot keep a turn apart; refused")
        raise IsolationRefused(409, TaskExecutionErrorCode.AGENT_IMAGE_OUTDATED)
    if "resume_session_id" in fields:
        return CHAT
    from services import credential_sink  # lazy: reaches Docker

    runtime = await credential_sink.read_runtime_off_loop(agent_name)
    # None is "could not read", which `runtime_family` would call Claude Code.
    if runtime is not None and runtime_family(runtime) in _FRESH_WITH_THE_FIELD:
        return CHAT
    logger.info(f"[chat] {agent_name} runs an older image; the turn is sent as a task")
    return TASK


async def _chat_request_fields(agent_name: str) -> Optional[frozenset]:
    """The fields the agent's ``/api/chat`` accepts, or None when that cannot
    be read."""
    try:
        return await asyncio.wait_for(_read_schema(agent_name), SCHEMA_READ_TIMEOUT_SECONDS)
    except Exception as e:  # noqa: BLE001 - fail closed: the caller refuses
        logger.warning(f"[chat] reading what {agent_name} accepts failed: {type(e).__name__}")
        return None


async def _read_schema(agent_name: str) -> frozenset:
    async with agent_httpx_client(agent_name, timeout=SCHEMA_READ_TIMEOUT_SECONDS) as client:
        for attempt in range(_CONNECT_ATTEMPTS):
            try:
                response = await client.get(f"http://agent-{agent_name}:8000/openapi.json")
                break
            except httpx.ConnectError:  # the container runs, its server is not up yet
                if attempt == _CONNECT_ATTEMPTS - 1:
                    raise
                await asyncio.sleep(2 ** attempt)
    response.raise_for_status()
    return frozenset(response.json()["components"]["schemas"]["ChatRequest"]["properties"])


def task_payload(chat_payload: dict) -> dict:
    """The same turn as a task: the fields only ``/api/chat`` reads are left
    out, so nothing asks the agent to continue or keep a conversation. The
    dispatch adds the timeout. A turn that names no model names none here: that
    is how a task of a Gemini CLI or Codex agent runs. The platform default is a
    Claude id, and it would reach one whose runtime could not be read."""
    chat_only = ("stream", "isolated_session", "resume_session_id")
    return {k: v for k, v in chat_payload.items() if k not in chat_only}


def chat_answer(task_answer: dict, *, model: Optional[str]) -> dict:
    """A task's answer in the shape of a chat's. A task sends no ``session``
    block and no short tool list; the numbers are the turn's own, as a current
    agent answers for a turn outside its own conversation."""
    from services.tool_call_summary import extract_tool_calls

    metadata = task_answer.get("metadata") or {}
    log = task_answer.get("execution_log") or []
    return {
        **{k: v for k, v in task_answer.items() if k != "status"},
        "execution_log": log,
        "metadata": metadata,
        "execution_log_simplified": extract_tool_calls(log) or [],
        "session": {
            "total_cost_usd": metadata.get("cost_usd") or 0.0,
            "context_tokens": metadata.get("input_tokens") or 0,
            "context_window": metadata.get("context_window"),
            "message_count": 2,  # this turn's message and its reply
            "model": model,
        },
    }
