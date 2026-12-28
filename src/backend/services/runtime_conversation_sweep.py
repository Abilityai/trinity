"""Remove the Gemini CLI and Codex conversations nobody can continue
(trinity-enterprise#1845).

The backend decides what is kept; a script in the agent image knows the file
formats and deletes (``agent_server/services/conversation_prune.py``). Called by
the session sweep once per agent, only when the whole keep set was read and the
agent said which conversation is its own. Only the store of the agent's own runtime
is touched: a Claude Code agent that runs ``gemini`` in a script keeps its files.

Fail closed: whatever goes wrong here removes nothing and is counted. An image
without the script is not an error, that agent is left alone.
"""

import asyncio
import json
import logging
import re
from typing import Awaitable, Callable, Iterable, List, Tuple

from database import db
from services import docker_service

logger = logging.getLogger(__name__)

PRUNE_SCRIPT = "/app/agent_server/services/conversation_prune.py"
_NO_SCRIPT = "__NO_PRUNE_SCRIPT__"
_STORES = {"gemini-cli": "gemini", "gemini": "gemini", "codex": "codex"}
_TIMEOUT_S = 60
_IDS_PER_ARGUMENT = 2000  # one argument is capped at 128 KB on Linux
_COUNTS = ("removed", "kept", "young", "unknown", "errors")
_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _keep_options(ids: Iterable[str]) -> List[str]:
    """Strict ids only: no other id can be continued, or name a file."""
    lowered = {str(one).lower() for one in ids}
    strict = sorted(one for one in lowered if _ID_RE.fullmatch(one))
    return [
        "--keep=" + ",".join(strict[at:at + _IDS_PER_ARGUMENT])
        for at in range(0, len(strict), _IDS_PER_ARGUMENT)
    ]


def _read_counts(output: str) -> dict:
    """The script's report. Numbers only, in the exact shape; it comes from the
    agent's container. Raises ValueError on anything else."""
    counts = json.loads(output)
    if not isinstance(counts, dict) or set(counts) != set(_COUNTS):
        raise ValueError("unexpected report")
    if not all(type(n) is int and n >= 0 for n in counts.values()):
        raise ValueError("unexpected report")
    return counts


async def sweep(
    agent_name: str,
    container: str,
    keep_ids: Iterable[str],
    run: Callable[..., Awaitable[dict]],
) -> Tuple[int, int]:
    """Returns (files removed, errors). ``run`` is
    ``docker_service.execute_command_in_container``."""
    runtime = await asyncio.to_thread(docker_service.read_agent_runtime, agent_name)
    if runtime is None:
        logger.warning("[SessionCleanup] agent=%s runtime unreadable, its conversations left alone", agent_name)
        return 0, 1
    store = _STORES.get(runtime.strip().lower())
    if store is None:
        return 0, 0

    keep = set(keep_ids)
    if store == "codex":
        # On Codex an execution's thread can be continued by id; on the Gemini
        # CLI a task never resumes, so there these ids keep nothing.
        try:
            keep.update(await asyncio.to_thread(db.list_execution_session_ids, agent_name))
        except Exception as e:
            logger.warning(
                "[SessionCleanup] agent=%s could not load the execution threads, "
                "its conversations left alone: %s", agent_name, type(e).__name__,
            )
            return 0, 1

    # An argv list, so an id is never read by a shell. The fixed word tells an
    # older image from a script that failed.
    result = await run(
        container,
        [
            "sh", "-c",
            f'[ -f "$0" ] || {{ echo {_NO_SCRIPT}; exit 0; }}; exec python3 -I "$0" "$@"',
            PRUNE_SCRIPT,
            f"--store={store}",
            *_keep_options(keep),
        ],
        timeout=_TIMEOUT_S,
        user="developer",
    )
    output = (result.get("output") or "").strip()
    if result.get("exit_code") != 0:
        kind = "timeout" if result.get("timed_out") else "failed"
        logger.warning("[SessionCleanup] agent=%s conversation prune %s", agent_name, kind)
        return 0, 1
    if output == _NO_SCRIPT:
        logger.debug("[SessionCleanup] agent=%s has no conversation prune (older image)", agent_name)
        return 0, 0
    try:
        counts = _read_counts(output)
    except (ValueError, RecursionError):
        logger.warning("[SessionCleanup] agent=%s conversation prune gave no readable report", agent_name)
        return 0, 1

    if counts["unknown"]:
        # A CLI update that changes its format shows up here, not as silence.
        logger.warning(
            "[SessionCleanup] agent=%s conversation files not recognised, left in place: %d (%s)",
            agent_name, counts["unknown"], store,
        )
    return counts["removed"], counts["errors"]
