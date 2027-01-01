"""Statements and data-fix helpers shared by the Alembic revisions.

Alembic revisions import these by name, so each one keeps its exact text.
Change a statement here only together with a new revision; an applied
revision's behaviour must not move.
"""


# #3130: the shared statement — both tracks run the same SQL (the Alembic
# revision imports it), so the survivor rule cannot drift between them.
SUPERSEDE_QUEUE_FLOOD_BACKLOG_SQL = """
UPDATE operator_queue
SET status = 'cancelled',
    disposition = 'cancelled',
    disposed_at = :now,
    disposed_by = 'platform',
    disposed_by_email = NULL,
    disposition_reason = 'superseded',
    batch_id = :batch_id
WHERE status = 'pending'
  AND request_id LIKE 'queue-flood-%'
  AND EXISTS (
    SELECT 1 FROM operator_queue AS newer
    WHERE newer.agent_name = operator_queue.agent_name
      AND newer.status = 'pending'
      AND newer.request_id LIKE 'queue-flood-%'
      AND (newer.created_at > operator_queue.created_at
           OR (newer.created_at = operator_queue.created_at AND newer.id > operator_queue.id))
  )
"""


# trinity#3402: shared by both tracks (`0101_held_gate_turns` imports it), so the
# SQLite and PostgreSQL backfills cannot drift apart.
HELD_PORTAL_ROWS_BACKFILL = (
    "UPDATE enterprise_portal_messages "
    "SET gate_hold = (SELECT MIN(g.request_id) FROM skill_gate_requests g "
    "                 WHERE g.origin_execution_id = enterprise_portal_messages.execution_id) "
    "WHERE gate_hold IS NULL AND execution_id IN ("
    "    SELECT origin_execution_id FROM skill_gate_requests "
    "    WHERE origin_execution_id IS NOT NULL)"
)


# trinity-enterprise#966: shared by both tracks (`0102_nevermined_delegations`
# imports it), so the SQLite and PostgreSQL tables cannot drift apart.
NEVERMINED_DELEGATIONS_DDL = (
    "CREATE TABLE IF NOT EXISTS nevermined_organization ("
    " id TEXT PRIMARY KEY,"
    " org_id TEXT NOT NULL,"
    " environment TEXT NOT NULL,"
    " encrypted_credentials TEXT NOT NULL,"
    " created_at TEXT NOT NULL,"
    " updated_at TEXT NOT NULL,"
    " updated_by TEXT)",
    "CREATE TABLE IF NOT EXISTS agent_delegations ("
    " id TEXT PRIMARY KEY,"
    " agent_name TEXT NOT NULL,"
    " delegation_id TEXT NOT NULL,"
    " payment_method_id TEXT,"
    " provider TEXT,"
    " environment TEXT NOT NULL,"
    " api_key_injected INTEGER NOT NULL DEFAULT 0,"
    " created_by TEXT NOT NULL,"
    " created_at TEXT NOT NULL,"
    " revoked_at TEXT,"
    " revoked_by TEXT,"
    " agent_deleted_at TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_agent_delegations_agent"
    " ON agent_delegations(agent_name, created_at DESC)",
    # One active binding per agent at the DB, not only in service code. A
    # deleted agent's kept row is not active: it must never block a later
    # agent of the same name.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_delegations_active"
    " ON agent_delegations(agent_name)"
    " WHERE revoked_at IS NULL AND agent_deleted_at IS NULL",
)


# #3246: the shared sweep — both tracks run this function over their own
# connection (the Alembic revision imports it), so the survivor rule cannot
# drift between them. `run(sql, params, fetch=False)` is the one driver seam:
# sqlite3 and SQLAlchemy `text()` both bind `:name` parameters.
# `raised_by IS NULL` is the platform-row discriminator: the agent file seam
# writes 'agent' and gates write 'gate', and an agent can mint an id under a
# reserved prefix on its own name (the git-token-scrub prefix was unreserved
# before #3246), so the id shape alone must never pick a survivor.
_PLATFORM_ALERT_SWEEP_SELECT = """
SELECT id, agent_name, request_id, status, created_at, expires_at, context,
       subject, disposed_by, disposed_at, raised_by
FROM operator_queue
WHERE raised_by IS NULL
  AND (status = 'pending'
       OR (disposed_by = 'person' AND subject IS NULL AND disposed_at >= :since))
"""


