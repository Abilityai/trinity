"""The runtime an agent runs on, kept where a lost container cannot take it (#5118).

A live agent's runtime and runtime model are in its container: the
``trinity.agent-runtime`` label and ``AGENT_RUNTIME_MODEL``. Soft delete removes
the container, and the rebuild (``lifecycle.recreate_missing_container``) read
them from the workspace's ``template.yaml``. A runtime named on the create
request is in no template, so that agent came back on Claude Code.

They are now also on the ownership row (``agent_ownership.runtime`` and
``runtime_model``). Three writers:

* agent creation, with what the container was given;
* agent delete, from the container, just before it is removed;
* the boot fill, for agents created before the columns existed.

The rebuild reads the row, then the template. When neither says, it still
starts the agent on Claude Code, as an agent deleted before this change must
stay recoverable, but it marks the container ``RUNTIME_ASSUMED_LABEL`` and the
start answer says the runtime was assumed. A marked container is never
recorded: what it runs is a guess, and recording it would turn the guess into
a fact.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, NamedTuple, Optional, Tuple

from utils.template_runtime import template_runtime

logger = logging.getLogger(__name__)

DEFAULT_RUNTIME = "claude-code"
RUNTIME_LABEL = "trinity.agent-runtime"
RUNTIME_ASSUMED_LABEL = "trinity.runtime-assumed"
_MODEL_ENV = "AGENT_RUNTIME_MODEL="
_BOOT_DELAY_S = 19
_boot_task: Optional[asyncio.Task] = None


class RebuildRuntime(NamedTuple):
    runtime: str
    model: str
    assumed: bool


def was_assumed(container: Any) -> bool:
    """Whether this container's runtime is a guess made by a rebuild."""
    labels = getattr(container, "labels", None)
    return isinstance(labels, dict) and labels.get(RUNTIME_ASSUMED_LABEL) == "true"


def container_runtime(container: Any) -> Optional[Tuple[str, str]]:
    """``(runtime, model)`` the container was created with, or None when it does
    not say, or its runtime was assumed.

    Only that one env key is taken. The env also holds credentials, so it is
    neither returned nor logged.
    """
    labels = getattr(container, "labels", None)
    if not isinstance(labels, dict) or was_assumed(container):
        return None
    runtime = (labels.get(RUNTIME_LABEL) or "").strip().lower()
    if not runtime:
        return None
    env = ((container.attrs or {}).get("Config") or {}).get("Env") or []
    model = next((e[len(_MODEL_ENV):].strip() for e in env
                  if isinstance(e, str) and e.startswith(_MODEL_ENV)), "")
    return runtime, model


def record_created(agent_name: str, runtime: Optional[str], model: Optional[str], *, db_ops) -> None:
    """Record what a new agent's container was given."""
    db_ops.set_recorded_runtime(agent_name, (runtime or DEFAULT_RUNTIME).lower(), model or "")


def record_from_container(agent_name: str, container: Any, *, db_ops) -> bool:
    """Record the runtime of a container that is about to be removed. True when
    it was recorded. Never raises: it must not stop a delete."""
    try:
        found = container_runtime(container)
        return bool(found) and bool(db_ops.set_recorded_runtime(agent_name, *found))
    except Exception as e:  # noqa: BLE001 — no exc_info: a traceback can carry the env
        logger.warning("[#5118] could not record the runtime of %s: %s", agent_name, type(e).__name__)
        return False


def runtime_for_rebuild(agent_name: str, template_data: Any, *, db_ops) -> RebuildRuntime:
    """The runtime and model for a container rebuilt from nothing: the recorded
    ones, else the template's, else Claude Code, marked as assumed."""
    try:
        recorded = db_ops.get_recorded_runtime(agent_name)
    except Exception as e:  # noqa: BLE001 — the template may still say
        logger.warning("[#5118] recorded runtime of %s not read: %s", agent_name, type(e).__name__)
        recorded = None
    if isinstance(recorded, tuple):
        return RebuildRuntime(recorded[0], recorded[1], False)
    declared, model = template_runtime(template_data)
    if declared:
        return RebuildRuntime(declared.lower(), model or "", False)
    logger.warning(
        "[#5118] the runtime of %s is not on record and its template declares none; "
        "rebuilding it on %s", agent_name, DEFAULT_RUNTIME)
    return RebuildRuntime(DEFAULT_RUNTIME, model or "", True)


def assumed_notice(agent_name: str) -> str:
    """What a start says when it had to assume the runtime."""
    return (
        f"The runtime {agent_name} had before its container was removed is not on "
        f"record, so it was started on {DEFAULT_RUNTIME}. If it ran on another "
        "runtime, create the agent again with that runtime."
    )


def _container(agent_name: str) -> Any:
    from services.docker_service import get_agent_container

    return get_agent_container(agent_name)


async def fill_blank_runtimes(
    *, db_ops=None, read_container: Callable[[str], Any] = None,
) -> Dict[str, int]:
    """The boot pass: record the runtime of every live agent that has none on
    record, from its container, running or stopped. Writes only into a blank, so
    every worker may run it. Returns counts only."""
    if db_ops is None:
        from database import db as db_ops
    read_container = read_container or _container

    counts = {"blank": 0, "filled": 0, "unknown": 0, "failed": 0}
    for name in await asyncio.to_thread(db_ops.list_agents_without_recorded_runtime):
        counts["blank"] += 1
        try:
            container = await asyncio.to_thread(read_container, name)
            found = await asyncio.to_thread(container_runtime, container)
            if not found:
                counts["unknown"] += 1
            elif await asyncio.to_thread(
                    db_ops.set_recorded_runtime, name, *found, only_if_blank=True):
                counts["filled"] += 1
        except Exception as e:  # noqa: BLE001 — one agent never stops the pass
            counts["failed"] += 1
            logger.warning("[#5118] runtime fill of %s failed: %s", name, type(e).__name__)
    if counts["blank"]:
        logger.info("[#5118] agent runtime boot fill: %s", counts)
    return counts


def schedule_boot_fill() -> None:
    """Start the boot pass after a stagger. Never raises; with no running loop
    it is skipped (the next boot runs it)."""

    async def _run() -> None:
        await asyncio.sleep(_BOOT_DELAY_S)
        try:
            await fill_blank_runtimes()
        except Exception as e:  # noqa: BLE001 — a boot task must not kill boot
            logger.error("[#5118] agent runtime boot fill failed: %s", type(e).__name__)

    global _boot_task
    coro = _run()
    try:
        _boot_task = asyncio.create_task(coro)
    except RuntimeError as e:
        coro.close()
        logger.debug("[#5118] agent runtime boot fill not scheduled (no loop): %s", e)


def notice_from(result: Any, agent_name: str) -> Optional[str]:
    """The notice in a start answer, or None when the runtime was known. For a
    caller that answers a person and builds its own response: the start itself
    logs the notice, whoever called it."""
    if isinstance(result, dict) and result.get("runtime_assumed") is True:
        return assumed_notice(agent_name)
    return None
