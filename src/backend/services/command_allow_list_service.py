"""Commands an owner allows for every turn: the stored list and its one writer
(trinity-enterprise#1637).

A turn the platform rates below owner tier runs no shell command. An owner may
name commands that run in every turn all the same. This module holds what the
platform side of that needs:

* **The list is stored** in `agent_ownership.guardrails_config["allowed_commands"]`
  as `{"seq": n, "entries": [...]}`. `seq` grows on every save, an emptied
  list included, so a write that reaches the container late never replaces a
  newer one.
* **`set_entries` is the only writer.** It applies its own rules, so no caller
  can forget one: a signed-in session (never a key: a key can sit in an
  agent's environment, where a turn with the shell reads it), the owner or an
  admin, the vendored validation the guard itself runs, a compare-and-set on
  the row, a root exec that puts the list where the guard reads it, an audit
  row. An entry that is added or changed must reach the running container, or
  nothing is stored. A removal is always stored: the guard refuses a command
  whose list is not the platform's, so it stops at once.
* **`turn_revision`** is what the turn-tier answer names. The guard runs a
  listed command only while its own copy has that revision. It is named only
  while the setting is offered (`register_availability`): without that, a
  stored list runs nothing.
* **`file_locks`** are the folders the Files routes keep at owner tier while a
  list is stored, offered or not.

The entry rules, the command-line check and the folder rule live in
`services/command_allow_list.py` (vendored into the agent image).
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Callable, Optional

from fastapi import HTTPException

from database import db
from services import command_allow_list as acl
from services.docker_service import execute_command_in_container, get_agent_container
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

# The vendored module in the agent image, run the way the hooks are.
CONTAINER_COMMAND = ["/usr/local/bin/python3", "-I", "-S", "/opt/trinity/hooks/command_allow_list.py"]
EXEC_TIMEOUT_S = 20

NOT_APPLIED = "allowed_commands_not_applied"
IMAGE_TOO_OLD = "allowed_commands_image_too_old"
_MESSAGES = {
    NOT_APPLIED: ("The change could not be applied to the running agent, so nothing was saved. "
                  "Try again, or stop the agent and save."),
    IMAGE_TOO_OLD: ("This agent's image does not check allowed commands yet, so nothing was saved. "
                    "Update the image and restart the agent."),
}
CHANGED_ELSEWHERE = ("Another change to this agent's guardrails was saved at the same moment. "
                     "Reload and try again.")
LIST_CHANGED = "This list was changed somewhere else. It has been loaded again: check it and repeat your change."
SAVED_NOT_APPLIED = ("The change was saved but did not reach the running agent. "
                     "Save it again, or restart the agent.")
# Inside the stored value: the container the stored list was last written into.
APPLIED_KEY = "applied_to"


# ---- is the setting offered? ------------------------------------------------------------------

_availability: Optional[Callable[[], bool]] = None


def register_availability(provider: Callable[[], bool]) -> None:
    """Called by the module that serves the setting. `provider()` says whether
    it is offered right now; while it is not, a stored list runs nothing."""
    global _availability
    _availability = provider


def clear_availability() -> None:
    global _availability
    _availability = None


def available() -> bool:
    provider = _availability
    if provider is None:
        return False
    try:
        return provider() is True
    except Exception as e:  # noqa: BLE001 - no answer: no command
        logger.warning("allowed commands: availability could not be read: %s", e)
        return False


# ---- the stored list --------------------------------------------------------------------------

def stored(cfg) -> dict:
    """`{"seq", "entries"}` as `guardrails_config` holds it; anything else is no list."""
    held = cfg.get(acl.CONFIG_KEY) if isinstance(cfg, dict) else None
    if (isinstance(held, dict) and isinstance(held.get("entries"), list)
            and isinstance(held.get("seq"), int) and not isinstance(held.get("seq"), bool)):
        return {"seq": held["seq"], "entries": held["entries"]}
    return {"seq": 0, "entries": []}


def container_holds(cfg, created_with, container) -> bool:
    """Does this container hold the stored list, as far as the platform can
    tell without asking it? Yes when it was created with exactly this list (the
    boot step wrote it), or when the save that stored the list wrote it into
    this very container. Anything else is for the next start to put right."""
    if stored(cfg) == stored(created_with):
        return True
    raw = cfg.get(acl.CONFIG_KEY) if isinstance(cfg, dict) else None
    container_id = getattr(container, "id", None)
    return bool(container_id) and isinstance(raw, dict) and raw.get(APPLIED_KEY) == container_id


def turn_revision(db_, agent_name: str) -> Optional[str]:
    """The revision of the agent's list for the turn-tier answer, or None: no
    list, the setting not offered, or a row that cannot be read."""
    if not available():
        return None
    try:
        entries = stored(db_.get_guardrails_config(agent_name))["entries"]
    except Exception as e:  # noqa: BLE001 - no revision: the guard runs no listed command
        logger.warning("allowed commands: the list of %s could not be read: %s", agent_name, e)
        return None
    return acl.revision(entries) if entries else None


def file_locks(cfg) -> dict:
    """Keyword arguments for `file_path_policy` while `cfg` holds a list: the
    folders its commands run from (as named), and the home's hidden names."""
    entries = stored(cfg)["entries"]
    if not entries:
        return {}
    return {"owner_dirs": acl.lock_dirs(entries), "lock_hidden": True}


