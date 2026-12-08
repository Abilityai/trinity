"""
SQLAlchemy Core table definitions (#300) — QUERY-LAYER handles.

AUTO-DERIVED from db/schema.py (the single DDL source of truth) by
reflecting the sqlite schema it produces. These Table objects are used
ONLY to build dialect-agnostic queries in the migrated db/*.py modules
(table.c.<col>); schema CREATION is owned by schema.py on both backends
(init_schema for sqlite, init_schema_postgres for PostgreSQL). Column
types are coarse (Integer/Float/Text) — sufficient for query building and
matching the sqlite storage classes. Regenerate when schema.py changes.

ONE deliberate exception (ent#366 review): an index that carries a RULE rather
than a performance characteristic is declared here too. `migrations/env.py`
autogenerates against this MetaData, so an index it does not know about is
proposed for DROP by the first `--autogenerate` run — harmless for a
performance index, and for `idx_agent_evaluations_rating_target` it would
silently turn "one rating per person per thing" into "one row per click".
"""

from sqlalchemy import BigInteger, Column, Float, ForeignKey, Index, JSON, LargeBinary, MetaData, PrimaryKeyConstraint, Table, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy import Integer as _Integer
from sqlalchemy.types import TypeDecorator


class Integer(TypeDecorator):
    """INTEGER column that coerces Python bool -> 0/1 on bind (#300).

    Many INTEGER columns store booleans (enabled, is_*, *_mode, ...). SQLite
    silently accepts Python True/False for an INTEGER column, but PostgreSQL
    (psycopg2) renders them as SQL boolean and rejects assignment into an
    integer column (DatatypeMismatch). Coercing bool->int in the bind
    processor fixes the whole class of bug at the binding layer, on both
    backends, so call sites can keep passing Python bools as the pre-#300
    sqlite3 code did.
    """

    impl = _Integer
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if isinstance(value, bool):
            return int(value)
        return value


metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("username", Text),
    Column("password_hash", Text),
    Column("role", Text),
    Column("auth0_sub", Text),
    Column("name", Text),
    Column("picture", Text),
    Column("email", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
    Column("last_login", Text),
    Column("suspended_at", Text),
    Column("github_pat_encrypted", Text),  # ent#162 — per-user GitHub PAT (AES-256-GCM envelope)
    # ent#720 — a sign-in email belongs to ONE account. Declared here, not only
    # in schema.py/Alembic, so autogenerate (#746) must not propose dropping it.
    Index(
        "idx_users_email_unique",
        text("lower(email)"),
        unique=True,
        sqlite_where=text("email IS NOT NULL"),
        postgresql_where=text("email IS NOT NULL"),
    ),
)

subscription_credentials = Table(
    "subscription_credentials",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text),
    Column("encrypted_credentials", Text),
    Column("subscription_type", Text),
    Column("rate_limit_tier", Text),
    Column("owner_id", Integer),
    Column("created_at", Text),
    Column("updated_at", Text),
)

agent_ownership = Table(
    "agent_ownership",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("agent_name", Text),
    Column("owner_id", Integer),
    Column("created_at", Text),
    Column("is_system", Integer),
    Column("use_platform_api_key", Integer),
    Column("autonomy_enabled", Integer),
    Column("memory_limit", Text),
    Column("cpu_limit", Text),
    Column("full_capabilities", Integer),
    Column("read_only_mode", Integer),
    Column("read_only_config", Text),
    Column("subscription_id", Text),
    Column("max_parallel_tasks", Integer),
    Column("execution_timeout_seconds", Integer),
    Column("avatar_identity_prompt", Text),
    Column("avatar_updated_at", Text),
    Column("is_default_avatar", Integer),
    Column("require_email", Integer),
    Column("open_access", Integer),
    Column("max_backlog_depth", Integer),
    Column("group_auth_mode", Text),
    Column("voice_system_prompt", Text),
    Column("voice_name", Text),
    Column("public_channel_model", Text),  # #894: per-agent public-channel model override (NULL = platform default)
    Column("default_model", Text),  # ent#1202: the agent's own model for turns that name none (NULL = platform default)
    Column("public_channel_system_prompt", Text),  # #1205: per-agent public/channel custom instructions
    Column("guardrails_config", Text),
    Column("file_sharing_enabled", Integer),
    Column("circuit_breaker_enabled", Integer),
    Column("mcp_exposed", Integer),
    Column("a2a_exposed", Integer),                # ent#157: A2A inbound-server exposure opt-in (default OFF)
    Column("a2a_scope", Text, server_default="public"),          # inert since ent#885; drop under #746
    Column("a2a_keyless_internal", Integer, server_default="1"),  # inert since ent#885; drop under #746
    # ent#329: an operator answer re-triggers the agent. Per-AGENT and not
    # per-request, so hosting asks cannot hand a client a spend button (ent#430
    # AC #3). Default ON since abilityai/trinity-enterprise#1108; the owner's OFF is 0.
    Column("operator_resume_enabled", Integer),         # tri-state since abilityai/trinity-enterprise#1108: NULL = platform default (on), 0 = owner OFF, 1 = owner ON
    # ent#1102: tri-state wake-on-ending override. NULL = follow the instance
    # default (``wake_on_ending_default``, ON), 0 = never wake, 1 = always wake.
    # Nullable BY DESIGN: a NULL is "no opinion", which an INTEGER DEFAULT 0
    # could not express — and telling "never set" from "the owner said off" is
    # the whole reason the default could be flipped on without erasing intent.
    Column("wake_on_ending", Integer),
    Column("memory_opt_out", Integer),             # trinity-enterprise#1022: per-agent retrieval-memory opt-out (default 0)
    Column("tts_voice_replies_enabled", Integer),  # epic #24/#25: outbound voice-out toggle (shared agent-level)
    Column("tts_voice_id", Text),                  # epic #24/#25: ElevenLabs voice id for spoken replies
    Column("tts_voice_telegram_enabled", Integer),   # ent#117: per-channel voice-allowed flag
    Column("tts_voice_slack_enabled", Integer),      # ent#117: per-channel voice-allowed flag
    Column("tts_voice_whatsapp_enabled", Integer),   # ent#117: per-channel voice-allowed flag
    Column("deleted_at", Text),
    Column("is_ephemeral", Integer),               # trinity-enterprise#69: 1 = ghost agent (budgeted, hard-discarded)
    Column("ephemeral_max_executions", Integer),   # trinity-enterprise#69: NULL = no exec budget
    Column("ephemeral_expires_at", Text),          # trinity-enterprise#69: ALWAYS set for ghosts (no immortal ghost)
    Column("spawned_by_agent", Text),              # trinity-enterprise#69 Part 2: parent agent name (provenance)
    Column("spawned_by_key_id", Text),             # trinity-enterprise#69 Part 2: parent MCP key id (stable identity)
    Column("volume_base_name", Text),              # #1664: data-volume identity (NULL = agent_name); frozen at rename
    Column("display_label", Text),                 # ent#181: human-facing name (NULL = render agent_name); slug never moves
)

agent_sharing = Table(
    "agent_sharing",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("agent_name", Text),
    Column("shared_with_email", Text),
    Column("shared_by_id", Integer),
    Column("created_at", Text),
    Column("allow_proactive", Integer),
)

mcp_api_keys = Table(
    "mcp_api_keys",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text),
    Column("description", Text),
    Column("key_prefix", Text),
    Column("key_hash", Text),
    Column("created_at", Text),
    Column("last_used_at", Text),
    Column("usage_count", Integer),
    Column("is_active", Integer),
    Column("user_id", Integer),
    Column("agent_name", Text),
    Column("scope", Text),
)

