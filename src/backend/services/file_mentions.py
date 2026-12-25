"""File mentions in the message a turn hands an agent (abilityai/trinity-enterprise#1916).

Claude Code puts a file a message mentions with an at sign into the prompt by
itself. No tool call is made, so the turn-tier hook, which holds a turn to the
paths its person may read, never sees it. A mention therefore works only in text
an owner-tier person wrote themselves (`turn_tier_service.file_mentions_allowed`);
in every other message it is written so that the CLI reads plain text.

Applied on the two ways a message reaches an agent, the push
(`task_execution_service.agent_post_with_retry`) and the pull claim
(`pull_coordination_service._build_claim_response`), for every runtime and every
image. The agent server also turns the CLI's own feature off for such a turn
(`agent_server/services/turn_scope.py::file_mentions_allowed`).

Only the copy sent to the agent changes. The stored message is what the person
wrote.
"""
import logging
import re
from typing import Any, Dict, Optional

from services import turn_tier_service

logger = logging.getLogger(__name__)

# The CLI opens a mention at the start of the text or after a character
# JavaScript calls whitespace: Python's `\s` holds all of those but U+FEFF.
_PLAIN = re.compile(r"(?<![^\s\uFEFF])@")
# A message the CLI reads as a slash command, and the at signs in it. The CLI
# splits a command's arguments like a shell, which takes one backslash and any
# quotes away, so these need two backslashes and every at sign counts but the
# one inside an address (`name@example.com`).
_COMMAND = re.compile(r"[\s\uFEFF]*/")
_IN_COMMAND = re.compile(r"(?<![A-Za-z0-9._%+-])@")


def without_mentions(text: Any) -> Any:
    """`text` with no file mention the CLI would open. Apply once: a second pass
    over a slash command adds backslashes. A value that is not text is returned
    unchanged."""
    if not isinstance(text, str) or "@" not in text:
        return text
    if _COMMAND.match(text):
        return _IN_COMMAND.sub(lambda _m: "\\\\@", text)
    return _PLAIN.sub(lambda _m: "\\@", text)


def payload_for_agent(db, agent_name: str, execution_id: Optional[str], payload: Dict) -> Dict:
    """The payload to send for this turn: `payload` itself when its message holds
    no mention or the turn may use them, else a copy with the message made plain.
    `payload` is never changed, so a caller that sends it again starts from the
    person's own text. A turn that cannot be read may not use them."""
    message = payload.get("message")
    plain = without_mentions(message)
    if plain == message:
        return payload
    try:
        execution = db.get_execution(execution_id) if execution_id else None
    except Exception as e:  # noqa: BLE001 - fail closed; the turn still runs
        logger.warning("[file_mentions] run %s unreadable, mentions off: %s", execution_id, type(e).__name__)
        execution = None
    if turn_tier_service.file_mentions_allowed(db, agent_name, execution):
        return payload
    return {**payload, "message": plain}
