"""Applying a run's allowed-tools list (abilityai/trinity-enterprise#1396).

A run may carry an allow list (``allowed_tools``): the tools the run may use and
no others. The backend sends it only while the instance applies it
(``src/backend/services/allowed_tools_policy.py``, one switch); this module is
what the agent server does with a list it receives.

Entries are Claude Code tool names: a built-in tool (``Read``, ``Bash``,
``WebSearch``), a whole MCP server (``mcp__<server>`` or ``mcp__<server>__*``)
or one MCP tool (``mcp__<server>__<tool>``). A permission pattern
(``Bash(git *)``) grants its tool: the list confines a run to tools, and no
filter over a command string is sound, so the pattern is not narrowed further.
An empty list is no list (the run is not narrowed), as it always was.

Claude Code, measured on the CLI this image pins (``--dangerously-skip-permissions``,
which every headless turn runs with, pre-approves every tool, so
``--allowedTools`` alone confines nothing):

* built-in tools: ``--tools <the built-ins on the list>`` (``""`` for none).
  A tool left out is not offered to the model at all, and a call to it is
  answered "no such tool". A command-line flag, so no settings file the agent
  can write widens it, and it holds while the managed hooks are skipped.
* MCP tools: ``--tools`` does not touch them. A PreToolUse hook (matcher
  ``*``) in the command's one ``--settings``, beside the skill-shell switch,
  denies every tool call the list does not give. It runs as an isolated
  interpreter (``env -i``, ``python3 -I -S``) on code carried in its own
  arguments, so nothing in the agent's home steers it. A ``disableAllHooks:
  true`` in the agent's own user or local settings switches a command-line
  hook off, so the same ``--settings`` sets it ``false`` (the command line
  ranks above those files). With the built-ins narrowed, ``ToolSearch`` is
  gone and every MCP tool loads directly: a listed one stays callable, the
  others are offered and refused.

Measured on 2.1.322 and 2.1.355 in an agent container, with a scripted model
that calls each tool: off-list built-ins answered "no such tool", off-list MCP
tools refused by the hook, listed ones ran; the agent's settings switching hooks
off, an agent-written hook answering "allow" and a cached server-managed
settings payload (one policy key, or ``disableAllHooks: true``) did not lift a
deny. Not run: a login whose server-managed settings are fetched live.

OpenCode: the turn's own primary agent (the top config layer, whose rules
OpenCode evaluates after every config file, last match wins) gets a catch-all
``"**": "deny"`` after the guard's ``"*"`` gate, then ``allow`` for each listed
tool's OpenCode id (``opencode_allow_ids``), then the turn's own denies. The
guard plugin lifts only the ``"*"`` rule, so the catch-all stays. ``task`` is
never allowed under a list (a subagent does not inherit the turn agent's
rules), and ``call_tool`` / ``find_tools`` of the Trinity server only when the
list gives the whole ``mcp__trinity`` server, because ``call_tool`` reaches
every Trinity tool by name.

Codex and Gemini CLI cannot confine a headless run to a list of tools here
(Codex exec has no per-tool switch; Gemini's ``--allowed-tools`` only
pre-approves, under ``--yolo``), so a run that carries a list is refused before
the CLI starts (``refusal``), never run wider than it was given.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Tuple

from fastapi import HTTPException

from ._runtime_config import OPENCODE_TOOL_IDS, _opencode_sanitize

MCP_PREFIX = "mcp__"

# The error code a refused run carries. The backend already reads this class
# off a typed refusal body (a refusal, not an outage or an auth fault).
REFUSED_ERROR_CODE = "turn_refused"
REFUSED_RUNTIME = (
    "This run may use only some tools, and this agent runs on {runtime}, which cannot "
    "limit a run to a list of tools, so it did not run."
)

# What the model is told when it calls a tool the run was not given.
DENIED_REASON = "This run may use only the tools it was given; {tool} is not one of them."


@dataclass(frozen=True)
class AllowList:
    """A parsed allow list. ``builtins`` keeps the caller's order."""

    builtins: Tuple[str, ...]
    mcp_tools: FrozenSet[str]
    mcp_servers: FrozenSet[str]

    def allows(self, tool_name: str) -> bool:
        """Does the list give this run ``tool_name`` (a Claude Code tool name)?"""
        if tool_name.startswith(MCP_PREFIX):
            if tool_name in self.mcp_tools:
                return True
            return any(tool_name.startswith(f"{MCP_PREFIX}{server}__") for server in self.mcp_servers)
        return tool_name in self.builtins


def _base_name(entry: str) -> str:
    """``Bash(git *)`` -> ``Bash``; surrounding space dropped."""
    return entry.split("(", 1)[0].strip()