# Per-agent MCP connector config (ent#46; OSS-core since #118). One row per agent:
# `enabled` + `exposed_playbooks` (JSON array of playbook names; NULL = all
# user_invocable). The scoped connector KEY is a row in `mcp_api_keys`
# (scope='connector'), not here. Name kept from the enterprise era so existing
# installs adopt their data with zero migration.
enterprise_connectors = Table(
    "enterprise_connectors",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("enabled", Integer),
    Column("exposed_playbooks", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
)

email_whitelist = Table(
    "email_whitelist",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("email", Text),
    Column("added_by", Text),
    Column("added_at", Text),
    Column("source", Text),
    Column("default_role", Text),
)

email_login_codes = Table(
    "email_login_codes",
    metadata,
    Column("id", Text, primary_key=True),
    Column("email", Text),
    Column("code", Text),
    Column("created_at", Text),
    Column("expires_at", Text),
    Column("verified", Integer),
    Column("used_at", Text),
    Column("purpose", Text),  # ent#720: NULL = sign-in; 'email_bind:<user id>'
)

agent_schedules = Table(
    "agent_schedules",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("name", Text),
    Column("cron_expression", Text),
    Column("message", Text),
    Column("enabled", Integer),
    Column("timezone", Text),
    Column("description", Text),
    Column("owner_id", Integer),
    Column("created_at", Text),
    Column("updated_at", Text),
    Column("last_run_at", Text),
    Column("next_run_at", Text),
    Column("timeout_seconds", Integer),
    Column("allowed_tools", Text),
    Column("model", Text),
    Column("max_retries", Integer),
    Column("retry_delay_seconds", Integer),
    Column("validation_enabled", Integer),
    Column("validation_prompt", Text),
    Column("validation_timeout_seconds", Integer),
    Column("webhook_token", Text),
    Column("webhook_enabled", Integer),
    Column("webhook_secret_encrypted", Text),  # ent#77: AES-256-GCM HMAC secret
    Column("webhook_auth_enabled", Integer),    # ent#77: gate signature verify
    # ent#498 — nullable, no backfill; see db/schema.py for the contract.
    Column("deliver_to_workspace_email", Text),
    # ent#1391 — nullable, no backfill; see db/schema.py for the contract.
    Column("email_results_user_id", Integer),
    Column("email_results_error", Text),
    Column("email_results_error_at", Text),
    Column("deleted_at", Text),
)

schedule_executions = Table(
    "schedule_executions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("schedule_id", Text),
    Column("agent_name", Text),
    Column("status", Text),
    Column("started_at", Text),
    Column("completed_at", Text),
    Column("duration_ms", Integer),
    Column("message", Text),
    Column("response", Text),
    Column("error", Text),
    Column("triggered_by", Text),
    Column("context_used", Integer),
    Column("context_max", Integer),
    Column("cost", Float),
    Column("tool_calls", Text),
    Column("execution_log", Text),
    Column("model_used", Text),
    Column("subscription_id", Text),
    Column("attempt_number", Integer),
    Column("retry_of_execution_id", Text),
    Column("retry_scheduled_at", Text),
    Column("business_status", Text),
    Column("validated_at", Text),
    Column("validation_execution_id", Text),
    Column("validates_execution_id", Text),
    Column("compact_metadata", Text),
    Column("turn_integrity", Text),
    Column("source_user_id", Integer),
    Column("source_user_email", Text),
    Column("source_agent_name", Text),
    Column("source_mcp_key_id", Text),
    Column("source_mcp_key_name", Text),
    Column("claude_session_id", Text),
    Column("queued_at", Text),
    Column("backlog_metadata", Text),
    Column("fan_out_id", Text),
    # #2524: the CALLER's subtask id within a fan-out batch. The aggregate
    # is a query over `fan_out_id` now, so the id the caller keyed its tasks
    # by has to live on the row — it used to be a dict key in the service's
    # process, which no async batch or status endpoint can reach.
    Column("fan_out_task_id", Text),
    Column("retry_count", Integer),
    Column("loop_id", Text),
    Column("claim_token", Text),  # #1081 Phase 0 — dark pull-coordination columns
    Column("lease_expires_at", Text),  # ISO-8601 UTC; unused until pull phases
    Column("claimed_by_worker", Text),
    # #1081 Phase 3 (#429/#1402) — lease-reaper re-delivery counter. DISTINCT from
    # retry_count (#678 reader-race). Incremented on each lease-expired re-queue;
    # at MAX_REDELIVERY the row is poison-parked to the operator queue.
    Column("redelivery_count", Integer),
    Column("source_channel", Text),           # ent#117: originating channel for voice-reply delivery
    Column("source_channel_chat_id", Text),   # ent#117: channel destination (chat/channel id)
    Column("source_channel_thread", Text),    # ent#117: channel thread id (nullable)
    # ent#265: binding-agent for channel report-back — the agent whose channel
    # binding owns this execution's INHERITED context (NULL = executing agent).
    Column("source_channel_agent", Text),
    # ent#457 review: WHICH human the channel context belongs to. Only the
    # portal leg reads it today — see `_resolve_portal`'s recipient check.
    Column("source_channel_client", Text),
    Column("source_host", Text),                   # ent#838: a keyless trusted-network A2A caller's address
    # ent#555 — the canvas the user had open for this turn (context, not authority).
    Column("open_canvas_id", Text),
    # #2806 — agent-to-agent hops from a non-agent root; NULL = root (0).
    Column("chain_depth", Integer),
    # #2843 — the conversation this turn continues. Declared here, not only in
    # schema.py/Alembic: the unique index IS the one-turn-per-conversation rule
    # (the pull claim relies on its IntegrityError), so autogenerate must not
    # propose dropping it.
    Column("conversation_key", Text),
    Column("a2a_caller_identity", Text),
    Index(
        "idx_executions_one_running_turn",
        "agent_name", "conversation_key",
        unique=True,
        sqlite_where=text("status = 'running' AND conversation_key IS NOT NULL"),
        postgresql_where=text("status = 'running' AND conversation_key IS NOT NULL"),
    ),
    # #3380 — the /chat thread this turn answers; NULL = not a /chat turn.
    Column("chat_session_id", Text),
    # ent#1225 — the platform-recorded turn this row continues; NULL = none.
    Column("continues_execution_id", Text),
)

agent_loops = Table(
    "agent_loops",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("message_template", Text),
    Column("max_runs", Integer),
    Column("stop_signal", Text),
    Column("delay_seconds", Integer),
    Column("timeout_per_run", Integer),
    Column("max_duration_seconds", Integer),  # #1156 — wall-clock deadline
    Column("max_cost_usd", Float),  # #1155 — per-loop USD cost budget
    Column("no_progress_threshold", Integer),  # #1157 — doom-loop detection (NULL = disabled)
    Column("on_failure", Text),  # #1167 — failure policy: 'abort' | 'continue'
    Column("max_consecutive_failures", Integer),  # #1167 — continue-mode circuit breaker
    Column("model", Text),
    Column("allowed_tools", Text),
    Column("status", Text),
    Column("runs_completed", Integer),
    Column("failed_runs", Integer),
    Column("stop_reason", Text),
    Column("last_response", Text),
    Column("error", Text),
    Column("started_by_user_id", Integer),
    Column("started_by_user_email", Text),
    Column("source_agent_name", Text),
    Column("source_mcp_key_id", Text),
    Column("source_mcp_key_name", Text),
    Column("created_at", Text),
    Column("started_at", Text),
    Column("completed_at", Text),
    # #2523 — the two pieces of runner-local state that had no durable home once
    # the in-process `for` loop was deleted. Everything else the runner held is
    # already persisted here or derivable from `agent_loop_runs`.
    Column("next_run_at", Text),        # ISO-Z; NULL = not waiting on a delay
    Column("stop_requested_at", Text),  # ISO-Z; replaces the in-memory should_stop
    # #2973 — the starter's inherited chain depth, stamped on every iteration row.
    Column("chain_depth", Integer),
)

agent_loop_runs = Table(
    "agent_loop_runs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("loop_id", Text),
    Column("run_number", Integer),
    Column("execution_id", Text),
    Column("status", Text),
    Column("response", Text),
    Column("error", Text),
    Column("cost", Float),
    Column("duration_ms", Integer),
    Column("started_at", Text),
    Column("completed_at", Text),
)

# Agent self-reminders (#1296). Columns MUST byte-match the DDL in
# db/schema.py / db/migrations.py / 0028_agent_reminders (schema-parity does NOT
# import tables.py — the live select() accessor test in tests/unit is the guard).
agent_reminders = Table(
    "agent_reminders",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("message", Text),
    Column("fire_at", Text),
    Column("status", Text),
    Column("model", Text),
    Column("timeout_seconds", Integer),
    Column("allowed_tools", Text),
    Column("owner_id", Integer),
    Column("created_by_email", Text),
    Column("source_agent_name", Text),
    Column("source_mcp_key_id", Text),
    Column("execution_id", Text),
    Column("fire_attempts", Integer),
    Column("firing_at", Text),
    Column("error", Text),
    Column("created_at", Text),
    Column("fired_at", Text),
    Column("cancelled_at", Text),
)

chat_sessions = Table(
    "chat_sessions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("user_id", Integer),
    Column("user_email", Text),
    Column("started_at", Text),
    Column("last_message_at", Text),
    Column("message_count", Integer),
    Column("total_cost", Float),
    Column("total_context_used", Integer),
    Column("total_context_max", Integer),
    Column("status", Text),
    Column("subscription_id", Text),
    # #3127: the Claude session a pulled /chat turn resumes.
    Column("cached_claude_session_id", Text),
)

chat_messages = Table(
    "chat_messages",
    metadata,
    Column("id", Text, primary_key=True),
    Column("session_id", Text),
    Column("agent_name", Text),
    Column("user_id", Integer),
    Column("user_email", Text),
    Column("role", Text),
    Column("content", Text),
    Column("timestamp", Text),
    Column("cost", Float),
    Column("context_used", Integer),
    Column("context_max", Integer),
    Column("tool_calls", Text),
    Column("execution_time_ms", Integer),
    Column("source", Text),
    Column("subscription_id", Text),
    Column("output_tokens", Integer),
)

agent_sessions = Table(
    "agent_sessions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("user_id", Integer),
    Column("user_email", Text),
    Column("started_at", Text),
    Column("last_message_at", Text),
    Column("message_count", Integer),
    Column("total_cost", Float),
    Column("total_context_used", Integer),
    Column("total_context_max", Integer),
    Column("status", Text),
    Column("subscription_id", Text),
    Column("cached_claude_session_id", Text),
    Column("last_resume_at", Text),
    Column("consecutive_resume_failures", Integer),
    Column("compact_count", Integer),
)

agent_session_messages = Table(
    "agent_session_messages",
    metadata,
    Column("id", Text, primary_key=True),
    Column("session_id", Text),
    Column("agent_name", Text),
    Column("user_id", Integer),
    Column("user_email", Text),
    Column("role", Text),
    Column("content", Text),
    Column("timestamp", Text),
    Column("cost", Float),
    Column("context_used", Integer),
    Column("context_max", Integer),
    Column("cache_read_tokens", Integer),
    Column("tool_calls", Text),
    Column("execution_time_ms", Integer),
    Column("claude_session_id", Text),
    Column("compact_metadata", Text),
)

agent_activities = Table(
    "agent_activities",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("activity_type", Text),
    Column("activity_state", Text),
    Column("parent_activity_id", Text),
    Column("started_at", Text),
    Column("completed_at", Text),
    Column("duration_ms", Integer),
    Column("user_id", Integer),
    Column("triggered_by", Text),
    Column("related_chat_message_id", Text),
    Column("related_execution_id", Text),
    Column("details", Text),
    Column("error", Text),
    Column("created_at", Text),
)

# --- Workspace / client portal (ent#356) ------------------------------------
# Moved out of the entitled enterprise module. They are in this MetaData — where
# the enterprise copies deliberately were not — because `db/agent_cleanup.py`
# resolves every AGENT_REFS entry through it, and both tables carry an
# `agent_name` that must follow a rename and be cleaned on a purge. Registering
# the refs without the Table handles is a KeyError at rename time, which is how
# this was caught.
#
# The `enterprise_` prefix is retained history — see `client_portal/__init__.py`.
enterprise_portal_sessions = Table(
    "enterprise_portal_sessions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("client_email", Text),
    Column("title", Text),
    Column("created_at", Text),
    Column("last_message_at", Text),
    Column("message_count", Integer),
    # ent#358 — resume state, mirroring agent_sessions: the Workspace thread
    # reattaches to its Claude session instead of replaying history as text.
    Column("cached_claude_session_id", Text),
    Column("last_resume_at", Text),
    Column("consecutive_resume_failures", Integer),
    # ent#473 — NULL (derived fallback / pre-#473) | 'generated' | 'user'.
    Column("title_source", Text),
    # ent#523 — the pinned Main chat (exactly one live row per pair; the
    # partial unique index in schema.py is the enforcement) and the Reset
    # tombstone that retires one. NULL `archived_at` = live.
    Column("is_main", Integer),
    Column("archived_at", Text),
)

enterprise_portal_messages = Table(
    "enterprise_portal_messages",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("client_email", Text),
    Column("session_id", Text),
    Column("role", Text),
    Column("content", Text),
    Column("cost", Float),
    Column("created_at", Text),
    Column("source", Text),         # ent#534: NULL typed | 'voice'
    Column("voice_call_id", Text),  # ent#534: groups one voice call's rows
    Column("attachments", Text),    # #3265: JSON list on a user turn
    Column("execution_id", Text),   # #3166: the turn that wrote the row
    Column("gate_hold", Text),      # #3402: held/refused by the gate — never replayed
)

# ent#359 — per-user star + read cursor for a Workspace chat of either kind
# (`thread` = enterprise_portal_sessions, `room` = the shared_sessions
# room). Separate from the chat row because a room is shared between users and a
# star is not; see db/schema.py for the full rationale.
enterprise_portal_chat_state = Table(
    "enterprise_portal_chat_state",
    metadata,
    Column("client_email", Text, primary_key=True),
    Column("chat_kind", Text, primary_key=True),
    Column("chat_id", Text, primary_key=True),
    Column("starred_at", Text),
    Column("last_read_at", Text),
    Column("updated_at", Text),
)

enterprise_client_blocks = Table(
    "enterprise_client_blocks",
    metadata,
    Column("email", Text, primary_key=True),
    Column("blocked_at", Text),
    Column("blocked_by_id", Text),
    Column("blocked_by_email", Text),
    Column("reason", Text),
)


# Multi-agent rooms — OSS core since ent#443 (engine: ent#169). The
# `enterprise_` prefix is retained history, same as the portal tables above.
enterprise_rooms = Table(
    "enterprise_rooms",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text),
    Column("topic", Text),
    Column("created_by", Text),
    Column("status", Text),
    Column("stop_reason", Text),
    Column("max_messages", Integer),
    Column("max_cost_usd", Float),
    Column("expires_at", Text),
    Column("created_at", Text),
    Column("closed_at", Text),
)

