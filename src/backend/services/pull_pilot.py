"""Pull-pilot predicates — the LEAF half of ``agent_service/pull_mode.py``.

Answers two questions and nothing else: *is this agent a pull pilot*, and *must
this ``(agent, trigger)`` pair reach it only via the durable queue*.

**Why this module exists separately (#1766).** These predicates are consulted
from the dispatch hot path — ``capacity_manager.acquire`` and
``backlog_service.drain_next`` — but their original home,
``services/agent_service/pull_mode.py``, sits inside a package whose
``__init__.py`` eagerly imports ``helpers``, ``lifecycle``, ``crud``, ``deploy``
and ``terminal``. So ``from services.agent_service.pull_mode import ...`` drags
the entire agent-lifecycle stack (and transitively ``models``) in behind it. In
production that import is already warm and the cost is invisible; under a unit
test that stubs ``models``/``database`` it explodes with a bare
``ImportError: cannot import name 'AgentGitConfig'`` that names nothing to do
with the actual dependency. A capacity/backlog module must not need the agent
CRUD stack to answer "is this name in an env var".

Stdlib-only by construction — keep it that way. ``pull_mode`` re-exports these
names, so every existing importer is unaffected.
"""
from __future__ import annotations

import logging
import os
from typing import Dict, Optional, Set

logger = logging.getLogger(__name__)


# Per-agent last worker claim attempt (unix seconds), stamped by
# `pull_coordination_service.claim_next_task` and read by canary B-08 (#2840)
# to tell a dead pool from an idle one. Defined here because this
# module is the stdlib leaf both sides can import.
PULL_POLL_KEY_PREFIX = "agent:pull_poll:"
# Hygiene only: B-08 measures silence from the later of this value and the
# container start, so an expired key cannot fire on its own.
PULL_POLL_TTL_SECONDS = 86400
# Per-agent count of claims the BACKEND refused (#4257), stamped by
# `routers/internal.py` on the `_pull_authorized` 403 branch. The twin of the
# key above, and the half it cannot see: a pool that polls happily while every
# claim is turned away looks alive to B-08 and empty to the worker, which is
# exactly the state a queued row can hide in. Same 24 h window, so the two
# ages read against each other.
PULL_CLAIM_DENIED_KEY_PREFIX = "agent:pull_claim_denied:"
PULL_CLAIM_DENIED_TTL_SECONDS = 86400


def _pilot_allowlist() -> Set[str]:
    raw = os.getenv("PULL_MODE_PILOT_AGENTS", "")
    return {name.strip() for name in raw.split(",") if name.strip()}


def is_pull_pilot_agent(agent_name: str) -> bool:
    """True when ``agent_name`` is in the ``PULL_MODE_PILOT_AGENTS`` allowlist."""
    return agent_name in _pilot_allowlist()


def pull_queue_allowance(agent_name: str) -> int:
    """Seconds a turn may wait on the durable queue before a worker claims it
    (#3114): the agent's execution timeout on a pull pilot, 0 elsewhere.

    Sync callers wait up to this long for a claim, and the Redis locks that
    span a turn (Session ResumeLock, portal in-flight markers) add it to their
    TTL so a turn still waiting for a worker keeps its lock. Fail-safe → 0.
    """
    if not is_pull_pilot_agent(agent_name):
        return 0
    try:
        # Lazy: this module stays stdlib-only at import time.
        from database import db

        return max(int(db.get_execution_timeout(agent_name)), 0)
    except Exception:  # noqa: BLE001 — a config read must not break a turn
        return 0


