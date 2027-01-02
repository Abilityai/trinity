"""Showing, saving and clearing the files and tools an owner keeps for
themselves (trinity-enterprise#1636).

`save` and `clear` are the only writers of `guardrails_config["denied_access"]`,
and each applies its own rules, so no caller can forget one: a signed-in
session (never a key), the owner or an admin, the vendored validation, a
compare-and-set on the row, a root exec that puts the list where the guard
reads it, an audit row.

A list that did not reach the running container stays stored: it only takes
away, the backend's own doors use it at once, and a turn held to it does not
start until the container has it (`restart_required`).

`clear` asks nothing about whether the setting is offered: a stored list always
binds, so there is always a way to remove it.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

from fastapi import HTTPException

from database import db
from services import denied_access as rules
from services import denied_access_service as lists
from services import turn_tier_service
from services.command_allow_list_service import run_in_container
from services.docker_service import get_agent_container, read_agent_runtime
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

CHANGED = "denied_access_changed"
_CHANGED_MESSAGE = "This list was changed somewhere else. It has been loaded again: check it and repeat your change."
_BUSY_MESSAGE = "Another change to this agent's guardrails was saved at the same moment. Reload and try again."
_OWNER_ONLY = "Only the agent's owner can see or change what is kept from everyone else"


def _is_running(container) -> bool:
    return getattr(container, "status", None) == "running"


def _agent_or_refuse(current_user, agent_name: str):
    """The container, for the owner or an admin in person, never a machine's key."""
    from dependencies import assert_agent_owner, require_person
    require_person(current_user)
    assert_agent_owner(current_user, agent_name, detail=_OWNER_ONLY)
    if db.is_system_agent(agent_name):
        raise HTTPException(status_code=403, detail="The system agent is managed by the platform")
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")
    return container


def _row_or_404(agent_name: str) -> dict:
    row = db.get_tool_access_row(agent_name)
    if row is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return row


def _stored(agent_name: str) -> lists.DeniedList:
    """The stored list as the turns see it, a value nobody can read included."""
    return lists.agent_list(db, agent_name)


def _runs_that_stop(agent_name: str) -> list:
    """The names of the enabled schedules a list stops on a runtime that cannot
    hold a turn to one: every schedule whose runs are not the owner's own."""
    lookups = turn_tier_service.RunTierLookups(db)
    names = []
    for schedule in db.list_agent_schedules(agent_name):
        if not getattr(schedule, "enabled", False):
            continue
        try:
            rated = turn_tier_service.schedule_run_tier(lookups, agent_name, schedule)
            stops = turn_tier_service.deny_list_binds(rated.tier, rated.kind)
        except Exception:  # noqa: BLE001 - a run that cannot be rated is held
            stops = True
        if stops:
            names.append(schedule.name)
    return names


def _view(agent_name: str, held: lists.DeniedList, container, report: Optional[dict]) -> dict:
    """What the owner is shown: the list, whether each path is there, and
    whether the turns on this agent are held to it."""
    from services.agent_service.helpers import CLAUDE_RUNTIME_NAMES
    runtime = (read_agent_runtime(agent_name) or "").lower()
    holds_turns = runtime in CLAUDE_RUNTIME_NAMES
    running = _is_running(container)
    applied, found = None, [None] * len(held.paths)
    if running and report is not None:
        if report.get("supported") is True:
            applied = held.readable and report.get("error") != "unreadable" and report.get("rev") == held.revision
            exists = report.get("found")
            if applied and isinstance(exists, list) and len(exists) == len(held.paths):
                found = [bool(one) for one in exists]
        elif report.get("supported") is False or report.get("failed"):
            applied = not held.active
    return {
        "agent_name": agent_name,
        "paths": [{"path": path, "found": there} for path, there in zip(held.paths, found)] if held.readable else [],
        "tools": list(held.tools),
        "readable": held.readable,
        "seq": held.seq,
        "revision": held.revision,
        "running": running,
        # False: an image from before the list. Its turns are not held to it.
        "supported": report.get("supported") if report is not None else None,
        "applied": applied,
        # Elsewhere the turns do not start at all, whatever the container holds.
        "restart_required": applied is False and holds_turns,
        "runtime": runtime or None,
        "holds_turns": holds_turns,
        "stopped_schedules": [] if holds_turns else _runs_that_stop(agent_name),
        "limits": {"max_paths": rules.MAX_PATHS, "max_path_len": rules.MAX_PATH_LEN,
                   "max_tools": rules.MAX_TOOLS, "max_tool_len": rules.MAX_TOOL_LEN},
    }


