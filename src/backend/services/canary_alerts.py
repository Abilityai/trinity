"""
Canary alert sink — Slack Block Kit composition + webhook post (CANARY-001 / #411).

Extracted from `services/canary_service.py` to keep the cycle orchestrator
focused on lifecycle + invariant runs. The watcher imports `CanaryAlerts`
and calls `emit_transition` once per green→red transition — plus, since
#1897, once more per later cycle for a transition whose POST was rejected
and whose invariant is still red. Everything Slack-shaped lives here.

This module stays **stateless**: it composes and posts, and reports the
outcome back. Which alerts are still owed, and for how long, is cycle state
and lives on `CanaryService` with the rest of it.

The split is purely organisational — there's no behaviour change vs. when
these methods lived on `CanaryService` as classmethods. Tests pivoted from
`CanaryService._foo` to `CanaryAlerts._foo` accordingly.
"""

import logging
import os
from datetime import datetime
from enum import Enum
from typing import Any, List, NamedTuple, Optional, Tuple

from canary.snapshot import ViolationReport
from services.instance_identity import get_instance_label, sanitize_instance_label


logger = logging.getLogger(__name__)


class AlertDelivery(str, Enum):
    """Outcome of one `emit_transition` call (#1897).

    THREE states, not a bool, because "no webhook configured" is not a
    failed delivery. `CANARY_SLACK_WEBHOOK_URL` is unset on every install
    that never wired the sink — the default — so a bool folding SKIPPED
    into False would arm a retry for every transition on a correctly
    configured silent sink, burn its budget, and end with a give-up ERROR.
    That is a new alarm-fatigue bug shipped inside the fix for an
    alarm-loss bug. (Same shape as #1813's "ran and was fine" vs "never
    ran": the third state is the one a boolean destroys.)

    An `Enum` rather than a `@dataclass`: architecture.md records the
    fieldless-dataclass `__eq__` footgun from #1085, where two distinct
    instances compared equal and a status check silently matched the wrong
    branch. Enum members have identity semantics by construction. The
    `str` mixin is only so it logs and formats readably.

    Deliberately module-level rather than a `CanaryAlerts` attribute:
    #1880's parity guard reads this module with `ast` and visits the
    class body, so keeping the enum outside it leaves that guard's
    surfaces untouched.
    """

    DELIVERED = "delivered"  # the webhook accepted the POST
    SKIPPED = "skipped"      # sink deliberately silent (no webhook configured)
    FAILED = "failed"        # webhook rejected / errored / timed out


class AlertResult(NamedTuple):
    """`(outcome, error)` — what happened, and why if it went wrong.

    The error string exists so the give-up ERROR can name a cause: the
    give-up frequently runs on a different worker (and several cycles
    later) than the attempt that saw the rejection, so the enum alone
    would strand "why" in a WARNING somebody has to go find. It is
    Slack's response body verbatim, or `type(e).__name__` for a transport
    error — `slack_service.post_webhook` never echoes the webhook URL,
    which IS the credential. Callers must truncate before persisting it:
    a misrouted URL answers with a whole HTML page.
    """

    outcome: AlertDelivery
    error: Optional[str] = None