# Which autonomous triggers can STRUCTURALLY reach the durable queue
# (#2048 named the set; #2391 widened it).
#
# This is dispatch topology, not policy. ``capacity_manager.acquire`` can only
# hand a row to the queue when its producer passed
# ``overflow_policy="queue_persistent"``, and two of the three producers do:
#
#   task_execution_service   → "reject" | "queue_persistent"  ← #2391, pilot-gated
#                              scheduler/ALL cron, webhooks, reminders, loops,
#                              fan-out, A2A; operator resumes opt in with
#                              ``queue_on_capacity=True`` on every agent (ent#1108)
#   dispatch_admission_svc   → "queue_in_memory"   — POST /chat (push agents;
#                              on a pilot /chat skips acquire and is pulled, #3127)
#   chat_execution_service   → "queue_persistent"  — POST /task
#
# ``POST /task`` derives its trigger in ``_derive_task_trigger``, which can only
# produce ``{self_task, agent, mcp, manual, event}``; from the autonomous set
# that contributes ``agent`` (agent-to-agent ``chat_with_agent``) and ``event``
# (#1578's task-completion loopback, which POSTs to the same route under an
# internal-secret-gated ``X-Event-Trigger``).
#
# ``task_execution_service`` contributes the autonomous triggers with **no
# synchronous result consumer**. ``schedule``, ``webhook`` and ``reminder``
# (#2391) reach it from the scheduler, which dispatches with ``async_mode=True``
# and then polls ``schedule_executions`` for the terminal, so nobody holds a
# coroutine waiting on a return value — the same property
# ``ASYNC_DISPATCH_ELIGIBLE_TRIGGERS`` (#1083) selects on. ``loop`` (#2523) and
# ``fan_out`` (#2524) joined them once their orchestrators stopped holding the
# work in a coroutine: a loop is advanced by execution terminals, and a fan-out
# batch's aggregate is a query over ``fan_out_id``. Neither dispatch has a
# reader any more.
#
# ``a2a`` and ``operator_response`` joined in #2524 too, through
# ``task_execution_service.dispatch_and_await_terminal``. Both have a caller that
# genuinely needs the answer in-line — ``routers/a2a`` turns ``result.response``
# into the JSON-RPC artifact it hands a remote caller (ent#157), and
# ``operator_resume_service`` records ``result.status`` as the dispatch receipt
# for a turn that spends money on a person's answer (ent#329). Neither needs a
# receipt to poll; each needs to BLOCK CORRECTLY while the turn happens
# elsewhere, which the adapter does by waiting out the queue and rebuilding the
# result from the row.
#
# ``operator_ending`` (trinity-enterprise#611) is the same wake as
# ``operator_response`` for an ask that was cancelled or expired instead of
# answered: dispatched from ``operator_resume_service`` through the same
# adapter, for the same receipt.
#
# ``retry`` (#2845) is RETRY-001's second attempt at a failed scheduler run. The
# scheduler creates the row and dispatches it through the SAME async-poll path as
# the cron fire (``_execute_retry`` → ``_call_backend_execute_task``), so it is
# exactly as pullable as the run it retries. Without it a pilot's scheduled run
# was pulled and its retry pushed — the second attempt, which exists because the
# first failed, ran on the path with no lease and no reaper recovery. A manual
# run is itself pulled on a pilot (#3114), so its retry stays on the same path.
#
# ``self_task`` (#4105) is an agent's ``POST /task`` to itself — the same
# producer as ``agent`` and ``event``, already dispatching with
# ``overflow_policy="queue_persistent"``. Pushed, it was admitted on free Redis
# slots while the pulled turn that queued it held a worker, so a pilot ran
# above ``max_parallel_tasks`` where neither M3 nor canary S-02 could see it.
# A sync self-call now waits for a free worker, as a non-pilot's waits for a
# slot: with ``max_parallel_tasks=1`` it waits out its timeout.
#
# ``skill_gate`` (#4105) is the wake of a requester after its gated request was
# decided (``skill_gate_service._wake_requester_agent``). ``execute_task``
# creates the row before the producer gate runs, and the caller ignores the
# result, so it is as pullable as a cron fire.
#
# ``caller_wake`` (trinity-enterprise#1102) is the ``operator_ending`` shape for
# a delegation: ``caller_wake_service`` wakes the agent that delegated a run
# when that run ends, through the same ``dispatch_and_await_terminal`` adapter,
# for the same receipt (the audit row records ``result.status``).
#
# **The set is currently equal to ``_AUTONOMOUS_TRIGGERS``, and it stays an
# explicit allow-list anyway.** That is the point of it: a trigger added to the
# autonomous set later must be reviewed against dispatch topology rather than
# inheriting reach by default. ``note_unreachable_pull_trigger`` below is the
# runtime half of the same guard and is, deliberately, currently unreachable.
#
# Intersected with ``_AUTONOMOUS_TRIGGERS`` rather than replacing it, so this
# stays a NARROWING of the single source of truth: dropping a trigger there
# still drops it here, and widening reach is a deliberate edit to this set.
PULL_REACHABLE_TRIGGERS = frozenset(
    {"agent", "event", "schedule", "webhook", "reminder", "loop", "fan_out",
     "a2a", "operator_response", "operator_ending", "retry", "self_task",
     "skill_gate", "caller_wake",
     # trinity-enterprise#1236: the project steward wake is dispatched through
     # `execute_task` like a loop iteration, so it reaches a pull pilot.
     "project_steward",
     # trinity-enterprise#1550: a step of a declared run, dispatched the same way.
     "run_step",
     # abilityai/trinity-enterprise#1766: a skill run, dispatched through the
     # `dispatch_and_await_terminal` adapter like the `agent` row it replaced.
     "skill_run"}
)


