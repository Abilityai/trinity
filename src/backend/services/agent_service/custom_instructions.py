"""Write the instructions given at creation into the new agent's CLAUDE.md (#4890).

Delivered through the agent server once it answers its health check, with the
same two calls every platform writer into an agent's home uses
(`AgentClient.read_file` / `write_file`, as the operator-queue write-back
does). No path on the backend's own filesystem is involved, so this works the
same on every compose layout; a bind mount of a backend file did not, because
the Docker daemon resolves a bind source on the host.

The guarantees, and what holds each one:

* **Once.** This runs from `create_agent_internal` only, once per creation, and
  never retries a write. Nothing reads the text again afterwards: a restart, a
  recreate and an idempotent replay of the create write nothing.
* **Never over an edit.** The write carries `if_match`, the sha256 of the
  CLAUDE.md that was read (of the empty text when there was none). If anything
  changed CLAUDE.md in between, the agent server answers 412 and nothing is
  written.
* **Never through a link.** The agent server reads and writes without following
  a link (ent#819, ent#820): a CLAUDE.md that is a link is refused on both
  calls, and the write replaces the file atomically, so a hard link's other
  name keeps its content.

The caller gets a verdict for the create answer: `written` true, or false with
a reason code and a sentence saying that nothing was written and why.
"""
from __future__ import annotations

import hashlib
import logging
from typing import Optional

from services.agent_client import get_agent_client

from . import lifecycle

logger = logging.getLogger(__name__)

#: How long the create waits for the new agent's server before giving up on the
#: instructions. Only a create that carries instructions waits. A templateless
#: agent answers in about 20 s; the template copy and a clone run before the
#: server starts, plugin installs after it.
CUSTOM_INSTRUCTIONS_READY_TIMEOUT_S = 120

CLAUDE_MD = "CLAUDE.md"
SECTION_HEADING = "## Instructions given at creation"

_LINK_CODE = "resolved_path_mismatch"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compose_claude_md(existing: Optional[str], instructions: str) -> str:
    """The new CLAUDE.md: the instructions alone when there is none (or it is
    blank), else the existing text unchanged with the instructions added as a
    section at the end."""
    body = instructions.strip() + "\n"
    if existing is None or not existing.strip():
        return body
    return existing.rstrip("\n") + f"\n\n{SECTION_HEADING}\n\n" + body


def _verdict(written: bool, reason: Optional[str], detail: str) -> dict:
    return {"written": written, "reason": reason, "detail": detail}


def _not_written(reason: str, why: str) -> dict:
    return _verdict(
        False, reason,
        f"The instructions were NOT written into CLAUDE.md: {why} The agent was "
        "created and runs without them. Add them to its CLAUDE.md yourself.",
    )


def _is_link_refusal(result: dict) -> bool:
    return result.get("status_code") == 403 and _LINK_CODE in str(result.get("error") or "")


async def deliver_custom_instructions(agent_name: str, instructions: str) -> dict:
    """Write `instructions` into `agent_name`'s CLAUDE.md once. Never raises."""
    try:
        ready = await lifecycle.wait_for_agent_ready(
            agent_name, timeout_s=CUSTOM_INSTRUCTIONS_READY_TIMEOUT_S
        )
        if not ready:
            return _not_written(
                "agent_not_ready",
                f"the agent did not answer within {CUSTOM_INSTRUCTIONS_READY_TIMEOUT_S} s.",
            )

        client = get_agent_client(agent_name)
        read = await client.read_file(CLAUDE_MD, timeout=15.0)
        if not read.get("success"):
            if _is_link_refusal(read):
                return _not_written(
                    "claude_md_is_link",
                    "CLAUDE.md in the agent's home is a link, and the platform never writes through one.",
                )
            return _not_written(
                "agent_refused",
                f"the agent could not read its CLAUDE.md ({read.get('status_code') or 'unreachable'}).",
            )
        existing = None if read.get("not_found") else read.get("content")

        write = await client.write_file(
            CLAUDE_MD,
            compose_claude_md(existing, instructions),
            timeout=15.0,
            if_match=_sha(existing or ""),
        )
        if write.get("success"):
            added = existing is not None and existing.strip()
            logger.info("[#4890] wrote the instructions given at creation into %s's CLAUDE.md", agent_name)
            return _verdict(
                True, None,
                "Added to the template's CLAUDE.md as the section "
                f"'{SECTION_HEADING[3:]}'." if added else "Written into CLAUDE.md.",
            )
        code = write.get("status_code")
        if code == 412:
            return _not_written(
                "claude_md_changed",
                "CLAUDE.md changed while they were being added, and it was left as it is.",
            )
        if _is_link_refusal(write):
            return _not_written(
                "claude_md_is_link",
                "CLAUDE.md in the agent's home is a link, and the platform never writes through one.",
            )
        return _not_written("agent_refused", f"the agent refused the write ({code or 'unreachable'}).")
    except Exception as e:  # noqa: BLE001 — a failed delivery must never cost the creation
        logger.warning("[#4890] could not deliver the instructions to %s: %s", agent_name, type(e).__name__)
        return _not_written("agent_unreachable", "the agent could not be reached.")