_PLATFORM_ALERT_SWEEP_END = """
UPDATE operator_queue
SET status = 'cancelled',
    disposition = 'cancelled',
    disposed_at = :now,
    disposed_by = 'platform',
    disposed_by_email = NULL,
    disposition_reason = 'superseded',
    batch_id = :batch_id
WHERE status = 'pending' AND raised_by IS NULL AND id IN ({ids})
"""


_SWEEP_CHUNK = 400  # well under every driver's bound-parameter limit


def run_platform_alert_sweep(run, *, now=None, batch_id=None) -> dict:
    """#3246: collapse the platform-alert backlog to one pending row per subject.

    Reads every pending row plus the person-ended rows inside the snooze
    window, hands them to the leaf's pure ``plan_sweep`` (the ONE source of
    per-kind id parsing — imported function-locally so neither migration
    track pulls the service graph into ``init_database()``), then writes:

    * survivors: ``subject``, ``last_seen_at``, ``context.seen_count = 1`` and
      ``expires_at`` only where it was NULL;
    * every other pending row of the subject: ended as ONE batch —
      ``cancelled`` / ``platform`` / ``superseded`` / NULL email / ``batch_id``
      — the ent#611 vocabulary, compare-and-set on ``status = 'pending'`` so a
      row a person ends first is never overwritten;
    * known kinds with no derivable subject: ``expires_at`` only (the row
      leaves on its own; nothing is merged on a guess);
    * person-ended rows inside the snooze window: ``subject`` only.

    Agent-raised rows and gate rows (``raised_by IS NOT NULL``) are excluded
    by the SELECT and skipped again by the planner; external prefixes never
    derive. None of them is ever stamped or ended. Idempotent: a second run finds the survivors stamped
    and plans nothing. Returns the write counts for the boot log.
    """
    import json as _json
    import uuid as _uuid
    from datetime import datetime as _dt, timezone as _tz

    from services.platform_alerts import plan_sweep, snooze_window

    now = now or _dt.now(_tz.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    since_iso = (now - snooze_window()).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    cols = ("id", "agent_name", "request_id", "status", "created_at", "expires_at",
            "context", "subject", "disposed_by", "disposed_at", "raised_by")
    rows = [dict(zip(cols, r)) for r in run(_PLATFORM_ALERT_SWEEP_SELECT, {"since": since_iso}, fetch=True)]
    plan = plan_sweep(rows, now=now)
    counts = {"survivors": 0, "ended": 0, "lifetime_only": 0, "snoozed": 0}
    if plan.is_empty():
        return counts

    for stamp in plan.survivor_stamps:
        # `expires_at` is only in the statement when the planner set one: an
        # untyped NULL bound into COALESCE is driver-dependent on PostgreSQL,
        # and a stamp that carries none has nothing to write there.
        params = {"id": stamp.id, "subject": stamp.subject, "last_seen_at": stamp.last_seen_at,
                  "context": _json.dumps(stamp.context) if stamp.context is not None else None}
        expiry_sql = ""
        if stamp.expires_at is not None:
            expiry_sql = ", expires_at = COALESCE(expires_at, :expires_at)"
            params["expires_at"] = stamp.expires_at
        run(
            "UPDATE operator_queue SET subject = :subject, last_seen_at = :last_seen_at, "
            f"context = :context{expiry_sql} "
            "WHERE id = :id AND status = 'pending' AND raised_by IS NULL",
            params,
        )
        counts["survivors"] += 1

    batch = batch_id or _uuid.uuid4().hex
    ended = list(plan.ended_ids)
    for start in range(0, len(ended), _SWEEP_CHUNK):
        chunk = ended[start:start + _SWEEP_CHUNK]
        params = {f"e{i}": id_ for i, id_ in enumerate(chunk)}
        placeholders = ", ".join(f":{k}" for k in params)
        params.update({"now": now_iso, "batch_id": batch})
        run(_PLATFORM_ALERT_SWEEP_END.format(ids=placeholders), params)
        counts["ended"] += len(chunk)

    for stamp in plan.lifetime_stamps:
        run("UPDATE operator_queue SET expires_at = :expires_at "
            "WHERE id = :id AND status = 'pending' AND expires_at IS NULL AND raised_by IS NULL",
            {"id": stamp.id, "expires_at": stamp.expires_at})
        counts["lifetime_only"] += 1

    for stamp in plan.snooze_stamps:
        run("UPDATE operator_queue SET subject = :subject "
            "WHERE id = :id AND subject IS NULL AND raised_by IS NULL",
            {"id": stamp.id, "subject": stamp.subject})
        counts["snoozed"] += 1
    return counts


# Both tracks create the same two indexes, by name (schema.py declares them too).
PLATFORM_ALERT_INDEX_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_operator_queue_pending_subject "
    "ON operator_queue(agent_name, subject) WHERE status = 'pending' AND subject IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_operator_queue_agent_subject ON operator_queue(agent_name, subject)",
)