# Triggers a producer writes that are deliberately in NEITHER pull set, each
# with the reason. ``test_4105_pull_trigger_census.py`` fails on a
# written trigger that is in no pull set and not listed here, and
# ``note_unreachable_pull_trigger`` stays quiet for the ones listed.
PULL_UNPULLED_TRIGGERS: Dict[str, str] = {
    "summarizer": (
        "labels a public_user_memory_writes history row written by the MEM-001 "
        "background summarizer (trinity-enterprise#962); it is never an "
        "execution's trigger and dispatches no agent work"
    ),
    "approved_action": (
        "an owner's or admin's approval running as their own turn "
        "(trinity-enterprise#1437) must run at most once, and a pull queue "
        "re-delivers a turn whose lease expired; it is pushed, and on a pull "
        "pilot it is not queued at capacity either"
    ),
}


# Triggers with a CALLER waiting in-line on the reply. A pull worker claims
# these ahead of every other queued row (#2842). ⚠️ Adding a human-facing
# trigger? Add it here, or its turns queue behind batch work.
#
# ``a2a`` is here as of abilityai/trinity-enterprise#679 (T6), and it is the one
# member that is ALSO in ``_AUTONOMOUS_TRIGGERS`` — deliberately, because the
# two sets answer different questions and an inbound A2A task answers them
# differently:
#
# * "is a caller blocked on this reply?" — YES. The JSON-RPC request is held
#   open for the whole turn (``dispatch_and_await_terminal``), on the principal
#   path and the paid path alike. That is what earns the claim priority and the
#   claim budget (``_CLAIM_WAITING_TRIGGERS``), so a remote caller's turn is not
#   queued behind an agent's batch work until its RPC times out.
# * "is a PERSON on this install reading the reply?" — NO. It goes back over
#   the wire as a Task artifact, which is why ``_AUTONOMOUS_TRIGGERS`` keeps it
#   (an unresolved skill alerts the operator rather than relying on a human
#   seeing the error text).
#
# The membership overlap is therefore the honest encoding, not a mistake; the
# disjointness guard in test_2842_2843_pull_claim_order.py is narrowed to this
# one documented member so a THIRD overlap still fails.
INTERACTIVE_TRIGGERS = frozenset(
    {"manual", "mcp", "chat", "session", "public", "voice", "voip", "room",
     "user", "paid", "a2a", "slack", "telegram", "whatsapp"}
)


