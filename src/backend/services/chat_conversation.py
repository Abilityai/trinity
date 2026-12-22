"""Whose conversation a chat turn continues (trinity-enterprise#1837).

The plain chat route used to continue one model conversation per agent,
whoever called: the agent kept a single conversation id and the request never
said who the turn was for. This leaf is the one place that decides it, from the
execution row, for the push dispatch and the pull pilot alike.

* ``OWN``: the agent's own conversation. Only a turn that serves the owner or
  nobody at owner tier continues it: the line the agent's shared memory follows
  (``memory_subject.keeps_shared_auto_memory``), asked through
  ``task_execution_service.auto_memory_off_for_row`` and never restated here.
* ``PERSON``: the caller's own conversation, kept on their chat session. A
  direct turn of any other person with an account: the caller is that person
  (signed in, their own MCP key, a sign-in from an app), no agent made the
  call, and the row names them.
* ``FRESH``: a conversation of its own, never kept. Every other turn: a
  connector key (whoever holds it is unknown), a self-approved turn of a gated
  skill, a turn another agent hands over for someone other than the owner, a
  turn that names nobody.

Fail closed: a row that cannot be read or rated is ``FRESH``. A wrong "fresh"
costs one turn its earlier messages; a wrong "own" is the cross-person read.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

OWN = "own"
PERSON = "person"
FRESH = "fresh"

# The credentials a person holds themselves: a session (no scope), their own
# MCP key, a sign-in from an app. An allowlist, so a scope added later is not a
# person until someone says so here.
_PERSON_SCOPES = frozenset({None, "user", "oauth"})
_ABSENT = object()


def conversation_for(
    agent_name: str,
    execution_id: Optional[str],
    principal: Any,
    *,
    source_agent: Optional[str] = None,
    self_approved: bool = False,
) -> str:
    """``OWN``, ``PERSON`` or ``FRESH`` for the chat turn recorded as
    ``execution_id`` on ``agent_name``, started by ``principal``."""
    try:
        return _decide(agent_name, execution_id, principal, source_agent, self_approved)
    except Exception as e:  # noqa: BLE001 - fail closed: an undecided turn is fresh
        logger.warning(
            f"[chat] conversation rule failed for {agent_name}, starting fresh: {type(e).__name__}")
        return FRESH


def _decide(agent_name, execution_id, principal, source_agent, self_approved) -> str:
    # A self-approved turn of a gated skill (trinity-enterprise#752) and a
    # connector key (one secret, any holder) are nobody's conversation, whoever
    # the row names.
    if self_approved or getattr(principal, "connector_agent", None):
        return FRESH
    if not execution_id:
        return FRESH
    from database import db
    from services import task_execution_service

    row = db.get_execution(execution_id)
    if row is None:
        return FRESH
    if not task_execution_service.auto_memory_off_for_row(agent_name, row):
        return OWN
    return PERSON if _is_the_callers_own_turn(row, principal, source_agent) else FRESH


def _is_the_callers_own_turn(row: Any, principal: Any, source_agent: Optional[str]) -> bool:
    """A person's direct turn: they hold the credential, no agent made the
    call, and the row names them."""
    if source_agent or getattr(row, "source_agent_name", None):
        return False
    if getattr(principal, "agent_name", None) or getattr(principal, "is_event_loopback", False):
        return False
    if getattr(principal, "mcp_scope", _ABSENT) not in _PERSON_SCOPES:
        return False
    caller = getattr(principal, "id", None)
    named = getattr(row, "source_user_id", None)
    if caller is None or named is None:
        return False
    try:
        return int(named) == int(caller)
    except (TypeError, ValueError):
        return False


def resume_id_for(agent_name: str, session: Any, principal: Any) -> Optional[str]:
    """The conversation id a ``PERSON`` turn continues, or None for their first.

    Sent only while it sits on that person's rows alone
    (``db.resume_session_belongs_to_user``, the "Continue as Chat" rule). An
    agent on an image from before this change may ignore the request for a
    turn outside its own conversation (Gemini CLI did); its answer then carries
    the id of the conversation everyone shared, and that id must not come back
    as this person's once the agent runs the new image. Fail closed: no id."""
    try:
        from database import db

        kept = db.get_chat_session_claude_id(session.id)
        if not kept:
            return None
        if db.resume_session_belongs_to_user(agent_name, kept, principal.id):
            return kept
        logger.info(f"[chat] kept conversation of {agent_name} is not only its person's; starting fresh")
    except Exception as e:  # noqa: BLE001 - fail closed: no id
        logger.warning(f"[chat] reading a kept conversation of {agent_name} failed: {type(e).__name__}")
    return None
