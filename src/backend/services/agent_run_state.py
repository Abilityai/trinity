"""Refuse work for an agent that is not running (abilityai/trinity#4891).

Every path that starts work on an agent — chat, the manual schedule trigger,
fan-out, a loop — answers a stopped agent the same way, up front, before an
execution, a loop row or an idempotency claim exists. Before this only chat
refused; the other three accepted the work and failed it a moment later with
``HTTP error: ConnectError``.

HTTP-free: the routers raise the 503 with the sentence this returns.

The sentence keeps the historical ``Agent is not running`` prefix, which the
readiness classifier (``tests/testing_utils/readiness.py``) and existing
readers match on, then names the agent, its state and the tool that starts it.
"""

from typing import Optional

from services import docker_service

# A container Docker holds but is not running: `exited` (stopped), `created`
# (never started) and `dead` all mean the next step is to start it.
_STOPPED_STATES = frozenset({"exited", "created", "dead"})


def not_running_detail(name: str, container_status: Optional[str]) -> str:
    """The one refusal sentence for work sent to an agent that is not running."""
    state = "stopped" if (container_status or "exited") in _STOPPED_STATES else container_status
    return (
        f"Agent is not running: '{name}' is {state}; "
        f"start it with start_agent, then send the work again."
    )


def stopped_refusal(name: str) -> Optional[str]:
    """The refusal for ``name`` when its container exists and is not running,
    else None.

    No container read (Docker unreadable, or no container at all) returns
    None: that is not proof the agent is stopped, and refusing on it would
    turn a Docker blip into refused work across a running fleet. Those paths
    keep their existing behaviour.
    """
    container = docker_service.get_agent_container(name)
    if container is None:
        return None
    status = getattr(container, "status", None)
    if status == "running":
        return None
    return not_running_detail(name, status)
