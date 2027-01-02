# Trinity Architecture — Schema, migrations, Redis keyspaces

> Part of the Trinity architecture set. Core map, invariants and topology: [architecture.md](../architecture.md). This file is **not** auto-loaded.
>
> **Owns**: `src/backend/db/schema.py`, `src/backend/db/migrations.py`, `src/backend/db/tables.py`, `src/backend/migrations/versions/**`, `src/backend/db/alembic_runner.py`
>
> **Read this before changing the paths above**: Every schema change needs BOTH tracks: a versioned SQLite entry and a new Alembic revision (Invariant #9). Two revisions sharing a `down_revision` are two heads, and `upgrade head` resolves its target before applying anything, so it applies ZERO revisions while git reports no conflict (#2068).
>
> **Write path**: changes to this area land here, not in the core (core editorial rule 4). Keep the core's map row in step if the owned paths change.

---

## Database Schema

### PostgreSQL by default, SQLite refused in images (#4175, HOST-023)

Every compose file defaults `DATABASE_URL` to the bundled `postgres` service. The images set `TRINITY_REQUIRE_POSTGRES=1`, which arms two refusals in `db/engine.py`: `refuse_sqlite_backend` (from `init_database`, before any file is touched; nothing opens it) and `refuse_empty_postgres_beside_sqlite` (from `alembic_runner.upgrade_to_head`, under the advisory lock, when `trinity.db` has data and `users` is absent or empty; nothing opens it). An `upgrade_to_head` that fires this cannot have built anything. `db/sqlite_to_postgres.py` is the only caller of `allow_sqlite_source=True`, and it must never import `database`, whose import runs `init_database()`. Outside an image the unit tier keeps running on SQLite until the runner is removed.

### SQLite (`/data/trinity.db`)

**Orphan tables (#3432):** installs upgraded from before #3432 — SQLite and PostgreSQL alike — may carry `process_schedules` and `process_schedule_executions`, which the scheduler's boot path created ad hoc outside both migration tracks; the scheduler no longer creates or reads them, nothing else references them, and they are deliberately left in place (no migration), so #746 autogenerate will surface them as unknown tables.

**Upgrade parity (#3395):** `test_schema_parity.py` models a fresh install only, so it cannot see a `schema.py` column on a table only `init_schema` creates (`users`, `schedule_executions`, ...) that no registered migration adds — present on every fresh install, absent on every existing one; `scripts/ci/check_sqlite_upgrade_parity.py` (a `schema-parity` step) builds an install with the PR's merge-base, upgrades it with the PR's code, and fails on any table, column, index or trigger `schema.py` declares that did not arrive.

**users:**
```sql
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT,
    role TEXT NOT NULL DEFAULT 'user',  -- ROLE-001: admin, creator, operator, user
    auth0_sub TEXT UNIQUE,
    name TEXT,
    picture TEXT,
    email TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login TEXT,
    suspended_at TEXT,                  -- #995: NULL = active; set = deactivated
    github_pat_encrypted TEXT           -- ent#162: per-user GitHub PAT (AES-256-GCM envelope; NULL = none)
);
```

`github_pat_encrypted` (ent#162) is a per-user GitHub credential: a non-admin stores one token in their own settings (`GET`/`PUT`/`DELETE /api/users/me/github-pat`, self-service, token never echoed on read) and agent creation resolves **per-agent → owner's per-user (live) → global** via `services/settings_service.resolve_github_pat(agent_name, owner_id)`, so a user is no longer confined to the admin PAT's repo scope. The resolved value is persisted as the agent's per-agent PAT (#347) **only** when it came from the per-user or fork tier — never the global fallback (a global-fallback agent keeps this NULL so `github_pat_propagation_service` still reaches it on admin rotation). The recreate/restart PAT ladder (`settings_service.get_github_pat_for_agent`) stays 2-tier (per-agent → global) and never re-derives the per-user tier, so adding a personal token in Settings cannot force-recreate a running agent. OSS-core.

`suspended_at` (#995) is an edition-agnostic primitive: OSS owns the column AND its enforcement — `dependencies.get_current_user` rejects suspended users on both JWT and MCP-key paths, so setting it blocks new logins and invalidates live tokens on the next request. Only the enterprise `user_management` module exposes a setter (core-primitive + enterprise-knob pattern); OSS builds ship column + enforcement but no setter.

**agent_ownership:**
```sql
CREATE TABLE agent_ownership (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT UNIQUE NOT NULL,
    owner_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    is_system INTEGER DEFAULT 0,
    use_platform_api_key INTEGER DEFAULT 1,
    autonomy_enabled INTEGER DEFAULT 0,
    memory_limit TEXT,
    cpu_limit TEXT,
    full_capabilities INTEGER DEFAULT 0,
    read_only_mode INTEGER DEFAULT 0,
    read_only_config TEXT,
    subscription_id TEXT,
    max_parallel_tasks INTEGER DEFAULT 3,          -- CAPACITY-001
    execution_timeout_seconds INTEGER DEFAULT 3600, -- TIMEOUT-001 (60 min, #665)
    avatar_identity_prompt TEXT,
    avatar_updated_at TEXT,
    is_default_avatar INTEGER DEFAULT 0,
    require_email INTEGER DEFAULT 0,               -- #311
    open_access INTEGER DEFAULT 0,                 -- #311
    max_backlog_depth INTEGER DEFAULT 50,          -- BACKLOG-001
    group_auth_mode TEXT DEFAULT 'none',
    voice_system_prompt TEXT,
    voice_name TEXT,                               -- #28: persisted Gemini voice (NULL → 'Kore')
    public_channel_model TEXT,                     -- #894: per-agent model for public channels (NULL → platform default)
    public_channel_system_prompt TEXT,             -- #1205: public/channel-only custom-instructions fragment
    guardrails_config TEXT,                        -- JSON; new rows store {"visitor_shell": false} (abilityai/trinity-enterprise#1624, data migration visitor_shell_default_off / 0129)
    file_sharing_enabled INTEGER DEFAULT 0,        -- FILES-001
    circuit_breaker_enabled INTEGER DEFAULT 0,     -- RELIABILITY-007 (#526): dispatch-breaker opt-in
    mcp_exposed INTEGER DEFAULT 0,                 -- #846: dedicated chat_with_<slug> MCP tool opt-in
    operator_resume_enabled INTEGER DEFAULT 0,     -- ent#329: an operator answer re-triggers the agent (owner opt-in; each answer costs a turn)
    a2a_exposed INTEGER DEFAULT 0,                 -- ent#157: A2A inbound-server exposure opt-in (default OFF)
    tts_voice_replies_enabled INTEGER DEFAULT 0,   -- epic #24/#25: outbound voice replies (shared agent-level)
    tts_voice_id TEXT,                             -- epic #24/#25: ElevenLabs voice id for spoken replies
    tts_voice_telegram_enabled INTEGER DEFAULT 1,  -- ent#117: per-channel voice-allowed flag
    tts_voice_slack_enabled INTEGER DEFAULT 1,     -- ent#117: per-channel voice-allowed flag
    tts_voice_whatsapp_enabled INTEGER DEFAULT 1,  -- ent#117: per-channel voice-allowed flag
    deleted_at TEXT,                               -- #834: NULL = live; set = soft-deleted
    is_ephemeral INTEGER DEFAULT 0,                -- trinity-enterprise#69: 1 = ghost (budgeted, hard-discarded)
    ephemeral_max_executions INTEGER,              -- trinity-enterprise#69: NULL = no exec budget
    ephemeral_expires_at TEXT,                     -- trinity-enterprise#69: ALWAYS set for ghosts; doubles as discard-intent marker
    spawned_by_agent TEXT,                         -- trinity-enterprise#69 Part 2: parent agent name (provenance)
    spawned_by_key_id TEXT,                        -- trinity-enterprise#69 Part 2: parent MCP key id (stable identity)
    runtime TEXT,                                  -- #5118: runtime its container was created with (NULL = not on record)
    runtime_model TEXT,                            -- #5118: that container's AGENT_RUNTIME_MODEL
    opencode_provider TEXT,                        -- trinity-enterprise#1385: owner's own OpenCode provider, JSON {id, base_url}, no key (NULL = none); Alembic 0136
    volume_base_name TEXT,                         -- #1664: base name of the agent's data volumes (NULL = agent_name);
                                                   -- pinned at rename (volumes keep the old name), frozen across re-renames
    FOREIGN KEY (owner_id) REFERENCES users(id),
    FOREIGN KEY (subscription_id) REFERENCES subscription_credentials(id)
);

-- #834: partial index keeps the retention sweep cheap as the live agent count grows
CREATE INDEX idx_agent_ownership_deleted_at
    ON agent_ownership(deleted_at) WHERE deleted_at IS NOT NULL;
```

Soft-delete semantics: see [Soft Delete & Retention](reliability.md#soft-delete-retention--recovery-834-772).

**agent_sharing** (cross-channel allow-list — same email admits the user on web, Telegram, and Slack):
```sql
CREATE TABLE agent_sharing (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL,
    shared_with_email TEXT NOT NULL,
    shared_by_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    allow_proactive INTEGER DEFAULT 0,  -- three-state since trinity-enterprise#817: NULL = not asked, 0 = declined, 1 = consented; code writes a new share NULL (the DDL default is unchanged, data-only migration
                                       -- SQLite `proactive_consent_not_asked` / Alembic `0098_proactive_consent_not_asked` moved the legacy DEFAULT-0 rows to NULL); only 1 permits proactive contact, before and after
    UNIQUE(agent_name, shared_with_email),
    FOREIGN KEY (shared_by_id) REFERENCES users(id)
);
```

**access_requests** (#311 — unified channel access control):
```sql
CREATE TABLE access_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL,
    email TEXT NOT NULL,                  -- verified email of requester
    channel TEXT NOT NULL,                -- 'web' | 'telegram' | 'slack' | 'whatsapp'
    status TEXT NOT NULL DEFAULT 'pending', -- pending, approved, rejected
    decided_by TEXT,                      -- user_id of approver
    decided_at TEXT,
    created_at TEXT NOT NULL,
    -- trinity-enterprise#737: who asked, as the channel saw them (all nullable)
    requester_channel_id TEXT, requester_handle TEXT, requester_name TEXT,
    requester_chat_id TEXT, requester_thread_id TEXT,
    UNIQUE(agent_name, email)
);

-- access_control migration also adds to telegram_chat_links:
--   verified_email TEXT, verified_at TEXT
```

Access-control flow (#311): `ChannelAdapter.resolve_verified_email()` maps native channel identity → verified email; `message_router` runs a single gate — owner/admin/`agent_sharing` → `open_access` → upsert pending `access_requests` row. Approval inserts into `agent_sharing`, whitelists the email (if email auth on), and fires a fire-and-forget notification on the requester's originating channel (telegram/slack/whatsapp only; bypasses `allow_proactive` and per-recipient rate limit — the user initiated the request; outcome audit-logged; delivery failure never rolls back the approval) (#951). Group chats bypass the gate; agents with both policy flags off retain legacy permissive behavior.

**channel_client_blocks** (trinity-enterprise#21 — an owner's per-agent block on one channel client): `id`, `agent_name`, `channel`, `client_id` (the channel-native sender id the router sees), `blocked_at`, `blocked_by_id`, `blocked_by_email`, `reason`; `UNIQUE(agent_name, channel, client_id)`. Read by `message_router` before every other gate step; CASCADE in the agent-cleanup registry.

**guardrail_events** (trinity-enterprise#165, GUARD-005 — one row per guardrail event an agent's own key reported): `id`, `agent_name`, `event_id`, `occurred_at` (agent-reported), `received_at` (server), `kind`, `hook`, `tool`, `code`, `execution_id` (attribution only, **no FK** — execution rows have their own retention), `details` (JSON object of the allowlisted fields); `UNIQUE(agent_name, event_id)` (idempotent resend). Indexes `(agent_name, occurred_at)` (the read), `(execution_id)` (the counts), `(received_at)` (the sweep — keyed on the server clock so an agent-reported far-future time cannot make a row immortal). Dual-track: SQLite `guardrail_events_table` + Alembic `0125_guardrail_events`. CASCADE in the agent-cleanup registry; `guardrail_event_retention_days` (default 90).

**mcp_api_keys:**
```sql
CREATE TABLE mcp_api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    key_prefix TEXT NOT NULL,
    key_hash TEXT UNIQUE NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    usage_count INTEGER DEFAULT 0,
    is_active INTEGER DEFAULT 1,
    user_id INTEGER NOT NULL,
    agent_name TEXT,                 -- non-null for agent-scoped keys
    scope TEXT DEFAULT 'user',       -- user | agent | system | connector | portal_delegate
    FOREIGN KEY (user_id) REFERENCES users(id)
);
```

**agent_schedules:**
```sql
CREATE TABLE agent_schedules (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    name TEXT NOT NULL,
    cron_expression TEXT NOT NULL,
    message TEXT NOT NULL,
    enabled INTEGER DEFAULT 1,
    timezone TEXT DEFAULT 'UTC',
    description TEXT,
    owner_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_run_at TEXT,
    next_run_at TEXT,
    model TEXT,                                  -- MODEL-001: override (NULL = agent default)
    timeout_seconds INTEGER,                     -- #913: NULL = inherit agent cap
    webhook_token TEXT,                          -- WEBHOOK-001: 43-char urlsafe token, nullable
    webhook_enabled INTEGER DEFAULT 0,           -- WEBHOOK-001
    webhook_secret_encrypted TEXT,               -- ent#77: AES-256-GCM HMAC signing secret (Invariant #12), nullable
    webhook_auth_enabled INTEGER DEFAULT 0,      -- ent#77: gate signature verification in the public trigger
    deliver_to_workspace_email TEXT,             -- ent#498: land this schedule's output in one
                                                --   person's Main Workspace chat; NULL = no delivery
    email_results_user_id INTEGER,               -- ent#1391: mail each run's result to this person (set only
                                                --   by them, via .../email-me); the address is read from their
                                                --   account at each send; NULL = no mail
    email_results_error TEXT,                    -- ent#1391: why the last result mail did not go (NULL = it went)
    email_results_error_at TEXT,
    deleted_at TEXT,                             -- #834: NULL = live; set = soft-deleted
    FOREIGN KEY (owner_id) REFERENCES users(id)
);

CREATE INDEX idx_agent_schedules_deleted_at
    ON agent_schedules(deleted_at) WHERE deleted_at IS NOT NULL;
```

**schedule_executions:**
```sql
CREATE TABLE schedule_executions (
    id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    duration_ms INTEGER,
    message TEXT NOT NULL,
    response TEXT,
    error TEXT,
    triggered_by TEXT NOT NULL,
    model_used TEXT,                             -- MODEL-001
    queued_at TEXT,                              -- BACKLOG-001: when task entered backlog
    backlog_metadata TEXT,                       -- BACKLOG-001: JSON identity/request for drain replay
    retry_count INTEGER DEFAULT 0,               -- #678: in-line auto-retry count (reader-race recovery)
    fan_out_id TEXT,                             -- FANOUT-001: parent fan-out operation ID
    loop_id TEXT,                                -- #740: parent agent_loops.id
    claim_token TEXT,                            -- #1081 Phase 0 (dark): pull-worker lease CAS token (NULL on push/#1083 rows)
    lease_expires_at TEXT,                       -- #1081 Phase 0 (dark): ISO-Z lease deadline; non-NULL ⇒ owned by the lease-reaper
    claimed_by_worker TEXT,                      -- #1081 Phase 0 (dark): opaque pull-worker identity that holds the lease
    redelivery_count INTEGER DEFAULT 0,          -- #1081 Phase 3 (#429/#1402): lease-reaper re-delivery count (distinct from retry_count)
    source_channel TEXT,                         -- ent#117: originating channel (telegram|slack|whatsapp) for voice-reply delivery;
                                                 -- also 'portal' (#2157) — a surface stamp, NOT a delivery leg (no chat id)
    source_channel_chat_id TEXT,                 -- ent#117: channel destination (chat/channel id)
    source_channel_thread TEXT,                  -- ent#117: channel thread id (nullable)
    source_channel_agent TEXT,                   -- ent#265: binding-agent for channel report-back (NULL = executing agent)
    turn_integrity TEXT,                         -- #2467: JSON turn-integrity flags (background_tasks_killed records +
                                                 -- background_tasks_pending_at_exit), derived backend-side at terminal write;
                                                 -- NULL = no evidence, never "verified healthy"
    chain_depth INTEGER,                         -- #2806: agent-to-agent hops from a non-agent root; NULL = root (0).
                                                 -- Stamped 1 + MAX(caller's running depths) on agent-principal children
    chat_session_id TEXT,                        -- #3380: the /chat thread this turn answers (NULL = not a /chat turn);
                                                 -- read by the #2944 watchdog claim to write the recovered reply
    run_context TEXT,                            -- trinity-enterprise#1987: what the run-context admitter noted about the agent call
                                                 -- that started this row; opaque, never served. NULL = nothing noted
    FOREIGN KEY (schedule_id) REFERENCES agent_schedules(id)
);

-- BACKLOG-001: partial index for cheap atomic FIFO claim
CREATE INDEX idx_executions_queued ON schedule_executions(agent_name, queued_at)
    WHERE status = 'queued';
-- #740: partial index for joining executions back to their parent loop
CREATE INDEX idx_executions_loop ON schedule_executions(loop_id)
    WHERE loop_id IS NOT NULL;
```

**agent_loops + agent_loop_runs** (#740 — see [Sequential Agent Loops](execution.md#sequential-agent-loops-740-ui-1106)):
```sql
CREATE TABLE agent_loops (
    id TEXT PRIMARY KEY,                         -- 'loop_<urlsafe>'
    agent_name TEXT NOT NULL,
    message_template TEXT NOT NULL,              -- supports {{run}} and {{previous_response}}
    max_runs INTEGER NOT NULL,                   -- 1–100 hard cap
    stop_signal TEXT,                            -- NULL = fixed mode; set = until mode
    delay_seconds INTEGER NOT NULL DEFAULT 0,
    timeout_per_run INTEGER,                     -- NULL = agent's execution_timeout_seconds
    max_duration_seconds INTEGER,                -- #1156: NULL = no wall-clock deadline (≤7d when set)
    max_cost_usd REAL,                           -- #1155: NULL = no cost budget (gt=0 when set)
    no_progress_threshold INTEGER,               -- #1157: NULL = disabled (legacy); 0 = off; ≥2 = stop after K identical responses
    on_failure TEXT NOT NULL DEFAULT 'abort',    -- #1167: abort (fail-fast) | continue (tolerate failed iterations)
    max_consecutive_failures INTEGER NOT NULL DEFAULT 3,  -- #1167: continue-mode cutoff (1–100)
    model TEXT,
    allowed_tools TEXT,                          -- JSON array
    status TEXT NOT NULL,                        -- queued | running | completed | completed_with_errors | stopped | failed | interrupted
    runs_completed INTEGER NOT NULL DEFAULT 0,
    failed_runs INTEGER NOT NULL DEFAULT 0,      -- #1167: tolerated-failure count (continue mode)
    stop_reason TEXT,                            -- max_runs_reached | stop_signal_matched | user_stopped | deadline_exceeded | budget_exhausted | no_progress | max_consecutive_failures | error | interrupted
    last_response TEXT,
    error TEXT,
    started_by_user_id INTEGER,
    started_by_user_email TEXT,
    source_agent_name TEXT,
    source_mcp_key_id TEXT,
    source_mcp_key_name TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    chain_depth INTEGER,                         -- #2973: starter's inherited chain depth; NULL = root
    run_context TEXT                             -- trinity-enterprise#1987: the starting call's note, stamped on every iteration
);
CREATE INDEX idx_loops_agent ON agent_loops(agent_name);
CREATE INDEX idx_loops_status ON agent_loops(status);
CREATE INDEX idx_loops_user ON agent_loops(started_by_user_id);

CREATE TABLE agent_loop_runs (
    id TEXT PRIMARY KEY,                         -- 'lr_<urlsafe>'
    loop_id TEXT NOT NULL,
    run_number INTEGER NOT NULL,                 -- 1-indexed
    execution_id TEXT,                           -- joins back to schedule_executions
    status TEXT NOT NULL,                        -- running | completed | failed
    response TEXT,                               -- full response for this iteration
    error TEXT,
    cost REAL,
    duration_ms INTEGER,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    FOREIGN KEY (loop_id) REFERENCES agent_loops(id)
);
CREATE INDEX idx_loop_runs_loop ON agent_loop_runs(loop_id, run_number);
```

**agent_reminders** (#1296 — see [Agent Self-Reminders](execution.md#agent-self-reminders-1296)). Durable
one-shot deferred self-trigger; the standalone scheduler arms a `DateTrigger` per pending row.
Dual-track migration (SQLite `agent_reminders_table` + Alembic `0028_agent_reminders`); `AGENT_REFS`
CASCADE (rename cascade + purge). Status: `pending → firing → fired` / `firing → pending|failed` /
`pending → cancelled`:
```sql
CREATE TABLE agent_reminders (
    id TEXT PRIMARY KEY,                        -- 'rem_<hex>'
    agent_name TEXT NOT NULL,                   -- target == source (self-reminder)
    message TEXT NOT NULL,
    fire_at TEXT NOT NULL,                      -- ISO-Z absolute (relative delay resolved at create)
    status TEXT NOT NULL DEFAULT 'pending',     -- pending | firing | fired | cancelled | failed
    model TEXT,                                 -- optional override
    timeout_seconds INTEGER,                    -- optional; clamped to agent cap at create
    allowed_tools TEXT,                         -- optional JSON array
    owner_id INTEGER,                           -- resolved owner (provenance)
    created_by_email TEXT,                      -- denormalized owner email (provenance)
    source_agent_name TEXT,                     -- the agent that set it (provenance)
    source_mcp_key_id TEXT,                     -- MCP key id that set it (provenance)
    execution_id TEXT,                          -- latest fire attempt's execution row
    fire_attempts INTEGER NOT NULL DEFAULT 0,   -- at-least-once retry counter (≤ MAX_REMINDER_FIRE_ATTEMPTS)
    firing_at TEXT,                             -- in-flight fire start (stale-firing reclaim threshold)
    error TEXT,                                 -- last-attempt failure detail
    created_at TEXT NOT NULL,
    fired_at TEXT,
    cancelled_at TEXT
);
CREATE INDEX idx_agent_reminders_agent ON agent_reminders(agent_name);
-- Partial index covers BOTH the pending-scan and the stale-firing reclaim.
CREATE INDEX idx_agent_reminders_active ON agent_reminders(fire_at)
    WHERE status IN ('pending', 'firing');
```

**agent_activities** (unified activity stream):
```sql
CREATE TABLE agent_activities (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    activity_type TEXT NOT NULL,            -- chat_start, chat_end, tool_call, schedule_start, schedule_end, agent_collaboration
    activity_state TEXT NOT NULL,           -- started, completed, failed, cancelled (#1332)
    parent_activity_id TEXT,                -- link to parent activity (tool → chat)
    started_at TEXT NOT NULL,
    completed_at TEXT,
    duration_ms INTEGER,
    user_id INTEGER,
    triggered_by TEXT NOT NULL,             -- user, schedule, agent, system
    related_chat_message_id TEXT,           -- FK to chat_messages (observability link)
    related_execution_id TEXT,              -- FK to schedule_executions (observability link)
    details TEXT,                           -- JSON: tool_name, target_agent, etc.
    error TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id),
    FOREIGN KEY (parent_activity_id) REFERENCES agent_activities(id),
    FOREIGN KEY (related_chat_message_id) REFERENCES chat_messages(id),
    FOREIGN KEY (related_execution_id) REFERENCES schedule_executions(id)
);

CREATE INDEX idx_activities_agent ON agent_activities(agent_name, created_at DESC);
CREATE INDEX idx_activities_type ON agent_activities(activity_type);
CREATE INDEX idx_activities_state ON agent_activities(activity_state);
CREATE INDEX idx_activities_user ON agent_activities(user_id);
CREATE INDEX idx_activities_parent ON agent_activities(parent_activity_id);
CREATE INDEX idx_activities_chat_msg ON agent_activities(related_chat_message_id);
CREATE INDEX idx_activities_execution ON agent_activities(related_execution_id);
```

Data strategy: `chat_messages.tool_calls` holds the aggregated JSON summary; `agent_activities` holds granular per-tool rows; observability fields (cost, context) live in `chat_messages`/`schedule_executions` only — activity queries JOIN for them.

**chat_sessions / chat_messages** (persistent chat — survives container restarts/deletions; auto-created per user+agent; access control: own messages only, admins all). The authenticated Chat tab's `/task` writer (`chat_persistence_service.py::persist_chat_session`, extracted from `routers/chat.py` by #1483; shared by the sync + async branches; guarded on a SUCCESS terminal) is **fail-loud** (#1444): a persistence error logs at ERROR with a stack trace (message carries agent + execution_id + exc-type only, and the SQLAlchemy engine sets `hide_parameters=True` in `db/engine.py` so a DB-error traceback can't leak bound values either — no user content in message or trace) and never re-raises past a completed, billed turn — the sync branch surfaces a `chat_persist_failed` marker on the response. A caller-supplied `chat_session_id` is **owner-checked** (`session.user_id == caller`) before appending (closes an IDOR); on mismatch the write falls through to the caller's own session. The in-process path is the only persister — the #1083 fire-and-forget callback path is structurally unreachable by a manual `/task` (`ASYNC_DISPATCH_ELIGIBLE_TRIGGERS` = `{schedule, webhook}`), so callback-path persistence is deferred to the pull-mode epic. Schema: A connector key's turns are kept in a session with `status = 'connector'` (#5227), which `db/chat.py` leaves out of every read that does not ask for it.
```sql
CREATE TABLE chat_sessions (
    id TEXT PRIMARY KEY,                  -- urlsafe token
    agent_name TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    user_email TEXT NOT NULL,
    started_at TEXT NOT NULL,
    last_message_at TEXT NOT NULL,
    message_count INTEGER DEFAULT 0,      -- user + assistant
    total_cost REAL DEFAULT 0.0,
    total_context_used INTEGER DEFAULT 0,
    total_context_max INTEGER DEFAULT 200000,
    status TEXT DEFAULT 'active',         -- 'active' or 'closed'
    subscription_id TEXT,
    cached_claude_session_id TEXT,        -- #3127: Claude session a pulled /chat turn resumes (pull pilots only)
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE INDEX idx_chat_sessions_agent ON chat_sessions(agent_name);
CREATE INDEX idx_chat_sessions_user ON chat_sessions(user_id);
CREATE INDEX idx_chat_sessions_status ON chat_sessions(status);

CREATE TABLE chat_messages (
    id TEXT PRIMARY KEY,                  -- urlsafe token
    session_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,             -- denormalized for queries
    user_id INTEGER NOT NULL,
    user_email TEXT NOT NULL,
    role TEXT NOT NULL,                   -- 'user' or 'assistant'
    content TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    cost REAL,                            -- assistant only (NULL for user)
    context_used INTEGER,
    context_max INTEGER,
    tool_calls TEXT,                      -- JSON array (assistant only)
    execution_time_ms INTEGER,
    FOREIGN KEY (session_id) REFERENCES chat_sessions(id),
    FOREIGN KEY (user_id) REFERENCES users(id)
);

CREATE INDEX idx_chat_messages_session ON chat_messages(session_id);
CREATE INDEX idx_chat_messages_agent ON chat_messages(agent_name);
CREATE INDEX idx_chat_messages_user ON chat_messages(user_id);
CREATE INDEX idx_chat_messages_timestamp ON chat_messages(timestamp);
```

**agent_sessions / agent_session_messages** (per-platform-user resumable sessions — see [Resumable Turns](execution.md#resumable-turns)):
```sql
CREATE TABLE agent_sessions (
    id TEXT PRIMARY KEY,                           -- urlsafe token
    agent_name TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    user_email TEXT NOT NULL,
    started_at TEXT NOT NULL,
    last_message_at TEXT NOT NULL,
    message_count INTEGER DEFAULT 0,
    total_cost REAL DEFAULT 0.0,
    total_context_used INTEGER DEFAULT 0,
    total_context_max INTEGER DEFAULT 200000,
    status TEXT DEFAULT 'active',                  -- active | archived | reset
    subscription_id TEXT,
    cached_claude_session_id TEXT,                 -- THE primitive — Claude Code UUID for --resume
    last_resume_at TEXT,
    consecutive_resume_failures INTEGER DEFAULT 0, -- drives the resume-fallback path
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE INDEX idx_agent_sessions_agent_user ON agent_sessions(agent_name, user_id);
CREATE INDEX idx_agent_sessions_status ON agent_sessions(status);

CREATE TABLE agent_session_messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    user_email TEXT NOT NULL,
    role TEXT NOT NULL,                            -- user | assistant
    content TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    cost REAL,
    context_used INTEGER,
    context_max INTEGER,
    cache_read_tokens INTEGER,                     -- prompt-cache hit observability across resume turns
    tool_calls TEXT,                               -- JSON
    execution_time_ms INTEGER,
    claude_session_id TEXT,                        -- per-message UUID Claude actually ran under (audit; changes on fallback/reset)
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE INDEX idx_agent_session_messages_session ON agent_session_messages(session_id);
CREATE INDEX idx_agent_session_messages_user ON agent_session_messages(user_id);
```

ON DELETE CASCADE is aspirational (`PRAGMA foreign_keys` is off platform-wide); `delete_session()` deletes child rows explicitly.

**agent_permissions** (agent-to-agent access — enforced at the MCP layer, see Auth section):
```sql
CREATE TABLE agent_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_agent TEXT NOT NULL,           -- agent making calls
    target_agent TEXT NOT NULL,           -- agent being called
    granted_by TEXT NOT NULL,             -- user ID who granted permission
    created_at TEXT NOT NULL,
    UNIQUE(source_agent, target_agent),
    FOREIGN KEY (granted_by) REFERENCES users(id)
);
CREATE INDEX idx_agent_permissions_source ON agent_permissions(source_agent);
CREATE INDEX idx_agent_permissions_target ON agent_permissions(target_agent);
```

**agent_shared_folder_config** (shared folders — exposing agents publish a Docker volume at `/home/developer/shared-out`; consumers with `agent_permissions` mount it at `/home/developer/shared-in/{agent}`; container recreated on restart when mount config changes; volume ownership fixed to UID 1000):
```sql
CREATE TABLE agent_shared_folder_config (
    agent_name TEXT PRIMARY KEY,
    expose_enabled INTEGER DEFAULT 0,     -- 1 = expose /home/developer/shared-out
    consume_enabled INTEGER DEFAULT 0,    -- 1 = mount permitted agents' folders
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_shared_folders_expose ON agent_shared_folder_config(expose_enabled);
CREATE INDEX idx_shared_folders_consume ON agent_shared_folder_config(consume_enabled);
```

**agent_shared_files** (FILES-001 — see [Outbound File Sharing](integrations.md#outbound-file-sharing-files-001)):
```sql
CREATE TABLE agent_shared_files (
    id TEXT PRIMARY KEY,                  -- UUID
    agent_name TEXT NOT NULL,
    filename TEXT NOT NULL,               -- display name in download
    stored_filename TEXT NOT NULL,        -- UUID filename under /data/agent-files/
    size_bytes INTEGER NOT NULL,
    mime_type TEXT,                       -- python-magic detected
    download_token TEXT UNIQUE NOT NULL,  -- secrets.token_urlsafe(32), 192-bit
    created_by TEXT NOT NULL,             -- agent name (or user for admin-created)
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,             -- default 7d
    revoked_at TEXT,
    one_time INTEGER DEFAULT 0,           -- deferred: one-time link mode (column reserved)
    consumed_at TEXT,                     -- deferred
    download_count INTEGER DEFAULT 0,
    last_downloaded_at TEXT,
    addressed_to_email TEXT,              -- ent#549: whose Files tab lists the row; NULL + NULL channel = the owner only
    addressed_to_channel TEXT,            -- ent#549: `whatsapp:+…` / `telegram:<chat>` — DISPLAY ONLY, never filtered on
    audience_source TEXT,                 -- ent#549: turn | override | channel | none | ambiguous; NULL = pre-column row
    FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name)
        ON DELETE CASCADE ON UPDATE CASCADE   -- aspirational; manual cascade per platform convention
);
CREATE INDEX idx_agent_files_agent ON agent_shared_files(agent_name);
CREATE INDEX idx_agent_files_token ON agent_shared_files(download_token);
CREATE INDEX idx_agent_files_expires ON agent_shared_files(expires_at) WHERE revoked_at IS NULL;
```

**portal_file_dismissals** (#2582 / ent#548 — a Workspace viewer removes an agent-shared
file from *their* list without revoking the share):
```sql
CREATE TABLE portal_file_dismissals (
    client_email TEXT NOT NULL,           -- lowercased; the row IS the per-viewer scope
    file_id TEXT NOT NULL,                -- agent_shared_files.id — deliberately NOT validated on write
    agent_name TEXT NOT NULL,             -- load-bearing, see below
    dismissed_at TEXT NOT NULL,
    PRIMARY KEY (client_email, file_id)
);
CREATE INDEX idx_portal_file_dismissals_file ON portal_file_dismissals(file_id);
```
Both tracks (Invariant #9): SQLite `portal_file_dismissals_table` in `db/migrations.py`,
PostgreSQL Alembic `0058_portal_file_dismissals`. **No `enterprise_` prefix** — that prefix
on the portal tables is retained history, not a convention to extend.

Three properties are deliberate. **`agent_name` is not decoration**: `agent_shared_files`
is registered `AgentRef(..., Policy.CASCADE)`, so deleting an agent hard-deletes its share
rows *without going through the revoke sweeper* and would orphan every dismissal keyed on
those ids forever; worse, a table with no agent column would sidestep the very guard that
exists to catch this (`tests/unit/test_agent_cleanup_parity.py`). It is therefore
registered as `AgentRef("portal_file_dismissals", "agent_name", Policy.CASCADE)`. **The PK
leads with `client_email`** because the read path is `dismissed_file_ids(email)` →
`WHERE client_email = ?`, called per participant per turn end; the secondary index on
`file_id` serves the sweeper, which is the only reader that asks the other question. And
the write **does not check that `file_id` exists** — a 404 for an unknown id would be an
existence oracle over every share in the install (Invariant #8), the same fork
`set_chat_star` already resolved the same way; a row cap bounds the write instead. Both
purge paths in `db/agent_shared_files.py` (`delete_expired_and_revoked` and
`delete_for_agent`) delete the matching dismissals in the same transaction.

**public_user_memory_writes** (ent#637 — every write to the MEM-001 `agent_notes` section,
so a person can see that a scheduled run touched their memory and undo it; also ent#419's
"write history with rollback" layer; since trinity-enterprise#962 the summarizer's
`conversation_summary` changes too, marked by `section`):
```sql
CREATE TABLE public_user_memory_writes (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    user_email TEXT NOT NULL,
    execution_id TEXT,
    triggered_by TEXT NOT NULL,           -- the execution's trigger; 'schedule' for a seat run
    schedule_id TEXT,
    previous_notes TEXT NOT NULL DEFAULT '',   -- what undo restores
    new_notes TEXT NOT NULL DEFAULT '',
    written_at TEXT NOT NULL,
    undone_at TEXT,
    undone_by TEXT,                        -- the person, or the operator (ent#962)
    section TEXT NOT NULL DEFAULT 'notes'  -- 'notes' | 'summary' (ent#962); a summary row's
                                           -- previous_/new_notes hold SUMMARY text
);
CREATE INDEX idx_public_user_memory_writes_lookup ON public_user_memory_writes(agent_name, user_email, written_at);
```

**agent_memory_facts** (trinity-enterprise#1022, MEM-002 — one row per retrieved-memory
fact; `user_email = ''` is the agent scope, shared with the owner; never NULL so the
partial unique index holds on both engines; `embedding` is a float32 LE vector,
`BLOB` on SQLite / `BYTEA` on PostgreSQL via `to_postgres_table_ddl`; forget is a
soft delete recording who; Alembic `0108`. `agent_ownership.memory_opt_out INTEGER
DEFAULT 0` is the per-agent opt-out, Alembic `0109`. `updated_by_execution_id` is the
last run that rewrote or retired the row — `execution_id` stays the run it was born
in — and `agent_memory_fact_events` below is the journal; both Alembic `0110`.)
```sql
CREATE TABLE agent_memory_facts (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    user_email TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    embedding BLOB NOT NULL,
    embedding_model TEXT NOT NULL,
    source TEXT NOT NULL,
    execution_id TEXT,
    updated_by_execution_id TEXT,
    recall_count INTEGER DEFAULT 0,
    last_recalled_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    deleted_by TEXT
);
CREATE INDEX idx_agent_memory_facts_scope ON agent_memory_facts(agent_name, user_email, deleted_at);
CREATE UNIQUE INDEX idx_agent_memory_facts_live_hash ON agent_memory_facts(agent_name, user_email, text_hash) WHERE deleted_at IS NULL;
```

**agent_memory_fact_events** (trinity-enterprise#1022 — the retrieval-memory journal: one
append-only row per op on a fact or on a candidate that never became one — `add` /
`update` / `delete` / `none` / `screened` / `prune` / `recall` / `forget` — keyed to the
execution that did it, with the candidate the extractor proposed, the text it replaced
and the neighbour ids the reconciler was shown; `score` is the recall cosine; `actor` the
person who forgot. Rows older than 90 days are dropped per agent at the next retain.
Written only by `services/memory_service.py` and the forget route; `AgentRef(…, CASCADE)`.)
```sql
CREATE TABLE agent_memory_fact_events (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    user_email TEXT NOT NULL DEFAULT '',
    fact_id TEXT,
    op TEXT NOT NULL,
    execution_id TEXT,
    candidate_text TEXT,
    previous_text TEXT,
    neighbour_ids TEXT,
    score REAL,
    actor TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_agent_memory_fact_events_fact ON agent_memory_fact_events(agent_name, fact_id, created_at);
CREATE INDEX idx_agent_memory_fact_events_execution ON agent_memory_fact_events(agent_name, execution_id);
```
Both tracks: SQLite `public_user_memory_writes_table`, Alembic `0066_public_user_memory_writes`;
`AgentRef("public_user_memory_writes", "agent_name", Policy.CASCADE)`. Written only by
`db/public_links.py::write_user_memory_agent_notes` (`section='notes'`) and
`update_user_memory_conversation_summary` (`section='summary'`, `triggered_by='summarizer'`,
only when the text changed; a compare-and-set on `expected_previous`), each in the same
transaction as the blob replace and under the row lock (`_read_blob_for_update`: PostgreSQL
`FOR UPDATE`, SQLite the RESERVED-lock no-op write), so `previous_notes` is what the row held
at that instant. `section` is the ent#962 column, both tracks (SQLite
`public_user_memory_writes_section`, Alembic `0120`). Not keyed to
`public_user_memory.id` — that row is created on demand; `(agent_name, user_email)` is the
identity. Undo (`undo_user_memory_write`) is latest-first over the open (`undone_at IS NULL`)
writes of one `(agent, email)` **within the write's section**; a foreign write id is
`not_found`, never a 403 (Invariant #8). Readers default to `section='notes'`; the Alembic downgrade deletes the summary rows before dropping the column, so no summary text is ever relabelled as notes. No retention:
rows live until the agent is deleted (a bound is a follow-up).

**agent_role_readiness** (ent#527 / #663 — the agent owner's readiness stamp for a role companion):
```sql
CREATE TABLE agent_role_readiness (
    agent_name TEXT PRIMARY KEY,
    status TEXT NOT NULL,        -- calibrating | ready
    changed_at TEXT NOT NULL,
    changed_by TEXT NOT NULL     -- the owner's email
);
```
Both tracks: SQLite `agent_role_readiness_table`, Alembic `0067_agent_role_readiness`;
`AgentRef("agent_role_readiness", "agent_name", Policy.CASCADE)`. Platform-side because
`template.yaml`'s `x-role.status` is agent-writable and only the owner may flip a companion.

**seat_decisions** (trinity-enterprise#638 / R25 — the seat-level decision record):
```sql
CREATE TABLE seat_decisions (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    seat_email TEXT NOT NULL,            -- lower-cased; the ent#637 seat scope
    outcome TEXT NOT NULL,               -- approved | deferred | killed
    decided TEXT NOT NULL,               -- one line
    alternatives TEXT NOT NULL,          -- JSON list, >= 1 (none = a note, refused)
    criterion TEXT NOT NULL,             -- the reusable part
    reversal TEXT NOT NULL,              -- what would reverse it
    decided_by_role TEXT, decided_by_person TEXT NOT NULL,
    decided_at TEXT NOT NULL, review_by TEXT NOT NULL,   -- YYYY-MM-DD; `expired` is COMPUTED on read
    notes TEXT,                          -- the only prose
    ask_class TEXT,                      -- slug; groups the graduation evidence
    scope TEXT NOT NULL DEFAULT 'seat',  -- seat | direction
    status TEXT NOT NULL DEFAULT 'active',  -- active | superseded | closed | reversed | routed
    supersedes_id TEXT, cites TEXT NOT NULL DEFAULT '[]', request_id TEXT,
    close_reason TEXT, closed_at TEXT, closed_by TEXT, reconfirmed_at TEXT,
    source_execution_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX idx_seat_decisions_seat ON seat_decisions(agent_name, seat_email, status);
CREATE INDEX idx_seat_decisions_review ON seat_decisions(agent_name, review_by);
```
Both tracks: SQLite `seat_decisions_table`, Alembic `0071_seat_decisions` (← `0070`);
`AgentRef("seat_decisions", "agent_name", Policy.CASCADE)`. Rows are the history: a
correction inserts a new row with `supersedes_id` and flips the old one to `superseded`
in one CAS transaction (`db/seat_decisions.py::supersede_seat_decision`); nothing is
deleted or edited in place. JSON lists ride in TEXT (no JSON type on either engine);
every stat is computed in Python over one seat's rows.

**seat_ask_class_state** (trinity-enterprise#641 / P12 — the autonomy dial's earned half):
```sql
CREATE TABLE seat_ask_class_state (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL, seat_email TEXT NOT NULL, ask_class TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'on_request',   -- on_request | graduated  (EARNED, not live)
    blocked_by TEXT NOT NULL DEFAULT '[]',      -- JSON list of named blockers
    evidence TEXT NOT NULL DEFAULT '{}',        -- criterion, decision ids, counts, rule_version
    evidence_hash TEXT,                         -- the CAS key; an unchanged verdict writes nothing
    evidence_expires_at TEXT,                   -- the EARLIEST review_by of the window
    guard_metric TEXT NOT NULL DEFAULT 'not_assessed',  -- not_assessed | capped | clear
    held INTEGER NOT NULL DEFAULT 0, held_by TEXT, held_at TEXT,
    promoted_at TEXT, demoted_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(agent_name, seat_email, ask_class)
);
CREATE INDEX idx_seat_ask_class_state_seat ON seat_ask_class_state(agent_name, seat_email);
```
Both tracks: SQLite `seat_ask_class_state_table`, Alembic `0113_seat_ask_class_state`

**terms_acceptances** (trinity-enterprise#1107 — terms of use per instance):
```sql
CREATE TABLE terms_acceptances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    email TEXT,
    terms_version TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    door TEXT,                -- the invitation id an optional module binds the row to, else NULL
    actor_ip TEXT,
    UNIQUE(user_id, terms_version)
);
CREATE INDEX idx_terms_acceptances_email ON terms_acceptances(email);
```
One row per (person, terms version): the record of which text they accepted and when; a version bump asks again. The text itself is four `system_settings` rows (`terms_required`, `terms_title`, `terms_text`, `terms_version`) resolved with a shipped default — no seed row. `email` is nullable (an admin account may have none). Both tracks: SQLite `terms_acceptances_table`, Alembic `0119_terms_acceptances`. An optional module that kept its own record before copies it across through its own migration (an INSERT is data, never an ALTER).
(← `0107_skill_sources_follow_bundled_pin`); `AgentRef(..., Policy.CASCADE)`. The row holds only what was EARNED —
the instance level, the agent's autonomy switch and the clock are ANDed at read
time (`services/autonomy_dial_service.live_verdict`), never materialised. The
instance LEVEL is not a table at all: one validated `system_settings` key,
`autonomy_dial_level:instance`.

**agent_event_subscriptions / agent_events** (EVT-001 — agent event pub/sub):
```sql
CREATE TABLE agent_event_subscriptions (
    id TEXT PRIMARY KEY,
    subscriber_agent TEXT NOT NULL,       -- agent receiving events
    source_agent TEXT NOT NULL,           -- agent emitting events
    event_type TEXT NOT NULL,             -- namespaced event type
    target_message TEXT NOT NULL,         -- message template with {{payload.field}}
    enabled INTEGER DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    UNIQUE(subscriber_agent, source_agent, event_type)
);
CREATE TABLE agent_events (
    id TEXT PRIMARY KEY,
    source_agent TEXT NOT NULL,
    event_type TEXT NOT NULL,             -- agent-emitted, OR backend-emitted 'agent.task.completed'/'agent.task.failed' (#1578)
    payload TEXT,                         -- JSON
    subscriptions_triggered INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);
```

`agent_events` rows are written by **agent-emitted** `emit_event` (EVT-001) AND by the **system-emitted** task-completion emitter (#1578), which persists a row ONLY when a matching subscription exists — see [Task Completion Events](execution.md#task-completion-events-1578).

**slack_workspaces** (SLACK-002):
```sql
CREATE TABLE slack_workspaces (
    id TEXT PRIMARY KEY,
    team_id TEXT UNIQUE NOT NULL,          -- Slack workspace team ID
    team_name TEXT,
    bot_token TEXT NOT NULL,               -- AES-256-GCM JSON envelope of OAuth token
    connected_by TEXT,
    connected_at TEXT NOT NULL,
    enabled INTEGER DEFAULT 1
);
```

`bot_token` is a TEXT column whose contents are an AES-256-GCM JSON envelope (not renamed for backward compatibility); the read path in `db/slack_channels.py:_decrypt_token` handles both encrypted and legacy plaintext (`xoxb-*`) values, and plaintext rows are re-encrypted on next backend restart by the `slack_bot_token_encryption` migration (#453).

**slack_link_connections** (SLACK-001 — one Slack workspace = one public link = one agent; coexists with `slack_workspaces` (SLACK-002 multi-agent routing) — different products, different OAuth installations possible):
```sql
CREATE TABLE slack_link_connections (
    id TEXT PRIMARY KEY,
    link_id TEXT NOT NULL UNIQUE,          -- FK to agent_public_links
    slack_team_id TEXT NOT NULL UNIQUE,
    slack_team_name TEXT,
    slack_bot_token TEXT NOT NULL,         -- AES-256-GCM JSON envelope (same pattern as slack_workspaces.bot_token)
    connected_by TEXT NOT NULL,
    connected_at TEXT NOT NULL,
    enabled INTEGER DEFAULT 1
);
```

**slack_sign_ins** (abilityai/trinity-enterprise#1688 — who redeemed an emailed code in a Slack direct message): `team_id`, `slack_user_id`, `verified_email`, `verified_at`, all TEXT NOT NULL, `PRIMARY KEY (team_id, slack_user_id)`. Only a redeemed code writes it, because its address names an account; a Slack profile address goes nowhere near it. No agent column: agent rename and delete need nothing. Rows go on `logout` and with the workspace row (`delete_slack_workspace`, which no route calls today: disconnecting a public link leaves them, and the 30 days still end them). The awaited address (10 minutes) is in Redis, the code in `email_login_codes` under its own `purpose`. Dual-track: SQLite `slack_sign_ins` + Alembic `0135_slack_sign_ins`; no backfill.

**slack_channel_agents / slack_active_threads** (SLACK-002):
```sql
CREATE TABLE slack_channel_agents (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,                 -- FK to slack_workspaces.team_id
    slack_channel_id TEXT NOT NULL,
    slack_channel_name TEXT,
    agent_name TEXT NOT NULL,
    is_dm_default INTEGER DEFAULT 0,       -- 1 = default agent for DMs
    created_by TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(team_id, slack_channel_id)
);

CREATE TABLE slack_active_threads (
    team_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL,               -- Slack thread timestamp
    agent_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(team_id, channel_id, thread_ts)
);
```

**whatsapp_bindings / whatsapp_chat_links** (WHATSAPP-001 — one Twilio sender per agent, owner brings their own Twilio account; webhook verification dual-factor: URL `webhook_secret` + HMAC-SHA1; Sandbox auto-detected from well-known sender `whatsapp:+14155238886`; DMs only — Twilio's WhatsApp API has no groups; `verified_email`/`verified_at` shipped up-front so #311 Phase 2 is additive):
```sql
CREATE TABLE whatsapp_bindings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL UNIQUE,
    account_sid TEXT NOT NULL,                 -- Twilio AccountSid (public)
    auth_token_encrypted TEXT NOT NULL,        -- AES-256-GCM
    from_number TEXT NOT NULL,                 -- 'whatsapp:+E164'
    messaging_service_sid TEXT,                -- optional; preferred over from_number
    display_name TEXT,                         -- friendly_name from Twilio Account fetch
    is_sandbox INTEGER DEFAULT 0,              -- auto-detected from from_number
    webhook_secret TEXT NOT NULL UNIQUE,       -- 32-byte token_urlsafe
    webhook_url TEXT,                          -- computed from public_chat_url
    enabled INTEGER DEFAULT 1,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT
);
CREATE INDEX idx_whatsapp_bindings_agent ON whatsapp_bindings(agent_name);
CREATE INDEX idx_whatsapp_bindings_webhook ON whatsapp_bindings(webhook_secret);

CREATE TABLE whatsapp_chat_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    binding_id INTEGER NOT NULL REFERENCES whatsapp_bindings(id),
    wa_user_phone TEXT NOT NULL,               -- 'whatsapp:+E164'
    wa_user_name TEXT,                         -- Twilio ProfileName
    session_id TEXT,
    verified_email TEXT,                       -- #311 Phase 2
    verified_at TEXT,
    message_count INTEGER DEFAULT 0,
    last_active TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(binding_id, wa_user_phone)
);
CREATE INDEX idx_whatsapp_chat_links_binding ON whatsapp_chat_links(binding_id);
```

**operator_queue** (OPS-001):
```sql
CREATE TABLE operator_queue (
    id TEXT PRIMARY KEY,               -- #1631: platform-minted uuid4().hex (global row handle)
    agent_name TEXT NOT NULL,
    request_id TEXT,                   -- #1631: agent-authored correlation string; UNIQUE(agent_name, request_id)
    type TEXT NOT NULL,                -- approval, question, alert
    status TEXT NOT NULL DEFAULT 'pending', -- pending, responded, acknowledged, expired, cancelled
    priority TEXT NOT NULL DEFAULT 'medium', -- critical, high, medium, low
    title TEXT NOT NULL,
    question TEXT NOT NULL,
    options TEXT,                       -- JSON array (approval choices)
    context TEXT,                       -- JSON metadata from agent
    execution_id TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    response TEXT,
    response_text TEXT,
    responded_by_id TEXT,               -- withheld from machine keys on get/list (ent#715)
    responded_by_email TEXT,            -- withheld from machine keys on get/list; never written into the agent's file (ent#715)
    responded_at TEXT,
    acknowledged_at TEXT,
    cleared_at TEXT,                    -- #1017: NULL = visible; set = hidden by Clear All (rows deleted by the #1142 retention sweep past operator_queue_retention_days)
    sync_state TEXT,                    -- #2915: confirmed|changed|closed_by_filer|missing|stale_id|unconfirmed (leader-locked poller, edge-triggered)
    sync_detail TEXT,                   -- #2915: closed vocabulary (field names / folded status / failure kind), never agent text
    sync_updated_at TEXT,               -- #2915: transition time
    last_confirmed_at TEXT,             -- #2915: refreshed ≤ once/min per agent, batched
    delivery_state TEXT,                -- #2915: delivered|undelivered|not_applicable
    delivery_detail TEXT,               -- #2915: conflict|http_<code>|unreachable|timeout|entry_missing|entry_changed|closed_by_filer|agent_not_running|platform_minted
    delivery_updated_at TEXT,           -- #2915
    divergence_acknowledged_at TEXT,    -- #2915 (PR #2989 review): the human answered a changed/closed item knowingly; the write-back delivers into the entry as it is now
    addressed_to_email TEXT,            -- ent#364: the human this ask is for; NULL = operator ask. Validated at ingestion against the agent's roster, never trusted from the payload; withheld from machine keys on get/list (ent#715)
    -- trinity-enterprise#611 (SQLite `operator_queue_ask_object` / Alembic `0076_operator_queue_ask_object`; nullable, no backfill):
    disposition TEXT,                   -- answered|cancelled|expired — written in the SAME CAS UPDATE that flips `status`; NULL = ended before the ledger
    disposed_at TEXT,
    disposed_by TEXT,                   -- person|timeout|platform|agent — only a person or the clock ends an ASK, bar one: `agent` is an agent replacing its OWN pending ask, reason `replaced` (#3247); `platform` ends only a platform alert (#3130 superseded flood alarms, #3246 condition_cleared)
    disposed_by_email TEXT,             -- NULL unless disposed_by = person; withheld from machine keys on get/list
    disposition_reason TEXT,            -- the operator's optional cancel reason (≤ 500); never in an audit row, never to a Workspace client. Machine tokens: `replaced` (agent, #3247), `condition_cleared`/`superseded` (platform, #3246), `outcome_unknown` (timeout on an approval the platform did not hold — anything but a gate's — so expiry cannot vouch the action did not go ahead, trinity-enterprise#844)
    batch_id TEXT,                      -- one uuid per bulk-cancel sweep; its re-select is the sweep's CAS winners
    raised_by TEXT,                     -- agent|gate (PR B); NULL for a legacy row or a platform alarm
    channel TEXT,                       -- file|mcp|gate; keyword-only on create, never read from the agent's entry
    to_role TEXT,                       -- PR B: the role an agent-raised ask is addressed to
    resolved_to TEXT,                   -- PR B: JSON list of person refs; withheld from machine keys
    proposal TEXT,                      -- PR B: JSON, the frozen action
    supersedes_expired TEXT,            -- PR B: the agent's own expired predecessor (row uuid)
    subject TEXT,                       -- #3246: a platform alert's condition key `<kind>:<key>`; at most one PENDING row per (agent_name, subject) — partial unique index uq_operator_queue_pending_subject
    last_seen_at TEXT,                  -- #3246: the latest reading of that condition (the count rides in context.seen_count)
    -- #3247 (SQLite `operator_queue_replace` / Alembic `0097_operator_queue_replace`; nullable, no index):
    replaces TEXT,                      -- on the successor: the replaced predecessor (row uuid)
    replaced_by TEXT,                   -- on the predecessor: its successor (row uuid); both stamped in one transaction
    -- trinity-enterprise#1367 (SQLite `operator_queue_raise_history` / Alembic `0127_operator_queue_raise_history`; nullable, no backfill, no index):
    first_raised_at TEXT,               -- on an alert that replaced the agent's own pending alert: the FIRST raise in the chain (ISO-Z). Oldest-first orders and the aging bound read coalesce(first_raised_at, created_at); created_at stays this copy's filing time
    raise_count INTEGER,                -- how many times that condition was raised (>= 2 when set); written with first_raised_at in the replace's transaction, never from the agent's input
    answered_via TEXT,                  -- abilityai/trinity-enterprise#1631: the door an answer came through, as that door names itself (`ask_service.Actor.via`), written in the answer's own UPDATE; NULL = not answered, or answered before the column. Read back only as the label `answered_through`
    ended_for TEXT,                     -- whose turn the agent withdrew or replaced its own ask in: user:<id> | schedule:<id> | nobody | NULL (not known). Written in
                                        -- the same UPDATE as the ending; person view only, as `ended_turn` (trinity-enterprise#1632; Alembic 0134)
    FOREIGN KEY (responded_by_id) REFERENCES users(id)
);
CREATE INDEX idx_operator_queue_agent ON operator_queue(agent_name);
CREATE INDEX idx_operator_queue_status ON operator_queue(status);
CREATE INDEX idx_operator_queue_priority ON operator_queue(priority);
CREATE INDEX idx_operator_queue_type ON operator_queue(type);
CREATE INDEX idx_operator_queue_created ON operator_queue(created_at DESC);
-- #1631: per-agent uniqueness on the agent-authored correlation string
CREATE UNIQUE INDEX idx_operator_queue_agent_request ON operator_queue(agent_name, request_id);
```

**agent_sync_state** (#389 — see [Git Sync Health](agent-lifecycle.md#git-sync-health-389390)):
```sql
CREATE TABLE agent_sync_state (
    agent_name TEXT PRIMARY KEY,
    last_sync_at TEXT,
    last_sync_status TEXT,                 -- 'success' | 'failed' | 'never'
    consecutive_failures INTEGER DEFAULT 0,
    last_error_summary TEXT,
    last_remote_sha_main TEXT,
    last_remote_sha_working TEXT,
    ahead_main INTEGER DEFAULT 0,
    behind_main INTEGER DEFAULT 0,
    ahead_working INTEGER DEFAULT 0,       -- #389 P6: working-branch divergence
    behind_working INTEGER DEFAULT 0,
    git_dir_bytes BIGINT,                  -- #1596: agent .git on-disk size (bloat curve); BIGINT since #2800 (int4 on PG overflowed at 2 GiB)
    pack_count INTEGER,                    -- #1595: packs from `git count-objects -v`
    loose_objects INTEGER,                 -- #1595: loose objects (gc-health signal)
    maintenance_failures INTEGER DEFAULT 0, -- #1595: consecutive failed maintenance attempts
    git_stats_at TEXT,                     -- #4000: when the git stats above were measured (agent-written, coerced)
    diverged_since TEXT,                   -- ent#706: divergence episode start (ISO-Z; set once, cleared at 0/0)
    dirty_files INTEGER,                   -- ent#706: porcelain change count
    dirty_since TEXT,                      -- ent#706: dirt episode start (ISO-Z; cleared at 0)
    last_successful_push_at TEXT,          -- ent#706: last push that landed (heartbeat or operator Push)
    last_check_at TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (agent_name) REFERENCES agent_ownership(agent_name)
);
-- ent#706 columns: SQLite migration `agent_sync_state_divergence`, Alembic
-- `0082_agent_sync_state_divergence`; nullable, no backfill.
CREATE INDEX idx_sync_state_status
    ON agent_sync_state(last_sync_status, consecutive_failures);

-- Also adds to agent_git_config:
--   auto_sync_enabled INTEGER DEFAULT 0
--   freeze_schedules_if_sync_failing INTEGER DEFAULT 0
-- trinity-enterprise#1279 adds to agent_git_config:
--   via_token_provider INTEGER DEFAULT 0  -- created on the repo-token provider's credential (requirements/github.md 11.22 FR-6)
--   SQLite `git_config_via_token_provider`, Alembic `0131_git_config_via_token_provider`
```

**audit_log** (SEC-001 — append-only at the database layer):
```sql
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE NOT NULL,         -- UUID, generated by service layer
    event_type TEXT NOT NULL,              -- AuditEventType (agent_lifecycle, authentication, ...)
    event_action TEXT NOT NULL,            -- specific action ("create", "login_success", etc.)
    actor_type TEXT NOT NULL,              -- user | agent | mcp_client | system
    actor_id TEXT,                         -- user.id, agent_name, or mcp key id
    actor_email TEXT,
    actor_ip TEXT,
    mcp_key_id TEXT,                       -- #2323: populated for EVERY key-authenticated
                                           -- call, not just MCP tool calls (see below)
    mcp_key_name TEXT,
    mcp_scope TEXT,                        -- user | agent | system | connector | portal_delegate | ops
    target_type TEXT,
    target_id TEXT,
    timestamp TEXT NOT NULL,               -- ISO 8601 UTC
    details TEXT,                          -- JSON payload, event-specific
    request_id TEXT,                       -- request correlation id
    source TEXT NOT NULL,                  -- api | mcp | scheduler | system
    endpoint TEXT,                         -- request path
    previous_hash TEXT,                    -- hash chain
    entry_hash TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_audit_log_timestamp ON audit_log(timestamp DESC);
CREATE INDEX idx_audit_log_event_type ON audit_log(event_type, timestamp DESC);
CREATE INDEX idx_audit_log_actor ON audit_log(actor_type, actor_id, timestamp DESC);
CREATE INDEX idx_audit_log_target ON audit_log(target_type, target_id, timestamp DESC);
CREATE INDEX idx_audit_log_mcp_key ON audit_log(mcp_key_id, timestamp DESC);
CREATE INDEX idx_audit_log_request ON audit_log(request_id);

-- Append-only enforcement
CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'Audit log entries cannot be modified'); END;

CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log
WHEN OLD.timestamp > datetime('now', '-365 days')
BEGIN SELECT RAISE(ABORT, 'Audit log entries cannot be deleted within retention period'); END;
```

**canary_violations** (CANARY-001 — one row per fired check per cycle; `observed_state` carries invariant-specific JSON; append-only in practice — no UPDATE/DELETE in the read API):
```sql
CREATE TABLE canary_violations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invariant_id TEXT NOT NULL,            -- 'S-01', 'E-02', 'L-03', ...
    tier TEXT NOT NULL,                    -- 'A' | 'B'
    severity TEXT NOT NULL,                -- 'critical' | 'major' | 'minor'
    snapshot_time TEXT NOT NULL,           -- ISO 8601 UTC
    observed_state TEXT NOT NULL,          -- JSON, invariant-specific
    signal_query TEXT,                     -- the check that fired (debugging aid)
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_canary_violations_invariant
    ON canary_violations(invariant_id, snapshot_time DESC);
CREATE INDEX idx_canary_violations_severity
    ON canary_violations(severity, snapshot_time DESC);
CREATE INDEX idx_canary_violations_snapshot
    ON canary_violations(snapshot_time DESC);
```

**idempotency_keys** (RELIABILITY-006 — see [Idempotency](execution.md#idempotency-reliability-006-525) and Invariant #18):
```sql
CREATE TABLE idempotency_keys (
    scope TEXT NOT NULL,              -- tenant isolation: "agent:{name}" (platform-derived keys) | "agent:{name}:caller:{principal}" (client header keys, ent#830) | "webhook:{token}"
    idempotency_key TEXT NOT NULL,    -- caller-supplied or derived
    execution_id TEXT,               -- nullable (webhook short-circuit has none)
    status TEXT NOT NULL,            -- 'in_flight' | 'completed'
    response_snapshot TEXT,          -- JSON of the original response, for replay
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    claim_token TEXT,                 -- #3298: in_flight owner token; writes are CAS on it
    PRIMARY KEY (scope, idempotency_key)
);
CREATE INDEX idx_idempotency_created ON idempotency_keys(created_at);
```

**agent_compatibility_results** (#668 — see [Agent Compatibility Validation](agent-lifecycle.md#agent-compatibility-validation-668)). Latest-snapshot-per-agent (one row, upserted by `agent_name`); STATIC recomputes live, persisted AI verdicts merge in. Dual-track migration (SQLite `db/migrations.py` + Alembic `migrations/versions/0003_*`); cascade/rename via `AGENT_REFS`:
```sql
CREATE TABLE agent_compatibility_results (
    agent_name TEXT PRIMARY KEY,
    overall_status TEXT NOT NULL,        -- compatible | issues | unavailable
    checks_json TEXT NOT NULL,           -- full last report's check list (JSON)
    hard_count INTEGER NOT NULL DEFAULT 0,
    soft_count INTEGER NOT NULL DEFAULT 0,
    info_count INTEGER NOT NULL DEFAULT 0,
    container_running INTEGER NOT NULL DEFAULT 0,
    ai_ran_at TEXT,                      -- last AI evaluation (NULL = never)
    static_ran_at TEXT,
    updated_at TEXT NOT NULL
);
```

**metric_definitions** (trinity-enterprise#477 — see [requirements §47](../requirements/lifecycle-observability.md) and [agent-custom-metrics.md](../feature-flows/agent-custom-metrics.md)). The per-agent **declared metric registry**: one row per metric an agent's `template.yaml metrics:` block declares, reconciled at create / git pull / reset / sync-`pull_first` / container start / explicit refresh. Dual-track migration (SQLite `metric_definitions_table` + Alembic `0069_metric_definitions`); cascade/rename via `AGENT_REFS` (CASCADE both halves — ent#478 validates points against these rows, so a stale row under a reused agent name would ACCEPT another tenant's points). `UNIQUE(agent_name, name)` is the **rule, not a performance index** — it is `reconcile`'s `on_conflict_do_update` target, so it is declared in `db/tables.py` too (the ent#366 lesson: autogenerate proposes dropping an index the model does not know about, and accepting that turns one reconcile into a second row per metric on every pull). **No CHECK constraints**: `test_1819_rename_cascade_parity` seeds a placeholder row per AGENT_REFS table from NOT NULL introspection, and a `CHECK (type IN …)` breaks that seed — the enums are enforced by the one writer's one parser (`services/template_metrics.py`). Rows are **retired, never deleted** (`status`), because points stored by name still need a definition to interpret them; `type_conflict` records a type change the store **refused** (a shape flip would make prior points uninterpretable) and is cleared when the template agrees again:
```sql
CREATE TABLE metric_definitions (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    name TEXT NOT NULL,                  -- ^[a-z][a-z0-9_]{0,63}$ — ent#478's join key
    type TEXT NOT NULL,                  -- counter|gauge|percentage|status|duration|bytes
    label TEXT, description TEXT, unit TEXT,
    warning_threshold REAL, critical_threshold REAL,
    status_values_json TEXT,             -- [{value, color, label}] for type=status
    cadence TEXT,                        -- as declared ("1h", "PT15M")
    cadence_seconds INTEGER,             -- normalized ONCE; ent#479 never re-parses
    direction TEXT NOT NULL DEFAULT 'neutral',      -- up_good|down_good|neutral
    aggregation TEXT NOT NULL DEFAULT 'last',       -- last|sum|avg
    dimensions_json TEXT,                -- allowed dimension keys (JSON array)
    extensions_json TEXT,                -- the `x-` escape hatch, ≤20 keys / 1 KB
    definition_hash TEXT,                -- sha256 of the canonical normalized entry
    type_conflict TEXT,                  -- a REFUSED type change, surfaced by the read
    status TEXT NOT NULL DEFAULT 'active',          -- active|retired
    source TEXT,                         -- create|import|pull|reset|sync|start|refresh
    first_declared_at TEXT, last_synced_at TEXT, retired_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(agent_name, name)
);
-- idx_metric_definitions_agent_status (agent_name, status)
```

**metric_points** (trinity-enterprise#478 — see [requirements §48](../requirements/lifecycle-observability.md) and [agent-custom-metrics.md](../feature-flows/agent-custom-metrics.md)). The **observation store** `record_metrics` writes: one row per observation of a metric the registry above declares for that agent — inserted, or restated in place when a different value arrives at the same identity (ent#729). Dual-track migrations (SQLite `metric_points_table` + Alembic `0070_metric_points`; restatement columns SQLite `metric_points_restatement` + Alembic `0086_metric_points_restatement`); cascade/rename via `AGENT_REFS` (CASCADE).

```sql
CREATE TABLE metric_points (
    agent_name TEXT NOT NULL,
    metric TEXT NOT NULL,
    ts TEXT NOT NULL,                        -- ISO-Z, Invariant #16
    idempotency_key TEXT NOT NULL,           -- sha256(metric \0 ts \0 canonical_dims)
    value_numeric DOUBLE PRECISION,
    value_text TEXT,
    dims TEXT /* pg:JSONB */,
    execution_id TEXT,                       -- provenance only; NO foreign key; follows the correcting write
    created_at TEXT NOT NULL,                -- first write; never moves (the daily cap counts it)
    revision BIGINT NOT NULL DEFAULT 0,      -- accepted corrections (ent#729)
    recorded_at TEXT,                        -- write time of the value held; NULL = pre-ent#729 (read created_at)
    PRIMARY KEY (agent_name, ts, idempotency_key)
)
-- idx_metric_points_agent_metric_ts (agent_name, metric, ts DESC)   -- the read (ent#479)
-- idx_metric_points_ts (ts)                                         -- the sweep
-- idx_metric_points_agent_created (agent_name, created_at)          -- the daily write cap
```

Five column-level decisions are load-bearing, each against a plausible default.

**No surrogate `id`.** The PRIMARY KEY *is* the point identity, so a re-posted observation conflicts with itself and the upsert's conflict target names it — no second unique index to keep in order, and the partition key (`agent_name`) sits inside the only unique constraint, which PostgreSQL requires before ent#80 can partition by month. A UUID id plus `UNIQUE(agent_name, idempotency_key)` — the sibling shape — would mean a table rebuild at that point.

**`value` is NOT in the hash.** One observation of one metric at one instant with one set of dimensions is one fact, so one identity is one row. Hashing the value would make the same instant hold two contradictory rows.

**A correction restates the row; it never adds one (ent#729, R45).** `insert_points` is `ON CONFLICT (agent_name, ts, idempotency_key) DO UPDATE … WHERE value_numeric IS DISTINCT FROM excluded.value_numeric OR value_text IS DISTINCT FROM excluded.value_text` (SQLite renders `IS NOT`) — null-safe, because one value column is NULL on every row by type. An identical value matches nothing and writes nothing; a different one sets the value, `execution_id`, `recorded_at` and `revision + 1`, leaving `ts` (the period), `created_at` (the cap's budget) and `dims` alone. `RETURNING revision` is the portable three-way count: 0 = inserted, ≥ 1 = corrected, absent = duplicate. Two consequences of `DO UPDATE` that `DO NOTHING` did not have: it row-locks every conflicting row even when the `WHERE` skips it, so the store writes in `(ts, idempotency_key)` order to keep overlapping batches from deadlocking on PostgreSQL; and PostgreSQL raises a cardinality violation on two rows with one identity in one statement where SQLite applies both, so the store refuses that input itself. `revision` is BIGINT (a monotonic counter, learning 2026-09-15); `recorded_at` is nullable with no backfill, so a writer from before the change still inserts and no boot rewrites the table.

**`dims` is JSONB on PostgreSQL and TEXT on SQLite**, through a per-column marker in the shared DDL (`col TEXT /* pg:JSONB */`, rewritten by a `_PG_TABLE_SUBS` rule declared last so it cannot eat another rule's marker). Fresh PostgreSQL is built by replaying this DDL through `to_postgres_table_ddl` (`0001_baseline`), upgrades run `0067` — one rule converges both with **no** `ALTER … USING` to keep in step in two places. `db/tables.py` declares `JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")`; `none_as_null` is not decoration — without it `None` binds as the four-character JSON text `null`.

**`value_numeric` is `DOUBLE PRECISION`, not `REAL`.** `to_postgres_table_ddl` does not translate `REAL`, and `REAL` is float4 on PostgreSQL: 1234567.89 would store as 1234567.875. The column that exists to observe a value is the one that must not lose it.

**No CHECK constraints**, for the `metric_definitions` reason above: `test_1819_rename_cascade_parity` seeds a placeholder row per AGENT_REFS table from NOT NULL introspection. The value rules belong to the one writer (`services/metric_points_service.py`).

**The read (ent#479) adds no column and no index.** `idx_metric_points_agent_metric_ts` already prefixes every access `read_agent_metrics` needs: `latest_metric_points` is N per-metric `ORDER BY ts DESC, idempotency_key DESC` seeks unioned in one statement — not a `row_number()` partition over the agent's whole history, which scans rows the answer never uses — and the window cut is `ts >=` on the same index. The `idempotency_key` tiebreak is there because two points at the identical `ts` with different dims otherwise order by whatever the dialect feels like, and SQLite and PostgreSQL disagree. No Alembic revision ships with ent#479; `0067_metric_points` stays head.

The retention sweep prunes by **`ts` range**, not an id list (there are none): each chunk reads the `ts` of the chunk-th oldest candidate and deletes everything at or below it that is still under the cutoff, **ties included**, so a timestamp shared by more rows than the chunk size cannot wedge the loop. Bounded to 20 chunks per call so a just-narrowed window drains over several cleanup cycles rather than monopolising one.

**user_ui_preferences** (trinity-enterprise#413, OSS-core — see [Dashboard Grid View](../feature-flows/dashboard-grid-view.md#layout-model)).
Dual-track migration (SQLite `user_ui_preferences_table` + Alembic `0053_user_ui_preferences`).
A GENERIC per-user UI-preference record: `(user_id, key)` → an opaque JSON object, size-capped
at the service (256 KiB → 413). The Dashboard Grid's three blobs (`grid_layout` / `grid_widgets` /
`grid_org`) are the first keys; the next per-user UI state that used to be browser-global
localStorage is one more entry in `services/user_preferences_service.py::PREFERENCE_KEYS`,
never a new table. `updated_at` is per KEY on purpose — it is the compare-and-set base the
PUT contract carries, which one JSON column on `users` could not express. `ON DELETE CASCADE`
for the dialect that enforces FKs; `db.delete_user_preferences(user_id)` is the explicit hook
for a deleter running with SQLite's default `foreign_keys=OFF` (OSS has no user-delete path today):
```sql
CREATE TABLE user_ui_preferences (
    user_id     INTEGER NOT NULL,
    key         TEXT NOT NULL,
    value_json  TEXT NOT NULL,             -- compact JSON object
    updated_at  TEXT NOT NULL,             -- per key: the CAS base
    PRIMARY KEY (user_id, key),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
```

**agent_reports** (#918 — see [Agent Reports](observability.md#agent-reports-918)). Dual-track migration
(SQLite `agent_reports_table` + Alembic `0006_agent_reports`). `user_id` = the MCP-key/JWT
owner who authored the report (not necessarily the agent owner):
```sql
CREATE TABLE agent_reports (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    user_id INTEGER,                     -- author = MCP-key owner (current_user.id)
    report_type TEXT NOT NULL,           -- namespaced, e.g. 'recon.weekly_summary'
    title TEXT NOT NULL,
    payload TEXT NOT NULL,               -- arbitrary JSON, ≤5 MiB (413 over cap, #1537)
    display_hint TEXT,                   -- table|kpi|markdown|timeline|json|NULL
    schema_version INTEGER DEFAULT 1,
    period_start TEXT,
    period_end TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE INDEX idx_agent_reports_agent   ON agent_reports(agent_name, created_at DESC);
CREATE INDEX idx_agent_reports_type    ON agent_reports(report_type, created_at DESC);
CREATE INDEX idx_agent_reports_created ON agent_reports(created_at);  -- retention sweep
```

**subscription_headroom_history** (ent#433 — the durable half of #471's live headroom).
One row per probe, so utilization trends survive a Redis snapshot that overwrites itself on
every probe. Written only by `_probe_and_store` (off-loop, after the Redis write, fail-open);
read as a bounded `last`-per-bucket series. Dual-track migration (SQLite
`subscription_headroom_history_table` + Alembic `0043_subscription_headroom_history`).
Subscription-keyed, so the `AGENT_REFS` agent cascade does not apply; the subscription cascade
is performed **explicitly** inside `delete_subscription`'s transaction, because the DDL's
`ON DELETE CASCADE` is decorative (`PRAGMA foreign_keys` is off platform-wide and
`_PG_TABLE_SUBS` strips every FK clause before the DDL reaches PostgreSQL — hence the Alembic
revision deliberately declares **no** constraint, which would otherwise be the platform's first
enforced FK and would diverge the backends on the in-flight-probe delete race):
```sql
CREATE TABLE subscription_headroom_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,   -- SERIAL on PostgreSQL
    subscription_id TEXT NOT NULL,
    fetched_at TEXT NOT NULL,               -- ISO-Z; stamped at probe START (pre-HTTP)
    status TEXT NOT NULL,                   -- ok | rate_limited | invalid_token | error | no_windows
    five_hour_utilization_pct REAL,         -- NULL-able INDEPENDENTLY of status: a 429 reports
    five_hour_resets_at TEXT,               --   a window status with no figure, so a reader that
    five_hour_status TEXT,                  --   coerces NULL to 0 inverts its most important sample
    seven_day_utilization_pct REAL,
    seven_day_resets_at TEXT,
    seven_day_status TEXT,
    representative_claim TEXT,
    overage_status TEXT,
    unified_status TEXT,
    FOREIGN KEY (subscription_id) REFERENCES subscription_credentials(id) ON DELETE CASCADE
);
CREATE INDEX idx_headroom_history_sub_fetched
    ON subscription_headroom_history(subscription_id, fetched_at DESC);  -- the windowed read
CREATE INDEX idx_headroom_history_fetched
    ON subscription_headroom_history(fetched_at);                        -- the retention sweep
```
The series is **`last`-per-bucket, never `max`** — probes are demand-driven so a max is biased by
how often anyone looked (`E[max of n]` rises with `n`, and the unattended overnight burn gets the
fewest samples); the 5h and 7d windows peak at different instants so a two-column max has no
single owning row; and a max over `utilization_pct` drops rate-limited samples outright. Selection
is `ROW_NUMBER() OVER (PARTITION BY bucket ORDER BY fetched_at DESC)`, never a bare
non-aggregated column beside an aggregate (a SQLite-only extension that raises `GroupingError` on
PostgreSQL). Each bucket carries **both** its logical `bucket_start` and the real `fetched_at`:
emitting only non-empty buckets with real timestamps alone cannot support gap detection, because
sample jitter and a true gap are indistinguishable from timestamp deltas.

**agent_evaluations** (ent#206 — see [Agent Evaluations](observability.md#agent-evaluations--the-referee-surface-ent206)).
The referee surface: written by the platform/evaluator, **never** by the graded agent
(`require_admin` + `reject_agent_principal` on the single write route). `quality` is
nullable — null means "not graded yet", not zero. Dual-track migration (SQLite
`agent_evaluations_table` + Alembic `0033_agent_evaluations`); `AGENT_REFS` CASCADE:
```sql
CREATE TABLE agent_evaluations (
    id TEXT PRIMARY KEY,                 -- 'eval_<hex>'
    agent_name TEXT NOT NULL,
    execution_id TEXT,                   -- nullable: may grade the agent, not one run
    archetype TEXT,                      -- what "good" means here (per-archetype rubric)
    completion INTEGER,                  -- mirror of the clean-exit axis
    quality REAL,                        -- the graded axis (nullable, independent)
    checks_json TEXT,                    -- Tier-0 deterministic check results
    judge_json TEXT,                     -- Tier-1 judge output (enterprise layer)
    evaluator TEXT NOT NULL,             -- 'tier0' | judge id | admin username
    created_at TEXT NOT NULL,
    FOREIGN KEY (execution_id) REFERENCES schedule_executions(id)
);
CREATE INDEX idx_agent_evaluations_agent ON agent_evaluations(agent_name, created_at DESC);
CREATE INDEX idx_agent_evaluations_execution ON agent_evaluations(execution_id);
```

**skill_sources** (ent#237 — the multi-source skills library). **Replaces** the single
`skills_library_url` system setting: the platform syncs from a bundled public community
catalog plus any number of admin-added custom repos, each with its own checkout at
`/data/skills-library/<source_id>/`. Resolution across sources is `priority` ASC then
`created_at` ASC — custom sources default to 100 and the community source to 1000, so
**custom wins** a name clash and names stay bare. Dual-track migration (SQLite
`skill_sources_table` + Alembic `0034_skill_sources`):
```sql
CREATE TABLE skill_sources (
    id TEXT PRIMARY KEY,                 -- 'src_<hex8>' (server-minted; also the checkout dir name)
    name TEXT NOT NULL,
    url TEXT NOT NULL,                   -- github.com only (SSRF allowlist, SEC-179), validated on write AND at sync
    ref TEXT NOT NULL,                   -- branch name or tag name
    ref_type TEXT NOT NULL,              -- 'branch' | 'tag'
    is_default INTEGER DEFAULT 0,        -- the bundled community source
    enabled INTEGER DEFAULT 1,
    priority INTEGER NOT NULL,           -- resolution order; lower wins
    last_sync_at TEXT,
    last_sync_status TEXT,               -- 'never' | 'success' | 'failed'
    last_commit_sha TEXT,                -- the pin comparison's durable side (tag sources)
    last_error TEXT,
    created_at TEXT NOT NULL,
    created_by TEXT,                     -- 'seed:ent237' on the bundled seed
    follows_bundled_pin INTEGER NOT NULL DEFAULT 0,  -- trinity-enterprise#529
    followed_from_ref TEXT,              -- latest boot follow: the ref it moved from
    followed_at TEXT                     -- … and when
);
CREATE UNIQUE INDEX idx_skill_sources_url_ref ON skill_sources(url, ref);
```

**Following the bundled pin** (trinity-enterprise#529; SQLite
`skill_sources_follow_bundled_pin` + Alembic `0107_skill_sources_follow_bundled_pin`).
`follows_bundled_pin` is 1 while the seeded default still points where the platform put it:
the seed writes it for the built-in catalog URL only, and `update_source` writes 0 when
an edit names `url`, `ref` or `ref_type`, even unchanged (`apply` passes only the fields
that differ). The boot follow moves only such a row to a newer
`DEFAULT_SKILL_SOURCE_REF`, through a compare-and-set UPDATE whose WHERE carries every
eligibility predicate. Pre-existing rows were classified by
`db/migrations.SKILL_SOURCE_FOLLOW_BACKFILL_SQL`, the one statement both tracks execute
(built-in URL, a historical bundled pin, no `skill_source_update` audit row naming
`ref`/`url`/`ref_type`). The Alembic revision uses `ADD COLUMN IF NOT EXISTS` because
`0001_baseline` builds a fresh database from the current DDL. `record_sync` also takes the
synced `url`/`ref`/`ref_type` and writes only while the row still matches, so a sync in
flight across a retarget cannot stamp the old commit onto the new ref. Flow:
[skills-library-sync.md](../feature-flows/skills-library-sync.md).

`agent_skills.source_id` records which source an assignment resolved from — recorded, not
keyed (the UNIQUE stays `(agent_name, skill_name)`, since two sources' copies cannot
coexist on disk). Deleting a source does **not** cascade to assignments.
`agent_skills.delivery_status` (#2914; SQLite `agent_skills_delivery_status` + Alembic
`0065`) is the inject path's durable per-row verdict: `conflict` while an agent-authored
`.claude/skills/<name>/` blocks the library package, NULL otherwise — written and cleared
only by `_inject_skills_locked`, carried across the bulk-replace PUT for retained names,
read by the Skills tab and MCP `get_agent_skills`.
`agent_skills.assigned_by_agent` (trinity-enterprise#596; same revision as below) is the
agent that made the assignment, NULL for a person — `assigned_by` has only ever held the
owner's username. Audit-only initiator provenance, deliberately **not** an `AgentRef` (the
`source_agent_name` precedent). The bulk replace carries `assigned_by` / `assigned_at` /
`assigned_by_agent` across for names it keeps.

`agent_skills.individual` (trinity-enterprise#530; same revision as below) is 1 for a skill
assigned on its own (the default — every pre-existing row keeps its meaning) and 0 for one
present only because an assigned set names it.

**agent_skill_sets** (trinity-enterprise#530) — a skill set assigned to an agent; its members
are **materialised** as `agent_skills` rows (`individual = 0`) on purpose, so the rows are the
durable fallback when a catalog cannot be read:
```sql
CREATE TABLE agent_skill_sets (
    agent_name TEXT NOT NULL,
    set_name TEXT NOT NULL,
    source_id TEXT,                    -- the source that owned the name when assigned (drift marker)
    assigned_by TEXT NOT NULL,
    assigned_by_agent TEXT,
    assigned_at TEXT NOT NULL,
    PRIMARY KEY (agent_name, set_name)
);
```
Both tracks: SQLite `agent_skill_sets`, Alembic `0080_agent_skill_sets` (← `0079`). `AgentRef(..., CASCADE)`.
Every write ends in one transaction (`db/skill_sets._apply`, PostgreSQL row-locks `agent_ownership`)
over the pure `services/skill_sets.plan_member_rows`, which **fails closed**: while any assigned set
is unresolvable no set-derived row is removed.

**agent_capability_grants** (trinity-enterprise#596) — a capability an instance admin grants
to a named agent:
```sql
CREATE TABLE agent_capability_grants (
    agent_name TEXT NOT NULL,
    capability TEXT NOT NULL,          -- closed set: 'skills.manage', 'schedules.manage', 'instructions.manage', 'agents.manage' (ent#164; enforced in code, no CHECK)
    granted_by TEXT NOT NULL,
    granted_at TEXT NOT NULL,
    PRIMARY KEY (agent_name, capability)
);
CREATE INDEX idx_agent_capability_grants_cap ON agent_capability_grants(capability);
```
Both tracks: SQLite `agent_capability_grants`, Alembic `0072_agent_capability_grants` (← `0071`).
`AgentRef(..., CASCADE)` — rename re-keys, delete removes. Every read joins `agent_ownership`
and filters `deleted_at`, so a soft-deleted agent holds nothing and recovery restores its grant.

**agent_peer_skill_grants** (abilityai/trinity-enterprise#662) — caller X may run library-assigned
skill Y on target Z over their `agent_permissions` edge (`db/peer_skill_grants.py`); without a row a
peer may invoke only Z's declared skills (`services/peer_skill_policy.py`):
```sql
CREATE TABLE agent_peer_skill_grants (
    caller_agent TEXT NOT NULL,
    target_agent TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    granted_by TEXT NOT NULL,
    granted_at TEXT NOT NULL,
    PRIMARY KEY (caller_agent, target_agent, skill_name)
);
CREATE INDEX idx_agent_peer_skill_grants_target ON agent_peer_skill_grants(target_agent);
```
Both tracks: SQLite `agent_peer_skill_grants`, Alembic `0099_agent_peer_skill_grants` (← `0098`).
Both agent columns are `AgentRef(..., CASCADE)`. A grant goes with its edge: `db/permissions.py`
`remove_permission` and `set_permissions` (full replace) delete the grants on the edges they drop.

**skill_gate_requests** (trinity-enterprise#751) — a gated-skill request frozen while its approval ask is open (`db/skill_gate_requests.py`); the ask records the decision, this row the effect: `pending → dispatching` is a CAS and `dispatched_execution_id` is UNIQUE, so an approval runs exactly once; a `self_approved` row (#752) is the clearance the in-container hook honours. Both tracks (SQLite `skill_gate_requests_table`, Alembic `0088`); `agent_name` and `source_agent` are CASCADE AgentRefs; machine keys never read these rows (#715).

**agent_skill_gates** (trinity-enterprise#753) — the per-agent skill gate map the gated-skill
check reads (`skill_gate_service.list_skill_gates`; writes only through
`services/skill_gate_map_service.py`):
```sql
CREATE TABLE agent_skill_gates (
    agent_name TEXT NOT NULL,
    skill_name TEXT NOT NULL,          -- lowercased; every matcher casefolds
    approver TEXT NOT NULL,            -- primary | approver
    deadline_hours INTEGER,            -- 1..168; NULL → the 24h default
    origin TEXT NOT NULL,              -- set | library_default | cleared (tombstone, gates nothing)
    set_by TEXT NOT NULL,
    set_by_agent TEXT,                 -- R29 provenance; not an AgentRef
    set_at TEXT NOT NULL,
    PRIMARY KEY (agent_name, skill_name)
);
```
Both tracks: SQLite `agent_skill_gates`, Alembic `0094_agent_skill_gates` (← `0093_platform_alert_responded_heal`).
`AgentRef(..., CASCADE)`. Writes run under `lock_agent_rows` and land only while the agent has a
live ownership row; the PK is the ON CONFLICT target, declared in `tables.py` as well.

**Tag pinning is the supply-chain control (AC#5).** Skills carry executable `scripts/`
that the ent#139 runner executes and ent#236 re-injects fleet-wide unattended, so the
community source — which takes public PRs — pins to a **tag we bump**, never a branch
head; custom sources, whose write access the operator controls, track a branch. A pinned
tag that resolves to a different commit than the last sync is **refused**
(`moved_tag`), never adopted. The refusal covers **both** materialization paths, which is
the whole of it: the update path via a `fetch` without `--force` plus an explicit SHA
comparison — against the tag **peeled** (`^{commit}`), since the recorded SHA is the commit
and a bare rev-parse of an *annotated* tag is the tag object, which read an unmoved tag as
moved on every sync after the first (#2550) — and the **clone** path via
`_refuse_moved_pin_after_clone`, which also deletes
the checkout (a failed sync that leaves the tree on disk would still serve the moved tag's
content to `list_skills` and to injection). Enforcing only the update path leaves the pin
bypassed exactly when the checkout was lost — a quarantine rename, a restored `/data`
backup, a recreated volume — and a moved tag would then reach every running agent behind a
successful-looking sync. Revocation = cut a new tag without the offending skill.

### Redis

- **OAuth state**: `oauth_state:{state}` → `{provider, redirect_uri, user_id}`.
- **Heartbeat keys**: see [Heartbeat Liveness](reliability.md#heartbeat-liveness-reliability-004-307). All heartbeat ops are within the backend Redis ACL (`-@dangerous`) and follow the `agent:*` naming convention.
- **Capacity/breaker keys**: `agent:slots:{name}` (ZSET) + `agent:slot:{name}:{eid}` (HASH — whose `timeout_seconds` field is the floor canary S-03 reads, ent#336), `agent:circuit:{name}`, `agent:dispatch:{name}`, `agent:canary_zombie:{name}` (HASH, canary R-01's per-pid zombie-dwell marker with its own 24h TTL — ent#337), `canary:drain_tick_at`, `canary:leader` (the single-cycling-worker lease, SET NX + TTL floor 900s, mirror `monitoring:leader` — #1881; global rather than `agent:`-keyed, so like `canary:e02:*` it is legitimately unregistered: clearing it on an agent lifecycle event would drop leadership for the whole fleet), `canary:alert_pending` (HASH, field = invariant id — the #1897 undelivered-alert retry store, **no TTL**: it is bounded by the invariant registry (≤16 fields) and reaped by the success/give-up `HDEL`, whereas a TTL would silently discard every pending alert after one quiet hour, which is the silent loss the key exists to prevent. Keyed by invariant id, a fixed code registry that no user can recycle, so it is global rather than `agent:`-keyed and — like `canary:leader` and `canary:e02:*` — legitimately absent from `CLEARED_KEYSPACES`: clearing it on an agent lifecycle event would drop a pending fleet-level alert) — see the respective subsystem blocks. Every **name-keyed** per-agent keyspace is enumerated once in `services/agent_runtime_state.py` (`CLEARED_KEYSPACES` / `EXEMPT_KEYSPACES`) and cleared across the agent lifecycle, so a recycled name never inherits its predecessor's state (#1560); a parity test fails CI on an unregistered `agent:*` key.
- **Resumable-turn keys**: `session_lock:*`, `session_inflight:*` — shared by both conversation surfaces; see [Resumable Turns](execution.md#resumable-turns).
- **In-flight dispatch keys** (#2433): `execution:inflight:{execution_id}` (JSON `{agent, phase, since, pid}`, 60s TTL, refreshed every 15s by ONE refresher task per backend process — liveness, not state) and `execution:cancel:{execution_id}` (set by a terminate that finds the row parked in another worker; checked at semaphore grant). Execution-keyed and self-expiring, so deliberately outside `agent:*` (the `session_inflight:` precedent, documented in `agent_runtime_state.py`) — clearing either on an agent lifecycle event would strand or un-cancel a live call. Both fail open; the refresher negative-caches a Redis failure for 30s. **Neither key is eviction-proof:** prod and hosted run Redis with `--maxmemory 256mb --maxmemory-policy allkeys-lru`, so under memory pressure a marker can be dropped before its TTL and its row reads `absent` — a false orphan, exactly the exposure the slot ZSETs already carry. The blast radius is one row, and the agent-side `pending_ids`/`recently_completed_ids` half is unaffected. See [In-Flight Dispatch Proof-of-Life](execution.md#in-flight-dispatch-proof-of-life-2433).
- **Skills library sync lock**: `skills:library:sync` (SET NX + TTL, fail-open, check-and-delete release) serialises clone/pull across workers (ent#236). ent#237 keeps it covering the **whole sweep** rather than one lock per source: per-source locking would let two workers interleave and each publish a merged listing built from a half-updated set of checkouts, and the listing, the cache invalidation and the durable status are all library-wide. Contention returns `busy` (409), never a failure — a contended manual click must not overwrite the panel with "Last sync failed". Deliberately outside `agent:*` (the `compat_fix` precedent), so the #1560 name-keyed registry doesn't apply.
- **JWT / portal-session revocation**: `jwt:revoked:{jti}` (per-token blacklist, TTL = the token's remaining life, #187) and `portal:revoked_before:{email}` (a single per-email *cutoff* timestamp; `decode_portal_session` rejects a portal token whose `iat` is at or before it, TTL = the max portal-session lifetime). The cutoff form exists because `jti` is random per token and nothing indexes email → issued jtis, so "revoke every session this address holds" is O(1) instead of an index maintained at every mint — and it therefore cannot be forgotten on a new mint path. Both fail open on Redis; an edition-agnostic primitive (`dependencies.revoke_portal_sessions_for_email`), with the policy for *when* to call it owned by the entitled module that mints portal sessions.
- **Repo-binding locks** (ent#109): `agent:bind_op:{name}` (SET NX + TTL, double-submit guard) and `agent:bind_dest:{sha256(lower(destination_repo))}` — the latter keyed by **destination, not agent name**, because the collision is between two *different* agents targeting one repo. Both **fail closed** (503 + `Retry-After`), unlike `agent:data_op:`. Registered in `agent_runtime_state.EXEMPT_KEYSPACES` with reasons (clearing either mid-operation would unserialize the very operation that asked for the recreate).
- **Compatibility fix lock**: `compat_fix:{name}` (SET NX, 30s TTL) serialises the per-agent gitignore auto-fix read-modify-write (#668); ownership-checked via the shared `SingleFlightLock` (#1920 — was a constant-"1" + unconditional-delete twin of system_seed's bug).
- **Skill injection / removal lock**: `skill_inject:{name}` (SET NX + TTL, fail-open) serialises injection against removal — both mutate `~/.claude/skills/` and read-modify-write CLAUDE.md (ent#183 / ent#236). Deliberately outside `agent:*` (the `compat_fix` precedent), so the #1560 name-keyed registry doesn't apply. **Skills auto-sync leader**: `skills:sync:leader` (SET NX, TTL 3× interval, own-lease refresh, fail-open) — one worker per cycle (ent#236).
- **Operator-queue sync keys** (#1632): `opqueue:leader` (SET NX, TTL `max(3×poll-interval, 30s)` floor — the single-syncing-worker lease, mirror `monitoring:leader`) and the create rate-limit windows `ratelimit:operator_queue_create:{agent}` + `ratelimit:operator_queue_create:_fleet` (ZSET, via `rate_limiter.check`, fail-open). Not `agent:*`-named, so the #1560 name-keyed registry doesn't apply; both fail open.
- **Subscription-headroom keys** (#471): `subscription:headroom:{id}` (JSON provider snapshot, 7d TTL, best-effort DEL on subscription delete) + `subscription:headroom_probe:{sid}` (probe `SingleFlightLock` #1920). Subscription-id-keyed, deliberately not `agent:*` (the #1560 name-keyed registry doesn't apply); ambient probing is fail-CLOSED on an unanswered Redis read — see `subscription_headroom_service`.
- **Ephemeral-agent keys** (trinity-enterprise#69): `ephemeral:quota:{owner_id}` (owner-keyed atomic ghost-quota counter — deliberately not `agent:*`, so the #1560 name-keyed registry doesn't apply) and `ephemeral:discard:{name}` (SETNX+TTL discard lock, acquired/released through `SingleFlightLock` #1920). Both fail-open.
- **System-seed provisioning lock** (trinity-enterprise#124, hardened #1920): `system_seed:provision` (SETNX + 600s TTL) — one first-run seeding pass at a time; acquired + released through `SingleFlightLock` so the release is ownership-checked (unique per-acquire token + compare-and-delete), no longer a tokenless `delete` that could remove a successor's lock. Not `agent:*`-named; fail-open; the reserved-name existence backstop is the real duplicate guard.
- **Single-flight lock consolidation (#1920).** The SETNX single-flight sites — `ops:fleet_restart`, `ephemeral:discard:{name}`, `skill_inject:{name}`, `skills:library:sync`, `system_seed:provision`, `cornelius:provision`, `compat_fix:{name}`, and the later `agent:deploy_op:{base_name}` (#2060) — now share ONE ownership-checked primitive, `redis_breaker_util.SingleFlightLock` (mint-per-acquire token; renew and release each one Lua compare-and-mutate script, #4028). This unifies the **single-flight family only**: **four lock idioms remain** after this change — the shared `SingleFlightLock`, the async Lua-CAD `ResumeLock` (`session_turn_service.py`), the two verbatim leader leases (`monitoring:leader` / `opqueue:leader`, stable cross-cycle worker id), and canary's Lua-CAD leader lease (`canary:leader`, #1881, on the same shared lease scripts since #4028) — kept separate by design. A static guard (`tests/unit/test_1920_no_hand_rolled_single_flight.py`) fails CI when a new hand-rolled `set(..., nx=True, ex=...)` single-flight lock appears outside `SingleFlightLock` with no allowlist entry.
- **Fleet-restart lock** (#1860, hardened #1919): `ops:fleet_restart` — SETNX + 2100s TTL single-flight guard for `POST /api/ops/fleet/restart` (409 on contention); TTL is sized above the slowest single agent (skill injection alone is bounded by `skill_service._INJECT_LOCK_TTL_SECONDS`=1800 — constants comment-linked). The live loop's per-agent refresh is an **ownership-checked pre-action gate**, one Lua script (`refresh_if_owned(retake_lapsed=True)`, #4028): a **foreign** token (concurrent caller took the lock after a lapse) stops the run — partial results stand, `summary`/audit carry `stopped_early="lease_lost_foreign"` + `processed` vs `total`; an **absent** token (lapsed, unclaimed at the refresh) is re-taken with `SET NX` in the same script and the run continues (`lease_reacquired` audited — not proof nobody ran inside the lapse); acquire sits inside the `try/finally` so nothing can leak the lock. Release is the Lua compare-and-delete, attempted even after detected loss (foreign-safe by construction). Not `agent:*`-named (fleet-scoped, #1560 registry doesn't apply); fail-open when Redis is down (a refresh Redis error is throttle-logged, never treated as loss).
- **SSH-port reservations + first-run seed pass lock** (#2215): `port_alloc:{port}` — transient per-port reservation bridging the allocator's check and `containers.run` (SETNX + TTL 600s at allocation; SET no-NX by `reserve_port_for_recreate` across the recreate gap). **No release path by design**: once the container exists its `trinity.ssh-port` label is the durable truth (Invariant #11), so the key self-expires; deliberately not `agent:*` (port-keyed, and no lifecycle event should clear it — clearing on an agent event would un-reserve a port mid-create; the `ephemeral:quota:` precedent). `first_run_seed:provision` — pass-level lock serialising BOTH first-run seeders across workers (SETNX, uuid token, TTL 900s, `lock_token_matches` compare-and-delete release, fail-open; loser skips the whole pass). Both fail open; neither is in the #1560 registry.

---

### PostgreSQL extensions the schema relies on (ent#653)

`0064_executions_search_indexes` runs `CREATE EXTENSION IF NOT EXISTS pg_trgm` and builds GIN trigram indexes on `schedule_executions.message/response/error` (so `ILIKE '%needle%'` and the `~*` regex operator are index-assisted instead of a body scan), plus the portable `idx_executions_started_at` for the admin path of every fleet read. The extension ships with the stock `postgres` images and managed Postgres offerings; the revision **fails the boot** if it cannot be created rather than continuing without the indexes — a silent seq-scan fallback is the failure mode nobody notices until the table is large. A deploy role without `CREATE EXTENSION` privilege must have an admin run it once beforehand.