enterprise_room_participants = Table(
    "enterprise_room_participants",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("room_id", Text),
    Column("kind", Text),
    Column("identity", Text),
    Column("role", Text),
    Column("joined_at", Text),
    Column("left_at", Text),
    Column("last_read_seq", Integer),
    Column("cached_session_id", Text),
    Column("consecutive_resume_failures", Integer),
    Column("visible_from_seq", Integer),
)

enterprise_room_messages = Table(
    "enterprise_room_messages",
    metadata,
    Column("id", Text, primary_key=True),
    Column("room_id", Text),
    Column("seq", Integer),
    Column("sender_kind", Text),
    Column("sender_identity", Text),
    # What the row is: message | system | chain_paused | chain_continued (#4302).
    # `sender_kind` says who wrote it; readers key on that, not on `kind`.
    Column("kind", Text),
    Column("mentions", Text),
    Column("content", Text),
    Column("execution_id", Text),
    Column("created_at", Text),
)

# trinity#3402 — the room messages one agent's skill gate stopped (DDL comment
# in db/schema.py). The primary key is the ON CONFLICT target of the write.
room_gate_holds = Table(
    "room_gate_holds",
    metadata,
    Column("room_id", Text, primary_key=True),
    Column("agent_name", Text, primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("gate_hold", Text, nullable=False),
    Column("created_at", Text, nullable=False),
)


agent_canvas_shares = Table(
    # ent#554 — one share link for one canvas. Separate from
    # `agent_public_links` on purpose; see the DDL comment in db/schema.py.
    "agent_canvas_shares",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("canvas_id", Text),
    Column("token", Text),
    Column("scope", Text),
    Column("created_by", Text),
    Column("created_at", Text),
    Column("expires_at", Text),
    Column("revoked_at", Text),
    Column("last_viewed_at", Text),
    Column("view_count", Integer),
)

agent_canvases = Table(
    # ent#438 — a durable, addressable surface an agent renders onto and
    # UPDATES. Composite PK (agent_name, canvas_id): the write is an upsert,
    # not an append, which is the whole difference from `agent_reports`.
    "agent_canvases",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("canvas_id", Text, primary_key=True),
    Column("title", Text),
    Column("blocks", Text),
    # 'operator' (default) | 'roster' — a validated column, never a key inside
    # `blocks`, so a prompt-injected agent cannot decide who reads it.
    Column("audience", Text),
    Column("schema_version", Integer),
    Column("created_at", Text),
    Column("updated_at", Text),
    Column("updated_by_execution_id", Text),
    # ent#537 — starter layout by name; NULL = stacked.
    Column("template", Text),
    # ent#553 — a human's pin, so the pile stays navigable. Never agent-written.
    Column("pinned", Integer),
)

user_ui_preferences = Table(
    # ent#413 — generic per-user UI preference record; (user_id, key) → JSON
    # object. Per-key `updated_at` is the compare-and-set base for PUT.
    "user_ui_preferences",
    metadata,
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("key", Text, primary_key=True),
    Column("value_json", Text),
    Column("updated_at", Text),
)

agent_reports = Table(
    "agent_reports",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("user_id", Integer),
    Column("report_type", Text),
    Column("title", Text),
    Column("payload", Text),
    Column("display_hint", Text),
    Column("schema_version", Integer),
    Column("period_start", Text),
    Column("period_end", Text),
    Column("created_at", Text),
    # ent#365 — audience + the chat it was produced in. Both nullable: NULL
    # means "operator-only" and "not tied to a chat" respectively, which is
    # exactly what every pre-existing row meant.
    Column("addressed_to_email", Text),
    Column("portal_session_id", Text),
)

product_events = Table(
    # Local product-event capture — activation funnel, Tier-1 (ent#184).
    # Local-only, default-on, zero egress. INTEGER autoincrement PK.
    "product_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("installation_id", Text),
    Column("event_type", Text),
    Column("event_context", Text),
    Column("created_at", Text),
)

agent_evaluations = Table(
    "agent_evaluations",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("execution_id", Text),
    Column("archetype", Text),
    Column("completion", Integer),
    Column("quality", Float),
    Column("checks_json", Text),
    Column("judge_json", Text),
    Column("evaluator", Text),
    Column("created_at", Text),
    # ent#366 — the rated object, the client's optional words, and when the
    # rating last changed. All nullable: every row written before this is a
    # graded run, not a click.
    Column("target_kind", Text),
    Column("target_id", Text),
    Column("comment", Text),
    Column("updated_at", Text),
    # ent#366 review — declared HERE, not only in schema.py/Alembic, because
    # this one is not a performance index: it IS the "one rating per person per
    # thing" rule, and `upsert_workspace_rating` relies on the IntegrityError it
    # raises. `migrations/env.py` autogenerates against this MetaData, so an
    # index the model does not know about is proposed for DROP by the first
    # `alembic revision --autogenerate` anyone runs — and accepting that turns
    # the rule into "one row per click": no error, no failing test, just a tally
    # that counts clicks. Partial, matching the DDL exactly, so the NULL-target
    # rows a Tier-0 grading pass writes are unaffected.
    Index(
        "idx_agent_evaluations_rating_target",
        "evaluator", "target_kind", "target_id",
        unique=True,
        sqlite_where=text("target_id IS NOT NULL"),
        postgresql_where=text("target_id IS NOT NULL"),
    ),
)

agent_notifications = Table(
    "agent_notifications",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("notification_type", Text),
    Column("title", Text),
    Column("message", Text),
    Column("priority", Text),
    Column("category", Text),
    Column("metadata", Text),
    Column("status", Text),
    Column("created_at", Text),
    Column("acknowledged_at", Text),
    Column("acknowledged_by", Text),
)

agent_permissions = Table(
    "agent_permissions",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("source_agent", Text),
    Column("target_agent", Text),
    Column("created_at", Text),
    Column("created_by", Text),
)

agent_shared_folder_config = Table(
    "agent_shared_folder_config",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("expose_enabled", Integer),
    Column("consume_enabled", Integer),
    Column("created_at", Text),
    Column("updated_at", Text),
)

agent_shared_files = Table(
    "agent_shared_files",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("filename", Text),
    Column("stored_filename", Text),
    Column("size_bytes", Integer),
    Column("mime_type", Text),
    Column("download_token", Text),
    Column("created_by", Text),
    Column("created_at", Text),
    Column("expires_at", Text),
    Column("revoked_at", Text),
    Column("one_time", Integer),
    Column("consumed_at", Text),
    Column("download_count", Integer),
    Column("last_downloaded_at", Text),
    # ent#549 — who the file is FOR. Decided by the platform from the turn the
    # share came from (`services/turn_audience.py`), or named by the agent and
    # checked against its roster. NULL email AND NULL channel = the owner only,
    # which is also what every row from before these columns means.
    Column("addressed_to_email", Text),
    # The channel identity (`whatsapp:+…`, `telegram:<chat>`). DISPLAY ONLY — the
    # owner's panel shows it; no reader ever filters on it.
    Column("addressed_to_channel", Text),
    # How the addressee was decided: turn | override | channel | none |
    # ambiguous. NULL = a row that predates the column.
    Column("audience_source", Text),
)

# #2582 / ent#548 — a Workspace viewer removes an agent-shared file from THEIR
# list without revoking the share. Since ent#549 a file has an addressee, so
# this is a preference over the viewer's OWN files; onward sharing (ent#633)
# is what will make it a per-viewer layer over a shared row again.
#
# `agent_name` is load-bearing, not decoration: `agent_shared_files` is
# registered CASCADE in `db/agent_cleanup.py`, so deleting an agent hard-deletes
# its share rows WITHOUT going through the revoke sweeper — every dismissal
# keyed on those ids would be orphaned forever. It is also what keeps the table
# inside the cleanup parity guard rather than sidestepping it.
portal_file_dismissals = Table(
    "portal_file_dismissals",
    metadata,
    Column("client_email", Text, primary_key=True),
    Column("file_id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("dismissed_at", Text),
)

workspace_suggestion_feedback = Table(
    "workspace_suggestion_feedback",
    metadata,
    Column("client_email", Text, primary_key=True),
    Column("agent_name", Text, primary_key=True),
    Column("suggestion_key", Text, primary_key=True),
    Column("surface", Text),
    Column("source", Text),
    Column("dismissed_at", Text),
    Column("dismissed_fingerprint", Text),
    Column("accepted_at", Text),
    Column("accept_count", Integer),
    Column("updated_at", Text),
)

system_settings = Table(
    "system_settings",
    metadata,
    Column("key", Text, primary_key=True),
    Column("value", Text),
    Column("updated_at", Text),
)

agent_public_links = Table(
    "agent_public_links",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("token", Text),
    Column("created_by", Text),
    Column("created_at", Text),
    Column("expires_at", Text),
    Column("enabled", Integer),
    Column("name", Text),
    Column("require_email", Integer),
    Column("type", Text),
)

public_link_verifications = Table(
    "public_link_verifications",
    metadata,
    Column("id", Text, primary_key=True),
    Column("link_id", Text),
    Column("email", Text),
    Column("code", Text),
    Column("created_at", Text),
    Column("expires_at", Text),
    Column("verified", Integer),
    Column("session_token", Text),
    Column("session_expires_at", Text),
)

public_link_usage = Table(
    "public_link_usage",
    metadata,
    Column("id", Text, primary_key=True),
    Column("link_id", Text),
    Column("email", Text),
    Column("ip_address", Text),
    Column("message_count", Integer),
    Column("created_at", Text),
    Column("last_used_at", Text),
)

public_chat_sessions = Table(
    "public_chat_sessions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("link_id", Text),
    Column("session_identifier", Text),
    Column("identifier_type", Text),
    Column("created_at", Text),
    Column("last_message_at", Text),
    Column("message_count", Integer),
    Column("total_cost", Float),
)

public_chat_messages = Table(
    "public_chat_messages",
    metadata,
    Column("id", Text, primary_key=True),
    Column("session_id", Text),
    Column("role", Text),
    Column("content", Text),
    Column("timestamp", Text),
    Column("cost", Float),
    # #903: per-message speaker attribution for thread-scoped channel sessions.
    Column("sender_email", Text),
    Column("sender_label", Text),
    # #3402: held/refused by the skill gate (or written naming a gated skill) —
    # never replayed to the agent. See the DDL comment in db/schema.py.
    Column("gate_hold", Text),
)

public_user_memory = Table(
    "public_user_memory",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("user_email", Text),
    Column("memory_text", Text),
    Column("message_count", Integer),
    Column("created_at", Text),
    Column("updated_at", Text),
)

# ent#637: write history for the memory blob (ent#962: both sections) — see the note in db/schema.py.
public_user_memory_writes = Table(
    "public_user_memory_writes",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("user_email", Text),
    Column("execution_id", Text),
    Column("triggered_by", Text),
    Column("schedule_id", Text),
    Column("previous_notes", Text),
    Column("new_notes", Text),
    Column("written_at", Text),
    Column("undone_at", Text),
    Column("undone_by", Text),
    # trinity-enterprise#962: `notes` | `summary` — see the note in db/schema.py.
    Column("section", Text, nullable=False, server_default="notes"),
)

# trinity-enterprise#1022 (MEM-002): retrieval memory facts — see the note in db/schema.py.
# `user_email = ''` is the agent scope (shared with the owner); never NULL, so the
# partial unique index on the live hash holds on both engines.
agent_memory_facts = Table(
    "agent_memory_facts",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text, nullable=False),
    Column("user_email", Text, nullable=False, server_default=""),
    Column("text", Text, nullable=False),
    Column("text_hash", Text, nullable=False),
    Column("embedding", LargeBinary, nullable=False),
    Column("embedding_model", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("execution_id", Text),
    Column("updated_by_execution_id", Text),   # the last run that rewrote or retired it (provenance)
    Column("recall_count", Integer, server_default="0"),
    Column("last_recalled_at", Text),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("deleted_at", Text),
    Column("deleted_by", Text),
    Index("idx_agent_memory_facts_scope", "agent_name", "user_email", "deleted_at"),
    Index(
        "idx_agent_memory_facts_live_hash", "agent_name", "user_email", "text_hash",
        unique=True,
        sqlite_where=text("deleted_at IS NULL"),
        postgresql_where=text("deleted_at IS NULL"),
    ),
)

# trinity-enterprise#1022: the fact journal — one row per thing that happened to a
# fact (or to a candidate that never became one), keyed to the execution that
# did it. Append-only; the lineage behind every live fact and the corpus the
# extraction prompt is tuned against. See the note in db/schema.py.
agent_memory_fact_events = Table(
    "agent_memory_fact_events",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text, nullable=False),
    Column("user_email", Text, nullable=False, server_default=""),
    Column("fact_id", Text),
    Column("op", Text, nullable=False),
    Column("execution_id", Text),
    Column("candidate_text", Text),
    Column("previous_text", Text),
    Column("neighbour_ids", Text),
    Column("score", Float),
    Column("actor", Text),
    Column("created_at", Text, nullable=False),
    Index("idx_agent_memory_fact_events_fact", "agent_name", "fact_id", "created_at"),
    Index("idx_agent_memory_fact_events_execution", "agent_name", "execution_id"),
)

# ent#527 / #663: the agent owner's readiness stamp — see the note in db/schema.py.
agent_role_readiness = Table(
    "agent_role_readiness",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("status", Text),
    Column("changed_at", Text),
    Column("changed_by", Text),
)

# ent#638 (R25): the seat-level decision record — see the note in db/schema.py.
seat_decisions = Table(
    "seat_decisions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("seat_email", Text),
    Column("outcome", Text),
    Column("decided", Text),
    Column("alternatives", Text),
    Column("criterion", Text),
    Column("reversal", Text),
    Column("decided_by_role", Text),
    Column("decided_by_person", Text),
    Column("decided_at", Text),
    Column("review_by", Text),
    Column("notes", Text),
    Column("ask_class", Text),
    Column("scope", Text),
    Column("status", Text),
    Column("supersedes_id", Text),
    Column("cites", Text),
    Column("request_id", Text),
    Column("close_reason", Text),
    Column("closed_at", Text),
    Column("closed_by", Text),
    Column("reconfirmed_at", Text),
    Column("source_execution_id", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
)

# ent#641 (P12): the autonomy dial's earned half — see the note in db/schema.py.
seat_ask_class_state = Table(
    "seat_ask_class_state",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("seat_email", Text),
    Column("ask_class", Text),
    Column("state", Text),
    Column("blocked_by", Text),
    Column("evidence", Text),
    Column("evidence_hash", Text),
    Column("evidence_expires_at", Text),
    Column("guard_metric", Text),
    Column("held", Integer),
    Column("held_by", Text),
    Column("held_at", Text),
    Column("promoted_at", Text),
    Column("demoted_at", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
)

agent_git_config = Table(
    "agent_git_config",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("github_repo", Text),
    Column("working_branch", Text),
    Column("instance_id", Text),
    Column("source_branch", Text),
    Column("source_mode", Integer),
    Column("created_at", Text),
    Column("last_sync_at", Text),
    Column("last_commit_sha", Text),
    Column("sync_enabled", Integer),
    Column("sync_paths", Text),
    Column("github_pat_encrypted", Text),
    Column("auto_sync_enabled", Integer),
    Column("freeze_schedules_if_sync_failing", Integer),
    Column("pull_sync_enabled", Integer),  # trinity-enterprise#703
)

agent_sync_state = Table(
    "agent_sync_state",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("last_sync_at", Text),
    Column("last_sync_status", Text),
    Column("consecutive_failures", Integer),
    Column("last_error_summary", Text),
    Column("last_remote_sha_main", Text),
    Column("last_remote_sha_working", Text),
    Column("ahead_main", Integer),
    Column("behind_main", Integer),
    Column("ahead_working", Integer),
    Column("behind_working", Integer),
    # #1596: agent .git on-disk size. BigInteger, not Integer (#2800): SQLAlchemy
    # Integer is int4 on PostgreSQL (ceiling 2 GiB), and a byte count whose whole
    # job is to observe bloat is exactly the value that exceeds it — a 44 GiB
    # repo made every sync-state upsert raise NumericValueOutOfRange. SQLite is
    # unaffected (its INTEGER is already 64-bit), which is why the default
    # backend never showed it.
    Column("git_dir_bytes", BigInteger),
    Column("pack_count", Integer),  # #1595: packs from `git count-objects -v`
    Column("loose_objects", Integer),  # #1595: loose objects (gc-health signal)
    Column("maintenance_failures", Integer),  # #1595: consecutive failed maintenance
    Column("git_stats_at", Text),  # #4000: when the agent measured the git stats (ISO-Z)
    # trinity-enterprise#706: the divergence / dirt episode clocks (ISO-Z, set
    # once, cleared on return to 0), the porcelain change count, and the last
    # push that actually landed. All nullable, no backfill.
    Column("diverged_since", Text),
    Column("dirty_files", Integer),
    Column("dirty_since", Text),
    Column("last_successful_push_at", Text),
    Column("last_pull_at", Text),  # trinity-enterprise#703: the container's pull cycle
    Column("last_pull_status", Text),
    Column("behind_after_pull", Integer),
    Column("last_pull_error", Text),
    Column("last_successful_pull_at", Text),
    Column("consecutive_pull_failures", Integer),
    Column("consecutive_pull_skips", Integer),
    Column("last_check_at", Text),
    Column("updated_at", Text),
)

agent_skills = Table(
    "agent_skills",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("agent_name", Text),
    Column("skill_name", Text),
    Column("assigned_by", Text),
    Column("assigned_at", Text),
    # ent#237: which source this assignment resolved from. Recorded, not keyed
    # — see the agent_skills note in db/schema.py.
    Column("source_id", Text),
    # #2914: `conflict` while an agent-authored dir of the same name blocks
    # injection; NULL otherwise. See the agent_skills note in db/schema.py.
    Column("delivery_status", Text),
    # ent#596 (Tandem R29): the AGENT that made the assignment, when the writer
    # was an agent principal; NULL for a human. `assigned_by` stays the owner's
    # username — "the agent did it" must stay distinguishable from "the person
    # did it". Audit column: KEEP on rename (the source_agent_name precedent).
    Column("assigned_by_agent", Text),
    # ent#530: 0 = present only because an assigned SET names it.
    Column("individual", Integer, nullable=False, server_default=text("1")),
)

agent_skill_sets = Table(
    "agent_skill_sets",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("set_name", Text, primary_key=True),
    Column("source_id", Text),
    Column("assigned_by", Text, nullable=False),
    Column("assigned_by_agent", Text),
    Column("assigned_at", Text, nullable=False),
)


# trinity-enterprise#596 — capabilities an instance admin grants to a named agent.
# See the agent_capability_grants note in db/schema.py.
agent_capability_grants = Table(
    "agent_capability_grants",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("capability", Text, primary_key=True),
    Column("granted_by", Text, nullable=False),
    Column("granted_at", Text, nullable=False),
)

# abilityai/trinity-enterprise#662: caller X may run library-assigned skill Y on
# target Z over their agent_permissions edge. Both agent columns are CASCADE
# AgentRefs (db/agent_cleanup.py).
agent_peer_skill_grants = Table(
    "agent_peer_skill_grants",
    metadata,
    Column("caller_agent", Text, primary_key=True),
    Column("target_agent", Text, primary_key=True),
    Column("skill_name", Text, primary_key=True),
    Column("granted_by", Text, nullable=False),
    Column("granted_at", Text, nullable=False),
)

# ent#237: one row per git repo the skills library syncs from.
skill_sources = Table(
    "skill_sources",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text),
    Column("url", Text),
    # `ref` is a branch OR tag name; `ref_type` says which. The bundled
    # community source pins to a tag (ent#237 AC#5) so a merged upstream PR
    # never reaches a fleet unattended; custom sources track a branch.
    Column("ref", Text),
    Column("ref_type", Text),
    Column("is_default", Integer),
    Column("enabled", Integer),
    # Lower wins on a name collision. Custom sources default to 100, the
    # bundled default source to 1000 — i.e. custom-wins (ent#237 AC#4).
    Column("priority", Integer),
    Column("last_sync_at", Text),
    Column("last_sync_status", Text),
    Column("last_commit_sha", Text),
    Column("last_error", Text),
    Column("created_by", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
    # trinity-enterprise#529: 1 while the seeded default still points where the
    # platform put it; the boot follow moves only such a row, and records the
    # move in the two columns after it.
    Column("follows_bundled_pin", Integer),
    Column("followed_from_ref", Text),
    Column("followed_at", Text),
)

agent_tags = Table(
    "agent_tags",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("tag", Text, primary_key=True),
    Column("created_at", Text),
)

system_views = Table(
    "system_views",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text),
    Column("description", Text),
    Column("icon", Text),
    Column("color", Text),
    Column("filter_tags", Text),
    Column("owner_id", Text),
    Column("is_shared", Integer),
    Column("created_at", Text),
    Column("updated_at", Text),
)

agent_health_checks = Table(
    "agent_health_checks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("check_type", Text),
    Column("status", Text),
    Column("container_status", Text),
    Column("cpu_percent", Float),
    Column("memory_percent", Float),
    Column("memory_mb", Float),
    Column("restart_count", Integer),
    Column("oom_killed", Integer),
    Column("reachable", Integer),
    Column("latency_ms", Float),
    Column("runtime_available", Integer),
    Column("claude_available", Integer),
    Column("context_percent", Float),
    Column("active_executions", Integer),
    Column("error_rate", Float),
    Column("error_message", Text),
    Column("checked_at", Text),
    Column("created_at", Text),
)

monitoring_alert_cooldowns = Table(
    "monitoring_alert_cooldowns",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("condition", Text),
    Column("last_alert_at", Text),
)

agent_dashboard_values = Table(
    "agent_dashboard_values",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("widget_key", Text),
    Column("widget_label", Text),
    Column("widget_type", Text),
    Column("value_numeric", Float),
    Column("value_text", Text),
    Column("dashboard_mtime", Text),
    Column("captured_at", Text),
    Column("created_at", Text),
)

agent_dashboard_cache = Table(
    "agent_dashboard_cache",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("config_json", Text),
    Column("last_modified", Text),
    Column("updated_at", Text),
)

slack_link_connections = Table(
    "slack_link_connections",
    metadata,
    Column("id", Text, primary_key=True),
    Column("link_id", Text),
    Column("slack_team_id", Text),
    Column("slack_team_name", Text),
    Column("slack_bot_token", Text),
    Column("connected_by", Text),
    Column("connected_at", Text),
    Column("enabled", Integer),
)

slack_user_verifications = Table(
    "slack_user_verifications",
    metadata,
    Column("id", Text, primary_key=True),
    Column("link_id", Text),
    Column("slack_user_id", Text),
    Column("slack_team_id", Text),
    Column("verified_email", Text),
    Column("verification_method", Text),
    Column("verified_at", Text),
)

slack_pending_verifications = Table(
    "slack_pending_verifications",
    metadata,
    Column("id", Text, primary_key=True),
    Column("link_id", Text),
    Column("slack_user_id", Text),
    Column("slack_team_id", Text),
    Column("email", Text),
    Column("code", Text),
    Column("created_at", Text),
    Column("expires_at", Text),
    Column("state", Text),
)

slack_workspaces = Table(
    "slack_workspaces",
    metadata,
    Column("id", Text, primary_key=True),
    Column("team_id", Text),
    Column("team_name", Text),
    Column("bot_token", Text),
    Column("connected_by", Text),
    Column("connected_at", Text),
    Column("enabled", Integer),
)

slack_channel_agents = Table(
    "slack_channel_agents",
    metadata,
    Column("id", Text, primary_key=True),
    Column("team_id", Text),
    Column("slack_channel_id", Text),
    Column("slack_channel_name", Text),
    Column("agent_name", Text),
    Column("is_dm_default", Integer),
    Column("created_by", Text),
    Column("created_at", Text),
    Column("allow_proactive", Integer),   # ent#223: per-channel proactive consent
)

slack_active_threads = Table(
    "slack_active_threads",
    metadata,
    Column("team_id", Text, primary_key=True),
    Column("channel_id", Text, primary_key=True),
    Column("thread_ts", Text, primary_key=True),
    Column("agent_name", Text),
    Column("created_at", Text),
)

telegram_bindings = Table(
    "telegram_bindings",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("agent_name", Text),
    Column("bot_token_encrypted", Text),
    Column("bot_username", Text),
    Column("bot_id", Text),
    Column("webhook_secret", Text),
    Column("webhook_url", Text),
    Column("telegram_secret_token", Text),
    Column("last_update_id", Integer),
    Column("progress_indicator_enabled", Integer),  # ent#264: default ON (1)
    Column("can_read_all_group_messages", Integer),  # ent#600: getMe fact; NULL = never checked
    Column("created_at", Text),
    Column("updated_at", Text),
)

telegram_chat_links = Table(
    "telegram_chat_links",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("binding_id", Integer),
    Column("telegram_user_id", Text),
    Column("telegram_username", Text),
    Column("session_id", Text),
    Column("message_count", Integer),
    Column("created_at", Text),
    Column("last_active", Text),
    Column("verified_email", Text),
    Column("verified_at", Text),
)

telegram_group_configs = Table(
    "telegram_group_configs",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("binding_id", Integer),
    Column("chat_id", Text),
    Column("chat_title", Text),
    Column("chat_type", Text),
    Column("trigger_mode", Text),
    Column("welcome_enabled", Integer),
    Column("welcome_text", Text),
    Column("is_active", Integer),
    Column("created_at", Text),
    Column("updated_at", Text),
    Column("verified_by_email", Text),
    Column("verified_at", Text),
    # ent#265: per-group consent for completion reports (default allow, opt-out mute)
    Column("allow_proactive", Integer),
    # ent#600: group conversation context — proof an untagged message arrived,
    # and the per-group opt-out toggle (default ON)
    Column("last_untagged_seen_at", Text),
    Column("context_enabled", Integer),
)

whatsapp_bindings = Table(
    "whatsapp_bindings",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("agent_name", Text),
    Column("account_sid", Text),
    Column("auth_token_encrypted", Text),
    Column("from_number", Text),
    Column("messaging_service_sid", Text),
    Column("display_name", Text),
    Column("is_sandbox", Integer),
    Column("webhook_secret", Text),
    Column("webhook_url", Text),
    Column("enabled", Integer),
    Column("created_by", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
)

whatsapp_chat_links = Table(
    "whatsapp_chat_links",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("binding_id", Integer),
    Column("wa_user_phone", Text),
    Column("wa_user_name", Text),
    Column("session_id", Text),
    Column("verified_email", Text),
    Column("verified_at", Text),
    Column("message_count", Integer),
    Column("last_active", Text),
    Column("created_at", Text),
)

voip_bindings = Table(
    "voip_bindings",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("agent_name", Text),
    Column("account_sid", Text),
    Column("auth_token_encrypted", Text),
    Column("from_number", Text),
    Column("inbound_number", Text),
    Column("webhook_secret", Text),
    Column("webhook_url", Text),
    Column("daily_call_cap", Integer),
    Column("display_name", Text),
    Column("enabled", Integer),
    Column("created_by", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
)

voip_call_logs = Table(
    "voip_call_logs",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("call_id", Text),
    Column("agent_name", Text),
    Column("chat_session_id", Text),
    Column("to_number", Text),
    Column("direction", Text),
    Column("status", Text),
    Column("twilio_call_sid", Text),
    Column("initiated_by_user_id", Integer),
    Column("initiated_by_email", Text),
    Column("error", Text),
    Column("started_at", Text),
    Column("connected_at", Text),
    Column("ended_at", Text),
    Column("duration_ms", Integer),
)

subscription_rate_limit_events = Table(
    "subscription_rate_limit_events",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("subscription_id", Text),
    Column("error_message", Text),
    Column("failure_kind", Text),  # #471 — "rate_limit" | "auth"; NULL = pre-#471 row (kind unknown)
    Column("occurred_at", Text),
)

# ent#433 — one row per headroom probe (see db/schema.py for the contract).
# `*_utilization_pct` are Float and NULLABLE independently of `status`: a 429
# reports `*_status='rate_limited'` with no utilization figure, and a reader
# that coerces that NULL to 0 inverts the signal it most needs.
subscription_headroom_history = Table(
    "subscription_headroom_history",
    metadata,
    Column("id", _Integer, primary_key=True, autoincrement=True),
    Column("subscription_id", Text),
    Column("fetched_at", Text),
    Column("status", Text),
    Column("five_hour_utilization_pct", Float),
    Column("five_hour_resets_at", Text),
    Column("five_hour_status", Text),
    Column("seven_day_utilization_pct", Float),
    Column("seven_day_resets_at", Text),
    Column("seven_day_status", Text),
    Column("representative_claim", Text),
    Column("overage_status", Text),
    Column("unified_status", Text),
)

operator_queue = Table(
    "operator_queue",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("request_id", Text),  # #1631 — agent-authored id (UNIQUE per agent)
    Column("type", Text),
    Column("status", Text),
    Column("priority", Text),
    Column("title", Text),
    Column("question", Text),
    Column("options", Text),
    Column("context", Text),
    Column("execution_id", Text),
    Column("created_at", Text),
    Column("expires_at", Text),
    Column("response", Text),
    Column("response_text", Text),
    Column("responded_by_id", Text),
    Column("responded_by_email", Text),
    Column("responded_at", Text),
    Column("acknowledged_at", Text),
    Column("cleared_at", Text),  # #1017 — Clear All hide flag
    # ent#364: the human this item is addressed to. NULL = an operator ask
    # (every pre-ent#364 row). Validated at ingestion against the agent's
    # roster — never trusted from the agent-authored payload.
    Column("addressed_to_email", Text),
    # #2915: what the poller last established about the agent's file entry, and
    # whether the human's answer ever reached it. Written ONLY by the leader-
    # locked sync loop, on change (rowcount is the edge). Nullable, no backfill:
    # NULL renders as "not yet checked", never as confirmed.
    Column("sync_state", Text),        # confirmed|changed|closed_by_filer|missing|stale_id|unconfirmed
    Column("sync_detail", Text),       # closed vocabulary — never agent text
    Column("sync_updated_at", Text),   # transition time
    Column("last_confirmed_at", Text), # refreshed ≤ once/min per agent, batched
    Column("delivery_state", Text),    # delivered|undelivered|not_applicable
    Column("delivery_detail", Text),
    Column("delivery_updated_at", Text),
    Column("divergence_acknowledged_at", Text),
    # trinity-enterprise#611: how the ask ended — written in the same
    # compare-and-set UPDATE that flips `status`, so only the winning writer
    # records an ending. Nullable, no backfill: a row that ended before the
    # ledger reads from `status`.
    Column("disposition", Text),         # answered|cancelled|expired|dismissed
    Column("disposed_at", Text),
    Column("disposed_by", Text),         # person|timeout|platform (#3130: superseded flood alarms)|agent (#3247: replaced by its own successor)
    Column("disposed_by_email", Text),   # NULL for timeout; withheld from agent principals
    Column("disposition_reason", Text),  # the operator's optional cancel reason, or a closed token (ent#844: outcome_unknown on a timeout)
    Column("batch_id", Text),            # one uuid per bulk-cancel sweep
    # trinity-enterprise#611: the agent-raised ask. Platform-owned — written only
    # from keyword-only arguments, never from an agent's file entry.
    Column("raised_by", Text),           # agent|gate (NULL: legacy row or platform alarm)
    Column("channel", Text),             # file|mcp|gate
    Column("to_role", Text),
    Column("resolved_to", Text),         # JSON list of person refs
    Column("proposal", Text),            # JSON — the frozen action
    Column("supersedes_expired", Text),  # the predecessor row's uuid
    # #3246: a platform alert is a condition, not a message. `subject` is
    # `kind:key`, the dedup key the seam keeps at most one pending row for;
    # `last_seen_at` moves on every reading. Both nullable, no backfill beyond
    # the upgrade sweep: agent-raised asks and gates never carry a subject.
    Column("subject", Text),
    Column("last_seen_at", Text),
    # #3247: an agent replaced one of its OWN pending asks. Both stamped in the
    # one locked transaction that ends the predecessor and inserts the successor.
    Column("replaces", Text),            # on the successor: the predecessor row's uuid
    Column("replaced_by", Text),         # on the predecessor: the successor row's uuid
    # abilityai/trinity-enterprise#1108 AC #4: whether the answer wake produced a
    # turn. NULL (no wake owed / before the column) | "pending" (the agent was not
    # running — its next start re-dispatches) | "woken".
    Column("wake_state", Text),
    # abilityai/trinity-enterprise#1367: an alert that replaced the agent's own
    # pending alert is the same condition raised again. Platform-written in the
    # replace's transaction, never read from the agent's input; NULL on every
    # other row (readers fall back to `created_at` and a count of 1).
    Column("first_raised_at", Text),     # ISO-Z: the first raise in the chain
    Column("raise_count", Integer),      # how many times it was raised (>= 2 when set)
    Index(
        "uq_operator_queue_pending_subject",
        "agent_name", "subject",
        unique=True,
        sqlite_where=text("status = 'pending' AND subject IS NOT NULL"),
        postgresql_where=text("status = 'pending' AND subject IS NOT NULL"),
    ),
    Index("idx_operator_queue_agent_subject", "agent_name", "subject"),
)

skill_gate_requests = Table(
    # trinity-enterprise#751 — a gated-skill request frozen while its approval
    # is open. The ask records the decision; this row records the effect. See
    # the DDL comment in db/schema.py.
    "skill_gate_requests",
    metadata,
    Column("request_id", Text, primary_key=True),  # the ask's `gate-…` id
    Column("agent_name", Text),                    # the executor
    Column("ask_item_id", Text),                   # operator_queue.id once raised
    Column("skills", Text),                        # JSON list of gated names invoked
    Column("request_text", Text),                  # the requester's own words, sanitised
    Column("fingerprints", Text),                  # JSON {skill: content hash}
    Column("requester_kind", Text),
    Column("requester_key", Text),                 # what the per-requester cap counts
    Column("source_agent", Text),                  # the requesting agent, if one
    Column("requester_email", Text),
    Column("requester_execution_id", Text),
    Column("requester_mcp_key_id", Text),
    Column("origin_execution_id", Text),           # the row the gate closed SKIPPED, if any
    Column("triggered_by", Text),
    Column("dispatch", Text),                      # JSON — the frozen dispatch fields
    Column("state", Text),
    Column("state_detail", Text),
    Column("dispatched_execution_id", Text),
    Column("created_at", Text),
    Column("decided_at", Text),
    Column("dispatched_at", Text),
    Column("notified_at", Text),
    UniqueConstraint("dispatched_execution_id"),
)

# trinity-enterprise#753 — the per-agent skill gate map. See the DDL comment in
# db/schema.py. The primary key is the ON CONFLICT target of every write.
agent_skill_gates = Table(
    "agent_skill_gates",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("skill_name", Text, primary_key=True),      # lowercased
    Column("approver", Text, nullable=False),          # primary | approver
    Column("deadline_hours", _Integer),                # 1..168; NULL → the 24h default
    Column("origin", Text, nullable=False),            # set | library_default | cleared
    Column("set_by", Text, nullable=False),
    Column("set_by_agent", Text),
    Column("set_at", Text, nullable=False),
)

nevermined_agent_config = Table(
    "nevermined_agent_config",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("encrypted_credentials", Text),
    Column("nvm_environment", Text),
    Column("nvm_agent_id", Text),
    Column("nvm_plan_id", Text),
    Column("credits_per_request", Integer),
    Column("enabled", Integer),
    Column("created_at", Text),
    Column("updated_at", Text),
)

nevermined_payment_log = Table(
    "nevermined_payment_log",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("execution_id", Text),
    Column("action", Text),
    Column("subscriber_address", Text),
    Column("credits_amount", Integer),
    Column("tx_hash", Text),
    Column("remaining_balance", Integer),
    Column("success", Integer),
    Column("error", Text),
    Column("created_at", Text),
)

# trinity-enterprise#966 — see the DDL comment in db/schema.py.
nevermined_organization = Table(
    "nevermined_organization",
    metadata,
    Column("id", Text, primary_key=True),
    Column("org_id", Text, nullable=False),
    Column("environment", Text, nullable=False),
    Column("encrypted_credentials", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("updated_by", Text),
)

agent_delegations = Table(
    "agent_delegations",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text, nullable=False),
    Column("delegation_id", Text, nullable=False),
    Column("payment_method_id", Text),
    Column("provider", Text),
    Column("environment", Text, nullable=False),
    Column("api_key_injected", Integer, nullable=False, server_default="0"),
    Column("created_by", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("revoked_at", Text),
    Column("revoked_by", Text),
    Column("agent_deleted_at", Text),
    Index(
        "uq_agent_delegations_active",
        "agent_name",
        unique=True,
        sqlite_where=text("revoked_at IS NULL AND agent_deleted_at IS NULL"),
        postgresql_where=text("revoked_at IS NULL AND agent_deleted_at IS NULL"),
    ),
)

agent_event_subscriptions = Table(
    "agent_event_subscriptions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("subscriber_agent", Text),
    Column("source_agent", Text),
    Column("event_type", Text),
    Column("target_message", Text),
    Column("enabled", Integer),
    Column("created_at", Text),
    Column("updated_at", Text),
    Column("created_by", Text),
)

agent_events = Table(
    "agent_events",
    metadata,
    Column("id", Text, primary_key=True),
    Column("source_agent", Text),
    Column("event_type", Text),
    Column("payload", Text),
    Column("subscriptions_triggered", Integer),
    Column("created_at", Text),
)

access_requests = Table(
    "access_requests",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text),
    Column("email", Text),
    Column("channel", Text),
    Column("requested_at", Text),
    Column("status", Text),
    Column("decided_by", Integer),
    Column("decided_at", Text),
    # trinity-enterprise#737 — who asked, as the channel saw them (all nullable:
    # a field the channel does not expose stays empty, never fabricated).
    Column("requester_channel_id", Text),
    Column("requester_handle", Text),
    Column("requester_name", Text),
    Column("requester_chat_id", Text),
    Column("requester_thread_id", Text),
)

# trinity-enterprise#21 — an owner's per-agent block on one external channel
# client. `client_id` is the channel-native sender id the gate sees
# (Telegram user id, WhatsApp `whatsapp:+…` phone, Slack user id).
channel_client_blocks = Table(
    "channel_client_blocks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text, nullable=False),
    Column("channel", Text, nullable=False),
    Column("client_id", Text, nullable=False),
    Column("blocked_at", Text, nullable=False),
    Column("blocked_by_id", Integer),
    Column("blocked_by_email", Text),
    Column("reason", Text),
    UniqueConstraint("agent_name", "channel", "client_id"),
)

# trinity-enterprise#165 (GUARD-005) — guardrail events an agent's hooks
# reported, pushed by the agent's own key. `execution_id` is attribution, not a
# FK. `details` is a JSON object of the allowlisted fields (patterns, verb,
# tier, turn_kind, rule, path, session_id, tool_use_id, kind_raw, hook_raw,
# occurred_at_reported — the agent's own `ts` when it was later than the
# receive time and `occurred_at` was clamped to it).
guardrail_events = Table(
    "guardrail_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("agent_name", Text, nullable=False),
    Column("event_id", Text, nullable=False),
    Column("occurred_at", Text, nullable=False),
    Column("received_at", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("hook", Text, nullable=False),
    Column("tool", Text),
    Column("code", Text),
    Column("execution_id", Text),
    Column("details", Text),
    UniqueConstraint("agent_name", "event_id"),
    Index("idx_guardrail_events_agent_occurred", "agent_name", "occurred_at"),
    Index("idx_guardrail_events_execution", "execution_id"),
    Index("idx_guardrail_events_received", "received_at"),
)

# GCHAT-WEBHOOK — per-agent named Google Chat incoming-webhook bindings. The
# URL is the credential, so it exists only inside the AES-256-GCM envelope in
# `webhook_url_encrypted` (Invariant #12); `space` and `token_hint` are the
# non-secret parts shown in the UI.
google_chat_webhooks = Table(
    "google_chat_webhooks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("space", Text, nullable=False),
    Column("webhook_url_encrypted", Text, nullable=False),
    Column("token_hint", Text),
    Column("message_prefix", Text),
    Column("notify_min_priority", Text),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("last_error", Text),
    Column("last_posted_at", Text),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    # GCHAT-APPROVAL: every post is held for a person's approval first.
    Column("requires_approval", Integer, nullable=False, server_default="0"),
    # GCHAT-APPROVAL: "<agent>/<binding>" that gets the "Approval needed" card.
    Column("approval_notice", Text),
    # GCHAT-QUIET: posting window JSON {timezone, days, start, end, bypass_min_priority}; NULL = any time.
    Column("quiet_hours", Text),
    UniqueConstraint("agent_name", "name"),
)

# GCHAT-APPROVAL — a post to a binding with requires_approval, held until a
# person approves its operator-queue ask (`ask_id`). `status` moves only
# forward through compare-and-set writes: pending -> sending -> sent | failed,
# or pending -> rejected | expired. The exact text and card that will be sent
# are stored, so what a person approves is what goes out.
google_chat_webhook_held_posts = Table(
    "google_chat_webhook_held_posts",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text, nullable=False),
    Column("webhook_name", Text, nullable=False),
    Column("ask_id", Text),
    Column("request_id", Text, nullable=False, unique=True),
    Column("text", Text, nullable=False),
    Column("card_json", Text),
    Column("thread_key", Text),
    Column("status", Text, nullable=False),
    Column("detail", Text),
    Column("decided_by", Text),
    Column("message_name", Text),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
)

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("event_id", Text),
    Column("event_type", Text),
    Column("event_action", Text),
    Column("actor_type", Text),
    Column("actor_id", Text),
    Column("actor_email", Text),
    Column("actor_ip", Text),
    Column("mcp_key_id", Text),
    Column("mcp_key_name", Text),
    Column("mcp_scope", Text),
    Column("target_type", Text),
    Column("target_id", Text),
    Column("timestamp", Text),
    Column("details", Text),
    Column("request_id", Text),
    Column("source", Text),
    Column("endpoint", Text),
    Column("previous_hash", Text),
    Column("entry_hash", Text),
    Column("created_at", Text),
)

canary_violations = Table(
    "canary_violations",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("invariant_id", Text),
    Column("tier", Text),
    Column("severity", Text),
    Column("snapshot_time", Text),
    Column("observed_state", Text),
    Column("signal_query", Text),
    Column("created_at", Text),
)

idempotency_keys = Table(
    "idempotency_keys",
    metadata,
    Column("scope", Text, primary_key=True),
    Column("idempotency_key", Text, primary_key=True),
    Column("execution_id", Text),
    Column("status", Text),
    Column("response_snapshot", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
    Column("claim_token", Text),  # #3298: owner token of the in_flight claim
)

# Agent compatibility results (#668) — latest snapshot per agent (upserted).
agent_compatibility_results = Table(
    "agent_compatibility_results",
    metadata,
    Column("agent_name", Text, primary_key=True),
    Column("overall_status", Text),
    Column("checks_json", Text),
    Column("hard_count", Integer),
    Column("soft_count", Integer),
    Column("info_count", Integer),
    Column("container_running", Integer),
    Column("ai_ran_at", Text),
    Column("static_ran_at", Text),
    Column("updated_at", Text),
)

# Declared metric registry (trinity-enterprise#477) — one row per metric an
# agent's `template.yaml metrics:` block declares.
metric_definitions = Table(
    "metric_definitions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("agent_name", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("type", Text, nullable=False),
    Column("label", Text),
    Column("description", Text),
    Column("unit", Text),
    Column("warning_threshold", Float),
    Column("critical_threshold", Float),
    Column("status_values_json", Text),
    Column("cadence", Text),
    Column("cadence_seconds", Integer),
    Column("direction", Text),
    Column("aggregation", Text),
    Column("dimensions_json", Text),
    Column("extensions_json", Text),
    Column("definition_hash", Text),
    Column("type_conflict", Text),
    Column("status", Text),
    Column("source", Text),
    Column("first_declared_at", Text),
    Column("last_synced_at", Text),
    Column("retired_at", Text),
    Column("created_at", Text),
    Column("updated_at", Text),
    # ent#366 lesson — declared HERE, not only in schema.py/Alembic, because
    # this one is not a performance index: it IS the "one definition per metric
    # name per agent" rule, and `reconcile`'s `on_conflict_do_update` names it
    # as its conflict target. `migrations/env.py` autogenerates against this
    # MetaData, so a rule it does not know about is proposed for DROP by the
    # first `--autogenerate` anyone runs — and accepting that would turn one
    # reconcile into a second row per metric on every pull.
    UniqueConstraint("agent_name", "name"),
)

# Recorded metric points (trinity-enterprise#478) — the store the
# `record_metrics` write path fills (inserting, or restating a row whose value
# changed — ent#729) and ent#479 reads.
metric_points = Table(
    "metric_points",
    metadata,
    Column("agent_name", Text, nullable=False),
    Column("metric", Text, nullable=False),
    Column("ts", Text, nullable=False),
    Column("idempotency_key", Text, nullable=False),
    # Float renders FLOAT = float8 on PostgreSQL and REAL-affinity on SQLite,
    # matching the DDL's DOUBLE PRECISION. `REAL` would be float4 on PG and
    # would round 1234567.89 — the column that exists to observe a value is the
    # one that must not lose it.
    Column("value_numeric", Float),
    Column("value_text", Text),
    # `none_as_null=True` is load-bearing: without it a `None` binds as the
    # four-character JSON text `null`, which is not the same as "no dims" on
    # either dialect.
    Column(
        "dims",
        JSON(none_as_null=True).with_variant(
            JSONB(none_as_null=True), "postgresql"),
    ),
    Column("execution_id", Text),
    Column("created_at", Text, nullable=False),
    # ent#729 restatement. BigInteger: a monotonic counter is int8 from day one
    # (learning 2026-09-15). The server default is what keeps pre-ent#729 rows
    # and pre-ent#729 writers reading/inserting `0`.
    Column("revision", BigInteger, nullable=False, server_default=text("0")),
    Column("recorded_at", Text),
    # The identity IS the primary key (no surrogate id): the insert's
    # `on_conflict_do_update` names these columns, and keeping the eventual
    # partition key (`agent_name`) inside the only unique constraint is what
    # lets ent#80 partition by month without a table rebuild.
    PrimaryKeyConstraint("agent_name", "ts", "idempotency_key"),
)


# Terms acceptances (trinity-enterprise#1107) — one row per (person, terms
# version). `door` is the invitation id an optional module names, else NULL.
terms_acceptances = Table(
    "terms_acceptances",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    # NULL for a Workspace portal session (no `users` row, ruling A(1) on
    # trinity-enterprise#1107): such a row is keyed by (email, version) below.
    Column("user_id", Integer, nullable=True),
    Column("email", Text),
    Column("terms_version", Text, nullable=False),
    Column("accepted_at", Text, nullable=False),
    Column("door", Text),
    Column("actor_ip", Text),
    UniqueConstraint("user_id", "terms_version", name="uq_terms_acceptances_user_version"),
    Index("idx_terms_acceptances_email", "email"),
    Index("uq_terms_acceptances_email_version", "email", "terms_version", unique=True,
          sqlite_where=text("user_id IS NULL"), postgresql_where=text("user_id IS NULL")),
)