def parse(allowed_tools: Optional[List[str]]) -> Optional[AllowList]:
    """The allow list a run carries, or ``None`` when it carries none."""
    if not allowed_tools:
        return None
    builtins: List[str] = []
    mcp_tools = set()
    mcp_servers = set()
    for raw in allowed_tools:
        if not isinstance(raw, str):
            continue
        name = _base_name(raw)
        if not name:
            continue
        if name.startswith(MCP_PREFIX):
            rest = name[len(MCP_PREFIX):]
            server, _, tool = rest.partition("__")
            if not server:
                continue
            if tool in ("", "*"):
                mcp_servers.add(server)
            else:
                mcp_tools.add(f"{MCP_PREFIX}{server}__{tool}")
        elif name not in builtins:
            builtins.append(name)
    if not (builtins or mcp_tools or mcp_servers):
        # Every entry was blank or malformed: the caller still asked to narrow
        # the run, so it gets nothing rather than everything.
        return AllowList((), frozenset(), frozenset())
    return AllowList(tuple(builtins), frozenset(mcp_tools), frozenset(mcp_servers))


# The hook's whole program. Argument 1 is the allow list as JSON. It reads the
# PreToolUse event on stdin and denies a tool the list does not give; anything
# it cannot read is denied too.
_HOOK_PROGRAM = r"""
import json, sys
spec = json.loads(sys.argv[1])
try:
    name = str(json.load(sys.stdin).get("tool_name") or "")
except Exception:
    name = ""
ok = bool(name) and (
    name in spec["tools"]
    or any(name.startswith("mcp__" + s + "__") for s in spec["servers"])
)
if not ok:
    reason = spec["reason"].replace("{tool}", name or "this tool")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
          "permissionDecision": "deny", "permissionDecisionReason": reason}}))
sys.exit(0)
""".strip()


def claude_hook(allow: AllowList) -> Dict[str, object]:
    """The PreToolUse hook registration that holds a Claude turn to ``allow``."""
    spec = {
        "tools": sorted(set(allow.builtins) | set(allow.mcp_tools)),
        "servers": sorted(allow.mcp_servers),
        "reason": DENIED_REASON,
    }
    return {
        "matcher": "*",
        "hooks": [{
            "type": "command",
            "command": "/usr/bin/env",
            "args": ["-i", "/usr/local/bin/python3", "-I", "-S", "-c", _HOOK_PROGRAM,
                     json.dumps(spec, separators=(",", ":"))],
            "timeout": 30,
        }],
    }


def apply_to_claude(cmd: List[str], allow: Optional[AllowList]) -> None:
    """Hold a Claude Code command to ``allow`` (nothing to do without a list).

    Adds ``--tools`` and merges the hook into the command's one ``--settings``
    (the skill-shell switch is already there; a second ``--settings`` would
    replace it, not add to it)."""
    if allow is None:
        return
    if "--settings" in cmd:
        at = cmd.index("--settings") + 1
        settings = json.loads(cmd[at])
    else:
        cmd.extend(["--settings", "{}"])
        at = len(cmd) - 1
        settings = {}
    hooks = dict(settings.get("hooks") or {})
    hooks["PreToolUse"] = list(hooks.get("PreToolUse") or []) + [claude_hook(allow)]
    settings["hooks"] = hooks
    # A `disableAllHooks: true` in the agent's own settings files switches a
    # command-line hook off; the command line ranks above them (measured).
    settings["disableAllHooks"] = False
    cmd[at] = json.dumps(settings)
    cmd.extend(["--tools", ",".join(allow.builtins)])


def refusal(runtime: str) -> Dict[str, str]:
    """The typed refusal body for a runtime that cannot confine a run."""
    return {"message": REFUSED_RUNTIME.format(runtime=runtime), "error_code": REFUSED_ERROR_CODE}


def refuse_if_listed(allowed_tools: Optional[List[str]], runtime: str) -> None:
    """Refuse, before the CLI starts, a run that carries a list on a runtime
    that cannot hold a run to one. 403 with the typed body the backend reads as
    a refusal (not retried, not counted against a credential)."""
    if parse(allowed_tools) is None:
        return
    raise HTTPException(status_code=403, detail=refusal(runtime))


# OpenCode folds these into the one `edit` permission, as it does itself.
_OPENCODE_EDIT_IDS = ("write", "patch")
# Never allowed under a list: a subagent runs without the turn agent's rules.
_OPENCODE_NEVER_ALLOWED = ("task",)


def opencode_allow_ids(allow: AllowList) -> List[str]:
    """The OpenCode permission ids a list allows, order-stable.

    A built-in maps through ``OPENCODE_TOOL_IDS`` (a name with no OpenCode tool
    grants nothing); ``mcp__<server>__<tool>`` -> ``<server>_<tool>`` at the
    first separator; a whole server -> ``<server>_*``."""
    ids: List[str] = []

    def add(tool_id: str) -> None:
        tool_id = "edit" if tool_id in _OPENCODE_EDIT_IDS else tool_id
        if tool_id and tool_id not in _OPENCODE_NEVER_ALLOWED and tool_id not in ids:
            ids.append(tool_id)

    for name in allow.builtins:
        for tool_id in OPENCODE_TOOL_IDS.get(name, ()):
            add(tool_id)
    for name in sorted(allow.mcp_tools):
        server, _, tool = name[len(MCP_PREFIX):].partition("__")
        add(f"{_opencode_sanitize(server)}_{_opencode_sanitize(tool)}")
    for server in sorted(allow.mcp_servers):
        add(f"{_opencode_sanitize(server)}_*")
    return ids