# Non-autonomous triggers a pull pilot takes ONLY from the durable queue (#3114,
# #3127): every interactive trigger plus ``validation``. Their sync callers go
# through ``task_execution_service.dispatch_and_await_terminal``, which waits
# for a worker to claim the row (bounded by one agent timeout) and then for its
# terminal. ``POST /chat`` (triggers ``chat``/``mcp``/``agent``) reaches it via
# ``chat_execution_service.run_pulled_chat_turn``, resuming one Claude
# conversation per chat session.
PULL_REACHABLE_NON_AUTONOMOUS = INTERACTIVE_TRIGGERS | {"validation"}


# ``conversation_key`` prefix of every turn ``session_turn_service.run_resumable_turn``
# queues. That engine always has a caller blocked on the reply (Session tab,
# Workspace, ``POST /chat``), whatever the trigger: an agent-to-agent ``/chat``
# carries trigger ``agent``, which is autonomous. The claim orders these rows
# with ``INTERACTIVE_TRIGGERS`` (#3127).
WAITING_CONVERSATION_PREFIX = "session:"


def pull_owns_dispatch(agent_name: str, triggered_by: Optional[str]) -> bool:
    """True when this ``(agent, trigger)`` pair must reach the agent ONLY by the
    agent claiming it from the durable queue — the backend neither pushes it nor
    drains it (#1766, the pilot-scoped slice of #1081 Phase 5 "capacity becomes
    physical").

    Without this, a pilot agent runs BOTH systems at once: the backend still
    admits-and-pushes whenever a slot is free (``acquire`` had no pilot branch),
    so a row only ever queued on overflow, and the backend's own
    ``backlog_service.drain_next`` then raced the agent's worker for it. Two
    independent capacity counters (Redis ZSET vs the container's worker pool)
    meant a pilot could run up to 2x ``max_parallel_tasks`` — invisible to canary
    S-02, which counts ``ZCARD`` only. Making the pilot flag a true either/or
    restores one capacity owner per agent.

    **Interactive turns are pulled too (#3114, #3127),** ``POST /chat``
    included. ``PULL_REACHABLE_NON_AUTONOMOUS`` lists them. The claim
    orders them ahead of batch work (#2842, ``INTERACTIVE_TRIGGERS``) and runs
    one turn per conversation at a time (#2843, ``conversation_key``). Session
    tab and portal turns keep their Redis locks as well; the lock TTLs carry
    ``pull_queue_allowance`` so a turn still waiting for a claim keeps its lock.

    Fail-safe: any error resolving the trigger set returns ``False``, i.e. the
    unchanged push behaviour. The dangerous direction would be silently claiming
    dispatch for a trigger we could not classify.
    """
    if not is_pull_pilot_agent(agent_name):
        return False
    try:
        # Lazy: task_execution_service imports the capacity stack, and this is
        # called from inside it. Single source of truth for the trigger set —
        # never a second copy that can drift.
        from services.task_execution_service import _AUTONOMOUS_TRIGGERS

        # Narrowed to what dispatch can actually deliver. Since #2391 this
        # predicate is also the PRODUCER-SIDE gate: ``task_execution_service``
        # asks it whether to dispatch with ``overflow_policy="queue_persistent"``
        # instead of ``"reject"``, so a False here is the exact condition under
        # which scheduled capacity semantics stay byte-for-byte as they were.
        # See ``PULL_REACHABLE_TRIGGERS`` for why each trigger is in or out.
        if triggered_by in PULL_REACHABLE_NON_AUTONOMOUS:
            return True
        return triggered_by in (_AUTONOMOUS_TRIGGERS & PULL_REACHABLE_TRIGGERS)
    except Exception:  # noqa: BLE001 — unresolvable trigger set ⇒ push, as today
        logger.warning(
            "[#1766] could not resolve the autonomous-trigger set for %s "
            "(trigger=%r); falling back to push dispatch",
            agent_name, triggered_by,
        )
        return False