# #2372: the platform-minted prefixes on the day the heal shipped. Frozen on
# purpose — a one-time fix of rows that already exist must not widen when a
# prefix is reserved later (`operator_queue_service._RESERVED_ID_PREFIXES` stays
# the live definition; a unit test pins the two equal at ship time).
PLATFORM_ALERT_HEAL_PREFIXES = (
    "queue-flood-", "poison-", "cb-dormant-", "sync-failing-", "git-bloat-",
    "sync-diverged-", "skill-not-found-", "val_", "system-seed-",
    "base-image-stale-", "alert-budget-", "effect-unguarded-", "db-backup-",
    "log-archive-", "sub-headroom-", "skills-legacy-adoption-",
    "workspace-problem-", "portal-inbox-collision-", "gitignore-untracked-",
    "skills-reconcile-", "skills-fleet-reinject-", "retention-guard-",
    "ent615-git-token-scrub-", "role-drift-", "gate-",
)


PLATFORM_ALERT_HEAL_SELECT_SQL = "SELECT id, request_id FROM operator_queue WHERE status = 'responded'"


PLATFORM_ALERT_HEAL_UPDATE_SQL = (
    "UPDATE operator_queue SET status = 'acknowledged', acknowledged_at = :now "
    "WHERE id = :id AND status = 'responded'"
)


def platform_alert_heal_ids(rows):
    """Ids of `responded` rows that are platform-minted — matched the way
    `is_platform_minted` matches (strip + lowercase + prefix), in Python,
    because SQL `LIKE` reads the `_` in `val_` as a wildcard."""
    return [
        row_id for row_id, request_id in rows
        if str(request_id or "").strip().lower().startswith(PLATFORM_ALERT_HEAL_PREFIXES)
    ]


def run_loop_runs_stale_cleanup(run, *, now_iso: str) -> int:
    """#4058 — close every `running` loop-run row no terminal can advance.

    Shared by both tracks (`run(sql, params, fetch=False)` adapts the
    driver). The decision is `db.loop_run_hygiene.stale_running_run_ids`, the
    same one `rearm_lost_dispatch` uses at runtime: duplicates the pre-#4023
    race inserted, rows numbered below their loop's `runs_completed`, and every
    `running` row of a loop that has ended. They close `abandoned`, never
    `failed`, so no loop's `failed_runs` moves. Data only; idempotent (a second
    run finds no stale `running` row). Returns the number closed.
    """
    from db.loop_run_hygiene import ABANDONED, ABANDONED_ERROR, stale_running_run_ids

    terminal = ("completed", "completed_with_errors", "stopped", "failed", "interrupted")
    loops = run(
        "SELECT l.id, l.status, l.runs_completed FROM agent_loops l "
        "WHERE EXISTS (SELECT 1 FROM agent_loop_runs r "
        "WHERE r.loop_id = l.id AND r.status = 'running')",
        {}, fetch=True,
    )
    closed = 0
    for loop_id, status, runs_completed in loops:
        runs = [
            {"id": r[0], "run_number": r[1], "status": r[2], "started_at": r[3]}
            for r in run(
                "SELECT id, run_number, status, started_at FROM agent_loop_runs "
                "WHERE loop_id = :loop_id",
                {"loop_id": loop_id}, fetch=True,
            )
        ]
        for run_id in sorted(stale_running_run_ids(
                loop_is_terminal=status in terminal,
                runs_completed=runs_completed or 0, runs=runs)):
            run(
                "UPDATE agent_loop_runs SET status = :status, error = :error, "
                "completed_at = :now WHERE id = :id AND status = 'running'",
                {"status": ABANDONED, "error": ABANDONED_ERROR, "now": now_iso, "id": run_id},
            )
            closed += 1
    return closed