class CanaryAlerts:
    """Stateless Slack alert composer + sink for canary transitions."""

    # Severity → Slack emoji. Common monitoring convention; rendered in
    # the header block so the alert is scannable at a glance even with
    # the channel collapsed in the sidebar.
    _SEVERITY_EMOJI = {
        "critical": "🚨",
        "major": "⚠️",
        "minor": "🟡",
    }

    # Friendly invariant names. The bare ID (S-01, E-02, …) is opaque to
    # anyone not steeped in the catalog; the name is what makes the Slack
    # alert immediately interpretable.
    #
    # SOURCE OF TRUTH is the invariant module's own docstring title line
    # (`canary/invariants/<id>_*.py`, "X-NN — <title> (CANARY-001 …)"), NOT
    # docs/testing/orchestration-invariant-catalog.md. The catalog's TITLES
    # can over-claim scope relative to what shipped (G-03/G-04 carry an
    # "implemented predicate deviates" note), so sourcing a name from the
    # catalog can put a confidently WRONG label on a real alert, which is
    # worse than the bare-ID fallback. (The IDS agree since #2337: the
    # catalog's E-06 once named the unimplemented #129 check while this
    # registry's E-06 is "no overdue next_run_at" (#1472); the #129 entry was
    # re-homed to E-09, and tests/unit/test_2337_invariant_namespace.py fails
    # on any registry/catalog id mismatch.)
    #
    # Register differs from the docstring on purpose: a docstring names the
    # property that HOLDS ("Terminal-state closure"), an alert header names
    # the defect that FIRED ("Stuck running execution"). Derive, don't copy.
    _INVARIANT_NAMES = {
        "S-01": "Slot–row bijection",
        "S-02": "Agent overbooked",
        "S-03": "Slot TTL below floor",
        "E-01": "Stuck running execution",
        "E-02": "Phantom execution reversal",
        "E-03": "Terminal row missing completed_at",
        "E-04": "Queued row metadata unusable",
        "E-05": "Dispatched execution without session",
        "E-06": "Overdue schedule projection",
        "E-09": "Running row its agent forgot",
        "G-03": "Terminal row finished before it started",
        "G-04": "Credential pattern in backlog metadata",
        "L-03": "Delete cascades",
        "B-01": "Queue accessor drift",
        "B-02": "Queued work not picked up",
        "B-08": "Pull workers not alive",
        "R-01": "Zombie Claude process",
        "H-01": "Canary is blind (collector sees no fleet)",
        "RD-04": "Git health not measured",
        "RD-05": "Git maintenance falling behind",
    }

    # One-line runbook hint per invariant. Kept short on purpose —
    # the alert is the entry point, the catalog has the full prose.
    # Tells the on-call where to start looking, not what to do.
    _INVARIANT_RUNBOOKS = {
        "S-01": (
            "Redis slot ZSET diverged from running schedule_executions rows. "
            "Inspect for crashed `slot.release()` calls; `cleanup_service` "
            "should reconcile within one cycle."
        ),
        "S-02": (
            "The agent reports more live processes than `max_parallel_tasks` "
            "(push agents may run one overflow `/chat` turn beside a full "
            "task load, #3999). Something started work without passing "
            "admission: on a pull pilot look for a trigger outside the pull "
            "set (#4105 class); on a push agent for a path that skips "
            "`CapacityManager.acquire`."
        ),
        "S-03": (
            "Slot metadata HASH is missing (`missing`), has no expiry "
            "(`no_expiry`), or was created with a TTL below its OWN stored "
            "`timeout_seconds + 300s` (`below_floor`). The first two are the "
            "#226 class — metadata expires while the execution is still "
            "running, leaking the slot permanently; check the `expire()` call "
            "in `SlotService.acquire_slot`. `below_floor` is narrower than it "
            "looks (ent#336): the floor comes from the slot's own stored "
            "timeout, which `acquire_slot` writes from the same local it "
            "derives the TTL from, so it flags those two lines drifting apart "
            "— NOT a caller passing a wrong timeout."
        ),
        "E-01": (
            "An execution stayed `running` past `execution_timeout_seconds + 300s` "
            "buffer. Read `lease_expires_at` in the violation FIRST — it selects "
            "the diagnosis (#1990). NULL ⇒ a push row the cleanup watchdog should "
            "have closed: inspect `cleanup_service` logs and the agent container "
            "for a wedged Claude. NON-NULL ⇒ a #1081 pull-claimed row whose lease "
            "is overdue by more than the reaper's grace — the LEASE-REAPER has "
            "not acted for several of its own cycles: check `_sweep_expired_leases` "
            "in the cleanup loop, and whether the #1085 re-delivery governor is "
            "holding it (`governor:pause` in Redis). Same invariant, different "
            "component."
        ),
        "E-02": (
            "An execution went terminal then non-terminal. Look for retry "
            "logic that resurrects completed rows or a status-write race."
        ),
        "E-03": (
            "A terminal `schedule_executions` row has a NULL `completed_at` — "
            "the status CAS landed but the paired timestamp write did not. "
            "Check the terminal writers (`task_execution_service.apply_result`, "
            "`_write_terminal_and_gate`) and `cleanup_service`'s recovery "
            "sweeps for a path that sets status without the timestamp."
        ),
        "E-04": (
            "A `queued` row's drain-replay contract is broken: `queued_at` is "
            "NULL, or `backlog_metadata` is NULL or not JSON-parseable. "
            "`backlog_service.drain_next` decodes that blob to reconstruct the "
            "task, so a malformed one stalls the agent's FIFO. The violation "
            "records a reason code only — never the metadata value."
        ),
        "E-06": (
            "An enabled schedule's `next_run_at` is further in the past than "
            "the misfire grace — the scheduler never advanced the projection "
            "(#1472; the UI renders this as \"Next: Nd ago\"). Look in "
            "`src/scheduler/` for a silent `_add_job` failure at registration "
            "or a fire path that did not re-arm the next window."
        ),
        "E-09": (
            "A push execution is still `running`, its agent no longer reports "
            "it (running, pending or recently completed) and no backend "
            "dispatcher owns it, for two watchdog cycles. The cleanup watchdog "
            "(`_reconcile_orphaned_executions`) should have failed it: check "
            "the cleanup loop is running and its `[Watchdog]` log lines for "
            "this agent. A row that started before the backend restarted "
            "should have been failed by the startup sweep "
            "(`recover_orphaned_executions`)."
        ),
        "G-03": (
            "A terminal `schedule_executions` row has `started_at` after "
            "`completed_at`. Either the two timestamps were written by "
            "different callers against a skewed clock, or a producer copied "
            "the wrong execution's timestamp. Compare the writers in "
            "`task_execution_service` and the standalone `src/scheduler/`."
        ),
        "G-04": (
            "Rotate the matched credential first — `backlog_metadata` is "
            "stored plaintext and survives until the row is deleted (the "
            "#1449 scrub deliberately skips FAILED rows, so it can persist "
            "for the full row-retention window). Then find the producer that "
            "serialized a secret into the drain-replay payload "
            "(`backlog_service` enqueue → `task_execution_service` metadata "
            "construction) and replace it with an opaque identity token. The "
            "violation records the pattern name and row ids only; triage from "
            "those — do not read or paste the blob."
        ),
        "E-05": (
            "A `running` execution over 60s old has no `claude_session_id`. "
            "Either agent-server failed to write back (check container logs) "
            "or `mark_no_session_executions_failed` watchdog stopped firing. "
            "Same bug class as #106."
        ),
        "L-03": (
            "An agent was deleted but a referencing row wasn't cascaded. "
            "Check the delete handler for the table(s) listed above."
        ),
        "B-01": (
            "`db.get_queued_count` disagrees with the snapshot's direct queued "
            "id-list count. Inspect recent changes to `db/schedules.py:get_queued_count` "
            "for a cache layer or status-filter regression."
        ),
        "B-02": (
            "Push agents (`mode=push`): queued work, free slots, and a stale drain "
            "heartbeat — `CapacityManager.run_maintenance()` stopped firing or "
            "stopped writing `canary:drain_tick_at`; check backend logs for "
            "`[Capacity] maintenance tick failed`. Pull pilots (`mode=pull`, "
            "#2840): `queued_not_claimed` means a worker sat idle while a row "
            "waited over 120s — check the agent log for claim errors and whether "
            "B-08 is also red."
        ),
        "B-08": (
            "A pull pilot's worker pool cannot claim work (#2840). "
            "`pilot_stopped`: the agent is stopped while work queues for it — "
            "start it, or remove it from `PULL_MODE_PILOT_AGENTS`. "
            "`workers_missing`: the container predates the pilot flag (no "
            "`TRINITY_PULL_MODE=true`) — recreate the agent. `workers_silent`: "
            "a worker is idle but has not called `/api/internal/next-task` for "
            "5 minutes — check the agent log for `pull pool started`, "
            "`pull mode OFF`, and claim errors (a 403 means the agent's MCP key "
            "no longer matches)."
        ),
        "R-01": (
            "Agent container has a zombie `claude` process that has PERSISTED "
            "past the dwell window (#407 class) — a transient zombie awaiting "
            "its parent's wait() is normal and is deliberately not flagged "
            "(ent#337). Compare `first_seen_count` with `zombie_count` to tell "
            "a single stuck zombie from an accumulating leak. Restart the "
            "affected agent to clear; check agent-server's subprocess wait() "
            "path for the unreaped child."
        ),
        "H-01": (
            "The harness itself cannot see the fleet, so EVERY other green this "
            "cycle is meaningless — triage this before any other canary result. "
            "Check `DATABASE_URL` and that the backend points at the live "
            "database (#1540 class); `roster_read_failed` means the read raised, "
            "`roster_empty_contradicted` means it returned zero while DOCKER "
            "still saw running agent containers, `roster_empty_unverifiable` "
            "means the independent sources were unreachable, never read, or "
            "only Redis had anything to say (a slot key alone cannot tell a "
            "blind collector from an L-03 leak)."
        ),
        "RD-04": (
            "A running git-bound agent has no git stats in `agent_sync_state`, "
            "or none newer than 24 h (#4000). `never_measured` on a recent base "
            "image means the agent's maintenance tick is not running: check the "
            "agent log for the auto-sync loop and `repo_busy` skips. `stale` "
            "with a fresh `last_sync_at` means the sync-health poller reads the "
            "agent but the agent stopped measuring; an old base image needs a "
            "recreate."
        ),
        "RD-05": (
            "Loose objects or pack count is over 3x the agent's maintenance "
            "trigger (#4000), so repacks are failing or being skipped. Read "
            "`maintenance_failures` first: non-zero means the repack itself "
            "fails (timeout, git error) — see the agent log for git "
            "maintenance errors. Zero means it was skipped or never started: "
            "read `maintenance_status` in the agent's `GET /api/git/status` "
            "sync_state — `skipped_low_disk` means free disk is under 1.1x "
            "the repo's pack + loose bytes (free disk or run `git gc` by hand), "
            "`backoff` means an earlier failure is still backing off, anything "
            "else means check the repo lock and the auto-sync loop."
        ),
    }

    @classmethod
    async def emit_transition(
        cls,
        invariant_id: str,
        violations: List[ViolationReport],
        snapshot_time: str,
        previous_violation_at: Optional[str],
        persisted_ids: List[Optional[int]],
    ) -> AlertResult:
        """Fire a Slack alert for a green→red transition.

        Reads the webhook URL from the `CANARY_SLACK_WEBHOOK_URL` env var.
        If unset, logs at debug and returns `SKIPPED` — green→red detection
        still runs and rows are still persisted to `canary_violations`, the
        sink is just silent. Mirrors the `CANARY_ENABLED` env-gating
        pattern for the watcher itself.

        The webhook URL is the credential. We don't echo it in any log
        line. Failures are logged and swallowed so a hung webhook can't
        break the cycle — `slack_service.post_webhook` already enforces
        a 5s timeout.

        **Returns the outcome, never raises it (#1897).** This used to be
        `-> None`, so `post_webhook`'s `success` flag died here and the
        caller read "did not raise" as "delivered": it counted the
        transition, advanced the cycle cursor, and continuing-red
        suppression then silenced the invariant forever. Raising instead
        would buy nothing — the caller's own `except Exception` swallows
        it, and it would collapse "Slack said 400" into "the payload
        builder crashed". So the outcome is returned and the caller decides.

        The parameter list is unchanged and must stay that way:
        `tests/unit/test_1987_instance_label.py` calls this with keyword
        arguments. A return value is transparent to an `await`.
        """
        webhook_url = os.getenv("CANARY_SLACK_WEBHOOK_URL", "").strip()
        if not webhook_url:
            # Emit a structured debug line so operators can confirm the
            # transition was *detected* even when alerts are silent.
            worst = max(violations, key=lambda v: severity_rank(v.severity))
            logger.debug(
                "canary transition (slack disabled — set CANARY_SLACK_WEBHOOK_URL): "
                "%s severity=%s violations_in_cycle=%d snapshot_time=%s",
                invariant_id,
                worst.severity,
                len(violations),
                snapshot_time,
            )
            return AlertResult(AlertDelivery.SKIPPED)

        worst = max(violations, key=lambda v: severity_rank(v.severity))
        # #1987: name the instance in the payload. Resolved here rather than
        # inside the composer so `_build_slack_payload` stays a pure function
        # of its arguments — the render path never touches env or the DB.
        text, blocks = cls._build_slack_payload(
            invariant_id,
            violations,
            snapshot_time,
            previous_violation_at,
            worst.severity,
            persisted_ids,
            instance_label=get_instance_label(),
        )

        # Lazy import — avoids dragging the SlackService init (and its
        # httpx client) into test paths that exercise the canary library
        # without the wider services tree.
        from services.slack_service import slack_service

        success, error = await slack_service.post_webhook(webhook_url, text, blocks=blocks)
        if not success:
            logger.warning(
                "canary slack webhook failed for %s: %s (cycle continues, row persisted)",
                invariant_id,
                error,
            )
            return AlertResult(AlertDelivery.FAILED, error)
        logger.info(
            "canary slack alert sent: %s severity=%s violations_in_cycle=%d",
            invariant_id,
            worst.severity,
            len(violations),
        )
        return AlertResult(AlertDelivery.DELIVERED)

    @classmethod
    def _build_slack_payload(
        cls,
        invariant_id: str,
        violations: List[ViolationReport],
        snapshot_time: str,
        previous_violation_at: Optional[str],
        severity: str,
        persisted_ids: List[Optional[int]],
        *,
        instance_label: Optional[str] = None,
    ) -> Tuple[str, list]:
        """Compose the Slack message text + Block Kit blocks.

        Layout: header → summary → forensic detail → runbook hint →
        context (snapshot_time, count, last red, row ids). Tests
        identify blocks by `type` rather than index so adding/removing
        sections doesn't break them.

        `instance_label` (#1987) names the instance that fired the alert and
        is rendered into BOTH the header and the `text` fallback — the header
        so it is visible without expanding the message, the fallback because
        that is what a mobile push notification actually shows, and triaging
        "eu2, the #1766 pilot" vs "dev, unrelated" from the lock screen is
        the case that motivated it. `None` (nothing identifies this install)
        renders exactly today's unlabelled payload.

        Returns `(text, blocks)` — `text` is the fallback used by
        clients that don't render blocks (notifications, screen
        readers).
        """
        emoji = cls._SEVERITY_EMOJI.get(severity, "•")
        name = cls._INVARIANT_NAMES.get(invariant_id, invariant_id)
        # Re-sanitized at the render boundary rather than trusted from the
        # resolver — same argument `_mrkdwn_safe` makes below. It also bounds
        # the length, and an over-long `header` is a 400 from Slack that drops
        # the WHOLE message while the transition is still recorded as sent
        # (the #1880 failure mode).
        label = sanitize_instance_label(instance_label)
        prefix = f"[{label}] " if label else ""
        body = cls._render_message(invariant_id, violations, snapshot_time)
        forensic = cls._render_forensic(invariant_id, violations)
        runbook = cls._INVARIANT_RUNBOOKS.get(invariant_id)
        last_red = cls._format_last_red(previous_violation_at, snapshot_time)
        row_ref = cls._format_row_refs(persisted_ids)

        text = f"{prefix}{emoji} canary {invariant_id} {name} ({severity}): {body}"
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"{emoji} {prefix}{invariant_id} {name} — {severity}",
                    "emoji": True,
                },
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": body},
            },
        ]
        if forensic:
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": forensic},
            })
        if runbook:
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"_{runbook}_"},
            })
        # Context line: row refs first if present (most actionable),
        # then snapshot_time + count + last-red badge.
        ctx_parts: List[str] = []
        if row_ref:
            ctx_parts.append(row_ref)
        ctx_parts.extend([
            f"`{snapshot_time}`",
            f"{len(violations)} violation(s) this cycle",
            last_red,
        ])
        blocks.append({
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": " · ".join(ctx_parts)}
            ],
        })
        return text, blocks

    @classmethod
    def _render_forensic(
        cls,
        invariant_id: str,
        violations: List[ViolationReport],
    ) -> Optional[str]:
        """Per-invariant rendering of the forensic detail.

        The shape of `observed_state` differs per invariant — there's
        no useful generic rendering. Each branch picks the fields that
        actually help triage, in a Slack-mrkdwn format. Truncated to
        keep the message scannable; full state is in the violation
        row referenced by id in the context line.

        Returns `None` when the rendering would be empty — caller
        omits the block entirely rather than emit an empty one.
        """
        if invariant_id == "L-03":
            tables: set = set()
            refs: list = []
            for v in violations:
                obs = v.observed_state or {}
                tables.update(obs.get("tables_hit") or [])
                for r in obs.get("sample_refs") or []:
                    refs.append(r)
            lines: List[str] = []
            if tables:
                lines.append(f"*Tables hit:* {', '.join(_mrkdwn_safe(t) for t in sorted(tables))}")
            if refs:
                lines.append("*Sample refs:*")
                for r in refs[:5]:
                    lines.append(
                        f"  • `{_mrkdwn_safe(r.get('table'))}."
                        f"{_mrkdwn_safe(r.get('column'))}` "
                        f"(row `{_mrkdwn_safe(r.get('row_id'))}`)"
                    )
                if len(refs) > 5:
                    lines.append(f"  • _… +{len(refs) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "S-01":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                redis_n = obs.get("redis_slot_count", "?")
                sql_n = obs.get("sql_running_count", "?")
                in_redis_only = obs.get("in_redis_only") or []
                in_sql_only = obs.get("in_sql_only") or []
                line = f"*{agent}*: redis={redis_n} vs sql={sql_n}"
                diff_bits: List[str] = []
                if in_redis_only:
                    diff_bits.append(
                        f"redis-only: `{', '.join(_mrkdwn_safe(x) for x in in_redis_only[:3])}`"
                        + (f" +{len(in_redis_only) - 3}" if len(in_redis_only) > 3 else "")
                    )
                if in_sql_only:
                    diff_bits.append(
                        f"sql-only: `{', '.join(_mrkdwn_safe(x) for x in in_sql_only[:3])}`"
                        + (f" +{len(in_sql_only) - 3}" if len(in_sql_only) > 3 else "")
                    )
                if diff_bits:
                    line += "\n  " + " · ".join(diff_bits)
                lines.append(line)
            if len(violations) > 5:
                lines.append(f"_… +{len(violations) - 5} more agent(s)_")
            return "\n".join(lines) if lines else None

        if invariant_id == "E-02":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                eid = _mrkdwn_safe(obs.get("execution_id"))
                prev = _mrkdwn_safe(obs.get("previous_status"), fallback="unknown")
                curr = _mrkdwn_safe(obs.get("current_status"))
                lines.append(f"  • `{eid}`: *{prev}* → *{curr}*")
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "S-02":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                cap = obs.get("max_parallel_tasks", "?")
                count = obs.get("live_processes", "?")
                over = obs.get("overbooked_by", "?")
                lines.append(
                    f"  • *{agent}*: live={count}/{cap} (+{over} over)"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "S-03":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                eid = _mrkdwn_safe(obs.get("execution_id"))
                ttl = obs.get("redis_ttl_seconds", "?")
                floor = obs.get("floor_seconds", "?")
                kind = _mrkdwn_safe(obs.get("kind"))
                # ent#336: name where the floor came from — on a missing/
                # no_expiry slot the HASH may be gone, so the printed floor is
                # the agent-cap placeholder rather than this slot's own bound.
                src = _mrkdwn_safe(obs.get("floor_source"))
                lines.append(
                    f"  • *{agent}* `{eid}`: TTL={ttl}s ({kind}); "
                    f"floor={floor}s (from {src})"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "E-01":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                eid = _mrkdwn_safe(obs.get("execution_id"))
                age = obs.get("age_seconds", "?")
                timeout = obs.get("execution_timeout_seconds", "?")
                buffer = obs.get("slot_ttl_buffer_seconds", "?")
                # #1990: a leased row is a lease-reaper failure, not a wedged
                # execution — say which, inline, so on-call is not sent after
                # `cleanup_service` for the reaper's problem (or vice versa).
                if obs.get("lease_expires_at"):
                    overdue = obs.get("lease_overdue_seconds", "?")
                    grace = obs.get("lease_reaper_grace_seconds", "?")
                    tail = (
                        f" — *lease-reaper*: lease overdue {overdue}s "
                        f"> grace {grace}s"
                    )
                else:
                    tail = ""
                lines.append(
                    f"  • *{agent}* `{eid}`: age={age}s "
                    f"(timeout={timeout}s + buffer={buffer}s){tail}"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "E-05":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                eid = _mrkdwn_safe(obs.get("execution_id"))
                age = obs.get("age_seconds", "?")
                lines.append(
                    f"  • *{agent}* `{eid}`: age={age}s, no claude_session_id"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "B-01":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                svc = obs.get("service_count", "?")
                snap = obs.get("snapshot_count", "?")
                lines.append(
                    f"  • *{agent}*: db.get_queued_count={svc} "
                    f"vs snapshot count={snap}"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "B-02":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                q = obs.get("queued_count", "?")
                if obs.get("mode") == "pull":
                    oldest = obs.get("oldest_queued_age_seconds")
                    oldest_str = "?" if oldest is None else f"{oldest}s"
                    lines.append(
                        f"  • *{agent}* (pull, {obs.get('kind', '?')}): queued={q}, "
                        f"oldest {oldest_str}, idle workers "
                        f"{obs.get('idle_workers', '?')}/{obs.get('pool_size', '?')}"
                    )
                    continue
                free = obs.get("free_slots", "?")
                age = obs.get("drain_tick_age_seconds")
                age_str = "never" if age is None else f"{age}s ago"
                lines.append(
                    f"  • *{agent}*: queued={q}, free_slots={free}, "
                    f"last drain tick {age_str}"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "B-08":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                if obs.get("kind") == "pilot_stopped":
                    oldest = obs.get("oldest_queued_age_seconds")
                    lines.append(
                        f"  • *{agent}*: stopped, queued={obs.get('queued_count', '?')}, "
                        f"oldest {'?' if oldest is None else f'{oldest}s'}"
                    )
                    continue
                if obs.get("kind") == "workers_missing":
                    detail = "container not in pull mode (recreate needed)"
                else:
                    silence = obs.get("poll_silence_seconds")
                    detail = f"no claim attempt for {'?' if silence is None else f'{silence}s'}"
                lines.append(
                    f"  • *{agent}*: {detail}, idle workers "
                    f"{obs.get('idle_workers', '?')}/{obs.get('pool_size', '?')}"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "R-01":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                count = obs.get("zombie_count", "?")
                # ent#337: the count alone reads as noise now that transients
                # are filtered — how LONG it has held, and whether it grew
                # since first-seen, are what distinguish a stuck zombie from
                # an accumulating leak.
                held = _format_duration(obs.get("held_for_seconds"))
                first = obs.get("first_seen_count", "?")
                trend = f"{first} → {count}" if first != count else f"{count}"
                lines.append(
                    f"  • *{agent}*: {trend} zombie(s), held {held}"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "E-03":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                eid = _mrkdwn_safe(obs.get("execution_id"))
                status = _mrkdwn_safe(obs.get("status"))
                started = _mrkdwn_safe(obs.get("started_at"))
                # `completed_at` is NULL by definition on this path — that IS
                # the violation. Say so; rendering the field would print the
                # literal "None" (a `.get(k, "?")` default does NOT fire on an
                # explicit None value).
                lines.append(
                    f"  • *{agent}* `{eid}`: status={status}, "
                    f"started={started}, completed_at is NULL"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "E-04":
            # SECURITY: reason code + row ids only. The raw `backlog_metadata`
            # is deliberately absent from `observed_state`
            # (e04_queued_rows_have_metadata.py) because it may carry live
            # credentials and violations persist to `canary_violations`.
            # Never reach past these keys.
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                eid = _mrkdwn_safe(obs.get("execution_id"))
                reason = _mrkdwn_safe(obs.get("reason"))
                lines.append(f"  • *{agent}* `{eid}`: {reason}")
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "E-06":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                sid = _mrkdwn_safe(obs.get("schedule_id"))
                nxt = _mrkdwn_safe(obs.get("next_run_at"))
                overdue = _format_duration(obs.get("overdue_seconds"))
                lines.append(
                    f"  • *{agent}* schedule `{sid}`: next_run_at={nxt} "
                    f"({overdue} overdue)"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "E-09":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                eid = _mrkdwn_safe(obs.get("execution_id"))
                orphaned = _format_duration(obs.get("orphaned_for_seconds"))
                restart = " (started before the backend restarted)" if obs.get("predates_backend_boot") else ""
                lines.append(f"  • *{agent}* `{eid}`: orphaned for {orphaned}{restart}")
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "G-03":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                eid = _mrkdwn_safe(obs.get("execution_id"))
                started = _mrkdwn_safe(obs.get("started_at"))
                completed = _mrkdwn_safe(obs.get("completed_at"))
                skew = obs.get("skew_seconds")
                skew_str = "?" if skew is None else f"{skew}s"
                lines.append(
                    f"  • *{agent}* `{eid}`: started={started} > "
                    f"completed={completed} (skew {skew_str})"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "G-04":
            # SECURITY: matched pattern NAME + row ids only — never the secret,
            # the surrounding bytes, or the raw `backlog_metadata`. The check
            # (g04_no_creds_in_backlog_metadata.py) keeps all three out of
            # `observed_state` on purpose and stops at the first match so even
            # the match count stays undisclosed. Do not widen this branch.
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                eid = _mrkdwn_safe(obs.get("execution_id"))
                pattern = _mrkdwn_safe(obs.get("matched_pattern"))
                lines.append(f"  • *{agent}* `{eid}`: matched `{pattern}`")
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "H-01":
            # H-01 is fleet-wide: at most one violation, no `agent_name`. The
            # forensic block carries the two things triage needs and the
            # summary line cannot hold — WHICH corroborating source still
            # answered (a roster read failing while docker is also down is a
            # host problem, not a collector bug), and the evidence sample that
            # makes "the fleet is provably alive" checkable rather than
            # asserted. Already capped at 10 by the check.
            obs = violations[0].observed_state or {}

            def _source(state) -> str:
                # Tri-state, NOT a boolean (#1813). `None` means the collector
                # never ran — `collect_snapshot` returns early on a roster-read
                # failure, so on that arm Redis genuinely was not consulted.
                # Rendering that as "unavailable" would blame a healthy Redis;
                # rendering it as "up" (what a two-state ternary did) told the
                # reader everything else was fine on the one alarm whose job is
                # to say the opposite.
                if state is None:
                    return "not read"
                return "up" if state else "unavailable"

            lines: List[str] = [
                f"*Reason:* `{_mrkdwn_safe(obs.get('reason'))}` "
                f"({_mrkdwn_safe(obs.get('confirmation'), fallback='unconfirmed')})",
                f"*Blind since:* {_mrkdwn_safe(obs.get('blind_since'), fallback='this cycle')}",
                f"*Sources:* docker={_source(obs.get('docker_available'))} · "
                f"redis={_source(obs.get('redis_available'))}",
                f"*Roster vs evidence:* {_mrkdwn_safe(obs.get('known_agent_count'))} "
                f"vs {_mrkdwn_safe(obs.get('evidence_agent_count'))} agent(s)",
            ]
            sample = obs.get("evidence_sample") or []
            if sample:
                lines.append(
                    "*Agents seen by independent sources:* "
                    f"`{', '.join(_mrkdwn_safe(a) for a in sample)}`"
                )
            return "\n".join(lines)

        if invariant_id == "RD-04":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                age = obs.get("measured_age_seconds")
                when = ("never measured" if age is None
                        else f"last measured {_format_duration(age)} ago")
                up = _format_duration(obs.get("container_up_seconds"))
                lines.append(f"  • *{agent}*: {when}, container up {up}")
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        if invariant_id == "RD-05":
            lines: List[str] = []
            for v in violations[:5]:
                obs = v.observed_state or {}
                agent = _mrkdwn_safe(obs.get("agent_name"))
                lines.append(
                    f"  • *{agent}*: loose={_mrkdwn_safe(obs.get('loose_objects'))}, "
                    f"packs={_mrkdwn_safe(obs.get('pack_count'))}, "
                    f".git={_mrkdwn_safe(obs.get('git_dir_bytes'))} bytes, "
                    f"maintenance failures={_mrkdwn_safe(obs.get('maintenance_failures'))}"
                )
            if len(violations) > 5:
                lines.append(f"  • _… +{len(violations) - 5} more_")
            return "\n".join(lines) if lines else None

        # Fallback is deliberately STATE-FREE — an un-rendered invariant emits
        # no forensic block at all rather than a generic dump. Never replace
        # this with something that iterates `observed_state`: E-04 and G-04
        # rely on scrubbing happening at the *check*, and a generic dumper
        # would silently opt every future invariant into echoing its full
        # state to Slack. Pinned by the negative test in
        # tests/unit/test_1880_canary_alert_parity.py.
        return None

    @staticmethod
    def _format_row_refs(persisted_ids: List[Optional[int]]) -> Optional[str]:
        """Render "violation #21" / "violations #21,#22,#23" / range form.

        Drops `None` slots (insert failures). Returns `None` when no
        rows persisted — caller skips the row-ref segment entirely
        rather than emit "violation None".
        """
        ids = [i for i in (persisted_ids or []) if i is not None]
        if not ids:
            return None
        if len(ids) == 1:
            return f"violation #{ids[0]}"
        if len(ids) <= 3:
            return f"violations {', '.join(f'#{i}' for i in ids)}"
        # 4+: collapse to range with count to keep the line tidy.
        return f"violations #{min(ids)}–#{max(ids)} ({len(ids)} total)"

    @staticmethod
    def _format_last_red(
        previous_violation_at: Optional[str],
        snapshot_time: str,
    ) -> str:
        """Render "last red Xm ago" / "first red" for the context block.

        Best-effort: if either timestamp fails to parse we fall back to
        "first red" rather than crash the alert. Slack will render the
        block fine without the badge.
        """
        if not previous_violation_at:
            return "first red for this invariant"
        try:
            prev = datetime.fromisoformat(previous_violation_at.replace("Z", "+00:00"))
            now = datetime.fromisoformat(snapshot_time.replace("Z", "+00:00"))
            delta = now - prev
            secs = int(delta.total_seconds())
            if secs < 60:
                return f"last red {secs}s ago"
            if secs < 3600:
                return f"last red {secs // 60}m ago"
            if secs < 86400:
                return f"last red {secs // 3600}h ago"
            return f"last red {secs // 86400}d ago"
        except Exception:
            return "first red for this invariant"

    @staticmethod
    def _render_message(
        invariant_id: str,
        violations: List[ViolationReport],
        snapshot_time: str,
    ) -> str:
        """Human-readable one-liner for the Slack message body.

        Time is intentionally omitted — the Slack Block Kit payload
        carries a relative "just now / 4m ago" context badge, and the
        precise ISO `snapshot_time` is preserved in the `canary_violations`
        row for forensic correlation. Embedding it in the message text
        would be redundant.
        """
        if invariant_id == "S-01":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            return (
                f"Slot–row bijection broke on {len(agents)} agent(s): "
                f"{', '.join(agents)[:160]}."
            )
        if invariant_id == "S-02":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            worst = max(violations, key=lambda v: v.observed_state.get("overbooked_by", 0))
            return (
                f"{len(agents)} agent(s) overbooked "
                f"(worst: +{worst.observed_state.get('overbooked_by', '?')} "
                f"over cap): {', '.join(agents)[:160]}."
            )
        if invariant_id == "S-03":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            kinds = sorted({_mrkdwn_safe(v.observed_state.get("kind")) for v in violations})
            return (
                f"{len(violations)} slot(s) with an unusable metadata TTL "
                f"({'/'.join(kinds)}) on {len(agents)} agent(s): "
                f"{', '.join(agents)[:160]}."
            )
        if invariant_id == "E-01":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            # #1990: the leased split is the headline triage fact — a leased row
            # means the lease-reaper is not running, not that an execution wedged.
            leased = sum(
                1 for v in violations if (v.observed_state or {}).get("lease_expires_at")
            )
            leased_note = f" ({leased} lease-reaper overdue)" if leased else ""
            return (
                f"{len(violations)} execution(s) stuck in `running` past "
                f"timeout+buffer across {len(agents)} agent(s){leased_note}."
            )
        if invariant_id == "E-02":
            return (
                f"{len(violations)} execution(s) reverted from terminal "
                f"to non-terminal status."
            )
        if invariant_id == "E-05":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            return (
                f"{len(violations)} dispatched execution(s) without "
                f"`claude_session_id` across {len(agents)} agent(s)."
            )
        if invariant_id == "L-03":
            ghosts = sorted(
                {_mrkdwn_safe(v.observed_state.get("ghost_agent_name")) for v in violations}
            )
            return (
                f"{len(ghosts)} ghost agent(s) referenced by orphan rows: "
                f"{', '.join(ghosts)[:160]}."
            )
        if invariant_id == "B-01":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            return (
                f"`db.get_queued_count` drifted from direct count on "
                f"{len(agents)} agent(s): {', '.join(agents)[:160]}."
            )
        if invariant_id == "B-02":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            if all((v.observed_state or {}).get("mode") != "pull" for v in violations):
                return (
                    f"{len(agents)} agent(s) have queued work with free slots "
                    f"and a stale drain tick: {', '.join(agents)[:160]}."
                )
            return (
                f"{len(agents)} agent(s) have queued work that nothing is "
                f"picking up: {', '.join(agents)[:160]}."
            )
        if invariant_id == "B-08":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            return (
                f"{len(agents)} pull pilot(s) have a worker pool that is not "
                f"claiming: {', '.join(agents)[:160]}."
            )
        if invariant_id == "R-01":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            total = sum(v.observed_state.get("zombie_count", 0) for v in violations)
            # ent#337: worst dwell tells the reader whether this is a fresh
            # stick or a long-running leak. `or 0` guards a None the same way
            # the E-06/G-03 branches below do.
            worst = max(
                violations,
                key=lambda v: v.observed_state.get("held_for_seconds") or 0,
            )
            worst_str = _format_duration(worst.observed_state.get("held_for_seconds"))
            return (
                f"{total} PERSISTING zombie claude process(es) across "
                f"{len(agents)} agent(s), worst held {worst_str}: "
                f"{', '.join(agents)[:160]}."
            )
        # The five branches below coerce `agent_name` with `or "?"` before
        # `sorted()`. This is NOT decoration: these are the first per-ROW
        # invariants (E-03/G-03 are bounded by the 5000-row terminal cap,
        # E-06 by schedule count), they read `agent_name` off a collector row
        # mapping rather than an `AgentSnapshot`, and `sorted({None, "a"})`
        # raises TypeError. That raise is swallowed by `canary_service`'s
        # transition loop, which then records the transition anyway — so the
        # alert is lost, the green→red cursor advances, and nothing retries.
        # Truncation (`[:160]`) matters for the same reason: a payload over
        # Slack's 3000-char section limit is rejected wholesale.
        if invariant_id == "E-03":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            return (
                f"{len(violations)} terminal row(s) with a NULL `completed_at` "
                f"across {len(agents)} agent(s): {', '.join(agents)[:160]}."
            )
        if invariant_id == "E-04":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            reasons = sorted({_mrkdwn_safe(v.observed_state.get("reason")) for v in violations})
            return (
                f"{len(violations)} queued row(s) with unusable drain-replay "
                f"metadata ({'/'.join(reasons)[:80]}) across {len(agents)} "
                f"agent(s): {', '.join(agents)[:160]}."
            )
        if invariant_id == "E-06":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            worst = max(
                violations,
                key=lambda v: v.observed_state.get("overdue_seconds") or 0,
            )
            worst_str = _format_duration(worst.observed_state.get("overdue_seconds"))
            return (
                f"{len(violations)} enabled schedule(s) with an overdue "
                f"`next_run_at` (worst: {worst_str}) across {len(agents)} "
                f"agent(s): {', '.join(agents)[:160]}."
            )
        if invariant_id == "E-09":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            return (
                f"{len(violations)} running execution(s) their agent no longer "
                f"reports, left unreconciled by the watchdog, on {len(agents)} "
                f"agent(s): {', '.join(agents)[:160]}."
            )
        if invariant_id == "G-03":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            worst = max(
                violations,
                key=lambda v: v.observed_state.get("skew_seconds") or 0,
            )
            worst_skew = worst.observed_state.get("skew_seconds")
            skew_str = "?" if worst_skew is None else f"{worst_skew}s"
            return (
                f"{len(violations)} terminal row(s) finished before they "
                f"started (worst skew: {skew_str}) across {len(agents)} "
                f"agent(s): {', '.join(agents)[:160]}."
            )
        if invariant_id == "G-04":
            # SECURITY: pattern names only — see the G-04 note in
            # `_render_forensic`. Nothing here may echo the metadata value.
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            patterns = sorted(
                {_mrkdwn_safe(v.observed_state.get("matched_pattern")) for v in violations}
            )
            return (
                f"{len(violations)} queued row(s) matched a credential pattern "
                f"({', '.join(patterns)[:80]}) across {len(agents)} agent(s): "
                f"{', '.join(agents)[:160]}."
            )
        if invariant_id == "H-01":
            # H-01 is fleet-wide, so it emits at most one violation and carries
            # no `agent_name` — the generic "fired N violation(s)" line would be
            # useless for the one alarm whose entire job is to be legible.
            obs = violations[0].observed_state or {}
            # `_mrkdwn_safe`, not `.get(k, default)`: the latter does not fire
            # on a key present with value None (#1880). It tests `is None`, so
            # `known_agent_count=0` still renders "0" — which is the whole
            # point of this alert, not a value to swallow as "?".
            return (
                f"Canary cannot see the fleet "
                f"({_mrkdwn_safe(obs.get('reason'), fallback='unknown')}): "
                f"roster reported {_mrkdwn_safe(obs.get('known_agent_count'))} agents "
                f"while independent sources saw "
                f"{_mrkdwn_safe(obs.get('evidence_agent_count'))}. "
                f"Blind since {_mrkdwn_safe(obs.get('blind_since'), fallback='this cycle')}. "
                "Every other green this cycle is unreliable."
            )
        if invariant_id == "RD-04":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            return (
                f"{len(agents)} running git-bound agent(s) with no git stats "
                f"newer than 24 h: {', '.join(agents)[:160]}."
            )
        if invariant_id == "RD-05":
            agents = sorted({_mrkdwn_safe(v.observed_state.get("agent_name")) for v in violations})
            return (
                f"{len(agents)} agent(s) with a git object backlog over 3x the "
                f"maintenance trigger: {', '.join(agents)[:160]}."
            )
        # Fallback is deliberately COUNT-ONLY and state-free — same contract as
        # `_render_forensic`'s terminal `return None`. Never widen it to render
        # `observed_state`; see the note there.
        return f"{invariant_id} fired {len(violations)} violation(s)."


def _mrkdwn_safe(value: Any, *, fallback: str = "?") -> str:
    """Coerce an `observed_state` value for interpolation into a Slack block.

    Does two jobs, deliberately fused so there is exactly ONE way a value
    crosses the render boundary (the file previously carried two different
    `?`-defaulting idioms, `get(k, "?")` and `get(k) or "?"`, neither of
    which escaped anything):

    1. **Absent/empty → `fallback`.** `.get(k, "?")` does NOT fire on a key
       present with value `None`, so it renders the literal "None"; and a
       `None` reaching `sorted()` raises `TypeError`, which `canary_service`
       swallows — losing the whole alert with no retry.

    2. **Escape `&`, `<`, `>`** — Slack's own documented escape set. These
       three are the security-relevant ones: `<url|text>` is a live link and
       `<!channel>` is a channel-wide mention, so an unescaped value can
       phish or mass-ping everyone in the alert channel. Control characters
       (newline, tab) collapse to a space so a value cannot forge an extra
       bullet line and fake a violation that never happened.

    Deliberately NOT escaped: `*`, `_`, `~`, and backtick. Slack defines no
    escape for them, they can only produce cosmetic emphasis — they cannot
    forge a link, a mention, or a block — and mangling them would corrupt
    legitimate values. Note the header block is `plain_text`, where none of
    this is parsed at all; this exists for the `section` blocks and the
    `text` fallback.

    Why at the render boundary and not only at write time: agent names are
    sanitized on all ~8 creation/rename paths today, so nothing hostile can
    reach here — but that is a transitive guarantee spread across eight
    call sites, re-verified by hand each audit. `services/retention_guard.py`
    already writes an `agent_name` (`_retention-guard`) that
    `sanitize_agent_name` could never produce, precisely because it strips a
    leading underscore, which shows the premise can break. Escaping here
    makes the property structural and local.
    """
    if value is None:
        return fallback
    text = value if isinstance(value, str) else str(value)
    if not text:
        return fallback
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text.strip() or fallback


def _format_duration(seconds: Optional[float]) -> str:
    """Render a second count as a compact human duration ("3d", "4h", "12m").

    Same granularity ladder as `CanaryAlerts._format_last_red`. An overdue
    `next_run_at` (E-06) is routinely measured in days, and a raw second
    count is unreadable at a glance in an alert. Returns "?" for a missing
    or non-numeric value rather than raising — a render helper must never
    be the reason an alert fails to send.
    """
    if seconds is None:
        return "?"
    try:
        secs = int(seconds)
    except (TypeError, ValueError, OverflowError):
        # OverflowError is not hypothetical padding: `int(float("inf"))` raises
        # it, and neither TypeError nor ValueError catches that. Both current
        # producers already `int()` at source so it is unreachable today — but
        # the docstring above promises this helper can never be why an alert
        # fails to send, and a promise the except clause doesn't keep is the
        # kind of prose that outlives the assumption behind it.
        return "?"
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def severity_rank(severity: str) -> int:
    """Higher = worse. Used to pick the loudest violation for a transition."""
    return {"minor": 1, "major": 2, "critical": 3}.get(severity, 0)