# One log line per (agent, trigger) per process. The producer below runs on
# every cron fire, so an un-deduped warning would emit thousands of identical
# lines a day and train operators to filter it out — which is how a signal
# meant to be noticed becomes noise. Unbounded growth is not a concern: the key
# space is (pilot agents × unreachable triggers, currently zero), and only
# pilots ever reach it.
_UNREACHABLE_NOTED: Set[tuple] = set()


def note_unreachable_pull_trigger(agent_name: str, triggered_by: Optional[str]) -> bool:
    """Record that a PILOT agent's row is being pushed because its trigger is
    in no pull set. Returns True when a line was emitted. Never raises (#2048).

    This is the observability half of the issue: before it, a pushed autonomous
    row on a pilot agent had two indistinguishable causes — the flag was not
    applied, or the trigger structurally cannot be pulled — and BOTH were
    silent. ``PULL_MIGRATION_TESTING.md`` §9 M1 told operators that a pushed
    autonomous row means "the producer gate did not engage — check the backend
    actually has ``PULL_MODE_PILOT_AGENTS`` in its env", which for a stranded
    row sends them hunting for an env var that is present and correct.

    Deliberately a log line and not a metric or an operator-queue item: this is
    a property of the build, not an incident. It is constant for a given
    (agent, trigger) until the dispatch topology changes, so alerting on it
    would fire forever on any pilot that runs loops or fan-out. It exists so
    that the ONE operator who runs M1, sees a pushed autonomous row, and asks
    why gets a truthful answer from the backend log instead of a wrong one from
    the runbook.

    Every trigger a producer writes is classified today, so this is
    **unreachable by design** — kept as the runtime half of the pull allow-lists
    for the next trigger somebody adds without classifying it. It fires for any
    trigger ``pull_owns_dispatch`` would not claim and ``PULL_UNPULLED_TRIGGERS``
    does not list, autonomous or not: #4105's ``self_task`` was in no set at all,
    so an autonomous-only check never saw it. Called from both push producers —
    ``execute_task`` and ``capacity_manager.acquire`` (``POST /task``
    pre-acquires its slot, so ``execute_task``'s call never sees that route).

    Fail-safe like everything else here: a bookkeeping error must never
    interfere with dispatching a real execution.
    """
    try:
        if not is_pull_pilot_agent(agent_name):
            return False
        from services.task_execution_service import _AUTONOMOUS_TRIGGERS

        # A missing or non-string value is not a trigger anyone added.
        if not isinstance(triggered_by, str) or not triggered_by:
            return False
        # Only the genuinely-stranded case. A reachable trigger arriving here is
        # not stranded — it simply took a producer that had a slot free.
        if triggered_by in PULL_REACHABLE_NON_AUTONOMOUS:
            return False
        if triggered_by in (_AUTONOMOUS_TRIGGERS & PULL_REACHABLE_TRIGGERS):
            return False
        if triggered_by in PULL_UNPULLED_TRIGGERS:
            return False

        key = (agent_name, triggered_by)
        if key in _UNREACHABLE_NOTED:
            return False
        _UNREACHABLE_NOTED.add(key)

        logger.warning(
            "[#2048] pull pilot %r: trigger %r is in neither pull trigger set, so "
            "this row is PUSHED regardless of PULL_MODE_PILOT_AGENTS and runs "
            "outside the agent's worker-pool capacity. The flag is applied and "
            "correct; the dispatch topology has no entry for this trigger. "
            "Reachable autonomous triggers today: %s. Every trigger a producer "
            "writes is classified as of "
            "#4105, so seeing this at all means a NEW trigger was added without "
            "being placed in pull_pilot.PULL_REACHABLE_TRIGGERS, "
            "PULL_REACHABLE_NON_AUTONOMOUS or PULL_UNPULLED_TRIGGERS — see "
            "docs/planning/PULL_MIGRATION_TESTING.md §9.",
            agent_name, triggered_by, sorted(PULL_REACHABLE_TRIGGERS),
        )
        return True
    except Exception:  # noqa: BLE001 — diagnostics must never break dispatch
        return False