def entry_line(entry: dict) -> str:
    """An entry as it is typed."""
    words = [entry.get("program") or "", entry.get("script") or ""] + list(entry.get("options") or [])
    return " ".join(word for word in words if word)


def _folders(entry: dict) -> list:
    """The folders the entry itself sits in, relative to the home, for the row
    that says who may change them."""
    home = acl.HOME + "/"
    paths = [path if path.startswith("/") else home + path
             for path in (entry.get("program"), entry.get("script")) if path]
    return [folder[len(home):] + "/" for folder in acl.lock_dirs([entry])
            if any(path.startswith(folder + "/") for path in paths)]


# ---- the container's copy ---------------------------------------------------------------------

async def _in_container(agent_name: str, *args: str) -> dict:
    return await run_in_container(agent_name, CONTAINER_COMMAND, *args)


async def run_in_container(agent_name: str, command: list, *args: str) -> dict:
    """Run a vendored module in the agent's container as root. Answers its
    JSON, `{"supported": False}` for an image without it, or `{"failed": True}`."""
    try:
        result = await execute_command_in_container(
            container_name=f"agent-{agent_name}", command=command + list(args),
            timeout=EXEC_TIMEOUT_S, user="root")
    except Exception as e:  # noqa: BLE001
        logger.warning("exec of %s in %s failed: %s", command[-1], agent_name, e)
        return {"failed": True}
    output = str(result.get("output") or "")
    if result.get("exit_code") == 2 and "[Errno 2]" in output:
        return {"supported": False}
    if result.get("timed_out") or result.get("exit_code") != 0:
        return {"failed": True}
    try:
        answer = json.loads(output.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"failed": True}
    return answer if isinstance(answer, dict) and answer.get("supported") is True else {"failed": True}


def _is_running(container) -> bool:
    return getattr(container, "status", None) == "running"


def _view(agent_name: str, held: dict, container, report: Optional[dict]) -> dict:
    """What the owner is shown: the list, each entry's state as the container
    sees it, and whether the container holds this list."""
    entries, running = held["entries"], _is_running(container)
    applied = supported = None
    states = [None] * len(entries)
    if running and report is not None:
        supported = report.get("supported") is True if "supported" in report else None
        on_file = report.get("rev") if report.get("error") is None else None
        if supported:
            applied = on_file == acl.revision(entries) if entries or on_file else True
        elif supported is False:
            # An image without the check runs no listed command: that is what
            # an empty list asks for, and nothing a restart would change.
            applied = not entries
        # else the agent did not answer: unknown, and no restart is asked for.
        reported = report.get("states")
        if applied and isinstance(reported, list) and len(reported) == len(entries):
            states = reported
    return {
        "agent_name": agent_name,
        "entries": [dict(entry, state=state, folders=_folders(entry)) for entry, state in zip(entries, states)],
        "seq": held["seq"],
        "revision": acl.revision(entries) if entries else None,
        "running": running,
        "supported": supported,
        "applied": applied,
        "restart_required": applied is False,
        "limits": {"max_entries": acl.MAX_ENTRIES, "max_path_len": acl.MAX_PATH_LEN,
                   "max_options": acl.MAX_OPTIONS, "max_option_len": acl.MAX_OPTION_LEN},
    }


def _owner_or_403(current_user, agent_name: str) -> None:
    from dependencies import assert_agent_owner
    assert_agent_owner(current_user, agent_name,
                       detail="Only the agent's owner can see or change its allowed commands")