# trinity-enterprise#529: which pre-existing rows are still the untouched bundled
# seed, and so follow the platform's pin from now on. Shared verbatim by Alembic
# 0107_skill_sources_follow_bundled_pin, so the two tracks cannot disagree.
#
# - The built-in catalog URL only: it is the only URL the seed ever wrote by
#   default, and a fork may not carry the platform's next tag.
# - A ref that was a bundled pin (`git log -G DEFAULT_SKILL_SOURCE_REF --
#   config.py`: v0.1.0, v0.2.0, v0.3.0, v0.5.0). The list is frozen history.
# - No `skill_source_update` audit row naming `ref`, `url` or `ref_type`: the
#   PUT and apply routes record the field NAMES they were sent, so this keeps
#   rows an admin retargeted and lets a toggle or a rename through ("where it
#   points" decides, the owner's AC2 ruling). `enabled` is not checked: a
#   disabled row is marked but stays paused, because the follow needs it on.
#
# Limits: the audit write is best-effort and audit rows are pruned after the
# retention window, so a retarget whose row was lost and which landed on a
# historical pin reads as untouched. Both routes audit the field NAMES they were
# sent. For a PUT that is the runtime rule too (`update_source`: naming `ref`
# ends following, even unchanged). A declarative `apply` (the MCP tools) that
# re-states `ref` while changing only `priority` reads as touched here although
# the runtime rule keeps it following (conservative: it stops, it never moves).
SKILL_SOURCE_FOLLOW_BACKFILL_SQL = """
    UPDATE skill_sources SET follows_bundled_pin = 1
    WHERE is_default = 1
      AND created_by = 'seed:ent237'
      AND ref_type = 'tag'
      AND url = 'github.com/abilityai/trinity-skills'
      AND ref IN ('v0.1.0', 'v0.2.0', 'v0.3.0', 'v0.5.0')
      AND NOT EXISTS (
          SELECT 1 FROM audit_log a
          WHERE a.target_type = 'skill_source'
            AND a.target_id = skill_sources.id
            AND a.event_action = 'skill_source_update'
            AND (a.details LIKE '%"ref"%'
                 OR a.details LIKE '%"url"%'
                 OR a.details LIKE '%"ref_type"%')
      )
"""


def run_mcp_external_access_backfill(run, *, now_iso: str) -> bool:
    """abilityai/trinity-enterprise#1101 — an install that already has users
    was serving `/mcp` to off-box clients before the switch existed, so it
    keeps that: `mcp_external_access='true'` is written for it, and only for
    it. Shared by both tracks (`run(sql, params, fetch=False)` adapts the
    driver, the 0112 shape). Insert-only: an existing row — either value — is
    never touched, and a database with no `users` row (a fresh install, whose
    admin is provisioned after `init_database`) gets nothing, so the default
    (off) applies. Idempotent. Returns True when the row was written.
    """
    existing = run("SELECT 1 FROM system_settings WHERE key = :k", {"k": "mcp_external_access"}, fetch=True)
    if existing:
        return False
    any_user = run("SELECT 1 FROM users LIMIT 1", {}, fetch=True)
    if not any_user:
        return False
    run(
        "INSERT INTO system_settings (key, value, updated_at) VALUES (:k, :v, :t)",
        {"k": "mcp_external_access", "v": "true", "t": now_iso},
    )
    return True