async def _in_container(agent_name: str, *args: str) -> dict:
    return await run_in_container(agent_name, lists.CONTAINER_COMMAND, *args)


async def _shown(agent_name: str, held: lists.DeniedList, container, report: Optional[dict]) -> dict:
    return await asyncio.to_thread(_view, agent_name, held, container, report)


async def get_view(agent_name: str, current_user) -> dict:
    """The agent's list, for its owner or an admin."""
    container = await asyncio.to_thread(_agent_or_refuse, current_user, agent_name)
    held = await asyncio.to_thread(_stored, agent_name)
    report = await _in_container(agent_name, "report") if _is_running(container) else None
    return await _shown(agent_name, held, container, report)


def _write_row(agent_name: str, row: dict, value: dict) -> bool:
    return db.write_tool_access_row(
        agent_name, expected_guardrails_raw=row["guardrails_raw"], expected_read_only=row["read_only"],
        guardrails=dict(row["guardrails"] or {}, **{rules.CONFIG_KEY: value}), read_only=row["read_only"])


def _mark_applied(agent_name: str, held: lists.DeniedList, container) -> None:
    """Record that this container holds the list, so its next start does not
    replace it for one it already has. Best effort."""
    container_id = getattr(container, "id", None)
    row = db.get_tool_access_row(agent_name)
    if container_id and row is not None and lists.stored(row["guardrails"]) == held:
        _write_row(agent_name, row, dict(held.body(), **{lists.APPLIED_KEY: container_id}))


async def save(agent_name: str, raw_paths, raw_tools, current_user, request=None, *, expected_seq=None) -> dict:
    """Replace the list. `expected_seq` is the counter of the list the caller
    changed: one saved somewhere else since then is not overwritten."""
    from dependencies import require_interactive
    require_interactive(current_user)
    container = await asyncio.to_thread(_agent_or_refuse, current_user, agent_name)
    paths, tools, problem = rules.clean(raw_paths, raw_tools, rules.HOME)
    if problem is not None:
        raise HTTPException(status_code=422, detail={"code": problem.code, "message": problem.message,
                                                     "field": problem.field, "index": problem.index})
    return await _replace(agent_name, tuple(paths), tuple(tools), container, current_user, request, expected_seq)


async def clear(agent_name: str, current_user, request=None) -> dict:
    """Remove the list, one that cannot be read included."""
    from dependencies import require_interactive
    require_interactive(current_user)
    container = await asyncio.to_thread(_agent_or_refuse, current_user, agent_name)
    return await _replace(agent_name, (), (), container, current_user, request, None)


async def _replace(agent_name, paths, tools, container, current_user, request, expected_seq) -> dict:
    # The row first: a save that lands after this read loses it the
    # compare-and-set below.
    row = await asyncio.to_thread(_row_or_404, agent_name)
    before = await asyncio.to_thread(_stored, agent_name)
    if expected_seq is not None and expected_seq != before.seq:
        raise HTTPException(status_code=409, detail={"code": CHANGED, "message": _CHANGED_MESSAGE})
    running = _is_running(container)
    same = before.readable and (before.paths, before.tools) == (paths, tools)
    held = before if same else lists.DeniedList(before.seq + 1, paths, tools)
    if not same and not await asyncio.to_thread(_write_row, agent_name, row, held.body()):
        raise HTTPException(status_code=409, detail={"code": CHANGED, "message": _BUSY_MESSAGE})

    report = await _in_container(agent_name, "report") if running and same else None
    view = await _shown(agent_name, held, container, report)
    if running and view["applied"] is not True:
        # New, or stored earlier and not in the container yet.
        report = await _in_container(agent_name, "write", json.dumps(held.body()))
        view = await _shown(agent_name, held, container, report)
        if view["applied"] and report.get("supported") is True:
            await asyncio.to_thread(_mark_applied, agent_name, held, container)
    if same:
        return view

    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="denied_access_change",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request is not None and request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope.get("path") if request is not None else None,
        request_id=getattr(request.state, "request_id", None) if request is not None else None,
        details={
            "from": {"paths": list(before.paths) if before.readable else None, "tools": list(before.tools)},
            "to": {"paths": list(paths), "tools": list(tools)},
            "seq": held.seq,
            "applied": view["applied"],
        },
    )
    logger.info("Kept files and tools of %s: %d and %d (seq %d, by %s)", agent_name, len(paths), len(tools),
                held.seq, getattr(current_user, "username", None))
    return view
