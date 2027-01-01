"""The operator-queue sync's own threads (#4674).

The sync cycle runs every 5 s on the leader and makes five to six database
round trips per running agent. Made directly inside its `async def`s they ran
ON the event loop: the probe (`services/loop_health.py`) named
`ingest.py::_sync_agent` blocking a worker for 186 ms and 203 ms.

They run here instead. A small executor of the sync's own, not the default
one: every running agent syncs at once and each call holds a database
connection, so the cap is also the most connections the poller holds while
request handlers want theirs.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, TypeVar

T = TypeVar("T")

SYNC_THREADS = 4
_executor = ThreadPoolExecutor(max_workers=SYNC_THREADS, thread_name_prefix="oq-sync")


async def off_loop(call: Callable[[], T]) -> T:
    """Run one blocking call of the sync cycle in a sync thread and return its
    result; what it raises is raised here.

    Takes a zero-argument callable, written as a lambda at the call site:
    `await off_loop(lambda: deps.db.x(agent, item))`. The database call stays
    a CALL in the source that way. Several guards find their call sites by
    reading the code (who creates a queue row, who reads one), and a function
    handed over as an argument (`off_loop(deps.db.x, agent, item)`) is
    invisible to every one of them."""
    return await asyncio.get_running_loop().run_in_executor(_executor, call)