def _refuse(status: int, code: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": _MESSAGES[code]})


async def get_view(agent_name: str, current_user) -> dict:
    """The agent's list for its owner (or an admin)."""
    await asyncio.to_thread(_owner_or_403, current_user, agent_name)
    await asyncio.to_thread(_refuse_system_agent, agent_name)
    container = await asyncio.to_thread(get_agent_container, agent_name)
    row = await asyncio.to_thread(db.get_tool_access_row, agent_name)
    if not container or row is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    report = await _in_container(agent_name, "report") if _is_running(container) else None
    return _view(agent_name, stored(row["guardrails"]), container, report)


def _write_row(agent_name: str, row: dict, held: dict) -> bool:
    return db.write_tool_access_row(
        agent_name, expected_guardrails_raw=row["guardrails_raw"], expected_read_only=row["read_only"],
        guardrails=dict(row["guardrails"], **{acl.CONFIG_KEY: held}), read_only=row["read_only"])


def _roll_back(agent_name: str, mine: dict, before: dict) -> bool:
    """Put the entries back as they were, past the counter of the write that
    may still land in the container. Only over our own save: a newer one keeps
    what it stored. False when our entries are still the stored ones."""
    row = db.get_tool_access_row(agent_name)
    if row is None or stored(row["guardrails"]) != mine:
        return True
    if _write_row(agent_name, row, {"seq": mine["seq"] + 1, "entries": before["entries"]}):
        return True
    logger.warning("allowed commands: could not roll back the list of %s; its commands stay "
                   "refused until it is saved again or the agent restarts", agent_name)
    return False


def _mark_applied(agent_name: str, mine: dict, container) -> None:
    """Record that this container holds `mine`, so its next start does not
    replace it for a list it already has. Best effort: without the record the
    next start recreates the container, which is correct and costs a restart."""
    container_id = getattr(container, "id", None)
    row = db.get_tool_access_row(agent_name)
    if not container_id or row is None or stored(row["guardrails"]) != mine:
        return
    _write_row(agent_name, row, dict(mine, **{APPLIED_KEY: container_id}))


def _refuse_system_agent(agent_name: str) -> None:
    if db.is_system_agent(agent_name):
        raise HTTPException(status_code=403, detail="The system agent's allowed commands are managed by the platform")


async def set_entries(agent_name: str, raw_entries, current_user, request=None, *, expected_seq=None) -> dict:
    """Replace the agent's list. See the module docstring for the rules.

    `expected_seq` is the counter of the list the caller changed: a list saved
    somewhere else since then is not overwritten."""
    from dependencies import require_interactive
    require_interactive(current_user)
    await asyncio.to_thread(_owner_or_403, current_user, agent_name)
    await asyncio.to_thread(_refuse_system_agent, agent_name)

    container = await asyncio.to_thread(get_agent_container, agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")
    entries, problem = acl.clean_entries(raw_entries, acl.HOME)
    if problem is not None:
        raise HTTPException(status_code=422, detail={
            "code": problem.code, "message": problem.message, "index": problem.index})

    row = await asyncio.to_thread(db.get_tool_access_row, agent_name)
    if row is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    before = stored(row["guardrails"])
    if expected_seq is not None and expected_seq != before["seq"]:
        raise HTTPException(status_code=409, detail={"code": "allowed_commands_changed", "message": LIST_CHANGED})
    running = _is_running(container)
    if entries == before["entries"]:
        # Nothing to store. A list the container does not hold yet (a removal
        # that did not reach it, a roll-back that failed) is sent again.
        report = await _in_container(agent_name, "report") if running else None
        view = _view(agent_name, before, container, report)
        if view["applied"] is False and view["supported"]:
            report = await _in_container(agent_name, "write", json.dumps(before))
            view = _view(agent_name, before, container, report)
            if view["applied"]:
                await asyncio.to_thread(_mark_applied, agent_name, before, container)
        return view

    held = {"seq": before["seq"] + 1, "entries": entries}
    if not await asyncio.to_thread(_write_row, agent_name, row, held):
        raise HTTPException(status_code=409, detail=CHANGED_ELSEWHERE)

    report = None
    if running:
        report = await _in_container(agent_name, "write", json.dumps(held))
        reached = _view(agent_name, held, container, report)["applied"] is True
        only_removes = all(entry in before["entries"] for entry in entries)
        if reached:
            await asyncio.to_thread(_mark_applied, agent_name, held, container)
        elif not only_removes:
            rolled_back = await asyncio.to_thread(_roll_back, agent_name, held, before)
            if not rolled_back:
                raise HTTPException(status_code=503, detail={"code": NOT_APPLIED, "message": SAVED_NOT_APPLIED})
            if report.get("supported") is False:
                raise _refuse(409, IMAGE_TOO_OLD)
            raise _refuse(503, NOT_APPLIED)
    view = _view(agent_name, held, container, report)
    if running and view["applied"] is None:
        # The write got no answer. Not "unknown": the container was not seen
        # to take the list, and its next start will.
        view.update(applied=False, restart_required=True)

    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="allowed_commands_change",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request is not None and request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope.get("path") if request is not None else None,
        request_id=getattr(request.state, "request_id", None) if request is not None else None,
        details={
            "from": [entry_line(entry) for entry in before["entries"]],
            "to": [entry_line(entry) for entry in entries],
            "seq": held["seq"],
            "applied": view["applied"],
        },
    )
    logger.info("Allowed commands of %s: %d -> %d (seq %d, by %s)", agent_name, len(before["entries"]),
                len(entries), held["seq"], getattr(current_user, "username", None))
    return view
