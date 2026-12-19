"""
Single source of truth for agent-referencing tables (Issue #816).

Both `routers/agents.py:delete_agent_endpoint` and
`db/agent_settings/metadata.py:rename_agent` consume the same `AGENT_REFS`
registry so the set of tables that must follow an agent's lifecycle is
declared in exactly one place. Adding a new table that references an agent
without an `AgentRef` entry fails the parity check in
`tests/unit/test_agent_cleanup_parity.py`.

Policy
------
- CASCADE: rows are deleted when the agent is deleted. Default for
  per-agent config, state, history that has no consumer once the agent is
  gone.
- KEEP: rows survive the agent's deletion. Used for tables that drive
  rolling-window or forever financial rollups keyed on something other
  than `agent_name` (e.g. `subscription_id`). The table must have its own
  retention discipline — otherwise it's a slow leak.

The current KEEP set is intentionally small:

| Table                  | Why KEEP                                       |
|------------------------|------------------------------------------------|
| schedule_executions    | Billing rollup by subscription_id; retention   |
|                        | sweep prunes terminal rows past 90d (#772).    |
| nevermined_payment_log | Forever financial record.                      |
| agent_delegations      | Forever financial record of who funded the     |
|                        | agent through Nevermined; `cascade_delete`     |
|                        | stamps `agent_deleted_at` (ent#966).           |

Rename always touches every entry (CASCADE *and* KEEP) — the row's
`agent_name` is a foreign-key value; renaming the agent must update
every reference, regardless of delete policy.

Order
-----
`AGENT_REFS` is ordered children → parent. `agent_ownership` is NOT in
the list — it's the parent row and is deleted by the caller after
`cascade_delete()` returns. This ordering is meaningful only for the
future PostgreSQL migration where FK enforcement is on by default; on
SQLite with `PRAGMA foreign_keys=OFF` (G11) the order is irrelevant.

Portability
-----------
Data access is SQLAlchemy Core (#300): the cascade/rename/orphan
functions receive a SQLAlchemy ``Connection`` and build dialect-agnostic
``delete()`` / ``update()`` / ``select()`` statements against the shared
``db/tables.py`` MetaData (tables resolved by name from the registry).
No ``?`` placeholders, no SQLite-only constructs (`datetime('now', ...)`,
`PRAGMA`, `rowid`, `sqlite_master`) — the same code runs on SQLite and
PostgreSQL. The only free-form fragment, ``extra_filter``
(``scope = 'agent'``), is ANSI SQL wrapped in ``text()`` and AND-ed into
the Core WHERE clause.

Import discipline
-----------------
Module-level imports are stdlib-only so the parity check in
``tests/unit/test_agent_cleanup_parity.py`` can ``exec_module`` this file
without the backend venv (SQLAlchemy absent). The SQLAlchemy imports are
therefore deferred into the data-access functions.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional


class Policy(str, Enum):
    """Cascade behavior on agent delete."""

    CASCADE = "cascade"  # DELETE rows when agent is deleted
    KEEP = "keep"        # Rows survive agent delete (rolling-window / forever record)


@dataclass(frozen=True)
class AgentRef:
    """One column that references an agent identifier."""

    table: str
    column: str               # "agent_name" or non-canonical (e.g. "source_agent")
    policy: Policy
    extra_filter: Optional[str] = None  # Additional WHERE clause (e.g. mcp_api_keys scope)


# -----------------------------------------------------------------------------
# Registry
# -----------------------------------------------------------------------------
#
# Order: children → parent. `agent_ownership` is the parent row and is
# managed by the caller; do not list it here.
#
# Multiple AgentRef entries per table are allowed for tables that have
# more than one agent-identifier column (agent_permissions,
# agent_event_subscriptions).
#
AGENT_REFS: List[AgentRef] = [
    # --- Sharing, scheduling, execution history ----------------------------
    AgentRef("agent_sharing",                "agent_name",        Policy.CASCADE),
    AgentRef("agent_schedules",              "agent_name",        Policy.CASCADE),
    AgentRef("schedule_executions",          "agent_name",        Policy.KEEP),
    # ent#265: binding-agent for channel report-back. KEEP mirrors the row it
    # rides on (same #772 90-day terminal-row sweep); cascade_rename touches ALL
    # refs regardless of policy, so a renamed binding agent keeps delivering.
    AgentRef("schedule_executions",          "source_channel_agent", Policy.KEEP),

    # --- Agent loops (#740 Phase 1) ----------------------------------------
    # Loop ownership lives on the TARGET agent. `agent_loops` carries a
    # second column `source_agent_name` for the initiator (audit-trail
    # only — analogous to `chat_messages.user_id`); it's intentionally
    # NOT registered here. The parity test's regex doesn't match
    # `source_agent_name`, which matches that semantic distinction.
    # `agent_loop_runs` chains via `loop_id` and is cleaned up below in
    # LINK_CHAINED_DELETES (no agent column of its own).
    AgentRef("agent_loops",                  "agent_name",        Policy.CASCADE),

    # --- Agent self-reminders (#1296) --------------------------------------
    # Ownership lives on the TARGET agent (target == source for a self-reminder).
    # CASCADE: a purged agent's pending reminders are wiped; a renamed agent's
    # follow via cascade_rename (else they'd fire against a nonexistent agent).
    # The second column `source_agent_name` (initiator provenance, audit-only)
    # is intentionally NOT registered — same as agent_loops.source_agent_name,
    # and the parity-test regex doesn't match it.
    AgentRef("agent_reminders",              "agent_name",        Policy.CASCADE),

    # --- Chat / session history --------------------------------------------
    # Children before parents for future FK-enforced Postgres migration:
    # chat_messages → chat_sessions; agent_session_messages → agent_sessions.
    AgentRef("chat_messages",                "agent_name",        Policy.CASCADE),
    AgentRef("chat_sessions",                "agent_name",        Policy.CASCADE),
    AgentRef("agent_session_messages",       "agent_name",        Policy.CASCADE),
    AgentRef("agent_sessions",               "agent_name",        Policy.CASCADE),

    # --- Workspace / client portal (ent#356) --------------------------------
    # These tables came from the entitled enterprise module, which was OUTSIDE
    # this registry — so an agent rename left its portal history keyed to the
    # old name (invisible to the client, whose thread simply emptied) and a
    # purge orphaned the rows. Moving the module into OSS core brings them under
    # the same delete/rename contract as every other agent-scoped table, and the
    # parity test is what noticed: it failed the moment the DDL landed in
    # db/schema.py. Children before parents, matching the chat pair above.
    AgentRef("enterprise_portal_messages",   "agent_name",        Policy.CASCADE),
    AgentRef("enterprise_portal_sessions",   "agent_name",        Policy.CASCADE),

    # --- Multi-agent rooms (ent#169; OSS core since ent#443) ----------------
    # Same story as the portal tables above, one module later: these came from
    # the entitled enterprise submodule, which was OUTSIDE this registry, so a
    # renamed agent stopped being woken in every room it was in (its
    # `participants` row still names the old agent, and mention resolution
    # matches against that row) and a purge orphaned participants + transcript.
    #
    # BOTH columns are POLYMORPHIC — `kind` decides whether `identity` is an
    # agent name, a user id, or a workspace client's verified email — so each
    # ref carries the `kind` predicate. Registering them unscoped would rewrite
    # a HUMAN participant whose id or email happened to equal the old agent
    # name, and on purge would delete that person's membership and messages.
    # The `extra_filter` is load-bearing, not defensive.
    #
    # The forward parity test cannot see either column: it greps DDL for
    # `agent_name|source_agent|target_agent|subscriber_agent|source_channel_agent`,
    # and `identity` is too generic a name to add to that list without matching
    # unrelated tables. `tests/unit/test_ent443_rooms_oss_core.py` pins them
    # explicitly instead — the guard is the test, not the regex.
    #
    # Children before parents, matching the chat and portal pairs above.
    # trinity#3402: what this agent's skill gate stopped in a room is about
    # this agent alone, and goes with it.
    AgentRef("room_gate_holds",              "agent_name",        Policy.CASCADE),
    AgentRef("enterprise_room_messages",     "sender_identity",   Policy.CASCADE,
             extra_filter="sender_kind = 'agent'"),
    AgentRef("enterprise_room_participants", "identity",          Policy.CASCADE,
             extra_filter="kind = 'agent'"),

    # --- Activity / notifications ------------------------------------------
    AgentRef("agent_activities",             "agent_name",        Policy.CASCADE),
    AgentRef("agent_notifications",          "agent_name",        Policy.CASCADE),

    # --- Agent-to-agent wiring ---------------------------------------------
    AgentRef("agent_permissions",            "source_agent",      Policy.CASCADE),
    AgentRef("agent_permissions",            "target_agent",      Policy.CASCADE),
    AgentRef("agent_event_subscriptions",    "subscriber_agent",  Policy.CASCADE),
    AgentRef("agent_event_subscriptions",    "source_agent",      Policy.CASCADE),
    AgentRef("agent_events",                 "source_agent",      Policy.CASCADE),

    # --- Files / shared folders --------------------------------------------
    AgentRef("agent_shared_folder_config",   "agent_name",        Policy.CASCADE),
    AgentRef("agent_shared_files",           "agent_name",        Policy.CASCADE),
    # #2582 / ent#548 — per-viewer dismissals of this agent's shares. The
    # column exists FOR this registration: the line above hard-deletes the
    # share rows without going through the revoke sweeper, so a dismissal
    # keyed on a purged share id would be orphaned forever with nothing left
    # to join it back to.
    AgentRef("portal_file_dismissals",       "agent_name",        Policy.CASCADE),
    # ent#465 — Workspace suggestion accept/dismiss rows name the agent.
    AgentRef("workspace_suggestion_feedback", "agent_name",       Policy.CASCADE),

    # --- Public links and chained tables -----------------------------------
    # Order: chained tables before agent_public_links so the link rows
    # still exist for the chained DELETEs to find. The chained tables
    # (public_link_*, public_chat_*, slack_link_connections) reference
    # agent_public_links.id, not agent_name — we delete them via JOIN.
    AgentRef("agent_public_links",           "agent_name",        Policy.CASCADE),
    AgentRef("public_user_memory",           "agent_name",        Policy.CASCADE),
    AgentRef("public_user_memory_writes",    "agent_name",        Policy.CASCADE),  # ent#637
    AgentRef("agent_memory_facts",           "agent_name",        Policy.CASCADE),  # trinity-enterprise#1022
    AgentRef("agent_memory_fact_events",     "agent_name",        Policy.CASCADE),  # trinity-enterprise#1022 journal
    AgentRef("agent_role_readiness",         "agent_name",        Policy.CASCADE),  # ent#527
    AgentRef("seat_decisions",               "agent_name",        Policy.CASCADE),  # ent#638
    AgentRef("seat_ask_class_state",         "agent_name",        Policy.CASCADE),  # ent#641

    # --- Per-agent config ---------------------------------------------------
    AgentRef("agent_git_config",             "agent_name",        Policy.CASCADE),
    AgentRef("agent_sync_state",             "agent_name",        Policy.CASCADE),
    AgentRef("agent_skills",                 "agent_name",        Policy.CASCADE),
    # ent#530 — the sets assigned to an agent follow it (delete AND rename).
    AgentRef("agent_skill_sets",             "agent_name",        Policy.CASCADE),
    # ent#596: `agent_skills.assigned_by_agent` (the agent that MADE the
    # assignment) is audit-only initiator provenance and intentionally NOT
    # registered — the `source_agent_name` precedent above. A renamed actor
    # keeps its historical name on the rows it wrote; the parity-test regex
    # does not match the column, which is that same distinction.
    AgentRef("agent_capability_grants",      "agent_name",        Policy.CASCADE),  # ent#596
    AgentRef("agent_peer_skill_grants",      "caller_agent",      Policy.CASCADE),  # ent#662
    AgentRef("agent_peer_skill_grants",      "target_agent",      Policy.CASCADE),  # ent#662
    AgentRef("agent_tags",                   "agent_name",        Policy.CASCADE),
    # #668 — latest compatibility snapshot (transient/recomputable): wipe on
    # delete, re-key on rename via this registry.
    AgentRef("agent_compatibility_results",  "agent_name",        Policy.CASCADE),

    # --- Monitoring / dashboards -------------------------------------------
    AgentRef("agent_health_checks",          "agent_name",        Policy.CASCADE),
    AgentRef("monitoring_alert_cooldowns",   "agent_name",        Policy.CASCADE),
    AgentRef("agent_dashboard_values",       "agent_name",        Policy.CASCADE),
    AgentRef("agent_dashboard_cache",        "agent_name",        Policy.CASCADE),
    # #918 — agent-published reports may hold sensitive domain payloads; wipe on
    # delete and re-key on rename so a reused agent name can't inherit another
    # tenant's reports (cross-tenant disclosure).
    AgentRef("agent_reports",                "agent_name",        Policy.CASCADE),
    AgentRef("agent_evaluations",            "agent_name",        Policy.CASCADE),
    # ent#477 — the declared metric registry. CASCADE on both halves: a purge
    # must not leave definitions addressed to a name that is gone (ent#478
    # validates incoming points against them, so a stale row would ACCEPT
    # points for a reused agent name), and a rename must carry them or the
    # agent's next reconcile mints a second full set under the new name while
    # the old set stays visible to the definitions read.
    AgentRef("metric_definitions",           "agent_name",        Policy.CASCADE),
    # ent#478 — the recorded points those definitions interpret. CASCADE for
    # the same two reasons, plus one this table makes sharper: the point
    # identity hash is `sha256(metric \0 ts \0 dims)` and deliberately
    # EXCLUDES `agent_name`, so re-keying a rename is lossless — the same
    # observation keeps the same key under the new name and cannot collide
    # with itself.
    AgentRef("metric_points",                "agent_name",        Policy.CASCADE),
    # ent#438 — the agent canvas is agent-authored output on the same footing
    # as a report: CASCADE so a purge wipes it and a rename re-keys it. The
    # rename half is load-bearing rather than tidy — `agent_name` is half the
    # PRIMARY KEY, so an unregistered table would leave the canvas addressed to
    # a name nothing resolves, and the agent's next write would silently mint a
    # SECOND canvas under the new name while the old one stayed visible.
    AgentRef("agent_canvases",               "agent_name",        Policy.CASCADE),

    # ent#554 — share links for those canvases. CASCADE for the same reason the
    # canvas itself does: a rename must carry the links (a shared URL that dies
    # because the agent was renamed is a broken promise to whoever holds it),
    # and a purge must not leave a live token addressing a canvas that is gone.
    AgentRef("agent_canvas_shares",          "agent_name",        Policy.CASCADE),

    # Per-agent MCP connector config (ent#46, OSS-core #118). The scoped
    # connector KEY is an mcp_api_keys row (scope='connector') already covered
    # by the mcp_api_keys refs below; this is the config row.
    AgentRef("enterprise_connectors",        "agent_name",        Policy.CASCADE),

    # --- Channel adapters (encrypted bot tokens — security-relevant) -------
    AgentRef("slack_channel_agents",         "agent_name",        Policy.CASCADE),
    AgentRef("slack_active_threads",         "agent_name",        Policy.CASCADE),
    AgentRef("telegram_bindings",            "agent_name",        Policy.CASCADE),
    AgentRef("whatsapp_bindings",            "agent_name",        Policy.CASCADE),
    # VoIP (VOIP-001, #1056) — bindings carry encrypted Twilio creds; both
    # must rename WITH the agent (else calls break after rename) and be wiped
    # on purge.
    AgentRef("voip_bindings",                "agent_name",        Policy.CASCADE),
    AgentRef("voip_call_logs",               "agent_name",        Policy.CASCADE),

    # --- Monetization -------------------------------------------------------
    AgentRef("nevermined_agent_config",      "agent_name",        Policy.CASCADE),
    AgentRef("nevermined_payment_log",       "agent_name",        Policy.KEEP),
    # trinity-enterprise#966 — who bound which Nevermined mandate. KEEP: the
    # row is a financial record; cascade_delete stamps `agent_deleted_at`, which
    # takes it out of the partial unique "active" index.
    AgentRef("agent_delegations",            "agent_name",        Policy.KEEP),
    AgentRef("subscription_rate_limit_events", "agent_name",      Policy.CASCADE),

    # --- Operations ---------------------------------------------------------
    AgentRef("operator_queue",               "agent_name",        Policy.CASCADE),
    # trinity-enterprise#751 — gated-skill requests. The executor column follows
    # its asks (CASCADE: the gate cancels pending asks through the ask sink
    # before the purge, so the requester is told). The requesting agent
    # (`source_agent`) is CASCADE too: a rename re-keys where the outcome is
    # sent, and a deleted requester has nobody left to tell — an ask still open
    # for it finds no record on its ending and runs nothing.
    AgentRef("skill_gate_requests",          "agent_name",        Policy.CASCADE),
    AgentRef("skill_gate_requests",          "source_agent",      Policy.CASCADE),
    # trinity-enterprise#753 — the agent's skill gate map follows it (rename
    # re-keys, purge removes). `set_by_agent` is audit-only provenance and
    # deliberately not registered (the `assigned_by_agent` precedent).
    AgentRef("agent_skill_gates",            "agent_name",        Policy.CASCADE),
    AgentRef("access_requests",              "agent_name",        Policy.CASCADE),
    # trinity-enterprise#21 — the owner's blocks on this agent's channel
    # clients: re-keyed on rename, gone on purge (a new same-name agent must
    # not inherit another owner's blocklist).
    AgentRef("channel_client_blocks",        "agent_name",        Policy.CASCADE),
    # trinity-enterprise#165 — the agent's guardrail events: re-keyed on rename,
    # gone on purge (a recycled name must not inherit another agent's refusals).
    # The retention sweep bounds them on a live agent.
    AgentRef("guardrail_events",             "agent_name",        Policy.CASCADE),

    # --- MCP keys (scope='agent' only — user/system keys are not per-agent)
    AgentRef("mcp_api_keys",                 "agent_name",        Policy.CASCADE,
             extra_filter="scope = 'agent'"),
    # Connector-scoped keys (ent#46) are also per-agent: rename WITH the agent,
    # wipe on purge. Edition-agnostic (inert in OSS-only builds — none exist),
    # and security-relevant: an orphaned connector key must not survive its agent
    # (else a future same-name agent could be reached by a leaked old snippet).
    AgentRef("mcp_api_keys",                 "agent_name",        Policy.CASCADE,
             extra_filter="scope = 'connector'"),
]


# Entitled-module agent-scoped tables (ent#46). An entitled module that owns
# an agent-scoped table (e.g. `enterprise_connectors`) registers it here so the
# OSS delete + rename paths keep its rows aligned with the agent. Empty in
# OSS-only builds. Handled via raw `text()` keyed by table NAME — NOT through
# `AGENT_REFS`, because `cascade_delete`/`cascade_rename` resolve Table objects
# from the OSS `db.tables.metadata`, which can't see a private enterprise table
# (appending one there would KeyError and break agent deletion).
EXTRA_AGENT_REFS: List[tuple] = []  # list[(table_name, agent_name_column)]
# The subset a module registered ``keep=True``: re-keyed on rename, never
# deleted by the purge cascade (a record that must stay readable after its
# agent is gone; the module withdraws what those rows authorise itself).
EXTRA_KEEP_ON_DELETE: List[tuple] = []


def register_agent_owned_table(table: str, column: str = "agent_name", *, keep: bool = False) -> None:
    """Idempotently register an entitled-module agent-scoped table so the OSS
    delete + rename paths sweep/re-key it with its agent.

    Both paths, and that is the contract rather than an implementation detail:
    this docstring promised both while ``cascade_rename`` iterated
    ``AGENT_REFS`` only (fixed in trinity-enterprise#500). It was survivable
    because the one production caller — ``db/agent_settings/metadata.py::
    rename_agent`` — carried its own copy of the sweep, which is what made it
    long-lived AND what made it dangerous: the behaviour lived in a caller, so a
    cross-repo module author reading this contract would have believed the
    shared function, and any second caller would have silently dropped it. A
    registered table left on the OLD name is not merely orphaned — the freed
    name can be taken by a new agent, which then INHERITS those rows, the
    recycled-name cross-wire ``delete_reports_to_refs`` exists to prevent one
    function below. The caller's duplicate loop was deleted when this one
    landed: one question, one place (the #1819 lesson).
    """
    if (table, column) not in EXTRA_AGENT_REFS:
        EXTRA_AGENT_REFS.append((table, column))
    if keep and (table, column) not in EXTRA_KEEP_ON_DELETE:
        EXTRA_KEEP_ON_DELETE.append((table, column))


# Chained-via-link tables: these don't have an `agent_name` column but
# their rows are owned by an agent via `agent_public_links.id` or a
# channel-binding `id`. They are not in AGENT_REFS (parity check is
# scoped to agent-name-like columns); they are cleaned up by
# `cascade_delete()` using the parent-id JOIN below.
LINK_CHAINED_DELETES: List[tuple] = [
    # (table, link-id column, parent table, parent agent column)
    ("public_link_usage",         "link_id",    "agent_public_links", "agent_name"),
    ("public_link_verifications", "link_id",    "agent_public_links", "agent_name"),
    ("public_chat_sessions",      "link_id",    "agent_public_links", "agent_name"),
    # public_chat_messages chains via public_chat_sessions.id — handled below
    ("slack_link_connections",    "link_id",    "agent_public_links", "agent_name"),
    ("telegram_chat_links",       "binding_id", "telegram_bindings",   "agent_name"),
    ("telegram_group_configs",    "binding_id", "telegram_bindings",   "agent_name"),
    ("whatsapp_chat_links",       "binding_id", "whatsapp_bindings",   "agent_name"),
    # agent_loop_runs (#740) chains via loop_id → agent_loops.agent_name.
    # Must run BEFORE the AGENT_REFS delete of agent_loops itself (the
    # main cascade loop runs LINK_CHAINED_DELETES first, then
    # AGENT_REFS — so the JOIN still resolves).
    ("agent_loop_runs",           "loop_id",    "agent_loops",         "agent_name"),
]


def _table(table: str):
    """Resolve a registry table name to its Core ``Table`` handle from the
    shared ``db/tables.py`` MetaData."""
    from .tables import metadata

    return metadata.tables[table]


def _table_exists(conn, table: str) -> bool:
    """Lightweight existence check against the live database. Uses the
    SQLAlchemy inspector so it works identically on SQLite and PostgreSQL
    (replacing the former ``sqlite_master`` query)."""
    from sqlalchemy import inspect as sa_inspect

    return sa_inspect(conn).has_table(table)


def cascade_delete(conn, agent_name: str) -> Dict[str, int]:
    """
    Delete all CASCADE-policy rows referencing this agent.

    Caller is responsible for deleting the `agent_ownership` row itself
    after this returns (parent row last). `conn` is a SQLAlchemy
    ``Connection``; the transaction is managed by the caller
    (`get_engine().begin()` commits on context exit).

    Tables absent from the connected database are silently skipped —
    test DBs with a subset of the schema, and partial-install
    instances, both work without modification.

    Returns
    -------
    Dict mapping table name (with `:column` suffix for multi-column
    tables) to rows deleted. Useful for logging / audit / backfill
    reporting.
    """
    from sqlalchemy import delete as sa_delete, select as sa_select, text as sa_text

    deleted: Dict[str, int] = {}

    # Two-hop chained delete FIRST: public_chat_messages → session →
    # link. Must run BEFORE the single-hop LINK_CHAINED_DELETES loop
    # below — that loop deletes public_chat_sessions, and then there's
    # nothing left to join through.
    if (
        _table_exists(conn, "public_chat_messages")
        and _table_exists(conn, "public_chat_sessions")
        and _table_exists(conn, "agent_public_links")
    ):
        pcm = _table("public_chat_messages")
        pcs = _table("public_chat_sessions")
        apl = _table("agent_public_links")
        inner_links = sa_select(apl.c.id).where(apl.c.agent_name == agent_name)
        inner_sessions = sa_select(pcs.c.id).where(pcs.c.link_id.in_(inner_links))
        result = conn.execute(
            sa_delete(pcm).where(pcm.c.session_id.in_(inner_sessions))
        )
        if result.rowcount > 0:
            deleted["public_chat_messages"] = result.rowcount

    # Single-hop chained link tables — they reference rows we're about
    # to delete from agent_public_links / telegram_bindings / etc.
    for table, link_col, parent_table, parent_col in LINK_CHAINED_DELETES:
        if not (_table_exists(conn, table) and _table_exists(conn, parent_table)):
            continue
        child = _table(table)
        parent = _table(parent_table)
        inner = sa_select(parent.c.id).where(parent.c[parent_col] == agent_name)
        result = conn.execute(
            sa_delete(child).where(child.c[link_col].in_(inner))
        )
        if result.rowcount > 0:
            deleted[table] = result.rowcount

    # Main CASCADE loop
    for ref in AGENT_REFS:
        if ref.policy != Policy.CASCADE:
            continue
        if not _table_exists(conn, ref.table):
            continue
        tbl = _table(ref.table)
        stmt = sa_delete(tbl).where(tbl.c[ref.column] == agent_name)
        if ref.extra_filter:
            stmt = stmt.where(sa_text(ref.extra_filter))
        result = conn.execute(stmt)
        if result.rowcount > 0:
            key = f"{ref.table}:{ref.column}" if _multi_column(ref.table) else ref.table
            deleted[key] = deleted.get(key, 0) + result.rowcount

    # trinity-enterprise#966 — the agent's kept delegation rows stop counting as
    # active: they must never block the organization's DELETE or a later agent
    # that reuses the name.
    if _table_exists(conn, "agent_delegations"):
        from sqlalchemy import update as sa_update
        from utils.helpers import utc_now_iso

        ad = _table("agent_delegations")
        result = conn.execute(
            sa_update(ad)
            .where(ad.c.agent_name == agent_name, ad.c.agent_deleted_at.is_(None))
            .values(agent_deleted_at=utc_now_iso())
        )
        if result.rowcount and result.rowcount > 0:
            deleted["agent_delegations:stamped"] = result.rowcount

    # Entitled-module agent-scoped tables (ent#46), resolved by NAME via raw
    # text() — these aren't in the OSS metadata, so `_table()` can't build a
    # statement for them. Table/column come from code (not user input); the
    # agent name is bound. Absent tables (OSS-only / partial installs) skipped.
    for table, column in EXTRA_AGENT_REFS:
        if (table, column) in EXTRA_KEEP_ON_DELETE or not _table_exists(conn, table):
            continue
        result = conn.execute(
            sa_text(f"DELETE FROM {table} WHERE {column} = :name"),
            {"name": agent_name},
        )
        if result.rowcount and result.rowcount > 0:
            deleted[table] = deleted.get(table, 0) + result.rowcount

    # Org-overlay reporting refs (trinity-enterprise#305): `reports-to-<name>`
    # tag VALUES on OTHER agents' rows. The AGENT_REFS row cascade above only
    # removes this agent's own tag rows; without this sweep a dangling ref
    # would silently re-attach to an unrelated agent that reuses the name
    # after the retention window frees it.
    from .tags import delete_reports_to_refs

    refs = delete_reports_to_refs(conn, agent_name)
    if refs:
        deleted["agent_tags:reports_to_refs"] = refs

    return deleted


def cascade_rename(conn, old_name: str, new_name: str) -> Dict[str, int]:
    """
    Update every agent reference from `old_name` to `new_name`.

    Touches every entry in `AGENT_REFS` regardless of policy — rename is
    a column-value update; the delete policy doesn't apply. Chained-link
    tables don't carry `agent_name` so no rename pass needed for them.

    `EXTRA_AGENT_REFS` (entitled-module agent-scoped tables, ent#46) is swept
    too, by NAME via raw `text()` for the same reason the delete path does: a
    private table is absent from the OSS metadata, so `_table()` cannot build a
    statement for it.

    Caller is responsible for renaming `agent_ownership` itself and
    handling the uniqueness check on the destination name.
    """
    from sqlalchemy import text as sa_text, update as sa_update

    updated: Dict[str, int] = {}

    for ref in AGENT_REFS:
        if not _table_exists(conn, ref.table):
            continue
        tbl = _table(ref.table)
        stmt = (
            sa_update(tbl)
            .where(tbl.c[ref.column] == old_name)
            .values({ref.column: new_name})
        )
        if ref.extra_filter:
            stmt = stmt.where(sa_text(ref.extra_filter))
        result = conn.execute(stmt)
        if result.rowcount > 0:
            key = f"{ref.table}:{ref.column}" if _multi_column(ref.table) else ref.table
            updated[key] = updated.get(key, 0) + result.rowcount

    # Entitled-module agent-scoped tables (ent#46) — same NAME-keyed raw text()
    # the delete path uses, for the same reason (not in the OSS metadata). Table
    # and column come from code; both agent names are bound. Absent tables
    # (OSS-only / partial installs) are skipped.
    for table, column in EXTRA_AGENT_REFS:
        if not _table_exists(conn, table):
            continue
        result = conn.execute(
            sa_text(f"UPDATE {table} SET {column} = :new WHERE {column} = :old"),
            {"new": new_name, "old": old_name},
        )
        if result.rowcount and result.rowcount > 0:
            updated[table] = updated.get(table, 0) + result.rowcount

    return updated


def _multi_column(table: str) -> bool:
    """True if `table` appears in AGENT_REFS with more than one column."""
    seen: set = set()
    for ref in AGENT_REFS:
        if ref.table == table:
            seen.add(ref.column)
    return len(seen) > 1


# Convenience accessors for parity test --------------------------------------

def registered_columns() -> List[tuple]:
    """Return (table, column) pairs in registration order."""
    return [(r.table, r.column) for r in AGENT_REFS]
