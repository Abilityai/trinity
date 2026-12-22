"""Which tool list an MCP key is shown (trinity-enterprise#1859).

An OpenCode agent's own key is shown a core set of Trinity tools plus a finder
(`find_tools` / `call_tool`) instead of every tool: the full set is most of an
OpenCode turn's first request. Everyone else — Claude Code, Codex and Gemini
agents, people's keys, outside MCP clients — is shown what it was shown before.
One ops switch (`opencode_core_tool_list`, default on) turns it off.

The key check (`POST /api/mcp/validate`) carries two fields for such a key:

- ``tool_list: "core"`` — the MCP server shows the core set and the finder.
- ``denied_tools`` — the Trinity tools the agent is denied, read from the same
  build the container's ``AGENT_GUARDRAILS`` comes from
  (``model_source_provider.container_guardrails`` over the stored config), as
  bare tool names; ``"*"`` when the whole server is denied. The finder refuses
  them by the real tool's name, which the agent-side name matching (OpenCode's
  ``trinity_<tool>`` permissions) cannot see through ``call_tool``.

Any failure answers ``None``: the key is shown the full list, where every tool
is called by its own name and every name-based control applies as before.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from database import db
from services import model_source_provider
from services import tool_access_profiles as tap

logger = logging.getLogger(__name__)

SWITCH = "opencode_core_tool_list"
CORE_LIST = "core"
OPENCODE = "opencode"

# A runtime label is fixed for a container's life; the key check runs on every
# MCP request, so the Docker read is cached briefly.
_RUNTIME_TTL_SECONDS = 60.0
_runtime_cache: dict[str, tuple[float, str]] = {}


def _runtime(agent_name: str) -> str:
    now = time.monotonic()
    hit = _runtime_cache.get(agent_name)
    if hit and now - hit[0] < _RUNTIME_TTL_SECONDS:
        return hit[1]
    from services.docker_service import get_agent_runtime
    runtime = get_agent_runtime(agent_name)
    _runtime_cache[agent_name] = (now, runtime)
    return runtime


def _switch_on() -> bool:
    from services.settings_service import get_ops_setting
    return bool(get_ops_setting(SWITCH, as_type=bool))


def denied_trinity_tools(agent_name: str) -> list[str]:
    """The Trinity tools this agent's container is denied, as bare names."""
    stored = db.get_guardrails_config(agent_name)
    cfg = model_source_provider.container_guardrails(agent_name, OPENCODE, stored)
    out: list[str] = []
    for entry in tap.enforced_tools(cfg):
        if not isinstance(entry, str):
            continue
        if entry in ("mcp__trinity", "mcp__trinity__*"):
            name = "*"
        elif entry.startswith(tap.MCP_PREFIX):
            name = entry[len(tap.MCP_PREFIX):]
        else:
            continue
        if name and name not in out:
            out.append(name)
    return out


# The answer for one agent is kept this long. The key check runs on every MCP
# request, so a tool denied (or the switch turned off) is applied from the
# first request after this many seconds. Synchronous DB reads: callers in an
# async route run this in a worker thread.
CACHE_SECONDS = 5.0
_answer_cache: dict[str, tuple[float, Optional[dict]]] = {}


def clear_cache() -> None:
    _runtime_cache.clear()
    _answer_cache.clear()


def _answer(agent_name: str) -> Optional[dict]:
    try:
        if not _switch_on() or _runtime(agent_name) != OPENCODE:
            return None
        return {"tool_list": CORE_LIST, "denied_tools": denied_trinity_tools(agent_name)}
    except Exception as e:  # noqa: BLE001 — the full list is the safe answer
        logger.warning("[mcp_tool_list] full list for %s: %s", agent_name, e)
        return None


def tool_list_for(scope: Optional[str], agent_name: Optional[str]) -> Optional[dict]:
    """``{"tool_list": "core", "denied_tools": [...]}`` for an OpenCode agent's
    own key with the switch on; ``None`` for every other key, and on any error.
    Kept per agent for :data:`CACHE_SECONDS`."""
    if scope != "agent" or not agent_name:
        return None
    now = time.monotonic()
    hit = _answer_cache.get(agent_name)
    if hit and now - hit[0] < CACHE_SECONDS:
        answer = hit[1]
    else:
        answer = _answer(agent_name)
        _answer_cache[agent_name] = (now, answer)
    if answer is None:
        return None
    return {"tool_list": answer["tool_list"], "denied_tools": list(answer["denied_tools"])}
