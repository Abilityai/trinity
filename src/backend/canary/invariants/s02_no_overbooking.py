"""
S-02 — No overbooking (CANARY-001 / Issue #411).

Per running agent A: the number of LIVE processes A reports on
`/api/executions/running` must not exceed `agent_ownership.max_parallel_tasks`.

The count comes from the agent, not from a dispatch record, so one rule holds
for every path that can start work: pushed turns (Redis slot), pulled turns
(lease), and anything that reached the agent with neither. The Redis-slot
version of this check could not see #4105 — pushed `self_task` / `skill_gate`
turns running beside a full pull pool — because the pool holds no slots.

One allowance on push agents: a `/chat` turn admitted as `queued_in_memory`
dispatches without a slot and runs beside the agent's full `/api/task` load;
the agent's chat lock serializes those turns to one at a time (#3999). So a
non-pilot may run `cap + 1` when at least one live process is a chat turn.
Agent images built before #5260 tag Codex and OpenCode processes with the
runtime name ("codex" / "opencode") for chat and task alike, so any process
not tagged "task" counts as a possible chat turn for the allowance.
Pull pilots get no allowance: their `/chat` is pulled (#3127).

The cap is the STORED `max_parallel_tasks` (#506: the ceiling clamp only lowers
admission, so stored stays a valid upper bound). A pilot whose pool is larger
than a just-lowered cap fires until the container is recreated or #3039 resizes
the pool live; that is real overbooking against the configured value.

Tier A, severity critical. Skips an agent whose registry was not read.
"""

from typing import List

from ..snapshot import Snapshot, ViolationReport


INVARIANT_ID = "S-02"
TIER = "A"
SEVERITY = "critical"


def check(snapshot: Snapshot) -> List[ViolationReport]:
    violations: List[ViolationReport] = []
    for agent in snapshot.agents:
        types = agent.agent_process_types
        if types is None:
            continue
        cap = agent.max_parallel
        chat_allowance = (
            0 if agent.is_pull_pilot or all(t == "task" for t in types) else 1
        )
        live = len(types)
        if live <= cap + chat_allowance:
            continue
        violations.append(
            ViolationReport(
                invariant_id=INVARIANT_ID,
                tier=TIER,
                severity=SEVERITY,
                observed_state={
                    "agent_name": agent.name,
                    "live_processes": live,
                    "chat_processes": types.count("chat"),
                    "max_parallel_tasks": cap,
                    "chat_allowance": chat_allowance,
                    "overbooked_by": live - cap - chat_allowance,
                    "is_pull_pilot": agent.is_pull_pilot,
                    "snapshot_time": snapshot.snapshot_time,
                },
                signal_query=(
                    f"len(GET agent-{agent.name}/api/executions/running .executions) = "
                    f"{live} > max_parallel_tasks {cap} + chat allowance {chat_allowance}"
                ),
            )
        )
    return violations
